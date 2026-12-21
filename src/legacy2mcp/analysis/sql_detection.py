"""Conservative identification of Oracle PL/SQL in generic SQL files."""

from __future__ import annotations

import re

_NON_CODE = re.compile(
    r"--[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|(?P<dollar>\$(?:[a-zA-Z_][a-zA-Z_0-9]*)?\$)"
    r"[\s\S]*?(?P=dollar)"
    r"|(?<![\w$#])(?:nq|q)'(?:"
    r"\[[\s\S]*?\]'"
    r"|\{[\s\S]*?\}'"
    r"|\([\s\S]*?\)'"
    r"|<[\s\S]*?>'"
    r"|(?P<delimiter>[^\s\[\{\(<])"
    r"[\s\S]*?(?P=delimiter)'"
    r")"
    r"|'(?:''|[^'])*'"
    r'|"(?:""|[^"])*"',
    re.IGNORECASE,
)


_PACKAGE = re.compile(
    r"\bcreate\s+(?:or\s+replace\s+)?"
    r"(?:(?:non)?editionable\s+)?package\b",
    re.IGNORECASE,
)

_ORACLE_CALL = re.compile(
    r"\b(?:dbms_[a-z0-9_]+|utl_[a-z0-9_]+|ords|apex_mail)"
    r"\s*\.\s*[a-z_][a-z0-9_]*\s*\(",
    re.IGNORECASE,
)

_BLOCK = re.compile(
    r"\b(?:begin|declare)\b",
    re.IGNORECASE,
)

_BLOCK_END = re.compile(
    r"\bend(?:\s+[a-z_][a-z0-9_$#]*)?\s*;"
    r"\s*^[ \t]*/[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

_OTHER_DIALECT = re.compile(
    r"\blanguage\s+(?:plpgsql|plpython\w*|sql)\b"
    r"|^[ \t]*go(?:[ \t]+\d+)?[ \t]*$"
    r"|^[ \t]*delimiter\b",
    re.IGNORECASE | re.MULTILINE,
)


def _mask_non_code(match: re.Match[str]) -> str:
    """Hide comments and literals while preserving line boundaries."""
    return "".join(
        "\n" if character == "\n" else " "
        for character in match.group()
    )


def is_oracle_sql(text: str) -> bool:
    """Return whether SQL contains recognizable Oracle-specific syntax."""
    code = _NON_CODE.sub(_mask_non_code, text)

    if _OTHER_DIALECT.search(code):
        return False

    if _PACKAGE.search(code):
        return True

    if _ORACLE_CALL.search(code):
        return True

    return bool(
        _BLOCK.search(code) and _BLOCK_END.search(code)
    )
