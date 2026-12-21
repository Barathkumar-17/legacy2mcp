"""
Amazon SQS queue tests. No AWS account and no network: `SqsBroker` runs
against a botocore `Stubber` on a real boto3 client (with dummy credentials
and region), and the standard-chain/credential tests replace `boto3.client`.
"""

from __future__ import annotations

import json
import sys

import boto3
import pytest
from botocore.exceptions import BotoCoreError
from botocore.stub import Stubber
from pydantic import ValidationError

from legacy2mcp.adapters import queue_adapter
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.queue_adapter import QueueAdapter, SqsBroker
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    QueueAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

SQS_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/order-events"

SQS_ORDER_EVENTS = {
    "name": "order-events",
    "url": SQS_URL,
    "direction": "both",
    "max_messages": 5,
    "description": "Order status changes.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}

DEPTH = "orders_sqs_depth_order_events"
PEEK = "orders_sqs_peek_order_events"
PUBLISH = "orders_sqs_publish_order_events"


def _config(**overrides):
    config = {"broker": "sqs", "region": "us-east-1", "queues": [SQS_ORDER_EVENTS]}
    config.update(overrides)
    return config


def _settings(**overrides) -> QueueAdapterSettings:
    return QueueAdapterSettings.model_validate(_config(**overrides))


def _sqs_client():
    return boto3.client(
        "sqs",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )


def _sqs_broker(settings, client):
    broker = SqsBroker(settings)

    def _fixed_client():
        return client

    broker._make_client = _fixed_client
    return broker


def _app(tmp_path, broker, monkeypatch, **overrides) -> Legacy2McpApp:
    app_config = Legacy2McpConfig(
        server=ServerConfig(name="sqs"),
        adapters=[AdapterConfig(id="orders_sqs", type="queue", config=_config(**overrides))],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    monkeypatch.setattr(queue_adapter, "build_broker", lambda settings: broker)
    return Legacy2McpApp(app_config)


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- config -------------------------------------------------------------------


def test_sqs_requires_a_per_queue_url_and_caps_peek_at_ten():
    with pytest.raises(ValidationError, match="url is required for broker 'sqs'"):
        _settings(queues=[{"name": "order-events"}])
    with pytest.raises(ValidationError, match="https://"):
        _settings(
            queues=[{"name": "order-events", "url": "http://sqs.us-east-1.amazonaws.com/1/q"}]
        )
    with pytest.raises(ValidationError, match="without credentials"):
        _settings(
            queues=[
                {"name": "order-events", "url": "https://user:pass@sqs.us-east-1.amazonaws.com/1/q"}
            ]
        )
    with pytest.raises(ValidationError, match="query or fragment"):
        _settings(queues=[{**SQS_ORDER_EVENTS, "url": SQS_URL + "?x=1"}])
    with pytest.raises(ValidationError, match="query or fragment"):
        _settings(queues=[{**SQS_ORDER_EVENTS, "url": SQS_URL + "#frag"}])
    with pytest.raises(ValidationError, match="https://"):
        _settings(queues=[{**SQS_ORDER_EVENTS, "url": SQS_URL + " bad"}])
    with pytest.raises(ValidationError, match="cannot exceed 10"):
        _settings(queues=[{**SQS_ORDER_EVENTS, "max_messages": 11}])


def test_sqs_allows_http_only_for_localhost():
    settings = _settings(
        queues=[{**SQS_ORDER_EVENTS, "url": "http://localhost:4566/000000000000/order-events"}]
    )
    assert settings.queues[0].url.startswith("http://localhost")


def test_sqs_refuses_other_broker_keys_and_url_env():
    with pytest.raises(ValidationError, match="url_env only applies to broker 'rabbitmq' or 'kafka'"):
        _settings(url_env="ORDERS_AMQP_URL")
    with pytest.raises(ValidationError, match="queue_manager does not apply to broker 'sqs'"):
        _settings(queue_manager="QM1")
    with pytest.raises(ValidationError, match="security_protocol does not apply to broker 'sqs'"):
        _settings(security_protocol="SASL_SSL")
    with pytest.raises(ValidationError, match="user_env, password_env does not apply to broker 'sqs'"):
        _settings(user_env="KAFKA_USER", password_env="KAFKA_PASSWORD")


def test_other_brokers_refuse_sqs_keys_and_queue_fields():
    with pytest.raises(ValidationError, match="region only applies to broker 'sqs'"):
        QueueAdapterSettings.model_validate(
            {"url_env": "ORDERS_AMQP_URL", "region": "us-east-1", "queues": []}
        )
    with pytest.raises(ValidationError, match="access_key_id_env only applies to broker 'sqs'"):
        QueueAdapterSettings.model_validate(
            {
                "broker": "ibmmq",
                "queue_manager": "QM1",
                "channel": "C",
                "host": "h",
                "access_key_id_env": "SQS_KEY",
            }
        )
    with pytest.raises(ValidationError, match="url only applies to broker 'sqs'"):
        QueueAdapterSettings.model_validate(
            {"url_env": "ORDERS_AMQP_URL", "queues": [{"name": "q", "url": SQS_URL}]}
        )
    with pytest.raises(ValidationError, match="allow_redrive_peek only applies to broker 'sqs'"):
        QueueAdapterSettings.model_validate(
            {
                "url_env": "ORDERS_AMQP_URL",
                "queues": [{"name": "q", "allow_redrive_peek": True}],
            }
        )


def test_sqs_credential_env_names_must_be_paired():
    with pytest.raises(ValidationError, match="set together"):
        _settings(access_key_id_env="SQS_KEY")
    with pytest.raises(ValidationError, match="set together"):
        _settings(secret_access_key_env="SQS_SECRET")
    with pytest.raises(ValidationError, match="session_token_env needs"):
        _settings(session_token_env="SQS_TOKEN")
    settings = _settings(
        access_key_id_env="SQS_KEY",
        secret_access_key_env="SQS_SECRET",
        session_token_env="SQS_TOKEN",
    )
    assert settings.access_key_id_env == "SQS_KEY"


def test_sqs_settings_dump_validates_again():
    settings = _settings()
    QueueAdapterSettings.model_validate(settings.model_dump())


# --- tools/list ---------------------------------------------------------------


def test_build_adapter_makes_an_sqs_broker():
    adapter = build_adapter(AdapterConfig(id="orders_sqs", type="queue", config=_config()))
    assert isinstance(adapter, QueueAdapter)
    assert isinstance(adapter.broker, SqsBroker)


def test_sqs_adds_depth_and_keeps_publish_opt_in():
    settings = _settings()
    adapter = QueueAdapter("orders_sqs", settings, broker=SqsBroker(settings))
    assert [t.name for t in adapter.discover_tools()] == [DEPTH, PEEK]

    write_settings = _settings(allow_write_operations=True)
    with_writes = QueueAdapter("orders_sqs", write_settings, broker=SqsBroker(write_settings))
    depth, peek, publish = with_writes.discover_tools()
    assert [depth.name, peek.name, publish.name] == [DEPTH, PEEK, PUBLISH]
    assert depth.input_schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    assert depth.metadata["queue_operation"] == "depth"
    assert depth.metadata["side_effect"] == "read"
    assert "visible" in depth.description
    assert "maxReceiveCount" in peek.description
    assert "redelivered" in peek.description
    assert "requeue" not in peek.description
    assert "DeleteMessage" in peek.description or "deleting" in peek.description


def test_sqs_peek_false_drops_peek_but_keeps_depth():
    settings = _settings(queues=[{**SQS_ORDER_EVENTS, "peek": False}])
    adapter = QueueAdapter("orders_sqs", settings, broker=SqsBroker(settings))
    assert [t.name for t in adapter.discover_tools()] == [DEPTH]


def test_sqs_write_only_queue_has_no_depth_or_peek():
    settings = _settings(
        allow_write_operations=True,
        queues=[{"name": "commands", "url": SQS_URL, "direction": "write"}],
    )
    adapter = QueueAdapter("orders_sqs", settings, broker=SqsBroker(settings))
    assert [t.name for t in adapter.discover_tools()] == ["orders_sqs_publish_commands"]


# --- depth --------------------------------------------------------------------


def test_sqs_depth_reads_approximate_counts():
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {
            "Attributes": {
                "ApproximateNumberOfMessages": "3",
                "ApproximateNumberOfMessagesNotVisible": "1",
                "ApproximateNumberOfMessagesDelayed": "2",
            }
        },
        {
            "QueueUrl": SQS_URL,
            "AttributeNames": [
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
                "ApproximateNumberOfMessagesDelayed",
            ],
        },
    )
    broker = _sqs_broker(_settings(), client)
    stubber.activate()
    try:
        assert broker.depth("order-events") == {
            "visible": 3,
            "in_flight": 1,
            "delayed": 2,
            "approximate": True,
        }
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()


# --- peek ---------------------------------------------------------------------


def test_sqs_peek_is_visibility_zero_and_never_deletes():
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {"Attributes": {}},
        {"QueueUrl": SQS_URL, "AttributeNames": ["RedrivePolicy"]},
    )
    stubber.add_response(
        "receive_message",
        {
            "Messages": [
                {
                    "MessageId": "m1",
                    "ReceiptHandle": "r1",
                    "Body": json.dumps({"orderId": 1}),
                    "Attributes": {"ApproximateReceiveCount": "1"},
                },
                {
                    "MessageId": "m2",
                    "ReceiptHandle": "r2",
                    "Body": "plain text",
                    "Attributes": {"ApproximateReceiveCount": "3"},
                    "MessageAttributes": {
                        "source": {"StringValue": "legacy", "DataType": "String"}
                    },
                },
            ]
        },
        {
            "QueueUrl": SQS_URL,
            "MaxNumberOfMessages": 5,
            "VisibilityTimeout": 0,
            "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            "MessageAttributeNames": ["All"],
        },
    )
    broker = _sqs_broker(_settings(), client)
    stubber.activate()
    try:
        messages = broker.peek("order-events", 5, 5.0)
    finally:
        stubber.deactivate()
    assert [(m.body, m.headers, m.redelivered) for m in messages] == [
        (b'{"orderId": 1}', {}, False),
        (b"plain text", {"source": "legacy"}, True),
    ]
    stubber.assert_no_pending_responses()


def test_sqs_peek_caps_max_messages_at_ten():
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {"Attributes": {}},
        {"QueueUrl": SQS_URL, "AttributeNames": ["RedrivePolicy"]},
    )
    stubber.add_response(
        "receive_message",
        {"Messages": []},
        {
            "QueueUrl": SQS_URL,
            "MaxNumberOfMessages": 10,
            "VisibilityTimeout": 0,
            "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            "MessageAttributeNames": ["All"],
        },
    )
    broker = _sqs_broker(_settings(), client)
    stubber.activate()
    try:
        assert broker.peek("order-events", 50, 5.0) == []
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()


def test_sqs_peek_refuses_redrive_queue_by_default():
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {
            "Attributes": {
                "RedrivePolicy": (
                    '{"deadLetterTargetArn":"arn:aws:sqs:us-east-1:123:dlq",'
                    '"maxReceiveCount":"5"}'
                )
            }
        },
        {"QueueUrl": SQS_URL, "AttributeNames": ["RedrivePolicy"]},
    )
    broker = _sqs_broker(_settings(), client)
    stubber.activate()
    try:
        with pytest.raises(AdapterError, match="redrive policy"):
            broker.peek("order-events", 5, 5.0)
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()


def test_sqs_peek_allows_redrive_queue_when_configured():
    settings = _settings(queues=[{**SQS_ORDER_EVENTS, "allow_redrive_peek": True}])
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "receive_message",
        {
            "Messages": [
                {
                    "MessageId": "m1",
                    "ReceiptHandle": "r1",
                    "Body": "x",
                    "Attributes": {"ApproximateReceiveCount": "1"},
                }
            ]
        },
        {
            "QueueUrl": SQS_URL,
            "MaxNumberOfMessages": 5,
            "VisibilityTimeout": 0,
            "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            "MessageAttributeNames": ["All"],
        },
    )
    broker = _sqs_broker(settings, client)
    stubber.activate()
    try:
        assert [m.body for m in broker.peek("order-events", 5, 5.0)] == [b"x"]
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()


# --- publish ------------------------------------------------------------------


def test_sqs_publish_rejects_non_utf8_before_calling_aws():
    broker = SqsBroker(_settings())
    with pytest.raises(AdapterError, match="not valid UTF-8"):
        broker.publish("order-events", b"\xff", {})


# --- errors and credentials ---------------------------------------------------


def test_sqs_client_errors_become_clean_adapter_errors():
    expected = {
        "QueueUrl": SQS_URL,
        "AttributeNames": [
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
            "ApproximateNumberOfMessagesDelayed",
        ],
    }
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_client_error(
        "get_queue_attributes",
        service_error_code="AWS.SimpleQueueService.NonExistentQueue",
        service_message="The specified queue does not exist.",
        http_status_code=400,
        expected_params=expected,
    )
    broker = _sqs_broker(_settings(), client)
    stubber.activate()
    try:
        with pytest.raises(AdapterError, match="does not exist"):
            broker.depth("order-events")
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()

    stubber = Stubber(client)
    stubber.add_client_error(
        "get_queue_attributes",
        service_error_code="AccessDenied",
        service_message="Access to the resource is denied.",
        http_status_code=403,
        expected_params=expected,
    )
    stubber.activate()
    try:
        with pytest.raises(AdapterError, match="AccessDenied"):
            broker.depth("order-events")
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()


def test_sqs_botocore_errors_become_clean_adapter_errors():
    class BrokenClient:
        def get_queue_attributes(self, **kwargs):
            raise BotoCoreError()

    broker = SqsBroker(_settings())
    broker._make_client = lambda: BrokenClient()
    with pytest.raises(AdapterError, match="SQS depth for queue 'order-events' failed: BotoCoreError"):
        broker.depth("order-events")


def test_sqs_credentials_from_standard_chain_or_named_env_vars(monkeypatch):
    import boto3 as boto3_module

    calls = []

    def fake_client(service, **kwargs):
        calls.append((service, kwargs))
        return object()

    monkeypatch.setattr(boto3_module, "client", fake_client)
    broker = SqsBroker(_settings(region="eu-west-1"))
    broker._make_client()
    service, kwargs = calls[-1]
    assert service == "sqs"
    assert kwargs["region_name"] == "eu-west-1"
    assert set(kwargs) == {"region_name", "config"}
    assert kwargs["config"].connect_timeout == 5.0
    assert kwargs["config"].read_timeout == 5.0

    # Without region in config, the AWS chain decides: no region_name kwarg.
    broker = SqsBroker(_settings(region=None))
    broker._make_client()
    _, kwargs = calls[-1]
    assert "region_name" not in kwargs

    monkeypatch.setenv("SQS_KEY", "key-value")
    monkeypatch.setenv("SQS_SECRET", "secret-value")
    monkeypatch.setenv("SQS_TOKEN", "token-value")
    broker = SqsBroker(
        _settings(
            region="eu-west-1",
            access_key_id_env="SQS_KEY",
            secret_access_key_env="SQS_SECRET",
            session_token_env="SQS_TOKEN",
        )
    )
    broker._make_client()
    _, kwargs = calls[-1]
    assert kwargs["aws_access_key_id"] == "key-value"
    assert kwargs["aws_secret_access_key"] == "secret-value"
    assert kwargs["aws_session_token"] == "token-value"

    monkeypatch.delenv("SQS_SECRET")
    with pytest.raises(AdapterError, match="SQS_SECRET"):
        broker._make_client()


def test_sqs_missing_boto3_is_a_clean_adapter_error(monkeypatch):
    broker = SqsBroker(_settings())
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(AdapterError, match=r"legacy2mcp\[queue-sqs\]"):
        broker.depth("order-events")


def test_sqs_unknown_queue_is_a_clean_adapter_error():
    broker = SqsBroker(_settings())
    with pytest.raises(AdapterError, match="not configured on this adapter"):
        broker.depth("other-queue")


# --- end-to-end through the server --------------------------------------------


async def test_sqs_depth_tool_through_server_is_audit_logged(tmp_path, monkeypatch):
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {"Attributes": {"ApproximateNumberOfMessages": "4"}},
        {
            "QueueUrl": SQS_URL,
            "AttributeNames": [
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
                "ApproximateNumberOfMessagesDelayed",
            ],
        },
    )
    broker = _sqs_broker(_settings(), client)
    app = _app(tmp_path, broker, monkeypatch)
    stubber.activate()
    try:
        assert await _call(app, DEPTH, {}) == {
            "visible": 4,
            "in_flight": 0,
            "delayed": 0,
            "approximate": True,
        }
        with pytest.raises(ValueError, match="Additional properties"):
            await _call(app, DEPTH, {"queue": "other"})
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert any(e.get("tool") == DEPTH for e in events)


async def test_sqs_peek_tool_through_server_parses_and_truncates_bodies(tmp_path, monkeypatch):
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "get_queue_attributes",
        {"Attributes": {}},
        {"QueueUrl": SQS_URL, "AttributeNames": ["RedrivePolicy"]},
    )
    stubber.add_response(
        "receive_message",
        {
            "Messages": [
                {
                    "MessageId": "m1",
                    "ReceiptHandle": "r1",
                    "Body": '{"orderId": 1, "status": "paid"}',
                    "Attributes": {"ApproximateReceiveCount": "1"},
                },
                {
                    "MessageId": "m2",
                    "ReceiptHandle": "r2",
                    "Body": "x" * 200,
                    "Attributes": {"ApproximateReceiveCount": "1"},
                },
            ]
        },
        {
            "QueueUrl": SQS_URL,
            "MaxNumberOfMessages": 2,
            "VisibilityTimeout": 0,
            "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            "MessageAttributeNames": ["All"],
        },
    )
    broker = _sqs_broker(_settings(max_body_bytes=64), client)
    app = _app(tmp_path, broker, monkeypatch, max_body_bytes=64)
    stubber.activate()
    try:
        result = await _call(app, PEEK, {"max_messages": 2})
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()
    assert result["count"] == 2
    assert result["truncated"] is True
    assert result["messages"][0]["body"] == {"orderId": 1, "status": "paid"}
    assert result["messages"][0]["redelivered"] is False
    assert result["messages"][1]["body_truncated"] is True
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert any(e.get("tool") == PEEK for e in events)


async def test_sqs_publish_sends_json_and_is_audit_logged(tmp_path, monkeypatch):
    client = _sqs_client()
    stubber = Stubber(client)
    stubber.add_response(
        "send_message",
        {"MessageId": "msg-1"},
        {"QueueUrl": SQS_URL, "MessageBody": '{"orderId":7,"status":"shipped"}'},
    )
    settings = _settings(allow_write_operations=True)
    broker = _sqs_broker(settings, client)
    app = _app(tmp_path, broker, monkeypatch, allow_write_operations=True)
    stubber.activate()
    try:
        assert await _call(
            app, PUBLISH, {"orderId": 7, "status": "shipped"}
        ) == {"published": True, "message_id": "msg-1"}
    finally:
        stubber.deactivate()
    stubber.assert_no_pending_responses()
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert PUBLISH in [e.get("tool") for e in events]
