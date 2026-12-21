"""
Queue adapter (RabbitMQ, IBM MQ through pymqi, Kafka through
confluent-kafka, and Amazon SQS through boto3).

Exposes tools per queue listed in config, and nothing else -- no tool takes
a queue name as an argument, so the LLM can't reach a queue that isn't in
config:

  * `peek_<queue>` (`browse_<queue>` on IBM MQ; queues with direction `read`
    or `both`): read-only. It
    takes up to `max_messages` messages without acknowledging them and
    hands every one straight back to the queue (on RabbitMQ:
    `basic_get(auto_ack=False)` N times, then `basic_nack(multiple=True,
    requeue=True)`), stopping early at `timeout_seconds`. Handing a message
    back is not free: RabbitMQ marks it `redelivered`, and on a quorum queue
    with a `delivery-limit` each peek counts as a delivery, so repeated
    peeks can dead-letter it. The tool's description says so, and a queue
    can turn its peek tool off with `peek: false`.
    On Kafka, where each queue `name` is a topic, peek reads the newest
    messages with a throwaway consumer that is assigned partitions directly
    and never commits, so no consumer group's position moves.
    On SQS, peek calls `ReceiveMessage` with `VisibilityTimeout=0` and never
    `DeleteMessage`; SQS still counts the receive toward a redrive policy's
    `maxReceiveCount`, so queues with a redrive policy refuse peeks unless
    `allow_redrive_peek: true`. A `depth_<queue>` tool (SQS only) reads
    approximate visible, in-flight and delayed counts from
    `GetQueueAttributes`.
  * `publish_<queue>` (`put_<queue>` on IBM MQ; direction `write` or `both`):
    a write, so it only
    exists when `allow_write_operations: true`. The body is the tool's
    arguments as a JSON object, validated against the queue's `fields`.

Each call opens its own connection, does one bounded operation and closes
it (in a worker thread, so the event loop isn't blocked). There are no
background consumers and nothing outlives the call. Consuming for real
(acking a message off the queue) is not offered.

The broker client sits behind the small `QueueBroker` protocol so tests can
inject an in-memory fake, the same way `DbAdapter` takes a dialect. `pika`
is only imported inside `RabbitMqBroker`, `pymqi` inside `IbmMqBroker`,
`confluent_kafka` inside `KafkaBroker`, and `boto3` inside `SqsBroker`,
when a call is made.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, cast

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import QueueAdapterSettings, QueueSettings, queue_tool_suffix

logger = logging.getLogger("legacy2mcp.queue")

_FIELD_TYPE_TO_JSONSCHEMA = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "object": {"type": "object"},
    "array": {"type": "array"},
}


@dataclass(frozen=True)
class BrokerWording:
    """How one broker's two tools are named and described. IBM MQ's own
    vocabulary is browse (MQGMO_BROWSE_*) and put (MQPUT), so its tools use
    those words; the tool names stay `<adapter_id>_<verb>_<queue>` either way.

    Both descriptions are format strings taking {max_messages}, {queue} and
    {adapter_id}; the queue's own description is appended afterwards, so it
    can contain braces without breaking the format."""

    read_verb: str
    write_verb: str
    read_description: str
    write_description: str


_BROKER_WORDING = {
    "rabbitmq": BrokerWording(
        read_verb="peek",
        write_verb="publish",
        read_description=(
            "Look at up to {max_messages} message(s) waiting on queue '{queue}' "
            "(adapter: {adapter_id}) without removing them: each one is returned to "
            "the queue. Returning them is a requeue, so the broker marks them redelivered, "
            "and on a quorum queue with a delivery-limit each peek counts toward it (repeated "
            "peeks can dead-letter a message)."
        ),
        write_description="Publish one JSON message to queue '{queue}' (adapter: {adapter_id}).",
    ),
    "ibmmq": BrokerWording(
        read_verb="browse",
        write_verb="put",
        read_description=(
            "Browse up to {max_messages} message(s) on queue '{queue}' (adapter: "
            "{adapter_id}) without removing them: a browse reads through the queue "
            "manager's browse cursor, so every message stays on the queue in its order "
            "and nothing is marked redelivered. Each message's MQMD metadata (msg_id, "
            "correl_id, put_date, put_time, backout_count) comes back in headers."
        ),
        write_description=(
            "Put one JSON message on queue '{queue}' (adapter: {adapter_id}), outside a "
            "transaction (MQPMO_NO_SYNCPOINT)."
        ),
    ),
    "kafka": BrokerWording(
        read_verb="peek",
        write_verb="publish",
        read_description=(
            "Read the latest up to {max_messages} message(s) on topic '{queue}' (adapter: "
            "{adapter_id}) with a throwaway consumer that commits nothing, so no consumer "
            "group's position moves and every message stays on the topic. Each message's "
            "partition, offset, timestamp and key come back in headers."
        ),
        write_description="Publish one JSON message to topic '{queue}' (adapter: {adapter_id}).",
    ),
    "sqs": BrokerWording(
        read_verb="peek",
        write_verb="publish",
        read_description=(
            "Look at up to {max_messages} message(s) waiting on queue '{queue}' (adapter: "
            "{adapter_id}) without deleting them. SQS counts each receive toward the queue's "
            "redrive maxReceiveCount, so peeking a queue with a redrive policy can move "
            "messages to its dead-letter queue; messages already received come back marked "
            "redelivered."
        ),
        write_description="Publish one JSON message to queue '{queue}' (adapter: {adapter_id}).",
    ),
}


@dataclass
class QueueMessage:
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    # None when the broker has no such notion (an IBM MQ browse never
    # redelivers anything), so the field is left out of the tool's result.
    redelivered: bool | None = False
    # Set when the broker itself cut the body (IBM MQ answers a message over
    # max_body_bytes with a truncated one when MQGMO_ACCEPT_TRUNCATED_MSG is
    # set), not only when it exceeded max_body_bytes.
    truncated: bool = False


class QueueBroker(Protocol):
    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str | None:
        """Send one message to `queue`; return its message id, if any."""

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        """Return up to `max_messages` messages from `queue`, leaving all of them on it."""

    def close(self) -> None: ...


class QueueDepthBroker(QueueBroker, Protocol):
    supports_depth: bool

    def depth(self, queue: str) -> dict[str, Any]:
        """Return approximate message counts for `queue`."""


class RabbitMqBroker:
    """RabbitMQ through pika's BlockingConnection, one connection per call.
    The URL is read from the environment at call time, so `inspect` and
    tool listing work without broker credentials."""

    def __init__(self, settings: QueueAdapterSettings):
        self.settings = settings

    def _pika(self) -> Any:
        try:
            import pika
        except ImportError as exc:
            raise AdapterError(
                "The queue adapter needs pika: pip install 'legacy2mcp[queue]'"
            ) from exc
        return pika

    def _connect(self, pika: Any) -> Any:
        try:
            url = self.settings.resolve_url()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        try:
            params = pika.URLParameters(url)
        except Exception as exc:
            # Don't echo the URL: it carries the broker password.
            raise AdapterError(
                f"The broker URL in '{self.settings.url_env}' could not be parsed."
            ) from exc
        timeout = self.settings.timeout_seconds
        params.socket_timeout = timeout
        params.stack_timeout = timeout
        params.blocked_connection_timeout = timeout
        params.connection_attempts = 1
        try:
            return pika.BlockingConnection(params)
        except Exception as exc:
            raise AdapterError(
                f"Could not connect to the broker in '{self.settings.url_env}': "
                f"{type(exc).__name__}"
            ) from exc

    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str | None:
        pika = self._pika()
        message_id = uuid.uuid4().hex
        conn = self._connect(pika)
        try:
            channel = conn.channel()
            # Publisher confirms + mandatory: a message the broker can't route
            # (no such queue) raises instead of being dropped silently.
            channel.confirm_delivery()
            channel.basic_publish(
                exchange="",
                routing_key=queue,
                body=body,
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=2,
                    message_id=message_id,
                    headers=headers or None,
                ),
                mandatory=True,
            )
        except pika.exceptions.UnroutableError as exc:
            raise AdapterError(f"Queue '{queue}' does not exist on the broker.") from exc
        except pika.exceptions.AMQPError as exc:
            raise AdapterError(f"Publishing to queue '{queue}' failed: {exc!r}") from exc
        finally:
            _close_quietly(conn)
        return message_id

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        pika = self._pika()
        deadline = time.monotonic() + timeout_s
        conn = self._connect(pika)
        messages: list[QueueMessage] = []
        try:
            channel = conn.channel()
            last_tag = None
            try:
                while len(messages) < max_messages and time.monotonic() < deadline:
                    method, properties, body = channel.basic_get(queue=queue, auto_ack=False)
                    if method is None:
                        break  # the queue has no more ready messages
                    last_tag = method.delivery_tag
                    messages.append(
                        QueueMessage(
                            body=body or b"",
                            headers=_string_headers(getattr(properties, "headers", None)),
                            redelivered=bool(method.redelivered),
                        )
                    )
            finally:
                # Hand every taken message back, even after a partial failure.
                # (Closing the channel would requeue them too; this is explicit.)
                if last_tag is not None and channel.is_open:
                    channel.basic_nack(delivery_tag=last_tag, multiple=True, requeue=True)
        except pika.exceptions.ChannelClosedByBroker as exc:
            if exc.reply_code == 404:
                raise AdapterError(f"Queue '{queue}' does not exist on the broker.") from exc
            raise AdapterError(f"Peeking at queue '{queue}' failed: {exc!r}") from exc
        except pika.exceptions.AMQPError as exc:
            raise AdapterError(f"Peeking at queue '{queue}' failed: {exc!r}") from exc
        finally:
            _close_quietly(conn)
        return messages

    def close(self) -> None:
        return None  # nothing is held between calls


def _close_quietly(conn: Any) -> None:
    try:
        if conn.is_open:
            conn.close()
    except Exception:  # pragma: no cover - best effort; the broker requeues on disconnect anyway
        logger.debug("Closing the broker connection failed.", exc_info=True)


def _string_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    out = {}
    for key, value in headers.items():
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        out[str(key)] = value if isinstance(value, str) else str(value)
    return out


# MQ's coded character set id for UTF-8: the bodies this adapter puts are
# UTF-8 JSON, so the receiver is told that rather than the queue manager's.
_CCSID_UTF8 = 1208


def _mq_error(exc: Exception) -> str:
    """An MQI error as its reason mnemonic ('MQRC_NOT_AUTHORIZED'), or the
    exception type for anything that isn't an MQI error."""
    describe = getattr(exc, "errorAsString", None)
    if callable(describe):
        return str(describe())
    if getattr(exc, "reason", None) is not None:
        return f"MQRC {exc.reason}"  # type: ignore[attr-defined]
    return type(exc).__name__


def _reason_is(pymqi: Any, exc: Exception, name: str) -> bool:
    """Whether `exc` is that MQI reason code, compared by value so the
    adapter doesn't have to import pymqi at module level."""
    constant = getattr(pymqi.CMQC, name, None)
    return constant is not None and getattr(exc, "reason", None) == constant


def _hex_id(value: Any) -> str:
    if not value:
        return ""
    return bytes(value).hex()


def _md_text(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def _close_handle_quietly(handle: Any) -> None:
    try:
        handle.close()
    except Exception:  # pragma: no cover - a browse holds nothing to lose
        logger.debug("Closing the queue handle failed.", exc_info=True)


def _disconnect_quietly(conn: Any) -> None:
    try:
        conn.disconnect()
    except Exception:  # pragma: no cover - the queue manager drops the connection anyway
        logger.debug("Disconnecting from the queue manager failed.", exc_info=True)


class IbmMqBroker:
    """IBM MQ through pymqi's client bindings, one connection per call.

    The queue manager, channel and listener come from config; the user and
    password come from the environment variables named there, read at call
    time, so `inspect` and tool listing work without MQ credentials. Reading
    uses MQGMO_BROWSE_FIRST / MQGMO_BROWSE_NEXT, which leave every message on
    the queue, and writing uses MQPMO_NO_SYNCPOINT, so neither call starts a
    transaction and nothing is left uncommitted. `pymqi` is imported only
    when a call is made: it needs the MQ client libraries, so it is an
    optional extra (`pip install "legacy2mcp[ibmmq]"`).
    """

    def __init__(self, settings: QueueAdapterSettings):
        self.settings = settings

    # -- connection ---------------------------------------------------------

    def _pymqi(self) -> Any:
        try:
            import pymqi
        except ImportError as exc:
            raise AdapterError(
                "The IBM MQ queue adapter needs pymqi and the MQ client libraries: "
                "pip install 'legacy2mcp[ibmmq]'"
            ) from exc
        return pymqi

    def _env(self, name: str, what: str) -> str:
        value = os.environ.get(name)
        if not value:
            raise AdapterError(f"Environment variable '{name}' is not set (required for {what}).")
        return value

    def _connect(self, pymqi: Any) -> Any:
        settings = self.settings
        conn_info = settings.ibmmq_conn_info()
        try:
            user, password = settings.resolve_ibmmq_credentials()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        try:
            if settings.ssl_cipher_spec:
                return self._connect_tls(pymqi, conn_info, user, password)
            return pymqi.connect(settings.queue_manager, settings.channel, conn_info, user, password)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(
                f"Could not connect to queue manager '{settings.queue_manager}' on {conn_info} "
                f"over channel '{settings.channel}': {_mq_error(exc)}"
            ) from exc

    def _connect_tls(
        self, pymqi: Any, conn_info: str, user: str | None, password: str | None
    ) -> Any:
        """A client connection whose MQCD carries the channel's SSLCIPH, so
        the MQI call itself negotiates TLS."""
        settings = self.settings
        cd = pymqi.CD()
        # pymqi packs these with struct, which refuses str.
        cd.ChannelName = settings.channel.encode("utf-8")  # type: ignore[union-attr]
        cd.ConnectionName = conn_info.encode("utf-8")
        cd.ChannelType = pymqi.CMQC.MQCHT_CLNTCONN
        cd.TransportType = pymqi.CMQC.MQXPT_TCP
        cd.SSLCipherSpec = settings.ssl_cipher_spec.encode("ascii")  # type: ignore[union-attr]
        sco = pymqi.SCO()
        if settings.ssl_key_repository_env:
            sco.KeyRepository = self._env(
                settings.ssl_key_repository_env, "the MQ key repository"
            ).encode("utf-8")
        qmgr = pymqi.QueueManager(None)
        kwargs: dict[str, Any] = {"cd": cd, "sco": sco}
        if user:
            kwargs["user"] = user
            kwargs["password"] = password or ""
        qmgr.connect_with_options(settings.queue_manager, **kwargs)
        return qmgr

    @staticmethod
    def _open_error(pymqi: Any, queue: str, exc: Exception) -> AdapterError:
        if _reason_is(pymqi, exc, "MQRC_UNKNOWN_OBJECT_NAME"):
            return AdapterError(f"Queue '{queue}' does not exist on the queue manager.")
        if _reason_is(pymqi, exc, "MQRC_NOT_AUTHORIZED"):
            return AdapterError(f"Not authorized to open queue '{queue}'.")
        return AdapterError(f"Opening queue '{queue}' failed: {_mq_error(exc)}")

    # -- write --------------------------------------------------------------

    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str:
        pymqi = self._pymqi()
        conn = self._connect(pymqi)
        try:
            try:
                handle = pymqi.Queue(conn, queue, pymqi.CMQC.MQOO_OUTPUT)
            except pymqi.MQMIError as exc:
                raise self._open_error(pymqi, queue, exc) from exc
            try:
                md = pymqi.MD()
                md.Format = pymqi.CMQC.MQFMT_STRING
                md.CodedCharSetId = _CCSID_UTF8
                md.MsgId = pymqi.CMQC.MQMI_NONE  # the queue manager assigns one
                md.CorrelId = pymqi.CMQC.MQCI_NONE
                pmo = pymqi.PMO()
                # One message, outside a transaction: no MQCMIT to forget.
                pmo.Options = pymqi.CMQC.MQPMO_NO_SYNCPOINT
                try:
                    handle.put(body, md, pmo)
                except pymqi.MQMIError as exc:
                    if _reason_is(pymqi, exc, "MQRC_Q_FULL"):
                        raise AdapterError(f"Queue '{queue}' is full.") from exc
                    raise AdapterError(
                        f"Putting a message on queue '{queue}' failed: {_mq_error(exc)}"
                    ) from exc
                return _hex_id(md.MsgId)
            finally:
                _close_handle_quietly(handle)
        finally:
            _disconnect_quietly(conn)

    # -- read ---------------------------------------------------------------

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        pymqi = self._pymqi()
        conn = self._connect(pymqi)
        try:
            try:
                handle = pymqi.Queue(conn, queue, pymqi.CMQC.MQOO_BROWSE)
            except pymqi.MQMIError as exc:
                raise self._open_error(pymqi, queue, exc) from exc
            try:
                return self._browse(pymqi, handle, queue, max_messages, timeout_s)
            finally:
                _close_handle_quietly(handle)
        finally:
            _disconnect_quietly(conn)

    def _browse(
        self, pymqi: Any, handle: Any, queue: str, max_messages: int, timeout_s: float
    ) -> list[QueueMessage]:
        md = pymqi.MD()
        md.MsgId = pymqi.CMQC.MQMI_NONE
        md.CorrelId = pymqi.CMQC.MQCI_NONE
        gmo = pymqi.GMO()
        # A GMO matches on MsgId and CorrelId by default, which would only ever
        # find the empty message id set above: browse every message instead.
        gmo.MatchOptions = pymqi.CMQC.MQMO_NONE
        wait_ms = max(1, int(timeout_s * 1000)) if timeout_s > 0 else 0
        messages: list[QueueMessage] = []
        first = True
        while len(messages) < max_messages:
            gmo.Options = (
                (pymqi.CMQC.MQGMO_BROWSE_FIRST if first else pymqi.CMQC.MQGMO_BROWSE_NEXT)
                | pymqi.CMQC.MQGMO_ACCEPT_TRUNCATED_MSG
                | pymqi.CMQC.MQGMO_FAIL_IF_QUIESCING
            )
            if first and wait_ms:
                # Only the first browse waits, so an empty queue answers after
                # timeout_seconds instead of at once; the rest would only wait
                # again for a message that isn't there.
                gmo.Options |= pymqi.CMQC.MQGMO_WAIT
                gmo.WaitInterval = wait_ms
            try:
                body = handle.get(self.settings.max_body_bytes, md, gmo)
            except pymqi.MQMIError as exc:
                if _reason_is(pymqi, exc, "MQRC_NO_MSG_AVAILABLE"):
                    break  # the browse cursor reached the end of the queue
                if _reason_is(pymqi, exc, "MQRC_TRUNCATED_MSG_ACCEPTED"):
                    # pymqi raises the accepted, truncated body as a warning.
                    messages.append(self._message(md, getattr(exc, "message", b""), True))
                    first = False
                    continue
                raise AdapterError(f"Browsing queue '{queue}' failed: {_mq_error(exc)}") from exc
            messages.append(self._message(md, body))
            first = False
        return messages

    @staticmethod
    def _message(md: Any, body: Any, truncated: bool = False) -> QueueMessage:
        return QueueMessage(
            body=body or b"",
            headers={
                "msg_id": _hex_id(getattr(md, "MsgId", None)),
                "correl_id": _hex_id(getattr(md, "CorrelId", None)),
                "put_date": _md_text(getattr(md, "PutDate", None)),
                "put_time": _md_text(getattr(md, "PutTime", None)),
                "user_identifier": _md_text(getattr(md, "UserIdentifier", None)),
                "backout_count": str(getattr(md, "BackoutCount", 0)),
            },
            truncated=truncated,
            # A browse never redelivers a message, so there is nothing to report.
            redelivered=None,
        )

    def close(self) -> None:
        return None  # nothing is held between calls


# librdkafka's own limits for the timeouts set from timeout_seconds.
_KAFKA_SOCKET_TIMEOUT_MS = (10, 300_000)
_KAFKA_SETUP_TIMEOUT_MS = (1_000, 2_147_483_647)


def _clamp(value: int, bounds: tuple[int, int]) -> int:
    return min(max(value, bounds[0]), bounds[1])


def _kafka_error(error: Any) -> str:
    """A Kafka error as its code name ('_TRANSPORT', 'TOPIC_AUTHORIZATION_FAILED').
    The error's text is left out: librdkafka puts broker addresses in it."""
    wrapped = getattr(error, "args", None)
    if wrapped and callable(getattr(wrapped[0], "name", None)):
        error = wrapped[0]  # a KafkaException wraps a KafkaError
    name = getattr(error, "name", None)
    if callable(name):
        return str(name())
    return type(error).__name__


def _kafka_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


class _KafkaLog:
    """Where librdkafka's own log lines go: the `legacy2mcp.queue` logger at
    debug level, with every bootstrap server replaced by `<bootstrap>`.
    Without it librdkafka writes them to stderr, broker addresses included.
    confluent-kafka calls `log(level, "%s [%s] %s", facility, name, message)`."""

    def __init__(self, bootstrap: str):
        names = set()
        for server in bootstrap.split(","):
            server = server.strip()
            if server:
                names.add(server)
                host = server.rsplit(":", 1)[0] if ":" in server else server
                if host:
                    names.add(host)
        # Longest first, so "kafka:9092" is replaced before "kafka".
        self._names = sorted(names, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for name in self._names:
            text = text.replace(name, "<bootstrap>")
        return text

    def log(self, level: int, msg: str, *args: Any) -> None:
        try:
            text = msg % args if args else msg
        except (TypeError, ValueError):
            text = " ".join([msg, *map(str, args)])
        logger.debug("librdkafka: %s", self.redact(text))


class KafkaBroker:
    """Kafka through confluent-kafka (librdkafka), one client per call.

    Each queue `name` is a topic. The bootstrap servers come from the
    environment variable named in `url_env`, and with a SASL_* security
    protocol the user and password from `user_env` / `password_env`, all read
    at call time, so `inspect` and tool listing work without them.

    Peek never joins a consumer group and never commits: the consumer has a
    random `group.id` (librdkafka wants one), auto commit off, and is
    `assign()`ed each partition at `max(low, high - max_messages)` read from
    the watermarks, so no rebalance happens and no group offsets are stored.
    It polls until every partition reaches the high watermark it started from
    (or the timeout), then returns the newest `max_messages` across
    partitions. Publish waits for the broker's acknowledgement (`acks=all`).
    Neither call creates a topic. `confluent_kafka` is imported only when a
    call is made (`pip install "legacy2mcp[kafka]"`).
    """

    def __init__(self, settings: QueueAdapterSettings):
        self.settings = settings

    # -- connection ---------------------------------------------------------

    def _kafka(self) -> Any:
        try:
            import confluent_kafka
        except ImportError as exc:
            raise AdapterError(
                "The Kafka queue adapter needs confluent-kafka: pip install 'legacy2mcp[kafka]'"
            ) from exc
        return confluent_kafka

    def _client_config(self) -> tuple[dict[str, Any], _KafkaLog]:
        settings = self.settings
        try:
            bootstrap = settings.resolve_kafka_bootstrap()
            credentials = settings.resolve_kafka_credentials()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        timeout_ms = int(settings.timeout_seconds * 1000)
        config: dict[str, Any] = {
            "bootstrap.servers": bootstrap,
            "client.id": "legacy2mcp",
            "security.protocol": settings.kafka_security_protocol(),
            "socket.timeout.ms": _clamp(timeout_ms, _KAFKA_SOCKET_TIMEOUT_MS),
            "socket.connection.setup.timeout.ms": _clamp(timeout_ms, _KAFKA_SETUP_TIMEOUT_MS),
            # Never create a topic, even on a broker with auto.create.topics.enable.
            "allow.auto.create.topics": False,
        }
        if credentials is not None:
            config["sasl.mechanism"] = settings.sasl_mechanism
            config["sasl.username"], config["sasl.password"] = credentials
        return config, _KafkaLog(bootstrap)

    def _client_error(self, what: str, exc: Exception) -> AdapterError:
        # Name the env var, never the bootstrap servers or the password.
        return AdapterError(
            f"{what} the Kafka brokers in '{self.settings.url_env}' failed: {_kafka_error(exc)}"
        )

    @staticmethod
    def _remaining(deadline: float) -> float:
        return max(0.0, deadline - time.monotonic())

    def _topic_partitions(self, client: Any, ck: Any, topic: str, deadline: float) -> list[int]:
        """The topic's partition ids from cluster metadata; a topic that isn't
        there is an error, and is never created."""
        try:
            metadata = client.list_topics(topic, timeout=self._remaining(deadline))
        except ck.KafkaException as exc:
            raise self._client_error("Reading metadata from", exc) from exc
        found = metadata.topics.get(topic)
        error = getattr(found, "error", None) if found is not None else None
        if found is None or (
            error is not None and error.code() == ck.KafkaError.UNKNOWN_TOPIC_OR_PART
        ):
            raise AdapterError(f"Topic '{topic}' does not exist on the broker.")
        if error is not None:
            raise AdapterError(f"Reading metadata for topic '{topic}' failed: {_kafka_error(error)}")
        if not found.partitions:
            raise AdapterError(f"Topic '{topic}' does not exist on the broker.")
        return sorted(found.partitions)

    # -- write --------------------------------------------------------------

    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str:
        ck = self._kafka()
        timeout = self.settings.timeout_seconds
        deadline = time.monotonic() + timeout
        config, log = self._client_config()
        config.update(
            {
                "acks": "all",
                # A message not acknowledged in time fails, rather than being
                # retried in the background after this call has returned.
                "message.timeout.ms": max(1, int(timeout * 1000)),
                "request.timeout.ms": max(1, int(timeout * 1000)),
            }
        )
        try:
            producer = ck.Producer(config, logger=log)
        except Exception as exc:
            raise self._client_error("Creating a producer for", exc) from exc
        self._topic_partitions(producer, ck, queue, deadline)
        outcome: dict[str, Any] = {}

        def on_delivery(err: Any, msg: Any) -> None:
            outcome["error"] = err
            outcome["message"] = msg

        try:
            producer.produce(
                queue,
                value=body,
                headers=list(headers.items()) or None,
                on_delivery=on_delivery,
            )
            remaining = producer.flush(self._remaining(deadline))
        except (ck.KafkaException, BufferError) as exc:
            raise AdapterError(f"Publishing to topic '{queue}' failed: {_kafka_error(exc)}") from exc
        if remaining or "message" not in outcome:
            # Drop what is still queued, so it isn't sent after this call returns.
            _purge_quietly(producer)
            raise AdapterError(
                f"Publishing to topic '{queue}' was not acknowledged within {timeout:g}s; "
                "the message may or may not have been written."
            )
        if outcome["error"] is not None:
            raise AdapterError(
                f"Publishing to topic '{queue}' failed: {_kafka_error(outcome['error'])}"
            )
        message = outcome["message"]
        return f"{message.partition()}:{message.offset()}"

    # -- read ---------------------------------------------------------------

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        ck = self._kafka()
        deadline = time.monotonic() + timeout_s
        config, log = self._client_config()
        config.update(
            {
                # librdkafka needs a group id even for assign(); a fresh one
                # per call, never joined and never committed to.
                "group.id": f"legacy2mcp-peek-{uuid.uuid4().hex}",
                "enable.auto.commit": False,
                "enable.auto.offset.store": False,
                "auto.offset.reset": "earliest",
                # Lets a partition whose last offsets are transaction markers
                # or compacted away count as read to the end.
                "enable.partition.eof": True,
            }
        )
        try:
            consumer = ck.Consumer(config, logger=log)
        except Exception as exc:
            raise self._client_error("Creating a consumer for", exc) from exc
        try:
            return self._read_latest(consumer, ck, queue, max_messages, deadline)
        except ck.KafkaException as exc:
            raise AdapterError(f"Peeking at topic '{queue}' failed: {_kafka_error(exc)}") from exc
        finally:
            _close_consumer_quietly(consumer)

    def _read_latest(
        self, consumer: Any, ck: Any, topic: str, max_messages: int, deadline: float
    ) -> list[QueueMessage]:
        high_marks: dict[int, int] = {}
        assignment = []
        for partition in self._topic_partitions(consumer, ck, topic, deadline):
            try:
                low, high = consumer.get_watermark_offsets(
                    ck.TopicPartition(topic, partition),
                    timeout=self._remaining(deadline),
                    cached=False,
                )
            except ck.KafkaException as exc:
                raise self._client_error("Reading offsets from", exc) from exc
            start = max(low, high - max_messages)
            if start < high:  # an empty partition has nothing to read
                high_marks[partition] = high
                assignment.append(ck.TopicPartition(topic, partition, start))
        if not assignment:
            return []
        consumer.assign(assignment)
        pending = set(high_marks)
        found = []
        while pending:
            wait = self._remaining(deadline)
            if wait <= 0:
                break
            msg = consumer.poll(min(wait, 1.0))
            if msg is None:
                continue
            error = msg.error()
            partition = msg.partition()
            if error is not None:
                if error.code() == ck.KafkaError._PARTITION_EOF:
                    pending.discard(partition)
                    continue
                raise AdapterError(f"Peeking at topic '{topic}' failed: {_kafka_error(error)}")
            high = high_marks.get(partition)
            if high is None:
                continue
            offset = msg.offset()
            if offset < high:  # later arrivals are past the snapshot: left out
                found.append(msg)
            if offset + 1 >= high:
                pending.discard(partition)
        found.sort(key=lambda m: (m.timestamp()[1], m.partition(), m.offset()))
        return [self._message(m) for m in found[-max_messages:]]

    @staticmethod
    def _message(msg: Any) -> QueueMessage:
        headers = {_kafka_text(k): _kafka_text(v) for k, v in (msg.headers() or [])}
        # Kafka's own metadata wins over a message header of the same name.
        headers["partition"] = str(msg.partition())
        headers["offset"] = str(msg.offset())
        timestamp_type, timestamp_ms = msg.timestamp()
        if timestamp_type and timestamp_ms is not None and timestamp_ms >= 0:
            headers["timestamp"] = (
                datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
        key = msg.key()
        if key is not None:
            headers["key"] = _kafka_text(key)
        return QueueMessage(
            body=msg.value() or b"",
            headers=headers,
            # Kafka has no redelivery: a read moves no message and marks none.
            redelivered=None,
        )

    def close(self) -> None:
        return None  # nothing is held between calls


def _purge_quietly(producer: Any) -> None:
    try:
        producer.purge()
        producer.flush(0)
    except Exception as exc:  # pragma: no cover - best effort; the error is raised anyway
        # The code name only: librdkafka's error text names brokers.
        logger.debug("Purging the Kafka producer failed: %s", _kafka_error(exc))


def _close_consumer_quietly(consumer: Any) -> None:
    # With enable.auto.commit off, close() commits nothing; the consumer never
    # joined its group, so there is nothing to leave either.
    try:
        consumer.close()
    except Exception as exc:  # pragma: no cover - best effort; nothing was committed
        logger.debug("Closing the Kafka consumer failed: %s", _kafka_error(exc))



def _int_attr(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _sqs_message_headers(attributes: Any) -> dict[str, str]:
    if not isinstance(attributes, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in attributes.items():
        if not isinstance(value, dict):
            continue
        raw = value.get("StringValue")
        if raw is None:
            raw = value.get("BinaryValue")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        out[str(key)] = "" if raw is None else str(raw)
    return out


_SQS_MISSING_QUEUE_CODES = frozenset(
    {"AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"}
)


class SqsBroker:
    """Amazon SQS through boto3, one client per call.

    Queue URLs come only from config (`queues[].url`); `ListQueues` is never
    called and no tool takes a queue name or URL. Credentials come from the
    standard AWS chain unless `access_key_id_env` / `secret_access_key_env`
    (and optionally `session_token_env`) name environment variables, read at
    call time so `inspect` and tool listing work without them. `boto3` is
    imported only when a call is made (`pip install "legacy2mcp[queue-sqs]"`).
    """

    supports_depth = True

    def __init__(self, settings: QueueAdapterSettings):
        self.settings = settings
        self._queues: dict[str, QueueSettings] = {q.name: q for q in settings.queues}

    def _queue(self, queue: str) -> QueueSettings:
        entry = self._queues.get(queue)
        if entry is None or not entry.url:
            raise AdapterError(f"Queue '{queue}' is not configured on this adapter.")
        return entry

    def _boto3(self) -> Any:
        try:
            import boto3
        except ImportError as exc:
            raise AdapterError(
                "The SQS queue adapter needs boto3: pip install 'legacy2mcp[queue-sqs]'"
            ) from exc
        return boto3

    def _make_client(self) -> Any:
        boto3 = self._boto3()
        try:
            from botocore.config import Config
        except ImportError as exc:
            raise AdapterError(
                "The SQS queue adapter needs boto3: pip install 'legacy2mcp[queue-sqs]'"
            ) from exc
        try:
            access_key, secret_key, session_token = self.settings.resolve_sqs_credentials()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc
        kwargs: dict[str, Any] = {}
        if self.settings.region:
            kwargs["region_name"] = self.settings.region
        if access_key is not None and secret_key is not None:
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
        if session_token is not None:
            kwargs["aws_session_token"] = session_token
        timeout = self.settings.timeout_seconds
        config = Config(
            connect_timeout=timeout,
            read_timeout=timeout,
            retries={"max_attempts": 1},
        )
        try:
            return boto3.client("sqs", config=config, **kwargs)
        except Exception as exc:
            # Name the failure, never a credential value.
            raise AdapterError(
                f"Could not create the SQS client: {type(exc).__name__}. Set region (or "
                "AWS_REGION) and credentials via the AWS chain or the configured env vars."
            ) from exc

    def _call(self, queue: str, operation: str, func: Any) -> Any:
        try:
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:
            raise AdapterError(
                "The SQS queue adapter needs boto3: pip install 'legacy2mcp[queue-sqs]'"
            ) from exc
        try:
            return func()
        except ClientError as exc:
            error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
            code = str(error.get("Code", "ClientError"))
            if code in _SQS_MISSING_QUEUE_CODES:
                raise AdapterError(f"Queue '{queue}' does not exist.") from exc
            detail = str(error.get("Message", "")).strip()
            message = f"SQS {operation} for queue '{queue}' failed: {code}"
            if detail:
                message += f" ({detail[:200]})"
            raise AdapterError(message) from exc
        except BotoCoreError as exc:
            raise AdapterError(
                f"SQS {operation} for queue '{queue}' failed: {type(exc).__name__}"
            ) from exc

    def depth(self, queue: str) -> dict[str, Any]:
        entry = self._queue(queue)
        client = self._make_client()
        response = self._call(
            queue,
            "depth",
            lambda: client.get_queue_attributes(
                QueueUrl=entry.url,
                AttributeNames=[
                    "ApproximateNumberOfMessages",
                    "ApproximateNumberOfMessagesNotVisible",
                    "ApproximateNumberOfMessagesDelayed",
                ],
            ),
        )
        attributes = response.get("Attributes") or {}
        return {
            "visible": _int_attr(attributes.get("ApproximateNumberOfMessages")),
            "in_flight": _int_attr(attributes.get("ApproximateNumberOfMessagesNotVisible")),
            "delayed": _int_attr(attributes.get("ApproximateNumberOfMessagesDelayed")),
            "approximate": True,
        }

    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str | None:
        entry = self._queue(queue)
        try:
            message_body = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError(f"Message for queue '{queue}' is not valid UTF-8.") from exc
        client = self._make_client()
        response = self._call(
            queue,
            "publish",
            lambda: client.send_message(QueueUrl=entry.url, MessageBody=message_body),
        )
        return response.get("MessageId")

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        entry = self._queue(queue)
        limit = min(max_messages, 10)
        client = self._make_client()
        if not entry.allow_redrive_peek:
            response = self._call(
                queue,
                "peek",
                lambda: client.get_queue_attributes(
                    QueueUrl=entry.url, AttributeNames=["RedrivePolicy"]
                ),
            )
            if (response.get("Attributes") or {}).get("RedrivePolicy"):
                raise AdapterError(
                    f"Queue '{queue}' has a redrive policy; SQS counts a peek toward "
                    "maxReceiveCount and can move messages to its dead-letter queue. "
                    "Set allow_redrive_peek: true on this queue to allow peeking it."
                )
        response = self._call(
            queue,
            "peek",
            lambda: client.receive_message(
                QueueUrl=entry.url,
                MaxNumberOfMessages=limit,
                VisibilityTimeout=0,
                MessageSystemAttributeNames=["ApproximateReceiveCount"],
                MessageAttributeNames=["All"],
            ),
        )
        messages: list[QueueMessage] = []
        for raw in response.get("Messages") or []:
            attributes = raw.get("Attributes") or {}
            receive_count = _int_attr(attributes.get("ApproximateReceiveCount")) or 1
            messages.append(
                QueueMessage(
                    body=str(raw.get("Body", "")).encode("utf-8"),
                    headers=_sqs_message_headers(raw.get("MessageAttributes")),
                    redelivered=receive_count > 1,
                )
            )
        return messages[:limit]

    def close(self) -> None:
        return None  # nothing is held between calls


def build_broker(settings: QueueAdapterSettings) -> QueueBroker:
    if settings.broker == "rabbitmq":
        return RabbitMqBroker(settings)
    if settings.broker == "ibmmq":
        return IbmMqBroker(settings)
    if settings.broker == "kafka":
        return KafkaBroker(settings)
    if settings.broker == "sqs":
        return SqsBroker(settings)
    raise ValueError(f"Unsupported queue broker: '{settings.broker}'")


class QueueAdapter(BaseAdapter):
    adapter_type = "queue"

    def __init__(
        self, adapter_id: str, settings: QueueAdapterSettings, broker: QueueBroker | None = None
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.wording = _BROKER_WORDING[settings.broker]
        self.broker = broker or build_broker(settings)
        # tool name -> ("depth" | "peek" | "publish", queue settings)
        self._tool_index: dict[str, tuple[str, QueueSettings]] = {}

    def _tool_name(self, action: str, queue: QueueSettings) -> str:
        if action == "depth":
            verb = "depth"
        elif action == "peek":
            verb = self.wording.read_verb
        else:
            verb = self.wording.write_verb
        return f"{self.adapter_id}_{verb}_{queue_tool_suffix(queue.name)}"

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        for queue in self.settings.queues:
            if queue.direction in ("read", "both"):
                if getattr(self.broker, "supports_depth", False):
                    tools.append(self._depth_tool(queue))
                if queue.peek:
                    tools.append(self._peek_tool(queue))
                else:
                    logger.info(
                        "Skipping peek tool for queue '%s' on adapter '%s': peek is false.",
                        queue.name,
                        self.adapter_id,
                    )
            if queue.direction in ("write", "both"):
                if self.settings.allow_write_operations:
                    tools.append(self._publish_tool(queue))
                else:
                    logger.info(
                        "Skipping publish tool for queue '%s' on adapter '%s': publishing is a "
                        "write and allow_write_operations is false.",
                        queue.name,
                        self.adapter_id,
                    )
        return tools

    def _metadata(self, queue: QueueSettings, operation: str, write: bool) -> dict[str, Any]:
        return {
            "adapter_type": "queue",
            "adapter_id": self.adapter_id,
            "broker": self.settings.broker,
            "queue_name": queue.name,
            "queue_operation": operation,
            "write": write,
            "side_effect": "write" if write else "read",
        }

    def _depth_tool(self, queue: QueueSettings) -> ToolDefinition:
        name = self._tool_name("depth", queue)
        self._tool_index[name] = ("depth", queue)
        return ToolDefinition(
            name=name,
            description=(
                f"Approximate message counts for queue '{queue.name}' (adapter: "
                f"{self.adapter_id}): visible, in-flight and delayed. No messages are read "
                f"or removed. {queue.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "visible": {"type": "integer"},
                    "in_flight": {"type": "integer"},
                    "delayed": {"type": "integer"},
                    "approximate": {"type": "boolean"},
                },
            },
            metadata=self._metadata(queue, "depth", write=False),
        )

    def _peek_tool(self, queue: QueueSettings) -> ToolDefinition:
        name = self._tool_name("peek", queue)
        self._tool_index[name] = ("peek", queue)
        return ToolDefinition(
            name=name,
            description=(
                self.wording.read_description.format(
                    max_messages=queue.max_messages,
                    queue=queue.name,
                    adapter_id=self.adapter_id,
                )
                + " "
                + queue.description
            ).strip(),
            input_schema={
                "type": "object",
                "properties": {
                    "max_messages": {"type": "integer", "minimum": 1, "maximum": queue.max_messages}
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
            metadata=self._metadata(queue, self.wording.read_verb, write=False),
        )

    def _publish_tool(self, queue: QueueSettings) -> ToolDefinition:
        name = self._tool_name("publish", queue)
        self._tool_index[name] = ("publish", queue)
        properties: dict[str, Any] = {}
        for f in queue.fields:
            schema = dict(_FIELD_TYPE_TO_JSONSCHEMA[f.type])
            if f.description:
                schema["description"] = f.description
            properties[f.name] = schema
        return ToolDefinition(
            name=name,
            description=(
                self.wording.write_description.format(
                    queue=queue.name, adapter_id=self.adapter_id
                )
                + " "
                + queue.description
            ).strip(),
            input_schema={
                "type": "object",
                "properties": properties,
                "required": [f.name for f in queue.fields if f.required],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {"published": {"type": "boolean"}, "message_id": {"type": "string"}},
            },
            metadata=self._metadata(queue, self.wording.write_verb, write=True),
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        kind, queue = self._tool_index[tool_name]
        try:
            if kind == "depth":
                return await asyncio.to_thread(self._depth, queue)
            if kind == "peek":
                return await asyncio.to_thread(self._peek, queue, arguments)
            return await asyncio.to_thread(self._publish, queue, arguments)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(f"Queue error on tool '{tool_name}': {exc!r}") from exc

    def _depth(self, queue: QueueSettings) -> dict[str, Any]:
        return cast(QueueDepthBroker, self.broker).depth(queue.name)

    def _publish(self, queue: QueueSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(arguments, separators=(",", ":")).encode("utf-8")
        if len(body) > self.settings.max_body_bytes:
            raise AdapterError(
                f"Message for queue '{queue.name}' is {len(body)} bytes, over max_body_bytes "
                f"({self.settings.max_body_bytes})."
            )
        message_id = self.broker.publish(queue.name, body, {})
        return {"published": True, "message_id": message_id}

    def _peek(self, queue: QueueSettings, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = min(arguments.get("max_messages", queue.max_messages), queue.max_messages)
        found = self.broker.peek(queue.name, limit, self.settings.timeout_seconds)[:limit]
        messages = [self._message_view(m) for m in found]
        return {
            "messages": messages,
            "count": len(messages),
            # Hit the limit, so more may be waiting.
            "truncated": len(messages) >= limit,
        }

    def _message_view(self, message: QueueMessage) -> dict[str, Any]:
        raw = message.body
        # A broker can also report that it cut the body itself: IBM MQ answers
        # a message over max_body_bytes with a truncated one rather than an
        # error when MQGMO_ACCEPT_TRUNCATED_MSG is set.
        truncated = message.truncated or len(raw) > self.settings.max_body_bytes
        text = raw[: self.settings.max_body_bytes].decode("utf-8", errors="replace")
        body: Any = text
        if not truncated:
            try:
                body = json.loads(text)
            except ValueError:
                pass  # not JSON: return it as text
        view: dict[str, Any] = {"body": body, "headers": message.headers}
        if message.redelivered is not None:
            view["redelivered"] = message.redelivered
        if truncated:
            view["body_truncated"] = True
        return view

    def close(self) -> None:
        self.broker.close()
