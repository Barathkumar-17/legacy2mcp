"""
Stored-procedure tools against a real Oracle, through the same dispatch path
an MCP tools/call takes (argument validation, adapter call, JSON result).
Skipped unless oracledb is installed and LEGACY2MCP_TEST_ORACLE_DSN is an
ordinary (unquoted) user with CREATE SESSION, CREATE TABLE, CREATE PROCEDURE
and tablespace quota, which creates and drops scratch objects in its own
schema, e.g.:

    docker run -d -p 1521:1521 -e ORACLE_PASSWORD=... -e APP_USER=l2m \\
        -e APP_USER_PASSWORD=... gvenzl/oracle-free:23-slim
    pip install -e ".[dev,db-oracle]"
    LEGACY2MCP_TEST_ORACLE_DSN=l2m/...@localhost:1521/FREEPDB1 \\
        pytest tests/test_db_procedures_oracle_live.py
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

oracledb = pytest.importorskip("oracledb")

DSN_ENV = "LEGACY2MCP_TEST_ORACLE_DSN"
pytestmark = pytest.mark.skipif(not os.environ.get(DSN_ENV), reason=f"{DSN_ENV} is not set")


def _objects(suffix):
    orders = f"L2M_ORDERS_{suffix}"
    return orders, [
        f"CREATE TABLE {orders} (ID NUMBER PRIMARY KEY, TOTAL NUMBER(10, 2) NOT NULL, NOTE VARCHAR2(200))",
        f"INSERT INTO {orders} VALUES (1, 10.50, NULL)",
        f"INSERT INTO {orders} VALUES (2, 20.00, NULL)",
        f"""CREATE PROCEDURE apply_discount_{suffix} (
                order_id IN NUMBER,
                pct IN NUMBER DEFAULT 10,
                note IN OUT VARCHAR2,
                new_total OUT NUMBER) AS
            BEGIN
                UPDATE {orders} SET total = ROUND(total * (100 - pct) / 100, 2), note = note
                    WHERE id = order_id RETURNING total INTO new_total;
                IF SQL%ROWCOUNT = 0 THEN
                    RAISE_APPLICATION_ERROR(-20001, 'no order ' || order_id);
                END IF;
                note := note || ' (-' || pct || '%)';
            END;""",
        f"""CREATE FUNCTION order_total_{suffix} (order_id IN NUMBER) RETURN NUMBER AS
                t NUMBER;
            BEGIN
                SELECT total INTO t FROM {orders} WHERE id = order_id;
                RETURN t;
            END;""",
        f"""CREATE PROCEDURE order_summary_{suffix} (
                order_id IN NUMBER, created OUT DATE, body OUT CLOB) AS
            BEGIN
                created := DATE '2026-12-21';
                body := TO_CLOB('order ' || order_id || ': ') || RPAD('x', 5000, 'x');
            END;""",
        f"""CREATE PROCEDURE sneaky_write_{suffix} AS
            BEGIN
                DELETE FROM {orders};
            END;""",
        f"""CREATE PROCEDURE open_orders_{suffix} (results OUT SYS_REFCURSOR) AS
            BEGIN
                OPEN results FOR SELECT id FROM {orders};
            END;""",
    ]


def _wait_until_read_only_transactions_see(conn, table):
    """A read-only transaction refuses a table created in roughly the last few
    seconds (ORA-01466: Oracle maps SCNs to time coarsely), so a `read_only`
    call right after the fixture's CREATE TABLE would fail for that reason
    alone. Wait it out instead of hiding it with a retry in the code."""
    cur = conn.cursor()
    deadline = time.monotonic() + 30
    while True:
        try:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            cur.fetchone()
            conn.rollback()
            return
        except oracledb.DatabaseError as exc:
            conn.rollback()
            if "ORA-01466" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(1)


@pytest.fixture()
def suffix():
    suffix = uuid.uuid4().hex[:6].upper()
    orders, statements = _objects(suffix)
    conn = oracledb.connect(os.environ[DSN_ENV])
    cur = conn.cursor()
    try:
        for statement in statements:
            cur.execute(statement)
        conn.commit()
        _wait_until_read_only_transactions_see(conn, orders)
        yield suffix
    finally:
        for kind, name in [
            ("PROCEDURE", f"APPLY_DISCOUNT_{suffix}"),
            ("FUNCTION", f"ORDER_TOTAL_{suffix}"),
            ("PROCEDURE", f"ORDER_SUMMARY_{suffix}"),
            ("PROCEDURE", f"SNEAKY_WRITE_{suffix}"),
            ("PROCEDURE", f"OPEN_ORDERS_{suffix}"),
            ("TABLE", orders),
        ]:
            try:
                cur.execute(f"DROP {kind} {name}" + (" PURGE" if kind == "TABLE" else ""))
            except oracledb.DatabaseError:
                pass
        conn.close()


def _app(tmp_path, procedures, allow_write_operations=True):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="procs-live-oracle"),
            adapters=[
                AdapterConfig(
                    id="orders",
                    type="db",
                    config={
                        "dialect": "oracle",
                        "dsn_env": DSN_ENV,
                        "allow_write_operations": allow_write_operations,
                        "procedures": procedures,
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


def _orders(suffix):
    conn = oracledb.connect(os.environ[DSN_ENV])
    try:
        cur = conn.cursor()
        cur.execute(f"SELECT id, total FROM L2M_ORDERS_{suffix} ORDER BY id")
        return [(int(i), float(t)) for i, t in cur.fetchall()]
    finally:
        conn.close()


def _owner():
    conn = oracledb.connect(os.environ[DSN_ENV])
    try:
        cur = conn.cursor()
        cur.execute("SELECT USER FROM dual")
        return cur.fetchone()[0]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_out_and_in_out_parameters_come_back_in_the_result(tmp_path, suffix):
    name = f"apply_discount_{suffix.lower()}"
    app = _app(tmp_path, [{"name": name}])
    try:
        tool = app._tools[f"orders_proc_{name}"][1]
        # pct has a default; IN OUT note has none, so it has to be given.
        assert tool.input_schema["required"] == ["order_id", "note"]
        assert set(tool.input_schema["properties"]) == {"order_id", "pct", "note"}

        result = await _call(app, f"orders_proc_{name}", {"order_id": 1, "pct": 20, "note": "vip"})
        assert result == {"note": "vip (-20%)", "new_total": 8.4}

        result = await _call(app, f"orders_proc_{name}", {"order_id": 2, "note": "std"})
        assert result == {"note": "std (-10%)", "new_total": 18}
        # Committed: a fresh connection sees both updates.
        assert _orders(suffix) == [(1, 8.4), (2, 18.0)]
    finally:
        app.close()


@pytest.mark.asyncio
async def test_schema_and_name_in_any_case_reach_the_same_routine(tmp_path, suffix):
    owner = _owner()
    name = f"ORDER_TOTAL_{suffix}"
    app = _app(tmp_path, [{"name": name, "schema": owner.lower(), "read_only": True}])
    try:
        tool = app._tools[f"orders_proc_{name}"][1]
        assert tool.metadata["db_procedure"] == f"{owner.lower()}.{name}"
        assert await _call(app, f"orders_proc_{name}", {"order_id": 1}) == [{name: 10.5}]
    finally:
        app.close()


@pytest.mark.asyncio
async def test_date_and_clob_out_values_are_read(tmp_path, suffix):
    name = f"order_summary_{suffix.lower()}"
    app = _app(tmp_path, [{"name": name, "read_only": True}])
    try:
        result = await _call(app, f"orders_proc_{name}", {"order_id": 2})
        assert result["created"].startswith("2026-12-21")
        assert result["body"].startswith("order 2: xxx") and len(result["body"]) == len("order 2: ") + 5000
    finally:
        app.close()


@pytest.mark.asyncio
async def test_a_read_only_procedure_cannot_write(tmp_path, suffix):
    name = f"sneaky_write_{suffix.lower()}"
    app = _app(tmp_path, [{"name": name, "read_only": True}], allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="ORA-01456"):
            await _call(app, f"orders_proc_{name}", {})
        assert len(_orders(suffix)) == 2
    finally:
        app.close()


@pytest.mark.asyncio
async def test_failed_call_leaves_the_connection_usable(tmp_path, suffix):
    name = f"apply_discount_{suffix.lower()}"
    app = _app(tmp_path, [{"name": name}])
    try:
        with pytest.raises(ValueError, match="ORA-20001: no order 99"):
            await _call(app, f"orders_proc_{name}", {"order_id": 99, "note": "x"})
        result = await _call(app, f"orders_proc_{name}", {"order_id": 1, "pct": 0, "note": "again"})
        assert result == {"note": "again (-0%)", "new_total": 10.5}
    finally:
        app.close()


def test_a_ref_cursor_procedure_is_refused_at_startup(tmp_path, suffix):
    with pytest.raises(Exception, match="REF CURSOR"):
        _app(tmp_path, [{"name": f"open_orders_{suffix.lower()}", "read_only": True}])


@pytest.mark.asyncio
async def test_unlisted_procedure_and_smuggled_arguments_are_rejected(tmp_path, suffix):
    name = f"apply_discount_{suffix.lower()}"
    app = _app(tmp_path, [{"name": name}])
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, f"orders_proc_sneaky_write_{suffix.lower()}", {})
        with pytest.raises(ValueError, match="Additional properties"):
            await _call(app, f"orders_proc_{name}", {"order_id": 1, "note": "x", "new_total": 0})
        assert _orders(suffix) == [(1, 10.5), (2, 20.0)]
    finally:
        app.close()
