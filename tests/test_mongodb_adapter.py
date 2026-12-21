"""
MongoDB adapter tests. No MongoDB server needed: the adapter runs against a
mongomock client injected in place of pymongo's MongoClient.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

mongomock = pytest.importorskip("mongomock")
bson = pytest.importorskip("bson")

from legacy2mcp.adapters import mongodb_adapter  # noqa: E402
from legacy2mcp.adapters.base import AdapterError  # noqa: E402
from legacy2mcp.adapters.mongodb_adapter import MongoAdapter, build_query  # noqa: E402
from legacy2mcp.config import (  # noqa: E402
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    MongoAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter  # noqa: E402

ORDER_ID = bson.ObjectId("64b7f0c2a1b2c3d4e5f60718")

ORDERS = {
    "name": "orders",
    "max_rows": 3,
    "description": "Customer orders.",
    "fields": [
        {"name": "_id", "type": "objectid", "filter": "equality"},
        {"name": "status", "type": "string", "filter": "equality"},
        {"name": "total", "type": "number", "filter": "range"},
        {"name": "created_at", "type": "datetime", "filter": "range"},
        {"name": "amount", "type": "string"},
        {"name": "receipt", "type": "string"},
    ],
}


def _seed_client():
    client = mongomock.MongoClient()
    client.shop.orders.insert_many(
        [
            {
                "_id": ORDER_ID,
                "status": "shipped",
                "total": 25.0,
                "created_at": datetime(2024, 1, 10, 12, 0),
                "amount": bson.Decimal128("25.00"),
                "receipt": b"\x00\x01",
                "card_number": "4111111111111111",
            },
            {"status": "pending", "total": 99.5, "created_at": datetime(2024, 2, 1)},
            {"status": "pending", "total": 5.0, "created_at": datetime(2024, 3, 1)},
            {"status": "cancelled", "total": 150.0, "created_at": datetime(2024, 4, 1)},
        ]
    )
    return client


def _config(**overrides) -> dict:
    config = {"dsn_env": "SHOP_MONGO_DSN", "database": "shop", "collections": [ORDERS]}
    config.update(overrides)
    return config


def _adapter(client=None, **overrides) -> MongoAdapter:
    adapter = MongoAdapter(
        "shop", MongoAdapterSettings.model_validate(_config(**overrides)), client=client or _seed_client()
    )
    adapter.discover_tools()
    return adapter


def _app(tmp_path, monkeypatch, client, **overrides) -> Legacy2McpApp:
    monkeypatch.setattr(mongodb_adapter, "build_client", lambda settings: client)
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="shop"),
            adapters=[AdapterConfig(id="shop", type="mongodb", config=_config(**overrides))],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- tools/list ---------------------------------------------------------------


def test_one_find_tool_per_allowlisted_collection():
    tools = _adapter().discover_tools()
    assert [t.name for t in tools] == ["shop_find_orders"]
    [tool] = tools
    assert tool.metadata["side_effect"] == "read"
    assert tool.metadata["mongo_collection"] == "orders"


def test_schema_is_strict_and_exposes_only_typed_filters():
    [tool] = _adapter().discover_tools()
    schema = tool.input_schema
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {
        "_id",
        "status",
        "total_gte",
        "total_lte",
        "created_at_gte",
        "created_at_lte",
        "limit",
    }
    assert schema["properties"]["status"]["type"] == "string"
    assert schema["properties"]["total_gte"]["type"] == "number"
    assert schema["properties"]["limit"] == {"type": "integer", "minimum": 1, "maximum": 3}


def test_no_write_tools_by_default_or_even_with_writes_on():
    for allow in (False, True):
        names = [t.name for t in _adapter(allow_write_operations=allow).discover_tools()]
        assert names == ["shop_find_orders"]


def test_collection_names_become_safe_tool_suffixes():
    collection = {**ORDERS, "name": "order.events"}
    [tool] = _adapter(collections=[collection]).discover_tools()
    assert tool.name == "shop_find_order_events"


# --- config validation --------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        {"name": "$where"},
        {"name": "customer.email"},
        {"name": "status", "type": "boolean", "filter": "range"},
        {"name": "status", "query": "{}"},
    ],
)
def test_bad_field_config_is_rejected(field):
    with pytest.raises(ValidationError):
        MongoAdapterSettings.model_validate(_config(collections=[{"name": "c", "fields": [field]}]))


def test_reserved_and_clashing_param_names_are_rejected():
    for fields in (
        [{"name": "limit", "filter": "equality"}],
        [{"name": "total", "type": "number", "filter": "range"}, {"name": "total_gte", "filter": "equality"}],
    ):
        with pytest.raises(ValidationError, match="defined twice"):
            MongoAdapterSettings.model_validate(_config(collections=[{"name": "c", "fields": fields}]))


def test_system_collections_are_rejected():
    with pytest.raises(ValidationError):
        MongoAdapterSettings.model_validate(
            _config(collections=[{"name": "system.users", "fields": [{"name": "user"}]}])
        )


def test_writes_default_to_off():
    assert MongoAdapterSettings.model_validate(_config()).allow_write_operations is False


# --- find ---------------------------------------------------------------------


async def test_equality_filter():
    result = await _adapter().invoke("shop_find_orders", {"status": "pending"})
    assert result["count"] == 2
    assert {d["status"] for d in result["documents"]} == {"pending"}


async def test_range_filter_maps_to_gte_and_lte():
    result = await _adapter().invoke("shop_find_orders", {"total_gte": 10, "total_lte": 100})
    assert sorted(d["total"] for d in result["documents"]) == [25.0, 99.5]


async def test_datetime_range_accepts_iso_strings():
    result = await _adapter().invoke(
        "shop_find_orders", {"created_at_gte": "2024-02-01T00:00:00", "created_at_lte": "2024-03-15"}
    )
    assert sorted(d["total"] for d in result["documents"]) == [5.0, 99.5]


async def test_objectid_argument_is_converted():
    result = await _adapter().invoke("shop_find_orders", {"_id": str(ORDER_ID)})
    assert result["count"] == 1
    assert result["documents"][0]["_id"] == str(ORDER_ID)


async def test_invalid_objectid_is_a_clean_adapter_error():
    with pytest.raises(AdapterError, match="not a valid ObjectId"):
        await _adapter().invoke("shop_find_orders", {"_id": "zz" * 12})


async def test_invalid_datetime_is_a_clean_adapter_error():
    with pytest.raises(AdapterError, match="ISO 8601"):
        await _adapter().invoke("shop_find_orders", {"created_at_gte": "last tuesday"})


async def test_fields_outside_the_allowlist_are_never_returned():
    result = await _adapter().invoke("shop_find_orders", {"status": "shipped"})
    [doc] = result["documents"]
    assert "card_number" not in doc
    assert set(doc) <= {f["name"] for f in ORDERS["fields"]}


async def test_id_is_hidden_unless_allowlisted():
    collection = {**ORDERS, "fields": [{"name": "status", "filter": "equality"}]}
    result = await _adapter(collections=[collection]).invoke("shop_find_orders", {"status": "shipped"})
    assert result["documents"] == [{"status": "shipped"}]


async def test_bson_types_come_back_json_safe():
    result = await _adapter().invoke("shop_find_orders", {"status": "shipped"})
    [doc] = result["documents"]
    assert doc["_id"] == str(ORDER_ID)
    assert doc["created_at"] == "2024-01-10T12:00:00"
    assert Decimal(doc["amount"]) == Decimal("25.00")
    assert doc["receipt"] == "AAE="
    json.dumps(result)


async def test_limit_is_capped_in_the_adapter_too():
    adapter = _adapter()
    result = await adapter.invoke("shop_find_orders", {"limit": 500})
    assert result["count"] == 3
    assert result["truncated"] is True
    _, limit = build_query(adapter._tool_index["shop_find_orders"], {"limit": 500})
    assert limit == 3


async def test_not_truncated_when_everything_fits():
    result = await _adapter().invoke("shop_find_orders", {"status": "pending", "limit": 3})
    assert result["count"] == 2
    assert result["truncated"] is False


async def test_max_time_ms_comes_from_timeout_seconds():
    seen = {}

    class Cursor(list):
        def limit(self, n):
            seen["limit"] = n
            return self

        def max_time_ms(self, ms):
            seen["max_time_ms"] = ms
            return self

    class Collection:
        def find(self, query, projection):
            seen["projection"] = projection
            return Cursor()

    client = {"shop": {"orders": Collection()}}
    adapter = _adapter(client=client, timeout_seconds=2.5)
    await adapter.invoke("shop_find_orders", {"limit": 2})
    assert seen["max_time_ms"] == 2500
    assert seen["limit"] == 3
    assert seen["projection"] == {f["name"]: 1 for f in ORDERS["fields"]}


# --- operator injection ---------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"status": {"$ne": None}},
        {"status": ["shipped", "pending"]},
        {"$where": "this.total > 0"},
        {"card_number": "4111111111111111"},
    ],
)
async def test_adapter_refuses_operators_and_unknown_filters(arguments):
    with pytest.raises(AdapterError):
        await _adapter().invoke("shop_find_orders", arguments)


async def test_ne_operator_is_refused_through_the_server(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, _seed_client())
    with pytest.raises(ValueError, match="not of type 'string'"):
        await _call(app, "shop_find_orders", {"status": {"$ne": None}})
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "shop_find_orders", {"$where": "1"})


async def test_wrong_scalar_type_is_refused():
    with pytest.raises(AdapterError, match="must be a number"):
        await _adapter().invoke("shop_find_orders", {"total_gte": "10"})
    with pytest.raises(AdapterError, match="must be a number"):
        await _adapter().invoke("shop_find_orders", {"total_gte": True})


# --- errors -------------------------------------------------------------------


async def test_unknown_tool_is_an_adapter_error():
    with pytest.raises(AdapterError, match="Unknown tool"):
        await _adapter().invoke("shop_find_payments", {})


async def test_a_driver_failure_is_a_clean_adapter_error_without_the_dsn():
    class Boom(Exception):
        pass

    class Collection:
        def find(self, query, projection):
            raise Boom("mongodb://admin:s3cret@db.internal:27017")

    adapter = _adapter(client={"shop": {"orders": Collection()}})
    with pytest.raises(AdapterError) as excinfo:
        await adapter.invoke("shop_find_orders", {})
    assert "s3cret" not in str(excinfo.value)
    assert "Boom" in str(excinfo.value)


async def test_missing_dsn_env_is_a_clean_adapter_error(monkeypatch):
    monkeypatch.delenv("SHOP_MONGO_DSN", raising=False)
    adapter = MongoAdapter("shop", MongoAdapterSettings.model_validate(_config()))
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="SHOP_MONGO_DSN"):
        await adapter.invoke("shop_find_orders", {})


# --- server wiring --------------------------------------------------------------


def test_build_adapter_makes_a_mongo_adapter():
    adapter = build_adapter(AdapterConfig(id="shop", type="mongodb", config=_config()))
    assert isinstance(adapter, MongoAdapter)


def test_tools_list_without_a_dsn(tmp_path, monkeypatch):
    monkeypatch.delenv("SHOP_MONGO_DSN", raising=False)
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="shop"),
            adapters=[AdapterConfig(id="shop", type="mongodb", config=_config())],
            security=SecurityConfig(audit=AuditConfig(enabled=False)),
        )
    )
    assert "shop_find_orders" in app._tools


async def test_end_to_end_call_is_audit_logged(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, _seed_client())
    result = await _call(app, "shop_find_orders", {"status": "pending"})
    assert result["count"] == 2
    with pytest.raises(ValueError):
        await _call(app, "shop_find_orders", {"_id": "zz" * 12})

    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert [e.get("tool") for e in events].count("shop_find_orders") >= 2
