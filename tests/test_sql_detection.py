"""Regression tests for content-based Oracle SQL detection."""

import pytest

from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.sql_detection import is_oracle_sql
from legacy2mcp.analysis.walk import walk


@pytest.mark.parametrize(
    "source",
    [
        "CREATE OR REPLACE PACKAGE billing AS END billing;",
        "CREATE PROCEDURE p AS BEGIN NULL; END;\n/",
        "BEGIN DBMS_JOB.SUBMIT(1); END;",
        "BEGIN ORDS.DEFINE_MODULE('billing', '/billing/'); END;",
        "BEGIN UTL_HTTP.REQUEST('example'); END;",
        "BEGIN NULL; END;\n/",
    ],
)
def test_detects_oracle_sql(source):
    assert is_oracle_sql(source)


@pytest.mark.parametrize(
    "source",
    [
        "CREATE FUNCTION f() RETURNS int AS $$ "
        "BEGIN RETURN 1; END; $$ LANGUAGE plpgsql;",
        "CREATE PROCEDURE p AS BEGIN SELECT 1; END;\nGO",
        "DELIMITER //\nCREATE PROCEDURE p() BEGIN SELECT 1; END//",
        "SELECT * FROM customers;",
        "-- DBMS_JOB.SUBMIT(1);\nSELECT 1;",
        "/* CREATE PACKAGE billing AS */ SELECT 1;",
        "SELECT 'CREATE PACKAGE billing';",
        "SELECT q'[it's DBMS_JOB.SUBMIT(1)]' FROM dual;",
        "SELECT nq'{it's ORDS.DEFINE_MODULE(1)}' FROM dual;",
        "SELECT $tag$ UTL_HTTP.REQUEST(1) $tag$;",
        "SELECT $a$ $b$ UTL_HTTP.REQUEST(1) $a$;",
        "",
    ],
)
def test_rejects_non_oracle_sql(source):
    assert not is_oracle_sql(source)


@pytest.mark.parametrize("extension", [".pks", ".pkb", ".prc", ".fnc"])
def test_explicit_plsql_extensions(tmp_path, extension):
    path = tmp_path / f"billing{extension}"
    path.write_text("invalid source", encoding="utf-8")

    result = walk(tmp_path)

    assert len(result.files) == 1
    assert result.files[0].language == "plsql"


def test_non_oracle_sql_is_silently_skipped(tmp_path):
    sources = {
        "postgres.sql": (
            "CREATE FUNCTION f() RETURNS int AS $$ "
            "BEGIN RETURN 1; END; $$ LANGUAGE plpgsql;"
        ),
        "tsql.sql": (
            "CREATE PROCEDURE p AS BEGIN SELECT 1; END;\nGO"
        ),
        "mysql.sql": (
            "DELIMITER //\nCREATE PROCEDURE p() "
            "BEGIN SELECT 1; END//"
        ),
        "ordinary.sql": "SELECT * FROM customers;",
    }

    for name, source in sources.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    result = run_analysis(tmp_path)

    assert result.scan.included_files == 0
    assert not result.modules
    assert not result.entry_points
    assert not result.flows
    assert not result.scan.notes
    assert "plsql" not in result.summary.frameworks


def test_mixed_sql_repository(tmp_path):
    (tmp_path / "oracle.sql").write_text(
        "CREATE PROCEDURE billing AS BEGIN NULL; END;\n/",
        encoding="utf-8",
    )
    (tmp_path / "postgres.sql").write_text(
        "CREATE FUNCTION f() RETURNS int AS $$ "
        "BEGIN RETURN 1; END; $$ LANGUAGE plpgsql;",
        encoding="utf-8",
    )

    result = run_analysis(tmp_path)

    assert result.scan.included_files == 1
    assert len(result.modules) == 1
    assert result.modules[0].path == "oracle.sql"
    assert result.modules[0].parse_error is None
    assert len(result.entry_points) == 1
    assert result.entry_points[0].kind == "stored_procedure"
    assert "plsql" in result.summary.frameworks


def test_comment_only_sql_is_skipped(tmp_path):
    (tmp_path / "example.sql").write_text(
        "-- Oracle SQL",
        encoding="utf-8",
    )

    result = walk(tmp_path)

    assert not result.files
