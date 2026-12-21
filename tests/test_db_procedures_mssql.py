"""
Stored-procedure tools on a SQL Server db adapter (`dialect: mssql`), tested
against a fake pyodbc-style connection that records each batch and its
positional binds and answers catalog/call statements from canned rows.
tests/test_db_procedures_mssql_live.py runs the same paths against a real
SQL Server when one is configured.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.db_adapter import DbAdapter
from legacy2mcp.adapters.db_dialects import ProcedureLookupError, SqlServerDialect
from legacy2mcp.config import DbAdapterSettings


# sys.parameters rows: (object type, parameter_id, name, base type, type name,
# type schema, is_user_defined, is_table_type, max_length, precision, scale,
# is_output, has_default_value)
def _param(position, name, base, max_length=4, precision=10, scale=0, output=False, *, kind="P ", **extra):
    row = {
        "type_name": base,
        "type_schema": "sys",
        "user_defined": False,
        "table_type": False,
        "has_default": False,
    }
    row.update(extra)
    return (
        kind, position, name, base, row["type_name"], row["type_schema"], row["user_defined"],
        row["table_type"], max_length, precision, scale, output, row["has_default"],
    )


APPLY_DISCOUNT = [
    _param(1, "@order_id", "int"),
    _param(2, "@pct", "decimal", 9, 5, 2),
    _param(3, "@note", "nvarchar", 400, 0, 0, True),
    _param(4, "@new_total", "decimal", 9, 10, 2, True),
]
ORDERS_BY_STATUS = [
    _param(1, "@status", "varchar", 20, kind="IF"),
    _param(2, "@max_rows", "int", kind="IF"),
]
ORDER_TOTAL = [_param(1, "@order_id", "int", kind="FN")]
NO_PARAMS = [("P ",) + (None,) * 12]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._sets: list[tuple[tuple, list]] = []
        self._rows: list = []

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, list(params or [])))
        self.description, self._rows, self._sets = None, [], []
        if "FROM sys.objects" in sql:
            schema, name = params
            self._rows = self.conn.catalog.get((schema, name), [])
            return
        if self.conn.fail_with is not None:
            raise self.conn.fail_with
        self._sets = list(self.conn.result_sets)
        self._advance()

    def _advance(self):
        columns, self._rows = self._sets.pop(0) if self._sets else ((), [])
        self.description = [(c,) for c in columns] if columns else None

    def nextset(self):
        if not self._sets:
            return False
        self._advance()
        return True

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self, catalog=None, result_sets=(), fail_with=None):
        self.catalog = catalog or {}
        self.result_sets = result_sets
        self.fail_with = fail_with
        self.calls: list[tuple[str, list]] = []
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
        return [(sql, binds) for sql, binds in self.calls if "FROM sys.objects" not in sql]


def _describe(rows, name, schema=None):
    key = (schema or "dbo", name)
    return SqlServerDialect().describe_procedure(FakeConnection({key: rows}), name, schema)


def _adapter(conn, procedures, allow_write_operations=False):
    settings = DbAdapterSettings.model_validate(
        {
            "dialect": "mssql",
            "dsn_env": "UNUSED_DSN",
            "allow_write_operations": allow_write_operations,
            "procedures": procedures,
        }
    )
    adapter = DbAdapter("db", settings, dialect=SqlServerDialect())
    adapter._conn = conn  # never connects: the fake stands in for pyodbc
    return adapter


# --- describe_procedure: what the catalog says ---------------------------------


def test_describe_reads_modes_and_declarable_types_from_sys_parameters():
    info = _describe(APPLY_DISCOUNT, "apply_discount")

    assert info.kind == "procedure" and not info.scalar
    assert [(p.name, p.sql_type, p.mode, p.has_default, p.declared_type) for p in info.params] == [
        ("order_id", "int", "IN", False, "int"),
        ("pct", "decimal", "IN", False, "decimal(5, 2)"),
        # An OUTPUT parameter also takes a value in, and is NULL when left out.
        ("note", "nvarchar", "INOUT", True, "nvarchar(200)"),
        ("new_total", "decimal", "INOUT", True, "decimal(10, 2)"),
    ]


@pytest.mark.parametrize(
    "base, max_length, precision, scale, declared",
    [
        ("varchar", -1, 0, 0, "varchar(max)"),
        ("nvarchar", -1, 0, 0, "nvarchar(max)"),
        ("nchar", 20, 0, 0, "nchar(10)"),
        ("varbinary", 16, 0, 0, "varbinary(16)"),
        ("numeric", 9, 18, 4, "numeric(18, 4)"),
        ("datetime2", 8, 27, 7, "datetime2(7)"),
        ("bit", 1, 1, 0, "bit"),
        ("uniqueidentifier", 16, 0, 0, "uniqueidentifier"),
    ],
)
def test_declared_type_carries_length_precision_and_scale(base, max_length, precision, scale, declared):
    [param] = _describe([_param(1, "@value", base, max_length, precision, scale, True)], "p").params
    assert param.declared_type == declared


def test_an_alias_type_is_declared_by_its_own_schema_qualified_name():
    rows = [_param(1, "@code", "nvarchar", 10, output=True, type_name="OrderCode", type_schema="sales", user_defined=True)]
    [param] = _describe(rows, "p").params
    assert param.sql_type == "nvarchar"  # the base type drives the JSON schema
    assert param.declared_type == '"sales"."OrderCode"'


def test_functions_are_told_apart_scalar_from_table_valued():
    assert _describe(ORDERS_BY_STATUS, "orders_by_status").kind == "function"
    assert not _describe(ORDERS_BY_STATUS, "orders_by_status").scalar
    assert _describe(ORDER_TOTAL, "order_total").scalar


def test_a_routine_with_no_parameters_has_none():
    assert _describe(NO_PARAMS, "nightly_close").params == []


def test_the_lookup_is_schema_qualified_and_bound():
    conn = FakeConnection({("sales", "apply_discount"): APPLY_DISCOUNT})
    SqlServerDialect().describe_procedure(conn, "apply_discount", "sales")
    [(sql, binds)] = conn.calls
    assert binds == ["sales", "apply_discount"]
    assert "?" in sql and "apply_discount" not in sql


@pytest.mark.parametrize(
    "rows, message",
    [
        ([], "was not found"),
        ([_param(1, "@rows", "OrderLines", table_type=True)], "table-valued parameter"),
        ([_param(1, "@c", "cursor", output=True)], "cursor parameter"),
        ([_param(1, "@x = 1; DROP TABLE t; --", "int")], "only parameters named like @plain_name"),
    ],
)
def test_describe_refuses_what_it_cannot_call(rows, message):
    with pytest.raises(ProcedureLookupError, match=message):
        _describe(rows, "p")


# --- call_procedure: the batch and its binds ------------------------------------


def test_procedure_call_reads_output_parameters_back_through_declared_variables():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn = FakeConnection(result_sets=[(("note", "new_total"), [("vip (-10%)", Decimal("9.45"))])])

    rows = SqlServerDialect().call_procedure(
        conn, info, None, {"order_id": 1, "pct": 10.0, "note": "vip"}, read_only=False
    )

    [(sql, binds)] = conn.call_statements()
    assert sql.splitlines() == [
        "SET NOCOUNT ON;",
        "DECLARE @l2m_out2 nvarchar(200) = ?;",
        "DECLARE @l2m_out3 decimal(10, 2);",
        'EXEC "dbo"."apply_discount" @order_id = ?, @pct = ?, @note = @l2m_out2 OUTPUT, '
        "@new_total = @l2m_out3 OUTPUT;",
        'SELECT @l2m_out2 AS "note", @l2m_out3 AS "new_total";',
    ]
    # The DECLARE values come first, in the order the batch uses them.
    assert binds == ["vip", 1, 10.0]
    assert rows == [{"note": "vip (-10%)", "new_total": Decimal("9.45")}]
    assert conn.commits == 1 and conn.rollbacks == 0


def test_a_left_out_in_parameter_is_not_passed_so_its_default_applies():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn = FakeConnection(result_sets=[(("note", "new_total"), [(None, Decimal("1"))])])
    SqlServerDialect().call_procedure(conn, info, "sales", {"order_id": 1}, read_only=False)

    [(sql, binds)] = conn.call_statements()
    assert 'EXEC "sales"."apply_discount" @order_id = ?, @note' in sql
    assert "@pct" not in sql
    assert binds == [1]


def test_the_procedure_own_result_sets_are_skipped_for_the_final_select():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn = FakeConnection(
        result_sets=[
            (("id", "total"), [(1, Decimal("10.50"))]),  # a SELECT inside the procedure
            ((), []),  # a row count
            (("note", "new_total"), [("x", Decimal("9.45"))]),
        ]
    )
    rows = SqlServerDialect().call_procedure(conn, info, None, {"order_id": 1, "pct": 10}, read_only=False)
    assert rows == [{"note": "x", "new_total": Decimal("9.45")}]


def test_a_procedure_without_output_parameters_runs_a_bare_exec():
    info = _describe(NO_PARAMS, "nightly_close")
    conn = FakeConnection(result_sets=[(("id",), [(1,)])])
    rows = SqlServerDialect().call_procedure(conn, info, None, {}, read_only=False)

    [(sql, binds)] = conn.call_statements()
    assert sql.splitlines() == ["SET NOCOUNT ON;", 'EXEC "dbo"."nightly_close";']
    assert binds == []
    assert rows == []  # only OUTPUT values are returned for a procedure


def test_table_valued_function_is_selected_from_with_default_for_a_left_out_argument():
    info = _describe(ORDERS_BY_STATUS, "orders_by_status")
    conn = FakeConnection(result_sets=[(("id", "total"), [(1, Decimal("10.50")), (2, Decimal("20.00"))])])
    rows = SqlServerDialect().call_procedure(conn, info, None, {"status": "open"}, read_only=True)

    [(sql, binds)] = conn.call_statements()
    assert sql == 'SELECT * FROM "dbo"."orders_by_status"(?, DEFAULT);'
    assert binds == ["open"]
    assert rows == [{"id": 1, "total": Decimal("10.50")}, {"id": 2, "total": Decimal("20.00")}]


def test_scalar_function_is_selected_as_one_column_named_after_it():
    info = _describe(ORDER_TOTAL, "order_total")
    conn = FakeConnection(result_sets=[(("order_total",), [(Decimal("10.50"),)])])
    rows = SqlServerDialect().call_procedure(conn, info, None, {"order_id": 1}, read_only=True)

    [(sql, _)] = conn.call_statements()
    assert sql == 'SELECT "dbo"."order_total"(?) AS "order_total";'
    assert rows == [{"order_total": Decimal("10.50")}]


def test_a_read_only_call_is_rolled_back_not_committed():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn = FakeConnection(result_sets=[(("note", "new_total"), [(None, None)])])
    SqlServerDialect().call_procedure(conn, info, None, {"order_id": 1}, read_only=True)
    assert conn.commits == 0 and conn.rollbacks == 1


def test_a_failed_call_is_rolled_back_and_raised():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn = FakeConnection(fail_with=RuntimeError("order 9 not found"))
    with pytest.raises(RuntimeError, match="order 9 not found"):
        SqlServerDialect().call_procedure(conn, info, None, {"order_id": 9}, read_only=False)
    assert conn.commits == 0 and conn.rollbacks == 1


def test_identifiers_are_quoted_so_a_name_cannot_break_out():
    info = _describe(APPLY_DISCOUNT, 'odd"name')
    conn = FakeConnection(result_sets=[])
    SqlServerDialect().call_procedure(conn, info, 'we"ird', {"order_id": 1}, read_only=False)
    [(sql, _)] = conn.call_statements()
    assert 'EXEC "we""ird"."odd""name" ' in sql


# --- through the adapter: the tool an MCP client sees ---------------------------


@pytest.mark.asyncio
async def test_adapter_tool_schema_and_result_for_a_sql_server_procedure():
    conn = FakeConnection(
        {("dbo", "apply_discount"): APPLY_DISCOUNT},
        result_sets=[(("note", "new_total"), [("vip (-10%)", Decimal("9.45"))])],
    )
    adapter = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True)
    [tool] = adapter.discover_tools()

    assert tool.name == "db_proc_apply_discount"
    assert tool.metadata["db_procedure"] == "dbo.apply_discount"
    assert tool.input_schema["required"] == ["order_id", "pct"]
    assert set(tool.input_schema["properties"]) == {"order_id", "pct", "note", "new_total"}
    assert set(tool.output_schema["properties"]) == {"note", "new_total"}

    result = await adapter.invoke(tool.name, {"order_id": 1, "pct": 10, "note": "vip"})
    assert result == {"note": "vip (-10%)", "new_total": Decimal("9.45")}


def test_adapter_hides_a_write_procedure_unless_writes_are_allowed():
    conn = FakeConnection({("dbo", "apply_discount"): APPLY_DISCOUNT})
    assert _adapter(conn, [{"name": "apply_discount"}]).discover_tools() == []
    assert len(_adapter(conn, [{"name": "apply_discount", "read_only": True}]).discover_tools()) == 1


def test_adapter_reports_a_procedure_it_cannot_call():
    conn = FakeConnection({("dbo", "load_lines"): [_param(1, "@rows", "OrderLines", table_type=True)]})
    with pytest.raises(AdapterError, match="table-valued parameter"):
        _adapter(conn, [{"name": "load_lines", "read_only": True}]).discover_tools()
