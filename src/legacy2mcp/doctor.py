"""`legacy2mcp doctor`: check the install and say exactly how to fix what's missing.

Every check returns a Check with a status ("ok", "warn", "fail") and, when
something is missing, the one command that fixes it. Only core problems are
"fail"; optional extras are "warn" so a fresh install doesn't look broken.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass

MIN_PYTHON = (3, 10)

# import name -> pip requirement, for what every install needs.
CORE_MODULES = {
    "mcp": "mcp",
    "zeep": "zeep",
    "jsonschema": "jsonschema",
    "pydantic": "pydantic",
    "yaml": "PyYAML",
    "requests": "requests",
}

# The `analyze` extra: whole-codebase analysis.
ANALYZE_MODULES = {
    "pathspec": "pathspec",
    "tree_sitter": "tree-sitter",
    "tree_sitter_javascript": "tree-sitter-javascript",
    "tree_sitter_typescript": "tree-sitter-typescript",
    "tree_sitter_java": "tree-sitter-java",
    "tree_sitter_kotlin": "tree-sitter-kotlin",
    "defusedxml": "defusedxml",
}

# extra name -> import name of its driver. Only needed for that database.
# The ODBC-based dialects share one driver package, so they share one entry.
DB_DRIVERS = {
    "db-postgres": "psycopg",
    "db-mssql / db-access / db-openedge / db-sybase": "pyodbc",
    "db-oracle": "oracledb",
    "db-mysql": "pymysql",
    "db-db2": "ibm_db",
    "db-firebird": "firebird.driver",
    "db-sqlanywhere": "sqlanydb",
    "db-teradata": "teradatasql",
}

AI_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    fix: str | None = None


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def check_python(version: tuple[int, int] | None = None) -> Check:
    v = version or (sys.version_info.major, sys.version_info.minor)
    label = f"{v[0]}.{v[1]}"
    if v >= MIN_PYTHON:
        return Check("Python", "ok", label)
    return Check(
        "Python",
        "fail",
        f"{label} is too old (need {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+)",
        f"install Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer",
    )


def check_core() -> Check:
    missing = [pip for mod, pip in CORE_MODULES.items() if not _has_module(mod)]
    if not missing:
        return Check("Core", "ok", "MCP server, SOAP, REST and config support installed")
    return Check("Core", "fail", f"missing: {', '.join(missing)}", "pip install --upgrade legacy2mcp")


def check_analyze() -> Check:
    missing = [pip for mod, pip in ANALYZE_MODULES.items() if not _has_module(mod)]
    if not missing:
        return Check("Codebase analysis", "ok", "`analyze` ready (Python, JS/TS, Java, Kotlin)")
    return Check(
        "Codebase analysis",
        "warn",
        f"`analyze` not ready, missing: {', '.join(missing)}",
        "pip install 'legacy2mcp[analyze]'",
    )


def check_db_drivers() -> list[Check]:
    found = [extra for extra, mod in DB_DRIVERS.items() if _has_module(mod)]
    if found:
        return [Check("Database drivers", "ok", "installed: " + ", ".join(found))]
    return [
        Check(
            "Database drivers",
            "warn",
            "none installed (only needed to expose a database)",
            "pip install 'legacy2mcp[db-postgres]'  (or db-mysql, db-oracle, db-mssql, ...)",
        )
    ]


def check_ai_key(environ: dict[str, str] | None = None) -> Check:
    env = os.environ if environ is None else environ
    present = [v for v in AI_KEY_VARS if env.get(v)]
    if present:
        return Check("AI enrichment (optional)", "ok", f"{present[0]} is set")
    return Check(
        "AI enrichment (optional)",
        "ok",
        "no API key set; everything works offline, AI enrichment is simply off",
    )


def check_config(path: str) -> Check:
    from legacy2mcp.config import ConfigError, load_config

    try:
        load_config(path)
    except ConfigError as exc:
        return Check("Config", "fail", f"{path}: {exc}", "fix the line above, then re-run `legacy2mcp doctor --config " + path + "`")
    except OSError as exc:
        return Check("Config", "fail", f"{path}: {exc}", "check the path")
    return Check("Config", "ok", f"{path} loads and validates")


def run_checks(config: str | None = None) -> list[Check]:
    checks = [check_python(), check_core(), check_analyze(), *check_db_drivers(), check_ai_key()]
    if config:
        checks.append(check_config(config))
    return checks


_MARK = {"ok": "[ok]  ", "warn": "[warn]", "fail": "[FAIL]"}


def render(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        lines.append(f"{_MARK[c.status]} {c.name}: {c.detail}")
        if c.fix and c.status != "ok":
            lines.append(f"       fix: {c.fix}")
    failed = sum(c.status == "fail" for c in checks)
    warned = sum(c.status == "warn" for c in checks)
    if failed:
        lines.append(f"\n{failed} problem(s) to fix before legacy2mcp will work.")
    elif warned:
        lines.append("\nReady. The warnings above are optional extras; install one only if you need it.")
    else:
        lines.append("\nAll good. Try `legacy2mcp start`.")
    return "\n".join(lines)


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == "fail" for c in checks) else 0
