"""
MongoDB adapter (read-only).

Exposes one `find_<collection>` tool per collection listed in config, and
nothing else -- there is no path from an LLM to a raw query document,
`$where`, an aggregation pipeline or `$function`:

  * The filter document is built here from typed tool arguments. Each
    allowlisted field with `filter: equality` becomes one scalar parameter
    (`status` -> `{"status": value}`); `filter: range` becomes two
    (`created_at_gte` / `created_at_lte` -> `$gte` / `$lte`). The caller
    never chooses an operator, and any dict/list value or `$`-prefixed key
    is refused even if it got past the schema.
  * The projection is always the field allowlist (plus `_id: 0` unless
    `_id` is listed), and results are filtered against it again, so a
    field left out of config is never returned.
  * Every query is bounded: `limit` is capped at the collection's
    `max_rows` here as well as in the schema, and `max_time_ms` comes from
    `timeout_seconds`.

Values going in are coerced to the field's type (`objectid` strings become
`ObjectId`, `datetime` strings are parsed as ISO 8601). Values coming out
are made JSON-safe: `ObjectId`, `Decimal128` and other BSON types become
strings, datetimes ISO 8601 strings, and binary data base64.

The connection string is read from the environment variable named by
`dsn_env` on first call and never logged or echoed in errors (it usually
carries credentials). `pymongo` is only imported inside `build_client`, so
tool listing and `inspect` work without it; tests inject a fake client
(e.g. mongomock) the same way the queue adapter takes a broker.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import date, datetime
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    MongoAdapterSettings,
    MongoCollectionSettings,
    MongoFieldSettings,
    mongo_tool_suffix,
)

logger = logging.getLogger("legacy2mcp.mongodb")

_FIELD_TYPE_TO_JSONSCHEMA = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "objectid": {"type": "string", "pattern": "^[0-9a-fA-F]{24}$"},
    "datetime": {"type": "string"},
}


def build_client(settings: MongoAdapterSettings) -> Any:
    try:
        import pymongo
    except ImportError as exc:
        raise AdapterError(
            "The MongoDB adapter needs pymongo: pip install 'legacy2mcp[mongodb]'"
        ) from exc
    try:
        dsn = settings.resolve_dsn()
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc
    timeout_ms = int(settings.timeout_seconds * 1000)
    try:
        return pymongo.MongoClient(
            dsn,
            serverSelectionTimeoutMS=timeout_ms,
            connectTimeoutMS=timeout_ms,
            socketTimeoutMS=timeout_ms,
            appname="legacy2mcp",
        )
    except Exception as exc:
        # Don't echo the URI or the driver's message: either can carry the password.
        raise AdapterError(
            f"Could not create a MongoDB client from '{settings.dsn_env}': {type(exc).__name__}"
        ) from exc


class MongoAdapter(BaseAdapter):
    adapter_type = "mongodb"

    def __init__(self, adapter_id: str, settings: MongoAdapterSettings, client: Any = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._client = client
        # tool name -> collection settings
        self._tool_index: dict[str, MongoCollectionSettings] = {}

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = build_client(self.settings)
        return self._client

    def _tool_name(self, collection: MongoCollectionSettings) -> str:
        return f"{self.adapter_id}_find_{mongo_tool_suffix(collection.name)}"

    def discover_tools(self) -> list[ToolDefinition]:
        return [self._find_tool(collection) for collection in self.settings.collections]

    def _find_tool(self, collection: MongoCollectionSettings) -> ToolDefinition:
        name = self._tool_name(collection)
        self._tool_index[name] = collection

        properties: dict[str, Any] = {}
        filters: list[str] = []
        for f in collection.fields:
            if f.filter == "equality":
                properties[f.name] = _param_schema(f, f"Only documents whose {f.name} equals this.")
                filters.append(f.name)
            elif f.filter == "range":
                properties[f"{f.name}_gte"] = _param_schema(f, f"Only documents with {f.name} >= this.")
                properties[f"{f.name}_lte"] = _param_schema(f, f"Only documents with {f.name} <= this.")
                filters.append(f"{f.name} (range)")
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": collection.max_rows}

        return ToolDefinition(
            name=name,
            description=(
                f"Find up to {collection.max_rows} document(s) in MongoDB collection "
                f"'{collection.name}' (adapter: {self.adapter_id}). "
                f"Filters: {', '.join(filters) or 'none'}. {collection.description}"
            ).strip(),
            input_schema={
                "type": "object",
                "properties": properties,
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "documents": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                f.name: {"type": _FIELD_TYPE_TO_JSONSCHEMA[f.type]["type"]}
                                for f in collection.fields
                            },
                        },
                    },
                    "count": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                },
            },
            metadata={
                "adapter_type": "mongodb",
                "adapter_id": self.adapter_id,
                "mongo_database": self.settings.database,
                "mongo_collection": collection.name,
                "mongo_operation": "find",
                "write": False,
                "side_effect": "read",
            },
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        collection = self._tool_index.get(tool_name)
        if collection is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        query, limit = build_query(collection, arguments)
        try:
            docs = await asyncio.to_thread(self._find, collection, query, limit)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError(_driver_error_message(collection, exc)) from exc
        allowed = {f.name for f in collection.fields}
        documents = [
            {k: _json_safe(v) for k, v in doc.items() if k in allowed} for doc in docs[:limit]
        ]
        return {
            "documents": documents,
            "count": len(documents),
            "truncated": len(docs) > limit,
        }

    def _find(
        self, collection: MongoCollectionSettings, query: dict[str, Any], limit: int
    ) -> list[dict[str, Any]]:
        projection: dict[str, int] = {f.name: 1 for f in collection.fields}
        if "_id" not in projection:
            projection["_id"] = 0
        mongo_collection = self._get_client()[self.settings.database][collection.name]
        timeout_ms = int(self.settings.timeout_seconds * 1000)
        # One extra row tells us whether the result was cut at the limit.
        cursor = mongo_collection.find(query, projection).limit(limit + 1).max_time_ms(timeout_ms)
        return list(cursor)

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # pragma: no cover - best effort
                logger.debug("Closing the MongoDB client failed.", exc_info=True)
            self._client = None


def build_query(
    collection: MongoCollectionSettings, arguments: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Turn validated tool arguments into a filter document and a capped limit.
    Re-checks everything the schema already enforces, so nothing but typed
    scalars on allowlisted fields can reach the query."""
    params: dict[str, tuple[MongoFieldSettings, str | None]] = {}
    for f in collection.fields:
        if f.filter == "equality":
            params[f.name] = (f, None)
        elif f.filter == "range":
            params[f"{f.name}_gte"] = (f, "$gte")
            params[f"{f.name}_lte"] = (f, "$lte")

    query: dict[str, Any] = {}
    limit = collection.max_rows
    for key, value in arguments.items():
        if not isinstance(key, str) or key.startswith("$"):
            raise AdapterError(f"Argument '{key}' is not allowed.")
        if isinstance(value, (dict, list, tuple, set)):
            raise AdapterError(f"Argument '{key}' must be a single scalar value, not an object or list.")
        if key == "limit":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise AdapterError("Argument 'limit' must be a positive integer.")
            limit = min(value, collection.max_rows)
            continue
        if key not in params:
            raise AdapterError(f"Argument '{key}' is not a filter of collection '{collection.name}'.")
        field, op = params[key]
        coerced = _coerce(field, key, value)
        if op is None:
            query[field.name] = coerced
        else:
            query.setdefault(field.name, {})[op] = coerced
    return query, limit


def _param_schema(field: MongoFieldSettings, default_description: str) -> dict[str, Any]:
    schema = dict(_FIELD_TYPE_TO_JSONSCHEMA[field.type])
    description = field.description or default_description
    if field.type == "objectid":
        description += " (24-character hex ObjectId)"
    elif field.type == "datetime":
        description += " (ISO 8601, e.g. 2024-01-31T00:00:00Z)"
    schema["description"] = description
    return schema


def _coerce(field: MongoFieldSettings, key: str, value: Any) -> Any:
    kind = field.type
    if kind == "boolean":
        if isinstance(value, bool):
            return value
    elif kind == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif kind == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    elif isinstance(value, str):
        if kind == "string":
            return value
        if kind == "objectid":
            return _object_id(key, value)
        if kind == "datetime":
            return _datetime(key, value)
    raise AdapterError(f"Argument '{key}' must be a {kind}.")


def _object_id(key: str, value: str) -> Any:
    try:
        from bson import ObjectId
        from bson.errors import InvalidId
    except ImportError as exc:
        raise AdapterError(
            "The MongoDB adapter needs pymongo: pip install 'legacy2mcp[mongodb]'"
        ) from exc
    try:
        return ObjectId(value)
    except (InvalidId, TypeError) as exc:
        raise AdapterError(f"Argument '{key}' is not a valid ObjectId.") from exc


def _datetime(key: str, value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise AdapterError(f"Argument '{key}' is not an ISO 8601 date/time.") from exc


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):  # bson.Binary subclasses bytes
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    # ObjectId, Decimal128, Decimal, UUID, Timestamp, ...: their str() is the readable form.
    return str(value)


def _driver_error_message(collection: MongoCollectionSettings, exc: Exception) -> str:
    kind = type(exc).__name__
    if kind == "ExecutionTimeout":
        return f"MongoDB find on collection '{collection.name}' exceeded timeout_seconds."
    if kind == "ServerSelectionTimeoutError":
        return f"Could not reach the MongoDB server for collection '{collection.name}'."
    # Driver messages can include host names or the URI; keep only the error type.
    return f"MongoDB find on collection '{collection.name}' failed: {kind}"
