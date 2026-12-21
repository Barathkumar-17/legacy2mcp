"""JMS adapter tests. No broker or stomp.py needed: the adapter runs against
an in-memory JmsBroker, and StompBroker against a fake stomp module that
records calls and drives its listener."""

from __future__ import annotations

import json
import sys
import time
import types

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters import jms_adapter
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.jms_adapter import JmsAdapter, JmsMessage, StompBroker
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    JmsAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter


class FakeBroker:
    """In-memory broker. Browsing hands back copies and marks the originals
    redelivered, the way a client-ack subscription closed without ACKs does."""

    def __init__(self, destinations: dict[str, list[JmsMessage]] | None = None):
        self.destinations = destinations if destinations is not None else {}
        self.sent: list[tuple[str, bytes]] = []
        self.browses: list[tuple[str, int, float]] = []
        self.closed = False

    def send(self, destination, body):
        self.sent.append((destination, body))
        self.destinations.setdefault(destination, []).append(JmsMessage(body=body))

    def browse(self, destination, max_messages, timeout_s):
        self.browses.append((destination, max_messages, timeout_s))
        taken = self.destinations.get(destination, [])[:max_messages]
        out = [JmsMessage(m.body, dict(m.headers), m.redelivered) for m in taken]
        for message in taken:
            message.redelivered = True
        return out

    def close(self):
        self.closed = True


ORDER_EVENTS = {
    "name": "order-events",
    "kind": "queue",
    "direction": "both",
    "max_messages": 5,
    "description": "Order status changes.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}
TOPIC_EVENTS = {
    "name": "events",
    "kind": "topic",
    "direction": "write",
    "description": "Broadcast events.",
    "fields": [{"name": "kind", "type": "string", "required": True}],
}


def _settings(**overrides) -> JmsAdapterSettings:
    config = {"url_env": "ORDERS_JMS_URL", "destinations": [ORDER_EVENTS]}
    config.update(overrides)
    return JmsAdapterSettings.model_validate(config)


def _app(tmp_path, broker, authorization=None, **overrides) -> Legacy2McpApp:
    config = {"url_env": "ORDERS_JMS_URL", "destinations": [ORDER_EVENTS]}
    config.update(overrides)
    app_config = Legacy2McpConfig(
        server=ServerConfig(name="jms"),
        adapters=[
            AdapterConfig(id="orders_jms", type="jms", config=config, authorization=authorization)
        ],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    original = jms_adapter.build_broker
    jms_adapter.build_broker = lambda settings: broker
    try:
        return Legacy2McpApp(app_config)
    finally:
        jms_adapter.build_broker = original


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- tools/list ---------------------------------------------------------------


def test_writes_off_exposes_only_browse_for_queues():
    adapter = JmsAdapter("orders_jms", _settings(), broker=FakeBroker())
    assert [tool.name for tool in adapter.discover_tools()] == [
        "orders_jms_browse_order_events"
    ]


def test_writes_on_adds_send_for_queues_and_topics():
    destinations = [
        ORDER_EVENTS,
        {"name": "audit.log", "direction": "read"},
        {"name": "commands", "direction": "write"},
        TOPIC_EVENTS,
    ]
    adapter = JmsAdapter(
        "orders_jms",
        _settings(allow_write_operations=True, destinations=destinations),
        broker=FakeBroker(),
    )
    assert [tool.name for tool in adapter.discover_tools()] == [
        "orders_jms_browse_order_events",
        "orders_jms_send_order_events",
        "orders_jms_browse_audit_log",
        "orders_jms_send_commands",
        "orders_jms_send_events",
    ]


def test_write_only_destination_has_no_tool_while_writes_are_off():
    adapter = JmsAdapter(
        "orders_jms",
        _settings(destinations=[{"name": "commands", "direction": "write"}]),
        broker=FakeBroker(),
    )
    assert adapter.discover_tools() == []


def test_no_tool_takes_a_destination_name():
    adapter = JmsAdapter(
        "orders_jms", _settings(allow_write_operations=True), broker=FakeBroker()
    )
    browse, send = adapter.discover_tools()

    assert browse.input_schema == {
        "type": "object",
        "properties": {"max_messages": {"type": "integer", "minimum": 1, "maximum": 5}},
        "additionalProperties": False,
    }
    assert send.input_schema == {
        "type": "object",
        "properties": {"orderId": {"type": "integer"}, "status": {"type": "string"}},
        "required": ["orderId"],
        "additionalProperties": False,
    }
    assert browse.metadata["side_effect"] == "read" and browse.metadata["write"] is False
    assert send.metadata["side_effect"] == "write" and send.metadata["write"] is True
    assert browse.metadata["destination_kind"] == "queue"
    assert browse.metadata["destination_name"] == "order-events"


def test_browse_false_drops_the_browse_tool_but_keeps_send():
    destinations = [{**ORDER_EVENTS, "browse": False}]
    adapter = JmsAdapter(
        "orders_jms", _settings(allow_write_operations=True, destinations=destinations), broker=FakeBroker()
    )
    assert [tool.name for tool in adapter.discover_tools()] == [
        "orders_jms_send_order_events"
    ]


def test_browse_description_warns_about_requeue():
    [browse] = JmsAdapter("orders_jms", _settings(), broker=FakeBroker()).discover_tools()
    assert "requeued" in browse.description
    assert "redelivered" in browse.description
    assert "delivery limit" in browse.description
    assert browse.description.endswith("Order status changes.")


def test_topic_description_names_the_topic():
    adapter = JmsAdapter(
        "orders_jms",
        _settings(allow_write_operations=True, destinations=[TOPIC_EVENTS]),
        broker=FakeBroker(),
    )
    [send] = adapter.discover_tools()
    assert "JMS topic 'events'" in send.description


async def test_describe_capabilities_labels_send_as_a_write(tmp_path):
    app = _app(tmp_path, FakeBroker(), allow_write_operations=True)
    caps = await _call(app, "describe_capabilities", {})
    by_name = {tool["name"]: tool for tool in caps["tools"]}
    assert by_name["orders_jms_send_order_events"]["side_effect"] == "write"
    assert by_name["orders_jms_browse_order_events"]["side_effect"] == "read"


def test_build_adapter_makes_a_jms_adapter():
    adapter = build_adapter(
        AdapterConfig(id="mq", type="jms", config={"url_env": "X", "destinations": [ORDER_EVENTS]})
    )
    assert isinstance(adapter, JmsAdapter)
    assert isinstance(adapter.broker, StompBroker)


# --- send ---------------------------------------------------------------------


async def test_send_publishes_the_arguments_as_a_json_body(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True)

    result = await _call(app, "orders_jms_send_order_events", {"orderId": 7, "status": "shipped"})

    assert result == {"sent": True}
    [(destination, body)] = broker.sent
    assert destination == "/queue/order-events"
    assert json.loads(body) == {"orderId": 7, "status": "shipped"}


async def test_send_to_a_topic_uses_the_topic_path(tmp_path):
    broker = FakeBroker()
    app = _app(
        tmp_path,
        broker,
        allow_write_operations=True,
        destinations=[TOPIC_EVENTS],
    )

    assert await _call(app, "orders_jms_send_events", {"kind": "created"}) == {"sent": True}
    assert broker.sent == [("/topic/events", b'{"kind":"created"}')]


async def test_send_is_refused_while_writes_are_off(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker)
    with pytest.raises(ValueError, match="Unknown tool"):
        await _call(app, "orders_jms_send_order_events", {"orderId": 7})
    assert broker.sent == []


async def test_send_rejects_a_smuggled_destination_and_missing_fields(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True)
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "orders_jms_send_order_events", {"orderId": 7, "destination": "payments"})
    with pytest.raises(ValueError, match="'orderId' is a required property"):
        await _call(app, "orders_jms_send_order_events", {"status": "x"})
    with pytest.raises(ValueError, match="is not of type 'integer'"):
        await _call(app, "orders_jms_send_order_events", {"orderId": "7"})
    assert broker.sent == []


async def test_send_over_max_body_bytes_is_refused(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True, max_body_bytes=30)
    with pytest.raises(ValueError, match="over max_body_bytes"):
        await _call(app, "orders_jms_send_order_events", {"orderId": 7, "status": "x" * 40})
    assert broker.sent == []


# --- browse -------------------------------------------------------------------


async def test_browse_returns_messages_and_leaves_them_on_the_queue(tmp_path):
    waiting = [JmsMessage(json.dumps({"orderId": i}).encode()) for i in range(3)]
    broker = FakeBroker({"/queue/order-events": waiting})
    app = _app(tmp_path, broker)

    first = await _call(app, "orders_jms_browse_order_events", {})
    assert first == {
        "messages": [
            {"body": {"orderId": i}, "headers": {}, "redelivered": False} for i in range(3)
        ],
        "count": 3,
        "truncated": False,
    }
    assert broker.browses == [("/queue/order-events", 5, 5.0)]
    assert len(broker.destinations["/queue/order-events"]) == 3

    second = await _call(app, "orders_jms_browse_order_events", {"max_messages": 2})
    assert second["count"] == 2
    assert second["truncated"] is True
    assert [m["redelivered"] for m in second["messages"]] == [True, True]


async def test_browse_max_messages_is_capped_by_config(tmp_path):
    app = _app(tmp_path, FakeBroker())
    with pytest.raises(ValueError, match="greater than the maximum of 5"):
        await _call(app, "orders_jms_browse_order_events", {"max_messages": 6})
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "orders_jms_browse_order_events", {"destination": "payments"})


async def test_browse_bodies_that_are_not_json_or_not_utf8_or_too_big(tmp_path):
    broker = FakeBroker(
        {
            "/queue/order-events": [
                JmsMessage(b"plain text", {"source": "legacy"}),
                JmsMessage(b"\xff\xfe bad"),
                JmsMessage(b'{"big": "' + b"x" * 100 + b'"}'),
            ]
        }
    )
    app = _app(tmp_path, broker, max_body_bytes=20)

    result = await _call(app, "orders_jms_browse_order_events", {})

    plain, binary, big = result["messages"]
    assert plain == {"body": "plain text", "headers": {"source": "legacy"}, "redelivered": False}
    assert binary["body"] == "�� bad"
    assert big["body"] == '{"big": "xxxxxxxxxxx'
    assert big["body_truncated"] is True
    assert "body_truncated" not in plain


async def test_calls_are_audit_logged(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True)
    await _call(app, "orders_jms_send_order_events", {"orderId": 7})
    await _call(app, "orders_jms_browse_order_events", {})

    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    logged = [e.get("tool") for e in events]
    assert "orders_jms_send_order_events" in logged
    assert "orders_jms_browse_order_events" in logged


async def test_a_broker_failure_is_a_clean_adapter_error():
    class BrokenBroker(FakeBroker):
        def browse(self, destination, max_messages, timeout_s):
            raise RuntimeError("socket reset")

        def send(self, destination, body):
            raise RuntimeError("socket reset")

    adapter = JmsAdapter("orders_jms", _settings(), broker=BrokenBroker())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="JMS error on tool 'orders_jms_browse_order_events'"):
        await adapter.invoke("orders_jms_browse_order_events", {})


def test_close_closes_the_broker():
    broker = FakeBroker()
    JmsAdapter("orders_jms", _settings(), broker=broker).close()
    assert broker.closed


async def test_unknown_tool_is_an_adapter_error():
    adapter = JmsAdapter("orders_jms", _settings(), broker=FakeBroker())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("orders_jms_browse_payments", {})


# --- config -------------------------------------------------------------------


def test_destination_names_that_collide_as_tool_names_are_refused():
    with pytest.raises(ValidationError, match="same tool name"):
        _settings(destinations=[{"name": "order-events"}, {"name": "order.events"}])


def test_topic_destinations_are_send_only():
    with pytest.raises(ValidationError, match="topic destinations support only direction: write"):
        _settings(destinations=[{"name": "events", "kind": "topic"}])


@pytest.mark.parametrize("name", ["", "/queue/x", "bad name", "bad\tname", "bad\x00name"])
def test_destination_names_reject_paths_and_whitespace(name):
    with pytest.raises(ValidationError, match="name"):
        _settings(destinations=[{"name": name}])


def test_defaults():
    settings = JmsAdapterSettings.model_validate(
        {"url_env": "U", "destinations": [{"name": "q"}]}
    )
    assert settings.allow_write_operations is False
    assert settings.timeout_seconds == 5.0
    assert settings.max_body_bytes == 65536
    assert settings.destinations[0].kind == "queue"
    assert settings.destinations[0].direction == "both"
    assert settings.destinations[0].max_messages == 10
    assert settings.destinations[0].browse is True


# --- authorization ------------------------------------------------------------


def _tool_names(app) -> set[str]:
    return set(app._tools) - {"describe_capabilities"}


def test_allow_patterns_keep_only_matching_jms_tools(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"allowed_tool_patterns": ["browse_order_events", "send_*"]},
        allow_write_operations=True,
    )
    try:
        assert _tool_names(app) == {
            "orders_jms_browse_order_events",
            "orders_jms_send_order_events",
        }
    finally:
        app.close()


# --- StompBroker --------------------------------------------------------------


class FakeFrame:
    def __init__(self, body=b"", headers=None):
        self.body = body
        self.headers = headers or {}


class FakeConnectionListener:
    pass


class FakeStompConnection:
    instances: list["FakeStompConnection"] = []
    messages: dict[str, list[FakeFrame]] = {}
    connect_error: Exception | None = None
    connect_error_frame: bytes | None = None
    connect_blocks: bool = False
    send_error: bytes | None = None
    send_silent: bool = False
    send_disconnect_after_receipt: bool = False

    def __init__(
        self,
        host_and_ports=None,
        timeout=None,
        auto_decode=True,
        heartbeats=(0, 0),
        reconnect_attempts_max=3,
    ):
        self.host_and_ports = host_and_ports
        self.timeout = timeout
        self.auto_decode = auto_decode
        self.heartbeats = heartbeats
        self.reconnect_attempts_max = reconnect_attempts_max
        self.ssl_hosts = None
        self.listener = None
        self.connected = None
        self.subscribed = []
        self.sent = []
        self.disconnected = False
        self.transport_socket_closed = False
        self.transport = types.SimpleNamespace(
            disconnect_socket=self._disconnect_transport_socket
        )
        FakeStompConnection.instances.append(self)

    def _disconnect_transport_socket(self):
        self.transport_socket_closed = True

    def set_ssl(self, for_hosts=None, **kwargs):
        self.ssl_hosts = (for_hosts, kwargs)

    def set_listener(self, name, listener):
        self.listener = (name, listener)

    def connect(self, username=None, passcode=None, wait=False):
        self.connected = {"username": username, "passcode": passcode, "wait": wait}
        if FakeStompConnection.connect_blocks:
            return
        if FakeStompConnection.connect_error is not None:
            raise FakeStompConnection.connect_error
        if self.listener is not None:
            _, listener = self.listener
            if FakeStompConnection.connect_error_frame is not None:
                listener.on_error(FakeFrame(FakeStompConnection.connect_error_frame))
            else:
                listener.on_connected(FakeFrame())

    def subscribe(self, destination, id=None, ack="auto"):
        self.subscribed.append((destination, id, ack))
        if self.listener is not None:
            _, listener = self.listener
            for frame in FakeStompConnection.messages.get(destination, []):
                if getattr(frame, "body", b"") == b"__error__":
                    listener.on_error(frame)
                else:
                    listener.on_message(frame)

    def send(self, destination, body, content_type=None, headers=None):
        self.sent.append((destination, body, content_type, headers))
        if self.listener is None:
            return
        _, listener = self.listener
        if FakeStompConnection.send_error is not None:
            listener.on_error(FakeFrame(FakeStompConnection.send_error))
        elif not FakeStompConnection.send_silent:
            receipt_id = (headers or {}).get("receipt", "")
            listener.on_receipt(FakeFrame(headers={"receipt-id": receipt_id}))
            if FakeStompConnection.send_disconnect_after_receipt:
                listener.on_disconnected()

    def disconnect(self):
        self.disconnected = True


@pytest.fixture
def fake_stomp(monkeypatch):
    FakeStompConnection.instances = []
    FakeStompConnection.messages = {}
    FakeStompConnection.connect_error = None
    FakeStompConnection.connect_error_frame = None
    FakeStompConnection.connect_blocks = False
    FakeStompConnection.send_error = None
    FakeStompConnection.send_silent = False
    FakeStompConnection.send_disconnect_after_receipt = False
    module = types.SimpleNamespace(
        Connection12=FakeStompConnection,
        ConnectionListener=FakeConnectionListener,
    )
    monkeypatch.setitem(sys.modules, "stomp", module)
    return FakeStompConnection


def test_non_tls_stomp_url_connects_with_credentials(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://user:p%40ss@broker.example:61613")
    broker = StompBroker(_settings())

    broker.send("/queue/order-events", b"{}")

    [conn] = fake_stomp.instances
    assert conn.host_and_ports == [("broker.example", 61613)]
    assert conn.connected == {"username": "user", "passcode": "p@ss", "wait": False}
    assert conn.reconnect_attempts_max == 1
    assert conn.ssl_hosts is None
    assert conn.sent[0][:3] == ("/queue/order-events", b"{}", "application/json")
    assert conn.sent[0][3]["receipt"].startswith("legacy2mcp-")
    assert conn.disconnected is True


def test_tls_stomp_url_uses_the_default_tls_port(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp+ssl://broker.example")
    StompBroker(_settings()).send("/queue/order-events", b"{}")

    [conn] = fake_stomp.instances
    assert conn.host_and_ports == [("broker.example", 61614)]
    assert conn.ssl_hosts == ([("broker.example", 61614)], {})


@pytest.mark.parametrize(
    "url, message",
    [
        ("http://broker.example", r"must use stomp"),
        ("stomp://broker.example/path", "must not include a path"),
        ("stomp://broker.example?x=1", "must not include a path"),
        ("stomp://", "must include a host"),
        ("stomp://broker.example:99999", "invalid port"),
    ],
)
def test_bad_stomp_urls_are_clean_errors(fake_stomp, monkeypatch, url, message):
    monkeypatch.setenv("ORDERS_JMS_URL", url)
    with pytest.raises(AdapterError, match=message):
        StompBroker(_settings()).send("/queue/order-events", b"{}")


def test_missing_jms_url_env_is_a_clean_error(fake_stomp, monkeypatch):
    monkeypatch.delenv("ORDERS_JMS_URL", raising=False)
    with pytest.raises(AdapterError, match="ORDERS_JMS_URL"):
        StompBroker(_settings()).send("/queue/order-events", b"{}")


def test_missing_stomp_extra_is_a_clean_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "stomp", None)
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    with pytest.raises(AdapterError, match=r"legacy2mcp\[jms\]"):
        StompBroker(_settings()).send("/queue/order-events", b"{}")


def test_connect_failure_does_not_leak_the_password(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://user:supersecret@broker.example:61613")
    fake_stomp.connect_error = OSError("connection refused")

    with pytest.raises(AdapterError, match="Could not connect to the JMS broker") as error:
        StompBroker(_settings()).send("/queue/order-events", b"{}")

    assert "supersecret" not in str(error.value)
    assert fake_stomp.instances[0].disconnected is True


def test_stomp_browse_subscribes_with_client_ack_and_does_not_ack(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.messages["/queue/order-events"] = [
        FakeFrame(b'{"n": 1}', {"message-id": "m1"}),
        FakeFrame(b"plain", {"redelivered": "true"}),
    ]

    messages = StompBroker(_settings()).browse("/queue/order-events", 2, 0.01)

    [conn] = fake_stomp.instances
    assert conn.subscribed[0][0] == "/queue/order-events"
    assert conn.subscribed[0][2] == "client"
    assert [(m.body, m.headers, m.redelivered) for m in messages] == [
        (b'{"n": 1}', {"message-id": "m1"}, False),
        (b"plain", {"redelivered": "true"}, True),
    ]
    assert conn.disconnected is True
    assert not hasattr(conn, "ack")


def test_stomp_browse_returns_empty_after_the_timeout(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    assert StompBroker(_settings()).browse("/queue/order-events", 2, 0.01) == []


def test_stomp_browse_surfaces_an_error_frame(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.messages["/queue/order-events"] = [FakeFrame(b"__error__")]
    with pytest.raises(AdapterError, match="JMS broker error while browsing"):
        StompBroker(_settings()).browse("/queue/order-events", 2, 0.01)


def test_stomp_broker_send_surfaces_a_client_error(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    original_send = FakeStompConnection.send

    def broken_send(self, *args, **kwargs):
        raise RuntimeError("broker gone")

    FakeStompConnection.send = broken_send
    try:
        with pytest.raises(AdapterError, match="Sending to JMS destination"):
            StompBroker(_settings()).send("/queue/order-events", b"{}")
    finally:
        FakeStompConnection.send = original_send


def test_stomp_send_surfaces_a_broker_error_frame(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.send_error = b"Security Error: User user is not authorized to send to queue"

    with pytest.raises(AdapterError, match="JMS broker rejected sending to '/queue/order-events'"):
        StompBroker(_settings()).send("/queue/order-events", b"{}")

    assert fake_stomp.instances[0].disconnected is True


def test_stomp_send_times_out_without_a_receipt(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.send_silent = True

    with pytest.raises(AdapterError, match="was not confirmed by the broker within 0.05s"):
        StompBroker(_settings(timeout_seconds=0.05)).send("/queue/order-events", b"{}")


def test_stomp_send_succeeds_when_the_broker_closes_after_its_receipt(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.send_disconnect_after_receipt = True

    StompBroker(_settings()).send("/queue/order-events", b"{}")

    assert fake_stomp.instances[0].sent[0][3]["receipt"].startswith("legacy2mcp-")


def test_stomp_connect_handshake_times_out(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.connect_blocks = True

    started = time.monotonic()
    with pytest.raises(AdapterError, match="Connecting to the JMS broker .* timed out after 0.05s"):
        StompBroker(_settings(timeout_seconds=0.05)).send("/queue/order-events", b"{}")
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert fake_stomp.instances[0].disconnected is True
    assert fake_stomp.instances[0].transport_socket_closed is True


def test_stomp_connect_error_frame_is_a_clean_error(fake_stomp, monkeypatch):
    monkeypatch.setenv("ORDERS_JMS_URL", "stomp://broker.example:61613")
    fake_stomp.connect_error_frame = b"bad credentials"

    with pytest.raises(AdapterError, match="JMS broker rejected the connection: bad credentials"):
        StompBroker(_settings()).send("/queue/order-events", b"{}")


async def test_a_send_broker_failure_is_a_clean_adapter_error(monkeypatch):
    class BrokenBroker(FakeBroker):
        def send(self, destination, body):
            raise RuntimeError("broker rejected send")

    adapter = JmsAdapter(
        "orders_jms",
        _settings(allow_write_operations=True),
        broker=BrokenBroker(),
    )
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="JMS error on tool 'orders_jms_send_order_events'"):
        await adapter.invoke("orders_jms_send_order_events", {"orderId": 7})
