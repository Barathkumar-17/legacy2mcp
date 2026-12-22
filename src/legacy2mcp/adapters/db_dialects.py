"""
Per-database dialect plumbing for the DB adapter.

Three things differ across Postgres / SQL Server / Oracle / SQLite /
MySQL and are isolated here so db_adapter.py stays dialect-agnostic:
  1. Connecting (driver-specific; imported lazily so installing
     legacy2mcp doesn't require any of the DB-API drivers).
  2. Introspecting a schema's tables and a table's columns (different
     system catalogs).
  3. Executing SQL written with our own dialect-neutral `:name`
     placeholder convention and a dict of params -- each dialect
     translates that to whatever its driver actually accepts
     (psycopg and PyMySQL: %(name)s with a dict; oracledb and sqlite3:
     :name with a dict natively; pyodbc: positional `?` with an ordered
     list, since ODBC has no named-parameter support).

db_adapter.py builds all SQL (SELECT/INSERT for allowlisted tables,
plus the config-supplied named queries) using only `:name` tokens, so
query construction never depends on which dialect is in play -- only
`execute_named()` does.

Calling an allowlisted stored procedure is the one exception: the call
syntax and the handling of OUT/INOUT parameters differ too much across
drivers to share one statement shape, so each dialect builds its own
call in `call_procedure()`. Postgres, SQL Server and Oracle implement it so far.
"""

from __future__ import annotations

import re
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError

_PARAM_TOKEN = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


def _split_odbc_connection_string(value: str) -> list[str]:
    """Split ODBC attributes, honoring escaped braces and rejecting malformed input."""
    parts: list[str] = []
    start = 0
    in_braces = False
    index = 0
    while index < len(value):
        char = value[index]
        if char == "{" and not in_braces:
            in_braces = True
        elif char == "}" and in_braces and index + 1 < len(value) and value[index + 1] == "}":
            index += 1
        elif char == "}" and in_braces:
            in_braces = False
        elif char == "}":
            raise ValueError("Malformed ODBC connection string: unmatched closing brace.")
        elif char == ";" and not in_braces:
            if value[start:index].strip():
                parts.append(value[start:index])
            start = index + 1
        index += 1
    if in_braces:
        raise ValueError("Malformed ODBC connection string: unmatched opening brace.")
    if value[start:].strip():
        parts.append(value[start:])
    return parts


_ODBC_CONNECTION_KEYS = {
    "dsn", "driver", "filedsn", "dbq", "database", "uid", "user", "pwd", "password",
    "readonly", "systemdb", "defaultdir", "collatingsequence", "exclusive", "extendedproperties",
}


def _access_connection_string(dsn: str, read_only: bool) -> str:
    """Classify explicit ODBC attributes by key; otherwise quote the whole value as a DSN.

    A bare DSN may contain `=` or `;`. `DSN:<name>` forces DSN interpretation
    when its name begins with a key such as `DSN=` and would otherwise be
    indistinguishable from an ODBC attribute.
    """
    force_dsn = dsn.startswith("DSN:")
    if force_dsn:
        raw_dsn = dsn[4:]
        if not raw_dsn:
            raise ValueError("A forced Access DSN name after 'DSN:' must not be empty.")
        encoded = "{" + raw_dsn.replace("}", "}}") + "}"
        parts = [f"DSN={encoded}"]
        if read_only:
            parts.append("READONLY=TRUE")
        return ";".join(parts)

    raw_dsn = dsn
    parts = _split_odbc_connection_string(raw_dsn)
    is_connection_string = any(
        "=" in part and part.partition("=")[0].strip().casefold() in _ODBC_CONNECTION_KEYS
        for part in parts
    )
    if not is_connection_string:
        if any("=" in part for part in parts) or ";" in raw_dsn or "{" in raw_dsn or "}" in raw_dsn:
            encoded = "{" + raw_dsn.replace("}", "}}") + "}"
        else:
            encoded = raw_dsn
        parts = [f"DSN={encoded}"]
    if read_only:
        parts = [part for part in parts if part.partition("=")[0].strip().casefold() != "readonly"]
        parts.append("READONLY=TRUE")
    return ";".join(parts)


_FIREBIRD_SQL_TYPE = (
    "CASE "
    "WHEN t.rdb$type_name IN ('SHORT', 'LONG', 'INT64', 'INT128') "
    "  AND f.rdb$field_sub_type = 1 THEN 'NUMERIC' "
    "WHEN t.rdb$type_name IN ('SHORT', 'LONG', 'INT64', 'INT128') "
    "  AND f.rdb$field_sub_type = 2 THEN 'DECIMAL' "
    "WHEN t.rdb$type_name = 'SHORT' THEN 'SMALLINT' "
    "WHEN t.rdb$type_name = 'LONG' THEN 'INTEGER' "
    "WHEN t.rdb$type_name IN ('QUAD', 'INT64') THEN 'BIGINT' "
    "WHEN t.rdb$type_name = 'VARYING' THEN 'VARCHAR' "
    "WHEN t.rdb$type_name = 'TEXT' THEN 'CHAR' "
    "WHEN t.rdb$type_name IN ('DOUBLE', 'D_FLOAT') THEN 'DOUBLE PRECISION' "
    "WHEN t.rdb$type_name = 'SQL_DATE' THEN 'DATE' "
    "WHEN t.rdb$type_name = 'SQL_TIME' THEN 'TIME' "
    "ELSE TRIM(t.rdb$type_name) END"
)


@dataclass
class ColumnInfo:
    name: str
    sql_type: str
    nullable: bool
    has_default: bool
    primary_key: bool = False


@dataclass
class ProcedureParamInfo:
    name: str
    sql_type: str
    mode: str  # "IN" / "OUT" / "INOUT", or "" if the catalog didn't say
    has_default: bool = False  # only set by describe_procedure(); a defaulted IN can be left out
    # The full type to declare a variable of, length and precision included
    # (`nvarchar(50)`, `decimal(10, 2)`). Only SQL Server sets it: its OUTPUT
    # parameters are read back through a declared variable.
    declared_type: str = ""

    @property
    def is_out(self) -> bool:
        return self.mode.upper() == "OUT"

    @property
    def returns_value(self) -> bool:
        """OUT and INOUT parameters both come back in the call's result."""
        return self.mode.upper() in ("OUT", "INOUT")


@dataclass
class ProcedureInfo:
    name: str
    kind: str  # "procedure" | "function"
    params: list[ProcedureParamInfo]
    # A function that returns one value rather than a table (SQL Server's
    # scalar functions); it's selected as a single column named after it.
    scalar: bool = False
    # The catalog type of that single value. Only Oracle sets it: a
    # function's return value is read back through a typed bind variable.
    return_type: str = ""


class ProcedureLookupError(Exception):
    """An allowlisted procedure can't be called as configured: it isn't in
    the catalog, it's overloaded, or it has an unnamed parameter."""


def _checked_row_limit(row_limit: int) -> int:
    """The row limit is written into the SQL text, not bound, so it must be
    a real positive int (bool is an int subclass and is refused too)."""
    if isinstance(row_limit, bool) or not isinstance(row_limit, int) or row_limit < 1:
        raise ValueError(f"Row limit must be a positive integer, got {row_limit!r}.")
    return row_limit


def _select_with_prefix(sql: str, template: str, row_limit: int) -> str:
    """``SELECT <template> ...`` with ``{n}`` in `template` replaced by the
    limit: TOP n (Access, Teradata, SQL Anywhere, OpenEdge), TOP (n)
    (SQL Server) or FIRST n (Firebird). The adapter never writes DISTINCT
    or ALL, and the limit goes before them on some databases and after
    them on others, so a statement that has one is refused rather than
    guessed at."""
    if not sql.startswith("SELECT "):
        raise ValueError("Expected a statement starting with 'SELECT '.")
    rest = sql[len("SELECT ") :]
    if rest.upper().startswith(("DISTINCT ", "ALL ")):
        raise ValueError("A SELECT DISTINCT or SELECT ALL statement can't take a prefix row limit.")
    return f"SELECT {template.format(n=_checked_row_limit(row_limit))} {rest}"


def _select_with_suffix(sql: str, clause: str, row_limit: int) -> str:
    """``SELECT ... <clause>`` with ``{n}`` in `clause` replaced by the limit."""
    if not sql.startswith("SELECT "):
        raise ValueError("Expected a statement starting with 'SELECT '.")
    return f"{sql} {clause.format(n=_checked_row_limit(row_limit))}"


class DbDialect(ABC):
    """One implementation per supported database. Pure SQL-string helpers
    (quote_ident, qualify) live here too since quoting rules are
    dialect-specific; building SELECT/INSERT statements from them stays
    in db_adapter.py so the allowlist/schema logic has one home."""

    name: str = "base"
    # The schema a procedure is looked up and called in when config doesn't
    # name one. Only set on the dialects that can call procedures.
    default_schema: str | None = None

    def __init__(self, allow_writes: bool = False):
        # The adapter's allow_write_operations, for a dialect that can open
        # its database read-only (SQLite's file, MySQL's session). The other
        # dialects have no such switch at connect time and don't read it.
        self.allow_writes = allow_writes

    @abstractmethod
    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        """Open a DB-API connection. Raises on failure."""
        raise NotImplementedError

    @abstractmethod
    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        """The base tables (no views) of `db_schema`, or of the dialect's
        default schema when it is None, sorted by name. A catalog read for
        `legacy2mcp init --db-dialect`; nothing is selected from a table."""
        raise NotImplementedError

    @abstractmethod
    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        raise NotImplementedError

    @abstractmethod
    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        """Live catalog read for `legacy2mcp discover`'s stored-procedure
        import, capturing what's there for a human to review in the
        generated contract. Calling one goes through describe_procedure()
        and call_procedure() instead, for procedures listed under a db
        adapter's `procedures:`."""
        raise NotImplementedError

    @abstractmethod
    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Execute `sql` (written with :name placeholders) bound to `params`
        and return the result rows as plain dicts. For statements with no
        result set (INSERT), returns []."""
        raise NotImplementedError

    def describe_procedure(self, conn: Any, name: str, db_schema: str | None) -> ProcedureInfo:
        """Catalog entry for exactly one allowlisted procedure or function,
        with each parameter's mode and whether it has a default. Raises
        ProcedureLookupError when there's no single, fully named match.
        Not abstract: only Postgres, SQL Server and Oracle implement stored-procedure
        calling so far, and config validation stops a `procedures:` list on
        any other dialect before this is reached."""
        raise NotImplementedError(f"Stored-procedure calling is not implemented for the '{self.name}' dialect yet.")

    def call_procedure(
        self,
        conn: Any,
        proc: ProcedureInfo,
        db_schema: str | None,
        arguments: dict[str, Any],
        read_only: bool,
    ) -> list[dict[str, Any]]:
        """Call `proc` (as returned by describe_procedure) with `arguments`,
        keyed by parameter name, every value bound and never put in the SQL
        text. Returns the result rows as plain dicts: for a procedure, at
        most one row holding its OUT/INOUT values; for a function, its
        result set. `read_only` asks the database itself to refuse writes."""
        raise NotImplementedError(f"Stored-procedure calling is not implemented for the '{self.name}' dialect yet.")

    def limit_select(self, sql: str, row_limit: int) -> str:
        """Return `sql`, a plain ``SELECT ... FROM ... [WHERE ...]`` built by
        the adapter for a table tool, rewritten so the database itself stops
        after `row_limit` rows. The default leaves `sql` unchanged: the
        adapter still trims the rows in Python, so a dialect that doesn't
        override this only fetches more than it needs. Not used for named
        queries, whose SQL comes from config as written."""
        return sql

    def quote_ident(self, identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    def qualify(self, table: str, db_schema: str | None) -> str:
        if db_schema:
            return f"{self.quote_ident(db_schema)}.{self.quote_ident(table)}"
        return self.quote_ident(table)

    def _rows_from_cursor(self, cursor: Any) -> list[dict[str, Any]]:
        if cursor.description is None:
            return []
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def _execute_positional(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Translate `:name` placeholders to ordered positional `?` values."""
        order: list[str] = []

        def _replace(m: re.Match) -> str:
            order.append(m.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        values = [params[name] for name in order]
        cur = conn.cursor()
        cur.execute(translated, values)
        rows = self._rows_from_cursor(cur)
        conn.commit()
        return rows

    def _group_procedure_rows(
        self, rows: list[tuple], kind_of: Any = lambda routine_type: routine_type
    ) -> list[ProcedureInfo]:
        """Shared grouping for the information_schema-style one-row-per-
        parameter catalog shape (Postgres/SQL Server): rows of
        (routine_name, routine_type, param_name_or_None, data_type_or_None,
        param_mode_or_None) ordered by routine name then ordinal position."""
        procedures: dict[str, ProcedureInfo] = {}
        for routine_name, routine_type, param_name, data_type, param_mode in rows:
            proc = procedures.get(routine_name)
            if proc is None:
                proc = ProcedureInfo(name=routine_name, kind=kind_of(routine_type), params=[])
                procedures[routine_name] = proc
            if param_name is not None:
                proc.params.append(ProcedureParamInfo(name=param_name, sql_type=data_type or "", mode=param_mode or ""))
        return list(procedures.values())


class PostgresDialect(DbDialect):
    name = "postgres"
    default_schema = "public"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import psycopg

        return psycopg.connect(dsn, connect_timeout=timeout_seconds)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %(schema)s AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": db_schema or "public"})
            return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = %(table)s AND table_schema = %(schema)s "
            "ORDER BY ordinal_position"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"table": table, "schema": db_schema or "public"})
            rows = cur.fetchall()
        return [
            ColumnInfo(name=r[0], sql_type=r[1], nullable=(r[2] == "YES"), has_default=r[3] is not None)
            for r in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        sql = (
            "SELECT r.routine_name, r.routine_type, p.parameter_name, p.data_type, p.parameter_mode "
            "FROM information_schema.routines r "
            "LEFT JOIN information_schema.parameters p "
            "  ON r.specific_name = p.specific_name AND r.specific_schema = p.specific_schema "
            "WHERE r.routine_schema = %(schema)s AND r.routine_type IN ('PROCEDURE', 'FUNCTION') "
            "ORDER BY r.routine_name, p.ordinal_position"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": db_schema or "public"})
            rows = cur.fetchall()
        return self._group_procedure_rows(rows, kind_of=lambda t: "function" if t == "FUNCTION" else "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_suffix(sql, "LIMIT {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # psycopg reads `%` in the SQL text as a placeholder, so a literal
        # one (a LIKE pattern) is doubled first.
        translated = _PARAM_TOKEN.sub(lambda m: f"%({m.group(1)})s", sql.replace("%", "%%"))
        with conn.cursor() as cur:
            cur.execute(translated, params)
            rows = self._rows_from_cursor(cur)
            conn.commit()
            return rows

    def describe_procedure(self, conn: Any, name: str, db_schema: str | None) -> ProcedureInfo:
        # Grouped by specific_name rather than routine_name so overloads
        # stay apart instead of having their parameters merged. Defaults
        # come from pg_proc.pronargdefaults (how many trailing input
        # parameters have one): information_schema.parameters only shows
        # parameter_default to the routine's owner, so a role with just
        # EXECUTE would see every parameter as required.
        sql = (
            "SELECT r.specific_name, r.routine_type, p.ordinal_position, p.parameter_name, "
            "  p.data_type, p.parameter_mode, pp.pronargdefaults "
            "FROM information_schema.routines r "
            "JOIN pg_catalog.pg_proc pp ON pp.proname || '_' || pp.oid = r.specific_name "
            "LEFT JOIN information_schema.parameters p "
            "  ON r.specific_name = p.specific_name AND r.specific_schema = p.specific_schema "
            "WHERE r.routine_schema = %(schema)s AND r.routine_name = %(name)s "
            "  AND r.routine_type IN ('PROCEDURE', 'FUNCTION') "
            "ORDER BY r.specific_name, p.ordinal_position"
        )
        schema = db_schema or "public"
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": schema, "name": name})
            rows = cur.fetchall()
        conn.commit()

        overloads: dict[str, ProcedureInfo] = {}
        default_counts: dict[str, int] = {}
        for specific_name, routine_type, position, param_name, data_type, mode, n_defaults in rows:
            proc = overloads.get(specific_name)
            if proc is None:
                kind = "function" if routine_type == "FUNCTION" else "procedure"
                proc = overloads[specific_name] = ProcedureInfo(name=name, kind=kind, params=[])
                default_counts[specific_name] = n_defaults or 0
            if position is None:
                continue  # a routine with no parameters at all
            if not param_name:
                raise ProcedureLookupError(
                    f"'{schema}.{name}' has an unnamed parameter at position {position}; "
                    f"only procedures whose parameters all have names can be called."
                )
            proc.params.append(
                ProcedureParamInfo(name=param_name, sql_type=data_type or "", mode=(mode or "IN").upper())
            )

        if not overloads:
            raise ProcedureLookupError(f"'{schema}.{name}' was not found in the live catalog.")
        if len(overloads) > 1:
            raise ProcedureLookupError(
                f"'{schema}.{name}' is overloaded ({len(overloads)} signatures); calling an "
                f"overloaded procedure isn't supported yet."
            )
        [(specific_name, proc)] = overloads.items()
        n_defaults = default_counts[specific_name]
        if n_defaults:
            for param in [p for p in proc.params if not p.is_out][-n_defaults:]:
                param.has_default = True
        return proc

    def call_procedure(
        self,
        conn: Any,
        proc: ProcedureInfo,
        db_schema: str | None,
        arguments: dict[str, Any],
        read_only: bool,
    ) -> list[dict[str, Any]]:
        # Named notation (`"param" => value`) so leaving out a defaulted IN
        # parameter is safe and argument order can't be mixed up. Bind keys
        # are generated (p0, p1, ...), so no catalog name reaches a
        # placeholder; identifiers go through quote_ident() and have any `%`
        # doubled, since psycopg reads `%` in the SQL text as a placeholder.
        # A procedure's OUT parameters take a literal NULL slot (Postgres
        # 14+ requires one); a function's OUT parameters are result columns
        # and aren't passed at all.
        call_args: list[str] = []
        binds: dict[str, Any] = {}
        for param in proc.params:
            ident = _pg_escape_percent(self.quote_ident(param.name))
            if param.is_out:
                if proc.kind == "procedure":
                    call_args.append(f"{ident} => NULL")
                continue
            if param.name not in arguments:
                continue
            key = f"p{len(binds)}"
            binds[key] = _pg_bind_value(param.sql_type, arguments[param.name])
            call_args.append(f"{ident} => %({key})s")

        target = _pg_escape_percent(self.qualify(proc.name, db_schema or "public"))
        verb = "CALL" if proc.kind == "procedure" else "SELECT * FROM"
        sql = f"{verb} {target}({', '.join(call_args)})"

        try:
            with conn.cursor() as cur:
                if read_only:
                    cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(sql, binds)
                rows = self._rows_from_cursor(cur)
            conn.commit()
        except Exception:
            # Leave the cached connection usable: a failed statement aborts
            # the whole Postgres transaction until it's rolled back.
            conn.rollback()
            raise
        return rows


class SqlServerDialect(DbDialect):
    name = "mssql"
    default_schema = "dbo"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pyodbc

        return pyodbc.connect(dsn, timeout=int(timeout_seconds))

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = ? AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema or "dbo",))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = ? AND table_schema = ? "
            "ORDER BY ordinal_position"
        )
        cur = conn.cursor()
        cur.execute(sql, (table, db_schema or "dbo"))
        rows = cur.fetchall()
        return [
            ColumnInfo(name=r[0], sql_type=r[1], nullable=(r[2] == "YES"), has_default=r[3] is not None)
            for r in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        sql = (
            "SELECT r.routine_name, r.routine_type, p.parameter_name, p.data_type, p.parameter_mode "
            "FROM information_schema.routines r "
            "LEFT JOIN information_schema.parameters p "
            "  ON r.specific_name = p.specific_name AND r.specific_schema = p.specific_schema "
            "WHERE r.routine_schema = ? AND r.routine_type IN ('PROCEDURE', 'FUNCTION') "
            "ORDER BY r.routine_name, p.ordinal_position"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema or "dbo",))
        rows = cur.fetchall()
        return self._group_procedure_rows(rows, kind_of=lambda t: "function" if t == "FUNCTION" else "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP ({n})", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._execute_positional(conn, sql, params)

    def describe_procedure(self, conn: Any, name: str, db_schema: str | None) -> ProcedureInfo:
        # sys.parameters rather than information_schema: it has the length,
        # precision and scale a variable declaration needs, and whether a
        # parameter is a table type. Parameter 0 is a scalar function's
        # return value. has_default_value is only ever set for CLR routines:
        # a T-SQL parameter's default lives in the routine's source text,
        # not the catalog, so every T-SQL IN parameter reads as required.
        sql = (
            "SELECT o.type, p.parameter_id, p.name, TYPE_NAME(p.system_type_id), t.name, ts.name, "
            "  t.is_user_defined, t.is_table_type, p.max_length, p.precision, p.scale, "
            "  p.is_output, p.has_default_value "
            "FROM sys.objects o "
            "JOIN sys.schemas s ON s.schema_id = o.schema_id "
            "LEFT JOIN sys.parameters p ON p.object_id = o.object_id AND p.parameter_id > 0 "
            "LEFT JOIN sys.types t ON t.user_type_id = p.user_type_id "
            "LEFT JOIN sys.schemas ts ON ts.schema_id = t.schema_id "
            "WHERE s.name = ? AND o.name = ? AND o.type IN ('P', 'PC', 'FN', 'FS', 'IF', 'TF', 'FT') "
            "ORDER BY p.parameter_id"
        )
        schema = db_schema or self.default_schema
        cur = conn.cursor()
        cur.execute(sql, (schema, name))
        rows = cur.fetchall()
        conn.commit()
        if not rows:
            raise ProcedureLookupError(f"'{schema}.{name}' was not found in the live catalog.")

        object_type = rows[0][0].strip()
        proc = ProcedureInfo(
            name=name,
            kind="procedure" if object_type in ("P", "PC") else "function",
            params=[],
            scalar=object_type in ("FN", "FS"),
        )
        for row in rows:
            (_, position, param_name, base_type, type_name, type_schema, user_defined, table_type,
             max_length, precision, scale, is_output, has_default) = row
            if position is None:
                continue  # a routine with no parameters at all
            if not _MSSQL_PARAM_NAME.fullmatch(param_name or ""):
                raise ProcedureLookupError(
                    f"'{schema}.{name}' has a parameter named {param_name!r} at position {position}; "
                    f"only parameters named like @plain_name can be called."
                )
            if table_type:
                raise ProcedureLookupError(
                    f"'{schema}.{name}' takes a table-valued parameter ({param_name}); "
                    f"calling one isn't supported yet."
                )
            if (base_type or "").lower() in ("cursor", "sql_variant", "table"):
                raise ProcedureLookupError(
                    f"'{schema}.{name}' has a {base_type} parameter ({param_name}); calling one isn't supported."
                )
            declared = (
                f"{self.quote_ident(type_schema)}.{self.quote_ident(type_name)}"
                if user_defined
                else _mssql_declared_type(base_type, max_length, precision, scale)
            )
            proc.params.append(
                ProcedureParamInfo(
                    name=param_name[1:],
                    sql_type=base_type,
                    # SQL Server has no write-only parameter: an OUTPUT
                    # parameter also takes the caller's value, so it's INOUT.
                    # Left out, it's passed as NULL, so it never has to be given.
                    mode="INOUT" if is_output else "IN",
                    has_default=bool(is_output or has_default),
                    declared_type=declared,
                )
            )
        return proc

    def call_procedure(
        self,
        conn: Any,
        proc: ProcedureInfo,
        db_schema: str | None,
        arguments: dict[str, Any],
        read_only: bool,
    ) -> list[dict[str, Any]]:
        # Every value is a positional `?`; parameter names were checked
        # against _MSSQL_PARAM_NAME by describe_procedure() and the routine
        # name is quoted. pyodbc can't bind an output parameter, so an OUTPUT
        # parameter goes through a declared variable that's selected at the
        # end of the batch:
        #
        #   SET NOCOUNT ON;
        #   DECLARE @l2m_out0 nvarchar(200) = ?;
        #   EXEC "dbo"."apply_discount" @order_id = ?, @note = @l2m_out0 OUTPUT;
        #   SELECT @l2m_out0 AS "note";
        #
        # SQL Server has no read-only transaction: a `read_only` call runs in
        # the driver's transaction and is rolled back instead of committed,
        # so whatever it changed is undone.
        target = self.qualify(proc.name, db_schema or self.default_schema)
        declares: list[str] = []
        declare_binds: list[Any] = []
        call_binds: list[Any] = []
        if proc.kind == "function":
            # A T-SQL function takes its arguments by position only, with
            # DEFAULT standing in for one that's left out.
            call_args = []
            for param in proc.params:
                if param.name in arguments:
                    call_args.append("?")
                    call_binds.append(arguments[param.name])
                else:
                    call_args.append("DEFAULT")
            if proc.scalar:
                statement = f"SELECT {target}({', '.join(call_args)}) AS {self.quote_ident(proc.name)};"
            else:
                statement = f"SELECT * FROM {target}({', '.join(call_args)});"
            batch = statement
        else:
            exec_args: list[str] = []
            selected: list[str] = []
            for index, param in enumerate(proc.params):
                if param.returns_value:
                    variable = f"@l2m_out{index}"
                    if param.name in arguments:
                        declares.append(f"DECLARE {variable} {param.declared_type} = ?;")
                        declare_binds.append(arguments[param.name])
                    else:
                        declares.append(f"DECLARE {variable} {param.declared_type};")
                    exec_args.append(f"@{param.name} = {variable} OUTPUT")
                    selected.append(f"{variable} AS {self.quote_ident(param.name)}")
                elif param.name in arguments:
                    exec_args.append(f"@{param.name} = ?")
                    call_binds.append(arguments[param.name])
            lines = ["SET NOCOUNT ON;", *declares, f"EXEC {target} {', '.join(exec_args)};" if exec_args else f"EXEC {target};"]
            if selected:
                lines.append(f"SELECT {', '.join(selected)};")
            batch = "\n".join(lines)

        try:
            cur = conn.cursor()
            cur.execute(batch, [*declare_binds, *call_binds])
            # A procedure may return result sets of its own before the
            # SELECT of its OUTPUT values, which always comes last. Every set
            # is read through, so an error the procedure raises after its
            # first result set still surfaces here.
            rows: list[dict[str, Any]] = []
            while True:
                if cur.description is not None:
                    rows = self._rows_from_cursor(cur)
                if not cur.nextset():
                    break
            if proc.kind == "procedure" and not any(p.returns_value for p in proc.params):
                rows = []
            if read_only:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        return rows


# A T-SQL parameter name as SQL Server stores it: `@` and an identifier.
# It goes into the EXEC text unquoted (a parameter name can't be
# delimited), so nothing but letters, digits and _ is let through.
_MSSQL_PARAM_NAME = re.compile(r"@[^\W\d]\w*")

_MSSQL_SIZED_BYTES = ("varchar", "char", "varbinary", "binary")
_MSSQL_SIZED_CHARS = ("nvarchar", "nchar")
_MSSQL_PRECISION_SCALE = ("decimal", "numeric")
_MSSQL_SCALE_ONLY = ("datetime2", "time", "datetimeoffset")


def _mssql_declared_type(base_type: str, max_length: int, precision: int, scale: int) -> str:
    """`nvarchar(50)`, `decimal(10, 2)`, `varbinary(max)` and so on, from a
    system type's name and sys.parameters' max_length (in bytes, -1 for max),
    precision and scale."""
    type_name = (base_type or "").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]*", type_name):
        raise ProcedureLookupError(f"Unexpected SQL Server type name {base_type!r}.")
    if type_name in _MSSQL_SIZED_BYTES:
        return f"{type_name}({'max' if max_length == -1 else int(max_length)})"
    if type_name in _MSSQL_SIZED_CHARS:
        return f"{type_name}({'max' if max_length == -1 else int(max_length) // 2})"
    if type_name in _MSSQL_PRECISION_SCALE:
        return f"{type_name}({int(precision)}, {int(scale)})"
    if type_name in _MSSQL_SCALE_ONLY:
        return f"{type_name}({int(scale)})"
    return type_name


class AccessDialect(DbDialect):
    """Microsoft Access .mdb/.accdb through the optional pyodbc driver."""

    name = "access"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pyodbc

        # SQL_ATTR_ACCESS_MODE is advisory for the Microsoft Access ODBC
        # driver; its READONLY option is the driver's file-level setting.
        connection_string = _access_connection_string(dsn, read_only=not self.allow_writes)
        kwargs: dict[str, Any] = {"timeout": max(1, int(timeout_seconds))}
        if not self.allow_writes:
            kwargs["attrs_before"] = {pyodbc.SQL_ATTR_ACCESS_MODE: pyodbc.SQL_MODE_READ_ONLY}
        return pyodbc.connect(connection_string, **kwargs)

    @staticmethod
    def _check_schema(db_schema: str | None) -> None:
        if db_schema:
            raise AdapterError("Microsoft Access does not support database schemas; omit the table schema.")

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        self._check_schema(db_schema)
        cur = conn.cursor()
        rows = cur.tables(tableType="TABLE").fetchall()
        names = {
            row.table_name
            for row in rows
            if getattr(row, "table_type", None) == "TABLE"
            and isinstance(getattr(row, "table_name", None), str)
            and not row.table_name.casefold().startswith(("msys", "usys"))
        }
        return sorted(names)

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        self._check_schema(db_schema)
        cur = conn.cursor()
        rows = cur.columns(table=table).fetchall()
        pk_rows = cur.primaryKeys(table=table).fetchall()
        primary_keys = {row.column_name for row in pk_rows if getattr(row, "column_name", None)}
        positions = [getattr(row, "ordinal_position", None) for row in rows]
        if all(isinstance(position, int) for position in positions):
            rows = [row for _, row in sorted(zip(positions, rows), key=lambda item: item[0])]
        return [
            ColumnInfo(
                name=row.column_name,
                # The sentinel makes incomplete metadata visible while the
                # schema mapper still falls back to a string input/output.
                sql_type=getattr(row, "type_name", None) or "UNKNOWN",
                # ODBC nullable=0 means NOT NULL; 1 means nullable and 2 is
                # unknown. Missing/unknown values are treated as nullable so
                # introspection never makes a possibly nullable field required.
                nullable=getattr(row, "nullable", None) != 0,
                # Missing column_def metadata cannot prove the column has no
                # default; leave it optional. A present NULL means no default.
                has_default=(
                    True if not hasattr(row, "column_def") else row.column_def is not None
                ),
                primary_key=row.column_name in primary_keys,
            )
            for row in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        raise NotImplementedError("Microsoft Access saved queries are not stored procedures; introspection is unsupported.")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._execute_positional(conn, sql, params)

    def quote_ident(self, identifier: str) -> str:
        if not identifier or any(unicodedata.category(char) == "Cc" for char in identifier) or any(
            char in identifier for char in "[]"
        ):
            raise ValueError("Invalid Microsoft Access identifier.")
        return f"[{identifier}]"

    def qualify(self, table: str, db_schema: str | None) -> str:
        self._check_schema(db_schema)
        return self.quote_ident(table)


class Db2Dialect(DbDialect):
    """IBM Db2 LUW through the DB-API wrapper shipped by ``ibm_db``."""

    name = "db2"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import ibm_db
        import ibm_db_dbi

        options = {ibm_db.SQL_ATTR_LOGIN_TIMEOUT: max(1, int(timeout_seconds))}
        return ibm_db_dbi.connect(dsn, conn_options=options)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT tabname FROM syscat.tables "
            "WHERE tabschema = COALESCE(CAST(? AS VARCHAR(128)), CURRENT SCHEMA) AND type = 'T' "
            "ORDER BY tabname"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            "SELECT c.colname, c.typename, c.nulls, c.default, c.identity, c.generated, "
            "CASE WHEN EXISTS ("
            "  SELECT 1 FROM syscat.keycoluse k "
            "  JOIN syscat.tabconst t ON t.tabschema = k.tabschema "
            "    AND t.tabname = k.tabname AND t.constname = k.constname "
            "  WHERE k.tabschema = c.tabschema AND k.tabname = c.tabname "
            "    AND k.colname = c.colname AND t.type = 'P'"
            ") THEN 1 ELSE 0 END "
            "FROM syscat.columns c "
            "WHERE c.tabschema = COALESCE(CAST(? AS VARCHAR(128)), CURRENT SCHEMA) "
            "  AND c.tabname = ? "
            "ORDER BY c.colno"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema, table))
        rows = cur.fetchall()
        return [
            ColumnInfo(
                name=name,
                sql_type=sql_type,
                nullable=(nullable == "Y"),
                has_default=default is not None or identity == "Y" or generated in ("A", "D"),
                primary_key=bool(primary_key),
            )
            for name, sql_type, nullable, default, identity, generated, primary_key in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        # SYSCAT.ROUTINEPARMS uses P/O/B for IN/OUT/INOUT. Rows with another
        # type describe results or internal values and are left out.
        sql = (
            "SELECT r.routinename, 'PROCEDURE', p.parmname, p.typename, "
            "CASE p.rowtype WHEN 'P' THEN 'IN' WHEN 'O' THEN 'OUT' "
            "WHEN 'B' THEN 'INOUT' END "
            "FROM syscat.routines r "
            "LEFT JOIN syscat.routineparms p "
            "  ON r.routineschema = p.routineschema AND r.specificname = p.specificname "
            "  AND p.rowtype IN ('P', 'O', 'B') "
            "WHERE r.routineschema = COALESCE(CAST(? AS VARCHAR(128)), CURRENT SCHEMA) "
            "  AND r.routinetype = 'P' "
            "ORDER BY r.routinename, p.ordinal"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return self._group_procedure_rows(cur.fetchall(), kind_of=lambda _: "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_suffix(sql, "FETCH FIRST {n} ROWS ONLY", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order: list[str] = []

        def _replace(match: re.Match) -> str:
            order.append(match.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        values = [params[name] for name in order]
        cur = conn.cursor()
        cur.execute(translated, values)
        rows = self._rows_from_cursor(cur)
        conn.commit()
        return rows


# DBC.ColumnsVX.ColumnType is a short code, not a type name. Map the common
# ones to names sql_to_jsonschema matches on; anything else passes through.
_TERADATA_COLUMN_TYPES: dict[str, str] = {
    "CV": "VARCHAR",
    "CF": "CHAR",
    "CO": "CLOB",
    "I": "INTEGER",
    "I2": "SMALLINT",
    "I8": "BIGINT",
    "I1": "SMALLINT",
    "D": "DECIMAL",
    "N": "NUMBER",
    "F": "FLOAT",
    "DA": "DATE",
    "AT": "TIME",
    "TZ": "TIME WITH TIME ZONE",
    "TS": "TIMESTAMP",
    "SZ": "TIMESTAMP WITH TIME ZONE",
}


def _teradata_type_name(code: str | None) -> str:
    # ColumnType is CHAR(2), so codes come padded ("I "), and it is NULL for
    # a view's columns; "" falls back to an open string schema.
    code = (code or "").strip()
    return _TERADATA_COLUMN_TYPES.get(code, code)


class TeradataDialect(DbDialect):
    """Teradata Vantage through the ``teradatasql`` driver. The DSN is the
    driver's JSON connection string."""

    name = "teradata"

    # DBC.IndicesVX.IndexType for the indexes whose columns count as the
    # primary key: 'P' is the nonpartitioned primary index and 'Q' the
    # partitioned one (PPI), so partitioned tables still get key columns.
    primary_key_index_types = ("P", "Q")

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import teradatasql

        return teradatasql.connect(dsn, logon_timeout=str(max(1, int(timeout_seconds))))

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT TRIM(TableName) FROM DBC.TablesVX "
            "WHERE DatabaseName = COALESCE(CAST(? AS VARCHAR(128)), DATABASE) "
            "  AND TableKind IN ('T', 'O') "
            "ORDER BY 1"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        index_types = ", ".join("?" for _ in self.primary_key_index_types)
        sql = (
            "SELECT TRIM(c.ColumnName), TRIM(c.ColumnType), c.Nullable, c.DefaultValue, c.IdColType, "  # nosec B608 - identifiers are quoted/allowlisted; values are bound parameters
            "CASE WHEN EXISTS ("
            "  SELECT 1 FROM DBC.IndicesVX i "
            "  WHERE i.DatabaseName = c.DatabaseName AND i.TableName = c.TableName "
            f"    AND i.ColumnName = c.ColumnName AND i.IndexType IN ({index_types})"
            ") THEN 1 ELSE 0 END "
            "FROM DBC.ColumnsVX c "
            "WHERE c.DatabaseName = COALESCE(CAST(? AS VARCHAR(128)), DATABASE) "
            "  AND c.TableName = ? "
            "ORDER BY c.ColumnId"
        )
        cur = conn.cursor()
        cur.execute(sql, (*self.primary_key_index_types, db_schema, table))
        return [
            ColumnInfo(
                name=name,
                sql_type=_teradata_type_name(type_code),
                nullable=(nullable == "Y"),
                has_default=default is not None or id_col_type is not None,
                primary_key=bool(primary_key),
            )
            for name, type_code, nullable, default, id_col_type, primary_key in cur.fetchall()
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        # SQL ('P') and external ('E') procedures. A procedure's parameters are
        # DBC.ColumnsVX rows whose SPParameterType is I/O/B for IN/OUT/INOUT.
        sql = (
            "SELECT TRIM(t.TableName), 'PROCEDURE', TRIM(c.ColumnName), TRIM(c.ColumnType), "
            "CASE c.SPParameterType WHEN 'I' THEN 'IN' WHEN 'O' THEN 'OUT' "
            "WHEN 'B' THEN 'INOUT' END "
            "FROM DBC.TablesVX t "
            "LEFT JOIN DBC.ColumnsVX c "
            "  ON c.DatabaseName = t.DatabaseName AND c.TableName = t.TableName "
            "  AND c.SPParameterType IN ('I', 'O', 'B') "
            "WHERE t.DatabaseName = COALESCE(CAST(? AS VARCHAR(128)), DATABASE) "
            "  AND t.TableKind IN ('P', 'E') "
            "ORDER BY t.TableName, c.ColumnId"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        rows = [
            (name, kind, param, _teradata_type_name(type_code), mode)
            for name, kind, param, type_code, mode in cur.fetchall()
        ]
        return self._group_procedure_rows(rows, kind_of=lambda _: "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order: list[str] = []

        def _replace(match: re.Match) -> str:
            order.append(match.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        values = [params[name] for name in order]
        cur = conn.cursor()
        cur.execute(translated, values)
        # No conn.commit(): teradatasql connects with auto-commit on, which
        # commits each request itself, and its docs say not to call commit()
        # while auto-commit is on.
        return self._rows_from_cursor(cur)


class FirebirdDialect(DbDialect):
    """Firebird through the optional ``firebird-driver`` package."""

    name = "firebird"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        from firebird.driver import connect

        # firebird-driver takes a DSN/configuration name. ConnectionTimeout
        # is controlled by its per-database or client configuration.
        return connect(dsn)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT TRIM(r.rdb$relation_name) FROM rdb$relations r "
            "WHERE COALESCE(r.rdb$system_flag, 0) = 0 AND r.rdb$view_source IS NULL "
            "ORDER BY r.rdb$relation_name"
        )
        cur = conn.cursor()
        cur.execute(sql, ())
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            f"SELECT TRIM(rf.rdb$field_name), {_FIREBIRD_SQL_TYPE}, "  # nosec B608 - identifiers are quoted/allowlisted; values are bound parameters
            "CASE WHEN COALESCE(rf.rdb$null_flag, f.rdb$null_flag, 0) = 1 THEN 0 ELSE 1 END, "
            "CASE WHEN rf.rdb$default_source IS NOT NULL OR f.rdb$default_source IS NOT NULL "
            "  OR f.rdb$computed_source IS NOT NULL OR rf.rdb$identity_type IS NOT NULL "
            "  THEN 1 ELSE 0 END, "
            "CASE WHEN EXISTS ("
            "  SELECT 1 FROM rdb$relation_constraints rc "
            "  JOIN rdb$index_segments ix ON ix.rdb$index_name = rc.rdb$index_name "
            "  WHERE rc.rdb$constraint_type = 'PRIMARY KEY' "
            "    AND rc.rdb$relation_name = rf.rdb$relation_name "
            "    AND ix.rdb$field_name = rf.rdb$field_name"
            ") THEN 1 ELSE 0 END "
            "FROM rdb$relation_fields rf "
            "JOIN rdb$fields f ON f.rdb$field_name = rf.rdb$field_source "
            "LEFT JOIN rdb$types t ON t.rdb$field_name = 'RDB$FIELD_TYPE' "
            "  AND t.rdb$type = f.rdb$field_type "
            "WHERE rf.rdb$relation_name = ? "
            "ORDER BY rf.rdb$field_position"
        )
        cur = conn.cursor()
        cur.execute(sql, (table,))
        return [
            ColumnInfo(
                name=name,
                sql_type=sql_type,
                nullable=bool(nullable),
                has_default=bool(has_default),
                primary_key=bool(primary_key),
            )
            for name, sql_type, nullable, has_default, primary_key in cur.fetchall()
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        sql = (
            "SELECT CASE WHEN p.rdb$package_name IS NULL THEN TRIM(p.rdb$procedure_name) "  # nosec B608 - identifiers are quoted/allowlisted; values are bound parameters
            "  ELSE TRIM(p.rdb$package_name) || '.' || TRIM(p.rdb$procedure_name) END, "
            "'PROCEDURE', "
            f"TRIM(pp.rdb$parameter_name), {_FIREBIRD_SQL_TYPE}, "
            "TRIM(CASE pp.rdb$parameter_type WHEN 0 THEN 'IN' WHEN 1 THEN 'OUT' END) "
            "FROM rdb$procedures p "
            "LEFT JOIN rdb$procedure_parameters pp "
            "  ON pp.rdb$procedure_name = p.rdb$procedure_name "
            "  AND pp.rdb$package_name IS NOT DISTINCT FROM p.rdb$package_name "
            "LEFT JOIN rdb$fields f ON f.rdb$field_name = pp.rdb$field_source "
            "LEFT JOIN rdb$types t ON t.rdb$field_name = 'RDB$FIELD_TYPE' "
            "  AND t.rdb$type = f.rdb$field_type "
            "WHERE COALESCE(p.rdb$system_flag, 0) = 0 "
            "ORDER BY p.rdb$package_name, p.rdb$procedure_name, "
            "pp.rdb$parameter_type, pp.rdb$parameter_number"
        )
        cur = conn.cursor()
        cur.execute(sql, ())
        return self._group_procedure_rows(cur.fetchall(), kind_of=lambda _: "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "FIRST {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order: list[str] = []

        def _replace(match: re.Match) -> str:
            order.append(match.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        cur = conn.cursor()
        cur.execute(translated, [params[name] for name in order])
        rows = self._rows_from_cursor(cur)
        conn.commit()
        return rows


class SqlAnywhereDialect(DbDialect):
    """SAP SQL Anywhere through its ``sqlanydb`` DB-API driver."""

    name = "sqlanywhere"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import sqlanydb

        kwargs = _sqlanywhere_connect_args(dsn)
        for key in list(kwargs):
            if re.sub(r"[\s_-]", "", key).casefold() in ("connectiontimeout", "connecttimeout"):
                del kwargs[key]
        kwargs["Connection timeout"] = str(max(1, int(timeout_seconds)))
        return sqlanydb.connect(**kwargs)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT t.table_name FROM SYS.SYSTAB t "
            "JOIN SYS.SYSUSER u ON u.user_id = t.creator "
            "WHERE t.table_type = 1 AND u.user_name = COALESCE(?, CURRENT USER) "
            "ORDER BY t.table_name"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            'SELECT c.column_name, c.base_type_str, c.nulls, c."default", '
            "c.column_type, c.max_identity, "
            "CASE WHEN EXISTS ("
            "  SELECT 1 FROM SYS.SYSIDX i "
            "  JOIN SYS.SYSIDXCOL ic ON ic.table_id = i.table_id AND ic.index_id = i.index_id "
            "  WHERE i.table_id = c.table_id AND ic.column_id = c.column_id "
            "    AND i.index_category = 1"
            ") THEN 1 ELSE 0 END "
            "FROM SYS.SYSTABCOL c "
            "JOIN SYS.SYSTAB t ON t.table_id = c.table_id "
            "JOIN SYS.SYSUSER u ON u.user_id = t.creator "
            "WHERE u.user_name = COALESCE(?, CURRENT USER) AND t.table_name = ? "
            "ORDER BY c.column_id"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema, table))
        rows = cur.fetchall()
        return [
            ColumnInfo(
                name=name,
                sql_type=sql_type,
                nullable=(nullable == "Y"),
                has_default=default is not None or column_type == "C" or max_identity is not None,
                primary_key=bool(primary_key),
            )
            for name, sql_type, nullable, default, column_type, max_identity, primary_key in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        sql = (
            "SELECT p.proc_name, "
            "CASE WHEN EXISTS ("
            "  SELECT 1 FROM SYS.SYSPROCPARM r "
            "  WHERE r.proc_id = p.proc_id AND r.parm_type = 4"
            ") THEN 'FUNCTION' ELSE 'PROCEDURE' END, "
            "a.parm_name, a.base_type_str, "
            "CASE WHEN a.parm_mode_in = 'Y' AND a.parm_mode_out = 'Y' THEN 'INOUT' "
            "WHEN a.parm_mode_out = 'Y' THEN 'OUT' ELSE 'IN' END "
            "FROM SYS.SYSPROCEDURE p "
            "JOIN SYS.SYSUSER u ON u.user_id = p.creator "
            "LEFT JOIN SYS.SYSPROCPARM a ON a.proc_id = p.proc_id AND a.parm_type = 0 "
            "WHERE u.user_name = COALESCE(?, CURRENT USER) "
            "ORDER BY p.proc_name, a.parm_id"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        rows = cur.fetchall()
        return self._group_procedure_rows(rows, kind_of=lambda kind: kind.lower())

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order: list[str] = []

        def _replace(match: re.Match) -> str:
            order.append(match.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        values = [params[name] for name in order]
        cur = conn.cursor()
        cur.execute(translated, values)
        rows = self._rows_from_cursor(cur)
        conn.commit()
        return rows


class OracleDialect(DbDialect):
    name = "oracle"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import oracledb

        return oracledb.connect(dsn, tcp_connect_timeout=timeout_seconds)

    def qualify(self, table: str, db_schema: str | None) -> str:
        # The catalog lookups below upper-case both names, the way Oracle
        # resolves an unquoted identifier. Quote that same spelling here so
        # a statement runs against the table whose columns were read.
        return super().qualify(table.upper(), db_schema.upper() if db_schema else None)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        # user_tables is the connecting user's own schema; all_tables with an
        # owner is another schema the user can see. Neither lists views.
        if db_schema:
            sql = "SELECT table_name FROM all_tables WHERE owner = :owner ORDER BY table_name"
            params = {"owner": db_schema.upper()}
        else:
            sql = "SELECT table_name FROM user_tables ORDER BY table_name"
            params = {}
        cur = conn.cursor()
        cur.execute(sql, params)
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        if db_schema:
            sql = (
                "SELECT column_name, data_type, nullable, data_default "
                "FROM all_tab_columns "
                "WHERE table_name = :tname AND owner = :owner "
                "ORDER BY column_id"
            )
            params = {"tname": table.upper(), "owner": db_schema.upper()}
        else:
            sql = (
                "SELECT column_name, data_type, nullable, data_default "
                "FROM user_tab_columns "
                "WHERE table_name = :tname "
                "ORDER BY column_id"
            )
            params = {"tname": table.upper()}
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        return [
            ColumnInfo(name=r[0], sql_type=r[1], nullable=(r[2] == "Y"), has_default=r[3] is not None)
            for r in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        # Standalone procedures/functions (ALL_PROCEDURES.PROCEDURE_NAME IS
        # NULL) plus the ones nested inside a package. A packaged routine's
        # ALL_PROCEDURES row has OBJECT_NAME = the package, while its
        # ALL_ARGUMENTS rows have PACKAGE_NAME = the package and OBJECT_NAME =
        # the routine, so they're joined on PACKAGE_NAME + SUBPROGRAM_ID
        # (which also keeps overloads apart). Standalone arguments are those
        # with no PACKAGE_NAME -- otherwise a packaged routine sharing a
        # standalone one's name would leak its arguments into it. The package
        # row itself has no OBJECT_TYPE of PROCEDURE/FUNCTION, so a function
        # is recognised by its return value: the unnamed argument at
        # POSITION 0. Packaged names are "PACKAGE.ROUTINE", with "#<overload>"
        # appended when the package overloads that name.
        owner = (db_schema or "").upper()
        if not owner:
            raise ValueError("Oracle stored-procedure introspection needs an owner/schema -- pass --db-dialect's schema.")
        sql = (
            "SELECT routine_name, routine_type, argument_name, data_type, in_out FROM ("
            "SELECT p.object_name AS routine_name, p.object_type AS routine_type, "
            "  a.argument_name, a.data_type, a.in_out, a.position "
            "FROM all_procedures p "
            "LEFT JOIN all_arguments a ON a.owner = p.owner AND a.object_name = p.object_name "
            "  AND a.package_name IS NULL "
            "WHERE p.owner = :owner AND p.procedure_name IS NULL "
            "  AND p.object_type IN ('PROCEDURE', 'FUNCTION') "
            "UNION ALL "
            "SELECT p.object_name || '.' || p.procedure_name "
            "  || CASE WHEN p.overload IS NOT NULL THEN '#' || p.overload ELSE '' END, "
            "  CASE WHEN EXISTS (SELECT 1 FROM all_arguments r WHERE r.owner = p.owner "
            "    AND r.package_name = p.object_name AND r.subprogram_id = p.subprogram_id "
            "    AND r.position = 0 AND r.argument_name IS NULL) "
            "  THEN 'FUNCTION' ELSE 'PROCEDURE' END, "
            "  a.argument_name, a.data_type, a.in_out, a.position "
            "FROM all_procedures p "
            "LEFT JOIN all_arguments a ON a.owner = p.owner AND a.package_name = p.object_name "
            "  AND a.subprogram_id = p.subprogram_id "
            "WHERE p.owner = :owner AND p.object_type = 'PACKAGE' AND p.procedure_name IS NOT NULL"
            ") ORDER BY routine_name, position"
        )
        cur = conn.cursor()
        cur.execute(sql, {"owner": owner})
        rows = cur.fetchall()
        return self._group_procedure_rows(rows, kind_of=lambda t: "function" if t == "FUNCTION" else "procedure")

    def describe_procedure(self, conn: Any, name: str, db_schema: str | None) -> ProcedureInfo:
        # A standalone procedure or function: ALL_OBJECTS says which one it
        # is, ALL_ARGUMENTS lists its parameters (DATA_LEVEL 0 leaves out the
        # fields of a record or collection argument). A function's return
        # value is the unnamed row at POSITION 0; a routine with no
        # parameters has one row whose name and type are both NULL. Names
        # are upper-cased the way Oracle resolves an unquoted identifier, and
        # with no schema configured the lookup uses the session's current
        # schema, which is where an unqualified call resolves too.
        sql = (
            "SELECT o.owner, o.object_type, a.position, a.argument_name, a.data_type, a.in_out, a.defaulted "
            "FROM all_objects o "
            "LEFT JOIN all_arguments a ON a.owner = o.owner AND a.object_name = o.object_name "
            "  AND a.package_name IS NULL AND a.data_level = 0 "
            "WHERE o.owner = NVL(:owner, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA')) AND o.object_name = :name "
            "  AND o.object_type IN ('PROCEDURE', 'FUNCTION') "
            "ORDER BY a.position"
        )
        cur = conn.cursor()
        cur.execute(sql, {"owner": db_schema.upper() if db_schema else None, "name": name.upper()})
        rows = cur.fetchall()
        if not rows:
            where = f"{db_schema.upper()}." if db_schema else ""
            raise ProcedureLookupError(
                f"'{where}{name.upper()}' was not found in the live catalog as a standalone procedure or "
                f"function (packaged routines can't be called yet)."
            )

        owner, object_type = rows[0][0], rows[0][1]
        qualified = f"{owner}.{name.upper()}"
        proc = ProcedureInfo(name=name, kind="function" if object_type == "FUNCTION" else "procedure", params=[])
        for _, _, position, arg_name, data_type, in_out, defaulted in rows:
            if position is None or (arg_name is None and data_type is None):
                continue  # a routine with no parameters at all
            type_name = (data_type or "").upper()
            if type_name in _ORACLE_UNSUPPORTED_TYPES:
                what = "returns" if arg_name is None else f"has a parameter {arg_name} of type"
                raise ProcedureLookupError(
                    f"'{qualified}' {what} {type_name}; only routines whose parameters and return value "
                    f"are single values can be called."
                )
            if arg_name is None:
                if position == 0 and proc.kind == "function":
                    # The return value comes back as one column named after the function.
                    proc.scalar = True
                    proc.return_type = type_name
                    continue
                raise ProcedureLookupError(
                    f"'{qualified}' has an unnamed parameter at position {position}; "
                    f"only routines whose parameters all have names can be called."
                )
            if not _ORACLE_PARAM_NAME.fullmatch(arg_name):
                raise ProcedureLookupError(
                    f"'{qualified}' has a parameter named {arg_name!r}; only parameters with plain "
                    f"unquoted names (letters, digits and _) can be called."
                )
            mode = (in_out or "IN").upper()
            proc.params.append(
                ProcedureParamInfo(
                    # Exposed in lower case, the way an unquoted name is usually
                    # written; the call names it in upper case again.
                    name=arg_name.lower(),
                    sql_type=type_name,
                    mode="INOUT" if mode == "IN/OUT" else mode,
                    has_default=defaulted == "Y",
                )
            )
        return proc

    def call_procedure(
        self,
        conn: Any,
        proc: ProcedureInfo,
        db_schema: str | None,
        arguments: dict[str, Any],
        read_only: bool,
    ) -> list[dict[str, Any]]:
        # An anonymous PL/SQL block with named notation, so leaving out a
        # defaulted IN parameter is safe and the order can't be mixed up:
        #
        #   BEGIN "SCOTT"."APPLY_DISCOUNT"(ORDER_ID => :b0, NOTE => :b1); END;
        #   BEGIN :ret := "SCOTT"."ORDER_TOTAL"(ORDER_ID => :b0); END;
        #
        # Bind names are generated, the routine name is quoted, and parameter
        # names were checked against _ORACLE_PARAM_NAME by describe_procedure().
        # OUT and IN OUT parameters are bound to typed variables and read back
        # after the call. A `read_only` call runs in a read-only transaction,
        # so Oracle refuses any DML the routine attempts, and it's rolled back.
        target = self.qualify(proc.name, db_schema)
        cur = conn.cursor()
        binds: dict[str, Any] = {}
        call_args: list[str] = []
        out_vars: dict[str, Any] = {}
        for param in proc.params:
            key = f"b{len(binds)}"
            if param.returns_value:
                var = _oracle_var(cur, param.sql_type)
                if param.name in arguments:
                    var.setvalue(0, arguments[param.name])
                binds[key] = var
                out_vars[param.name] = var
            elif param.name in arguments:
                binds[key] = arguments[param.name]
            else:
                continue
            call_args.append(f"{param.name.upper()} => :{key}")

        call = f"{target}({', '.join(call_args)})" if call_args else target
        ret_var = None
        if proc.kind == "function":
            ret_var = binds["ret"] = _oracle_var(cur, proc.return_type)
            block = f"BEGIN :ret := {call}; END;"
        else:
            block = f"BEGIN {call}; END;"

        try:
            if read_only:
                cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(block, binds)
            row = {name: _oracle_value(var.getvalue()) for name, var in out_vars.items()}
            if read_only:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        if ret_var is not None:
            return [{proc.name: _oracle_value(ret_var.getvalue()), **row}]
        return [row] if row else []

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = self._rows_from_cursor(cur)
        conn.commit()
        return rows


# An Oracle parameter name as the catalog stores an unquoted one. It goes
# into the call text unquoted (named notation), so nothing but letters,
# digits and _ is let through.
_ORACLE_PARAM_NAME = re.compile(r"[A-Z][A-Z0-9_]*")

# Argument types that aren't a single value: records, collections, objects
# and cursors can't be passed from (or returned to) a JSON tool call.
_ORACLE_UNSUPPORTED_TYPES = frozenset(
    {
        "REF CURSOR",
        "PL/SQL RECORD",
        "PL/SQL TABLE",
        "PL/SQL INDEX TABLE",
        "TABLE",
        "VARRAY",
        "OBJECT",
        "REF",
        "OPAQUE/XMLTYPE",
        "UNDEFINED",
    }
)


def _oracle_var(cursor: Any, sql_type: str) -> Any:
    """A bind variable for an OUT or IN OUT parameter, or a function's
    return value, typed after the catalog's DATA_TYPE."""
    import oracledb

    type_name = (sql_type or "").upper()
    if type_name in ("NUMBER", "INTEGER", "FLOAT", "BINARY_INTEGER", "PLS_INTEGER"):
        return cursor.var(oracledb.DB_TYPE_NUMBER)
    if type_name in ("BINARY_FLOAT", "BINARY_DOUBLE"):
        return cursor.var(oracledb.DB_TYPE_BINARY_DOUBLE)
    if type_name == "DATE":
        return cursor.var(oracledb.DB_TYPE_DATE)
    if type_name.startswith("TIMESTAMP") and "TIME ZONE" in type_name:
        return cursor.var(oracledb.DB_TYPE_TIMESTAMP_TZ)
    if type_name.startswith("TIMESTAMP"):
        return cursor.var(oracledb.DB_TYPE_TIMESTAMP)
    if type_name in ("BOOLEAN", "PL/SQL BOOLEAN"):
        return cursor.var(oracledb.DB_TYPE_BOOLEAN)
    if type_name in ("CLOB", "NCLOB"):
        return cursor.var(oracledb.DB_TYPE_CLOB)
    if type_name == "RAW":
        return cursor.var(oracledb.DB_TYPE_RAW, 32767)
    if type_name in ("NVARCHAR2", "NCHAR"):
        return cursor.var(oracledb.DB_TYPE_NVARCHAR, 32767)
    # VARCHAR2, CHAR and anything else comes back as text.
    return cursor.var(oracledb.DB_TYPE_VARCHAR, 32767)


def _oracle_value(value: Any) -> Any:
    """A LOB read into a plain str; anything else as the driver gave it."""
    if hasattr(value, "read"):
        return value.read()
    return value


class SqliteDialect(DbDialect):
    """A SQLite database file; the DSN is its path.

    The file is opened read-only unless the adapter allows writes, so with
    writes off SQLite itself refuses anything that would change it -- a
    named query that writes without being marked `write: true` included.
    Neither mode creates a missing file: a mistyped path is an error, not
    a new empty database."""

    name = "sqlite"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import sqlite3

        # as_uri() percent-encodes the path, so a `#` or `?` in a file name
        # isn't read as the start of the URI's fragment or query.
        mode = "rw" if self.allow_writes else "ro"
        uri = f"{Path(dsn).resolve().as_uri()}?mode={mode}"
        # For sqlite3 the timeout is how long to wait on a file another
        # process has locked. The connection only works on the thread that
        # opened it, which is fine while DbAdapter calls the dialect on the
        # event-loop thread; moving those calls to asyncio.to_thread would
        # need check_same_thread=False here.
        return sqlite3.connect(uri, uri=True, timeout=timeout_seconds)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        # Names starting with "sqlite_" are SQLite's own tables. `_` is a
        # LIKE wildcard, hence the ESCAPE: without it a table called
        # "sqlitedata" would be left out too.
        sql = (
            f"SELECT name FROM {self.qualify('sqlite_master', db_schema)} "  # nosec B608 - identifiers are quoted/allowlisted; values are bound parameters
            "WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
            "ORDER BY name"
        )
        return [r[0] for r in conn.execute(sql).fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        # table_xinfo, since table_info leaves generated columns out. The
        # function form takes the table (and schema) as bound parameters.
        # `hidden` is 1 for a virtual table's internal columns, which aren't
        # data and are skipped, and 2 or 3 for a generated column, which
        # SQLite fills in itself and so is reported as having a default.
        sql = 'SELECT name, type, "notnull", dflt_value, hidden FROM pragma_table_xinfo(:table'
        params = {"table": table}
        if db_schema:
            sql += ", :schema"
            params["schema"] = db_schema
        rows = conn.execute(sql + ")", params).fetchall()
        return [
            ColumnInfo(
                name=name,
                sql_type=_sqlite_base_type(declared),
                nullable=not notnull,
                has_default=default is not None or hidden in (2, 3),
            )
            for name, declared, notnull, default, hidden in rows
            if hidden != 1
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        raise NotImplementedError("SQLite has no stored procedures or functions to introspect.")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_suffix(sql, "LIMIT {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            rows = self._rows_from_cursor(conn.execute(sql, params))
            conn.commit()
        except Exception:
            # sqlite3 opens a transaction before a write and leaves it open
            # when the statement fails, which keeps the file locked against
            # every other writer for as long as this connection is cached.
            conn.rollback()
            raise
        return rows


class MySqlDialect(DbDialect):
    """MySQL or MariaDB through PyMySQL. The DSN is a URL,
    `mysql://user:password@host:3306/database`, and "schema" means a
    database here: left out, it is the one the DSN names.

    Unless the adapter allows writes, the session is set READ ONLY when it
    opens, so the server itself refuses anything that would change data or
    schema -- a named query that writes without being marked `write: true`
    included. Each statement commits on its own (autocommit), so a failed
    one releases its locks straight away instead of holding them for as
    long as the adapter caches the connection."""

    name = "mysql"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pymysql

        kwargs = _mysql_connect_args(dsn)
        if not self.allow_writes:
            kwargs["init_command"] = "SET SESSION TRANSACTION READ ONLY"
        return pymysql.connect(**kwargs, autocommit=True, connect_timeout=timeout_seconds)

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        # MariaDB reports a system-versioned table as 'SYSTEM VERSIONED'
        # rather than 'BASE TABLE'; it is still an ordinary table to read.
        sql = (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = COALESCE(%(schema)s, DATABASE()) "
            "AND table_type IN ('BASE TABLE', 'SYSTEM VERSIONED') "
            "ORDER BY table_name"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": db_schema})
            return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        # A generated column is filled in by the server, like SQLite's, so
        # it counts as having a default, and so does AUTO_INCREMENT (as a
        # Postgres serial does, through its nextval() default). MariaDB
        # reports "no default" on a nullable column as the text NULL (and
        # quotes real string defaults), where MySQL has SQL NULL.
        sql = (
            "SELECT column_name, data_type, is_nullable, column_default, extra "
            "FROM information_schema.columns "
            "WHERE table_schema = COALESCE(%(schema)s, DATABASE()) AND table_name = %(table)s "
            "ORDER BY ordinal_position"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": db_schema, "table": table})
            rows = cur.fetchall()
        columns = []
        for name, data_type, is_nullable, default, extra in rows:
            nullable = is_nullable == "YES"
            extra = (extra or "").lower()
            has_default = (
                (default is not None and not (nullable and default == "NULL"))
                or "auto_increment" in extra
                or " generated" in extra
            )
            columns.append(ColumnInfo(name=name, sql_type=data_type, nullable=nullable, has_default=has_default))
        return columns

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        # A function's return value is a parameter row with no name
        # (ordinal 0); _group_procedure_rows leaves it out.
        sql = (
            "SELECT r.routine_name, r.routine_type, p.parameter_name, p.data_type, p.parameter_mode "
            "FROM information_schema.routines r "
            "LEFT JOIN information_schema.parameters p "
            "  ON r.specific_name = p.specific_name AND r.routine_schema = p.specific_schema "
            "WHERE r.routine_schema = COALESCE(%(schema)s, DATABASE()) "
            "  AND r.routine_type IN ('PROCEDURE', 'FUNCTION') "
            "ORDER BY r.routine_name, p.ordinal_position"
        )
        with conn.cursor() as cur:
            cur.execute(sql, {"schema": db_schema})
            rows = cur.fetchall()
        return self._group_procedure_rows(rows, kind_of=lambda t: "function" if t == "FUNCTION" else "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_suffix(sql, "LIMIT {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # PyMySQL fills placeholders in with Python's % operator, so a
        # literal `%` (a LIKE pattern) is doubled first.
        translated = _PARAM_TOKEN.sub(lambda m: f"%({m.group(1)})s", sql.replace("%", "%%"))
        with conn.cursor() as cur:
            cur.execute(translated, params)
            return self._rows_from_cursor(cur)

    def quote_ident(self, identifier: str) -> str:
        return "`" + identifier.replace("`", "``") + "`"


# The DSN's query string may set these, and nothing else: a typo is an
# error instead of a silently unverified connection.
_MYSQL_DSN_OPTIONS = ("ssl_ca", "ssl_cert", "ssl_key", "ssl_verify_identity")


def _mysql_connect_args(dsn: str) -> dict[str, Any]:
    """PyMySQL takes keyword arguments, not a connection string, so the
    DSN is a URL: `mysql://user:password@host:port/database?ssl_ca=...`
    (`mariadb://` works too). With ssl_ca the server's certificate must
    chain to that CA and its host name must match (ssl_verify_identity=false
    opts out of the name check). ssl_cert, ssl_key and ssl_verify_identity
    need ssl_ca. User, password and database are
    percent-decoded. Error messages never quote the DSN: it holds the
    password."""
    from urllib.parse import parse_qsl, unquote, urlsplit

    url = urlsplit(dsn)
    if url.scheme not in ("mysql", "mariadb"):
        raise ValueError("A MySQL DSN is a URL starting with mysql:// (or mariadb://).")
    try:
        port = url.port or 3306
    except ValueError:
        raise ValueError("The MySQL DSN's port is not a number.") from None
    kwargs: dict[str, Any] = {
        "host": url.hostname or "localhost",
        "port": port,
        "user": unquote(url.username) if url.username else None,
        "password": unquote(url.password) if url.password else "",
        "database": unquote(url.path.lstrip("/")) or None,
    }
    for key, value in parse_qsl(url.query, keep_blank_values=True):
        if key not in _MYSQL_DSN_OPTIONS:
            raise ValueError(
                f"Unknown option '{key}' in the MySQL DSN; it takes {', '.join(_MYSQL_DSN_OPTIONS)}."
            )
        if key == "ssl_verify_identity":
            if value.lower() not in ("true", "false"):
                raise ValueError("ssl_verify_identity in the MySQL DSN is true or false.")
            kwargs[key] = value.lower() == "true"
        else:
            kwargs[key] = value
    if not kwargs.get("ssl_ca"):
        # Without a CA PyMySQL turns both certificate checks off, so these
        # options would look like protection while checking nothing.
        for key in ("ssl_cert", "ssl_key", "ssl_verify_identity"):
            if key in kwargs:
                raise ValueError(f"{key} in the MySQL DSN needs ssl_ca as well; without a CA nothing is verified.")
    else:
        # PyMySQL doesn't check the server's certificate or host name
        # unless asked to; check both unless the DSN opts out of the name.
        kwargs["ssl_verify_cert"] = True
        kwargs.setdefault("ssl_verify_identity", True)
    return kwargs


def _sqlanywhere_connect_args(dsn: str) -> dict[str, str]:
    """Turn a SQL Anywhere connection string into ``sqlanydb`` kwargs.

    sqlanydb only accepts one keyword per connection parameter and joins the
    keywords itself. A bare value is a configured data-source name. Full
    connection strings may protect semicolons inside parentheses, braces, or
    quotes; only top-level semicolons separate parameters.
    """
    dsn = dsn.strip()
    if not dsn:
        raise ValueError("The SQL Anywhere DSN must not be empty.")
    if "=" not in dsn:
        return {"DSN": dsn}

    parts: list[str] = []
    start = 0
    parens = braces = 0
    quote: str | None = None
    for index, char in enumerate(dsn):
        if quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "(":
            parens += 1
        elif char == ")":
            parens = max(0, parens - 1)
        elif char == "{":
            braces += 1
        elif char == "}":
            braces = max(0, braces - 1)
        elif char == ";" and parens == 0 and braces == 0:
            parts.append(dsn[start:index])
            start = index + 1
    parts.append(dsn[start:])

    kwargs: dict[str, str] = {}
    seen: set[str] = set()
    for part in parts:
        if not part.strip():
            continue
        key, separator, value = part.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError("A SQL Anywhere DSN must contain semicolon-separated key=value parameters.")
        folded = key.casefold()
        if folded in seen:
            raise ValueError(f"The SQL Anywhere DSN contains '{key}' more than once.")
        seen.add(folded)
        kwargs[key] = value.strip()
    if not kwargs:
        raise ValueError("The SQL Anywhere DSN must contain at least one connection parameter.")
    return kwargs


def _pg_escape_percent(text: str) -> str:
    return text.replace("%", "%%")


def _pg_bind_value(sql_type: str, value: Any) -> Any:
    """Postgres picks the procedure to call from the bound values' types,
    without the assignment casts an INSERT would get, so a mismatch reads
    as "procedure ... does not exist". psycopg binds a Python float as
    double precision, which doesn't cast implicitly to numeric or real,
    and can't bind a dict at all. Those cases are bound as the parameter's
    own type instead (psycopg is only imported for the ones that need it)."""
    sql_type = sql_type.strip().lower()
    if isinstance(value, float) and sql_type in ("numeric", "decimal"):
        return Decimal(repr(value))
    if isinstance(value, float) and sql_type == "real":
        from psycopg.types.numeric import Float4

        return Float4(value)
    if isinstance(value, (dict, list)) and sql_type in ("json", "jsonb"):
        from psycopg.types.json import Json, Jsonb

        return Jsonb(value) if sql_type == "jsonb" else Json(value)
    return value


def _sqlite_base_type(declared: str | None) -> str:
    """SQLite reports a column's type as it was declared, length included
    (`VARCHAR(20)`, `DECIMAL(10, 2)`). The other catalogs report the bare
    name, which is what sql_to_jsonschema matches on."""
    return re.sub(r"\s*\(.*?\)", "", declared or "").strip()


class OpenEdgeDialect(DbDialect):
    """Progress OpenEdge SQL-92 via pyodbc; default owner is PUB."""

    name = "openedge"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pyodbc

        return pyodbc.connect(dsn, timeout=int(timeout_seconds))

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        sql = (
            "SELECT TBL FROM SYSPROGRESS.SYSTABLES "
            "WHERE OWNER = ? AND TBLTYPE = 'T' "
            "ORDER BY TBL"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema or "PUB",))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            "SELECT COL, COLTYPE, NULLFLAG, DFLT_VALUE "
            "FROM SYSPROGRESS.SYSCOLUMNS "
            "WHERE TBL = ? AND OWNER = ? "
            "ORDER BY ID"
        )
        cur = conn.cursor()
        cur.execute(sql, (table, db_schema or "PUB"))
        rows = cur.fetchall()
        return [
            ColumnInfo(
                name=r[0],
                sql_type=r[1],
                nullable=(r[2] == "Y"),
                has_default=r[3] is not None,
            )
            for r in rows
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        raise NotImplementedError("OpenEdge stored-procedure introspection is not supported.")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._execute_positional(conn, sql, params)


class SybaseAseDialect(DbDialect):
    """SAP Adaptive Server Enterprise (Sybase ASE) through the optional
    ``pyodbc`` driver. The DSN is an ODBC connection string for the SAP ASE
    ODBC driver (or an equivalent FreeTDS driver)."""

    name = "sybase"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pyodbc

        return pyodbc.connect(dsn, timeout=int(timeout_seconds))

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        # In ASE a schema is an object owner. Default to the connecting
        # user, the way unqualified object names resolve.
        sql = (
            "SELECT o.name FROM sysobjects o "
            "JOIN sysusers u ON o.uid = u.uid "
            "WHERE o.type = 'U' "
            "  AND u.name = COALESCE(CAST(? AS varchar(128)), user_name()) "
            "ORDER BY o.name"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        sql = (
            "SELECT c.name, t.name, c.status, c.cdefault "
            "FROM syscolumns c "
            "JOIN sysobjects o ON c.id = o.id "
            "JOIN sysusers u ON o.uid = u.uid "
            "JOIN systypes t ON c.usertype = t.usertype "
            "WHERE o.type = 'U' AND c.number = 0 AND o.name = ? "
            "  AND u.name = COALESCE(CAST(? AS varchar(128)), user_name()) "
            "ORDER BY c.colid"
        )
        cur = conn.cursor()
        cur.execute(sql, (table, db_schema))
        rows = cur.fetchall()
        if not rows:
            return []
        primary_keys = self._primary_key_columns(cur, table, db_schema)
        return [
            ColumnInfo(
                name=name,
                sql_type=sql_type,
                nullable=bool((status or 0) & 8),
                has_default=(default_id not in (None, 0)) or bool((status or 0) & 128),
                primary_key=name in primary_keys,
            )
            for name, sql_type, status, default_id in rows
        ]

    @staticmethod
    def _primary_key_columns(cur: Any, table: str, db_schema: str | None) -> set[str]:
        # sysindexes.status bit 2048 marks the primary-key index, and
        # index_col() names each key column. syskeys is not used because
        # ASE only fills it through sp_primarykey, not declared constraints.
        cur.execute(
            "SELECT i.indid, i.keycnt, u.uid "
            "FROM sysindexes i "
            "JOIN sysobjects o ON i.id = o.id "
            "JOIN sysusers u ON o.uid = u.uid "
            "WHERE o.type = 'U' AND o.name = ? AND (i.status & 2048) <> 0 "
            "  AND u.name = COALESCE(CAST(? AS varchar(128)), user_name())",
            (table, db_schema),
        )
        names: set[str] = set()
        for indid, keycnt, owner_uid in cur.fetchall():
            if keycnt is None:
                continue
            for key_number in range(1, min(int(keycnt), 32) + 1):
                cur.execute(
                    "SELECT index_col(?, ?, ?, ?)",
                    (table, indid, key_number, owner_uid),
                )
                for (name,) in cur.fetchall():
                    if name:
                        names.add(name)
        return names

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        # Procedures store their parameters as syscolumns rows in group 1.
        # status2 = 2 marks a T-SQL OUTPUT parameter, which can also take an
        # input value, so it is exposed as INOUT.
        sql = (
            "SELECT o.name, 'PROCEDURE', c.name, t.name, "
            "  CASE WHEN c.status2 = 2 THEN 'INOUT' ELSE 'IN' END "
            "FROM sysobjects o "
            "JOIN sysusers u ON o.uid = u.uid "
            "LEFT JOIN syscolumns c ON c.id = o.id AND c.number = 1 "
            "LEFT JOIN systypes t ON c.usertype = t.usertype "
            "WHERE o.type = 'P' "
            "  AND u.name = COALESCE(CAST(? AS varchar(128)), user_name()) "
            "ORDER BY o.name, c.colid"
        )
        cur = conn.cursor()
        cur.execute(sql, (db_schema,))
        return self._group_procedure_rows(cur.fetchall(), kind_of=lambda _: "procedure")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "TOP {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._execute_positional(conn, sql, params)

    def quote_ident(self, identifier: str) -> str:
        # Bracketed identifiers work regardless of the session's
        # quoted_identifier setting, which is off by default in ASE.
        return "[" + identifier.replace("]", "]]") + "]"


# syscolumns.coltype % 256 -> type name. Codes 40 and 41 are opaque types
# (LVARCHAR, BLOB, CLOB and the like); for those the real name
# is in sysxtdtypes. Anything not listed here is passed through as its code.
_INFORMIX_COLUMN_TYPES: dict[int, str] = {
    0: "CHAR",
    1: "SMALLINT",
    2: "INTEGER",
    3: "FLOAT",
    4: "SMALLFLOAT",
    5: "DECIMAL",
    6: "SERIAL",
    7: "DATE",
    8: "MONEY",
    10: "DATETIME",
    11: "BYTE",
    12: "TEXT",
    13: "VARCHAR",
    14: "INTERVAL",
    15: "NCHAR",
    16: "NVARCHAR",
    17: "INT8",
    18: "SERIAL8",
    19: "SET",
    20: "MULTISET",
    21: "LIST",
    22: "ROW",
    23: "COLLECTION",
    43: "LVARCHAR",
    45: "BOOLEAN",
    52: "BIGINT",
    53: "BIGSERIAL",
}
_INFORMIX_OPAQUE_TYPES = (40, 41)
_INFORMIX_SERIAL_TYPES = (6, 18, 53)
_INFORMIX_NOT_NULL = 256


def _informix_type_name(coltype: int, extended_name: str | None) -> str:
    base = coltype % 256
    if base in _INFORMIX_OPAQUE_TYPES and extended_name and extended_name.strip():
        return extended_name.strip().upper()
    return _INFORMIX_COLUMN_TYPES.get(base, str(base))


def _informix_connection_string(dsn: str) -> str:
    """The DSN with DELIMIDENT=y added (replacing any DELIMIDENT already in
    it). A value with no `=` is taken as a data-source name."""
    if "=" not in dsn:
        dsn = f"DSN={dsn}"
    parts = [
        part for part in _split_odbc_connection_string(dsn)
        if part.partition("=")[0].strip().casefold() != "delimident"
    ]
    parts.append("DELIMIDENT=y")
    return ";".join(parts)


class InformixDialect(DbDialect):
    """IBM Informix through ``pyodbc`` and IBM's Informix ODBC driver
    (from the Client SDK). The DSN is an ODBC connection string or a
    data-source name.

    Identifiers are double-quoted. Informix only reads "name" as an
    identifier when DELIMIDENT is on, so connect() always turns it on. The
    side effect is that a named query has to use single quotes for string
    literals, since "open" would now mean a column called open.

    A schema here is the table owner. Left out, it's the connecting user."""

    name = "informix"

    def connect(self, dsn: str, timeout_seconds: float) -> Any:
        import pyodbc

        # Autocommit, because a database created without logging has no
        # transactions and refuses a commit.
        return pyodbc.connect(
            _informix_connection_string(dsn), timeout=max(1, int(timeout_seconds)), autocommit=True
        )

    @staticmethod
    def _table_filter(table: str | None, db_schema: str | None) -> tuple[str, tuple]:
        # owner is CHAR(32), so it comes back padded with spaces. Two SQL
        # forms instead of COALESCE(?, USER) so the driver never has to bind
        # a NULL it can't type.
        sql = "t.tabid >= 100 AND t.tabtype = 'T'"
        params: tuple = ()
        if table is not None:
            sql += " AND t.tabname = ?"
            params += (table,)
        if db_schema:
            sql += " AND TRIM(t.owner) = ?"
            params += (db_schema,)
        else:
            sql += " AND TRIM(t.owner) = USER"
        return sql, params

    def list_tables(self, conn: Any, db_schema: str | None) -> list[str]:
        where, params = self._table_filter(None, db_schema)
        cur = conn.cursor()
        cur.execute(f"SELECT t.tabname FROM systables t WHERE {where} ORDER BY t.tabname", params)
        return [r[0] for r in cur.fetchall()]

    def introspect_columns(self, conn: Any, table: str, db_schema: str | None) -> list[ColumnInfo]:
        where, params = self._table_filter(table, db_schema)
        cur = conn.cursor()

        cur.execute(
            "SELECT c.colno, c.colname, c.coltype, x.name "
            "FROM syscolumns c "
            "JOIN systables t ON t.tabid = c.tabid "
            "LEFT JOIN sysxtdtypes x ON x.extended_id = c.extended_id AND c.extended_id > 0 "
            f"WHERE {where} "
            "ORDER BY c.colno",
            params,
        )
        columns = cur.fetchall()
        if not columns:
            return []

        cur.execute(
            "SELECT d.colno FROM sysdefaults d "
            "JOIN systables t ON t.tabid = d.tabid "
            f"WHERE {where}",
            params,
        )
        with_default = {r[0] for r in cur.fetchall()}

        # There's no key-column view. The primary key's index lists its
        # columns as numbers in part1..part16 (negative when the column is
        # descending, 0 for an unused slot), which match syscolumns.colno.
        parts = ", ".join(f"i.part{n}" for n in range(1, 17))
        cur.execute(
            f"SELECT {parts} FROM sysconstraints k "
            "JOIN sysindexes i ON i.idxname = k.idxname AND i.tabid = k.tabid "
            "JOIN systables t ON t.tabid = k.tabid "
            f"WHERE k.constrtype = 'P' AND {where}",
            params,
        )
        key_columns = {abs(p) for row in cur.fetchall() for p in row if p}

        return [
            ColumnInfo(
                name=name,
                sql_type=_informix_type_name(coltype, extended_name),
                nullable=not coltype & _INFORMIX_NOT_NULL,
                has_default=colno in with_default or coltype % 256 in _INFORMIX_SERIAL_TYPES,
                primary_key=colno in key_columns,
            )
            for colno, name, coltype, extended_name in columns
        ]

    def introspect_stored_procedures(self, conn: Any, db_schema: str | None) -> list[ProcedureInfo]:
        raise NotImplementedError("Informix SPL routine introspection is not supported yet.")

    def limit_select(self, sql: str, row_limit: int) -> str:
        return _select_with_prefix(sql, "FIRST {n}", row_limit)

    def execute_named(self, conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order: list[str] = []

        def _replace(match: re.Match) -> str:
            order.append(match.group(1))
            return "?"

        translated = _PARAM_TOKEN.sub(_replace, sql)
        cur = conn.cursor()
        cur.execute(translated, [params[name] for name in order])
        # No commit(): the connection is in autocommit mode (see connect()).
        return self._rows_from_cursor(cur)


_DIALECTS: dict[str, type[DbDialect]] = {
    "postgres": PostgresDialect,
    "mssql": SqlServerDialect,
    "access": AccessDialect,
    "db2": Db2Dialect,
    "teradata": TeradataDialect,
    "firebird": FirebirdDialect,
    "sqlanywhere": SqlAnywhereDialect,
    "oracle": OracleDialect,
    "sqlite": SqliteDialect,
    "mysql": MySqlDialect,
    "openedge": OpenEdgeDialect,
    "sybase": SybaseAseDialect,
    "informix": InformixDialect,
}


def build_dialect(name: str, allow_writes: bool = False) -> DbDialect:
    cls = _DIALECTS.get(name)
    if cls is None:
        raise ValueError(f"Unknown DB dialect: '{name}'")
    return cls(allow_writes=allow_writes)
