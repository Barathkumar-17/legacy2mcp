"""
Stored-procedure tools (`procedures:` on a postgres db adapter), tested
against a fake psycopg-style connection that records every SQL string and
its binds and answers catalog/call statements from canned rows. SQLite has
no stored procedures, so it can't stand in here; tests/test_db_procedures_live.py
runs the same paths against a real Postgres when one is configured.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.db_adapter import DbAdapter
from legacy2mcp.adapters.db_dialects import (
    PostgresDialect,
    ProcedureInfo,
    ProcedureLookupError,
    ProcedureParamInfo,
)
from legacy2mcp.config import DbAdapterSettings
from legacy2mcp.security.validation import ValidationError as ArgumentValidationError
from legacy2mcp.security.validation import validate_arguments

# catalog rows: (specific_name, routine_type, ordinal_position, parameter_name,
# data_type, parameter_mode, pg_proc.pronargdefaults)
APPLY_DISCOUNT = [
    ("apply_discount_1", "PROCEDURE", 1, "p_order_id", "integer", "IN", 0),
    ("apply_discount_1", "PROCEDURE", 2, "p_pct", "numeric", "IN", 0),
    ("apply_discount_1", "PROCEDURE", 3, "p_note", "text", "INOUT", 0),
    ("apply_discount_1", "PROCEDURE", 4, "p_new_total", "numeric", "OUT", 0),
]
ORDERS_BY_STATUS = [
    ("orders_by_status_2", "FUNCTION", 1, "p_status", "text", "IN", 1),
    ("orders_by_status_2", "FUNCTION", 2, "p_limit", "integer", "IN", 1),
    ("orders_by_status_2", "FUNCTION", 3, "id", "integer", "OUT", 1),
    ("orders_by_status_2", "FUNCTION", 4, "total", "numeric", "OUT", 1),
]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, params))
        self.description, self._rows = None, []
        if "information_schema" in sql:
            self._rows = self.conn.catalog.get(params["name"], [])
        elif sql.startswith(("CALL ", "SELECT * FROM ")):
            if self.conn.fail_with is not None:
                raise self.conn.fail_with
            columns, self._rows = self.conn.result
            self.description = [(c,) for c in columns] if columns else None

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, catalog=None, result=((), []), fail_with=None):
        self.catalog = catalog or {}
        self.result = result
        self.fail_with = fail_with
        self.calls: list[tuple[str, object]] = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def call_statements(self):
        return [(sql, params) for sql, params in self.calls if "information_schema" not in sql]


def _adapter(conn, procedures, allow_write_operations=False):
    settings = DbAdapterSettings.model_validate(
        {
            "dialect": "postgres",
            "dsn_env": "UNUSED_DSN",
            "allow_write_operations": allow_write_operations,
            "procedures": procedures,
        }
    )
    adapter = DbAdapter("db", settings, dialect=PostgresDialect())
    adapter._conn = conn  # never connects: the fake stands in for psycopg
    return adapter


def _apply_discount_info():
    return PostgresDialect().describe_procedure(FakeConnection({"apply_discount": APPLY_DISCOUNT}), "apply_discount", None)


# --- PostgresDialect.call_procedure: the SQL text and its binds ---------------


def test_procedure_call_uses_named_notation_bound_values_and_null_out_slots():
    conn = FakeConnection(result=(("p_note", "p_new_total"), [("vip", Decimal("9.45"))]))
    rows = PostgresDialect().call_procedure(
        conn, _apply_discount_info(), None, {"p_order_id": 1, "p_pct": 10.0, "p_note": "vip"}, read_only=False
    )

    [(sql, binds)] = conn.call_statements()
    assert sql == (
        'CALL "public"."apply_discount"("p_order_id" => %(p0)s, "p_pct" => %(p1)s, '
        '"p_note" => %(p2)s, "p_new_total" => NULL)'
    )
    # A JSON float for a numeric parameter is bound as a Decimal, or Postgres
    # can't resolve the procedure (float8 has no implicit cast to numeric).
    assert binds == {"p0": 1, "p1": Decimal("10.0"), "p2": "vip"}
    assert rows == [{"p_note": "vip", "p_new_total": Decimal("9.45")}]
    assert conn.commits == 1 and conn.rollbacks == 0


def test_function_call_selects_from_it_and_leaves_out_params_and_unset_defaults_out():
    info = PostgresDialect().describe_procedure(FakeConnection({"orders_by_status": ORDERS_BY_STATUS}), "orders_by_status", "sales")
    conn = FakeConnection(result=(("id", "total"), [(1, Decimal("10.50"))]))
    PostgresDialect().call_procedure(conn, info, "sales", {"p_status": "open"}, read_only=False)

    [(sql, binds)] = conn.call_statements()
    assert sql == 'SELECT * FROM "sales"."orders_by_status"("p_status" => %(p0)s)'
    assert binds == {"p0": "open"}


def test_values_are_only_ever_bound_and_identifiers_are_quoted_and_percent_escaped():
    info = ProcedureInfo(
        name="audit",
        kind="procedure",
        params=[ProcedureParamInfo(name='odd"name%s', sql_type="text", mode="IN")],
    )
    conn = FakeConnection()
    hostile = "x'); DROP TABLE orders; --"
    PostgresDialect().call_procedure(conn, info, None, {'odd"name%s': hostile}, read_only=False)

    [(sql, binds)] = conn.call_statements()
    assert sql == 'CALL "public"."audit"("odd""name%%s" => %(p0)s)'
    assert hostile not in sql
    assert binds == {"p0": hostile}


def test_read_only_call_runs_in_a_read_only_transaction():
    conn = FakeConnection(result=(("p_note", "p_new_total"), [("a", 1)]))
    PostgresDialect().call_procedure(
        conn, _apply_discount_info(), None, {"p_order_id": 1, "p_pct": 1, "p_note": "a"}, read_only=True
    )
    statements = [sql for sql, _ in conn.call_statements()]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1].startswith("CALL ")


def test_failed_call_rolls_back_so_the_connection_stays_usable():
    conn = FakeConnection(fail_with=RuntimeError("order 99 not found"))
    with pytest.raises(RuntimeError, match="order 99"):
        PostgresDialect().call_procedure(
            conn, _apply_discount_info(), None, {"p_order_id": 99, "p_pct": 1, "p_note": "a"}, read_only=False
        )
    assert conn.rollbacks == 1 and conn.commits == 0


# --- PostgresDialect.describe_procedure: the catalog lookup -------------------


def test_describe_reads_modes_and_defaults_with_name_and_schema_bound():
    conn = FakeConnection({"orders_by_status": ORDERS_BY_STATUS})
    info = PostgresDialect().describe_procedure(conn, "orders_by_status", None)

    sql, params = conn.calls[0]
    assert params == {"schema": "public", "name": "orders_by_status"}
    assert "orders_by_status" not in sql
    assert info.kind == "function"
    assert [(p.name, p.mode, p.has_default) for p in info.params] == [
        ("p_status", "IN", False),
        ("p_limit", "IN", True),
        ("id", "OUT", False),
        ("total", "OUT", False),
    ]


def test_describe_gives_defaults_to_the_trailing_inputs_skipping_out_params():
    # pg_proc.pronargdefaults counts trailing *input* parameters; OUT ones
    # in between don't take a default.
    rows = [
        ("p_9", "PROCEDURE", 1, "a", "integer", "IN", 2),
        ("p_9", "PROCEDURE", 2, "o", "integer", "OUT", 2),
        ("p_9", "PROCEDURE", 3, "b", "text", "INOUT", 2),
        ("p_9", "PROCEDURE", 4, "c", "text", "IN", 2),
    ]
    info = PostgresDialect().describe_procedure(FakeConnection({"p": rows}), "p", None)
    assert [(p.name, p.has_default) for p in info.params] == [("a", False), ("o", False), ("b", True), ("c", True)]


def test_describe_accepts_a_procedure_with_no_parameters():
    conn = FakeConnection({"ping": [("ping_3", "PROCEDURE", None, None, None, None, 0)]})
    info = PostgresDialect().describe_procedure(conn, "ping", None)
    assert info.kind == "procedure" and info.params == []


@pytest.mark.parametrize(
    "rows, message",
    [
        ([], "not found"),
        (
            [("f_1", "FUNCTION", 1, "a", "integer", "IN", 0), ("f_2", "FUNCTION", 1, "a", "text", "IN", 0)],
            "overloaded",
        ),
        ([("f_1", "FUNCTION", 1, None, "integer", "IN", 0)], "unnamed parameter"),
    ],
)
def test_describe_refuses_what_it_cannot_call_unambiguously(rows, message):
    conn = FakeConnection({"f": rows})
    with pytest.raises(ProcedureLookupError, match=message):
        PostgresDialect().describe_procedure(conn, "f", None)


# --- DbAdapter: allowlist, write gating, schemas and result shapes ------------


def test_procedure_tool_maps_in_inout_out_to_input_and_output_schemas():
    conn = FakeConnection({"apply_discount": APPLY_DISCOUNT})
    [tool] = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True).discover_tools()

    assert tool.name == "db_proc_apply_discount"
    assert tool.input_schema == {
        "type": "object",
        "properties": {
            "p_order_id": {"type": "integer"},
            "p_pct": {"type": "number"},
            "p_note": {"type": "string"},
        },
        "required": ["p_order_id", "p_pct", "p_note"],
        "additionalProperties": False,
    }
    assert tool.output_schema == {
        "type": "object",
        "properties": {"p_note": {"type": "string"}, "p_new_total": {"type": "number"}},
    }
    assert tool.metadata["write"] is True
    assert tool.metadata["db_procedure"] == "public.apply_discount"


def test_function_tool_returns_rows_and_defaulted_params_are_optional():
    conn = FakeConnection({"orders_by_status": ORDERS_BY_STATUS})
    [tool] = _adapter(conn, [{"name": "orders_by_status", "read_only": True}]).discover_tools()

    assert tool.input_schema["required"] == ["p_status"]
    assert tool.output_schema["type"] == "array"
    assert set(tool.output_schema["items"]["properties"]) == {"id", "total"}


def test_procedures_are_writes_hidden_unless_allow_write_operations():
    conn = FakeConnection({"apply_discount": APPLY_DISCOUNT})
    assert _adapter(conn, [{"name": "apply_discount"}]).discover_tools() == []
    assert conn.calls == []  # not even looked up in the catalog


def test_read_only_procedure_is_exposed_without_allow_write_operations():
    conn = FakeConnection({"orders_by_status": ORDERS_BY_STATUS})
    [tool] = _adapter(conn, [{"name": "orders_by_status", "read_only": True}]).discover_tools()
    assert tool.metadata["write"] is False


def test_allowlisted_procedure_missing_from_the_catalog_fails_startup():
    conn = FakeConnection({})
    with pytest.raises(AdapterError, match="not found in the live catalog"):
        _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True).discover_tools()


@pytest.mark.asyncio
async def test_procedure_result_is_one_object_of_out_and_inout_values():
    conn = FakeConnection({"apply_discount": APPLY_DISCOUNT}, result=(("p_note", "p_new_total"), [("vip (10%)", Decimal("9.45"))]))
    adapter = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True)
    adapter.discover_tools()

    result = await adapter.invoke("db_proc_apply_discount", {"p_order_id": 1, "p_pct": 10, "p_note": "vip"})
    assert result == {"p_note": "vip (10%)", "p_new_total": Decimal("9.45")}


@pytest.mark.asyncio
async def test_procedure_without_out_params_returns_an_empty_object():
    conn = FakeConnection({"ping": [("ping_3", "PROCEDURE", None, None, None, None, 0)]})
    adapter = _adapter(conn, [{"name": "ping"}], allow_write_operations=True)
    adapter.discover_tools()
    assert await adapter.invoke("db_proc_ping", {}) == {}


@pytest.mark.asyncio
async def test_function_result_rows_are_capped_at_max_rows():
    conn = FakeConnection({"orders_by_status": ORDERS_BY_STATUS}, result=(("id", "total"), [(1, 1), (2, 2), (3, 3)]))
    adapter = _adapter(conn, [{"name": "orders_by_status", "read_only": True, "max_rows": 2}])
    adapter.discover_tools()
    rows = await adapter.invoke("db_proc_orders_by_status", {"p_status": "open"})
    assert rows == [{"id": 1, "total": 1}, {"id": 2, "total": 2}]


@pytest.mark.asyncio
async def test_database_error_comes_back_as_an_adapter_error():
    conn = FakeConnection({"apply_discount": APPLY_DISCOUNT}, fail_with=RuntimeError("order 99 not found"))
    adapter = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True)
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="order 99 not found"):
        await adapter.invoke("db_proc_apply_discount", {"p_order_id": 99, "p_pct": 1, "p_note": "a"})


@pytest.mark.asyncio
async def test_the_model_cannot_name_a_procedure():
    conn = FakeConnection({"apply_discount": APPLY_DISCOUNT})
    adapter = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True)
    [tool] = adapter.discover_tools()

    # Only allowlisted procedures have a tool...
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("db_proc_drop_everything", {})
    # ...and a tool's arguments can't smuggle in a procedure name or SQL.
    with pytest.raises(ArgumentValidationError):
        validate_arguments(
            {"p_order_id": 1, "p_pct": 1, "p_note": "a", "procedure": "drop_everything"},
            tool.input_schema,
            tool.name,
        )


# --- config validation ---------------------------------------------------------


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"dialect": "mysql"}, "only supported for dialects 'postgres', 'mssql' and 'oracle'"),
        ({"procedures": [{"name": "drop table x; --"}]}, "String should match pattern"),
        ({"procedures": [{"name": "a"}, {"name": "a", "schema": "other"}]}, "more than once"),
    ],
)
def test_procedures_config_is_validated(overrides, message):
    raw = {"dialect": "postgres", "dsn_env": "X", "procedures": [{"name": "apply_discount"}]}
    raw.update(overrides)
    with pytest.raises(ValidationError, match=message):
        DbAdapterSettings.model_validate(raw)
