"""
Unit tests for how each dialect translates our dialect-neutral `:name`
SQL placeholders into whatever its real driver accepts. These don't
need a live database or even the driver package installed -- they
exercise execute_named() against a tiny fake DB-API connection/cursor
that just records what it was called with.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.db_dialects import (
    AccessDialect,
    Db2Dialect,
    FirebirdDialect,
    InformixDialect,
    MySqlDialect,
    OpenEdgeDialect,
    OracleDialect,
    PostgresDialect,
    SqlAnywhereDialect,
    SqlServerDialect,
    SybaseAseDialect,
    TeradataDialect,
    _access_connection_string,
    build_dialect,
)


class FakeProcCursor:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeProcConnection:
    def __init__(self, rows):
        self.cur = FakeProcCursor(rows)

    def cursor(self):
        return self.cur


class FakeCursor:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.description = [("id",), ("status",)]

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return [(1, "open")]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self):
        self.cur = FakeCursor()
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True


def test_postgres_translates_named_to_pyformat_dict():
    conn = FakeConnection()
    rows = PostgresDialect().execute_named(conn, "SELECT id, status FROM orders WHERE status = :status", {"status": "open"})

    sql, params = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = %(status)s"
    assert params == {"status": "open"}
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_oracle_passes_named_placeholders_through_unchanged():
    conn = FakeConnection()
    OracleDialect().execute_named(conn, "SELECT id, status FROM orders WHERE status = :status", {"status": "open"})

    sql, params = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = :status"
    assert params == {"status": "open"}


def test_sqlserver_translates_named_to_ordered_positional():
    conn = FakeConnection()
    SqlServerDialect().execute_named(
        conn,
        "SELECT id, status FROM orders WHERE status = :status AND id = :id",
        {"status": "open", "id": 1},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = ? AND id = ?"
    assert values == ["open", 1]


def test_access_registered_and_named_parameters_preserve_repetitions():
    assert isinstance(build_dialect("access"), AccessDialect)
    conn = FakeConnection()
    rows = AccessDialect().execute_named(
        conn, "SELECT * FROM [orders] WHERE [status]=:status OR [previous]=:status", {"status": "open"}
    )
    assert conn.cur.calls[0] == (
        "SELECT * FROM [orders] WHERE [status]=? OR [previous]=?", ["open", "open"]
    )
    assert rows == [{"id": 1, "status": "open"}]


def test_access_imports_pyodbc_lazily_and_sets_readonly_and_timeout(monkeypatch):
    calls = []
    imports = []
    fake_driver = SimpleNamespace(SQL_ATTR_ACCESS_MODE=101, SQL_MODE_READ_ONLY=1,
                                  connect=lambda dsn, **kwargs: calls.append((dsn, kwargs)) or "conn")
    original_import = __import__

    def tracked_import(name, *args, **kwargs):
        if name == "pyodbc":
            imports.append(name)
            return fake_driver
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", tracked_import)
    dialect = build_dialect("access")
    assert imports == []
    assert dialect.connect("DSN=legacy;PWD=secret;READONLY=FALSE", 4.8) == "conn"
    assert imports == ["pyodbc"]
    dsn, kwargs = calls[0]
    assert dsn == "DSN=legacy;PWD=secret;READONLY=TRUE"
    assert kwargs == {"timeout": 4, "attrs_before": {101: 1}}


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("DSN:archive}", "DSN={archive}}};READONLY=TRUE"),
        ("DSN:{archive", "DSN={{archive};READONLY=TRUE"),
        ("DSN:archive;backup", "DSN={archive;backup};READONLY=TRUE"),
        (
            "DSN:READONLY=FALSE;PWD=secret",
            "DSN={READONLY=FALSE;PWD=secret};READONLY=TRUE",
        ),
    ],
)
def test_access_forced_dsn_is_literal_and_readonly(dsn, expected):
    assert _access_connection_string(dsn, read_only=True) == expected


def test_access_forced_dsn_rejects_empty_value():
    with pytest.raises(ValueError, match="forced Access DSN name.*must not be empty"):
        _access_connection_string("DSN:", read_only=True)


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("ACCESS_DSN", "DSN=ACCESS_DSN;READONLY=TRUE"),
        ("legacy=production", "DSN={legacy=production};READONLY=TRUE"),
        ("legacy;production", "DSN={legacy;production};READONLY=TRUE"),
        ("DSN:DSN=legacy", "DSN={DSN=legacy};READONLY=TRUE"),
        (
            "DRIVER={Microsoft Access; ACE};DBQ={C:\\data\\x}}y.accdb};pWd=secret;readonly=FALSE",
            "DRIVER={Microsoft Access; ACE};DBQ={C:\\data\\x}}y.accdb};pWd=secret;READONLY=TRUE",
        ),
        (
            "DSN=legacy;PWD={a;b}}c};ReadOnly=0",
            "DSN=legacy;PWD={a;b}}c};READONLY=TRUE",
        ),
    ],
)
def test_access_readonly_connection_string_parsing(monkeypatch, dsn, expected):
    calls = []
    fake_driver = SimpleNamespace(
        SQL_ATTR_ACCESS_MODE=101,
        SQL_MODE_READ_ONLY=1,
        connect=lambda value, **kwargs: calls.append((value, kwargs)),
    )
    original_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "pyodbc":
            return fake_driver
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    AccessDialect().connect(dsn, 5)
    assert calls[0][0] == expected
    assert calls[0][1]["attrs_before"] == {101: 1}


@pytest.mark.parametrize("dsn", ["DSN={broken", "DSN=broken}", "DSN={closed}}"])
def test_access_rejects_malformed_connection_braces(monkeypatch, dsn):
    fake_driver = SimpleNamespace(SQL_ATTR_ACCESS_MODE=101, SQL_MODE_READ_ONLY=1)
    monkeypatch.setitem(sys.modules, "pyodbc", fake_driver)
    with pytest.raises(ValueError, match="Malformed ODBC connection string"):
        AccessDialect().connect(dsn, 5)


def test_access_write_opt_in_does_not_set_readonly(monkeypatch):
    calls = []
    fake_driver = SimpleNamespace(connect=lambda dsn, **kwargs: calls.append((dsn, kwargs)))

    original_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "pyodbc":
            return fake_driver
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    AccessDialect(allow_writes=True).connect("DSN=legacy;ReadOnly=TRUE", 15)
    assert calls == [("DSN=legacy;ReadOnly=TRUE", {"timeout": 15})]


@pytest.mark.parametrize("identifier", ["", "bad\nname", "bad\x00name", "bad\x7fname", "bad[name", "bad]name"])
def test_access_rejects_invalid_identifiers(identifier):
    with pytest.raises(ValueError, match="Invalid Microsoft Access identifier"):
        AccessDialect().quote_ident(identifier)


def test_access_quotes_valid_identifiers_with_spaces():
    assert AccessDialect().quote_ident("Order Details") == "[Order Details]"


class FakeAccessCatalogCursor:
    def __init__(self, tables=None, columns=None, primary_keys=None):
        self.table_rows = tables or []
        self.column_rows = columns or []
        self.primary_key_rows = primary_keys or []
        self.calls = []

    def tables(self, **kwargs):
        self.calls.append(("tables", kwargs))
        return FakeProcCursor(self.table_rows)

    def columns(self, **kwargs):
        self.calls.append(("columns", kwargs))
        return FakeProcCursor(self.column_rows)

    def primaryKeys(self, **kwargs):
        self.calls.append(("primaryKeys", kwargs))
        return FakeProcCursor(self.primary_key_rows)


class FakeAccessConnection:
    def __init__(self, cursor):
        self.cur = cursor

    def cursor(self):
        return self.cur


def test_access_tables_uses_odbc_catalog_and_filters_non_user_objects():
    cursor = FakeAccessCatalogCursor(tables=[
        SimpleNamespace(table_name="Orders", table_type="TABLE"),
        SimpleNamespace(table_name="OrdersView", table_type="VIEW"),
        SimpleNamespace(table_name="MSysObjects", table_type="TABLE"),
        SimpleNamespace(table_name="USysSettings", table_type="TABLE"),
    ])
    assert AccessDialect().list_tables(FakeAccessConnection(cursor), None) == ["Orders"]
    assert cursor.calls == [("tables", {"tableType": "TABLE"})]
    assert AccessDialect().list_tables(FakeAccessConnection(FakeAccessCatalogCursor()), None) == []


def test_access_builds_without_pyodbc_and_imports_it_only_when_connecting(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyodbc", None)
    assert isinstance(build_dialect("access"), AccessDialect)
    with pytest.raises(ImportError):
        build_dialect("access").connect("DSN=legacy", 5)


def test_access_columns_map_metadata_order_nullability_defaults_and_composite_pk():
    cursor = FakeAccessCatalogCursor(
        columns=[
            SimpleNamespace(column_name="second", type_name="INTEGER", nullable=0,
                            column_def=None, ordinal_position=2),
            SimpleNamespace(column_name="first", type_name="TEXT", nullable=2,
                            column_def="'x'", ordinal_position=1),
        ],
        primary_keys=[SimpleNamespace(column_name="first"), SimpleNamespace(column_name="second")],
    )
    columns = AccessDialect().introspect_columns(FakeAccessConnection(cursor), "Items", None)
    assert cursor.calls == [("columns", {"table": "Items"}), ("primaryKeys", {"table": "Items"})]
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("first", "TEXT", True, True, True),
        ("second", "INTEGER", False, False, True),
    ]


def test_access_missing_and_unknown_column_metadata_is_conservative():
    cursor = FakeAccessCatalogCursor(
        columns=[
            SimpleNamespace(column_name="unknowns", type_name=None, nullable=2,
                            ordinal_position=1),
            SimpleNamespace(column_name="missing", ordinal_position=None),
            SimpleNamespace(column_name="known_no_default", type_name="TEXT", nullable=0,
                            column_def=None, ordinal_position=3),
        ],
    )
    columns = AccessDialect().introspect_columns(FakeAccessConnection(cursor), "Items", None)
    assert [(c.name, c.sql_type, c.nullable, c.has_default) for c in columns] == [
        ("unknowns", "UNKNOWN", True, True),
        ("missing", "UNKNOWN", True, True),
        ("known_no_default", "TEXT", False, False),
    ]


def test_access_schema_procedures_and_identifier_rules():
    dialect = AccessDialect()
    assert dialect.quote_ident("Order Details") == "[Order Details]"
    with pytest.raises(ValueError):
        dialect.quote_ident("bad]name")
    with pytest.raises(AdapterError, match="does not support database schemas"):
        dialect.qualify("Items", "dbo")
    with pytest.raises(AdapterError, match="does not support database schemas"):
        dialect.list_tables(FakeAccessConnection(FakeAccessCatalogCursor()), "dbo")
    with pytest.raises(NotImplementedError, match="saved queries are not stored procedures"):
        dialect.introspect_stored_procedures(None, None)


def test_access_config_accepts_tables_but_rejects_procedures():
    from legacy2mcp.config import DbAdapterSettings

    settings = DbAdapterSettings.model_validate({"dialect": "access", "dsn_env": "ACCESS_DB_DSN",
        "tables": [{"name": "Items", "operations": ["select"], "columns": ["ID"]}]})
    assert settings.dialect == "access"
    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate({"dialect": "access", "dsn_env": "ACCESS_DB_DSN",
            "procedures": [{"name": "SavedThing"}]})


def test_db2_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    rows = Db2Dialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR previous_status = :status AND id = :id",
        {"status": "open", "id": 7},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR previous_status = ? AND id = ?"
    assert values == ["open", "open", 7]
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_db2_quotes_and_qualifies_identifiers():
    dialect = Db2Dialect()
    assert dialect.quote_ident('order "items"') == '"order ""items"""'
    assert dialect.qualify("orders", "SALES") == '"SALES"."orders"'


def test_postgres_groups_procedure_rows_by_routine_name():
    rows = [
        ("update_order_status", "PROCEDURE", "order_id", "integer", "IN"),
        ("update_order_status", "PROCEDURE", "new_status", "character varying", "IN"),
        ("get_order_total", "FUNCTION", "order_id", "integer", "IN"),
    ]
    conn = FakeProcConnection(rows)
    procs = PostgresDialect().introspect_stored_procedures(conn, "public")

    sql, params = conn.cur.calls[0]
    assert "information_schema.routines" in sql
    assert params == {"schema": "public"}

    by_name = {p.name: p for p in procs}
    assert by_name["update_order_status"].kind == "procedure"
    assert [p.name for p in by_name["update_order_status"].params] == ["order_id", "new_status"]
    assert by_name["get_order_total"].kind == "function"


def test_sqlserver_groups_procedure_rows_and_defaults_schema_to_dbo():
    rows = [("do_thing", "PROCEDURE", "x", "int", "IN")]
    conn = FakeProcConnection(rows)
    procs = SqlServerDialect().introspect_stored_procedures(conn, None)

    sql, params = conn.cur.calls[0]
    assert params == ("dbo",)
    assert procs[0].name == "do_thing"
    assert procs[0].params[0].mode == "IN"


def test_db2_groups_procedure_rows_and_defaults_to_current_schema():
    rows = [
        ("APPLY_DISCOUNT", "PROCEDURE", "P_ORDER_ID", "INTEGER", "IN"),
        ("APPLY_DISCOUNT", "PROCEDURE", "P_NEW_TOTAL", "DECIMAL", "OUT"),
        ("PING", "PROCEDURE", None, None, None),
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in Db2Dialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "syscat.routines" in sql and "syscat.routineparms" in sql
    assert "CURRENT SCHEMA" in sql
    assert params == (None,)
    assert [(p.name, p.mode) for p in procs["APPLY_DISCOUNT"].params] == [
        ("P_ORDER_ID", "IN"),
        ("P_NEW_TOTAL", "OUT"),
    ]
    assert procs["PING"].params == []


def test_oracle_requires_an_owner():
    conn = FakeProcConnection([])
    with pytest.raises(ValueError):
        OracleDialect().introspect_stored_procedures(conn, None)


def test_oracle_groups_procedure_rows_by_object_name():
    rows = [
        ("UPDATE_ORDER_STATUS", "PROCEDURE", "ORDER_ID", "NUMBER", "IN"),
        ("UPDATE_ORDER_STATUS", "PROCEDURE", "NEW_STATUS", "VARCHAR2", "IN"),
    ]
    conn = FakeProcConnection(rows)
    procs = OracleDialect().introspect_stored_procedures(conn, "myschema")

    sql, params = conn.cur.calls[0]
    assert params == {"owner": "MYSCHEMA"}
    assert procs[0].name == "UPDATE_ORDER_STATUS"
    assert len(procs[0].params) == 2


def test_postgres_lists_base_tables_of_public_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert PostgresDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "information_schema.tables" in sql and "table_type = 'BASE TABLE'" in sql
    assert params == {"schema": "public"}
    PostgresDialect().list_tables(conn, "sales")
    assert conn.cur.calls[1][1] == {"schema": "sales"}


def test_sqlserver_lists_base_tables_of_dbo_by_default():
    conn = FakeProcConnection([("Customers",)])

    assert SqlServerDialect().list_tables(conn, None) == ["Customers"]
    sql, params = conn.cur.calls[0]
    assert "table_type = 'BASE TABLE'" in sql
    assert params == ("dbo",)


def test_db2_lists_luw_base_tables_and_uses_current_schema_by_default():
    conn = FakeProcConnection([("CUSTOMERS",), ("ORDERS",)])

    assert Db2Dialect().list_tables(conn, None) == ["CUSTOMERS", "ORDERS"]
    sql, params = conn.cur.calls[0]
    assert "syscat.tables" in sql and "type = 'T'" in sql
    assert "CURRENT SCHEMA" in sql
    assert params == (None,)

    Db2Dialect().list_tables(conn, "SALES")
    assert conn.cur.calls[1][1] == ("SALES",)


def test_db2_maps_luw_catalog_rows_to_column_info():
    rows = [
        ("ID", "BIGINT", "N", None, "Y", "", 1),
        ("STATUS", "VARCHAR", "N", "'open'", "N", "", 0),
        ("NOTE", "CLOB", "Y", None, "N", "", 0),
        ("TOTAL", "DECIMAL", "N", None, "N", "A", 0),
    ]
    conn = FakeProcConnection(rows)

    columns = Db2Dialect().introspect_columns(conn, "ORDERS", "SALES")

    sql, params = conn.cur.calls[0]
    assert "syscat.columns" in sql and "syscat.keycoluse" in sql and "syscat.tabconst" in sql
    assert params == ("SALES", "ORDERS")
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("ID", "BIGINT", False, True, True),
        ("STATUS", "VARCHAR", False, True, False),
        ("NOTE", "CLOB", True, False, False),
        ("TOTAL", "DECIMAL", False, True, False),
    ]


def test_oracle_lists_its_own_tables_or_another_owners():
    conn = FakeProcConnection([("CUSTOMERS",)])

    assert OracleDialect().list_tables(conn, None) == ["CUSTOMERS"]
    assert "FROM user_tables" in conn.cur.calls[0][0]
    OracleDialect().list_tables(conn, "sales")
    sql, params = conn.cur.calls[1]
    assert "FROM all_tables WHERE owner = :owner" in sql
    assert params == {"owner": "SALES"}


def test_oracle_column_lookup_does_not_bind_a_reserved_word():
    # A real Oracle refuses `:table` (ORA-01745) before the lookup even runs.
    conn = FakeProcConnection([])

    OracleDialect().introspect_columns(conn, "orders", "sales")
    OracleDialect().introspect_columns(conn, "orders", None)

    (sql, params), (own_sql, own_params) = conn.cur.calls
    assert ":table" not in sql and "FROM all_tab_columns" in sql
    assert params == {"tname": "ORDERS", "owner": "SALES"}
    assert ":table" not in own_sql and "FROM user_tab_columns" in own_sql
    assert own_params == {"tname": "ORDERS"}


def test_oracle_qualify_uppercases_table_and_schema():
    # The lookups above upper-case both names; the statement must not then
    # quote the config's own spelling, which is a different Oracle object.
    assert OracleDialect().qualify("orders", "sales") == '"SALES"."ORDERS"'
    assert OracleDialect().qualify("orders", None) == '"ORDERS"'


def test_postgres_doubles_a_literal_percent_in_named_sql():
    conn = FakeConnection()
    PostgresDialect().execute_named(conn, "SELECT id FROM orders WHERE note LIKE 'rush%' AND status = :status", {"status": "open"})

    sql, params = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE note LIKE 'rush%%' AND status = %(status)s"
    assert params == {"status": "open"}


def test_mysql_translates_named_to_pyformat_and_keeps_a_literal_percent():
    conn = FakeConnection()
    rows = MySqlDialect().execute_named(
        conn, "SELECT id, status FROM orders WHERE status = :status AND note LIKE 'rush%'", {"status": "open"}
    )

    sql, params = conn.cur.calls[0]
    # PyMySQL fills placeholders in with `%`, which turns `%%` back into `%`
    assert sql == "SELECT id, status FROM orders WHERE status = %(status)s AND note LIKE 'rush%%'"
    assert params == {"status": "open"}
    assert rows == [{"id": 1, "status": "open"}]


def test_mysql_quotes_identifiers_with_backticks():
    dialect = MySqlDialect()
    assert dialect.quote_ident("order `items`") == "`order ``items```"
    assert dialect.qualify("orders", "sales") == "`sales`.`orders`"
    assert dialect.qualify("orders", None) == "`orders`"


def test_mysql_lists_base_tables_of_the_dsn_database_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert MySqlDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "information_schema.tables" in sql and "COALESCE(%(schema)s, DATABASE())" in sql
    assert "'BASE TABLE', 'SYSTEM VERSIONED'" in sql
    assert params == {"schema": None}
    MySqlDialect().list_tables(conn, "sales")
    assert conn.cur.calls[1][1] == {"schema": "sales"}


def test_mysql_maps_mysql_and_mariadb_catalog_rows_to_column_info():
    rows = [
        ("id", "int", "NO", None, "auto_increment"),
        ("status", "varchar", "NO", "open", ""),  # MySQL: string default unquoted
        ("kind", "varchar", "NO", "'retail'", ""),  # MariaDB: quoted
        ("total", "decimal", "NO", None, ""),
        ("note", "text", "YES", None, ""),  # MySQL: no default
        ("memo", "text", "YES", "NULL", ""),  # MariaDB: no default
        ("doubled", "decimal", "NO", None, "VIRTUAL GENERATED"),
        ("kept", "decimal", "YES", "NULL", "STORED GENERATED"),
        ("created", "datetime", "YES", "CURRENT_TIMESTAMP", "DEFAULT_GENERATED"),
    ]
    conn = FakeProcConnection(rows)

    columns = MySqlDialect().introspect_columns(conn, "orders", None)

    sql, params = conn.cur.calls[0]
    assert "information_schema.columns" in sql
    assert params == {"schema": None, "table": "orders"}
    assert [(c.name, c.sql_type, c.nullable, c.has_default) for c in columns] == [
        ("id", "int", False, True),
        ("status", "varchar", False, True),
        ("kind", "varchar", False, True),
        ("total", "decimal", False, False),
        ("note", "text", True, False),
        ("memo", "text", True, False),
        ("doubled", "decimal", False, True),
        ("kept", "decimal", True, True),
        ("created", "datetime", True, True),
    ]


def test_mysql_groups_procedure_rows_and_skips_a_functions_return_value():
    rows = [
        ("apply_discount", "PROCEDURE", "p_order_id", "int", "IN"),
        ("apply_discount", "PROCEDURE", "p_new_total", "decimal", "OUT"),
        ("order_total", "FUNCTION", None, "decimal", None),  # the return value
        ("order_total", "FUNCTION", "p_order_id", "int", "IN"),
        ("ping", "PROCEDURE", None, None, None),  # no parameters at all
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in MySqlDialect().introspect_stored_procedures(conn, "sales")}

    sql, params = conn.cur.calls[0]
    assert "information_schema.routines" in sql and "information_schema.parameters" in sql
    assert params == {"schema": "sales"}
    assert procs["apply_discount"].kind == "procedure"
    assert [(p.name, p.mode) for p in procs["apply_discount"].params] == [("p_order_id", "IN"), ("p_new_total", "OUT")]
    assert procs["order_total"].kind == "function"
    assert [p.name for p in procs["order_total"].params] == ["p_order_id"]
    assert procs["ping"].params == []


class FakePyMySQL:
    def __init__(self):
        self.calls: list[dict] = []

    def connect(self, **kwargs):
        self.calls.append(kwargs)
        return object()


@pytest.fixture()
def fake_pymysql(monkeypatch):
    module = FakePyMySQL()
    monkeypatch.setitem(sys.modules, "pymysql", module)
    return module


def test_mysql_connect_reads_the_dsn_url_and_opens_a_read_only_session(fake_pymysql):
    MySqlDialect().connect("mysql://app%40corp:p%40ss%2Fw%3Ard@db.internal:3307/legacy%20db", 7.5)

    assert fake_pymysql.calls == [
        {
            "host": "db.internal",
            "port": 3307,
            "user": "app@corp",
            "password": "p@ss/w:rd",
            "database": "legacy db",
            "init_command": "SET SESSION TRANSACTION READ ONLY",
            "autocommit": True,
            "connect_timeout": 7.5,
        }
    ]


def test_mysql_connect_leaves_the_session_writable_only_when_writes_are_allowed(fake_pymysql):
    build_dialect("mysql", allow_writes=True).connect("mariadb://app@db/legacy", 5)

    [kwargs] = fake_pymysql.calls
    assert "init_command" not in kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["password"]) == ("db", 3306, "")


def test_mysql_connect_passes_tls_options_and_checks_the_certificate_against_ssl_ca(fake_pymysql):
    dialect = MySqlDialect()
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_cert=/c.pem&ssl_key=/k.pem", 5)
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_verify_identity=true", 5)
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_verify_identity=false", 5)

    with_ca, with_identity, opted_out = fake_pymysql.calls
    assert (with_ca["ssl_ca"], with_ca["ssl_cert"], with_ca["ssl_key"]) == ("/etc/ca.pem", "/c.pem", "/k.pem")
    # PyMySQL only encrypts with ssl_ca unless told to verify as well
    assert with_ca["ssl_verify_cert"] is True
    assert with_ca["ssl_verify_identity"] is True
    assert with_identity["ssl_verify_identity"] is True
    assert opted_out["ssl_verify_identity"] is False
    assert opted_out["ssl_verify_cert"] is True


@pytest.mark.parametrize(
    "dsn, message",
    [
        ("postgresql://app:s3cret@db/legacy", "mysql://"),
        ("app:s3cret@db/legacy", "mysql://"),
        ("mysql://app:s3cret@db:port/legacy", "port"),
        ("mysql://app:s3cret@db/legacy?ssl=true", "Unknown option 'ssl'"),
        ("mysql://app:s3cret@db/legacy?ssl_verify_identity=yes", "true or false"),
        ("mysql://app:s3cret@db/legacy?ssl_verify_identity=true", "needs ssl_ca"),
        ("mysql://app:s3cret@db/legacy?ssl_cert=/c.pem&ssl_key=/k.pem", "needs ssl_ca"),
    ],
)
def test_mysql_rejects_a_bad_dsn_without_quoting_it(fake_pymysql, dsn, message):
    with pytest.raises(ValueError, match=message) as excinfo:
        MySqlDialect().connect(dsn, 5)

    assert "s3cret" not in str(excinfo.value)
    assert fake_pymysql.calls == []


def test_mysql_imports_pymysql_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)

    dialect = build_dialect("mysql")
    assert isinstance(dialect, MySqlDialect)
    with pytest.raises(ImportError):
        dialect.connect("mysql://app:pw@db/legacy", 5)


def test_db2_connect_uses_the_login_timeout_and_keeps_the_dsn_opaque(monkeypatch):
    calls = []

    def connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "ibm_db", SimpleNamespace(SQL_ATTR_LOGIN_TIMEOUT=42))
    monkeypatch.setitem(sys.modules, "ibm_db_dbi", SimpleNamespace(connect=connect))

    dsn = "DATABASE=LEGACY;HOSTNAME=db.internal;UID=app;PWD=s3cret"
    Db2Dialect().connect(dsn, 7.9)

    assert calls == [(dsn, {"conn_options": {42: 7}})]


def test_db2_driver_is_imported_only_when_connect_is_called(monkeypatch):
    monkeypatch.setitem(sys.modules, "ibm_db", None)
    monkeypatch.setitem(sys.modules, "ibm_db_dbi", None)

    dialect = build_dialect("db2")
    assert isinstance(dialect, Db2Dialect)
    with pytest.raises(ImportError):
        dialect.connect("DATABASE=LEGACY", 5)


@pytest.mark.parametrize("dialect", ["mysql", "firebird"])
def test_procedures_are_rejected_until_calling_them_is_implemented(dialect):
    from legacy2mcp.config import DbAdapterSettings

    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate(
            {"dialect": dialect, "dsn_env": "LEGACY_DB_DSN", "procedures": [{"name": "close_order"}]}
        )


def test_firebird_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    rows = FirebirdDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR old_status = :status AND id = :id",
        {"status": "open", "id": 7},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR old_status = ? AND id = ?"
    assert values == ["open", "open", 7]
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_openedge_translates_named_to_ordered_positional():
    conn = FakeConnection()
    rows = OpenEdgeDialect().execute_named(
        conn,
        "SELECT CustNum, Name FROM PUB.Customer WHERE Country = :country AND CustNum = :id",
        {"country": "US", "id": 1},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT CustNum, Name FROM PUB.Customer WHERE Country = ? AND CustNum = ?"
    assert values == ["US", 1]
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_firebird_quotes_and_qualifies_identifiers():
    dialect = FirebirdDialect()
    assert dialect.quote_ident('order "items"') == '"order ""items"""'
    assert dialect.qualify("orders", "LEGACY") == '"LEGACY"."orders"'


def test_firebird_groups_procedure_rows_and_parameter_directions():
    rows = [
        ("APPLY_DISCOUNT", "PROCEDURE", "P_ORDER_ID", "BIGINT", "IN"),
        ("APPLY_DISCOUNT", "PROCEDURE", "P_NEW_TOTAL", "DECIMAL", "OUT"),
        ("PING", "PROCEDURE", None, None, None),
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in FirebirdDialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "rdb$procedures" in sql and "rdb$procedure_parameters" in sql
    assert params == ()
    assert [(p.name, p.mode) for p in procs["APPLY_DISCOUNT"].params] == [
        ("P_ORDER_ID", "IN"),
        ("P_NEW_TOTAL", "OUT"),
    ]
    assert procs["PING"].params == []


def test_firebird_lists_user_base_tables_only():
    conn = FakeProcConnection([("CUSTOMERS",), ("ORDERS",)])

    assert FirebirdDialect().list_tables(conn, None) == ["CUSTOMERS", "ORDERS"]
    sql, params = conn.cur.calls[0]
    assert "rdb$relations" in sql
    assert "rdb$system_flag" in sql and "rdb$view_source IS NULL" in sql
    assert params == ()


def test_firebird_maps_catalog_rows_to_column_info():
    rows = [
        ("ID", "BIGINT", 0, 1, 1),
        ("STATUS", "VARCHAR", 0, 1, 0),
        ("NOTE", "BLOB", 1, 0, 0),
    ]
    conn = FakeProcConnection(rows)

    columns = FirebirdDialect().introspect_columns(conn, "ORDERS", None)

    sql, params = conn.cur.calls[0]
    assert "rdb$relation_fields" in sql
    assert "rdb$relation_constraints" in sql and "rdb$index_segments" in sql
    assert params == ("ORDERS",)
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("ID", "BIGINT", False, True, True),
        ("STATUS", "VARCHAR", False, True, False),
        ("NOTE", "BLOB", True, False, False),
    ]


def test_firebird_connect_keeps_the_dsn_opaque(monkeypatch):
    calls = []

    def connect(dsn):
        calls.append(dsn)
        return object()

    driver = SimpleNamespace(connect=connect)
    monkeypatch.setitem(sys.modules, "firebird", SimpleNamespace(driver=driver))
    monkeypatch.setitem(sys.modules, "firebird.driver", driver)

    dsn = "inet://app:s3cret@db.internal:3050/legacy"
    FirebirdDialect().connect(dsn, 7)

    assert calls == [dsn]


def test_firebird_driver_is_imported_only_when_connect_is_called(monkeypatch):
    monkeypatch.setitem(sys.modules, "firebird", None)
    monkeypatch.setitem(sys.modules, "firebird.driver", None)

    dialect = build_dialect("firebird")
    assert isinstance(dialect, FirebirdDialect)
    with pytest.raises(ImportError):
        dialect.connect("inet://db/legacy", 5)


class FakeSqlAnyDb:
    def __init__(self):
        self.calls: list[dict[str, str]] = []

    def connect(self, **kwargs):
        self.calls.append(kwargs)
        return object()


def test_sqlanywhere_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    SqlAnywhereDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR previous_status = :status",
        {"status": "open"},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR previous_status = ?"
    assert values == ["open", "open"]
    assert conn.committed


def test_sqlanywhere_lists_base_tables_for_current_user_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert SqlAnywhereDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "SYS.SYSTAB" in sql and "table_type = 1" in sql
    assert "SYS.SYSUSER" in sql and "CURRENT USER" in sql
    assert params == (None,)


def test_sqlanywhere_maps_columns_defaults_identity_computed_and_primary_keys():
    rows = [
        ("id", "unsigned integer", "N", None, "R", 42, 1),
        ("status", "varchar(30)", "N", "'open'", "R", None, 0),
        ("display_total", "numeric(12,2)", "Y", None, "C", None, 0),
        ("note", "long varchar", "Y", None, "R", None, 0),
    ]
    conn = FakeProcConnection(rows)

    columns = SqlAnywhereDialect().introspect_columns(conn, "orders", "app")

    sql, params = conn.cur.calls[0]
    assert "SYS.SYSTABCOL" in sql and "SYS.SYSIDXCOL" in sql
    assert "index_category = 1" in sql
    assert params == ("app", "orders")
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("id", "unsigned integer", False, True, True),
        ("status", "varchar(30)", False, True, False),
        ("display_total", "numeric(12,2)", True, True, False),
        ("note", "long varchar", True, False, False),
    ]


def test_sqlanywhere_groups_procedures_and_skips_catalog_only_parameter_rows():
    rows = [
        ("apply_discount", "PROCEDURE", "order_id", "integer", "IN"),
        ("apply_discount", "PROCEDURE", "new_total", "numeric(12,2)", "OUT"),
        ("order_total", "FUNCTION", "order_id", "integer", "IN"),
        ("ping", "PROCEDURE", None, None, "IN"),
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in SqlAnywhereDialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "SYS.SYSPROCEDURE" in sql and "SYS.SYSPROCPARM" in sql
    assert "a.parm_type = 0" in sql and "r.parm_type = 4" in sql
    assert params == (None,)
    assert procs["apply_discount"].kind == "procedure"
    assert [(p.name, p.mode) for p in procs["apply_discount"].params] == [
        ("order_id", "IN"),
        ("new_total", "OUT"),
    ]
    assert procs["order_total"].kind == "function"
    assert procs["ping"].params == []


def test_sqlanywhere_connect_parses_connection_params_and_adds_timeout(monkeypatch):
    module = FakeSqlAnyDb()
    monkeypatch.setitem(sys.modules, "sqlanydb", module)

    SqlAnywhereDialect().connect(
        "UID=app;PWD={semi;colon};Host=db.internal:2638;DBN=legacy",
        7.5,
    )

    assert module.calls == [
        {
            "UID": "app",
            "PWD": "{semi;colon}",
            "Host": "db.internal:2638",
            "DBN": "legacy",
            "Connection timeout": "7",
        }
    ]


def test_sqlanywhere_connect_accepts_a_configured_data_source_name(monkeypatch):
    module = FakeSqlAnyDb()
    monkeypatch.setitem(sys.modules, "sqlanydb", module)

    SqlAnywhereDialect().connect("Legacy Orders", 5)

    assert module.calls == [{"DSN": "Legacy Orders", "Connection timeout": "5"}]


def test_sqlanywhere_imports_driver_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlanydb", None)

    dialect = build_dialect("sqlanywhere")
    assert isinstance(dialect, SqlAnywhereDialect)
    with pytest.raises(ImportError):
        dialect.connect("Legacy Orders", 5)


def test_openedge_quotes_and_qualifies_identifiers():
    dialect = OpenEdgeDialect()
    assert dialect.quote_ident('cust"name') == '"cust""name"'
    assert dialect.qualify("Customer", "PUB") == '"PUB"."Customer"'
    assert dialect.qualify("Customer", None) == '"Customer"'


def test_openedge_lists_base_tables_of_pub_by_default():
    conn = FakeProcConnection([("Customer",), ("Order",)])

    assert OpenEdgeDialect().list_tables(conn, None) == ["Customer", "Order"]
    sql, params = conn.cur.calls[0]
    assert "SYSPROGRESS.SYSTABLES" in sql and "TBLTYPE = 'T'" in sql
    assert params == ("PUB",)

    OpenEdgeDialect().list_tables(conn, "INV")
    assert conn.cur.calls[1][1] == ("INV",)


def test_openedge_maps_syscolumns_rows_to_column_info():
    rows = [
        ("CustNum", "INTEGER", "N", None),
        ("Name", "VARCHAR", "Y", "'Anon'"),
        ("Active", "LOGICAL", "N", "1"),
    ]
    conn = FakeProcConnection(rows)

    columns = OpenEdgeDialect().introspect_columns(conn, "Customer", None)

    sql, params = conn.cur.calls[0]
    assert "SYSPROGRESS.SYSCOLUMNS" in sql
    assert params == ("Customer", "PUB")
    assert [(c.name, c.sql_type, c.nullable, c.has_default) for c in columns] == [
        ("CustNum", "INTEGER", False, False),
        ("Name", "VARCHAR", True, True),
        ("Active", "LOGICAL", False, True),
    ]


def test_openedge_stored_procedures_report_not_supported():
    with pytest.raises(NotImplementedError, match="not supported"):
        OpenEdgeDialect().introspect_stored_procedures(FakeProcConnection([]), "PUB")


def test_openedge_imports_pyodbc_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyodbc", None)

    dialect = build_dialect("openedge")
    assert isinstance(dialect, OpenEdgeDialect)
    with pytest.raises(ImportError):
        dialect.connect("DSN=sports2000", 5)


def test_openedge_config_accepts_tables_and_rejects_procedures():
    from legacy2mcp.config import DbAdapterSettings

    settings = DbAdapterSettings.model_validate({"dialect": "openedge", "dsn_env": "OPENEDGE_DSN"})
    assert settings.dialect == "openedge"

    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate(
            {"dialect": "openedge", "dsn_env": "OPENEDGE_DSN", "procedures": [{"name": "run_batch"}]}
        )


class FakeQueuedProcCursor(FakeProcCursor):
    def __init__(self, results):
        super().__init__(None)
        self._results = list(results)

    def fetchall(self):
        return self._results.pop(0)


def _sybase_conn(results):
    conn = FakeProcConnection([])
    conn.cur = FakeQueuedProcCursor(results)
    return conn


def test_sybase_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    rows = SybaseAseDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR old_status = :status AND id = :id",
        {"status": "open", "id": 7},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR old_status = ? AND id = ?"
    assert values == ["open", "open", 7]
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_sybase_quotes_and_qualifies_identifiers():
    dialect = SybaseAseDialect()
    assert dialect.quote_ident('order "items"') == '[order "items"]'
    assert dialect.quote_ident("odd]name") == "[odd]]name]"
    assert dialect.qualify("ORDERS", "SALES") == "[SALES].[ORDERS]"
    assert dialect.qualify("ORDERS", None) == "[ORDERS]"


def test_sybase_lists_base_tables_for_current_user_by_default():
    conn = FakeProcConnection([("CUSTOMERS",), ("ORDERS",)])

    assert SybaseAseDialect().list_tables(conn, None) == ["CUSTOMERS", "ORDERS"]
    sql, params = conn.cur.calls[0]
    assert "sysobjects" in sql and "o.type = 'U'" in sql
    assert "sysusers" in sql and "user_name()" in sql
    assert params == (None,)

    SybaseAseDialect().list_tables(conn, "SALES")
    assert conn.cur.calls[1][1] == ("SALES",)


def test_sybase_introspect_columns_maps_metadata_and_composite_primary_key():
    columns_rows = [
        ("ID", "int", 0, 0),
        ("REGION", "char", 8, None),
        ("TOTAL", "numeric", 0, 42),
        ("SEQ", "bigint", 136, 0),
    ]
    conn = _sybase_conn(
        [
            columns_rows,
            [(1, 2, 5)],
            [("ID",)],
            [("REGION",)],
        ]
    )

    columns = SybaseAseDialect().introspect_columns(conn, "ORDERS", None)

    calls = conn.cur.calls
    assert "syscolumns" in calls[0][0] and "systypes" in calls[0][0]
    assert calls[0][1] == ("ORDERS", None)
    assert "sysindexes" in calls[1][0] and "(i.status & 2048) <> 0" in calls[1][0]
    assert calls[1][1] == ("ORDERS", None)
    assert "index_col" in calls[2][0] and calls[2][1] == ("ORDERS", 1, 1, 5)
    assert calls[3][1] == ("ORDERS", 1, 2, 5)
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("ID", "int", False, False, True),
        ("REGION", "char", True, False, True),
        ("TOTAL", "numeric", False, True, False),
        ("SEQ", "bigint", True, True, False),
    ]


def test_sybase_introspect_columns_handles_a_table_without_primary_key():
    conn = _sybase_conn([[("NAME", "varchar", 0, 0)], []])

    columns = SybaseAseDialect().introspect_columns(conn, "ORDERS", "SALES")

    assert len(conn.cur.calls) == 2
    assert conn.cur.calls[0][1] == ("ORDERS", "SALES")
    assert [(c.name, c.primary_key) for c in columns] == [("NAME", False)]


def test_sybase_groups_procedure_rows_and_marks_output_parameters_inout():
    rows = [
        ("APPLY_DISCOUNT", "PROCEDURE", "order_id", "int", "IN"),
        ("APPLY_DISCOUNT", "PROCEDURE", "new_total", "numeric", "INOUT"),
        ("PING", "PROCEDURE", None, None, "IN"),
    ]
    conn = _sybase_conn([rows])

    procs = {p.name: p for p in SybaseAseDialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "sysobjects" in sql and "o.type = 'P'" in sql
    assert "syscolumns" in sql and "c.number = 1" in sql
    assert "status2 = 2" in sql
    assert params == (None,)
    assert procs["APPLY_DISCOUNT"].kind == "procedure"
    assert [(p.name, p.sql_type, p.mode) for p in procs["APPLY_DISCOUNT"].params] == [
        ("order_id", "int", "IN"),
        ("new_total", "numeric", "INOUT"),
    ]
    assert procs["PING"].params == []


def test_sybase_connect_passes_an_opaque_dsn_and_timeout(monkeypatch):
    calls = []
    fake_driver = SimpleNamespace(
        connect=lambda dsn, **kwargs: calls.append((dsn, kwargs)) or "conn"
    )
    monkeypatch.setitem(sys.modules, "pyodbc", fake_driver)

    dsn = "Driver={Adaptive Server Enterprise};Server=db.internal;Port=5000;Database=legacy;UID=app;PWD=s3cret"
    assert SybaseAseDialect().connect(dsn, 7.9) == "conn"
    assert calls == [(dsn, {"timeout": 7})]


def test_sybase_imports_pyodbc_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyodbc", None)

    dialect = build_dialect("sybase")
    assert isinstance(dialect, SybaseAseDialect)
    with pytest.raises(ImportError):
        dialect.connect("Driver={Adaptive Server Enterprise}", 5)


def test_sybase_config_accepts_tables_and_rejects_procedures():
    from legacy2mcp.config import DbAdapterSettings

    settings = DbAdapterSettings.model_validate({"dialect": "sybase", "dsn_env": "SYBASE_DSN"})
    assert settings.dialect == "sybase"

    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate(
            {"dialect": "sybase", "dsn_env": "SYBASE_DSN", "procedures": [{"name": "close_order"}]}
        )


def _informix_conn(results):
    conn = FakeProcConnection([])
    conn.cur = FakeQueuedProcCursor(results)
    return conn


def test_informix_translates_repeated_named_params_and_leaves_commit_to_autocommit():
    conn = FakeConnection()
    rows = InformixDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR old_status = :status AND id = :id",
        {"status": "open", "id": 7},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR old_status = ? AND id = ?"
    assert values == ["open", "open", 7]
    assert rows == [{"id": 1, "status": "open"}]
    assert not conn.committed


def test_informix_quotes_and_qualifies_identifiers():
    dialect = InformixDialect()
    assert dialect.quote_ident("order items") == '"order items"'
    assert dialect.quote_ident('odd"name') == '"odd""name"'
    assert dialect.qualify("orders", "informix") == '"informix"."orders"'
    assert dialect.qualify("orders", None) == '"orders"'


def test_informix_lists_user_tables_of_the_connecting_user_by_default():
    conn = FakeProcConnection([("customer",), ("orders",)])

    assert InformixDialect().list_tables(conn, None) == ["customer", "orders"]
    sql, params = conn.cur.calls[0]
    assert "FROM systables" in sql
    assert "t.tabid >= 100" in sql and "t.tabtype = 'T'" in sql
    assert "TRIM(t.owner) = USER" in sql
    assert params == ()

    InformixDialect().list_tables(conn, "informix")
    sql, params = conn.cur.calls[1]
    assert "TRIM(t.owner) = ?" in sql and "USER" not in sql
    assert params == ("informix",)


def test_informix_decodes_coltype_nulls_defaults_and_composite_descending_key():
    columns_rows = [
        (1, "order_num", 6 + 256, None),  # SERIAL NOT NULL
        (2, "region", 0 + 256, None),  # CHAR NOT NULL
        (3, "total", 5, None),  # DECIMAL
        (4, "placed", 7, None),  # DATE
        (5, "notes", 40, "lvarchar"),  # opaque type, named in sysxtdtypes
        (6, "shipped", 45, None),  # BOOLEAN
        (7, "big_id", 53 + 256, None),  # BIGSERIAL NOT NULL
        (8, "status", 13, None),  # VARCHAR
        (9, "weird", 99, None),  # a code we don't know
    ]
    conn = _informix_conn(
        [
            columns_rows,
            [(8,)],  # sysdefaults: status has a default
            [(1, -2) + (0,) * 14],  # primary key on order_num, region DESC
        ]
    )

    columns = InformixDialect().introspect_columns(conn, "orders", "informix")

    calls = conn.cur.calls
    assert "syscolumns" in calls[0][0] and "sysxtdtypes" in calls[0][0]
    assert "TRIM(t.owner) = ?" in calls[0][0]
    assert calls[0][1] == ("orders", "informix")
    assert "sysdefaults" in calls[1][0] and calls[1][1] == ("orders", "informix")
    assert "sysconstraints" in calls[2][0] and "sysindexes" in calls[2][0]
    assert "k.constrtype = 'P'" in calls[2][0] and "i.part16" in calls[2][0]
    assert calls[2][1] == ("orders", "informix")
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("order_num", "SERIAL", False, True, True),
        ("region", "CHAR", False, False, True),
        ("total", "DECIMAL", True, False, False),
        ("placed", "DATE", True, False, False),
        ("notes", "LVARCHAR", True, False, False),
        ("shipped", "BOOLEAN", True, False, False),
        ("big_id", "BIGSERIAL", False, True, False),
        ("status", "VARCHAR", True, True, False),
        ("weird", "99", True, False, False),
    ]


def test_informix_columns_of_a_missing_table_stop_after_one_query():
    conn = _informix_conn([[]])

    assert InformixDialect().introspect_columns(conn, "nope", None) == []
    assert len(conn.cur.calls) == 1
    assert "TRIM(t.owner) = USER" in conn.cur.calls[0][0]
    assert conn.cur.calls[0][1] == ("nope",)


def test_informix_stored_procedures_report_not_supported():
    with pytest.raises(NotImplementedError, match="Informix"):
        InformixDialect().introspect_stored_procedures(FakeProcConnection([]), None)


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        (
            "Driver={IBM INFORMIX ODBC DRIVER};Host=db.internal;Server=ol_informix;Database=stores;UID=app;PWD=s3cret",
            "Driver={IBM INFORMIX ODBC DRIVER};Host=db.internal;Server=ol_informix;Database=stores;UID=app;PWD=s3cret;DELIMIDENT=y",
        ),
        ("Driver={IBM INFORMIX ODBC DRIVER};DELIMIDENT=n;Database=stores", "Driver={IBM INFORMIX ODBC DRIVER};Database=stores;DELIMIDENT=y"),
        ("stores_dsn", "DSN=stores_dsn;DELIMIDENT=y"),
    ],
)
def test_informix_connect_turns_on_delimident_and_autocommit(monkeypatch, dsn, expected):
    calls = []
    fake_driver = SimpleNamespace(connect=lambda dsn, **kwargs: calls.append((dsn, kwargs)) or "conn")
    monkeypatch.setitem(sys.modules, "pyodbc", fake_driver)

    assert InformixDialect().connect(dsn, 7.9) == "conn"
    assert calls == [(expected, {"timeout": 7, "autocommit": True})]


def test_informix_imports_pyodbc_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyodbc", None)

    dialect = build_dialect("informix")
    assert isinstance(dialect, InformixDialect)
    with pytest.raises(ImportError):
        dialect.connect("stores_dsn", 5)


def test_informix_config_accepts_tables_and_rejects_procedures():
    from legacy2mcp.config import DbAdapterSettings

    settings = DbAdapterSettings.model_validate({"dialect": "informix", "dsn_env": "INFORMIX_DSN"})
    assert settings.dialect == "informix"

    with pytest.raises(ValueError, match="only supported for dialects 'postgres', 'mssql' and 'oracle'"):
        DbAdapterSettings.model_validate(
            {"dialect": "informix", "dsn_env": "INFORMIX_DSN", "procedures": [{"name": "close_order"}]}
        )


def test_informix_type_names_map_to_json_schema_types():
    from legacy2mcp.schema.sql_to_jsonschema import sql_type_to_jsonschema

    assert sql_type_to_jsonschema("SERIAL") == {"type": "integer"}
    assert sql_type_to_jsonschema("BIGSERIAL") == {"type": "integer"}
    assert sql_type_to_jsonschema("SMALLFLOAT") == {"type": "number"}
    assert sql_type_to_jsonschema("LVARCHAR") == {"type": "string"}


def test_teradata_is_a_registered_dialect_the_config_accepts():
    from legacy2mcp.config import DbAdapterSettings

    assert isinstance(build_dialect("teradata"), TeradataDialect)
    settings = DbAdapterSettings.model_validate({"dialect": "teradata", "dsn_env": "LEGACY_DB_DSN"})
    assert settings.dialect == "teradata"


def test_teradata_quotes_and_qualifies_identifiers():
    dialect = TeradataDialect()
    assert dialect.quote_ident('order "items"') == '"order ""items"""'
    assert dialect.qualify("ORDERS", "SALES") == '"SALES"."ORDERS"'
    assert dialect.qualify("ORDERS", None) == '"ORDERS"'


def test_teradata_lists_base_tables_and_uses_the_default_database_by_default():
    conn = FakeProcConnection([("CUSTOMERS",), ("ORDERS",)])

    assert TeradataDialect().list_tables(conn, None) == ["CUSTOMERS", "ORDERS"]
    sql, params = conn.cur.calls[0]
    assert "DBC.TablesVX" in sql and "TableKind IN ('T', 'O')" in sql  # 'O': NoPI tables
    assert "TRIM(TableName)" in sql
    assert "COALESCE(CAST(? AS VARCHAR(128)), DATABASE)" in sql
    assert params == (None,)

    TeradataDialect().list_tables(conn, "SALES")
    assert conn.cur.calls[1][1] == ("SALES",)


def test_teradata_maps_catalog_rows_to_column_info():
    rows = [
        ("ID", "I8", "N", None, "GA", 1),
        ("STATUS", "CV", "N", "'open'", None, 0),
        ("QTY", "I", "Y", None, None, 0),
        ("TOTAL", "D", "N", None, None, 0),
        ("CREATED", "TS", "Y", None, None, 0),
        ("RATE", "N", "Y", None, None, 0),
        ("SHIPPED_AT", "SZ", "Y", None, None, 0),
        ("CUTOFF", "TZ", "Y", None, None, 0),
        ("PAYLOAD", "JN", "Y", None, None, 0),
    ]
    conn = FakeProcConnection(rows)

    columns = TeradataDialect().introspect_columns(conn, "ORDERS", "SALES")

    sql, params = conn.cur.calls[0]
    assert "DBC.ColumnsVX" in sql and "DBC.IndicesVX" in sql
    assert "ORDER BY c.ColumnId" in sql
    assert params == ("P", "Q", "SALES", "ORDERS")
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("ID", "BIGINT", False, True, True),
        ("STATUS", "VARCHAR", False, True, False),
        ("QTY", "INTEGER", True, False, False),
        ("TOTAL", "DECIMAL", False, False, False),
        ("CREATED", "TIMESTAMP", True, False, False),
        ("RATE", "NUMBER", True, False, False),
        ("SHIPPED_AT", "TIMESTAMP WITH TIME ZONE", True, False, False),
        ("CUTOFF", "TIME WITH TIME ZONE", True, False, False),
        ("PAYLOAD", "JN", True, False, False),
    ]


def test_teradata_maps_a_padded_type_code_and_a_view_columns_null_type():
    # ColumnType is CHAR(2), so INTEGER can arrive as "I ". A view's columns
    # have a NULL ColumnType, which must become "" (an open string schema)
    # rather than None, which sql_type_to_jsonschema can't take.
    from legacy2mcp.schema.sql_to_jsonschema import sql_type_to_jsonschema

    conn = FakeProcConnection(
        [("QTY", "I ", "Y", None, None, 0), ("V_NOTE", None, "Y", None, None, 0)]
    )

    qty, note = TeradataDialect().introspect_columns(conn, "V_ORDERS", "SALES")

    assert qty.sql_type == "INTEGER"
    assert note.sql_type == ""
    assert sql_type_to_jsonschema(note.sql_type) == {"type": "string"}


def test_teradata_trims_padded_type_codes_and_names_in_the_catalog_query():
    # ColumnType is CHAR(2), so the catalog holds "I " for INTEGER. The query
    # trims it before the code is looked up.
    conn = FakeProcConnection([])

    TeradataDialect().introspect_columns(conn, "ORDERS", None)

    sql, params = conn.cur.calls[0]
    assert "TRIM(c.ColumnType)" in sql and "TRIM(c.ColumnName)" in sql
    assert params == ("P", "Q", None, "ORDERS")


def test_teradata_primary_key_comes_from_either_primary_index_type():
    # 'P' is the nonpartitioned primary index and 'Q' the partitioned one
    # (PPI): both mark key columns, so partitioned tables still get them.
    conn = FakeProcConnection([])

    TeradataDialect().introspect_columns(conn, "ORDERS", "SALES")

    sql, params = conn.cur.calls[0]
    assert "i.IndexType IN (?, ?)" in sql
    assert params[:2] == TeradataDialect.primary_key_index_types == ("P", "Q")


def test_teradata_marks_a_partitioned_tables_primary_index_columns_as_key():
    # On a PPI table the catalog query matches IndexType 'Q', so its primary
    # index columns come back flagged and map to primary_key=True.
    conn = FakeProcConnection(
        [("SALE_ID", "I8", "N", None, None, 1), ("SALE_DATE", "DA", "N", None, None, 0)]
    )

    sale_id, sale_date = TeradataDialect().introspect_columns(conn, "DAILY_SALES", "SALES")

    assert "Q" in conn.cur.calls[0][1]
    assert sale_id.primary_key is True
    assert sale_date.primary_key is False


def test_teradata_groups_procedure_rows_and_defaults_to_the_current_database():
    rows = [
        ("APPLY_DISCOUNT", "PROCEDURE", "P_ORDER_ID", "I", "IN"),
        ("APPLY_DISCOUNT", "PROCEDURE", "P_NEW_TOTAL", "D", "OUT"),
        ("APPLY_DISCOUNT", "PROCEDURE", "P_NOTE", "CV", "INOUT"),
        ("PING", "PROCEDURE", None, None, None),
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in TeradataDialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "DBC.TablesVX" in sql and "DBC.ColumnsVX" in sql
    assert "TableKind IN ('P', 'E')" in sql and "SPParameterType" in sql  # 'E': external
    assert "COALESCE(CAST(? AS VARCHAR(128)), DATABASE)" in sql
    assert params == (None,)
    assert all(p.kind == "procedure" for p in procs.values())
    assert [(p.name, p.sql_type, p.mode) for p in procs["APPLY_DISCOUNT"].params] == [
        ("P_ORDER_ID", "INTEGER", "IN"),
        ("P_NEW_TOTAL", "DECIMAL", "OUT"),
        ("P_NOTE", "VARCHAR", "INOUT"),
    ]
    assert procs["PING"].params == []


def test_teradata_procedure_query_binds_the_database_and_trims_padded_names():
    conn = FakeProcConnection([("PING", "PROCEDURE", "P_X", "JN", "IN")])

    procs = TeradataDialect().introspect_stored_procedures(conn, "SALES")

    sql, params = conn.cur.calls[0]
    assert params == ("SALES",)
    assert "TRIM(t.TableName)" in sql and "TRIM(c.ColumnName)" in sql
    assert "TRIM(c.ColumnType)" in sql
    assert "ORDER BY t.TableName, c.ColumnId" in sql
    assert procs[0].params[0].sql_type == "JN"


def test_teradata_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    rows = TeradataDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR previous_status = :status AND id = :id",
        {"status": "open", "id": 7},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR previous_status = ? AND id = ?"
    assert values == ["open", "open", 7]
    assert rows == [{"id": 1, "status": "open"}]


def test_teradata_execute_named_leaves_committing_to_auto_commit():
    # teradatasql runs with auto-commit on, and its docs say not to call
    # commit() then.
    conn = FakeConnection()

    TeradataDialect().execute_named(conn, "SELECT id FROM orders WHERE id = :id", {"id": 7})

    assert not conn.committed


def test_teradata_execute_named_returns_no_rows_for_a_statement_without_a_result_set():
    conn = FakeConnection()
    conn.cur.description = None

    rows = TeradataDialect().execute_named(
        conn, "INSERT INTO orders (id, status) VALUES (:id, :status)", {"id": 7, "status": "open"}
    )

    assert rows == []
    assert conn.cur.calls[0] == ("INSERT INTO orders (id, status) VALUES (?, ?)", [7, "open"])


@pytest.mark.parametrize(("timeout", "expected"), [(7.9, "7"), (0.2, "1")])
def test_teradata_connect_passes_the_logon_timeout_and_keeps_the_dsn_opaque(
    monkeypatch, timeout, expected
):
    calls = []

    def connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "teradatasql", SimpleNamespace(connect=connect))

    dsn = '{"host": "td.internal", "user": "app", "password": "s3cret"}'
    TeradataDialect().connect(dsn, timeout)

    assert calls == [(dsn, {"logon_timeout": expected})]


def test_teradata_driver_is_imported_only_when_connect_is_called(monkeypatch):
    monkeypatch.setitem(sys.modules, "teradatasql", None)

    dialect = build_dialect("teradata")
    assert isinstance(dialect, TeradataDialect)
    with pytest.raises(ImportError):
        dialect.connect('{"host": "td.internal"}', 5)


_SELECT = 'SELECT "id" FROM "orders" WHERE "status" = :status'


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("postgres", _SELECT + " LIMIT 5"),
        ("mysql", _SELECT + " LIMIT 5"),
        ("sqlite", _SELECT + " LIMIT 5"),
        ("db2", _SELECT + " FETCH FIRST 5 ROWS ONLY"),
        ("mssql", 'SELECT TOP (5) "id" FROM "orders" WHERE "status" = :status'),
        ("access", 'SELECT TOP 5 "id" FROM "orders" WHERE "status" = :status'),
        ("teradata", 'SELECT TOP 5 "id" FROM "orders" WHERE "status" = :status'),
        ("sqlanywhere", 'SELECT TOP 5 "id" FROM "orders" WHERE "status" = :status'),
        ("firebird", 'SELECT FIRST 5 "id" FROM "orders" WHERE "status" = :status'),
        ("openedge", 'SELECT TOP 5 "id" FROM "orders" WHERE "status" = :status'),
        ("sybase", 'SELECT TOP 5 "id" FROM "orders" WHERE "status" = :status'),
        ("informix", 'SELECT FIRST 5 "id" FROM "orders" WHERE "status" = :status'),
    ],
)
def test_limit_select_writes_the_row_limit_in_each_dialects_syntax(dialect, expected):
    assert build_dialect(dialect).limit_select(_SELECT, 5) == expected


def test_limit_select_default_leaves_the_sql_unchanged():
    assert build_dialect("oracle").limit_select(_SELECT, 5) == _SELECT


@pytest.mark.parametrize("dialect", ["postgres", "mssql", "db2", "firebird"])
@pytest.mark.parametrize("row_limit", [0, -1, True, 2.0, "5", "5; DROP TABLE orders"])
def test_limit_select_refuses_anything_but_a_positive_int(dialect, row_limit):
    with pytest.raises(ValueError, match="Row limit"):
        build_dialect(dialect).limit_select(_SELECT, row_limit)


@pytest.mark.parametrize("dialect", ["postgres", "mssql"])
@pytest.mark.parametrize(
    "sql", ["WITH x AS (SELECT 1) SELECT * FROM x", "select \"id\" FROM \"orders\"", "  SELECT \"id\" FROM \"orders\""]
)
def test_limit_select_refuses_a_statement_that_is_not_a_plain_select(dialect, sql):
    with pytest.raises(ValueError, match="SELECT"):
        build_dialect(dialect).limit_select(sql, 5)


@pytest.mark.parametrize("dialect", ["mssql", "access", "teradata", "sqlanywhere", "firebird", "openedge", "sybase", "informix"])
@pytest.mark.parametrize("sql", ['SELECT DISTINCT "id" FROM "orders"', 'SELECT ALL "id" FROM "orders"'])
def test_prefix_limits_refuse_distinct_and_all_rather_than_guess_the_order(dialect, sql):
    with pytest.raises(ValueError, match="DISTINCT"):
        build_dialect(dialect).limit_select(sql, 5)


@pytest.mark.parametrize("dialect", ["postgres", "db2"])
def test_suffix_limits_go_after_an_order_by(dialect):
    sql = 'SELECT "id" FROM "orders" ORDER BY "id"'
    assert build_dialect(dialect).limit_select(sql, 5).startswith(sql + " ")


def test_sqlserver_sends_the_limit_in_the_sql_and_still_binds_the_filters():
    conn = FakeConnection()
    dialect = SqlServerDialect()
    dialect.execute_named(conn, dialect.limit_select(_SELECT, 5), {"status": "open"})
    sql, params = conn.cur.calls[0]
    assert sql == 'SELECT TOP (5) "id" FROM "orders" WHERE "status" = ?'
    assert list(params) == ["open"]
