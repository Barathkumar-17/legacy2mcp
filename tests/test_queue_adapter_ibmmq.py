"""
IBM MQ queue tests. No queue manager, MQ client libraries or pymqi needed:
`IbmMqBroker` runs against a fake `pymqi` module that records every MQI call
and keeps each queue's messages in a list, so a test can assert that a browse
left them all in place. The same paths run against a real queue manager in
tests/test_queue_adapter_ibmmq_live.py, which is skipped without one.

What the fake deliberately does not do: it never removes a message on a get,
so "browse does not consume" is asserted from the queue's own contents and
from the options each MQGET was called with, not from the fake's good manners.
"""

from __future__ import annotations

import json
import sys
import types

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.queue_adapter import IbmMqBroker, QueueAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    QueueAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

# --- a fake pymqi -------------------------------------------------------------


class _FakeCMQC:
    """The MQI constants the adapter uses, with MQ's real values."""

    MQGMO_WAIT = 0x00000001
    MQGMO_BROWSE_FIRST = 0x00000010
    MQGMO_BROWSE_NEXT = 0x00000020
    MQGMO_ACCEPT_TRUNCATED_MSG = 0x00000040
    MQGMO_FAIL_IF_QUIESCING = 0x00002000
    MQMO_NONE = 0x00000000
    MQOO_BROWSE = 0x00000008
    MQOO_OUTPUT = 0x00000010
    MQPMO_NO_SYNCPOINT = 0x00000004
    MQFMT_STRING = b"MQSTR   "
    MQMI_NONE = b"\0" * 24
    MQCI_NONE = b"\0" * 12
    MQCHT_CLNTCONN = 6
    MQXPT_TCP = 2
    MQRC_NO_MSG_AVAILABLE = 2033
    MQRC_NOT_AUTHORIZED = 2035
    MQRC_Q_FULL = 2053
    MQRC_TRUNCATED_MSG_ACCEPTED = 2079
    MQRC_UNKNOWN_OBJECT_NAME = 2085


_REASON_NAMES = {
    2033: "MQRC_NO_MSG_AVAILABLE",
    2035: "MQRC_NOT_AUTHORIZED",
    2053: "MQRC_Q_FULL",
    2079: "MQRC_TRUNCATED_MSG_ACCEPTED",
    2085: "MQRC_UNKNOWN_OBJECT_NAME",
}


class FakeMQMIError(Exception):
    """pymqi's MQMIError: a completion code, a reason code, and for a
    truncated get the accepted partial body on `.message`."""

    def __init__(self, reason: int, message: bytes | None = None):
        super().__init__(f"MQI Error. Reason {reason}")
        self.comp = 2
        self.reason = reason
        if message is not None:
            self.message = message

    def errorAsString(self) -> str:
        return "FAILED: " + _REASON_NAMES.get(self.reason, f"MQRC {self.reason}")


class FakeMD:
    def __init__(self):
        self.MsgId = b""
        self.CorrelId = b""
        self.PutDate = b""
        self.PutTime = b""
        self.UserIdentifier = b""
        self.BackoutCount = 0
        self.Format = b""
        self.CodedCharSetId = 0


class FakeGMO:
    def __init__(self):
        self.Options = 0
        self.WaitInterval = 0
        self.MatchOptions = _FakeCMQC.MQMO_NONE


class FakePMO:
    def __init__(self):
        self.Options = 0


class FakeCD:
    def __init__(self):
        self.ChannelName = b""
        self.ConnectionName = b""
        self.ChannelType = 0
        self.TransportType = 0
        self.SSLCipherSpec = b""


class FakeSCO:
    def __init__(self):
        self.KeyRepository = b""


class FakeQueue:
    """One opened queue: a browse walks a cursor over the queue's messages and
    never removes one, a put appends."""

    def __init__(self, pymqi, name, open_options):
        pymqi.calls.append(("open", name, open_options))
        if name in pymqi.not_authorized:
            raise FakeMQMIError(_FakeCMQC.MQRC_NOT_AUTHORIZED)
        if name not in pymqi.queues:
            raise FakeMQMIError(_FakeCMQC.MQRC_UNKNOWN_OBJECT_NAME)
        self.pymqi = pymqi
        self.name = name
        self.open_options = open_options
        self.cursor = 0
        self.gets: list[tuple[int, int, int]] = []
        self.closed = False

    def get(self, max_length, md, gmo):
        self.gets.append((gmo.Options, gmo.WaitInterval, max_length))
        messages = self.pymqi.queues[self.name]
        if gmo.Options & _FakeCMQC.MQGMO_BROWSE_FIRST:
            self.cursor = 0
        if self.cursor >= len(messages):
            raise FakeMQMIError(_FakeCMQC.MQRC_NO_MSG_AVAILABLE)
        body, md_fields = messages[self.cursor]
        self.cursor += 1
        for attribute, value in md_fields.items():
            setattr(md, attribute, value)
        if len(body) > max_length:
            raise FakeMQMIError(_FakeCMQC.MQRC_TRUNCATED_MSG_ACCEPTED, body[:max_length])
        return body

    def put(self, body, md, pmo):
        self.pymqi.calls.append(
            ("put", self.name, body, md.Format, md.CodedCharSetId, pmo.Options)
        )
        if self.pymqi.put_error is not None:
            raise self.pymqi.put_error
        md.MsgId = self.pymqi.next_msg_id
        self.pymqi.queues[self.name].append((body, {"MsgId": md.MsgId}))

    def close(self):
        self.closed = True
        self.pymqi.calls.append(("close", self.name))


class FakeQueueManager:
    def __init__(self, pymqi):
        self.pymqi = pymqi
        self.disconnected = False
        self.connect_kwargs: dict | None = None

    def connect_with_options(self, name, **kwargs):
        self.connect_kwargs = {"name": name, **kwargs}
        self.pymqi.calls.append(("connect_with_options", name))
        if self.pymqi.connect_error is not None:
            raise self.pymqi.connect_error

    def disconnect(self):
        self.disconnected = True
        self.pymqi.calls.append(("disconnect",))


@pytest.fixture()
def fake_pymqi(monkeypatch):
    pymqi = types.ModuleType("pymqi")
    pymqi.CMQC = _FakeCMQC
    pymqi.MQMIError = FakeMQMIError
    pymqi.MD = FakeMD
    pymqi.GMO = FakeGMO
    pymqi.PMO = FakePMO
    pymqi.CD = FakeCD
    pymqi.SCO = FakeSCO
    pymqi.calls: list[tuple] = []
    pymqi.queues: dict[str, list[tuple[bytes, dict]]] = {}
    pymqi.not_authorized: set[str] = set()
    pymqi.connect_error: Exception | None = None
    pymqi.put_error: Exception | None = None
    pymqi.next_msg_id = b"\x11" * 24
    pymqi.managers: list[FakeQueueManager] = []
    pymqi.opened: list[FakeQueue] = []

    def connect(queue_manager, channel=None, conn_info=None, user=None, password=None):
        pymqi.calls.append(("connect", queue_manager, channel, conn_info, user, password))
        if pymqi.connect_error is not None:
            raise pymqi.connect_error
        manager = FakeQueueManager(pymqi)
        pymqi.managers.append(manager)
        return manager

    def queue_manager(name=None):
        manager = FakeQueueManager(pymqi)
        pymqi.managers.append(manager)
        return manager

    def queue(qmgr, name, open_options):
        opened = FakeQueue(pymqi, name, open_options)
        pymqi.opened.append(opened)
        return opened

    pymqi.connect = connect
    pymqi.QueueManager = queue_manager
    pymqi.Queue = queue
    monkeypatch.setitem(sys.modules, "pymqi", pymqi)
    return pymqi


ORDERS_IN = {
    "name": "ORDERS.IN",
    "direction": "both",
    "max_messages": 5,
    "description": "Orders from the order system.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}


def _config(**overrides):
    config = {
        "broker": "ibmmq",
        "queue_manager": "QM1",
        "channel": "L2M.SVRCONN",
        "host": "mq.internal",
        "queues": [ORDERS_IN],
    }
    config.update(overrides)
    return config


def _settings(**overrides) -> QueueAdapterSettings:
    return QueueAdapterSettings.model_validate(_config(**overrides))


def _app(tmp_path, **overrides) -> Legacy2McpApp:
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="mq"),
            adapters=[AdapterConfig(id="orders_mq", type="queue", config=_config(**overrides))],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


def _message(body: bytes, msg_id: bytes = b"\x01" * 24) -> tuple[bytes, dict]:
    return (body, {"MsgId": msg_id, "PutDate": b"20261221", "PutTime": b"00112233"})


# --- tools/list ---------------------------------------------------------------


def test_writes_off_exposes_only_the_browse_tool(fake_pymqi):
    adapter = QueueAdapter("orders_mq", _settings())
    assert [t.name for t in adapter.discover_tools()] == ["orders_mq_browse_ORDERS_IN"]


def test_writes_on_adds_the_put_tool(fake_pymqi):
    adapter = QueueAdapter("orders_mq", _settings(allow_write_operations=True))
    assert [t.name for t in adapter.discover_tools()] == [
        "orders_mq_browse_ORDERS_IN",
        "orders_mq_put_ORDERS_IN",
    ]


def test_no_tool_takes_a_queue_name(fake_pymqi):
    adapter = QueueAdapter("orders_mq", _settings(allow_write_operations=True))
    browse, put = adapter.discover_tools()

    assert browse.input_schema == {
        "type": "object",
        "properties": {"max_messages": {"type": "integer", "minimum": 1, "maximum": 5}},
        "additionalProperties": False,
    }
    assert put.input_schema == {
        "type": "object",
        "properties": {"orderId": {"type": "integer"}, "status": {"type": "string"}},
        "required": ["orderId"],
        "additionalProperties": False,
    }
    assert browse.metadata["side_effect"] == "read" and browse.metadata["write"] is False
    assert put.metadata["side_effect"] == "write" and put.metadata["write"] is True
    assert browse.metadata["broker"] == "ibmmq"


def test_the_browse_description_says_it_removes_nothing(fake_pymqi):
    [browse] = QueueAdapter("orders_mq", _settings()).discover_tools()
    assert "browse cursor" in browse.description
    assert "nothing is marked redelivered" in browse.description
    assert "MQGMO_BROWSE" not in browse.description  # the model gets words, not API names
    assert browse.description.endswith("Orders from the order system.")


def test_peek_false_drops_the_browse_tool_but_keeps_put(fake_pymqi):
    queues = [{**ORDERS_IN, "peek": False}, {"name": "AUDIT.LOG", "direction": "read"}]
    adapter = QueueAdapter(
        "orders_mq", _settings(allow_write_operations=True, queues=queues)
    )
    assert [t.name for t in adapter.discover_tools()] == [
        "orders_mq_put_ORDERS_IN",
        "orders_mq_browse_AUDIT_LOG",
    ]


async def test_describe_capabilities_labels_put_as_a_write(tmp_path, fake_pymqi):
    app = _app(tmp_path, allow_write_operations=True)
    caps = await _call(app, "describe_capabilities", {})
    by_name = {t["name"]: t for t in caps["tools"]}
    assert by_name["orders_mq_put_ORDERS_IN"]["side_effect"] == "write"
    assert by_name["orders_mq_browse_ORDERS_IN"]["side_effect"] == "read"


def test_build_adapter_makes_an_ibmmq_broker():
    adapter = build_adapter(AdapterConfig(id="mq", type="queue", config=_config()))
    assert isinstance(adapter, QueueAdapter)
    assert isinstance(adapter.broker, IbmMqBroker)


# --- browse -------------------------------------------------------------------


async def test_browse_returns_every_message_and_leaves_them_on_the_queue(tmp_path, fake_pymqi):
    waiting = [_message(json.dumps({"orderId": i}).encode()) for i in range(3)]
    fake_pymqi.queues["ORDERS.IN"] = list(waiting)
    app = _app(tmp_path)

    result = await _call(app, "orders_mq_browse_ORDERS_IN", {})

    assert result["count"] == 3
    assert result["truncated"] is False
    assert [m["body"] for m in result["messages"]] == [{"orderId": i} for i in range(3)]
    assert result["messages"][0]["headers"]["msg_id"] == "01" * 24
    assert result["messages"][0]["headers"]["put_date"] == "20261221"
    # A browse never redelivers anything, so there is nothing to report.
    assert "redelivered" not in result["messages"][0]
    # The queue still holds all three, in order, and nothing was destructive.
    assert fake_pymqi.queues["ORDERS.IN"] == waiting
    [opened] = fake_pymqi.opened
    assert opened.open_options == _FakeCMQC.MQOO_BROWSE
    assert all(
        options & (_FakeCMQC.MQGMO_BROWSE_FIRST | _FakeCMQC.MQGMO_BROWSE_NEXT)
        for options, _, _ in opened.gets
    )
    assert opened.closed and fake_pymqi.managers[0].disconnected


async def test_browse_honours_max_messages_and_flags_truncation(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = [_message(b'{"orderId": 1}') for _ in range(3)]
    app = _app(tmp_path)

    result = await _call(app, "orders_mq_browse_ORDERS_IN", {"max_messages": 2})

    assert result["count"] == 2
    assert result["truncated"] is True  # stopped at the limit: more may be waiting


async def test_browse_of_an_empty_queue_returns_nothing(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path)

    assert await _call(app, "orders_mq_browse_ORDERS_IN", {}) == {
        "messages": [],
        "count": 0,
        "truncated": False,
    }


async def test_only_the_first_browse_waits(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = [_message(b'{"orderId": 1}'), _message(b'{"orderId": 2}')]
    app = _app(tmp_path, timeout_seconds=2.5)

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    [opened] = fake_pymqi.opened
    first, second, third = opened.gets
    assert first[0] & _FakeCMQC.MQGMO_WAIT
    assert first[1] == 2500
    assert not second[0] & _FakeCMQC.MQGMO_WAIT
    assert not third[0] & _FakeCMQC.MQGMO_WAIT
    assert all(options & _FakeCMQC.MQGMO_ACCEPT_TRUNCATED_MSG for options, _, _ in opened.gets)
    assert all(length == 65536 for _, _, length in opened.gets)


async def test_a_body_over_max_body_bytes_is_cut_short_and_flagged(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = [_message(b'{"orderId": 1, "note": "' + b"x" * 100 + b'"}')]
    app = _app(tmp_path, max_body_bytes=20)

    [message] = (await _call(app, "orders_mq_browse_ORDERS_IN", {}))["messages"]

    assert message["body"] == '{"orderId": 1, "note'
    assert message["body_truncated"] is True
    # A truncated body is never parsed as JSON, even when its prefix looks like it.
    assert isinstance(message["body"], str)


async def test_browse_of_a_queue_that_does_not_exist_is_a_clean_error(tmp_path, fake_pymqi):
    app = _app(tmp_path)
    with pytest.raises(ValueError, match="Queue 'ORDERS.IN' does not exist on the queue manager."):
        await _call(app, "orders_mq_browse_ORDERS_IN", {})
    assert fake_pymqi.managers[0].disconnected


async def test_browse_without_authority_is_a_clean_error(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    fake_pymqi.not_authorized.add("ORDERS.IN")
    app = _app(tmp_path)
    with pytest.raises(ValueError, match="Not authorized to open queue 'ORDERS.IN'."):
        await _call(app, "orders_mq_browse_ORDERS_IN", {})


# --- put ----------------------------------------------------------------------


async def test_put_sends_the_arguments_as_a_utf8_json_message(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path, allow_write_operations=True)

    result = await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7, "status": "shipped"})

    assert result == {"published": True, "message_id": "11" * 24}
    [put] = [c for c in fake_pymqi.calls if c[0] == "put"]
    _, queue_name, body, message_format, ccsid, pmo_options = put
    assert queue_name == "ORDERS.IN"
    assert json.loads(body) == {"orderId": 7, "status": "shipped"}
    assert message_format == _FakeCMQC.MQFMT_STRING
    assert ccsid == 1208  # UTF-8, so the receiver converts from a known CCSID
    assert pmo_options == _FakeCMQC.MQPMO_NO_SYNCPOINT  # no transaction to commit
    assert len(fake_pymqi.queues["ORDERS.IN"]) == 1
    [opened] = fake_pymqi.opened
    assert opened.open_options == _FakeCMQC.MQOO_OUTPUT
    assert opened.closed and fake_pymqi.managers[0].disconnected


async def test_put_is_refused_while_writes_are_off(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path)
    with pytest.raises(ValueError, match="Unknown tool"):
        await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7})
    assert fake_pymqi.queues["ORDERS.IN"] == []


async def test_put_rejects_a_smuggled_queue_name_and_missing_fields(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path, allow_write_operations=True)
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7, "queue": "PAYMENTS"})
    with pytest.raises(ValueError, match="'orderId' is a required property"):
        await _call(app, "orders_mq_put_ORDERS_IN", {"status": "x"})
    assert fake_pymqi.queues["ORDERS.IN"] == []


async def test_put_to_a_missing_queue_is_a_clean_error(tmp_path, fake_pymqi):
    app = _app(tmp_path, allow_write_operations=True)
    with pytest.raises(ValueError, match="Queue 'ORDERS.IN' does not exist on the queue manager."):
        await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7})


async def test_put_to_a_full_queue_says_so(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    fake_pymqi.put_error = FakeMQMIError(_FakeCMQC.MQRC_Q_FULL)
    app = _app(tmp_path, allow_write_operations=True)
    with pytest.raises(ValueError, match="Queue 'ORDERS.IN' is full."):
        await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7})


async def test_calls_are_audit_logged(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = [_message(b'{"orderId": 1}')]
    app = _app(tmp_path, allow_write_operations=True)

    await _call(app, "orders_mq_put_ORDERS_IN", {"orderId": 7})
    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    logged = [e.get("tool") for e in events]
    assert "orders_mq_put_ORDERS_IN" in logged
    assert "orders_mq_browse_ORDERS_IN" in logged


# --- connection, credentials, TLS ---------------------------------------------


async def test_connect_uses_the_queue_manager_channel_and_env_credentials(
    tmp_path, fake_pymqi, monkeypatch
):
    fake_pymqi.queues["ORDERS.IN"] = []
    monkeypatch.setenv("MQ_USER", "app")
    monkeypatch.setenv("MQ_PASSWORD", "s3cret")
    app = _app(tmp_path, user_env="MQ_USER", password_env="MQ_PASSWORD")

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    [connect] = [c for c in fake_pymqi.calls if c[0] == "connect"]
    assert connect == ("connect", "QM1", "L2M.SVRCONN", "mq.internal(1414)", "app", "s3cret")


async def test_connect_without_credentials_passes_none(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path)
    await _call(app, "orders_mq_browse_ORDERS_IN", {})
    [connect] = [c for c in fake_pymqi.calls if c[0] == "connect"]
    assert connect[4:] == (None, None)


async def test_a_connect_failure_names_the_queue_manager_and_not_the_password(
    tmp_path, fake_pymqi, monkeypatch
):
    monkeypatch.setenv("MQ_USER", "app")
    monkeypatch.setenv("MQ_PASSWORD", "s3cret")
    fake_pymqi.connect_error = RuntimeError("bad credentials s3cret")
    app = _app(tmp_path, user_env="MQ_USER", password_env="MQ_PASSWORD")

    with pytest.raises(ValueError) as info:
        await _call(app, "orders_mq_browse_ORDERS_IN", {})

    message = str(info.value)
    assert "QM1" in message and "mq.internal(1414)" in message
    assert "s3cret" not in message


async def test_a_missing_credential_env_var_is_a_clean_error(tmp_path, fake_pymqi):
    app = _app(tmp_path, user_env="MQ_USER_MISSING")
    with pytest.raises(ValueError, match="'MQ_USER_MISSING' is not set"):
        await _call(app, "orders_mq_browse_ORDERS_IN", {})


async def test_tls_sets_the_cipher_spec_and_key_repository(tmp_path, fake_pymqi, monkeypatch):
    fake_pymqi.queues["ORDERS.IN"] = []
    monkeypatch.setenv("MQ_KEY_REPO", "/var/mqm/ssl/key")
    app = _app(tmp_path, ssl_cipher_spec="ANY_TLS12_OR_HIGHER", ssl_key_repository_env="MQ_KEY_REPO")

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    [manager] = fake_pymqi.managers
    kwargs = manager.connect_kwargs
    assert kwargs["name"] == "QM1"
    # pymqi packs these with struct, which refuses str.
    assert kwargs["cd"].ChannelName == b"L2M.SVRCONN"
    assert kwargs["cd"].ConnectionName == b"mq.internal(1414)"
    assert kwargs["cd"].ChannelType == _FakeCMQC.MQCHT_CLNTCONN
    assert kwargs["cd"].TransportType == _FakeCMQC.MQXPT_TCP
    assert kwargs["cd"].SSLCipherSpec == b"ANY_TLS12_OR_HIGHER"
    assert kwargs["sco"].KeyRepository == b"/var/mqm/ssl/key"
    assert "user" not in kwargs  # no user configured, so no MQCSP
    assert manager.disconnected


async def test_tls_without_a_key_repository_env_leaves_it_to_the_client(tmp_path, fake_pymqi):
    fake_pymqi.queues["ORDERS.IN"] = []
    app = _app(tmp_path, ssl_cipher_spec="ANY_TLS12_OR_HIGHER")

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    assert fake_pymqi.managers[0].connect_kwargs["sco"].KeyRepository == b""


async def test_tls_passes_a_user_and_password_when_configured(
    tmp_path, fake_pymqi, monkeypatch
):
    fake_pymqi.queues["ORDERS.IN"] = []
    monkeypatch.setenv("MQ_USER", "app")
    monkeypatch.setenv("MQ_PASSWORD", "s3cret")
    app = _app(
        tmp_path,
        ssl_cipher_spec="ANY_TLS12_OR_HIGHER",
        user_env="MQ_USER",
        password_env="MQ_PASSWORD",
    )

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    kwargs = fake_pymqi.managers[0].connect_kwargs
    assert (kwargs["user"], kwargs["password"]) == ("app", "s3cret")


async def test_a_user_without_a_password_env_sends_an_empty_one(
    tmp_path, fake_pymqi, monkeypatch
):
    # pymqi refuses a user whose password is None.
    fake_pymqi.queues["ORDERS.IN"] = []
    monkeypatch.setenv("MQ_USER", "app")
    app = _app(tmp_path, ssl_cipher_spec="ANY_TLS12_OR_HIGHER", user_env="MQ_USER")

    await _call(app, "orders_mq_browse_ORDERS_IN", {})

    kwargs = fake_pymqi.managers[0].connect_kwargs
    assert (kwargs["user"], kwargs["password"]) == ("app", "")


async def test_without_pymqi_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymqi", None)
    adapter = QueueAdapter("orders_mq", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match=r"legacy2mcp\[ibmmq\]"):
        await adapter.invoke("orders_mq_browse_ORDERS_IN", {})


def test_close_holds_nothing_open(fake_pymqi):
    QueueAdapter("orders_mq", _settings()).close()  # one connection per call: nothing to close


# --- config -------------------------------------------------------------------


def test_ibmmq_requires_the_queue_manager_channel_and_host():
    with pytest.raises(ValidationError, match="channel, host are required for broker 'ibmmq'"):
        QueueAdapterSettings.model_validate(
            {"broker": "ibmmq", "queue_manager": "QM1", "queues": [{"name": "q"}]}
        )
    with pytest.raises(
        ValidationError, match="queue_manager, channel, host are required for broker 'ibmmq'"
    ):
        QueueAdapterSettings.model_validate({"broker": "ibmmq", "queues": [{"name": "q"}]})


def test_ibmmq_refuses_a_rabbitmq_url():
    with pytest.raises(ValidationError, match="url_env only applies to broker 'rabbitmq'"):
        _settings(url_env="ORDERS_AMQP_URL")


def test_rabbitmq_refuses_ibmmq_keys():
    with pytest.raises(ValidationError, match="queue_manager only applies to broker 'ibmmq'"):
        QueueAdapterSettings.model_validate(
            {"url_env": "U", "queue_manager": "QM1", "queues": [{"name": "q"}]}
        )


def test_rabbitmq_still_requires_url_env():
    with pytest.raises(ValidationError, match="url_env is required for broker 'rabbitmq'"):
        QueueAdapterSettings.model_validate({"queues": [{"name": "q"}]})


def test_defaults():
    settings = QueueAdapterSettings.model_validate(_config())
    assert settings.port == 1414
    assert settings.ibmmq_conn_info() == "mq.internal(1414)"
    assert settings.allow_write_operations is False
    assert settings.timeout_seconds == 5.0
    assert settings.max_body_bytes == 65536
    assert settings.ssl_cipher_spec is None and settings.ssl_key_repository_env is None
    assert settings.resolve_ibmmq_credentials() == (None, None)


def test_the_port_is_part_of_the_connection_name():
    assert _settings(port=1415).ibmmq_conn_info() == "mq.internal(1415)"
