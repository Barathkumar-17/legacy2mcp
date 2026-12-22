"""The "How risk is decided" table in docs/analyze.md must match
analysis/risk/rules.py: one row per side-effect kind and op."""

from __future__ import annotations

from pathlib import Path

from legacy2mcp.analysis.model import SIDE_EFFECT_KINDS, SideEffect
from legacy2mcp.analysis.risk import rules

DOCS = Path(__file__).resolve().parent.parent / "docs" / "analyze.md"
OPS = ("read", "write", "unknown")
LEVEL_LABELS = {
    rules.READ_ONLY: "read-only",
    rules.LOW: "low-risk write",
    rules.HIGH: "high-risk write",
}


def _effect(kind: str, op: str) -> SideEffect:
    detail = {
        "db": "orders",
        "http_out": "https://api.example.com/orders",
        "payment": "stripe",
        "queue": "jobs",
        "file": "out.csv",
    }.get(kind, "")
    verb = {"db": "insert", "file": "open"}.get(kind, "x")
    return SideEffect(kind=kind, op=op, call="lib.call", line=1, detail=detail, verb=verb)


def _table_rows() -> list[tuple[str, str, str, str]]:
    text = DOCS.read_text(encoding="utf-8")
    start = text.index("### How risk is decided")
    section = text[start:].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 4 or cells[0] in {"Kind", "---"}:
            continue
        rows.append((cells[0].strip("`"), cells[1].strip("`"), cells[2], cells[3]))
    return rows


def test_risk_table_has_one_row_per_side_effect_kind_and_op():
    rows = _table_rows()
    assert len(rows) == len(SIDE_EFFECT_KINDS) * len(OPS)
    assert {(kind, op) for kind, op, _, _ in rows} == {
        (kind, op) for kind in SIDE_EFFECT_KINDS for op in OPS
    }
    assert all(rule for _, _, _, rule in rows)


def test_risk_table_levels_match_the_rules():
    rows = _table_rows()
    expected = {
        (kind, op): LEVEL_LABELS[rules.classify_effect(_effect(kind, op))[0]]
        for kind in SIDE_EFFECT_KINDS
        for op in OPS
    }
    assert {(kind, op): risk for kind, op, risk, _ in rows} == expected
