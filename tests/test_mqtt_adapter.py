"""MQTT adapter tests. The adapter's real paho-mqtt client runs against
tests/mock_mqtt_broker.py, a small MQTT 3.1.1 broker on a localhost port,
so nothing here needs network access or a real broker."""

from __future__ import annotations

import json
import time

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.mqtt_adapter import MqttAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    MqttAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

# The mqtt extra is optional: without paho-mqtt this module is skipped and
# the rest of the suite still runs on the core install.
pytest.importorskip("paho.mqtt")

from tests.mock_mqtt_broker import MqttTestBroker, topic_matches  # noqa: E402

USER, PASSWORD = "plant-reader", "s3cret-pass"

TOPICS = [
    {"name": "boiler_temp", "topic": "plant/boiler/1/temperature", "description": "Celsius."},
    {"name": "line_status", "topic": "plant/line/+/status", "wildcard": True, "max_messages": 5},
    {
        "name": "setpoint",
        "topic": "plant/boiler/1/setpoint",
        "direction": "write",
        "qos": 1,
        "fields": [{"name": "celsius", "type": "number", "required": True}],
    },
    {"name": "mode", "topic": "plant/boiler/1/mode", "direction": "both", "retain": True},
]


@pytest.fixture()
def broker():
    broker = MqttTestBroker(username=USER, password=PASSWORD).start()
    yield broker
    broker.stop()


@pytest.fixture(autouse=True)
def mqtt_url(monkeypatch, broker):
    monkeypatch.setenv("PLANT_MQTT_URL", f"mqtt://{USER}:{PASSWORD}@127.0.0.1:{broker.port}")


def _settings(**overrides) -> MqttAdapterSettings:
    config = {
        "url_env": "PLANT_MQTT_URL",
        "timeout_seconds": 2,
        "wait_seconds": 0.5,
        "topics": TOPICS,
        **overrides,
    }
    return MqttAdapterSettings.model_validate(config)


def _adapter(**overrides) -> MqttAdapter:
    adapter = MqttAdapter("plant", _settings(**overrides))
    adapter.discover_tools()
    return adapter


# --- discovery -------------------------------------------------------------


def test_writes_off_exposes_only_latest_tools():
    names = {t.name for t in MqttAdapter("plant", _settings()).discover_tools()}
    assert names == {"plant_latest_boiler_temp", "plant_latest_line_status", "plant_latest_mode"}


def test_writes_on_adds_publish_tools_only_for_write_topics():
    tools = MqttAdapter("plant", _settings(allow_write_operations=True)).discover_tools()
    publish = {t.name for t in tools if t.metadata["side_effect"] == "write"}
    assert publish == {"plant_publish_setpoint", "plant_publish_mode"}


def test_schemas_are_closed_and_no_tool_takes_a_topic():
    tools = MqttAdapter("plant", _settings(allow_write_operations=True)).discover_tools()
    by_name = {t.name: t for t in tools}
    assert by_name["plant_latest_line_status"].input_schema == {
        "type": "object",
        "properties": {"max_messages": {"type": "integer", "minimum": 1, "maximum": 5}},
        "additionalProperties": False,
    }
    assert by_name["plant_publish_setpoint"].input_schema == {
        "type": "object",
        "properties": {"celsius": {"type": "number"}},
        "required": ["celsius"],
        "additionalProperties": False,
    }
    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert "topic" not in tool.input_schema["properties"]


def test_build_adapter_makes_an_mqtt_adapter():
    adapter = build_adapter(AdapterConfig(id="plant", type="mqtt", config=_settings().model_dump()))
    assert isinstance(adapter, MqttAdapter)


# --- config validation ------------------------------------------------------


@pytest.mark.parametrize(
    ("topic", "message"),
    [
        ({"name": "t", "topic": "plant/+/temp"}, "set wildcard: true"),
        ({"name": "t", "topic": "plant/#"}, "set wildcard: true"),
        ({"name": "t", "topic": "plant/temp", "wildcard": True}, "has no '\\+' or '#'"),
        ({"name": "t", "topic": "plant/#", "wildcard": True, "direction": "both"}, "can only be read"),
        ({"name": "t", "topic": "plant/#/temp", "wildcard": True}, "last one"),
        ({"name": "t", "topic": "plant/te+mp", "wildcard": True}, "whole level"),
        ({"name": "t", "topic": "plant/temp", "qos": 2}, "qos"),
        ({"name": "bad name", "topic": "plant/temp"}, "name"),
    ],
)
def test_unsafe_topics_fail_config_validation(topic, message):
    with pytest.raises(ValidationError, match=message):
        _settings(topics=[topic])


def test_unknown_keys_and_colliding_names_fail_config_validation():
    with pytest.raises(ValidationError, match="allow_write_operation"):
        _settings(allow_write_operation=True)
    with pytest.raises(ValidationError, match="write"):
        _settings(topics=[{"name": "t", "topic": "a/b", "write": True}])
    with pytest.raises(ValidationError, match="same tool name"):
        _settings(topics=[{"name": "a-b", "topic": "x"}, {"name": "a_b", "topic": "y"}])
    with pytest.raises(ValidationError, match="set together"):
        _settings(tls_client_cert_env="CERT")


def test_topic_matching_in_the_test_broker():
    assert topic_matches("plant/+/status", "plant/line1/status")
    assert topic_matches("plant/#", "plant/a/b")
    assert not topic_matches("plant/+/status", "plant/a/b/status")


# --- reads ------------------------------------------------------------------


async def test_latest_returns_the_retained_value_at_once(broker):
    broker.retained["plant/boiler/1/temperature"] = b'{"celsius": 71.5}'
    adapter = _adapter(wait_seconds=10)
    started = time.monotonic()
    result = await adapter.invoke("plant_latest_boiler_temp", {})
    assert time.monotonic() - started < 5  # did not sit out wait_seconds
    assert result == {
        "messages": [
            {"topic": "plant/boiler/1/temperature", "payload": {"celsius": 71.5}, "qos": 0, "retained": True}
        ],
        "count": 1,
        "timed_out": False,
    }
    assert broker.subscriptions == ["plant/boiler/1/temperature"]


async def test_latest_waits_for_a_live_message_without_a_retained_one(broker):
    adapter = _adapter(wait_seconds=3)
    broker.publish_later("plant/boiler/1/temperature", b"69.0", delay=0.5)
    result = await adapter.invoke("plant_latest_boiler_temp", {})
    assert result["messages"][0]["payload"] == 69.0
    assert result["messages"][0]["retained"] is False


async def test_latest_with_nothing_published_is_empty_not_an_error(broker):
    result = await _adapter().invoke("plant_latest_boiler_temp", {})
    assert result == {"messages": [], "count": 0, "timed_out": True}


async def test_wildcard_topic_collects_up_to_max_messages(broker):
    for line in ("a", "b", "c"):
        broker.retained[f"plant/line/{line}/status"] = line.encode()
    broker.retained["plant/other/x/status"] = b"not matched"
    result = await _adapter().invoke("plant_latest_line_status", {"max_messages": 2})
    assert result["count"] == 2
    assert result["timed_out"] is False
    assert all(m["topic"].startswith("plant/line/") for m in result["messages"])


async def test_payloads_that_are_text_or_too_big(broker):
    broker.retained["plant/boiler/1/temperature"] = b"x" * 50
    result = await _adapter(max_payload_bytes=10).invoke("plant_latest_boiler_temp", {})
    [message] = result["messages"]
    assert message["payload"] == "x" * 10
    assert message["payload_truncated"] is True


async def test_nothing_stays_subscribed_after_a_read(broker):
    broker.retained["plant/boiler/1/temperature"] = b"1"
    await _adapter().invoke("plant_latest_boiler_temp", {})
    deadline = time.monotonic() + 2
    while broker._subscribers and time.monotonic() < deadline:
        time.sleep(0.05)
    assert broker._subscribers == []


# --- publishing -------------------------------------------------------------


async def test_publish_sends_the_arguments_as_json_and_waits_for_puback(broker):
    adapter = _adapter(allow_write_operations=True)
    result = await adapter.invoke("plant_publish_setpoint", {"celsius": 65})
    assert result == {"published": True}
    assert broker.published == [("plant/boiler/1/setpoint", b'{"celsius":65}', 1, False)]


async def test_publish_with_retain_sets_the_retained_value(broker):
    adapter = _adapter(allow_write_operations=True)
    await adapter.invoke("plant_publish_mode", {})
    assert broker.retained["plant/boiler/1/mode"] == b"{}"


async def test_publish_is_hidden_while_writes_are_off(broker):
    with pytest.raises(AdapterError, match="Unknown tool"):
        await _adapter().invoke("plant_publish_setpoint", {"celsius": 65})
    assert broker.published == []


async def test_publish_over_max_payload_bytes_is_refused(broker):
    adapter = _adapter(allow_write_operations=True, max_payload_bytes=5)
    with pytest.raises(AdapterError, match="max_payload_bytes"):
        await adapter.invoke("plant_publish_setpoint", {"celsius": 65})
    assert broker.published == []


async def test_unconfirmed_qos1_publish_is_an_error(broker):
    broker.drop_pubacks = True
    adapter = _adapter(allow_write_operations=True, timeout_seconds=0.5)
    with pytest.raises(AdapterError, match="did not confirm the publish"):
        await adapter.invoke("plant_publish_setpoint", {"celsius": 65})


# --- failures ---------------------------------------------------------------


async def test_bad_password_is_a_clean_error_without_the_password(broker, monkeypatch):
    monkeypatch.setenv("PLANT_MQTT_URL", f"mqtt://{USER}:wrong-pass@127.0.0.1:{broker.port}")
    with pytest.raises(AdapterError, match="refused the connection") as exc_info:
        await _adapter().invoke("plant_latest_boiler_temp", {})
    assert "wrong-pass" not in str(exc_info.value)


async def test_unreachable_broker_is_a_clean_error_without_the_password(broker, monkeypatch):
    broker.stop()
    monkeypatch.setenv("PLANT_MQTT_URL", f"mqtt://{USER}:{PASSWORD}@127.0.0.1:{broker.port}")
    with pytest.raises(AdapterError, match="Could not connect") as exc_info:
        await _adapter().invoke("plant_latest_boiler_temp", {})
    assert PASSWORD not in str(exc_info.value)


async def test_refused_subscription_is_a_clean_error(broker):
    broker.refuse_subscriptions = True
    with pytest.raises(AdapterError, match="refused the subscription"):
        await _adapter().invoke("plant_latest_boiler_temp", {})


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://127.0.0.1:1883", "mqtt:// or mqtts://"),
        ("mqtt://127.0.0.1:1883/plant", "path"),
        ("mqtt://:1883", "host"),
        ("mqtt://127.0.0.1:notaport", "could not be parsed"),
    ],
)
async def test_bad_urls_are_clean_errors(monkeypatch, url, message):
    monkeypatch.setenv("PLANT_MQTT_URL", url)
    with pytest.raises(AdapterError, match=message):
        await _adapter().invoke("plant_latest_boiler_temp", {})


async def test_missing_url_env_is_a_clean_error(monkeypatch):
    monkeypatch.delenv("PLANT_MQTT_URL")
    with pytest.raises(AdapterError, match="PLANT_MQTT_URL"):
        await _adapter().invoke("plant_latest_boiler_temp", {})


async def test_mqtts_reads_tls_files_from_env(monkeypatch):
    import paho.mqtt.client as mqtt

    calls = []

    def fake_tls_set(self, ca_certs=None, certfile=None, keyfile=None, **kwargs):
        calls.append((ca_certs, certfile, keyfile))
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(mqtt.Client, "tls_set", fake_tls_set)
    monkeypatch.setenv("PLANT_MQTT_URL", "mqtts://127.0.0.1")
    monkeypatch.setenv("PLANT_CA", "/etc/plant/ca.pem")
    monkeypatch.setenv("PLANT_CERT", "/etc/plant/client.pem")
    monkeypatch.setenv("PLANT_KEY", "/etc/plant/client.key")
    adapter = _adapter(
        tls_ca_file_env="PLANT_CA", tls_client_cert_env="PLANT_CERT", tls_client_key_env="PLANT_KEY"
    )
    with pytest.raises(AdapterError, match="TLS files"):
        await adapter.invoke("plant_latest_boiler_temp", {})
    assert calls == [("/etc/plant/ca.pem", "/etc/plant/client.pem", "/etc/plant/client.key")]


async def test_unset_tls_env_is_a_clean_error(monkeypatch):
    monkeypatch.setenv("PLANT_MQTT_URL", "mqtts://127.0.0.1")
    with pytest.raises(AdapterError, match="PLANT_CA"):
        await _adapter(tls_ca_file_env="PLANT_CA").invoke("plant_latest_boiler_temp", {})


# --- through the server -----------------------------------------------------


async def test_end_to_end_call_is_audit_logged(broker, tmp_path):
    broker.retained["plant/boiler/1/temperature"] = b"70"
    config = Legacy2McpConfig(
        server=ServerConfig(name="test"),
        adapters=[AdapterConfig(id="plant", type="mqtt", config=_settings().model_dump())],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    app = Legacy2McpApp(config)
    try:
        assert "plant_publish_setpoint" not in app._tools
        [content] = await app._dispatch("plant_latest_boiler_temp", {})
        assert json.loads(content.text)["messages"][0]["payload"] == 70
        events = [json.loads(line)["event"] for line in app.audit.path.read_text().splitlines()]
        assert events == ["tool_call_start", "tool_call_success"]
    finally:
        app.close()
