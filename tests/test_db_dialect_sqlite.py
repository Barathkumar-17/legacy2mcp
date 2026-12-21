"""
SqliteDialect against real database files. SQLite needs no server and
its driver is in the standard library, so unlike test_db_dialects.py
these run the actual catalog queries offline instead of a fake cursor.
"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing

import pytest

from legacy2mcp import cli
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.db_adapter import DbAdapter
from legacy2mcp.adapters.db_dialects import ColumnInfo, SqliteDialect, build_dialect
from legacy2mcp.config import DbAdapterSettings, load_config
from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.storedproc import contract_from_stored_procedures


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status VARCHAR(20) NOT NULL DEFAULT 'open',
                total DECIMAL(10, 2) NOT NULL,
                note
            );
            CREATE TABLE sqlitedata (k TEXT);
            CREATE VIEW open_orders AS SELECT * FROM orders WHERE status = 'open';
            INSERT INTO orders (status, total) VALUES ('open', 10.5), ('closed', 20);
            """
        )
        conn.commit()
    return str(path)


def _statuses(db_path) -> list[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return [r[0] for r in conn.execute("SELECT status FROM orders ORDER BY id")]


def test_build_dialect_knows_sqlite_and_keeps_it_read_only_unless_told():
    assert isinstance(build_dialect("sqlite"), SqliteDialect)
    assert build_dialect("sqlite").allow_writes is False
    assert build_dialect("sqlite", allow_writes=True).allow_writes is True


def test_connect_opens_the_file_read_only_by_default(db_path):
    with closing(SqliteDialect().connect(db_path, 5)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM orders")

    assert _statuses(db_path) == ["open", "closed"]


def test_connect_opens_the_file_for_writing_when_writes_are_allowed(db_path):
    with closing(SqliteDialect(allow_writes=True).connect(db_path, 5)) as conn:
        conn.execute("DELETE FROM orders")
        conn.commit()

    assert _statuses(db_path) == []


@pytest.mark.parametrize("allow_writes", [False, True])
def test_connect_never_creates_a_missing_file(tmp_path, allow_writes):
    missing = tmp_path / "typo.db"

    with pytest.raises(sqlite3.OperationalError):
        SqliteDialect(allow_writes=allow_writes).connect(str(missing), 5)

    assert not missing.exists()


def test_connect_takes_a_path_with_uri_characters_in_it(tmp_path):
    path = tmp_path / "old app #2 100%.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (x)")

    dialect = SqliteDialect()
    with closing(dialect.connect(str(path), 5)) as conn:
        assert dialect.list_tables(conn, None) == ["t"]


def test_list_tables_is_the_base_tables_only(db_path):
    dialect = SqliteDialect()
    with closing(dialect.connect(db_path, 5)) as conn:
        # No view and no sqlite_sequence (AUTOINCREMENT makes one), but
        # "sqlitedata" stays: only the "sqlite_" prefix is SQLite's own.
        assert dialect.list_tables(conn, None) == ["orders", "sqlitedata"]
        assert dialect.list_tables(conn, "main") == ["orders", "sqlitedata"]
        with pytest.raises(sqlite3.OperationalError, match="sales"):
            dialect.list_tables(conn, "sales")


def test_introspect_columns_maps_the_catalog_to_column_info(db_path):
    dialect = SqliteDialect()
    with closing(dialect.connect(db_path, 5)) as conn:
        columns = dialect.introspect_columns(conn, "orders", None)

        assert columns == [
            ColumnInfo(name="id", sql_type="INTEGER", nullable=True, has_default=False),
            ColumnInfo(name="status", sql_type="VARCHAR", nullable=False, has_default=True),
            ColumnInfo(name="total", sql_type="DECIMAL", nullable=False, has_default=False),
            ColumnInfo(name="note", sql_type="", nullable=True, has_default=False),
        ]
        assert dialect.introspect_columns(conn, "orders", "main") == columns
        assert dialect.introspect_columns(conn, "no_such_table", None) == []
        with pytest.raises(sqlite3.OperationalError, match="sales"):
            dialect.introspect_columns(conn, "orders", "sales")


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="generated columns need SQLite 3.31")
def test_a_generated_column_is_listed_as_having_a_default(tmp_path):
    path = tmp_path / "generated.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE lines (qty INTEGER NOT NULL, doubled INTEGER NOT NULL AS (qty * 2))")

    dialect = SqliteDialect()
    with closing(dialect.connect(str(path), 5)) as conn:
        assert dialect.introspect_columns(conn, "lines", None) == [
            ColumnInfo(name="qty", sql_type="INTEGER", nullable=False, has_default=False),
            ColumnInfo(name="doubled", sql_type="INTEGER", nullable=False, has_default=True),
        ]


def test_awkward_identifiers_are_quoted_and_read_back_as_named(tmp_path):
    table, column = 'order "items"', "unit price"
    path = tmp_path / "odd.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            'CREATE TABLE "order ""items""" ("unit price" REAL); INSERT INTO "order ""items""" VALUES (9.5);'
        )
        conn.commit()

    dialect = SqliteDialect()
    with closing(dialect.connect(str(path), 5)) as conn:
        assert dialect.list_tables(conn, None) == [table]
        assert [c.name for c in dialect.introspect_columns(conn, table, None)] == [column]
        sql = f"SELECT {dialect.quote_ident(column)} FROM {dialect.qualify(table, 'main')}"
        assert dialect.execute_named(conn, sql, {}) == [{column: 9.5}]


def test_stored_procedure_introspection_says_sqlite_has_none(db_path):
    with pytest.raises(NotImplementedError, match="no stored procedures"):
        SqliteDialect().introspect_stored_procedures(None, None)
    with pytest.raises(ContractError, match="no stored procedures"):
        contract_from_stored_procedures("sqlite", db_path)


def test_execute_named_binds_named_placeholders(db_path):
    dialect = SqliteDialect()
    with closing(dialect.connect(db_path, 5)) as conn:
        rows = dialect.execute_named(
            conn, "SELECT id, status FROM orders WHERE status = :status", {"status": "open"}
        )

    assert rows == [{"id": 1, "status": "open"}]


def test_a_failed_write_does_not_leave_the_file_locked(db_path):
    dialect = SqliteDialect(allow_writes=True)
    with closing(dialect.connect(db_path, 5)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            dialect.execute_named(
                conn, "INSERT INTO orders (id, total) VALUES (:id, :total)", {"id": 1, "total": 1}
            )

        assert not conn.in_transaction
        # the application that owns the file can still write to it
        with closing(sqlite3.connect(db_path, timeout=0)) as other:
            other.execute("UPDATE orders SET note = 'still writable'")
            other.commit()


def test_sqlite3_is_imported_only_on_connect(monkeypatch, db_path):
    # A Python built without SQLite has no sqlite3 module; the dialect
    # must still load there and fail only when it is actually used.
    monkeypatch.setitem(sys.modules, "sqlite3", None)

    dialect = build_dialect("sqlite")
    with pytest.raises(ImportError):
        dialect.connect(db_path, 5)


def _adapter(monkeypatch, db_path, **config) -> DbAdapter:
    monkeypatch.setenv("LEGACY_DB_DSN", db_path)
    settings = DbAdapterSettings.model_validate({"dialect": "sqlite", "dsn_env": "LEGACY_DB_DSN", **config})
    return DbAdapter("db", settings)


@pytest.mark.asyncio
async def test_adapter_selects_through_the_sqlite_dialect(monkeypatch, db_path):
    table = {"name": "orders", "columns": ["id", "status", "total"], "filterable_columns": ["status"]}
    adapter = _adapter(monkeypatch, db_path, tables=[table])

    [tool] = adapter.discover_tools()
    assert tool.name == "db_select_orders"
    # VARCHAR(20) and DECIMAL(10, 2) reach the schema as their base types
    assert tool.input_schema["properties"]["status"] == {"type": "string"}
    assert tool.output_schema["items"]["properties"]["total"] == {"type": "number"}

    rows = await adapter.invoke("db_select_orders", {"status": "open"})
    assert rows == [{"id": 1, "status": "open", "total": 10.5}]
    adapter.close()


@pytest.mark.asyncio
async def test_adapter_inserts_only_with_allow_write_operations(monkeypatch, db_path):
    table = {"name": "orders", "operations": ["select", "insert"], "columns": ["status", "total"]}
    adapter = _adapter(monkeypatch, db_path, tables=[table], allow_write_operations=True)

    insert = next(t for t in adapter.discover_tools() if t.name == "db_insert_orders")
    assert insert.input_schema["required"] == ["total"]  # status has a default

    assert await adapter.invoke("db_insert_orders", {"total": 5}) == {"inserted": True}
    adapter.close()
    assert _statuses(db_path) == ["open", "closed", "open"]


@pytest.mark.asyncio
async def test_a_write_in_a_query_not_marked_write_is_refused_by_sqlite(monkeypatch, db_path):
    # Not marked `write: true`, so the adapter exposes it with writes off;
    # the read-only connection is what stops it.
    query = {"name": "close_all", "sql": "UPDATE orders SET status = 'closed'"}
    adapter = _adapter(monkeypatch, db_path, queries=[query])
    adapter.discover_tools()

    with pytest.raises(AdapterError, match="readonly"):
        await adapter.invoke("db_query_close_all", {})

    adapter.close()
    assert _statuses(db_path) == ["open", "closed"]


def test_procedures_are_rejected_for_sqlite():
    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate(
            {"dialect": "sqlite", "dsn_env": "LEGACY_DB_DSN", "procedures": [{"name": "close_order"}]}
        )


def test_init_db_dialect_sqlite_writes_a_select_only_config(tmp_path, monkeypatch, db_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setenv("LEGACY_DB_DSN", db_path)
    out_path = tmp_path / "config.yaml"
    monkeypatch.setattr(
        sys,
        "argv",
        ["legacy2mcp", "init", "--db-dialect", "sqlite", "--db-dsn-env", "LEGACY_DB_DSN",
         "--db-tables", "orders", "--scan-only", "--no-html-report", "--out", str(out_path)],
    )

    cli.main()

    text = out_path.read_text(encoding="utf-8")
    # the path to the file is never written, only the variable that holds it
    assert db_path not in text
    config = load_config(str(out_path)).adapters[0].config
    assert config["dialect"] == "sqlite"
    assert config["dsn_env"] == "LEGACY_DB_DSN"
    assert config["allow_write_operations"] is False
    assert config["tables"] == [
        {"name": "orders", "operations": ["select"], "columns": ["id", "status", "total", "note"]}
    ]
