"""
Stage 1 of `legacy2mcp analyze`: decide which files are in scope.

Respects every `.gitignore` in the tree (each scoped to its own directory,
like git), a `.legacy2mcpignore` at the root (same syntax, for things you
track in git but don't want analyzed), `--exclude` patterns, and a small
built-in list of directories that are never application code. Every file
left out is counted under a reason, so the report can say exactly what was
and wasn't scanned.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from legacy2mcp.analysis.sql_detection import is_oracle_sql

try:
    import pathspec
except ImportError:  # pragma: no cover - exercised only without the extra installed
    pathspec = None

LANGUAGE_BY_EXT = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".pks": "plsql",
    ".pkb": "plsql",
    ".sql": "plsql",
    ".prc": "plsql",
    ".fnc": "plsql",
    ".ex": "elixir",
    ".exs": "elixir",
    ".scala": "scala",
    ".sbt": "scala",
    ".rb": "ruby",
    ".rake": "ruby",
    ".pl": "perl",
    ".pm": "perl",
    ".cgi": "perl",
    ".cfm": "cfml",
    ".cfc": "cfml",
}

# Files with no extension that are still source: Play's route table lives at
# `conf/routes` (and `conf/<name>.routes` for an included table).
LANGUAGE_BY_NAME = {"routes": "play_routes"}
ROUTE_TABLE_SUFFIX = ".routes"
ROUTE_TABLE_DIRS = {"conf"}

# Never application code, whatever the ignore files say.
DEFAULT_EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "venv", ".venv", "env", "__pycache__",
    "site-packages", "dist", "build", ".next", ".nuxt", ".tox", ".nox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "coverage", ".idea", ".vscode", "vendor",
    "bower_components", ".turbo", ".cache", "out", "target", ".gradle",
}
TEST_DIRS = {"tests", "test", "__tests__", "spec", "e2e"}
MIGRATION_DIRS = {"migrations", "alembic"}
MAX_FILE_BYTES = 1_000_000

# Languages whose files are commonly written in a Windows code page rather than
# UTF-8: a ColdFusion page or component authored on a Windows box is usually
# Windows-1252, and read as UTF-8 its accented text comes out as replacement
# characters, which hides the path or table it was written in.
WINDOWS_1252_LANGUAGES = {"cfml"}


def read_source_text(path: Path, language: str) -> str:
    """A source file as text, decoded the way its language is normally saved.

    UTF-8 first, because that is what a modern file is. A file that is not
    valid UTF-8 is re-read as Windows-1252 for the languages that are saved
    that way, and only a file that is not valid in either is read with
    replacement characters, so one odd byte cannot lose the rest of the file.
    """
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if language in WINDOWS_1252_LANGUAGES:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")

IGNORE_FILE = ".legacy2mcpignore"


class WalkError(Exception):
    pass


@dataclass
class SourceFile:
    path: Path  # absolute
    rel: str  # repo-relative POSIX
    language: str


@dataclass
class WalkResult:
    files: list[SourceFile] = field(default_factory=list)
    excluded: dict[str, int] = field(default_factory=dict)
    ignore_files: list[str] = field(default_factory=list)


def route_table_language(rel: str) -> str | None:
    """The language of a route table with no extension, or None.

    Only a file called `routes` (or `*.routes`) directly inside a `conf`
    directory is one: that is where Play requires it, and guessing wider
    would claim unrelated files."""
    directory, _, name = rel.rpartition("/")
    if not directory or directory.rsplit("/", 1)[-1] not in ROUTE_TABLE_DIRS:
        return None
    if name in LANGUAGE_BY_NAME:
        return LANGUAGE_BY_NAME[name]
    if name.endswith(ROUTE_TABLE_SUFFIX) and len(name) > len(ROUTE_TABLE_SUFFIX):
        return "play_routes"
    return None


def _is_test_file(name: str) -> bool:
    stem = name.split(".", 1)[0]
    return (
        stem.startswith("test_")
        or stem.endswith("_test")
        or ".test." in name
        or ".spec." in name
        or name == "conftest.py"
    )


def _require_pathspec():
    if pathspec is None:
        raise WalkError(
            "`legacy2mcp analyze` needs the 'analyze' extra: pip install \"legacy2mcp[analyze]\""
        )


def _load_spec(path: Path):
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    return pathspec.GitIgnoreSpec.from_lines(lines)


def walk(root: Path, exclude: list[str] | None = None, include_tests: bool = False) -> WalkResult:
    _require_pathspec()
    root = root.resolve()
    if not root.is_dir():
        raise WalkError(f"'{root}' is not a directory.")

    result = WalkResult()

    def bump(reason: str) -> None:
        result.excluded[reason] = result.excluded.get(reason, 0) + 1

    exclude_spec = pathspec.GitIgnoreSpec.from_lines(exclude or [])
    custom_spec = None
    if (root / IGNORE_FILE).is_file():
        custom_spec = _load_spec(root / IGNORE_FILE)
        result.ignore_files.append(IGNORE_FILE)

    # (directory relative to root as POSIX, spec) for every .gitignore seen so far
    gitignores: list[tuple[str, object]] = []

    def git_ignored(rel: str, is_dir: bool) -> bool:
        for base, spec in gitignores:
            if base and not (rel == base or rel.startswith(base + "/")):
                continue
            sub = rel[len(base) + 1:] if base else rel
            if spec.match_file(sub + ("/" if is_dir else "")):  # type: ignore[attr-defined]
                return True
        return False

    def excluded_reason(rel: str, name: str, is_dir: bool) -> str | None:
        if is_dir and name in DEFAULT_EXCLUDED_DIRS:
            return "default_excluded_dir"
        probe = rel + ("/" if is_dir else "")
        if exclude_spec.match_file(probe):
            return "exclude_flag"
        if custom_spec is not None and custom_spec.match_file(probe):
            return "legacy2mcpignore"
        if git_ignored(rel, is_dir):
            return "gitignore"
        if not include_tests and ((is_dir and name in TEST_DIRS) or (not is_dir and _is_test_file(name))):
            return "tests"
        if is_dir and name in MIGRATION_DIRS:
            return "migrations"
        return None

    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        rel_dir = current.relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir

        if ".gitignore" in filenames:
            gitignores.append((rel_dir, _load_spec(current / ".gitignore")))
            result.ignore_files.append(f"{rel_dir}/.gitignore" if rel_dir else ".gitignore")

        kept_dirs = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if (current / d).is_symlink():
                bump("symlink")
                continue
            reason = excluded_reason(rel, d, is_dir=True)
            if reason:
                bump(reason)
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs  # prune in place so os.walk skips excluded trees

        for f in sorted(filenames):
            rel = f"{rel_dir}/{f}" if rel_dir else f
            language = LANGUAGE_BY_EXT.get(Path(f).suffix.lower()) or route_table_language(rel)
            if language is None:
                continue  # not source code; not counted as "excluded"
            full = current / f
            reason = excluded_reason(rel, f, is_dir=False)
            if reason is None and full.is_symlink():
                reason = "symlink"
            if reason is None and f.endswith(".d.ts"):
                reason = "type_declarations"
            if reason is None:
                try:
                    if full.stat().st_size > MAX_FILE_BYTES:
                        reason = "too_large"
                except OSError:  # vanished or unreadable mid-walk
                    reason = "unreadable"
            if reason:
                bump(reason)
                continue
            if full.suffix.lower() == ".sql":
                try:
                    text = full.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    bump("unreadable")
                    continue

                if not is_oracle_sql(text):
                    continue

            result.files.append(SourceFile(path=full, rel=rel, language=language))

    result.files.sort(key=lambda s: s.rel)
    result.ignore_files.sort()
    return result
