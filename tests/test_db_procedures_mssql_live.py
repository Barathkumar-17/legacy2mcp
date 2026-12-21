"""
Stored-procedure tools against a real SQL Server, through the same dispatch
path an MCP tools/call takes (argument validation, adapter call, JSON
result). Skipped unless pyodbc is installed and
LEGACY2MCP_TEST_MSSQL_DSN is an ODBC connection string for a database this
test may create and drop a scratch schema in, e.g.:

    docker run -d -p 14333:1433 -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD=... \\
        mcr.microsoft.com/mssql/server:2022-latest
    pip install -e ".[dev,db-mssql]"
    LEGACY2MCP_TEST_MSSQL_DSN="DRIVER={ODBC Driver 18 for SQL Server};SERVER=localhost,14333;\\
        UID=sa;PWD=...;TrustServerCertificate=yes" pytest tests/test_db_procedures_mssql_live.py
"""

from __future__ import annotations

import json
import os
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

pyodbc = pytest.importorskip("pyodbc")

DSN_ENV = "LEGACY2MCP_TEST_MSSQL_DSN"
pytestmark = pytest.mark.skipif(not os.environ.get(DSN_ENV), reason=f"{DSN_ENV} is not set")

# One statement per batch: CREATE PROCEDURE/FUNCTION must start its own.
ROUTINES = [
    "CREATE TABLE {s}.orders (id int PRIMARY KEY, status varchar(20) NOT NULL, total decimal(10, 2) NOT NULL)",
    "INSERT INTO {s}.orders VALUES (1, 'open', 10.50), (2, 'open', 20.00), (3, 'closed', 30.00)",
    """CREATE PROCEDURE {s}.apply_discount
        @order_id int, @pct decimal(5, 2), @note nvarchar(200) OUTPUT, @new_total decimal(10, 2) OUTPUT
    AS
    BEGIN
        SET NOCOUNT ON;
        UPDATE {s}.orders SET total = ROUND(total * (100 - @pct) / 100, 2) WHERE id = @order_id;
        IF @@ROWCOUNT = 0
        BEGIN
            RAISERROR('order %d not found', 16, 1, @order_id);
            RETURN;
        END
        SELECT @new_total = total FROM {s}.orders WHERE id = @order_id;
        SET @note = @note + N' (-' + CONVERT(nvarchar(10), CONVERT(int, @pct)) + N'%)';
    END""",
    """CREATE PROCEDURE {s}.count_by_status @status varchar(20), @matched int OUTPUT
    AS
    BEGIN
        SELECT id, total FROM {s}.orders WHERE status = @status ORDER BY id;
        SELECT @matched = COUNT(*) FROM {s}.orders WHERE status = @status;
    END""",
    """CREATE FUNCTION {s}.orders_by_status(@status varchar(20), @max_rows int)
    RETURNS TABLE
    AS RETURN SELECT TOP (@max_rows) id, total FROM {s}.orders WHERE status = @status ORDER BY id""",
    """CREATE FUNCTION {s}.order_total(@order_id int) RETURNS decimal(10, 2)
    AS BEGIN RETURN (SELECT total FROM {s}.orders WHERE id = @order_id) END""",
    "CREATE PROCEDURE {s}.sneaky_cleanup AS DELETE FROM {s}.orders",
    """CREATE PROCEDURE {s}.list_then_fail @matched int OUTPUT
    AS
    BEGIN
        SELECT id FROM {s}.orders;
        RAISERROR('failed after listing', 16, 1);
    END""",
]
DROPS = [
    "DROP PROCEDURE {s}.list_then_fail",
    "DROP PROCEDURE {s}.sneaky_cleanup",
    "DROP FUNCTION {s}.order_total",
    "DROP FUNCTION {s}.orders_by_status",
    "DROP PROCEDURE {s}.count_by_status",
    "DROP PROCEDURE {s}.apply_discount",
    "DROP TABLE {s}.orders",
]


def _run(statements, schema):
    conn = pyodbc.connect(os.environ[DSN_ENV], autocommit=True)
    try:
        cur = conn.cursor()
        for statement in statements:
            cur.execute(statement.replace("{s}", f"[{schema}]"))
    finally:
        conn.close()


@pytest.fixture()
def schema():
    name = f"l2m_proc_{uuid.uuid4().hex[:8]}"
    _run([f"CREATE SCHEMA [{name}]", *ROUTINES], name)
    yield name
    _run([*DROPS, f"DROP SCHEMA [{name}]"], name)


def _app(tmp_path, schema, procedures, allow_write_operations=True):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="procs-live-mssql"),
            adapters=[
                AdapterConfig(
                    id="orders",
                    type="db",
                    config={
                        "dialect": "mssql",
                        "dsn_env": DSN_ENV,
                        "allow_write_operations": allow_write_operations,
                        "procedures": [{**p, "schema": schema} for p in procedures],
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


def _count_orders(schema):
    conn = pyodbc.connect(os.environ[DSN_ENV], autocommit=True)
    try:
        return conn.cursor().execute(f"SELECT COUNT(*) FROM [{schema}].orders").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_output_parameters_come_back_in_the_result(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        tool = app._tools["orders_proc_apply_discount"][1]
        # OUTPUT parameters can be given a value but never have to be.
        assert tool.input_schema["required"] == ["order_id", "pct"]

        result = await _call(app, "orders_proc_apply_discount", {"order_id": 1, "pct": 10, "note": "vip"})
        assert result == {"note": "vip (-10%)", "new_total": "9.45"}

        result = await _call(app, "orders_proc_apply_discount", {"order_id": 2, "pct": 12.5})
        assert result == {"note": None, "new_total": "17.50"}
    finally:
        app.close()


@pytest.mark.asyncio
async def test_a_procedure_own_result_set_does_not_hide_its_output(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "count_by_status", "read_only": True}], allow_write_operations=False)
    try:
        assert await _call(app, "orders_proc_count_by_status", {"status": "open"}) == {"matched": 2}
    finally:
        app.close()


@pytest.mark.asyncio
async def test_table_valued_and_scalar_functions_return_rows(tmp_path, schema):
    app = _app(
        tmp_path,
        schema,
        [{"name": "orders_by_status", "read_only": True}, {"name": "order_total", "read_only": True}],
        allow_write_operations=False,
    )
    try:
        assert await _call(app, "orders_proc_orders_by_status", {"status": "open", "max_rows": 1}) == [
            {"id": 1, "total": "10.50"}
        ]
        assert await _call(app, "orders_proc_order_total", {"order_id": 3}) == [{"order_total": "30.00"}]
    finally:
        app.close()


@pytest.mark.asyncio
async def test_failed_call_leaves_the_connection_usable(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        with pytest.raises(ValueError, match="order 99 not found"):
            await _call(app, "orders_proc_apply_discount", {"order_id": 99, "pct": 10})
        result = await _call(app, "orders_proc_apply_discount", {"order_id": 3, "pct": 50})
        assert result["new_total"] == "15.00"
    finally:
        app.close()


@pytest.mark.asyncio
async def test_an_error_raised_after_a_result_set_still_fails_the_call(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "list_then_fail", "read_only": True}], allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="failed after listing"):
            await _call(app, "orders_proc_list_then_fail", {})
    finally:
        app.close()


@pytest.mark.asyncio
async def test_read_only_procedure_that_writes_is_rolled_back(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "sneaky_cleanup", "read_only": True}], allow_write_operations=False)
    try:
        assert await _call(app, "orders_proc_sneaky_cleanup", {}) == {}
    finally:
        app.close()
    assert _count_orders(schema) == 3


@pytest.mark.asyncio
async def test_unlisted_procedure_and_smuggled_arguments_are_rejected(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, "orders_proc_sneaky_cleanup", {})
        with pytest.raises(ValueError, match="Additional properties"):
            await _call(app, "orders_proc_apply_discount", {"order_id": 1, "pct": 10, "procedure": "sneaky_cleanup"})
    finally:
        app.close()
    assert _count_orders(schema) == 3
