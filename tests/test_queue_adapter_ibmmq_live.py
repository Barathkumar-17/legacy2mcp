"""
IBM MQ tools against a real queue manager, through the same dispatch path an
MCP tools/call takes (argument validation, adapter call, JSON result). Skipped
unless pymqi is installed with the MQ client libraries *and* the environment
below points at a queue manager with a scratch queue this test may purge:

    pip install "legacy2mcp[ibmmq]"
    export LEGACY2MCP_TEST_MQ_QMGR=QM1
    export LEGACY2MCP_TEST_MQ_CHANNEL=DEV.APP.SVRCONN
    export LEGACY2MCP_TEST_MQ_QUEUE=L2M.SCRATCH   # must already exist
    export LEGACY2MCP_TEST_MQ_HOST=localhost      # optional, default localhost
    export LEGACY2MCP_TEST_MQ_PORT=1414           # optional, default 1414
    export LEGACY2MCP_TEST_MQ_USER=app            # optional
    export LEGACY2MCP_TEST_MQ_PASSWORD=passw0rd   # optional
    pytest tests/test_queue_adapter_ibmmq_live.py

A container works too (IBM's developer image publishes a QM1 with
DEV.APP.SVRCONN on 1414 and an `app` user), as long as the scratch queue
exists: the adapter never creates a queue.
"""

from __future__ import annotations

import json
import os

import pytest

from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

pymqi = pytest.importorskip("pymqi")

QMGR_ENV = "LEGACY2MCP_TEST_MQ_QMGR"
pytestmark = pytest.mark.skipif(
    not os.environ.get(QMGR_ENV), reason=f"{QMGR_ENV} is not set"
)

QUEUE = os.environ.get("LEGACY2MCP_TEST_MQ_QUEUE", "L2M.SCRATCH")
CHANNEL = os.environ.get("LEGACY2MCP_TEST_MQ_CHANNEL", "DEV.APP.SVRCONN")
HOST = os.environ.get("LEGACY2MCP_TEST_MQ_HOST", "localhost")
PORT = int(os.environ.get("LEGACY2MCP_TEST_MQ_PORT", "1414"))


def _connect():
    return pymqi.connect(
        os.environ[QMGR_ENV],
        CHANNEL,
        f"{HOST}({PORT})",
        os.environ.get("LEGACY2MCP_TEST_MQ_USER"),
        os.environ.get("LEGACY2MCP_TEST_MQ_PASSWORD"),
    )


def _purge() -> None:
    """Empty the scratch queue the only way MQ can: a destructive get."""
    qmgr = _connect()
    try:
        handle = pymqi.Queue(qmgr, QUEUE, pymqi.CMQC.MQOO_INPUT_AS_Q_DEF)
        try:
            md = pymqi.MD()
            gmo = pymqi.GMO()
            gmo.MatchOptions = pymqi.CMQC.MQMO_NONE
            gmo.Options = pymqi.CMQC.MQGMO_NO_WAIT
            while True:
                try:
                    handle.get(65536, md, gmo)
                except pymqi.MQMIError as exc:
                    if exc.reason == pymqi.CMQC.MQRC_NO_MSG_AVAILABLE:
                        break
                    raise
        finally:
            handle.close()
    finally:
        qmgr.disconnect()


def _browse_bodies() -> list[bytes]:
    """Browse the queue directly, so a test can tell the adapter's browse left
    the messages where they were."""
    qmgr = _connect()
    bodies = []
    try:
        handle = pymqi.Queue(qmgr, QUEUE, pymqi.CMQC.MQOO_BROWSE)
        try:
            md = pymqi.MD()
            gmo = pymqi.GMO()
            gmo.MatchOptions = pymqi.CMQC.MQMO_NONE
            gmo.Options = pymqi.CMQC.MQGMO_BROWSE_FIRST | pymqi.CMQC.MQGMO_NO_WAIT
            while True:
                try:
                    bodies.append(handle.get(65536, md, gmo))
                except pymqi.MQMIError as exc:
                    if exc.reason == pymqi.CMQC.MQRC_NO_MSG_AVAILABLE:
                        break
                    raise
                gmo.Options = pymqi.CMQC.MQGMO_BROWSE_NEXT | pymqi.CMQC.MQGMO_NO_WAIT
        finally:
            handle.close()
    finally:
        qmgr.disconnect()
    return bodies


@pytest.fixture(autouse=True)
def scratch_queue():
    _purge()
    yield
    _purge()


def _config(allow_write_operations=False, queues=None):
    config = {
        "broker": "ibmmq",
        "queue_manager": os.environ[QMGR_ENV],
        "channel": CHANNEL,
        "host": HOST,
        "port": PORT,
        "allow_write_operations": allow_write_operations,
        "timeout_seconds": 5,
        "queues": queues
        or [
            {
                "name": QUEUE,
                "direction": "both",
                "max_messages": 10,
                "fields": [
                    {"name": "orderId", "type": "integer", "required": True},
                    {"name": "status", "type": "string"},
                ],
            }
        ],
    }
    if os.environ.get("LEGACY2MCP_TEST_MQ_USER"):
        config["user_env"] = "LEGACY2MCP_TEST_MQ_USER"
    if os.environ.get("LEGACY2MCP_TEST_MQ_PASSWORD"):
        config["password_env"] = "LEGACY2MCP_TEST_MQ_PASSWORD"
    return config


def _app(tmp_path, **kwargs):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="ibmmq-live"),
            adapters=[AdapterConfig(id="orders_mq", type="queue", config=_config(**kwargs))],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


@pytest.mark.asyncio
async def test_put_then_browse_leaves_every_message_on_the_queue(tmp_path):
    app = _app(tmp_path, allow_write_operations=True)
    try:
        for i in range(3):
            result = await _call(
                app, "orders_mq_put_" + QUEUE.replace(".", "_"), {"orderId": i, "status": "new"}
            )
            assert result["published"] is True
            assert result["message_id"]
        assert len(_browse_bodies()) == 3

        first = await _call(app, "orders_mq_browse_" + QUEUE.replace(".", "_"), {"max_messages": 10})
        assert first["count"] == 3
        assert first["truncated"] is False
        assert [m["body"] for m in first["messages"]] == [
            {"orderId": i, "status": "new"} for i in range(3)
        ]
        assert [m["headers"]["msg_id"] for m in first["messages"]].count("") == 0
        # The browse removed nothing, so a second one sees the same three.
        second = await _call(app, "orders_mq_browse_" + QUEUE.replace(".", "_"), {})
        assert [m["body"] for m in second["messages"]] == [m["body"] for m in first["messages"]]
        assert len(_browse_bodies()) == 3
    finally:
        app.close()


@pytest.mark.asyncio
async def test_put_is_not_a_tool_while_writes_are_off(tmp_path):
    app = _app(tmp_path, allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, "orders_mq_put_" + QUEUE.replace(".", "_"), {"orderId": 1})
        assert _browse_bodies() == []
    finally:
        app.close()


@pytest.mark.asyncio
async def test_a_configured_queue_missing_on_the_queue_manager_is_a_clean_error(tmp_path):
    missing = "L2M.DOES.NOT.EXIST"
    app = _app(
        tmp_path,
        queues=[{"name": missing, "direction": "both", "fields": [{"name": "id", "type": "integer"}]}],
    )
    try:
        with pytest.raises(ValueError, match=f"Queue '{missing}' does not exist on the queue manager."):
            await _call(app, "orders_mq_browse_L2M_DOES_NOT_EXIST", {})
    finally:
        app.close()


@pytest.mark.asyncio
async def test_an_unreachable_queue_manager_fails_without_echoing_the_password(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("L2M_DEAD_MQ_PASSWORD", "s3cret")
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="ibmmq-live"),
            adapters=[
                AdapterConfig(
                    id="orders_mq",
                    type="queue",
                    config={
                        "broker": "ibmmq",
                        "queue_manager": "QM1",
                        # 10.255.255.1 is non-routable, so the connect can only fail.
                        "channel": CHANNEL,
                        "host": "10.255.255.1",
                        "port": PORT,
                        "user_env": "L2M_DEAD_MQ_USER",
                        "password_env": "L2M_DEAD_MQ_PASSWORD",
                        "timeout_seconds": 1,
                        "queues": [{"name": QUEUE, "direction": "both"}],
                    },
                )
            ],
        )
    )
    monkeypatch.setenv("L2M_DEAD_MQ_USER", "app")
    try:
        with pytest.raises(ValueError) as info:
            await _call(app, "orders_mq_browse_" + QUEUE.replace(".", "_"), {})
        assert "Could not connect to queue manager 'QM1'" in str(info.value)
        assert "s3cret" not in str(info.value)
    finally:
        app.close()
