"""JMS adapter for ActiveMQ / Artemis over STOMP.

Exposes up to two tools per destination listed in config; no tool takes a
destination name as an argument, so the model can only reach the queues and
topics the config owner allowlisted:

  * `browse_<queue>` (queues with direction `read` or `both` and `browse`
    enabled): read-only. It subscribes with client acknowledgement, collects
    up to `max_messages` frames, and closes without acknowledging any of
    them. The broker requeues unacknowledged messages when the connection
    closes, which can mark them redelivered and can count toward a broker's
    delivery limit. The tool description says so, and a destination can turn
    the browse tool off with `browse: false`.
  * `send_<destination>` (queues or topics with direction `write` or `both`):
    a write, so it only exists when `allow_write_operations: true`. The body
    is the tool's arguments as a JSON object, validated against the
    destination's `fields`.

Topics are send-only here. A plain topic subscription only sees messages
published after subscribing unless a durable subscription is configured, so
the adapter does not pretend to browse a topic.

Each call opens its own connection, performs one bounded operation, and
closes it (in a worker thread, so the event loop is not blocked). There are
no background consumers and nothing outlives the call.

The STOMP client sits behind the small `JmsBroker` protocol so tests can
inject an in-memory fake. `stomp.py` is imported lazily inside `StompBroker`,
only when a call is made.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    JmsAdapterSettings,
    JmsDestinationSettings,
    queue_tool_suffix,
)

logger = logging.getLogger("legacy2mcp.jms")

_FIELD_TYPE_TO_JSONSCHEMA = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "object": {"type": "object"},
    "array": {"type": "array"},
}


@dataclass
class JmsMessage:
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    redelivered: bool = False


class JmsBroker(Protocol):
    def browse(self, destination: str, max_messages: int, timeout_s: float) -> list[JmsMessage]:
        """Return up to `max_messages` messages, leaving them on the destination."""

    def send(self, destination: str, body: bytes) -> None:
        """Send one message to `destination`."""

    def close(self) -> None: ...


@dataclass(frozen=True)
class _StompTarget:
    host: str
    port: int
    username: str | None
    passcode: str | None
    use_ssl: bool


def _string_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in headers.items():
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        out[str(key)] = value if isinstance(value, str) else str(value)
    return out


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _frame_text(frame: Any) -> str:
    raw = getattr(frame, "body", b"")
    if raw is None:
        return "broker error"
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    text = " ".join(str(raw).split())
    return text[:300] or "broker error"


def _close_quietly(conn: Any) -> None:
    try:
        conn.disconnect()
    except Exception:
        logger.debug("Closing the JMS connection failed.", exc_info=True)
    # stomp.py's disconnect() is a no-op before CONNECTED, so also tear down
    # the socket/IO thread explicitly; otherwise a timed-out handshake leaks a
    # worker thread and socket per call.
    transport = getattr(conn, "transport", None)
    if transport is not None:
        try:
            transport.disconnect_socket()
        except Exception:
            logger.debug("Closing the JMS transport failed.", exc_info=True)


class _StompListener:
    """Callbacks for one short-lived STOMP connection.

    Collects connection/receipt/message outcomes under one condition so the
    calling thread can wait for each stage with a hard timeout. The listener
    never acknowledges a message; browse deliberately closes unacknowledged.
    """

    def __init__(
        self,
        *,
        receipt_id: str | None = None,
        collect_messages: bool = False,
        max_messages: int = 0,
    ):
        self._condition = threading.Condition()
        self._connected = False
        self._disconnected = False
        self._receipt = False
        self._error: str | None = None
        self._ready = False
        self._messages: list[JmsMessage] = []
        self._receipt_id = receipt_id
        self._collect_messages = collect_messages
        self._max_messages = max_messages

    def on_connected(self, frame: Any) -> None:
        with self._condition:
            self._connected = True
            self._condition.notify_all()

    def on_disconnected(self) -> None:
        with self._condition:
            self._disconnected = True
            self._condition.notify_all()

    def on_error(self, frame: Any) -> None:
        text = _frame_text(frame)
        with self._condition:
            self._error = text
            self._condition.notify_all()

    def on_receipt(self, frame: Any) -> None:
        headers = _string_headers(getattr(frame, "headers", {}))
        receipt_id = _header(headers, "receipt-id")
        with self._condition:
            if self._receipt_id is None or receipt_id == self._receipt_id:
                self._receipt = True
                self._condition.notify_all()

    def on_message(self, frame: Any) -> None:
        if not self._collect_messages:
            return
        raw = getattr(frame, "body", b"")
        if raw is None:
            raw = b""
        elif isinstance(raw, str):
            raw = raw.encode("utf-8")
        headers = _string_headers(getattr(frame, "headers", {}))
        message = JmsMessage(
            body=raw,
            headers=headers,
            redelivered=(_header(headers, "redelivered") or "").lower() == "true",
        )
        with self._condition:
            self._messages.append(message)
            if self._max_messages and len(self._messages) >= self._max_messages:
                self._ready = True
            self._condition.notify_all()

    def wait_connected(self, timeout: float) -> bool:
        with self._condition:
            self._condition.wait_for(
                lambda: self._connected or self._error is not None or self._disconnected,
                timeout=timeout,
            )
            return self._connected and self._error is None and not self._disconnected

    def wait_receipt(self, timeout: float) -> bool:
        with self._condition:
            self._condition.wait_for(
                lambda: self._receipt or self._error is not None or self._disconnected,
                timeout=timeout,
            )
            if self._error is not None:
                return False
            # A broker may close the TCP connection right after sending the
            # RECEIPT; that does not undo the confirmed send.
            return self._receipt

    def wait_messages(self, timeout: float) -> list[JmsMessage]:
        with self._condition:
            self._condition.wait_for(
                lambda: self._ready or self._error is not None or self._disconnected,
                timeout=timeout,
            )
            if self._max_messages:
                return list(self._messages[: self._max_messages])
            return list(self._messages)

    @property
    def error_text(self) -> str | None:
        with self._condition:
            return self._error

    @property
    def disconnected(self) -> bool:
        with self._condition:
            return self._disconnected


class StompBroker:
    """ActiveMQ / Artemis through stomp.py, one connection per call.

    The STOMP URL is read from the environment at call time, so `inspect` and
    tool listing work without broker credentials.
    """

    def __init__(self, settings: JmsAdapterSettings):
        self.settings = settings

    def _stomp(self) -> Any:
        try:
            import stomp
        except ImportError as exc:
            raise AdapterError(
                "The JMS adapter needs stomp.py: pip install 'legacy2mcp[jms]'"
            ) from exc
        return stomp

    def _target(self) -> _StompTarget:
        try:
            raw_url = self.settings.resolve_url()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        try:
            parsed = urlsplit(raw_url)
        except ValueError as exc:
            raise AdapterError(
                f"The JMS URL in '{self.settings.url_env}' could not be parsed."
            ) from exc
        scheme = parsed.scheme.lower()
        if scheme not in {"stomp", "stomp+ssl"}:
            raise AdapterError(
                f"The JMS URL in '{self.settings.url_env}' must use stomp:// or stomp+ssl://."
            )
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise AdapterError(
                f"The JMS URL in '{self.settings.url_env}' must not include a path, query "
                "or fragment."
            )
        if not parsed.hostname:
            raise AdapterError(
                f"The JMS URL in '{self.settings.url_env}' must include a host."
            )
        use_ssl = scheme == "stomp+ssl"
        try:
            port = parsed.port or (61614 if use_ssl else 61613)
        except ValueError as exc:
            raise AdapterError(
                f"The JMS URL in '{self.settings.url_env}' has an invalid port."
            ) from exc
        username = unquote(parsed.username) if parsed.username is not None else None
        passcode = unquote(parsed.password) if parsed.password is not None else None
        return _StompTarget(
            host=parsed.hostname,
            port=port,
            username=username,
            passcode=passcode,
            use_ssl=use_ssl,
        )

    def _connection(self, stomp: Any, listener: _StompListener) -> Any:
        target = self._target()
        conn = None
        try:
            conn = stomp.Connection12(
                host_and_ports=[(target.host, target.port)],
                timeout=self.settings.timeout_seconds,
                auto_decode=False,
                heartbeats=(0, 0),
                reconnect_attempts_max=1,
            )
            if target.use_ssl:
                conn.set_ssl(for_hosts=[(target.host, target.port)])
            conn.set_listener("legacy2mcp", listener)
            conn.connect(
                username=target.username,
                passcode=target.passcode,
                wait=False,
            )
            if not listener.wait_connected(self.settings.timeout_seconds):
                if listener.error_text is not None:
                    raise AdapterError(
                        f"JMS broker rejected the connection: {listener.error_text}"
                    )
                if listener.disconnected:
                    raise AdapterError(
                        "The JMS broker closed the connection before the STOMP handshake completed."
                    )
                raise AdapterError(
                    f"Connecting to the JMS broker at {target.host}:{target.port} "
                    f"timed out after {self.settings.timeout_seconds:g}s."
                )
        except AdapterError:
            if conn is not None:
                _close_quietly(conn)
            raise
        except Exception as exc:
            if conn is not None:
                _close_quietly(conn)
            raise AdapterError(
                f"Could not connect to the JMS broker at {target.host}:{target.port} "
                f"from '{self.settings.url_env}': {type(exc).__name__}"
            ) from exc
        return conn

    def browse(self, destination: str, max_messages: int, timeout_s: float) -> list[JmsMessage]:
        stomp = self._stomp()
        listener = _StompListener(collect_messages=True, max_messages=max_messages)
        conn = self._connection(stomp, listener)
        try:
            try:
                conn.subscribe(
                    destination,
                    id=f"legacy2mcp-{uuid.uuid4().hex}",
                    ack="client",
                )
            except Exception as exc:
                raise AdapterError(
                    f"Could not subscribe to JMS destination '{destination}': "
                    f"{type(exc).__name__}"
                ) from exc
            messages = listener.wait_messages(timeout_s)
        finally:
            _close_quietly(conn)
        if listener.error_text is not None:
            raise AdapterError(
                f"JMS broker error while browsing '{destination}': {listener.error_text}"
            )
        return messages

    def send(self, destination: str, body: bytes) -> None:
        stomp = self._stomp()
        receipt_id = f"legacy2mcp-{uuid.uuid4().hex}"
        listener = _StompListener(receipt_id=receipt_id)
        conn = self._connection(stomp, listener)
        try:
            try:
                conn.send(
                    destination,
                    body,
                    content_type="application/json",
                    headers={"receipt": receipt_id},
                )
            except Exception as exc:
                raise AdapterError(
                    f"Sending to JMS destination '{destination}' failed: {type(exc).__name__}"
                ) from exc
            if not listener.wait_receipt(self.settings.timeout_seconds):
                if listener.error_text is not None:
                    raise AdapterError(
                        f"JMS broker rejected sending to '{destination}': "
                        f"{listener.error_text}"
                    )
                if listener.disconnected:
                    raise AdapterError(
                        f"Sending to JMS destination '{destination}' failed: "
                        "the connection closed before the broker confirmed it."
                    )
                raise AdapterError(
                    f"Sending to JMS destination '{destination}' was not confirmed by "
                    f"the broker within {self.settings.timeout_seconds:g}s."
                )
        finally:
            _close_quietly(conn)

    def close(self) -> None:
        return None  # nothing is held between calls


def build_broker(settings: JmsAdapterSettings) -> JmsBroker:
    return StompBroker(settings)


class JmsAdapter(BaseAdapter):
    adapter_type = "jms"

    def __init__(
        self, adapter_id: str, settings: JmsAdapterSettings, broker: JmsBroker | None = None
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.broker = broker or build_broker(settings)
        # tool name -> ("browse" | "send", destination settings)
        self._tool_index: dict[str, tuple[str, JmsDestinationSettings]] = {}

    @staticmethod
    def _destination_path(destination: JmsDestinationSettings) -> str:
        return f"/{destination.kind}/{destination.name}"

    def _tool_name(self, action: str, destination: JmsDestinationSettings) -> str:
        return f"{self.adapter_id}_{action}_{queue_tool_suffix(destination.name)}"

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        for destination in self.settings.destinations:
            if destination.direction in ("read", "both"):
                if destination.browse:
                    tools.append(self._browse_tool(destination))
                else:
                    logger.info(
                        "Skipping browse tool for destination '%s' on adapter '%s': "
                        "browse is false.",
                        destination.name,
                        self.adapter_id,
                    )
            if destination.direction in ("write", "both"):
                if self.settings.allow_write_operations:
                    tools.append(self._send_tool(destination))
                else:
                    logger.info(
                        "Skipping send tool for destination '%s' on adapter '%s': sending is a "
                        "write and allow_write_operations is false.",
                        destination.name,
                        self.adapter_id,
                    )
        return tools

    def _metadata(
        self, destination: JmsDestinationSettings, operation: str, write: bool
    ) -> dict[str, Any]:
        return {
            "adapter_type": "jms",
            "adapter_id": self.adapter_id,
            "destination_kind": destination.kind,
            "destination_name": destination.name,
            "destination_operation": operation,
            "write": write,
            "side_effect": "write" if write else "read",
        }

    def _browse_tool(self, destination: JmsDestinationSettings) -> ToolDefinition:
        name = self._tool_name("browse", destination)
        self._tool_index[name] = ("browse", destination)
        return ToolDefinition(
            name=name,
            description=(
                f"Look at up to {destination.max_messages} message(s) waiting on JMS queue "
                f"'{destination.name}' (adapter: {self.adapter_id}) without acknowledging "
                f"them. Unacknowledged messages are requeued when the connection closes, "
                f"which can mark them redelivered and count toward a broker delivery limit. "
                f"{destination.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": {
                    "max_messages": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": destination.max_messages,
                    }
                },
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "messages": {"type": "array"},
                    "count": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                },
            },
            metadata=self._metadata(destination, "browse", write=False),
        )

    def _send_tool(self, destination: JmsDestinationSettings) -> ToolDefinition:
        name = self._tool_name("send", destination)
        self._tool_index[name] = ("send", destination)
        properties: dict[str, Any] = {}
        for message_field in destination.fields:
            schema = dict(_FIELD_TYPE_TO_JSONSCHEMA[message_field.type])
            if message_field.description:
                schema["description"] = message_field.description
            properties[message_field.name] = schema
        return ToolDefinition(
            name=name,
            description=(
                f"Send one JSON message to JMS {destination.kind} '{destination.name}' "
                f"(adapter: {self.adapter_id}). {destination.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": properties,
                "required": [f.name for f in destination.fields if f.required],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {"sent": {"type": "boolean"}},
            },
            metadata=self._metadata(destination, "send", write=True),
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        operation, destination = self._tool_index[tool_name]
        try:
            if operation == "browse":
                return await asyncio.to_thread(self._browse, destination, arguments)
            return await asyncio.to_thread(self._send, destination, arguments)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"JMS error on tool '{tool_name}': {exc!r}") from exc

    def _send(self, destination: JmsDestinationSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.allow_write_operations or destination.direction not in ("write", "both"):
            raise AdapterError(f"Sending to JMS destination '{destination.name}' is not enabled.")
        body = json.dumps(arguments, separators=(",", ":")).encode("utf-8")
        if len(body) > self.settings.max_body_bytes:
            raise AdapterError(
                f"Message for JMS destination '{destination.name}' is {len(body)} bytes, over "
                f"max_body_bytes ({self.settings.max_body_bytes})."
            )
        self.broker.send(self._destination_path(destination), body)
        return {"sent": True}

    def _browse(self, destination: JmsDestinationSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        if destination.direction not in ("read", "both") or not destination.browse:
            raise AdapterError(f"Browsing JMS destination '{destination.name}' is not enabled.")
        limit = min(arguments.get("max_messages", destination.max_messages), destination.max_messages)
        found = self.broker.browse(
            self._destination_path(destination), limit, self.settings.timeout_seconds
        )[:limit]
        messages = [self._message_view(message) for message in found]
        return {
            "messages": messages,
            "count": len(messages),
            # Hit the limit, so more may be waiting.
            "truncated": len(messages) >= limit,
        }

    def _message_view(self, message: JmsMessage) -> dict[str, Any]:
        raw = message.body
        cut = len(raw) > self.settings.max_body_bytes
        text = raw[: self.settings.max_body_bytes].decode("utf-8", errors="replace")
        body: Any = text
        if not cut:
            try:
                body = json.loads(text)
            except ValueError:
                pass  # not JSON: return it as text
        view: dict[str, Any] = {
            "body": body,
            "headers": message.headers,
            "redelivered": message.redelivered,
        }
        if cut:
            view["body_truncated"] = True
        return view

    def close(self) -> None:
        self.broker.close()
