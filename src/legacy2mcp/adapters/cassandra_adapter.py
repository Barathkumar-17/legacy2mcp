"""
Apache Cassandra / ScyllaDB adapter.

Points at a keyspace and exposes one tool per allowlisted table --
`select_<table>` -- with no path from an LLM to arbitrary CQL, ever:

  * The CQL text is assembled here, from identifiers that came out of the
    live `system_schema` catalog, and is executed as a **prepared statement
    only**. The LLM supplies bound values, never query text, never a table
    name and never a column name.
  * Every partition-key column is a required argument. Cassandra can only
    answer a read without `ALLOW FILTERING` when the full partition key is
    given, so requiring it keeps every generated statement one the server
    can execute on a single partition instead of scanning the cluster.
  * The first clustering column additionally takes an optional range
    (`<column>_min` / `<column>_max`). Later clustering columns are left
    out on purpose: CQL only accepts a restriction on a clustering column
    when every earlier one is restricted too, so a single range on the
    first is the shape that is always valid.
  * Rows are capped by the table's `max_rows`, applied as the statement's
    `LIMIT` and again in the adapter after the rows come back.
  * Bound values arrive from the model as JSON, so `uuid`, `timeuuid`,
    `timestamp`, `date`, `time`, `blob`, `decimal` and `inet` arguments are
    converted into the Python types the driver's serializers expect. A value
    that does not parse is refused with `AdapterError` before any CQL runs.
  * `prepare` and `execute` are blocking network calls, so they run on a
    worker thread through `asyncio.to_thread`; a slow node does not stall
    every other tool call on the event loop.

Reads only: this adapter generates no write tools, so there is nothing for
`allow_write_operations` to enable. It is accepted in config for
consistency with the other adapters and has no effect here.

The `cassandra-driver` package is imported lazily, so a core install of
legacy2mcp neither requires nor imports it; install it with
`pip install "legacy2mcp[cassandra]"`.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import CassandraAdapterSettings, CassandraTableSettings
from legacy2mcp.schema.cql_to_jsonschema import cql_type_to_jsonschema

logger = logging.getLogger("legacy2mcp.cassandra")

#: Columns of one table, straight out of `system_schema.columns`.
_COLUMNS_QUERY = (
    "SELECT column_name, kind, position, type FROM system_schema.columns "
    "WHERE keyspace_name = %s AND table_name = %s"
)
#: Used to tell "this table has no columns" apart from "this table is gone".
_TABLE_QUERY = (
    "SELECT table_name FROM system_schema.tables "
    "WHERE keyspace_name = %s AND table_name = %s"
)


@dataclass(frozen=True)
class CassandraColumn:
    """One column of a table, as `system_schema.columns` describes it."""

    name: str
    kind: str  # partition_key | clustering | static | regular
    position: int
    cql_type: str

    @property
    def is_partition_key(self) -> bool:
        return self.kind == "partition_key"

    @property
    def is_clustering(self) -> bool:
        return self.kind == "clustering"


@dataclass(frozen=True)
class SelectPlan:
    """Everything one `select_<table>` tool needs to build and bind its CQL."""

    tool_name: str
    keyspace: str
    table: str
    partition_key: tuple[str, ...]
    range_column: str | None
    returned_columns: tuple[str, ...]
    max_rows: int
    #: (has_min, has_max) -> (cql, parameter names in bind order)
    variants: dict[tuple[bool, bool], tuple[str, tuple[str, ...]]]
    #: argument name -> CQL type of the column it is bound to
    bind_types: dict[str, str]


def _quote_ident(identifier: str) -> str:
    """Quote a CQL identifier. Names come from the live catalog or from a
    config allowlist, but quoting keeps a mixed-case or reserved-word table
    name working and makes an embedded quote harmless."""
    return '"' + identifier.replace('"', '""') + '"'


def _jsonable(value: Any) -> Any:
    """Convert driver values (UUID, Decimal, datetime, bytes, sets, tuples)
    into something `json.dumps` accepts."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, (set, frozenset, list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return str(value)


def _to_uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _to_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    # `Z` is only accepted from Python 3.11 on, and 3.10 is supported too.
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _to_time(value: Any) -> time:
    return value if isinstance(value, time) else time.fromisoformat(str(value))


def _to_blob(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    return base64.b64decode(str(value), validate=True)


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{value!r} is not a decimal") from exc


def _to_inet(value: Any) -> str:
    # The driver takes the address as a string; parsing it here turns a
    # malformed address into an AdapterError instead of a driver TypeError.
    address = str(value)
    ipaddress.ip_address(address)
    return address


#: CQL type -> converter, for the types whose JSON form is not the Python
#: object the driver's serializer wants. Everything else (int, float, text,
#: boolean) is already the right type once JSON has parsed it.
_VALUE_CONVERTERS = {
    "uuid": _to_uuid,
    "timeuuid": _to_uuid,
    "timestamp": _to_timestamp,
    "date": _to_date,
    "time": _to_time,
    "blob": _to_blob,
    "decimal": _to_decimal,
    "inet": _to_inet,
}


def _coerce_value(cql_type: str, value: Any) -> Any:
    """Convert one JSON value into the Python object `cql_type` needs.

    `cql_to_jsonschema` describes a `uuid` or a `timestamp` column as a JSON
    string, but the driver's serializers refuse a string for either
    (`UUIDType.serialize('3f25...')` raises `TypeError`), so a bound value has
    to be converted first. Raises `ValueError` when it does not parse.

    Collection and tuple types are bound as they arrive: they cannot be a
    partition or clustering key, so no generated statement ever binds one, and
    the driver accepts the JSON list/map shape for them anyway.
    """
    if value is None:
        return None
    text = (cql_type or "").strip().lower()
    # `frozen<>` only changes the storage layout, not the value.
    if text.startswith("frozen<") and text.endswith(">"):
        return _coerce_value(text[len("frozen<") : -1], value)

    converter = _VALUE_CONVERTERS.get(text)
    if converter is None:
        return value
    try:
        return converter(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{value!r} is not a valid {text} value") from exc


def _catalog_name_candidates(name: str) -> list[str]:
    """The spellings to try for one configured keyspace or table name.

    `system_schema` stores unquoted names in lower case, so `keyspace: Shop`
    should still find `shop`. The name exactly as configured is tried first,
    because a table created quoted (`CREATE TABLE "Orders"`) is a different
    table from `orders` and only its own spelling matches it.
    """
    lowered = name.lower()
    return [name] if lowered == name else [name, lowered]


def _build_session(settings: CassandraAdapterSettings) -> Any:
    """Open a driver session. Kept at module level so tests can substitute a
    fake without the `cassandra-driver` package installed."""
    try:
        from cassandra.auth import PlainTextAuthProvider
        from cassandra.cluster import Cluster
        from cassandra.util import dict_factory
    except ImportError as exc:  # pragma: no cover - exercised by an install test
        raise AdapterError(
            "The Cassandra adapter needs the 'cassandra-driver' package: "
            'pip install "legacy2mcp[cassandra]".'
        ) from exc

    auth = None
    if settings.username is not None:
        auth = PlainTextAuthProvider(username=settings.username, password=settings.resolve_password())

    cluster = Cluster(contact_points=list(settings.hosts), port=settings.port, auth_provider=auth)
    session = cluster.connect()
    # Rows as plain dicts, so `invoke` never has to guess at driver row types.
    session.row_factory = dict_factory
    session.default_timeout = settings.timeout_seconds
    return session


class CassandraAdapter(BaseAdapter):
    adapter_type = "cassandra"

    def __init__(
        self,
        adapter_id: str,
        settings: CassandraAdapterSettings,
        session: Any = None,
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._session = session
        self._plans: dict[str, SelectPlan] = {}
        self._prepared: dict[tuple[str, bool, bool], Any] = {}

    # -- connection -----------------------------------------------------

    def _get_session(self) -> Any:
        if self._session is not None:
            return self._session
        self._session = _build_session(self.settings)
        return self._session

    def close(self) -> None:
        session, self._session = self._session, None
        self._prepared.clear()
        if session is None:
            return
        cluster = getattr(session, "cluster", None)
        try:
            if cluster is not None:
                cluster.shutdown()
            elif hasattr(session, "shutdown"):
                session.shutdown()
        except Exception:  # pragma: no cover - best-effort cleanup
            logger.debug("Closing the Cassandra session failed", exc_info=True)

    # -- discovery ------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        if self.settings.allow_write_operations:
            logger.info(
                "Adapter '%s' is read-only: it generates no write tools, so "
                "allow_write_operations has no effect here.",
                self.adapter_id,
            )

        session = self._get_session()
        for table in self.settings.tables:
            resolved = self._resolve_table(session, table)
            if resolved is None:
                logger.warning(
                    "Table '%s.%s' on adapter '%s' does not exist in the cluster catalog.",
                    table.keyspace or self.settings.keyspace,
                    table.name,
                    self.adapter_id,
                )
                continue
            keyspace, table_name = resolved
            columns = self._introspect_columns(session, keyspace, table_name)
            if not columns:
                logger.warning(
                    "Table '%s.%s' on adapter '%s' introspected to zero columns -- check that "
                    "the Cassandra role can read system_schema.",
                    keyspace,
                    table_name,
                    self.adapter_id,
                )
                continue
            plan = self._build_plan(table, columns, keyspace, table_name)
            self._plans[plan.tool_name] = plan
            tools.append(self._select_tool(plan, columns))

        return tools

    def _resolve_table(self, session: Any, table: CassandraTableSettings) -> tuple[str, str] | None:
        """Find the configured table in the catalog.

        Returns the `(keyspace, table)` spelling the catalog stores, which is
        what the generated CQL has to use, or `None` when there is no such
        table.
        """
        keyspace = table.keyspace or self.settings.keyspace
        for keyspace_name in _catalog_name_candidates(keyspace):
            for table_name in _catalog_name_candidates(table.name):
                try:
                    if list(session.execute(_TABLE_QUERY, (keyspace_name, table_name))):
                        return keyspace_name, table_name
                except Exception as exc:
                    raise AdapterError(
                        f"Could not read system_schema for {keyspace}.{table.name} on adapter "
                        f"'{self.adapter_id}': {exc}"
                    ) from exc
        return None

    def _introspect_columns(
        self, session: Any, keyspace: str, table_name: str
    ) -> list[CassandraColumn]:
        try:
            rows = list(session.execute(_COLUMNS_QUERY, (keyspace, table_name)))
        except Exception as exc:
            raise AdapterError(
                f"Could not introspect columns of {keyspace}.{table_name} on adapter "
                f"'{self.adapter_id}': {exc}"
            ) from exc

        columns = [
            CassandraColumn(
                name=row["column_name"],
                kind=row["kind"],
                position=int(row["position"]),
                cql_type=row["type"],
            )
            for row in rows
        ]
        # Partition key first, then clustering columns in order, then the rest.
        return sorted(
            columns,
            key=lambda column: (
                0 if column.is_partition_key else 1 if column.is_clustering else 2,
                column.position,
                column.name,
            ),
        )

    def _build_plan(
        self,
        table: CassandraTableSettings,
        columns: list[CassandraColumn],
        keyspace: str,
        table_name: str,
    ) -> SelectPlan:
        by_name = {column.name: column for column in columns}
        partition_key = tuple(column.name for column in columns if column.is_partition_key)
        if not partition_key:
            raise AdapterError(
                f"Table '{table.name}' on adapter '{self.adapter_id}' has no partition key, "
                "which a Cassandra table cannot have; refusing to expose it."
            )

        clustering = [column.name for column in columns if column.is_clustering]
        range_column = clustering[0] if clustering else None

        returned = table.columns if table.columns is not None else [column.name for column in columns]
        missing = [name for name in returned if name not in by_name]
        if missing:
            raise AdapterError(
                f"Table '{table.name}' on adapter '{self.adapter_id}': configured column(s) "
                f"{', '.join(missing)} were not found in the live schema."
            )

        qualified = f"{_quote_ident(keyspace)}.{_quote_ident(table_name)}"
        select_list = ", ".join(_quote_ident(name) for name in returned)
        where = " AND ".join(f"{_quote_ident(name)} = ?" for name in partition_key)

        variants: dict[tuple[bool, bool], tuple[str, tuple[str, ...]]] = {}
        for has_min in (False, True):
            for has_max in (False, True):
                clauses = [f"SELECT {select_list} FROM {qualified} WHERE {where}"]  # nosec B608 - identifiers are quoted/allowlisted; values are bound parameters
                params = list(partition_key)
                if range_column is not None and has_min:
                    clauses.append(f"{_quote_ident(range_column)} >= ?")
                    params.append(f"{range_column}_min")
                if range_column is not None and has_max:
                    clauses.append(f"{_quote_ident(range_column)} <= ?")
                    params.append(f"{range_column}_max")
                params.append("limit")
                variants[(has_min, has_max)] = (" AND ".join(clauses) + " LIMIT ?", tuple(params))

        bind_types = {name: by_name[name].cql_type for name in partition_key}
        if range_column is not None:
            bind_types[f"{range_column}_min"] = by_name[range_column].cql_type
            bind_types[f"{range_column}_max"] = by_name[range_column].cql_type

        return SelectPlan(
            tool_name=f"{self.adapter_id}_select_{table.name}",
            keyspace=keyspace,
            table=table_name,
            partition_key=partition_key,
            range_column=range_column,
            returned_columns=tuple(returned),
            max_rows=table.max_rows,
            variants=variants,
            bind_types=bind_types,
        )

    def _select_tool(self, plan: SelectPlan, columns: list[CassandraColumn]) -> ToolDefinition:
        by_name = {column.name: column for column in columns}
        properties: dict[str, Any] = {
            name: cql_type_to_jsonschema(by_name[name].cql_type) for name in plan.partition_key
        }
        if plan.range_column is not None:
            schema = cql_type_to_jsonschema(by_name[plan.range_column].cql_type)
            properties[f"{plan.range_column}_min"] = dict(schema)
            properties[f"{plan.range_column}_max"] = dict(schema)
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": plan.max_rows}

        filters = [f"the full partition key ({', '.join(plan.partition_key)})"]
        if plan.range_column is not None:
            filters.append(
                f"an optional range on the first clustering column "
                f"({plan.range_column}_min / {plan.range_column}_max)"
            )

        return ToolDefinition(
            name=plan.tool_name,
            description=(
                f"Read rows from Cassandra table '{plan.keyspace}.{plan.table}' "
                f"(adapter: {self.adapter_id}). Requires "
                + " and ".join(filters)
                + f", returns at most {plan.max_rows} rows."
            ),
            input_schema={
                "type": "object",
                "properties": properties,
                "required": list(plan.partition_key),
                "additionalProperties": False,
            },
            output_schema={
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        name: cql_type_to_jsonschema(by_name[name].cql_type)
                        for name in plan.returned_columns
                    },
                },
            },
            metadata={
                "adapter_type": self.adapter_type,
                "adapter_id": self.adapter_id,
                "cassandra_keyspace": plan.keyspace,
                "cassandra_table": plan.table,
                "cassandra_operation": "select",
                "side_effect": "read",
            },
        )

    # -- invocation -----------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        plan = self._plans.get(tool_name)
        if plan is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        has_min = plan.range_column is not None and f"{plan.range_column}_min" in arguments
        has_max = plan.range_column is not None and f"{plan.range_column}_max" in arguments
        cql, param_names = plan.variants[(has_min, has_max)]

        values = [self._bind_value(plan, tool_name, name, arguments) for name in param_names]

        # A blocking round trip to the cluster, so it runs off the event loop.
        rows = await asyncio.to_thread(
            self._run_prepared, tool_name, (tool_name, has_min, has_max), cql, values
        )
        return [self._row_to_dict(row, plan.returned_columns) for row in rows][: plan.max_rows]

    @staticmethod
    def _bind_value(plan: SelectPlan, tool_name: str, name: str, arguments: dict[str, Any]) -> Any:
        if name == "limit":
            requested = arguments.get("limit", plan.max_rows)
            return min(int(requested), plan.max_rows)
        try:
            return _coerce_value(plan.bind_types[name], arguments[name])
        except ValueError as exc:
            raise AdapterError(f"Tool '{tool_name}': argument '{name}': {exc}") from exc

    def _run_prepared(
        self, tool_name: str, key: tuple[str, bool, bool], cql: str, values: list[Any]
    ) -> list[Any]:
        """Prepare the statement once per shape, then execute it.

        Runs on a worker thread (`asyncio.to_thread`) because both calls block
        on the network.
        """
        session = self._get_session()
        statement = self._prepared.get(key)
        if statement is None:
            try:
                statement = session.prepare(cql)
            except Exception as exc:
                raise AdapterError(f"Cassandra error on tool '{tool_name}': {exc}") from exc
            self._prepared[key] = statement

        try:
            return list(session.execute(statement, values))
        except Exception as exc:
            raise AdapterError(f"Cassandra error on tool '{tool_name}': {exc}") from exc

    @staticmethod
    def _row_to_dict(row: Any, columns: tuple[str, ...]) -> dict[str, Any]:
        if isinstance(row, dict):
            return {name: _jsonable(row.get(name)) for name in columns}
        return {name: _jsonable(row[name]) for name in columns}
