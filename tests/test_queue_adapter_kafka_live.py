"""
Kafka queue tools against a real broker, through the same dispatch path an MCP
tools/call takes (argument validation, adapter call, JSON result). Skipped
unless confluent-kafka is installed and LEGACY2MCP_TEST_KAFKA_BOOTSTRAP points
at a broker this test may create and delete scratch topics on, e.g.:

    pip install -e ".[dev,kafka]"
    docker run -d --rm -p 9092:9092 apache/kafka-native:4.1.1
    LEGACY2MCP_TEST_KAFKA_BOOTSTRAP=localhost:9092 pytest tests/test_queue_adapter_kafka_live.py

Each test gets its own 3-partition topic, created here with the admin client:
the adapter itself never creates one.
"""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest

from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

confluent_kafka = pytest.importorskip("confluent_kafka")
from confluent_kafka.admin import AdminClient, NewTopic  # noqa: E402

BOOTSTRAP_ENV = "LEGACY2MCP_TEST_KAFKA_BOOTSTRAP"
pytestmark = pytest.mark.skipif(
    not os.environ.get(BOOTSTRAP_ENV), reason=f"{BOOTSTRAP_ENV} is not set"
)

PARTITIONS = 3


def _bootstrap() -> str:
    return os.environ[BOOTSTRAP_ENV]


def _admin() -> AdminClient:
    return AdminClient({"bootstrap.servers": _bootstrap()})


def _wait_until_ready(topic: str) -> None:
    """A new topic's metadata can name a leader a moment before that leader
    answers offset requests (NOT_LEADER_FOR_PARTITION), so wait for both."""
    probe = confluent_kafka.Consumer(
        {"bootstrap.servers": _bootstrap(), "group.id": f"l2m-probe-{uuid.uuid4().hex[:8]}"}
    )
    try:
        for _ in range(100):
            found = probe.list_topics(topic, timeout=5).topics.get(topic)
            if found is not None and found.error is None and len(found.partitions) == PARTITIONS:
                try:
                    for partition in range(PARTITIONS):
                        probe.get_watermark_offsets(
                            confluent_kafka.TopicPartition(topic, partition), timeout=5
                        )
                    return
                except confluent_kafka.KafkaException:
                    pass
            time.sleep(0.2)
    finally:
        probe.close()
    raise AssertionError(f"topic {topic} did not become ready")


@pytest.fixture()
def topic():
    name = f"l2m-orders-{uuid.uuid4().hex[:8]}"
    admin = _admin()
    for future in admin.create_topics(
        [NewTopic(name, num_partitions=PARTITIONS, replication_factor=1)]
    ).values():
        future.result(timeout=30)
    _wait_until_ready(name)
    yield name
    for future in admin.delete_topics([name]).values():
        future.result(timeout=30)


def _produce(topic: str, items: list[tuple[int, dict, int]]) -> None:
    """Write (partition, body, timestamp_ms) records straight to the topic."""
    producer = confluent_kafka.Producer({"bootstrap.servers": _bootstrap(), "acks": "all"})
    errors = []
    for partition, body, timestamp in items:
        producer.produce(
            topic,
            value=json.dumps(body).encode(),
            partition=partition,
            timestamp=timestamp,
            on_delivery=lambda err, msg: errors.append(err) if err else None,
        )
    assert producer.flush(30) == 0
    assert errors == []


def _config(topic_name, allow_write_operations=False, **overrides):
    config = {
        "broker": "kafka",
        "url_env": BOOTSTRAP_ENV,
        "allow_write_operations": allow_write_operations,
        "timeout_seconds": 10,
        "queues": [
            {
                "name": topic_name,
                "direction": "both",
                "max_messages": 10,
                "fields": [
                    {"name": "orderId", "type": "integer", "required": True},
                    {"name": "status", "type": "string"},
                ],
            }
        ],
    }
    config.update(overrides)
    return config


def _app(tmp_path, topic_name, **kwargs):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="kafka-live"),
            adapters=[
                AdapterConfig(id="orders_kafka", type="queue", config=_config(topic_name, **kwargs))
            ],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


def _tool(verb: str, topic_name: str) -> str:
    return f"orders_kafka_{verb}_{topic_name.replace('-', '_')}"


def _peek_group_offsets(admin: AdminClient, topic_name: str) -> dict[str, list]:
    """Every `legacy2mcp-peek-*` group the broker knows of that has an offset
    stored for this topic. A peek never commits, so this must stay empty."""
    listed = admin.list_consumer_groups(request_timeout=10).result()
    stored = {}
    for group in listed.valid:
        if not group.group_id.startswith("legacy2mcp-peek-"):
            continue
        request = [confluent_kafka.ConsumerGroupTopicPartitions(group.group_id)]
        [future] = admin.list_consumer_group_offsets(request).values()
        offsets = [
            (tp.partition, tp.offset)
            for tp in future.result().topic_partitions
            if tp.topic == topic_name and tp.offset >= 0
        ]
        if offsets:
            stored[group.group_id] = offsets
    return stored


@pytest.mark.asyncio
async def test_publish_then_peek_returns_it_with_partition_and_offset(tmp_path, topic):
    app = _app(tmp_path, topic, allow_write_operations=True)
    try:
        published = await _call(app, _tool("publish", topic), {"orderId": 7, "status": "paid"})
        assert published["published"] is True
        partition, offset = published["message_id"].split(":")
        assert 0 <= int(partition) < PARTITIONS and int(offset) >= 0

        result = await _call(app, _tool("peek", topic), {})
        assert result["count"] == 1 and result["truncated"] is False
        [message] = result["messages"]
        assert message["body"] == {"orderId": 7, "status": "paid"}
        assert message["headers"]["partition"] == partition
        assert message["headers"]["offset"] == offset
        assert message["headers"]["timestamp"].endswith("Z")
        assert "redelivered" not in message
    finally:
        app.close()


@pytest.mark.asyncio
async def test_peek_returns_the_newest_n_across_partitions(tmp_path, topic):
    base = int(time.time() * 1000) - 60_000
    # Nine messages, round-robin over the partitions, one second apart.
    _produce(topic, [(i % PARTITIONS, {"orderId": i}, base + i * 1000) for i in range(9)])
    app = _app(tmp_path, topic)
    try:
        result = await _call(app, _tool("peek", topic), {"max_messages": 4})
        assert result["count"] == 4 and result["truncated"] is True
        assert [m["body"]["orderId"] for m in result["messages"]] == [5, 6, 7, 8]
        assert [m["headers"]["partition"] for m in result["messages"]] == ["2", "0", "1", "2"]
    finally:
        app.close()


@pytest.mark.asyncio
async def test_peek_consumes_nothing_and_leaves_a_real_group_where_it_was(tmp_path, topic):
    base = int(time.time() * 1000) - 60_000
    _produce(topic, [(0, {"orderId": i}, base + i * 1000) for i in range(3)])
    admin = _admin()
    # A real consumer group that has processed offset 0 of partition 0.
    real_group = f"l2m-real-{uuid.uuid4().hex[:8]}"
    committer = confluent_kafka.Consumer(
        {"bootstrap.servers": _bootstrap(), "group.id": real_group, "enable.auto.commit": False}
    )
    committer.commit(offsets=[confluent_kafka.TopicPartition(topic, 0, 1)], asynchronous=False)
    committer.close()

    app = _app(tmp_path, topic)
    try:
        first = await _call(app, _tool("peek", topic), {})
        second = await _call(app, _tool("peek", topic), {})
    finally:
        app.close()

    assert [m["body"]["orderId"] for m in first["messages"]] == [0, 1, 2]
    assert second["messages"] == first["messages"]
    # No peek group stored an offset for this topic.
    assert _peek_group_offsets(admin, topic) == {}
    # The real group still resumes from its own committed position.
    reader = confluent_kafka.Consumer(
        {
            "bootstrap.servers": _bootstrap(),
            "group.id": real_group,
            "enable.auto.commit": False,
            "auto.offset.reset": "latest",
        }
    )
    try:
        reader.subscribe([topic])
        msg = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            msg = reader.poll(1.0)
            if msg is not None and msg.error() is None:
                break
        assert msg is not None and msg.error() is None
        assert (msg.partition(), msg.offset()) == (0, 1)
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_a_missing_topic_is_a_clean_error_and_is_not_created(tmp_path):
    missing = f"l2m-missing-{uuid.uuid4().hex[:8]}"
    app = _app(tmp_path, missing, allow_write_operations=True)
    try:
        for tool, arguments in (("peek", {}), ("publish", {"orderId": 1})):
            with pytest.raises(ValueError, match=f"Topic '{missing}' does not exist on the broker."):
                await _call(app, _tool(tool, missing), arguments)
    finally:
        app.close()
    found = _admin().list_topics(timeout=10).topics
    assert missing not in found


@pytest.mark.asyncio
async def test_publish_is_not_a_tool_while_writes_are_off(tmp_path, topic):
    app = _app(tmp_path, topic, allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, _tool("publish", topic), {"orderId": 1})
        assert (await _call(app, _tool("peek", topic), {}))["count"] == 0
    finally:
        app.close()


@pytest.mark.asyncio
async def test_an_unreachable_broker_fails_without_echoing_servers_or_password(
    tmp_path, monkeypatch, capfd
):
    monkeypatch.setenv("L2M_DEAD_KAFKA", "127.0.0.1:1")
    monkeypatch.setenv("L2M_DEAD_KAFKA_USER", "svc")
    monkeypatch.setenv("L2M_DEAD_KAFKA_PASSWORD", "s3cret")
    app = _app(
        tmp_path,
        "orders",
        url_env="L2M_DEAD_KAFKA",
        timeout_seconds=2,
        security_protocol="SASL_PLAINTEXT",
        sasl_mechanism="PLAIN",
        user_env="L2M_DEAD_KAFKA_USER",
        password_env="L2M_DEAD_KAFKA_PASSWORD",
    )
    try:
        with pytest.raises(ValueError) as info:
            await _call(app, _tool("peek", "orders"), {})
    finally:
        app.close()
    message = str(info.value)
    assert "'L2M_DEAD_KAFKA'" in message
    assert "127.0.0.1:1" not in message and "s3cret" not in message
    # librdkafka's own log lines went to the adapter's logger, not stderr.
    out, err = capfd.readouterr()
    assert "127.0.0.1:1" not in err and "s3cret" not in err
