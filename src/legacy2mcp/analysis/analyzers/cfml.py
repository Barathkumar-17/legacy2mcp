"""ColdFusion (CFML) analyzer for `legacy2mcp analyze`, built on a tag scanner.

CFML has no grammar on PyPI and does not need one: a `.cfm` page or a `.cfc`
component is HTML with `<cf...>` tags, so a scanner that knows tag boundaries,
attribute quoting and both comment styles reads it reliably. The script
dialect (`<cfscript>` blocks, and components written in script syntax) is read
by a second, separate scanner, because a tag scanner cannot see inside it and
a script scanner cannot see the tags around it. Nothing from the scanned repo
is executed, and no ColdFusion server is needed.

Per file it extracts:

- Entry points: every `.cfm` page at its path (ColdFusion serves any page
  under the web root, so the page's own path is its URL); every
  `<cffunction access="remote">` at `/path/File.cfc?method=name`, which is how
  a remote method is called; ColdBox handler actions at `/{handler}/{action}`
  (the framework's default `:handler/:action?` route); and FW/1 controller
  actions at `/index.cfm?action={section}.{item}`.
- Side effects: `<cfquery>` / `queryExecute()` with the SQL verb and table,
  `<cfstoredproc>`, `<cfhttp>`, `<cfmail>`, `<cffile>` / `<cfdirectory>` and
  the `file*()` functions, and `<cflogin>` / `<cfloginuser>` / `<cflogout>` /
  `getAuthUser()`.
- Inputs: `url.x` and `form.x` reads, `<cfparam name="url.x">`, `<cfargument>`,
  ColdBox's `event.getValue()` and FW/1's `rc.x`.
- Calls: `createObject("component", ...)`, `new path.To.Cfc()`, `<cfobject>`,
  `<cfinvoke>` and `<cfinclude>`, qualified through the component path or the
  variable's known type, so a write behind a service object, or in an included
  template, is followed rather than dropped.

A unit of code is one `.cfm` page (the whole file), one `<cffunction>`, or one
script `function`. Everything outside a function in a `.cfc` runs when the
component is created, so it is kept as one function named after the component
instead of being dropped.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import (
    INTERPOLATED_SQL_SUFFIX,
    Class,
    EntryPoint,
    Function,
    Module,
    Param,
    SideEffect,
)
from legacy2mcp.analysis.walk import SourceFile

PAGE_SUFFIX = ".cfm"
COMPONENT_SUFFIX = ".cfc"

# Tags whose text between `<tag` and `>` is an expression, not attributes.
_EXPRESSION_TAGS = {"cfset", "cfreturn"}
# Tags that open a branch. A `getAuthUser()` inside a branch that tests
# `isUserLoggedIn()` is the logged-in side of a question, not a gate.
_BRANCH_TAGS = {"cfif", "cfelseif", "cfwhile"}

# A `<cflogin>` block runs only for a caller who is not logged in, so a
# redirect, abort or throw inside it is the login gate. These tags are what
# make that block a check rather than a branch that merely renders something.
_GUARD_TAGS = {"cflocation", "cfabort", "cfthrow"}

# ColdBox reserves these handler methods for the framework itself.
_COLDBOX_LIFECYCLE = {"onmissingaction", "aroundhandler", "prehandler", "posthandler"}
# FW/1 calls these around every action in a section.
_FW1_LIFECYCLE = {"before", "after", "init", "setupview"}

_HTTP_READ_METHODS = {"get", "head"}
_HTTP_WRITE_METHODS = {"post", "put", "patch", "delete"}
_FILE_WRITE_ACTIONS = {"write", "append", "delete", "upload", "move", "rename", "copy", "touch"}
_DIRECTORY_WRITE_ACTIONS = {"create", "delete", "rename", "copy", "move"}

_CONSTRUCTORS = {"createobject", "getinstance", "entitynew", "new"}

_CALL_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "function", "return", "new", "throw", "case",
    "else", "do", "try", "in", "and", "or", "not", "eq", "neq", "is", "xor", "var",
}

_CF_TAG = re.compile(r"<([A-Za-z][\w:.\-]*)")
# A `<cfqueryparam>` binds the expression it is given, so an interpolation
# inside one is not the injection risk the bare form is.
_QUERY_PARAM_TAG_RE = re.compile(r"<\s*cfqueryparam\b[^>]*>", re.IGNORECASE)
# `#expression#` inside SQL. CFML escapes a literal `#` by doubling it.
_SQL_INTERPOLATION_RE = re.compile(r"#([^#\n]{1,400})#")
# A hole holding a call with no arguments (`#now()#`, `#createUUID()#`) is a
# value the code computes, not a variable a caller supplies.
_SQL_COMPUTED_RE = re.compile(r"[A-Za-z_$][\w$.]*\s*\(\s*\)")
# `new http(...)` and the `cfhttp(...)` tag-as-function form.
_HTTP_OBJECT_RE = re.compile(r"\bnew\s+http\s*\(", re.IGNORECASE)
_SEND_RE = re.compile(r"\s*\.\s*send\s*\(", re.IGNORECASE)
_CLOSE_TAG = re.compile(r"</\s*([A-Za-z][\w:.\-]*)\s*>")
_SCRIPT_CLOSE = re.compile(r"</\s*cfscript\s*>", re.IGNORECASE)
_QUERY_CLOSE = re.compile(r"</\s*cfquery\s*>", re.IGNORECASE)

_ATTR_RE = re.compile(
    r"""([A-Za-z_][\w:-]*)\s*=\s*("(?:[^"]|"")*"|'(?:[^']|'')*'|[^\s"'>]+)"""
)

# `#expr#` in page text: the tag-output shorthand. A CSS colour (`#fff`) or a
# lone `#` must not be read as one, so a candidate span that runs across
# punctuation CSS uses is rejected.
_TEXT_EXPRESSION_RE = re.compile(r"#([^#\n]{1,400})#")

# A dotted call: `doThing(...)`, `svc.doThing(...)`. The lookbehind keeps the
# match starting at the first segment, and keeps `a.b(` from also reporting `b`.
_CALL_RE = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(")
_NEW_RE = re.compile(r"\bnew\s+([A-Za-z_$][\w$.]*)", re.IGNORECASE)
_CREATE_OBJECT_RE = re.compile(
    r"""createObject\s*\(\s*["']component["']\s*,\s*["']([\w.\-/]+)["']""", re.IGNORECASE
)
_GET_INSTANCE_RE = re.compile(
    r"""(?:getInstance|entityNew)\s*\(\s*["']([\w.\-/]+)["']""", re.IGNORECASE
)
# `new path.To.Cfc().save()`, `createObject("component", "path.To.Cfc").save()`
# and `getInstance("path.To.Cfc").save()`: the component is named inline, so the
# method call is resolved without a variable to hold the type.
_CHAIN_RE = re.compile(
    r"""(?:\bnew\s+([A-Za-z_$][\w$.]*)\s*\([^()]*\)"""
    r"""|createObject\s*\(\s*["']component["']\s*,\s*["']([\w.\-/]+)["']\s*\)"""
    r"""|(?:getInstance|entityNew)\s*\(\s*["']([\w.\-/]+)["']\s*\))"""
    r"""\s*\.\s*([A-Za-z_$][\w$]*)\s*\(""",
    re.IGNORECASE,
)
_ASSIGN_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*=(?!=)")
_STRING_LITERAL_RE = re.compile(r"\"(?:[^\"\\]|\\.|\"\")*\"|'(?:[^'\\]|\\.|'')*'")
_IF_HEAD_RE = re.compile(r"\bif\s*\(((?:[^()]|\([^()]*\))*)\)\s*\{", re.IGNORECASE)
# The same head with no opening brace: CFScript allows a single statement.
_IF_HEAD_BARE_RE = re.compile(r"\bif\s*\(((?:[^()]|\([^()]*\))*)\)(?!\s*\{)", re.IGNORECASE)
_SCOPE_READ_RE = re.compile(r"\b(url|form|rc)\.([A-Za-z_]\w*)\b(?!\s*=(?!=))", re.IGNORECASE)
_EVENT_GET_RE = re.compile(
    r"""\bevent\.(?:getValue|getPrivateValue|getElement)\s*\(\s*["']([^"']+)["']""", re.IGNORECASE
)

_SCRIPT_TOKEN = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<comment>//[^\n]*|/\*.*?\*/)
    | (?P<string>"(?:[^"\\]|\\.|"")*"|'(?:[^'\\]|\\.|'')*')
    | (?P<word>[A-Za-z_$][\w$]*)
    | (?P<number>\d+(?:\.\d+)?)
    | (?P<symbol>[^\s])
    """,
    re.DOTALL | re.VERBOSE,
)


class _ParseError(ValueError):
    """A construct the scanner cannot read. Recorded on the module, never fatal."""


@dataclass
class _Tag:
    name: str
    attrs: dict[str, str]
    raw: str  # the header as written, between the name and `>`
    line: int
    self_closing: bool = False
    closing: bool = False
    body: str | None = None  # text of a block whose body is not CFML (cfquery)
    body_line: int = 0


@dataclass
class _Event:
    kind: str  # "tag" | "script" | "text"
    line: int
    tag: _Tag | None = None
    text: str = ""


@dataclass
class _Scope:
    """One unit of code while it is being read."""

    function: Function
    calls: dict[str, int] = field(default_factory=dict)
    params: dict[str, Param] = field(default_factory=dict)
    effects: list[SideEffect] = field(default_factory=list)
    declared: list[str] = field(default_factory=list)  # names from <cfargument>/signature
    guard_depth: int = 0  # <cflogin> blocks open when this unit started
    branch_depth: int = 0  # <cfif> blocks open when this unit started
    types: dict[str, str] = field(default_factory=dict)  # variable -> component path
    # variable -> (method, url) of a `new http(...)` it holds, so the request is
    # reported where `.send()` fires it rather than where the object is made.
    http: dict[str, tuple[str, str]] = field(default_factory=dict)
    auth: set[str] = field(default_factory=set)


# -- scanning ---------------------------------------------------------------


def _count_lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def _read_header(text: str, start: int, line: int) -> tuple[str, int, bool]:
    """The tag header from `start` to the closing `>`, respecting quotes.

    A quoted attribute value may contain `>`, so only an unquoted one ends the
    tag. CFML escapes a quote by doubling it."""
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ">":
            raw = text[start:index]
            return raw, index + 1, raw.rstrip().endswith("/")
        index += 1
    raise _ParseError(f"unterminated tag at line {line}")


def _attributes(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(raw):
        name = match.group(1).lower()
        value = match.group(2)
        if value[:1] in "\"'":
            quote = value[0]
            value = value[1:-1].replace(quote + quote, quote)
        attrs.setdefault(name, value)
    return attrs


def _scan(text: str) -> tuple[list[_Event], list[str]]:
    """Every tag, script block and text run in the file, in source order.

    A construct that cannot be read is recorded and the scan resynchronizes on
    the next `<`, so one broken tag does not hide the rest of the file."""
    events: list[_Event] = []
    errors: list[str] = []
    index, length, line = 0, len(text), 1
    while index < length:
        start = text.find("<", index)
        if start < 0:
            events.append(_Event("text", line=line, text=text[index:]))
            break
        if start > index:
            events.append(_Event("text", line=line, text=text[index:start]))
            line += text.count("\n", index, start)
        if text.startswith("<!---", start):
            end = text.find("--->", start + 5)
            if end < 0:
                errors.append(f"unterminated <!--- comment at line {line}")
                break
            end += 4
        elif text.startswith("<!--", start):
            end = text.find("-->", start + 4)
            if end < 0:
                errors.append(f"unterminated <!-- comment at line {line}")
                break
            end += 3
        elif text.startswith("<![CDATA[", start):
            end = text.find("]]>", start + 9)
            if end < 0:
                errors.append(f"unterminated CDATA section at line {line}")
                break
            end += 3
        elif text.startswith("<!", start):
            end = text.find(">", start)
            if end < 0:
                errors.append(f"unterminated declaration at line {line}")
                break
            end += 1
        elif text.startswith("</", start):
            match = _CLOSE_TAG.match(text, start)
            if match is None:
                end = start + 1
            else:
                events.append(_Event("tag", line=line, tag=_Tag(match.group(1).lower(), {}, "", line, closing=True)))
                end = match.end()
        else:
            match = _CF_TAG.match(text, start)
            if match is None:
                events.append(_Event("text", line=line, text="<"))
                end = start + 1
            else:
                name = match.group(1).lower()
                try:
                    raw, end, self_closing = _read_header(text, match.end(), line)
                except _ParseError as exc:
                    errors.append(str(exc))
                    end = start + 1
                else:
                    tag = _Tag(name, _attributes(raw), raw, line, self_closing)
                    events.append(_Event("tag", line=line, tag=tag))
                    if name == "cfscript" and not self_closing:
                        close = _SCRIPT_CLOSE.search(text, end)
                        if close is None:
                            errors.append(f"unterminated <cfscript> at line {line}")
                            events.append(_Event("script", line=line + text.count("\n", start, end), text=text[end:]))
                            end = length
                        else:
                            body_line = line + text.count("\n", start, end)
                            events.append(_Event("script", line=body_line, text=text[end:close.start()]))
                            end = close.end()
                    elif name == "cfquery" and not self_closing:
                        close = _QUERY_CLOSE.search(text, end)
                        tag.body_line = line + text.count("\n", start, end)
                        if close is None:
                            errors.append(f"unterminated <cfquery> at line {line}")
                            tag.body = text[end:]
                            end = length
                        else:
                            tag.body = text[end:close.start()]
                            end = close.end()
        line += text.count("\n", start, end)
        index = end
    return events, errors


# -- small expression helpers -----------------------------------------------


def _literal(text: str) -> str | None:
    """The value of a quoted string literal, or None."""
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        quote = value[0]
        return value[1:-1].replace(quote + quote, quote)
    return None


def _split_args(text: str) -> list[str]:
    """Top-level arguments of an argument list, splitting on commas."""
    args: list[str] = []
    depth = 0
    quote = ""
    current: list[str] = []
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        args.append(tail)
    return args


def _arg(args: str, index: int) -> str:
    parts = _split_args(args)
    return parts[index] if len(parts) > index else ""


def _named(args: str, key: str) -> str | None:
    """A named argument's value as written: `method="post"` -> `"post"`."""
    for part in _split_args(args):
        match = re.match(r"^([A-Za-z_]\w*)\s*=\s*(.+)$", part, re.DOTALL)
        if match and match.group(1).lower() == key.lower():
            return match.group(2).strip()
    return None


def _args_at(text: str, open_paren: int) -> tuple[str, int]:
    """The text inside the parentheses starting at `open_paren`, and its end."""
    depth = 0
    quote = ""
    index = open_paren
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren + 1:index], index + 1
        index += 1
    return text[open_paren + 1:], len(text)


def _assigned_name(expr: str, position: int) -> str | None:
    """The variable whose value starts at `position`, when it starts one:
    `var req = new http()` -> `req`."""
    name = None
    for match in _ASSIGN_RE.finditer(expr, 0, position):
        if expr[match.end():position].strip() in ("", "var"):
            name = match.group(1)
    return name


def _strip_strings(text: str) -> str:
    """The expression with its string literals blanked out, at their own width
    so that every other match keeps its offset. SQL and URLs are not calls."""
    return _STRING_LITERAL_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _component_path(value: str) -> str:
    """`/services/OrderService.cfc` and `services.OrderService` both name the
    same component: CF accepts either spelling."""
    path = value.strip().strip("\"'").lstrip("/")
    if path.lower().endswith(COMPONENT_SUFFIX):
        path = path[: -len(COMPONENT_SUFFIX)]
    return path.replace("/", ".")


def _starts_script(text: str) -> bool:
    """True for a component written entirely in script syntax.

    A `.cfc` in the script dialect has no `<cfscript>` wrapper: the whole file
    is script, starting with `component`. Comments and whitespace may precede
    it."""
    stripped = re.sub(r"^(?:\s+|\ufeff|<!---.*?--->|<!--.*?-->|//[^\n]*|/\*.*?\*/)*", "",
                      text, flags=re.DOTALL)
    return stripped[:9].lower() == "component"


def _module_name(rel: str) -> str:
    return rel.rsplit(".", 1)[0]


def _component_name(module_name: str) -> str:
    return module_name.rsplit(".", 1)[-1]


def _page_path(rel: str) -> str:
    """The URL a `.cfm` page answers on.

    ColdFusion serves any template under the web root, so a page's own path is
    its URL. `index.cfm` is the directory's default document, so it is the
    directory rather than the file: `/` at the root, `/orders/` in a folder.
    Paths are relative to the scanned root; a deployment whose web root is a
    subdirectory (`www/`) shows that prefix."""
    lower = rel.lower()
    if lower == "index.cfm":
        return "/"
    if lower.endswith("/index.cfm"):
        return "/" + rel[: -len("index.cfm")]
    return "/" + rel


def _tests_login(expression: str) -> bool:
    """True when an expression asks whether the caller is logged in."""
    lowered = expression.lower()
    return "isuserloggedin" in lowered or "getauthuser" in lowered


def _mask_login_branches(text: str) -> str:
    """Blank out the body of a CFScript `if (isUserLoggedIn()) { ... }`, at its
    own width so line numbers stay put. What runs in there only runs for a
    caller the page has already asked about, so a `getAuthUser()` inside it
    proves nothing about the page. The condition itself is left visible: a gate
    written there -- `if (getAuthUser() != "")` -- throws for a caller who is
    not logged in and does gate the page."""
    chars = list(text)
    for match in _IF_HEAD_RE.finditer(text):
        if not _tests_login(match.group(1)):
            continue
        open_brace = match.end() - 1
        end = _block_end(text, open_brace)
        if end is None:
            continue
        for index in range(open_brace + 1, end):
            if chars[index] != "\n":
                chars[index] = " "
    for match in _IF_HEAD_BARE_RE.finditer(text):
        if not _tests_login(match.group(1)):
            continue
        for index in range(match.end(), _statement_end(text, match.end())):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


def _statement_end(text: str, start: int) -> int:
    """The index just past the statement that starts at `start`.

    A braceless `if` body may sit on the same line or the next one, and ends at
    its `;`, at the line break when there is none, or at the `}` of the block
    that encloses it."""
    index = start
    while index < len(text):
        if text[index] in " \t\r\n":
            index += 1
            continue
        # A comment line between the `if` and its body is not the body.
        if text.startswith("//", index):
            newline = text.find("\n", index)
            if newline < 0:
                return len(text)
            index = newline + 1
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            if close < 0:
                return len(text)
            index = close + 2
            continue
        break
    depth = 0
    quote = ""
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote and text[index - 1] != "\\":
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return index
            depth -= 1
        elif char == ";" and depth == 0:
            return index + 1
        elif char == "\n" and depth == 0:
            return index
        index += 1
    return len(text)


def _block_end(text: str, open_brace: int) -> int | None:
    """The index just past the `}` matching the `{` at `open_brace`."""
    depth = 0
    quote = ""
    index = open_brace
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote and text[index - 1] != "\\":
                quote = ""
        elif char in "\"'":
            quote = char
        elif text.startswith("//", index):
            newline = text.find("\n", index)
            if newline < 0:
                return None
            index = newline
            continue
        elif text.startswith("/*", index):
            close = text.find("*/", index + 2)
            if close < 0:
                return None
            index = close + 2
            continue
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _http_op(method: str) -> str:
    lowered = method.lower()
    if lowered in _HTTP_READ_METHODS:
        return "read"
    if lowered in _HTTP_WRITE_METHODS:
        return "write"
    return "unknown"


# -- side effects -----------------------------------------------------------


def sql_literal_text(body: str) -> tuple[str, bool]:
    """(the SQL with its `#variables#` replaced by `?`, whether one was unbound).

    A `<cfquery>` body is SQL with holes in it. Replacing a hole with a
    placeholder leaves the literal text around it intact, so the verb and the
    table are still read from what is actually written there:
    `SELECT * FROM orders WHERE id = #url.id#` is a read of `orders`. A hole
    inside a `<cfqueryparam>` is bound and is not reported; a bare one is the
    classic ColdFusion injection risk, and the caller adds the reason. A hole
    that holds a call with no arguments (`#now()#`) is a computed value rather
    than a variable, so it is not a hole a caller can reach."""
    text = _QUERY_PARAM_TAG_RE.sub(" ? ", body)
    out: list[str] = []
    index, unbound = 0, False
    while index < len(text):
        if text[index] != "#":
            out.append(text[index])
            index += 1
            continue
        if text.startswith("##", index):
            out.append("#")  # `##` is how CFML writes a literal hash
            index += 2
            continue
        match = _SQL_INTERPOLATION_RE.match(text, index)
        if match is None:
            out.append(text[index])
            index += 1
            continue
        out.append("?")
        if _SQL_COMPUTED_RE.fullmatch(match.group(1).strip()) is None:
            unbound = True
        index = match.end()
    return "".join(out), unbound


def _query_effect(body: str, call: str, line: int) -> SideEffect | None:
    sql, unbound = sql_literal_text(body)
    parsed = sql_effect(sql)
    if parsed:
        verb = parsed[2] + INTERPOLATED_SQL_SUFFIX if unbound else parsed[2]
        return SideEffect(kind="db", op=parsed[0], call=call, line=line, detail=parsed[1], verb=verb)
    if sql.strip():
        # SQL built from a variable or a condition cannot be classified, and an
        # unclassified write must not come out read-only.
        verb = "dynamic sql" + INTERPOLATED_SQL_SUFFIX if unbound else "dynamic sql"
        return SideEffect(kind="db", op="unknown", call=call, line=line, verb=verb)
    return None


def tag_effect(tag: _Tag) -> SideEffect | None:
    """(kind, op, detail) for one CFML tag, or None when it has no side effect."""
    name, attrs, line = tag.name, tag.attrs, tag.line
    if name == "cfquery":
        if attrs.get("dbtype", "").lower() == "query":
            return None  # a query of queries: it reads the result set, not the database
        return _query_effect(tag.body or "", "cfquery", line)
    if name == "cfstoredproc":
        procedure = attrs.get("procedure", "") or attrs.get("procname", "")
        return SideEffect(kind="db", op="unknown", call="cfstoredproc", line=line,
                          detail=procedure, verb="stored procedure")
    if name == "cfdbinfo":
        return SideEffect(kind="db", op="read", call="cfdbinfo", line=line, detail=attrs.get("type", ""), verb="dbinfo")
    if name == "cfhttp":
        method = attrs.get("method", "") or "get"  # ColdFusion's default is GET
        return SideEffect(kind="http_out", op=_http_op(method), call="cfhttp", line=line,
                          detail=attrs.get("url", ""), verb=method.lower())
    if name == "cfmail":
        return SideEffect(kind="email", op="write", call="cfmail", line=line, verb="send")
    if name == "cffile":
        action = attrs.get("action", "").lower()
        return SideEffect(kind="file", op="read" if action == "read" else "write", call="cffile",
                          line=line, detail=attrs.get("file", "") or attrs.get("destination", ""),
                          verb=action or "write")
    if name == "cfdirectory":
        action = attrs.get("action", "").lower()
        if action in _DIRECTORY_WRITE_ACTIONS:
            return SideEffect(kind="file", op="write", call="cfdirectory", line=line,
                              detail=attrs.get("directory", ""), verb=action)
        return None
    if name == "cflogin":
        return SideEffect(kind="auth", op="read", call="cflogin", line=line, verb="cflogin")
    if name in ("cfloginuser", "cflogout"):
        return SideEffect(kind="auth", op="write", call=name, line=line, verb=name[2:])
    return None


def call_effect(name: str, qualified: str, args: str, line: int) -> SideEffect | None:
    """(kind, op, detail) for one CFScript call, or None."""
    last = name.rsplit(".", 1)[-1].lower()
    if last == "queryexecute":
        sql = _literal(_named(args, "sql") or "")
        if sql is None:
            sql = _literal(_arg(args, 0))
        if sql is None:
            # The statement is built somewhere this scan cannot see; an
            # unclassified write must not come out read-only.
            return SideEffect(kind="db", op="unknown", call=name, line=line, verb="queryExecute")
        return _query_effect(sql, name, line)
    if last == "cfstoredproc":
        return SideEffect(kind="db", op="unknown", call=name, line=line,
                          detail=_literal(_named(args, "procedure") or "") or "",
                          verb="stored procedure")
    if last == "cfhttp":
        method = _literal(_named(args, "method") or "") or "get"
        url = _literal(_named(args, "url") or "") or _literal(_arg(args, 0)) or ""
        return SideEffect(kind="http_out", op=_http_op(method), call=name, line=line,
                          detail=url, verb=method.lower())
    if last == "cfmail":
        return SideEffect(kind="email", op="write", call=name, line=line, verb="send")
    if last in ("cffile", "cfdirectory"):
        action = _literal(_named(args, "action") or "") or ""
        if last == "cfdirectory" and action.lower() not in _DIRECTORY_WRITE_ACTIONS:
            return None
        return SideEffect(kind="file", op="read" if action.lower() == "read" else "write",
                          call=name, line=line, detail=_literal(_named(args, "file") or "") or "",
                          verb=action.lower() or "write")
    if last in ("filewrite", "fileappend", "filedelete", "filemove", "filecopy",
                "filerename", "fileupload"):
        return SideEffect(kind="file", op="write", call=name, line=line,
                          detail=_literal(_arg(args, 0)) or "", verb=last)
    if last == "fileread":
        return SideEffect(kind="file", op="read", call=name, line=line,
                          detail=_literal(_arg(args, 0)) or "", verb=last)
    if last in ("cfloginuser", "cflogout"):
        return SideEffect(kind="auth", op="write", call=name, line=line, verb=last[2:])
    if last == "cflogin":
        return SideEffect(kind="auth", op="read", call=name, line=line, verb="cflogin")
    if last in ("getauthuser", "isuserloggedin"):
        return SideEffect(kind="auth", op="read", call=name, line=line, verb=name.rsplit(".", 1)[-1])
    return None


# -- the analyzer -----------------------------------------------------------


class CFMLAnalyzer:
    """Reads `.cfm` pages and `.cfc` components with a tag scanner, plus a
    separate scanner for the script dialect. No third-party parser."""

    languages = ("cfml",)

    def __init__(self) -> None:
        self._auth: dict[str, list[str]] = {}
        self._remote: list[str] = []
        self._cflogin: list[bool] = []
        self._login_branch: list[bool] = []
        self._extends_value = ""
        self._declared: dict[str, list[str]] = {}
        self._access: dict[str, str] = {}
        self._taglibs: dict[str, str] = {}

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        if text.startswith("\ufeff"):
            # A byte-order mark is not source: left in place it would stop a
            # script component from being recognized as one.
            text = text[1:]
        rel = source.rel
        is_component = rel.lower().endswith(COMPONENT_SUFFIX)
        module_name = _module_name(rel)
        if is_component:
            module_name = module_name.replace("/", ".")
        module = Module(path=rel, language="cfml", name=module_name, lines=_count_lines(text))
        result = FileResult(module=module)
        self._auth, self._remote, self._cflogin, self._extends_value = {}, [], [], ""
        self._login_branch = []
        self._declared, self._access, self._taglibs = {}, {}, {}

        if is_component and _starts_script(text):
            events, errors = [_Event("script", line=1, text=text)], []
        else:
            events, errors = _scan(text)
        component = module_name
        outer = self._scope(module_name if not is_component else _component_name(module_name), 1)
        self._walk(events, outer, component, module, result, is_component)
        outer.function.end_line = max(1, _count_lines(text))
        self._close(outer, module, always=not is_component)
        if rel.rsplit("/", 1)[-1].lower() == "application.cfc":
            # ColdFusion runs the prelude of the closest Application.cfc before
            # every page in that directory tree, so a login check in one of
            # these gates the pages it covers. The pipeline applies it, because
            # the pages it covers are other files. Every prelude is recorded,
            # gated or not: the closest one is the one that runs, so an
            # ungated prelude below a gated one still wins.
            name = _component_name(module_name)
            defined = [m for m in ("onRequestStart", "onRequest")
                       if any(f.qualname == f"{name}.{m}" for f in module.functions)]
            if defined:
                gated = [m for m in defined if self._auth.get(f"{name}.{m}")]
                result.cfml_application_guard.append(f"{rel}::{','.join(gated)}")
        if errors:
            module.parse_error = "; ".join(errors[:3]) + (" ..." if len(errors) > 3 else "")

        module.functions.sort(key=lambda f: (f.line, f.qualname))
        exports: dict[str, str] = {}
        for function in module.functions:
            exports[function.qualname.rsplit(".", 1)[-1]] = function.qualname
        if not is_component:
            exports["default"] = module_name
        module.exports = dict(sorted(exports.items()))

        if is_component:
            bases = [self._extends_value] if self._extends_value else []
            module.classes.append(
                Class(name=_component_name(module_name), line=1, bases=bases, methods=sorted(
                    f.qualname.rsplit(".", 1)[-1] for f in module.functions
                ))
            )
        self._entry_points(rel, module, result, is_component)
        result.frameworks.add("cfml")
        if result.entry_points:
            result.frameworks |= {e.framework for e in result.entry_points} - {"cfml"}
        return result

    # -- walking ------------------------------------------------------------

    def _scope(self, qualname: str, line: int) -> _Scope:
        return _Scope(Function(qualname=qualname, line=line, end_line=line))

    def _close(self, scope: _Scope, module: Module, always: bool = True) -> None:
        function = scope.function
        function.params = list(scope.params.values())
        function.calls = sorted(scope.calls)
        function.call_sites = dict(sorted(scope.calls.items()))
        function.side_effects = sorted(scope.effects, key=lambda e: (e.line, e.kind, e.call))
        if not always and not (function.calls or function.side_effects or function.params):
            return
        module.functions.append(function)
        del self._cflogin[scope.guard_depth:]
        del self._login_branch[scope.branch_depth:]
        self._declared[function.qualname] = list(scope.declared)
        if scope.auth:
            self._auth[function.qualname] = sorted(scope.auth)

    def _walk(self, events: list[_Event], outer: _Scope, component: str, module: Module,
              result: FileResult, is_component: bool) -> None:
        stack = [outer]
        for event in events:
            scope = stack[-1]
            if event.kind == "text":
                self._text(event.text, event.line, scope, component)
                continue
            if event.kind == "script":
                self._script(event.text, event.line, scope, component, module, is_component)
                continue
            tag = event.tag
            if tag is None:
                continue
            if tag.name == "cfcomponent":
                if not tag.closing:
                    extends = tag.attrs.get("extends", "")
                    self._extends_value = extends
                continue
            if tag.name == "cffunction":
                if tag.closing:
                    if len(stack) > 1:
                        inner = stack.pop()
                        inner.function.end_line = tag.line
                        self._close(inner, module)
                    continue
                if tag.self_closing:
                    continue
                inner = self._open_function(tag, scope, component, is_component)
                stack.append(inner)
                continue
            if tag.name == "cfargument" and not tag.closing:
                name = tag.attrs.get("name", "")
                if name:
                    scope.declared.append(name)
                    scope.params.setdefault(name, Param(
                        name=name,
                        type=tag.attrs.get("type") or None,
                        required=(tag.attrs.get("required", "").strip().lower() not in ("no", "false")),
                    ))
                continue
            if tag.name == "cfparam" and not tag.closing:
                self._cfparam(tag.attrs.get("name", ""), scope)
                continue
            if tag.name == "cfobject" and not tag.closing:
                target = tag.attrs.get("component") or tag.attrs.get("type", "")
                variable = tag.attrs.get("name", "")
                if variable and target:
                    scope.types[variable] = _component_path(target)
                continue
            if tag.name == "cfinclude" and not tag.closing:
                self._include(tag, scope, module.path, component)
                continue
            if tag.name == "cfimport" and not tag.closing:
                prefix = tag.attrs.get("prefix", "").lower()
                if prefix and tag.attrs.get("taglib"):
                    self._taglibs[prefix] = tag.attrs["taglib"]
                continue
            if tag.name == "cfmodule" and not tag.closing:
                self._cfmodule(tag, scope, module.path)
                continue
            if not tag.closing and (tag.name.startswith("cf_") or ":" in tag.name):
                self._custom_tag(tag, scope, module.path)
                continue
            if tag.name == "cfinvoke" and not tag.closing:
                self._invoke(tag, scope, component)
                continue
            if tag.closing:
                if tag.name in ("cfif", "cfwhile"):
                    if self._login_branch:
                        self._login_branch.pop()
                    continue
                if tag.name != "cflogin":
                    continue
            if tag.name == "cflogin":
                if tag.closing:
                    guard = self._cflogin.pop() if self._cflogin else False
                    if guard:
                        scope.auth.add("cflogin")
                    continue
                self._cflogin.append(False)
            elif tag.name in _GUARD_TAGS and self._cflogin:
                self._cflogin[-1] = True
            if tag.name in _BRANCH_TAGS:
                # The condition is scanned before the branch opens, so a gate in
                # the condition itself still counts.
                self._expression(tag.raw, tag.line, scope, component)
                login = _tests_login(tag.raw)
                if tag.name == "cfelseif":
                    if self._login_branch:
                        self._login_branch[-1] = login
                else:
                    self._login_branch.append(login)
                continue
            if tag.name == "cfelse":
                if self._login_branch:
                    self._login_branch[-1] = False
                continue
            if tag.name in _EXPRESSION_TAGS:
                self._expression(tag.raw, tag.line, scope, component)
                continue
            effect = tag_effect(tag)
            if effect is not None:
                scope.effects.append(effect)
            if tag.name == "cfquery" and tag.body:
                # `#url.id#` inside a <cfqueryparam> is still a page input, and a
                # `#svc.nextId()#` inside the SQL is still a call.
                self._text(tag.body, tag.body_line, scope, component)

    def _open_function(self, tag: _Tag, outer: _Scope, component: str, is_component: bool) -> _Scope:
        name = tag.attrs.get("name", "") or "anonymous"
        qualname = f"{_component_name(component)}.{name}" if is_component else name
        scope = self._scope(qualname, tag.line)
        scope.guard_depth = len(self._cflogin)
        scope.branch_depth = len(self._login_branch)
        scope.function.docstring = tag.attrs.get("hint", "")
        access = tag.attrs.get("access", "public").lower()
        self._access[qualname] = access
        if access == "remote" and is_component:
            self._remote.append(name)
        if tag.attrs.get("roles", "").strip():
            scope.auth.add("cflogin-roles")
        return scope

    def _cfparam(self, name: str, scope: _Scope) -> None:
        scope_name, _, param = name.partition(".")
        location = {"url": "query", "form": "form", "cookie": "cookie"}.get(scope_name.lower())
        if location and param:
            scope.params.setdefault(param, Param(name=param, required=False, location=location))

    def _include(self, tag: _Tag, scope: _Scope, rel: str, component: str) -> None:
        self._template_call(tag.attrs.get("template", ""), scope, rel, tag.line)

    def _template_call(self, template: str, scope: _Scope, rel: str, line: int) -> None:
        """Record a call into another template: an include, a custom tag or a
        `<cfmodule>`. A template starting with `/` is from the web root."""
        if not template or "#" in template:
            return  # a dynamic template names no file this scan can follow
        target = template.lstrip("/")
        if not template.startswith("/"):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), template))
        target = target[:-len(PAGE_SUFFIX)] if target.lower().endswith(PAGE_SUFFIX) else target
        if target.startswith(".."):
            return
        scope.calls.setdefault(target, line)

    def _custom_tag(self, tag: _Tag, scope: _Scope, rel: str) -> None:
        """`<cf_myTag>` is a call into `customtags/myTag.cfm`, and a tag from a
        `<cfimport taglib="/tags" prefix="ui">` is a call into `tags/button.cfm`
        for `<ui:button>`. A prefix that was never imported is not a custom tag:
        `<o:p>` pasted out of Word is not one either."""
        name = tag.name
        if name.startswith("cf_"):
            target = f"/customtags/{name[3:]}.cfm"
        else:
            prefix, _, tag_name = name.partition(":")
            directory = self._taglibs.get(prefix)
            if not tag_name or not directory:
                return
            target = f"/{directory.strip('/')}/{tag_name}.cfm"
        self._template_call(target, scope, rel, tag.line)

    def _cfmodule(self, tag: _Tag, scope: _Scope, rel: str) -> None:
        """`<cfmodule template="x.cfm">` names a file; `<cfmodule name="myTag">`
        goes through the custom tags directory."""
        template = tag.attrs.get("template", "")
        if template:
            self._template_call(template, scope, rel, tag.line)
            return
        name = tag.attrs.get("name", "")
        if name and "#" not in name:
            self._template_call(f"/customtags/{name.strip('/')}.cfm", scope, rel, tag.line)

    def _invoke(self, tag: _Tag, scope: _Scope, component: str) -> None:
        method = tag.attrs.get("method", "")
        target = tag.attrs.get("component", "")
        if not method:
            return
        if target:
            scope.calls.setdefault(f"{_component_path(target)}.{method}", tag.line)
        else:
            scope.calls.setdefault(f"{component}.{method}", tag.line)

    # -- expressions --------------------------------------------------------

    def _text(self, text: str, line: int, scope: _Scope, component: str) -> None:
        for match in _TEXT_EXPRESSION_RE.finditer(text):
            body = match.group(1)
            if any(char in body for char in ";{}"):
                continue  # a CSS colour or a stray hash, not tag output
            self._expression(body, line + text.count("\n", 0, match.start()), scope, component)

    def _expression(self, expr: str, line: int, scope: _Scope, component: str) -> None:
        self._types(expr, scope)
        self._params(expr, line, scope)
        plain = self._http_objects(expr, _strip_strings(expr), line, scope)
        # A constructor chain names its component in a string literal, so it is
        # read from the expression itself; the plain scan only finds real calls.
        for match in _CHAIN_RE.finditer(expr):
            target = _component_path(next(g for g in match.groups()[:3] if g))
            self._call(f"{target}.{match.group(4)}", _args_at(expr, match.end() - 1)[0],
                       line + expr.count("\n", 0, match.start()), scope, component)
        for match in _CALL_RE.finditer(plain):
            name = match.group(1)
            if name.lower() in _CALL_KEYWORDS:
                continue
            args, _ = _args_at(expr, match.end() - 1)
            self._call(name, args, line + expr.count("\n", 0, match.start()), scope, component)

    def _http_objects(self, expr: str, plain: str, line: int, scope: _Scope) -> str:
        """Read `new http(...)`, which CFML fires with `.send()`.

        The request is reported where it is sent, carrying the method and URL
        the object was built with, so a `new http()` that is never sent is not
        reported as a call. The constructor is blanked out of the text the
        generic call scan sees, because `new http()` names no component."""
        chars = list(plain)
        for match in _HTTP_OBJECT_RE.finditer(expr):
            args, end = _args_at(expr, match.end() - 1)
            method = _literal(_named(args, "method") or "") or "get"
            url = _literal(_named(args, "url") or "") or ""
            at = line + expr.count("\n", 0, match.start())
            for index in range(match.start(), end):
                if chars[index] != "\n":
                    chars[index] = " "
            if _SEND_RE.match(expr, end):
                scope.effects.append(SideEffect(kind="http_out", op=_http_op(method),
                                                call="new http", line=at, detail=url,
                                                verb=method.lower()))
                continue
            variable = _assigned_name(expr, match.start())
            if variable:
                scope.http[variable] = (method, url)
        return "".join(chars)

    def _types(self, expr: str, scope: _Scope) -> None:
        for match in _ASSIGN_RE.finditer(expr):
            variable = match.group(1)
            tail = expr[match.end():].split(";", 1)[0]
            path = None
            created = _CREATE_OBJECT_RE.search(tail) or _GET_INSTANCE_RE.search(tail)
            if created:
                path = _component_path(created.group(1))
            else:
                new = _NEW_RE.search(tail)
                if new:
                    path = _component_path(new.group(1))
            if path:
                scope.types[variable] = path

    def _params(self, expr: str, line: int, scope: _Scope) -> None:
        plain = _strip_strings(expr)
        for match in _SCOPE_READ_RE.finditer(plain):
            name = match.group(2)
            if name.lower() in ("key", "value"):
                continue
            location = {"url": "query", "form": "form"}.get(match.group(1).lower())
            scope.params.setdefault(name, Param(name=name, required=False, location=location))
        for match in _EVENT_GET_RE.finditer(expr):
            name = match.group(1)
            scope.params.setdefault(name, Param(name=name, required=False))

    def _call(self, name: str, args: str, line: int, scope: _Scope, component: str) -> None:
        if name.rsplit(".", 1)[-1].lower() in _CONSTRUCTORS:
            return  # an object is made here; its calls are followed through its type
        head, _, tail = name.rpartition(".")
        if tail.lower() == "send" and head in scope.http:
            method, url = scope.http[head]
            scope.effects.append(SideEffect(kind="http_out", op=_http_op(method), call=name,
                                            line=line, detail=url, verb=method.lower()))
        qualified = self._qualify(name, scope, component)
        scope.calls.setdefault(qualified, line)
        effect = call_effect(name, qualified, args, line)
        if effect is not None:
            scope.effects.append(effect)
        last = name.rsplit(".", 1)[-1].lower()
        if last == "getauthuser" and not any(self._login_branch):
            # getAuthUser() throws when nobody is logged in, so it is a hard
            # gate -- unless the call only runs for a caller the page has
            # already asked about, which proves nothing about the page.
            scope.auth.add("cflogin")
        if last in ("isuserloggedin", "getauthuser") and self._cflogin:
            self._cflogin[-1] = True

    def _qualify(self, name: str, scope: _Scope, component: str) -> str:
        parts = name.split(".")
        head = parts[0]
        if head in scope.types:
            return ".".join([scope.types[head]] + parts[1:])
        if head.lower() in ("this", "variables", "local") and len(parts) > 1:
            return f"{component}.{'.'.join(parts[1:])}"
        if len(parts) == 1:
            return f"{component}.{name}" if component else name
        return name

    # -- the script dialect -------------------------------------------------

    def _script(self, text: str, base_line: int, outer: _Scope, component: str,
                module: Module, is_component: bool) -> None:
        if is_component and not self._extends_value:
            extends = re.search(r"\bcomponent\b[^{]*?\bextends\s*=\s*[\"']([^\"']+)[\"']", text, re.IGNORECASE)
            if extends:
                self._extends_value = extends.group(1)
        tokens = [(m.lastgroup, m.group(), m.start()) for m in _SCRIPT_TOKEN.finditer(text)]
        bodies: list[tuple[int, int]] = []
        index = 0
        while index < len(tokens):
            kind, value, offset = tokens[index]
            if kind == "word" and value.lower() == "function":
                name, params, body_start, body_end, access, line, decl_start = self._script_function(
                    text, tokens, index, base_line
                )
                if body_start is not None:
                    qualname = f"{_component_name(component)}.{name}" if is_component else name
                    scope = self._scope(qualname, line)
                    scope.guard_depth = len(self._cflogin)
                    scope.branch_depth = len(self._login_branch)
                    scope.function.docstring = ""
                    self._access[qualname] = access or "public"
                    if access == "remote" and is_component:
                        self._remote.append(name)
                    for param in params:
                        scope.declared.append(param.name)
                        scope.params.setdefault(param.name, param)
                    self._expression(_mask_login_branches(text[body_start:body_end]),
                                     base_line + text.count("\n", 0, body_start), scope, component)
                    scope.function.end_line = base_line + text.count("\n", 0, body_end)
                    self._close(scope, module)
                    bodies.append((decl_start, body_end))
            index += 1
        # Component-level script runs when the component is created; scan it as
        # the outer scope, skipping the function bodies already read.
        covered = 0
        for start, end in bodies:
            self._expression(_mask_login_branches(text[covered:start]),
                             base_line + text.count("\n", 0, covered), outer, component)
            covered = end
        self._expression(_mask_login_branches(text[covered:]),
                         base_line + text.count("\n", 0, covered), outer, component)

    def _script_function(self, text: str, tokens: list[tuple[str, str, int]], index: int,
                         base_line: int) -> tuple[str, list[Param], int | None, int, str, int, int]:
        """(name, params, body start, body end, access, line) for a `function` token."""
        access = ""
        back, seen = index - 1, 0
        while back >= 0 and seen < 3:
            if tokens[back][0] not in ("ws", "comment"):
                seen += 1
                if tokens[back][0] == "word" and tokens[back][1].lower() in (
                    "public", "private", "remote", "package"
                ):
                    access = tokens[back][1].lower()
            back -= 1
        line = base_line + text.count("\n", 0, tokens[index][2])
        decl_start = tokens[index][2]
        position = _significant(tokens, index + 1)
        name = ""
        if position < len(tokens) and tokens[position][0] == "word":
            name = tokens[position][1]
            position = _significant(tokens, position + 1)
        if position >= len(tokens) or tokens[position][1] != "(":
            return name, [], None, 0, access, line, decl_start
        inner, close = _args_at(text, tokens[position][2])
        params = _script_params(inner)
        position = _significant(tokens, position + 1, after=close)
        if position >= len(tokens) or tokens[position][1] != "{":
            return name, params, None, 0, access, line, decl_start
        start = tokens[position][2] + 1
        depth = 1
        cursor = position + 1
        while cursor < len(tokens):
            if tokens[cursor][0] == "symbol":
                if tokens[cursor][1] == "{":
                    depth += 1
                elif tokens[cursor][1] == "}":
                    depth -= 1
                    if depth == 0:
                        return name, params, start, tokens[cursor][2], access, line, decl_start
            cursor += 1
        return name, params, start, len(text), access, line, decl_start

    # -- entry points -------------------------------------------------------

    def _entry_points(self, rel: str, module: Module, result: FileResult, is_component: bool) -> None:
        if not is_component:
            if rel.rsplit("/", 1)[-1].lower() == "application.cfm":
                return  # the request prelude: it runs inside every request, it is not a URL
            path = _page_path(rel)
            result.entry_points.append(EntryPoint(
                kind="http_route", framework="cfml", handler=f"{rel}::{module.name}",
                file=rel, line=1, name=f"ANY {path}", method="ANY", path=path,
                params=list(next((f.params for f in module.functions if f.qualname == module.name), [])),
                middleware=self._auth.get(module.name, []),
            ))
            return

        if rel.startswith("handlers/") and self._extends_value.lower().endswith("eventhandler"):
            self._coldbox_actions(rel, module, result)
        if rel.startswith("controllers/"):
            self._fw1_actions(rel, module, result)
        for name in self._remote:
            qualname = f"{_component_name(module.name)}.{name}"
            function = next((f for f in module.functions if f.qualname == qualname), None)
            result.entry_points.append(EntryPoint(
                kind="http_route", framework="cfml", handler=f"{rel}::{qualname}",
                file=rel, line=function.line if function else 1,
                name=f"ANY /{rel}?method={name}", method="ANY", path=f"/{rel}?method={name}",
                params=list(function.params) if function else [],
                middleware=self._auth.get(qualname, []),
            ))

    def _coldbox_actions(self, rel: str, module: Module, result: FileResult) -> None:
        """ColdBox's default route is `:handler/:action?`, with `index` when no
        action is given, so `/orders` and `/orders/show` reach those actions."""
        handler = rel[len("handlers/"):-len(COMPONENT_SUFFIX)]
        for function in module.functions:
            name = function.qualname.rsplit(".", 1)[-1]
            if not name or name.lower() in _COLDBOX_LIFECYCLE:
                continue
            if self._access.get(function.qualname, "public") not in ("public", "remote"):
                continue
            path = f"/{handler}" if name.lower() == "index" else f"/{handler}/{name}"
            result.entry_points.append(EntryPoint(
                kind="http_route", framework="coldbox", handler=f"{rel}::{function.qualname}",
                file=rel, line=function.line, name=f"ANY {path}", method="ANY", path=path,
                params=list(function.params), middleware=self._auth.get(function.qualname, []),
            ))

    def _fw1_actions(self, rel: str, module: Module, result: FileResult) -> None:
        """FW/1 dispatches `index.cfm?action=section.item` to the item method of
        the section's controller, `controllers/{section}.cfc`."""
        section = rel[len("controllers/"):-len(COMPONENT_SUFFIX)]
        if "/" in section:
            return  # a subsystem controller: its URL carries a subsystem prefix this scan can't resolve
        for function in module.functions:
            name = function.qualname.rsplit(".", 1)[-1]
            if not name or name.lower() in _FW1_LIFECYCLE:
                continue
            if self._access.get(function.qualname, "public") not in ("public", "remote"):
                continue
            if self._declared.get(function.qualname) != ["rc"]:
                continue  # a FW/1 action takes exactly the request context
            path = f"/index.cfm?action={section}.{name}"
            result.entry_points.append(EntryPoint(
                kind="http_route", framework="fw1", handler=f"{rel}::{function.qualname}",
                file=rel, line=function.line, name=f"ANY {path}", method="ANY", path=path,
                params=list(function.params), middleware=self._auth.get(function.qualname, []),
            ))


def _significant(tokens: list[tuple[str, str, int]], position: int, after: int = -1) -> int:
    """The next token that is neither whitespace nor a comment, past `after`."""
    while position < len(tokens) and (
        tokens[position][0] in ("ws", "comment") or tokens[position][2] < after
    ):
        position += 1
    return position


def _script_params(text: str) -> list[Param]:
    """`required string id, numeric qty=1` -> Params, as written."""
    params: list[Param] = []
    for part in _split_args(text):
        cleaned = part.strip()
        if not cleaned:
            continue
        required = False
        if cleaned.lower().startswith("required "):
            required = True
            cleaned = cleaned[len("required "):].strip()
        name, _, default = cleaned.partition("=")
        words = name.split()
        if not words:
            continue
        params.append(Param(
            name=words[-1],
            type=" ".join(words[:-1]) or None,
            required=required and not default.strip(),
        ))
    return params
