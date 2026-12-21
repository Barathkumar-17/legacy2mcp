"""
Kafka queue tests. No broker and no confluent-kafka needed: `KafkaBroker` runs
against a fake `confluent_kafka` module that keeps each topic's partitions in
memory and records every client call (assign, subscribe, commit, produce), so a
test can assert what a peek did to the cluster, not only what it returned. The
same paths run against a real broker in tests/test_queue_adapter_kafka_live.py,
which is skipped without one.

What the fake deliberately does not do: it never refuses a commit or a
subscribe, so "peek commits nothing and joins no group" is asserted from the
calls the broker made, not from the fake's good manners.
"""

from __future__ import annotations

import itertools
import json
import logging
import sys
import time
import types

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.queue_adapter import KafkaBroker, QueueAdapter, _KafkaLog
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    QueueAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

BOOTSTRAP = "kafka-1.internal:9092,kafka-2.internal:9092"
PASSWORD = "s3cret-pw"

# --- a fake confluent_kafka ---------------------------------------------------


class FakeKafkaError:
    UNKNOWN_TOPIC_OR_PART = 3
    TOPIC_AUTHORIZATION_FAILED = 29
    _PARTITION_EOF = -191
    _MSG_TIMED_OUT = -192
    _TRANSPORT = -195
    _NAMES = {
        3: "UNKNOWN_TOPIC_OR_PART",
        29: "TOPIC_AUTHORIZATION_FAILED",
        -191: "_PARTITION_EOF",
        -192: "_MSG_TIMED_OUT",
        -195: "_TRANSPORT",
    }

    def __init__(self, code: int, text: str = ""):
        self._code = code
        self._text = text

    def code(self) -> int:
        return self._code

    def name(self) -> str:
        return self._NAMES.get(self._code, f"ERR_{self._code}")

    def __str__(self) -> str:
        # librdkafka's text names brokers: the adapter must not echo it.
        return self._text or self.name()


class FakeKafkaException(Exception):
    pass


class FakeTopicPartition:
    def __init__(self, topic, partition=-1, offset=-1001):
        self.topic = topic
        self.partition = partition
        self.offset = offset

    def __repr__(self):
        return f"TP({self.topic}, {self.partition}, {self.offset})"


class FakeRecord:
    def __init__(self, topic, partition, offset, value, key, headers, timestamp):
        self._topic = topic
        self._partition = partition
        self._offset = offset
        self._value = value
        self._key = key
        self._headers = headers
        self._timestamp = timestamp

    def topic(self):
        return self._topic

    def partition(self):
        return self._partition

    def offset(self):
        return self._offset

    def value(self):
        return self._value

    def key(self):
        return self._key

    def headers(self):
        return self._headers

    def timestamp(self):
        if self._timestamp is None:
            return (0, -1)  # TIMESTAMP_NOT_AVAILABLE
        return (1, self._timestamp)  # TIMESTAMP_CREATE_TIME

    def error(self):
        return None


class FakeEvent:
    """What poll() returns for an error or end-of-partition event."""

    def __init__(self, topic, partition, error):
        self._topic = topic
        self._partition = partition
        self._error = error

    def topic(self):
        return self._topic

    def partition(self):
        return self._partition

    def offset(self):
        return -1

    def error(self):
        return self._error


class FakePartition:
    def __init__(self):
        self.records: dict[int, FakeRecord] = {}
        self.low = 0
        self.high = 0  # the next offset, so the high watermark


class FakeCluster:
    def __init__(self):
        self.topics: dict[str, list[FakePartition]] = {}
        self.clock = itertools.count(1_766_275_200_000, 1000)  # ms, one second apart
        # Every consumer group offset ever committed: group -> {(topic, partition): offset}.
        self.committed: dict[str, dict[tuple[str, int], int]] = {}

    def add_topic(self, name, partitions=3):
        self.topics[name] = [FakePartition() for _ in range(partitions)]

    def append(self, topic, partition, value, key=None, headers=None, timestamp="auto"):
        part = self.topics[topic][partition]
        offset = part.high
        if timestamp == "auto":
            timestamp = next(self.clock)
        part.records[offset] = FakeRecord(topic, partition, offset, value, key, headers, timestamp)
        part.high += 1
        return offset

    def skip(self, topic, partition, count=1):
        """Offsets with no readable record: transaction markers, compacted away."""
        self.topics[topic][partition].high += count

    def metadata(self, topic):
        if topic in self.topics:
            parts = {i: types.SimpleNamespace(id=i) for i in range(len(self.topics[topic]))}
            entry = types.SimpleNamespace(topic=topic, partitions=parts, error=None)
        else:
            # What librdkafka answers for a topic that isn't there, with
            # allow.auto.create.topics off: an entry carrying an error.
            entry = types.SimpleNamespace(
                topic=topic,
                partitions={},
                error=FakeKafkaError(FakeKafkaError.UNKNOWN_TOPIC_OR_PART),
            )
        return types.SimpleNamespace(topics={topic: entry})


class FakeConsumer:
    def __init__(self, ck, config, logger=None):
        self.ck = ck
        self.config = dict(config)
        self.logger = logger
        self.calls: list[tuple] = []
        self.positions: dict[int, int] = {}
        self.topic: str | None = None
        self.eof_sent: set[int] = set()
        self.closed = False
        ck.consumers.append(self)
        if ck.consumer_error is not None:
            raise ck.consumer_error

    def list_topics(self, topic=None, timeout=-1):
        self.calls.append(("list_topics", topic, timeout))
        if self.ck.metadata_error is not None:
            raise self.ck.metadata_error
        return self.ck.cluster.metadata(topic)

    def get_watermark_offsets(self, tp, timeout=None, cached=False):
        self.calls.append(("get_watermark_offsets", tp.topic, tp.partition, cached))
        part = self.ck.cluster.topics[tp.topic][tp.partition]
        return part.low, part.high

    def assign(self, partitions):
        self.calls.append(("assign", [(tp.topic, tp.partition, tp.offset) for tp in partitions]))
        for tp in partitions:
            self.topic = tp.topic
            self.positions[tp.partition] = tp.offset
        for hook in self.ck.after_assign:
            hook()

    def subscribe(self, topics, **kwargs):
        self.calls.append(("subscribe", list(topics)))

    def commit(self, message=None, offsets=None, asynchronous=True):
        self.calls.append(("commit",))
        group = self.config["group.id"]
        stored = self.ck.cluster.committed.setdefault(group, {})
        for partition, offset in self.positions.items():
            stored[(self.topic, partition)] = offset

    def poll(self, timeout=None):
        self.calls.append(("poll",))
        if self.ck.poll_error is not None:
            error, self.ck.poll_error = self.ck.poll_error, None
            return FakeEvent(self.topic, 0, error)
        for partition in sorted(self.positions):
            part = self.ck.cluster.topics[self.topic][partition]
            position = self.positions[partition]
            readable = [o for o in part.records if o >= position]
            if readable:
                offset = min(readable)
                self.positions[partition] = offset + 1
                return part.records[offset]
            if self.config.get("enable.partition.eof") and partition not in self.eof_sent:
                self.eof_sent.add(partition)
                return FakeEvent(
                    self.topic, partition, FakeKafkaError(FakeKafkaError._PARTITION_EOF)
                )
        return None

    def close(self):
        self.calls.append(("close",))
        self.closed = True


class FakeProducer:
    def __init__(self, ck, config, logger=None):
        self.ck = ck
        self.config = dict(config)
        self.logger = logger
        self.calls: list[tuple] = []
        self.pending: list[tuple] = []
        ck.producers.append(self)

    def list_topics(self, topic=None, timeout=-1):
        self.calls.append(("list_topics", topic, timeout))
        if self.ck.metadata_error is not None:
            raise self.ck.metadata_error
        return self.ck.cluster.metadata(topic)

    def produce(self, topic, value=None, key=None, headers=None, on_delivery=None, **kwargs):
        self.calls.append(("produce", topic, value, headers))
        self.pending.append((topic, value, headers, on_delivery))

    def flush(self, timeout=None):
        self.calls.append(("flush", timeout))
        if self.ck.flush_stuck:
            return len(self.pending)
        while self.pending:
            topic, value, headers, on_delivery = self.pending.pop(0)
            if self.ck.delivery_error is not None:
                on_delivery(self.ck.delivery_error, FakeRecord(topic, -1, -1001, value, None, headers, None))
            elif topic not in self.ck.cluster.topics:
                on_delivery(
                    FakeKafkaError(FakeKafkaError.UNKNOWN_TOPIC_OR_PART),
                    FakeRecord(topic, -1, -1001, value, None, headers, None),
                )
            else:
                partition = self.ck.produce_partition
                offset = self.ck.cluster.append(topic, partition, value, headers=headers)
                on_delivery(None, self.ck.cluster.topics[topic][partition].records[offset])
        return 0

    def purge(self, in_queue=True, in_flight=True, blocking=True):
        self.calls.append(("purge",))
        self.pending.clear()


@pytest.fixture()
def fake_kafka(monkeypatch):
    ck = types.ModuleType("confluent_kafka")
    ck.KafkaError = FakeKafkaError
    ck.KafkaException = FakeKafkaException
    ck.TopicPartition = FakeTopicPartition
    ck.cluster = FakeCluster()
    ck.consumers: list[FakeConsumer] = []
    ck.producers: list[FakeProducer] = []
    ck.consumer_error = None
    ck.metadata_error = None
    ck.poll_error = None
    ck.delivery_error = None
    ck.flush_stuck = False
    ck.produce_partition = 0
    ck.after_assign: list = []
    ck.Consumer = lambda config, logger=None: FakeConsumer(ck, config, logger)
    ck.Producer = lambda config, logger=None: FakeProducer(ck, config, logger)
    monkeypatch.setitem(sys.modules, "confluent_kafka", ck)
    monkeypatch.setenv("ORDERS_KAFKA_BOOTSTRAP", BOOTSTRAP)
    return ck


ORDERS = {
    "name": "orders.events",
    "direction": "both",
    "max_messages": 5,
    "description": "Order status changes.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}


def _config(**overrides):
    config = {"broker": "kafka", "url_env": "ORDERS_KAFKA_BOOTSTRAP", "queues": [ORDERS]}
    config.update(overrides)
    return config


def _settings(**overrides) -> QueueAdapterSettings:
    return QueueAdapterSettings.model_validate(_config(**overrides))


def _sasl(**overrides):
    return {
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": "SCRAM-SHA-512",
        "user_env": "KAFKA_USER",
        "password_env": "KAFKA_PASSWORD",
        **overrides,
    }


def _app(tmp_path, **overrides) -> Legacy2McpApp:
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="kafka"),
            adapters=[AdapterConfig(id="orders_kafka", type="queue", config=_config(**overrides))],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


PEEK = "orders_kafka_peek_orders_events"
PUBLISH = "orders_kafka_publish_orders_events"


# --- config -------------------------------------------------------------------


def test_kafka_requires_url_env():
    with pytest.raises(ValidationError, match="url_env is required for broker 'kafka'"):
        QueueAdapterSettings.model_validate({"broker": "kafka", "queues": [{"name": "t"}]})


def test_kafka_defaults_to_plaintext_without_sasl():
    settings = _settings()
    assert settings.security_protocol is None
    assert settings.kafka_security_protocol() == "PLAINTEXT"
    assert settings.resolve_kafka_credentials() is None


def test_kafka_refuses_ibmmq_keys():
    with pytest.raises(ValidationError, match="queue_manager only applies to broker 'ibmmq'"):
        _settings(queue_manager="QM1")
    with pytest.raises(ValidationError, match="ssl_cipher_spec only applies to broker 'ibmmq'"):
        _settings(ssl_cipher_spec="ANY_TLS12_OR_HIGHER")


def test_rabbitmq_refuses_sasl_credentials_and_kafka_keys():
    base = {"url_env": "U", "queues": [{"name": "q"}]}
    with pytest.raises(
        ValidationError, match="user_env, password_env only applies to broker 'ibmmq' or 'kafka'"
    ):
        QueueAdapterSettings.model_validate({**base, "user_env": "A", "password_env": "B"})
    with pytest.raises(ValidationError, match="security_protocol only applies to broker 'kafka'"):
        QueueAdapterSettings.model_validate({**base, "security_protocol": "SASL_SSL"})
    with pytest.raises(ValidationError, match="sasl_mechanism only applies to broker 'kafka'"):
        QueueAdapterSettings.model_validate({**base, "sasl_mechanism": "PLAIN"})


def test_ibmmq_refuses_kafka_keys_but_keeps_its_credentials():
    base = {"broker": "ibmmq", "queue_manager": "QM1", "channel": "C", "host": "h"}
    with pytest.raises(ValidationError, match="security_protocol only applies to broker 'kafka'"):
        QueueAdapterSettings.model_validate({**base, "security_protocol": "SSL"})
    settings = QueueAdapterSettings.model_validate({**base, "user_env": "U", "password_env": "P"})
    assert settings.user_env == "U"


def test_ibmmq_refuses_url_env_naming_both_brokers_that_use_it():
    with pytest.raises(ValidationError, match="url_env only applies to broker 'rabbitmq' or 'kafka'"):
        QueueAdapterSettings.model_validate(
            {"broker": "ibmmq", "queue_manager": "QM1", "channel": "C", "host": "h", "url_env": "U"}
        )


def test_sasl_protocol_requires_a_mechanism_and_both_credentials():
    with pytest.raises(
        ValidationError,
        match="sasl_mechanism, user_env, password_env are required when security_protocol is SASL_SSL",
    ):
        _settings(security_protocol="SASL_SSL")
    with pytest.raises(
        ValidationError, match="password_env is required when security_protocol is SASL_PLAINTEXT"
    ):
        _settings(**_sasl(security_protocol="SASL_PLAINTEXT", password_env=None))


def test_sasl_keys_without_a_sasl_protocol_are_refused():
    with pytest.raises(
        ValidationError,
        match="sasl_mechanism only applies when security_protocol is SASL_PLAINTEXT or SASL_SSL",
    ):
        _settings(sasl_mechanism="PLAIN")
    with pytest.raises(ValidationError, match="user_env, password_env only applies when"):
        _settings(security_protocol="SSL", user_env="U", password_env="P")


def test_unknown_protocol_and_mechanism_values_are_refused():
    with pytest.raises(ValidationError, match="security_protocol"):
        _settings(security_protocol="KERBEROS")
    with pytest.raises(ValidationError, match="sasl_mechanism"):
        _settings(**_sasl(sasl_mechanism="GSSAPI"))


def test_validation_errors_never_carry_env_values(monkeypatch):
    monkeypatch.setenv("KAFKA_PASSWORD", PASSWORD)
    monkeypatch.setenv("ORDERS_KAFKA_BOOTSTRAP", BOOTSTRAP)
    with pytest.raises(ValidationError) as info:
        _settings(**_sasl(sasl_mechanism=None))
    assert PASSWORD not in str(info.value)
    assert "kafka-1.internal" not in str(info.value)


def test_a_valid_sasl_config():
    settings = _settings(**_sasl())
    assert settings.kafka_security_protocol() == "SASL_SSL"
    assert settings.sasl_mechanism == "SCRAM-SHA-512"


def test_a_settings_dump_validates_again():
    # The adapter re-validates model_dump() output; an unset protocol must survive it.
    settings = _settings()
    QueueAdapterSettings.model_validate(settings.model_dump())
    rabbit = QueueAdapterSettings.model_validate({"url_env": "U", "queues": [{"name": "q"}]})
    QueueAdapterSettings.model_validate(rabbit.model_dump())


# --- tools/list ---------------------------------------------------------------


def test_build_adapter_makes_a_kafka_broker():
    adapter = build_adapter(AdapterConfig(id="k", type="queue", config=_config()))
    assert isinstance(adapter, QueueAdapter)
    assert isinstance(adapter.broker, KafkaBroker)


def test_writes_off_exposes_only_peek_and_writes_on_adds_publish(fake_kafka):
    assert [t.name for t in QueueAdapter("orders_kafka", _settings()).discover_tools()] == [PEEK]
    adapter = QueueAdapter("orders_kafka", _settings(allow_write_operations=True))
    assert [t.name for t in adapter.discover_tools()] == [PEEK, PUBLISH]


def test_tool_descriptions_say_what_peek_touches(fake_kafka):
    peek, publish = QueueAdapter(
        "orders_kafka", _settings(allow_write_operations=True)
    ).discover_tools()
    assert peek.description.startswith(
        "Read the latest up to 5 message(s) on topic 'orders.events' (adapter: orders_kafka) "
        "with a throwaway consumer that commits nothing, so no consumer group's position moves"
    )
    assert peek.description.endswith("Order status changes.")
    assert publish.description == (
        "Publish one JSON message to topic 'orders.events' (adapter: orders_kafka). "
        "Order status changes."
    )
    assert peek.metadata["broker"] == "kafka" and peek.metadata["write"] is False
    assert publish.metadata["side_effect"] == "write"
    assert peek.input_schema["properties"] == {
        "max_messages": {"type": "integer", "minimum": 1, "maximum": 5}
    }


def test_peek_false_drops_the_peek_tool(fake_kafka):
    adapter = QueueAdapter(
        "orders_kafka", _settings(allow_write_operations=True, queues=[{**ORDERS, "peek": False}])
    )
    assert [t.name for t in adapter.discover_tools()] == [PUBLISH]


# --- peek ---------------------------------------------------------------------


def _fill(ck, counts, topic="orders.events"):
    """Append `counts[p]` JSON messages to each partition p, in round-robin
    order so timestamps interleave across partitions."""
    ck.cluster.add_topic(topic, partitions=len(counts))
    left = list(counts)
    n = 0
    while any(left):
        for partition, remaining in enumerate(left):
            if remaining:
                ck.cluster.append(topic, partition, json.dumps({"n": n, "p": partition}).encode())
                left[partition] -= 1
                n += 1
    return n


async def test_peek_consumer_commits_nothing_and_joins_no_group(tmp_path, fake_kafka):
    _fill(fake_kafka, [3, 3, 3])
    app = _app(tmp_path)

    await _call(app, PEEK, {})
    await _call(app, PEEK, {})

    first, second = fake_kafka.consumers
    for consumer in (first, second):
        assert consumer.config["group.id"].startswith("legacy2mcp-peek-")
        assert consumer.config["enable.auto.commit"] is False
        assert consumer.config["enable.auto.offset.store"] is False
        assert consumer.config["allow.auto.create.topics"] is False
        assert consumer.config["bootstrap.servers"] == BOOTSTRAP
        assert consumer.config["security.protocol"] == "PLAINTEXT"
        kinds = [c[0] for c in consumer.calls]
        assert "commit" not in kinds
        assert "subscribe" not in kinds
        assert kinds.count("assign") == 1
        assert kinds[-1] == "close" and consumer.closed
    # A fresh random group per call, and none of them ever stored an offset.
    assert first.config["group.id"] != second.config["group.id"]
    assert fake_kafka.cluster.committed == {}


async def test_peek_assigns_each_partition_at_high_minus_n_but_not_below_low(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=4)
    for _ in range(10):
        fake_kafka.cluster.append("orders.events", 0, b"{}")
    for _ in range(2):
        fake_kafka.cluster.append("orders.events", 1, b"{}")
    # Partition 2 stays empty. Partition 3 had 9 messages and retention
    # deleted the first 8, so its low watermark is 8.
    for _ in range(9):
        fake_kafka.cluster.append("orders.events", 3, b"{}")
    part3 = fake_kafka.cluster.topics["orders.events"][3]
    part3.low = 8
    for offset in range(8):
        del part3.records[offset]
    app = _app(tmp_path)

    await _call(app, PEEK, {"max_messages": 4})

    [consumer] = fake_kafka.consumers
    [assign] = [c for c in consumer.calls if c[0] == "assign"]
    assert assign[1] == [
        ("orders.events", 0, 6),  # high 10 - 4
        ("orders.events", 1, 0),  # high 2 - 4 < low 0
        ("orders.events", 3, 8),  # high 9 - 4 = 5 < low 8
    ]  # partition 2 is empty, so it is not assigned at all
    watermarks = [c for c in consumer.calls if c[0] == "get_watermark_offsets"]
    assert [c[2] for c in watermarks] == [0, 1, 2, 3]
    assert all(c[3] is False for c in watermarks)  # asked of the broker, not a cache


async def test_peek_returns_the_newest_n_across_partitions_oldest_first(tmp_path, fake_kafka):
    total = _fill(fake_kafka, [4, 1, 3])
    app = _app(tmp_path)

    result = await _call(app, PEEK, {"max_messages": 3})

    assert result["count"] == 3 and result["truncated"] is True
    assert [m["body"]["n"] for m in result["messages"]] == [total - 3, total - 2, total - 1]
    assert "redelivered" not in result["messages"][0]


async def test_peek_of_fewer_messages_than_the_limit_returns_them_all(tmp_path, fake_kafka):
    _fill(fake_kafka, [1, 1, 0])
    result = await _call(_app(tmp_path), PEEK, {})
    assert result["count"] == 2 and result["truncated"] is False


async def test_peek_puts_kafka_metadata_and_message_headers_in_headers(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=2)
    fake_kafka.cluster.append(
        "orders.events",
        1,
        b'{"orderId": 7}',
        key=b"order-7",
        headers=[("trace-id", b"abc"), ("partition", b"spoofed"), ("empty", None)],
        timestamp=1_766_275_200_123,
    )
    fake_kafka.cluster.append("orders.events", 0, None, timestamp=None)  # a tombstone, no timestamp

    result = await _call(_app(tmp_path), PEEK, {})

    by_partition = {m["headers"]["partition"]: m for m in result["messages"]}
    message = by_partition["1"]
    assert message["body"] == {"orderId": 7}
    assert message["headers"] == {
        "trace-id": "abc",
        "empty": "",
        "partition": "1",  # Kafka's own metadata wins over a same-named header
        "offset": "0",
        "timestamp": "2025-12-21T00:00:00.123Z",
        "key": "order-7",
    }
    tombstone = by_partition["0"]
    assert tombstone["body"] == ""
    assert tombstone["headers"] == {"partition": "0", "offset": "0"}


async def test_peek_stops_at_the_high_watermark_it_started_from(tmp_path, fake_kafka):
    _fill(fake_kafka, [2, 0, 0])
    # A producer writes while the peek is reading: past the snapshot, left out.
    fake_kafka.after_assign.append(
        lambda: fake_kafka.cluster.append("orders.events", 0, b'{"late": true}')
    )

    result = await _call(_app(tmp_path), PEEK, {})

    assert [m["body"] for m in result["messages"]] == [{"n": 0, "p": 0}, {"n": 1, "p": 0}]


async def test_end_of_partition_ends_a_partition_whose_last_offsets_are_markers(
    tmp_path, fake_kafka
):
    _fill(fake_kafka, [2, 0, 0])
    fake_kafka.cluster.skip("orders.events", 0)  # a transaction commit marker at offset 2
    app = _app(tmp_path, timeout_seconds=5)

    started = time.monotonic()
    result = await _call(app, PEEK, {})

    assert result["count"] == 2
    assert time.monotonic() - started < 2  # didn't wait out the timeout for offset 2
    [consumer] = fake_kafka.consumers
    assert consumer.config["enable.partition.eof"] is True


async def test_peek_of_an_empty_topic_assigns_nothing(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=3)

    result = await _call(_app(tmp_path), PEEK, {})

    assert result == {"messages": [], "count": 0, "truncated": False}
    [consumer] = fake_kafka.consumers
    assert "assign" not in [c[0] for c in consumer.calls] and consumer.closed


async def test_peek_of_a_missing_topic_is_a_clean_error(tmp_path, fake_kafka):
    with pytest.raises(ValueError, match="Topic 'orders.events' does not exist on the broker."):
        await _call(_app(tmp_path), PEEK, {})
    [consumer] = fake_kafka.consumers
    assert "assign" not in [c[0] for c in consumer.calls] and consumer.closed


async def test_a_body_over_max_body_bytes_is_cut_short_and_flagged(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    fake_kafka.cluster.append("orders.events", 0, b'{"orderId": 1, "note": "' + b"x" * 100 + b'"}')

    [message] = (await _call(_app(tmp_path, max_body_bytes=20), PEEK, {}))["messages"]

    assert message["body"] == '{"orderId": 1, "note'
    assert message["body_truncated"] is True


async def test_a_poll_error_is_reported_by_name(tmp_path, fake_kafka):
    _fill(fake_kafka, [1, 0, 0])
    fake_kafka.poll_error = FakeKafkaError(
        FakeKafkaError.TOPIC_AUTHORIZATION_FAILED, "kafka-1.internal:9092 said no"
    )
    with pytest.raises(ValueError) as info:
        await _call(_app(tmp_path), PEEK, {})
    message = str(info.value)
    assert "Peeking at topic 'orders.events' failed: TOPIC_AUTHORIZATION_FAILED" in message
    assert "kafka-1.internal" not in message
    assert fake_kafka.consumers[0].closed


async def test_peek_timeouts_come_from_timeout_seconds(tmp_path, fake_kafka):
    _fill(fake_kafka, [1, 0, 0])
    await _call(_app(tmp_path, timeout_seconds=2.5), PEEK, {})
    config = fake_kafka.consumers[0].config
    assert config["socket.timeout.ms"] == 2500
    assert config["socket.connection.setup.timeout.ms"] == 2500
    [list_topics] = [c for c in fake_kafka.consumers[0].calls if c[0] == "list_topics"]
    assert 0 < list_topics[2] <= 2.5

    fake_kafka.consumers.clear()
    await _call(_app(tmp_path, timeout_seconds=0.2), PEEK, {})
    # librdkafka refuses a connection setup timeout under one second.
    assert fake_kafka.consumers[0].config["socket.connection.setup.timeout.ms"] == 1000


# --- publish ------------------------------------------------------------------


async def test_publish_writes_one_json_message_and_returns_partition_offset(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=3)
    fake_kafka.cluster.append("orders.events", 2, b"{}")
    fake_kafka.produce_partition = 2

    result = await _call(
        _app(tmp_path, allow_write_operations=True), PUBLISH, {"orderId": 7, "status": "paid"}
    )

    assert result == {"published": True, "message_id": "2:1"}
    [producer] = fake_kafka.producers
    assert producer.config["acks"] == "all"
    assert producer.config["allow.auto.create.topics"] is False
    assert producer.config["message.timeout.ms"] == 5000
    [produce] = [c for c in producer.calls if c[0] == "produce"]
    assert produce[1] == "orders.events"
    assert json.loads(produce[2]) == {"orderId": 7, "status": "paid"}
    kinds = [c[0] for c in producer.calls]
    assert kinds.index("list_topics") < kinds.index("produce") < kinds.index("flush")


async def test_publish_to_a_missing_topic_errors_before_producing(tmp_path, fake_kafka):
    with pytest.raises(ValueError, match="Topic 'orders.events' does not exist on the broker."):
        await _call(_app(tmp_path, allow_write_operations=True), PUBLISH, {"orderId": 7})
    [producer] = fake_kafka.producers
    assert "produce" not in [c[0] for c in producer.calls]


async def test_a_delivery_error_is_raised(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    fake_kafka.delivery_error = FakeKafkaError(
        FakeKafkaError._MSG_TIMED_OUT, "kafka-2.internal:9092: timed out"
    )
    with pytest.raises(ValueError) as info:
        await _call(_app(tmp_path, allow_write_operations=True), PUBLISH, {"orderId": 7})
    message = str(info.value)
    assert "Publishing to topic 'orders.events' failed: _MSG_TIMED_OUT" in message
    assert "kafka-2.internal" not in message


async def test_a_flush_timeout_is_raised_and_the_message_purged(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    fake_kafka.flush_stuck = True
    with pytest.raises(
        ValueError, match=r"Publishing to topic 'orders.events' was not acknowledged within 1s"
    ):
        await _call(
            _app(tmp_path, allow_write_operations=True, timeout_seconds=1), PUBLISH, {"orderId": 7}
        )
    [producer] = fake_kafka.producers
    assert "purge" in [c[0] for c in producer.calls]
    assert fake_kafka.cluster.topics["orders.events"][0].records == {}


async def test_publish_is_refused_while_writes_are_off(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    with pytest.raises(ValueError, match="Unknown tool"):
        await _call(_app(tmp_path), PUBLISH, {"orderId": 7})
    assert fake_kafka.producers == []


async def test_calls_are_audit_logged(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    app = _app(tmp_path, allow_write_operations=True)
    await _call(app, PUBLISH, {"orderId": 7})
    await _call(app, PEEK, {})
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    logged = [e.get("tool") for e in events]
    assert PUBLISH in logged and PEEK in logged


# --- credentials, errors, logs ------------------------------------------------


async def test_sasl_credentials_come_from_the_environment(tmp_path, fake_kafka, monkeypatch):
    monkeypatch.setenv("KAFKA_USER", "svc-orders")
    monkeypatch.setenv("KAFKA_PASSWORD", PASSWORD)
    fake_kafka.cluster.add_topic("orders.events", partitions=1)

    await _call(_app(tmp_path, **_sasl()), PEEK, {})

    config = fake_kafka.consumers[0].config
    assert config["security.protocol"] == "SASL_SSL"
    assert config["sasl.mechanism"] == "SCRAM-SHA-512"
    assert (config["sasl.username"], config["sasl.password"]) == ("svc-orders", PASSWORD)


async def test_no_sasl_keys_are_sent_without_sasl(tmp_path, fake_kafka):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    await _call(_app(tmp_path, security_protocol="SSL"), PEEK, {})
    config = fake_kafka.consumers[0].config
    assert config["security.protocol"] == "SSL"
    assert not any(key.startswith("sasl.") for key in config)


async def test_an_unreachable_broker_names_the_env_var_not_the_servers_or_password(
    tmp_path, fake_kafka, monkeypatch
):
    monkeypatch.setenv("KAFKA_USER", "svc-orders")
    monkeypatch.setenv("KAFKA_PASSWORD", PASSWORD)
    fake_kafka.metadata_error = FakeKafkaException(
        FakeKafkaError(
            FakeKafkaError._TRANSPORT,
            f"Failed to connect to kafka-1.internal:9092 as svc-orders/{PASSWORD}",
        )
    )
    app = _app(tmp_path, allow_write_operations=True, **_sasl())

    for tool, arguments in ((PEEK, {}), (PUBLISH, {"orderId": 7})):
        with pytest.raises(ValueError) as info:
            await _call(app, tool, arguments)
        message = str(info.value)
        assert "'ORDERS_KAFKA_BOOTSTRAP'" in message and "_TRANSPORT" in message
        assert "kafka-1.internal" not in message and PASSWORD not in message


async def test_a_client_that_cannot_be_built_is_a_clean_error(tmp_path, fake_kafka):
    fake_kafka.consumer_error = FakeKafkaException(
        FakeKafkaError(-186, f"Invalid value '{BOOTSTRAP}' for bootstrap.servers")
    )
    with pytest.raises(ValueError) as info:
        await _call(_app(tmp_path), PEEK, {})
    assert "Creating a consumer for the Kafka brokers in 'ORDERS_KAFKA_BOOTSTRAP'" in str(
        info.value
    )
    assert "kafka-1.internal" not in str(info.value)


async def test_a_missing_bootstrap_env_var_is_a_clean_error(tmp_path, fake_kafka, monkeypatch):
    monkeypatch.delenv("ORDERS_KAFKA_BOOTSTRAP")
    with pytest.raises(ValueError, match="'ORDERS_KAFKA_BOOTSTRAP' is not set"):
        await _call(_app(tmp_path), PEEK, {})
    assert fake_kafka.consumers == []


async def test_a_missing_sasl_password_env_var_is_a_clean_error(tmp_path, fake_kafka, monkeypatch):
    monkeypatch.setenv("KAFKA_USER", "svc-orders")
    monkeypatch.delenv("KAFKA_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="'KAFKA_PASSWORD' is not set"):
        await _call(_app(tmp_path, **_sasl()), PEEK, {})


async def test_librdkafka_logs_go_to_the_adapter_logger_without_the_servers(
    tmp_path, fake_kafka, caplog
):
    fake_kafka.cluster.add_topic("orders.events", partitions=1)
    await _call(_app(tmp_path), PEEK, {})
    log = fake_kafka.consumers[0].logger
    assert isinstance(log, _KafkaLog)

    with caplog.at_level(logging.DEBUG, logger="legacy2mcp.queue"):
        log.log(3, "%s [%s] %s", "FAIL", "rdkafka#consumer-1",
                "kafka-1.internal:9092/bootstrap: Connect to kafka-2.internal failed")
    assert "kafka-1.internal" not in caplog.text and "kafka-2.internal" not in caplog.text
    assert "<bootstrap>/bootstrap: Connect to <bootstrap> failed" in caplog.text


async def test_without_confluent_kafka_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "confluent_kafka", None)
    adapter = QueueAdapter("orders_kafka", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match=r"legacy2mcp\[kafka\]"):
        await adapter.invoke(PEEK, {})


def test_close_holds_nothing_open(fake_kafka):
    QueueAdapter("orders_kafka", _settings()).close()
