"""MQTT adapter.

Exposes up to two tools per topic listed in config; no tool takes a topic
as an argument, so the model can only reach the topics the config owner
allowlisted:

  * `latest_<topic>` (topics with direction `read` or `both`): read-only.
    It connects with a clean session, subscribes to the one configured
    topic, collects up to `max_messages` messages or waits `wait_seconds`,
    and disconnects. A retained value arrives right after subscribing, so
    for most telemetry topics the call returns at once; without one, only
    what's published during the wait is seen. Nothing stays subscribed
    between calls.
  * `publish_<topic>` (topics with direction `write` or `both`): a write,
    so it only exists when `allow_write_operations: true`. The payload is
    the tool's arguments as a JSON object, checked against the topic's
    `fields`.

A topic with `+` or `#` must be marked `wildcard: true` and can only be
read (config.py enforces both).

The MQTT client sits behind the small `MqttBroker` protocol. `paho-mqtt`
is imported lazily inside `PahoBroker`, only when a call is made, so
`inspect` and tool listing work without it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import MqttAdapterSettings, MqttTopicSettings, queue_tool_suffix

logger = logging.getLogger("legacy2mcp.mqtt")

_FIELD_TYPE_TO_JSONSCHEMA = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "object": {"type": "object"},
    "array": {"type": "array"},
}


@dataclass
class MqttMessage:
    topic: str
    payload: bytes
    qos: int = 0
    retained: bool = False


class MqttBroker(Protocol):
    def latest(self, topic: str, qos: int, max_messages: int, wait_s: float) -> list[MqttMessage]:
        """Subscribe, collect up to `max_messages` within `wait_s`, disconnect."""

    def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> None:
        """Publish one message, confirmed by the broker for QoS 1."""

    def close(self) -> None: ...


@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    username: str | None
    password: str | None
    use_tls: bool


class _Session:
    """Callback state for one short-lived connection, guarded by one
    condition so the calling thread can wait for each step with a timeout."""

    def __init__(self, max_messages: int = 0):
        self.condition = threading.Condition()
        self.connected = False
        self.connect_error: str | None = None
        self.disconnected = False
        self.subscribed = False
        self.subscribe_error: str | None = None
        self.messages: list[MqttMessage] = []
        self.max_messages = max_messages

    def on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        with self.condition:
            if getattr(reason_code, "is_failure", False):
                self.connect_error = str(reason_code)
            else:
                self.connected = True
            self.condition.notify_all()

    def on_disconnect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        with self.condition:
            self.disconnected = True
            self.condition.notify_all()

    def on_subscribe(self, client: Any, userdata: Any, mid: Any, reason_codes: Any, properties: Any) -> None:
        with self.condition:
            failed = [rc for rc in reason_codes or () if getattr(rc, "is_failure", False)]
            if failed:
                self.subscribe_error = str(failed[0])
            else:
                self.subscribed = True
            self.condition.notify_all()

    def on_message(self, client: Any, userdata: Any, message: Any) -> None:
        with self.condition:
            if self.max_messages and len(self.messages) >= self.max_messages:
                return
            self.messages.append(
                MqttMessage(
                    topic=message.topic,
                    payload=bytes(message.payload or b""),
                    qos=int(message.qos),
                    retained=bool(message.retain),
                )
            )
            self.condition.notify_all()

    def wait_for(self, predicate: Any, timeout: float) -> bool:
        with self.condition:
            return self.condition.wait_for(predicate, timeout=timeout)


class PahoBroker:
    """An MQTT broker through paho-mqtt, one connection per call.

    The broker URL and TLS file paths are read from the environment at call
    time, so tool listing works without credentials."""

    def __init__(self, settings: MqttAdapterSettings):
        self.settings = settings

    def _paho(self) -> Any:
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:
            raise AdapterError("The MQTT adapter needs paho-mqtt: pip install 'legacy2mcp[mqtt]'") from exc
        return mqtt

    def _target(self) -> _Target:
        env = self.settings.url_env
        try:
            raw_url = self.settings.resolve_url()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        try:
            parsed = urlsplit(raw_url)
            port = parsed.port
        except ValueError as exc:
            raise AdapterError(f"The MQTT URL in '{env}' could not be parsed.") from exc
        scheme = parsed.scheme.lower()
        if scheme not in ("mqtt", "mqtts"):
            raise AdapterError(f"The MQTT URL in '{env}' must use mqtt:// or mqtts://.")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise AdapterError(f"The MQTT URL in '{env}' must not include a path, query or fragment.")
        if not parsed.hostname:
            raise AdapterError(f"The MQTT URL in '{env}' must include a host.")
        use_tls = scheme == "mqtts"
        return _Target(
            host=parsed.hostname,
            port=port or (8883 if use_tls else 1883),
            username=unquote(parsed.username) if parsed.username is not None else None,
            password=unquote(parsed.password) if parsed.password is not None else None,
            use_tls=use_tls,
        )

    def _connect(self, session: _Session) -> Any:
        mqtt = self._paho()
        target = self._target()
        settings = self.settings
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"legacy2mcp-{uuid.uuid4().hex[:12]}",
            clean_session=True,
            protocol=mqtt.MQTTv311,
        )
        client.on_connect = session.on_connect
        client.on_disconnect = session.on_disconnect
        client.on_subscribe = session.on_subscribe
        client.on_message = session.on_message
        client.connect_timeout = settings.timeout_seconds
        if target.username is not None:
            client.username_pw_set(target.username, target.password)
        try:
            if target.use_tls:
                client.tls_set(
                    ca_certs=settings.resolve_file(settings.tls_ca_file_env),
                    certfile=settings.resolve_file(settings.tls_client_cert_env),
                    keyfile=settings.resolve_file(settings.tls_client_key_env),
                )
        except ValueError as exc:  # an unset TLS env var
            raise AdapterError(str(exc)) from exc
        except OSError as exc:  # a TLS file that can't be read
            raise AdapterError(f"Could not load the MQTT TLS files: {exc.strerror or type(exc).__name__}") from exc

        where = f"{target.host}:{target.port}"
        try:
            client.connect(target.host, target.port, keepalive=60)
        except Exception as exc:
            # The exception text can carry nothing secret, but its type is
            # enough; never the URL, which holds the password.
            raise AdapterError(f"Could not connect to the MQTT broker at {where}: {type(exc).__name__}") from exc
        client.loop_start()
        done = session.wait_for(
            lambda: session.connected or session.connect_error is not None or session.disconnected,
            settings.timeout_seconds,
        )
        if session.connected:
            return client
        _close_quietly(client)
        if session.connect_error is not None:
            raise AdapterError(f"The MQTT broker at {where} refused the connection: {session.connect_error}")
        if done:
            raise AdapterError(f"The MQTT broker at {where} closed the connection during the handshake.")
        raise AdapterError(
            f"Connecting to the MQTT broker at {where} timed out after {settings.timeout_seconds:g}s."
        )

    def latest(self, topic: str, qos: int, max_messages: int, wait_s: float) -> list[MqttMessage]:
        session = _Session(max_messages=max_messages)
        client = self._connect(session)
        try:
            client.subscribe(topic, qos=qos)
            session.wait_for(
                lambda: session.subscribed or session.subscribe_error is not None or session.disconnected,
                self.settings.timeout_seconds,
            )
            if session.subscribe_error is not None:
                raise AdapterError(f"The MQTT broker refused the subscription to '{topic}': {session.subscribe_error}")
            if not session.subscribed:
                raise AdapterError(
                    f"The MQTT broker did not confirm the subscription to '{topic}' "
                    f"within {self.settings.timeout_seconds:g}s."
                )
            # The wait starts once the subscription is confirmed, so a
            # retained message that is already on its way isn't missed.
            session.wait_for(
                lambda: len(session.messages) >= max_messages or session.disconnected, wait_s
            )
            with session.condition:
                return list(session.messages)
        finally:
            _close_quietly(client)

    def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> None:
        client = self._connect(_Session())
        try:
            info = client.publish(topic, payload, qos=qos, retain=retain)
            try:
                info.wait_for_publish(timeout=self.settings.timeout_seconds)
            except (RuntimeError, ValueError) as exc:
                raise AdapterError(f"Publishing to MQTT topic '{topic}' failed: {exc}") from exc
            if not info.is_published():
                raise AdapterError(
                    f"The MQTT broker did not confirm the publish to '{topic}' "
                    f"within {self.settings.timeout_seconds:g}s."
                )
        finally:
            _close_quietly(client)

    def close(self) -> None:
        return None  # nothing is held between calls


def _close_quietly(client: Any) -> None:
    try:
        client.disconnect()
    except Exception:
        logger.debug("Closing the MQTT connection failed.", exc_info=True)
    try:
        client.loop_stop()
    except Exception:
        logger.debug("Stopping the MQTT network loop failed.", exc_info=True)


class MqttAdapter(BaseAdapter):
    adapter_type = "mqtt"

    def __init__(self, adapter_id: str, settings: MqttAdapterSettings, broker: MqttBroker | None = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.broker = broker or PahoBroker(settings)
        # tool name -> ("latest" | "publish", topic settings)
        self._tool_index: dict[str, tuple[str, MqttTopicSettings]] = {}

    def _tool_name(self, action: str, topic: MqttTopicSettings) -> str:
        return f"{self.adapter_id}_{action}_{queue_tool_suffix(topic.name)}"

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        for topic in self.settings.topics:
            if topic.direction in ("read", "both"):
                tools.append(self._latest_tool(topic))
            if topic.direction in ("write", "both"):
                if self.settings.allow_write_operations:
                    tools.append(self._publish_tool(topic))
                else:
                    logger.info(
                        "Skipping publish tool for MQTT topic '%s' on adapter '%s': publishing is a "
                        "write and allow_write_operations is false.",
                        topic.name,
                        self.adapter_id,
                    )
        return tools

    def _metadata(self, topic: MqttTopicSettings, operation: str, write: bool) -> dict[str, Any]:
        return {
            "adapter_type": "mqtt",
            "adapter_id": self.adapter_id,
            "mqtt_topic": topic.topic,
            "mqtt_operation": operation,
            "write": write,
            "side_effect": "write" if write else "read",
        }

    def _latest_tool(self, topic: MqttTopicSettings) -> ToolDefinition:
        name = self._tool_name("latest", topic)
        self._tool_index[name] = ("latest", topic)
        return ToolDefinition(
            name=name,
            description=(
                f"Read the latest value(s) on MQTT topic '{topic.topic}' (adapter: {self.adapter_id}): "
                f"the retained message if there is one, else up to {topic.max_messages} message(s) "
                f"published within {self.settings.wait_seconds:g}s. An empty list means nothing was "
                f"retained or published in that time. {topic.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": {
                    "max_messages": {"type": "integer", "minimum": 1, "maximum": topic.max_messages}
                },
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "messages": {"type": "array"},
                    "count": {"type": "integer"},
                    "timed_out": {"type": "boolean"},
                },
            },
            metadata=self._metadata(topic, "latest", write=False),
        )

    def _publish_tool(self, topic: MqttTopicSettings) -> ToolDefinition:
        name = self._tool_name("publish", topic)
        self._tool_index[name] = ("publish", topic)
        properties: dict[str, Any] = {}
        for payload_field in topic.fields:
            schema = dict(_FIELD_TYPE_TO_JSONSCHEMA[payload_field.type])
            if payload_field.description:
                schema["description"] = payload_field.description
            properties[payload_field.name] = schema
        retained = " as its retained value" if topic.retain else ""
        return ToolDefinition(
            name=name,
            description=(
                f"Publish one JSON message to MQTT topic '{topic.topic}'{retained} "
                f"(adapter: {self.adapter_id}). {topic.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": properties,
                "required": [f.name for f in topic.fields if f.required],
                "additionalProperties": False,
            },
            output_schema={"type": "object", "properties": {"published": {"type": "boolean"}}},
            metadata=self._metadata(topic, "publish", write=True),
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        operation, topic = self._tool_index[tool_name]
        try:
            if operation == "latest":
                return await asyncio.to_thread(self._latest, topic, arguments)
            return await asyncio.to_thread(self._publish, topic, arguments)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"MQTT error on tool '{tool_name}': {type(exc).__name__}") from exc

    def _latest(self, topic: MqttTopicSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(arguments.get("max_messages", topic.max_messages), topic.max_messages)
        found = self.broker.latest(topic.topic, topic.qos, limit, self.settings.wait_seconds)[:limit]
        messages = [self._message_view(message) for message in found]
        return {"messages": messages, "count": len(messages), "timed_out": len(messages) < limit}

    def _publish(self, topic: MqttTopicSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.allow_write_operations or topic.direction not in ("write", "both"):
            raise AdapterError(f"Publishing to MQTT topic '{topic.name}' is not enabled.")
        payload = json.dumps(arguments, separators=(",", ":")).encode("utf-8")
        if len(payload) > self.settings.max_payload_bytes:
            raise AdapterError(
                f"Message for MQTT topic '{topic.name}' is {len(payload)} bytes, over "
                f"max_payload_bytes ({self.settings.max_payload_bytes})."
            )
        self.broker.publish(topic.topic, payload, topic.qos, topic.retain)
        return {"published": True}

    def _message_view(self, message: MqttMessage) -> dict[str, Any]:
        raw = message.payload
        cut = len(raw) > self.settings.max_payload_bytes
        text = raw[: self.settings.max_payload_bytes].decode("utf-8", errors="replace")
        payload: Any = text
        if not cut:
            try:
                payload = json.loads(text)
            except ValueError:
                pass  # not JSON: return it as text
        view: dict[str, Any] = {
            "topic": message.topic,
            "payload": payload,
            "qos": message.qos,
            "retained": message.retained,
        }
        if cut:
            view["payload_truncated"] = True
        return view

    def close(self) -> None:
        self.broker.close()
