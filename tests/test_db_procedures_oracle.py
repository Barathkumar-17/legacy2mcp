"""
Stored-procedure tools on an Oracle db adapter (`dialect: oracle`), tested
against a fake python-oracledb connection that records each statement and
its binds, answers the catalog lookup from canned ALL_ARGUMENTS rows, and
fills OUT variables with canned values. A stand-in `oracledb` module supplies
the DB_TYPE_* constants, so these tests don't need the driver installed.
tests/test_db_procedures_oracle_live.py runs the same paths against a real
Oracle when one is configured.
"""

from __future__ import annotations

import sys
import types

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.db_adapter import DbAdapter
from legacy2mcp.adapters.db_dialects import OracleDialect, ProcedureLookupError
from legacy2mcp.config import DbAdapterSettings


@pytest.fixture(autouse=True)
def fake_oracledb(monkeypatch):
    module = types.ModuleType("oracledb")
    for name in (
        "NUMBER", "BINARY_DOUBLE", "DATE", "TIMESTAMP", "TIMESTAMP_TZ", "BOOLEAN",
        "CLOB", "RAW", "NVARCHAR", "VARCHAR",
    ):
        setattr(module, f"DB_TYPE_{name}", name)
    monkeypatch.setitem(sys.modules, "oracledb", module)


# ALL_ARGUMENTS rows as the lookup returns them: (owner, object type,
# position, argument name, data type, in_out, defaulted).
def _arg(position, name, data_type, in_out="IN", defaulted="N", *, kind="PROCEDURE", owner="SCOTT"):
    return (owner, kind, position, name, data_type, in_out, defaulted)


APPLY_DISCOUNT = [
    _arg(1, "ORDER_ID", "NUMBER"),
    _arg(2, "PCT", "NUMBER", defaulted="Y"),
    _arg(3, "NOTE", "VARCHAR2", "IN/OUT"),
    _arg(4, "NEW_TOTAL", "NUMBER", "OUT"),
]
ORDER_TOTAL = [
    _arg(0, None, "NUMBER", "OUT", kind="FUNCTION"),
    _arg(1, "ORDER_ID", "NUMBER", kind="FUNCTION"),
]
NO_PARAMS = [("SCOTT", "PROCEDURE", 1, None, None, "IN", "N")]


class FakeVar:
    def __init__(self, db_type, size=None):
        self.db_type, self.size = db_type, size
        self.value = None
        self.set_to = "unset"

    def setvalue(self, pos, value):
        assert pos == 0
        self.value = self.set_to = value

    def getvalue(self):
        return self.value


class FakeLob:
    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows: list = []

    def var(self, db_type, size=None):
        return FakeVar(db_type, size)

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, dict(params or {})))
        if "FROM all_objects" in sql:
            self._rows = self.conn.catalog.get((params["owner"], params["name"]), [])
            return
        if self.conn.fail_with is not None and sql.startswith("BEGIN"):
            raise self.conn.fail_with
        for key, value in self.conn.out_values.items():
            if key in (params or {}):
                params[key].value = value

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self, catalog=None, out_values=None, fail_with=None):
        self.catalog = catalog or {}
        self.out_values = out_values or {}
        self.fail_with = fail_with
        self.calls: list[tuple[str, dict]] = []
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
        return [(sql, binds) for sql, binds in self.calls if "FROM all_objects" not in sql]


def _describe(rows, name, schema=None):
    key = (schema.upper() if schema else None, name.upper())
    return OracleDialect().describe_procedure(FakeConnection({key: rows}), name, schema)


def _call(info, arguments, schema=None, read_only=False, **conn_kwargs):
    conn = FakeConnection(**conn_kwargs)
    rows = OracleDialect().call_procedure(conn, info, schema, arguments, read_only=read_only)
    return conn, rows


def _adapter(conn, procedures, allow_write_operations=False):
    settings = DbAdapterSettings.model_validate(
        {
            "dialect": "oracle",
            "dsn_env": "UNUSED_DSN",
            "allow_write_operations": allow_write_operations,
            "procedures": procedures,
        }
    )
    adapter = DbAdapter("db", settings, dialect=OracleDialect())
    adapter._conn = conn  # never connects: the fake stands in for oracledb
    return adapter


# --- describe_procedure: what the catalog says ---------------------------------


def test_describe_reads_modes_and_defaults_and_lower_cases_the_names():
    info = _describe(APPLY_DISCOUNT, "apply_discount")

    assert info.kind == "procedure" and not info.scalar
    assert [(p.name, p.sql_type, p.mode, p.has_default) for p in info.params] == [
        ("order_id", "NUMBER", "IN", False),
        ("pct", "NUMBER", "IN", True),
        ("note", "VARCHAR2", "INOUT", False),
        ("new_total", "NUMBER", "OUT", False),
    ]


def test_a_function_return_value_is_kept_apart_from_its_parameters():
    info = _describe(ORDER_TOTAL, "order_total")

    assert info.kind == "function" and info.scalar
    assert info.return_type == "NUMBER"
    assert [p.name for p in info.params] == ["order_id"]


def test_a_routine_with_no_parameters_has_none():
    assert _describe(NO_PARAMS, "rebuild_totals").params == []


def test_the_lookup_upper_cases_the_names_and_binds_them():
    conn = FakeConnection({("SALES", "APPLY_DISCOUNT"): APPLY_DISCOUNT})
    OracleDialect().describe_procedure(conn, "apply_discount", "sales")
    [(sql, binds)] = conn.calls
    assert binds == {"owner": "SALES", "name": "APPLY_DISCOUNT"}
    assert "package_name IS NULL AND a.data_level = 0" in sql


def test_with_no_schema_the_lookup_uses_the_current_schema():
    conn = FakeConnection({(None, "APPLY_DISCOUNT"): APPLY_DISCOUNT})
    OracleDialect().describe_procedure(conn, "apply_discount", None)
    [(sql, binds)] = conn.calls
    assert binds["owner"] is None
    assert "NVL(:owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'))" in sql


@pytest.mark.parametrize(
    "rows, message",
    [
        ([], "not found in the live catalog as a standalone procedure or function"),
        ([_arg(1, "RESULTS", "REF CURSOR", "OUT")], "has a parameter RESULTS of type REF CURSOR"),
        ([_arg(1, "LINE", "PL/SQL RECORD")], "PL/SQL RECORD"),
        ([_arg(0, None, "TABLE", "OUT", kind="FUNCTION")], "returns TABLE"),
        ([_arg(1, None, "NUMBER")], "unnamed parameter at position 1"),
        ([_arg(1, "OrderId", "NUMBER")], "plain unquoted names"),
        ([_arg(1, "ORDER ID", "NUMBER")], "plain unquoted names"),
    ],
)
def test_describe_refuses_what_it_cannot_call(rows, message):
    with pytest.raises(ProcedureLookupError, match=message):
        _describe(rows, "p")


# --- call_procedure: the block it runs -------------------------------------------


def test_procedure_call_uses_named_notation_and_reads_out_parameters_back():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn, rows = _call(
        info, {"order_id": 7, "pct": 10, "note": "vip"}, "scott", out_values={"b2": "vip (-10%)", "b3": 9.45}
    )

    [(block, binds)] = conn.call_statements()
    assert block == 'BEGIN "SCOTT"."APPLY_DISCOUNT"(ORDER_ID => :b0, PCT => :b1, NOTE => :b2, NEW_TOTAL => :b3); END;'
    assert binds["b0"] == 7 and binds["b1"] == 10
    # IN OUT takes the caller's value in; OUT starts empty.
    assert binds["b2"].set_to == "vip" and binds["b2"].db_type == "VARCHAR"
    assert binds["b3"].set_to == "unset" and binds["b3"].db_type == "NUMBER"
    assert rows == [{"note": "vip (-10%)", "new_total": 9.45}]
    assert conn.commits == 1 and conn.rollbacks == 0


def test_a_left_out_in_parameter_is_not_passed_so_its_default_applies():
    info = _describe(APPLY_DISCOUNT, "apply_discount")
    conn, _ = _call(info, {"order_id": 7})

    [(block, _)] = conn.call_statements()
    assert block == 'BEGIN "APPLY_DISCOUNT"(ORDER_ID => :b0, NOTE => :b1, NEW_TOTAL => :b2); END;'


def test_a_procedure_without_parameters_is_called_bare_and_returns_no_row():
    conn, rows = _call(_describe(NO_PARAMS, "rebuild_totals"), {})
    [(block, binds)] = conn.call_statements()
    assert block == 'BEGIN "REBUILD_TOTALS"; END;'
    assert binds == {} and rows == []


def test_function_return_value_comes_back_as_one_column_named_after_it():
    info = _describe(ORDER_TOTAL, "order_total")
    conn, rows = _call(info, {"order_id": 3}, out_values={"ret": 42.5})

    [(block, binds)] = conn.call_statements()
    assert block == 'BEGIN :ret := "ORDER_TOTAL"(ORDER_ID => :b0); END;'
    assert binds["ret"].db_type == "NUMBER"
    assert rows == [{"order_total": 42.5}]


@pytest.mark.parametrize(
    "data_type, db_type",
    [
        ("NUMBER", "NUMBER"),
        ("BINARY_DOUBLE", "BINARY_DOUBLE"),
        ("DATE", "DATE"),
        ("TIMESTAMP(6)", "TIMESTAMP"),
        ("TIMESTAMP(6) WITH TIME ZONE", "TIMESTAMP_TZ"),
        ("PL/SQL BOOLEAN", "BOOLEAN"),
        ("CLOB", "CLOB"),
        ("RAW", "RAW"),
        ("NVARCHAR2", "NVARCHAR"),
        ("CHAR", "VARCHAR"),
    ],
)
def test_out_variables_are_typed_after_the_catalog(data_type, db_type):
    info = _describe([_arg(1, "VALUE", data_type, "OUT")], "p")
    conn, _ = _call(info, {})
    [(_, binds)] = conn.call_statements()
    assert binds["b0"].db_type == db_type


def test_a_lob_out_value_is_read_into_text():
    info = _describe([_arg(1, "BODY", "CLOB", "OUT")], "p")
    _, rows = _call(info, {}, out_values={"b0": FakeLob("long text")})
    assert rows == [{"body": "long text"}]


def test_a_read_only_call_runs_in_a_read_only_transaction_and_is_rolled_back():
    conn, _ = _call(_describe(ORDER_TOTAL, "order_total"), {"order_id": 1}, read_only=True)
    assert [sql for sql, _ in conn.call_statements()][0] == "SET TRANSACTION READ ONLY"
    assert conn.commits == 0 and conn.rollbacks == 1


def test_a_failed_call_is_rolled_back_and_raised():
    with pytest.raises(RuntimeError, match="ORA-20001"):
        _call(_describe(ORDER_TOTAL, "order_total"), {"order_id": 1}, fail_with=RuntimeError("ORA-20001: no order"))


def test_the_routine_name_is_quoted_so_it_cannot_break_out():
    info = _describe(NO_PARAMS, 'x"; DROP TABLE t; --')
    conn, _ = _call(info, {}, schema="s")
    [(block, _)] = conn.call_statements()
    assert block == 'BEGIN "S"."X""; DROP TABLE T; --"; END;'


# --- through the adapter ----------------------------------------------------------


@pytest.mark.asyncio
async def test_adapter_tool_schema_and_result_for_an_oracle_procedure():
    conn = FakeConnection({(None, "APPLY_DISCOUNT"): APPLY_DISCOUNT}, out_values={"b1": "ok", "b2": 9.0})
    adapter = _adapter(conn, [{"name": "apply_discount"}], allow_write_operations=True)

    [tool] = adapter.discover_tools()
    assert tool.name == "db_proc_apply_discount"
    assert tool.input_schema["properties"] == {
        "order_id": {"type": "number"},
        "pct": {"type": "number"},
        "note": {"type": "string"},
    }
    assert tool.input_schema["required"] == ["order_id", "note"]
    # No schema configured: the name stands alone, it doesn't read "None.apply_discount".
    assert tool.metadata["db_procedure"] == "apply_discount"
    assert "'apply_discount'" in tool.description

    result = await adapter.invoke(tool.name, {"order_id": 1, "note": "x"})
    assert result == {"note": "ok", "new_total": 9.0}


def test_adapter_hides_a_write_procedure_unless_writes_are_allowed():
    conn = FakeConnection({(None, "APPLY_DISCOUNT"): APPLY_DISCOUNT})
    assert _adapter(conn, [{"name": "apply_discount"}]).discover_tools() == []
    tools = _adapter(conn, [{"name": "apply_discount", "read_only": True}]).discover_tools()
    assert [t.name for t in tools] == ["db_proc_apply_discount"]


def test_adapter_reports_a_procedure_it_cannot_call():
    adapter = _adapter(FakeConnection(), [{"name": "missing_proc", "read_only": True}])
    with pytest.raises(AdapterError, match="MISSING_PROC' was not found"):
        adapter.discover_tools()


def test_config_accepts_procedures_on_oracle():
    settings = DbAdapterSettings.model_validate(
        {"dialect": "oracle", "dsn_env": "X", "procedures": [{"name": "apply_discount", "schema": "scott"}]}
    )
    assert settings.procedures[0].db_schema == "scott"
