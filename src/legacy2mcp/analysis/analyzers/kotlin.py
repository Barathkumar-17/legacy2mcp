"""
Kotlin analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is executed or compiled.

Per file it extracts the package, imports (explicit, `as` aliases, wildcards),
classes/objects/interfaces (including nested types and companion objects) and
functions (top-level, members, extension functions) with qualnames, parameters,
KDoc first lines and `suspend` flags; overloads merge into one record.

Calls are recorded as resolvable strings per design 5.3: receivers resolve
through the scope maps (parameters, locals, class properties, primary-constructor
`val`/`var` parameters, companion properties, top-level properties) and then
through the file's imports or its own package, giving
`<module of the receiver's type>.<qualname of the receiver's type>.<method>`.
Entry points cover Spring Boot routes and `@Scheduled` jobs; side effects
cover Spring Data, `JdbcTemplate`/raw SQL, Exposed, `RestTemplate`/`WebClient`,
Stripe, mail and queue templates.
"""

from __future__ import annotations

import re
from collections import ChainMap
from collections.abc import MutableMapping
from dataclasses import replace
from typing import Any, NamedTuple

from legacy2mcp.analysis.analyzers import jvm
from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.analyzers.java import (
    _PARAM_LOCATIONS,
    _SPRING_AUTH_ANNOTATIONS,
    _SPRING_MAPPINGS,
    join_route,
)
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

LANGUAGES = ("kotlin",)

PARSE_ERROR = "tree-sitter reported syntax errors; parsed partially"

# Nesting cap: every place that builds qualified names (`_scan_file_types`,
# `_walk_declarations`) stops reading declarations below this many levels, so
# name lengths -- and therefore time and memory -- stay linear in file size
# (64 levels is far beyond real code). Declarations deeper than the cap are
# not read, and `parse_error` names the line where the cap was hit.
_MAX_NESTING_DEPTH = 64

# Cap for retained per-call strings (`Function.calls` entries,
# `SideEffect.detail`, and `SideEffect.call` via `_display_call`), applied
# in the same style: `[:119] + "…"`. A call whose resolved name would
# exceed the cap is recorded as written instead, without building the long
# string.
_CALL_NAME_CAP = 120

# Above this prefix length a member's qualified name is not built as
# `prefix + name` (item 50): the prefix is cut to the cap plus a `…`
# marker, with the length check made before the string is built, so a very
# long class name cannot be copied into every member's `Function.qualname`
# (and every entry point's `handler`). 1,024 characters: real class names
# are far shorter, and the deepest qualname the nesting cap can produce
# (64 levels) stays whole under it, so nothing changes for anything the
# cap allows to be read. Members stay distinct through their own names,
# which the bounded form keeps as their own `.`-separated segment.
_QUALNAME_PREFIX_CAP = 1024


def _member_qualname(prefix: str, name: str) -> str:
    """`prefix.name` for a member, bounded: a prefix past
    `_QUALNAME_PREFIX_CAP` is cut to the cap plus a `…` marker, with the
    member name kept as its own trailing segment (`prefix[:cap]…​.name`),
    so suffix lookups still match it. The length check comes first, so the
    long string is never built (item 50)."""
    if len(prefix) <= _QUALNAME_PREFIX_CAP:
        return prefix + name
    return prefix[:_QUALNAME_PREFIX_CAP] + "…" + "." + name

# Spring Data base interfaces; an interface declared in this file extending one
# of these is a repository even with a nonstandard name (design 5.6).
SPRING_DATA_BASES = {
    "JpaRepository", "CrudRepository", "PagingAndSortingRepository",
    "Repository", "ReactiveCrudRepository", "CoroutineCrudRepository",
}

# Exposed DSL (design 5.6): effects need positive evidence -- the receiver must
# be a type reference and the file must import org.jetbrains.exposed... or
# declare a type whose base ends in `Table`.
EXPOSED_IMPORT_PREFIX = "org.jetbrains.exposed"
EXPOSED_WRITE_METHODS = {
    "insert", "insertIgnore", "update", "deleteWhere", "deleteIgnoreWhere",
    "upsert", "deleteAll",
}
EXPOSED_READ_METHODS = {"select", "selectAll"}

# Methods that can execute a SQL string, for the R4 gate: a SQL-looking
# literal only counts as a database effect on one of these calls (or on a
# receiver the shared classifier already treats as a database client).
_SQL_EXEC_METHODS = {
    "execute", "executeQuery", "executeUpdate", "query", "queryForObject",
    "queryForList", "queryForRowSet", "queryForMap", "update", "batchUpdate",
    "createNativeQuery", "createQuery",
}

# PR 2 Task 6 ([D Q7]): Ktor `HttpClient` calls the shared JVM tables do not know. Ktor-only --
# `jvm.py` is not edited, so `RestClient.patch` stays unclassified. `unixSocket` is request-builder
# configuration and appears in no table; no argument, label or block is read for the op.
_KTOR_CLIENT_TYPE = "HttpClient"
_KTOR_CLIENT_WRITES = {"patch": "PATCH", "submitForm": "submitForm"}
_KTOR_CLIENT_SESSIONS = frozenset({"webSocket", "webSocketSession"})

# PR 2 Task 7: the `ktor` file tag. Evidence is an import whose path starts
# `io.ktor.` (explicit or wildcard; the Pass 1 loop drops the `*`) or a routing
# root the discovery recognized; the manifest marker lives in frameworks.py.
_KTOR_IMPORT_PREFIX = "io.ktor."

# Kotlin's `@RequestPart` binds a multipart part; the frozen Java table has no
# entry for it, so the analyzer overlays one (java.py is not edited).
PARAM_LOCATIONS = {**_PARAM_LOCATIONS, "RequestPart": "form"}

# Values of Spring's `RequestMethod` enum. `method = [...]` on a
# `@RequestMapping` keeps only these, deduplicated in first-occurrence order
# (a repeated or unknown value must not multiply or invent entry points);
# a list holding none of them falls back to `ANY`, as an absent list does.
_REQUEST_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"}
)

# Entry-reconciliation guard (design 5.7): lines holding a mapping or
# `@Scheduled` annotation, and `fun` declarations, found in comment-stripped
# source. Annotation names are matched after import resolution (see
# `entry_marker_lines` and `_annotation_identity`) so the guard agrees with
# the entry walk. The leading class is `[^\W\d]` (a Unicode word character
# that is not a digit) -- the same identifier rule `\w` gives the AST path,
# so a non-ASCII alias is matched too. The `fun` bounds are finite
# (`{0,100}`, `{0,8}`) so a hostile file cannot make a single match attempt
# scan to EOF (`[^<>\n]` also keeps the generic group from crossing lines).
_ANNOTATION_NAME_RE = re.compile(r"@([^\W\d]\w*(?:\.[^\W\d]\w*)*)")
_MAPPING_ANNOTATIONS = frozenset(
    {"GetMapping", "PostMapping", "PutMapping", "DeleteMapping", "PatchMapping", "RequestMapping"}
)
_CLASS_DECL_LINE_RE = re.compile(r"(?:class|object|interface)\b")
_DECLARATION_KINDS = frozenset(
    {"class_declaration", "object_declaration", "companion_object", "function_declaration"}
)


def _is_declaration_kind(type_name: str) -> bool:
    return type_name in _DECLARATION_KINDS
_CLASS_MODIFIERS = {
    "internal", "private", "protected", "public", "data", "enum", "sealed",
    "abstract", "open", "inner", "annotation", "value", "expect", "actual",
}
_FUN_DECL_RE = re.compile(
    r"(?<![\w.])fun\s+(?:<[^<>\n]{0,100}>\s*)?[A-Za-z_]\w*\s{0,8}\("
    r"|(?<![\w.])fun\s{0,8}\("
)

_AVAILABLE: bool | None = None
_PARSER: Any = None  # cached tree-sitter Parser, built once by available()

# Sentinel: the name is declared nowhere in scope (a declared-but-untyped
# variable stores None instead, so receivers of unknown type stay as written).
_UNRESOLVED: Any = object()


def available() -> bool:
    """True when tree-sitter and the Kotlin grammar import AND build (cached).

    The parser is built here, not in `KotlinAnalyzer.__init__`: a damaged or
    ABI-incompatible native wheel can raise OSError/TypeError at build time,
    and `default_analyzers()` runs `available()` unconditionally — a raise
    would abort every `analyze` run, even for Python-only repos."""
    global _AVAILABLE, _PARSER
    if _AVAILABLE is None:
        try:
            import tree_sitter
            import tree_sitter_kotlin

            language = tree_sitter.Language(tree_sitter_kotlin.language())
            _PARSER = tree_sitter.Parser(language)
            _AVAILABLE = True
        except Exception:  # noqa: BLE001 - any failure means "not available"
            _AVAILABLE = False
    return _AVAILABLE


def strip_noncode(text: str, *, ktor_guard: bool = False) -> str:
    """Blank out comments and string-literal contents, keeping every newline
    (line numbers survive) and the quote characters, so marker scanning sees
    code only: `// ...` line comments, nested `/* ... */` block comments,
    triple-double-quoted raw strings (no escapes), double-quoted strings with
    backslash escapes, and single-quoted char literals.

    With `ktor_guard=True` the stricter view used by the Ktor parser-coverage
    guard is returned instead: tokens stay separated across comments (a
    comment becomes spaces, not nothing), string contents are one opaque
    literal even when a template expression holds nested strings or comments
    (`${...}` nesting is tracked), backtick-quoted names are masked so they
    never read as keywords, and no closing quote is synthesized at EOF or at
    a broken literal. The default view is byte-for-byte unchanged."""
    if ktor_guard:
        return _strip_noncode_ktor(text)
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j
            continue
        if text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            out.append("\n" * text.count("\n", i, j))
            i = j
            continue
        if text.startswith('"""', i):
            j = text.find('"""', i + 3)
            j = n if j == -1 else j + 3
            out.append('"""' + "\n" * text.count("\n", i, j) + '"""')
            i = j
            continue
        if text[i] in "\"'":
            quote = text[i]
            out.append(quote)
            i += 1
            while i < n:
                c = text[i]
                if c == "\n":
                    out.append("\n")  # keep line numbers even in a broken literal
                    i += 1
                    continue
                if c == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append(" ")
                i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


# Historical name; the function now masks string contents as well (R6).
strip_comments = strip_noncode


def _strip_noncode_ktor(text: str) -> str:
    """The `ktor_guard` view of `strip_noncode` (one linear pass, explicit
    frame stack, no synthesized closers). LFs always survive; every other
    masked character becomes a space so tokens stay separated."""
    out: list[str] = []
    i, n = 0, len(text)
    # Frames: ["raw", depth, nested, counted] strings (a nested frame's own
    # delimiters are masked so the scanner sees ONE string token; `counted`
    # marks a raw frame pushed while inside a plain/char literal),
    # ["plain", depth, nested] and ["char", depth, nested] strings, ["tpl",
    # depth] template expressions, ["block", depth, counted] block comments.
    # `plain_depth` counts the open plain/char frames (B2/Minor 11/C-1: such
    # a literal cannot cross a line, at ANY open level); `nested_raws` counts
    # the raw/block frames pushed while inside one (C-3: they legitimately
    # cross lines, so the unwind waits while any is open).
    stack: list[list] = []
    plain_depth = 0
    nested_raws = 0
    # Bulk-gap hops search for their next delimiter within this window (plus
    # the needle length, so a delimiter straddling the edge is still found):
    # a find that misses must never rescan the whole file per character.
    window = 8192

    def _mask_gap(seg: str) -> None:
        # Bulk-mask a gap: LFs survive, everything else is a space (order
        # inside the gap is irrelevant -- only quotes and LFs are tokens).
        nl = seg.count("\n")
        out.append("\n" * nl + " " * (len(seg) - nl))

    def _stop_at_lf(j: int, end: int) -> int:
        # B2/C-3: a hop inside an open plain/char literal stops at the first
        # LF so the frame pops there -- unless a raw string or block comment
        # opened inside the literal is still crossing lines.
        if plain_depth and not nested_raws:
            k = text.find("\n", i, end)
            if k != -1 and k < j:
                return k
        return j

    def _hop_nearest(start: int, end: int, needles) -> int:
        # C-4: nearest occurrence of any needle from `start`, each find
        # bounded by the best candidate so far plus the needle length, so a
        # long run of one delimiter never rescans the window at every step.
        # A straddling occurrence is still found; callers clamp to the
        # window.
        j = n
        for needle in needles:
            bound = (j if j < n else end) + len(needle)
            k = text.find(needle, start, bound)
            if k != -1 and k < j:
                j = k
        return j

    while i < n:
        c = text[i]
        if not stack:
            if c == "\n":
                out.append("\n")
                i += 1
            elif text.startswith("//", i):
                j = text.find("\n", i)
                j = n if j == -1 else j
                out.append(" " * (j - i))
                i = j
            elif text.startswith("/*", i):
                # B3: push the frame and let the windowed block branch sweep
                # it -- the old file-scope loop re-ran two unbounded finds
                # per nested opener, which is quadratic on hostile source.
                stack.append(["block", 1, False])
                out.append("  ")
                i += 2
            elif text.startswith('"""', i):
                stack.append(["raw", 0, False, False])
                out.append('"""')
                i += 3
            elif c == '"':
                stack.append(["plain", 0, False])
                plain_depth += 1
                out.append('"')
                i += 1
            elif c == "'":
                stack.append(["char", 0, False])
                plain_depth += 1
                out.append("'")
                i += 1
            elif c == "`":
                j = i + 1
                while j < n and text[j] != "`" and text[j] != "\n":
                    j += 1
                if j < n and text[j] == "`":
                    out.append("`" + " " * (j - i - 1) + "`")
                    i = j + 1
                else:
                    out.append("`" + " " * (j - i - 1))
                    i = j
            else:
                out.append(c)
                i += 1
            continue
        f = stack[-1]
        kind = f[0]
        if c == "\n":
            out.append("\n")
            i += 1
            if plain_depth and not nested_raws:
                # A plain or char literal cannot cross a line -- pop until NO
                # plain/char frame is left (C-1: one unwind per open level).
                # A raw string or block comment opened while inside the
                # literal legitimately crosses lines (C-3): the unwind waits
                # while any of them is open, and any counted frame it passes
                # on the way down keeps the counter honest.
                while stack:
                    g = stack.pop()
                    if g[0] in ("plain", "char"):
                        plain_depth -= 1
                        if not plain_depth:
                            break
                    elif g[0] == "raw" and g[3]:
                        nested_raws -= 1
                    elif g[0] == "block" and g[2]:
                        nested_raws -= 1
            continue
        if kind == "raw":
            if text.startswith('"""', i):
                out.append("   " if f[2] else '"""')
                stack.pop()
                if f[3]:
                    nested_raws -= 1
                i += 3
            elif text.startswith("${", i):
                stack.append(["tpl", 0])
                out.append("  ")
                i += 2
            else:
                end = min(n, i + window)
                j = _hop_nearest(i, end, ('"""', "${"))
                j = _stop_at_lf(j, end)
                if j >= end:
                    j = end
                _mask_gap(text[i:j])
                i = j
        elif kind == "plain":
            if c == "\\":
                # an escape consumes two characters and never the LF that
                # must end this literal; one character consumed emits one
                # space (C-7: the masked line length matches the source)
                if i + 1 < n and text[i + 1] != "\n":
                    out.append("  ")
                    i += 2
                else:
                    out.append(" ")
                    i += 1
            elif c == '"':
                out.append(" " if f[2] else '"')
                stack.pop()
                plain_depth -= 1
                i += 1
            elif text.startswith("${", i):
                stack.append(["tpl", 0])
                out.append("  ")
                i += 2
            else:
                end = min(n, i + window)
                j = _hop_nearest(i, end, ('"', "\\", "${"))
                # B2: a plain literal never crosses a line -- the hop stops at
                # the first LF so the frame pops there.
                k = text.find("\n", i, end)
                if k != -1 and k < j:
                    j = k
                if j >= end:
                    j = end
                _mask_gap(text[i:j])
                i = j
        elif kind == "char":
            if c == "\\":
                if i + 1 < n and text[i + 1] != "\n":
                    out.append("  ")
                    i += 2
                else:
                    out.append(" ")
                    i += 1
            elif c == "'":
                out.append(" " if f[2] else "'")
                stack.pop()
                plain_depth -= 1
                i += 1
            else:
                out.append(" ")
                i += 1
        elif kind == "tpl":
            if c == "{":
                f[1] += 1
                out.append(" ")
                i += 1
            elif c == "}":
                if f[1] == 0:
                    stack.pop()
                else:
                    f[1] -= 1
                out.append(" ")
                i += 1
            elif text.startswith("//", i):
                j = text.find("\n", i)
                j = n if j == -1 else j
                out.append(" " * (j - i))
                i = j
            elif text.startswith("/*", i):
                counted = plain_depth > 0
                stack.append(["block", 1, counted])
                nested_raws += counted
                out.append("  ")
                i += 2
            elif text.startswith('"""', i):
                # m1: a nested string's own delimiters are masked (spaces), so
                # the scanner sees ONE string token for the whole literal.
                counted = plain_depth > 0
                stack.append(["raw", 0, True, counted])
                nested_raws += counted
                out.append("   ")
                i += 3
            elif c == '"':
                stack.append(["plain", 0, True])
                out.append(" ")
                plain_depth += 1
                i += 1
            elif c == "'":
                stack.append(["char", 0, True])
                out.append(" ")
                plain_depth += 1
                i += 1
            elif c == "`":
                j = i + 1
                while j < n and text[j] != "`" and text[j] != "\n":
                    j += 1
                if j < n and text[j] == "`":
                    out.append("`" + " " * (j - i - 1) + "`")
                    i = j + 1
                else:
                    out.append("`" + " " * (j - i - 1))
                    i = j
            else:
                end = min(n, i + window)
                # B1: the dispatcher already rejected `//` and `/*` at `i`, so
                # a bare `/` here is ONE masked character -- search from
                # i + 1, or a find that matches at `i` would return `i` and
                # the loop would never advance.
                j = _hop_nearest(i + 1, end, ("{", "}", "/", '"', "'", "`"))
                j = _stop_at_lf(j, end)
                if j >= end:
                    j = end
                _mask_gap(text[i:j])
                i = j
        else:  # block comment
            if text.startswith("/*", i):
                f[1] += 1
                out.append("  ")
                i += 2
            elif text.startswith("*/", i):
                f[1] -= 1
                out.append("  ")
                i += 2
                if f[1] == 0:
                    stack.pop()
                    if f[2]:
                        nested_raws -= 1
            else:
                end = min(n, i + window)
                j = _hop_nearest(i, end, ("/*", "*/"))
                j = _stop_at_lf(j, end)
                if j >= end:
                    j = end
                _mask_gap(text[i:j])
                i = j
    return "".join(out)


def _annotation_identity(written: str, imports: dict[str, str] | None) -> str:
    """An annotation's identity: an UNQUALIFIED written name is resolved
    through the file's imports (`alias` -> imported path -> last segment), so
    `@Get` from `import …GetMapping as Get` is a `GetMapping`; a qualified
    name keeps its own last segment (Kotlin resolves its package path, so an
    alias of the same short name cannot shadow it); a name that imports
    nothing stays as written."""
    if "." in written:
        return written.rsplit(".", 1)[-1]
    path = imports.get(written) if imports else None
    return path.rsplit(".", 1)[-1] if path else written


def entry_marker_lines(text: str, imports: dict[str, str] | None = None) -> list[int]:
    """1-based lines holding a method-level `@(Get|Post|Put|Delete|Patch|
    Request)Mapping` or `@Scheduled`. Each `@Name` token on a line is resolved
    through `imports` exactly as the entry walk resolves annotations, so this
    sweep behind the parse-error guard stays in agreement with it. A mapping
    line whose next non-blank, non-annotation line starts a `class`/`object`/
    `interface` is class-level and excluded; `@Scheduled` lines always count."""
    lines = text.split("\n")
    markers: list[int] = []
    for idx, line in enumerate(lines):
        scheduled = False
        mapping = False
        for m in _ANNOTATION_NAME_RE.finditer(line):
            if m.end() < len(line) and line[m.end()] == ":":
                continue  # a use-site target (`@field:X`), not an annotation
            ident = _annotation_identity(m.group(1), imports)
            if ident == "Scheduled":
                scheduled = True
            elif ident in _MAPPING_ANNOTATIONS:
                mapping = True
        if not (scheduled or mapping):
            continue
        class_level = False
        if mapping:
            # A class-level `@RequestMapping` sits directly above the class
            # keyword in real code; cap the lookahead at 20 lines so a file of
            # nothing but annotation lines cannot make this scan quadratic.
            # Past the cap the marker is treated as method-level (counted).
            # Leading class modifiers (`internal data class …`) still count as
            # the declaration, and lines that continue an unclosed annotation
            # `(` are skipped.
            open_parens = 0
            open_parens += line.count("(") - line.count(")")
            for offset in range(1, 21):
                if idx + offset >= len(lines):
                    break
                stripped_line = lines[idx + offset].strip()
                if open_parens > 0:
                    open_parens += stripped_line.count("(") - stripped_line.count(")")
                    continue
                if not stripped_line or stripped_line.startswith("@"):
                    open_parens += stripped_line.count("(") - stripped_line.count(")")
                    continue
                words = stripped_line.split()
                i = 0
                while i < len(words) and words[i] in _CLASS_MODIFIERS:
                    i += 1
                if i < len(words) and _CLASS_DECL_LINE_RE.match(words[i]):
                    class_level = True
                break
        if not class_level:
            markers.append(idx + 1)
    return markers


def lost_entry_lines(marker_lines: list[int], emitted_lines: set[int]) -> list[int]:
    """Marker lines with no emitted entry, ascending."""
    return [line for line in sorted(marker_lines) if line not in emitted_lines]


# ---------------------------------------------------------------------------
# The Ktor parser-coverage guard (PR 2, Task 8). When the original parse has
# errors, routes can be lost; this report-only lexical scan names the visible
# literal-path verb lines that have no emitted Ktor entry and appends the
# coarse path-less clause. It runs on quote-preserving `strip_noncode` text,
# compares by line against the emitted entries only, never re-parses or
# recovers anything, and never feeds Spring's declaration exclusion.
# ---------------------------------------------------------------------------

_KTOR_GUARD_BUILDERS = frozenset({"route", "method", "authenticate"})
_KTOR_GUARD_CONTROLS = frozenset(
    {"if", "for", "while", "when", "do", "try", "else", "catch", "finally"}
)
_KTOR_GUARD_CLASS_HEADS = frozenset({"class", "object", "interface"})
_KTOR_GUARD_MODIFIERS = frozenset({
    "public", "private", "protected", "internal", "override", "open", "abstract",
    "final", "sealed", "data", "inline", "suspend", "operator", "expect",
    "actual", "external", "infix", "lateinit", "const", "companion", "vararg",
    "tailrec", "inner", "value", "enum", "annotation",
})
# Brace-frame slots: kind, in-region, admits builder statements, collects
# markers, admits routing roots, admits `fun Route.x` groups (file/member
# scope), scope (0 file / 1 member / 2 executable; descriptive), statement-head state,
# pending body classification, call-owner hint for the next `(` (a string, or
# `("builder", name)` for a builder call), and the pending marker line of a
# verb head. (The dead do-while slot is removed: the
# `do` tail is handled by the `)` peek.)
_KK, _KR, _KB, _KM, _KRO, _KG, _KS, _KST, _KPE, _KHI, _KML = range(11)
# Paren-frame slots: owner, last named argument, first-argument state of a
# verb call (0 open, 1 string seen, 2 done), its verb line, regex evidence,
# and the bounded dot-joined chain of the first argument (m2).
_PO, _PLA, _PF, _PVL, _PRE, _PCH = range(6)
# AP': the index of the topmost brace frame below the parenthesis (a kept
# parenthesis must not hide that frame from `_tb()`); R-9: a builder call's
# name -- only `route` takes the regex veto, as in discovery.
_PB, _PN = 6, 7
_BRACE_KINDS = frozenset(
    {"OUTSIDE", "FN", "CLASS", "BUILDER", "WHEN_ARMS", "REQUEST", "OPAQUE"}
)
# Token kinds after which an LF continues the current statement instead of
# starting a new one.
_KTOR_CONTINUATION = frozenset(
    {"dot", "qdot", "ref", "eq", "comma", "arrow", "open", "op", "colon", "lt", "gt"}
)


def _ktorg_chain_is_regex(chain):
    """m2: regex evidence of a `route(...)` builder's first argument -- the
    last links of its bounded dot-joined identifier chain, mirroring exactly
    what `_ktor_regex_path` rejects: a chain ending in `Regex`
    (`Regex(…)`, `kotlin.text.Regex(…)`), in `toRegex` (`…"…".toRegex()`),
    in `Regex.fromLiteral` or in `Regex.Companion.fromLiteral`."""
    return bool(chain) and (
        chain[-1] in ("Regex", "toRegex")
        or chain[-2:] == ["Regex", "fromLiteral"]
        or chain[-3:] == ["Regex", "Companion", "fromLiteral"]
    )


class _KtorGuardCoverage(NamedTuple):
    """What the lexical guard saw: whether a routing region is visible, how
    many distinct literal-path verb lines have no emitted entry, and the
    first five of those lines (ascending; one forward pass)."""
    has_region: bool
    lost_count: int
    first_lost_lines: tuple[int, ...]


def _peek_nontrivia(text: str, i: int, n: int) -> int:
    while i < n:
        if text[i] not in " \t\r\n":
            return i
        i += 1
    return -1


def _read_chain(text: str, i: int, n: int, first: str, cap: int = 9):
    """Extend a just-consumed identifier through `.`-joined identifiers (a
    bounded navigation chain). Returns (chain, next_i); chain length >= 1."""
    chain = [first]
    while len(chain) < cap:
        k = _peek_nontrivia(text, i, n)
        if k == -1 or text[k] != ".":
            break
        k2 = _peek_nontrivia(text, k + 1, n)
        if k2 == -1 or not (text[k2].isalpha() or text[k2] == "_"):
            break
        j = k2 + 1
        while j < n and (text[j].isalnum() or text[j] == "_"):
            j += 1
        chain.append(text[k2:j])
        i = j
    return chain, i


def _read_chain_tail(text: str, i: int, n: int, first: str) -> tuple[str, int, int]:
    """The LAST identifier of a `.`-joined navigation chain, its number of
    links and the index after it (B-3): the whole chain is consumed in
    linear time and O(1) memory, where `_read_chain` keeps a bounded list
    and so cannot see the tail of a long chain."""
    last = first
    links = 1
    while True:
        k = _peek_nontrivia(text, i, n)
        if k == -1 or text[k] != ".":
            return last, links, i
        k2 = _peek_nontrivia(text, k + 1, n)
        if k2 == -1 or not (text[k2].isalpha() or text[k2] == "_"):
            return last, links, i
        j = k2 + 1
        while j < n and (text[j].isalnum() or text[j] == "_"):
            j += 1
        last = text[k2:j]
        links += 1
        i = j


def _scan_ktor_guard(stripped: str, emitted_lines: set[int]) -> _KtorGuardCoverage:
    """One monotone sweep over quote-preserving text. Brace frames carry the
    builder/request context (an unknown brace inherits no builder or marker
    privileges; outside a region it still admits routing roots), a
    marker is a bare `_KTOR_VERBS` identifier at a builder statement head
    followed by `(`, one complete string token, then `,` or `)` on the verb's
    own line, and every brace is matched by position on the masked text. At
    EOF open frames stay open and evidence already seen is kept."""
    n = len(stripped)
    has_region = False
    lost_count = 0
    first_lost: list[int] = []
    seen: set[int] = set()
    stack: list[list] = [
        ["OUTSIDE", False, False, False, True, True, 0, True, None, None, None]
    ]
    # Index of the topmost brace frame (B4): kept current at each brace
    # push/pop, so `_tb()` is one index read instead of a walk down the
    # paren stack on every non-continuation LF.
    top_brace = 0
    prev = "start"
    line = 1
    i = 0

    def _tb():
        return stack[top_brace]

    def _fire(vline):
        nonlocal lost_count
        if vline in seen:
            return
        seen.add(vline)
        if vline not in emitted_lines:
            lost_count += 1
            if len(first_lost) < 5:
                first_lost.append(vline)

    while i < n:
        c = stripped[i]
        if c in " \t\r":
            i += 1
            continue
        p = stack[-1]
        in_paren = p[0] not in _BRACE_KINDS
        if c != "(" and not in_paren and p[_KML] is not None:
            # a verb head's marker candidate only survives an immediate `(`
            p[_KML] = None
        if c == "\n":
            if prev not in _KTOR_CONTINUATION:
                tb = _tb()
                if tb[_KK] != "WHEN_ARMS":
                    tb[_KST] = True  # m8: a when frame re-arms only via `->`
                tb[_KHI] = None
                tb[_KML] = None
            line += 1
            i += 1
            continue
        if c == '"':
            closed = True
            if stripped.startswith('"""', i):
                j = stripped.find('"""', i + 3)
                if j == -1:
                    line += stripped.count("\n", i, n)
                    i = n
                    closed = False
                else:
                    line += stripped.count("\n", i, j + 3)
                    i = j + 3
            else:
                j = stripped.find('"', i + 1)
                # B-1: the LF probe never runs past the closer -- on a long
                # line of short literals it was quadratic.
                k = stripped.find("\n", i + 1, j + 1) if j != -1 else stripped.find("\n", i + 1)
                if j == -1 or (k != -1 and k < j):
                    i = k if k != -1 else n  # unterminated: no closer token
                    closed = False
                else:
                    line += stripped.count("\n", i, j + 1)
                    i = j + 1
                    closed = True
            prev = "string"
            if in_paren:
                # B-7: a literal with no closer on its own line is no marker
                step = (1 if p[_PF] == 0 else 2) if closed else 2
                if p[_PO] == "verb":
                    p[_PF] = step
                elif p[_PO] == "builder":
                    p[_PF] = step
            continue
        if c == "`":
            j = stripped.find("`", i + 1)
            # B-1: the LF probe never runs past the closer -- on a long
            # line of short literals it was quadratic.
            k = stripped.find("\n", i + 1, j + 1) if j != -1 else stripped.find("\n", i + 1)
            if j == -1 or (k != -1 and k < j):
                i = k if k != -1 else n
            else:
                i = j + 1
            prev = "qident"
            if in_paren:
                if p[_PO] == "verb":
                    p[_PF] = 2
                elif p[_PO] == "builder":
                    p[_PF] = 2
            continue
        if c.isdigit():
            j = i + 1
            while j < n and (stripped[j].isalnum() or stripped[j] == "_"):
                j += 1
            i = j
            prev = "num"
            if in_paren:
                if p[_PO] == "verb":
                    p[_PF] = 2
                elif p[_PO] == "builder":
                    p[_PF] = 2
            continue
        if c.isalpha() or c == "_":
            j = i + 1
            while j < n and (stripped[j].isalnum() or stripped[j] == "_"):
                j += 1
            ident = stripped[i:j]
            i = j
            prev_ident = prev
            prev = "ident"
            if in_paren:
                if p[_PO] == "verb":
                    p[_PF] = 2
                elif p[_PO] == "builder":
                    if p[_PF] == 1 and prev_ident in ("dot", "qdot") and ident == "toRegex":
                        p[_PRE] = True  # `"…"…".toRegex()`
                    elif p[_PF] == 0:
                        # m2: the first argument's dot-joined chain, the last
                        # three links kept (bounded) -- regex evidence
                        # mirrors `_ktor_regex_path`'s rejected spellings.
                        if prev_ident == "dot" and p[_PCH]:
                            p[_PCH].append(ident)
                            if len(p[_PCH]) > 3:
                                del p[_PCH][0]
                        else:
                            p[_PCH] = [ident]
                    # m3: a builder call can also take a named `build = {`.
                    k = _peek_nontrivia(stripped, i, n)
                    if (
                        k != -1
                        and stripped[k] == "="
                        and _peek_nontrivia(stripped, k + 1, n) != -1
                        and stripped[_peek_nontrivia(stripped, k + 1, n)] != "="
                    ):
                        p[_PLA] = ident
                elif p[_PO] == "root":
                    k = _peek_nontrivia(stripped, i, n)
                    if k != -1 and stripped[k] == "=" and _peek_nontrivia(
                        stripped, k + 1, n
                    ) != -1 and stripped[_peek_nontrivia(stripped, k + 1, n)] != "=":
                        p[_PLA] = ident
                continue
            # A statement head: only directly in a brace frame, only when the
            # frame is at a statement boundary and the identifier is bare
            # (n3: the token BEFORE the identifier is `prev_ident` -- a verb
            # preceded by `.`, `?.` or `::` is never a statement head).
            if not p[_KST] or prev_ident in ("dot", "qdot", "ref"):
                continue
            tb = p
            tb[_KST] = False
            tb[_KPE] = None
            tb[_KML] = None
            tb[_KHI] = "plain"
            if ident == "import":
                # A file-scope import is one declaration unit, never an
                # expression: read it to the end of its line (the path, an
                # optional `.*`, an optional `as alias`) and let the NEXT
                # line start a statement head, like a `package` line. A `*`
                # that ends an import line is neither operator nor operand;
                # a `*` inside bodies is unchanged.
                j = stripped.find("\n", i)
                i = n if j == -1 else j
                prev = "ident"
                continue
            if ident == "fun":
                k = _peek_nontrivia(stripped, i, n)
                if k != -1 and (stripped[k].isalpha() or stripped[k] == "_"):
                    j = k + 1
                    while j < n and (stripped[j].isalnum() or stripped[j] == "_"):
                        j += 1
                    chain, i2 = _read_chain(stripped, j, n, stripped[k:j])
                    line += stripped.count("\n", i, i2)
                    i = i2
                    if (
                        len(chain) >= 2
                        and ".".join(chain[:-1]) in _KTOR_GROUP_RECEIVERS
                        and tb[_KG]
                    ):
                        tb[_KPE] = "ROOT"
                        tb[_KHI] = "fun"
                        continue
                tb[_KPE] = "FN"
                tb[_KHI] = "fun"
                continue
            if ident in _KTOR_GUARD_MODIFIERS:
                tb[_KST] = True  # the head continues after the modifier
                continue
            if ident in _KTOR_GUARD_CLASS_HEADS:
                tb[_KPE] = "CLASS"
                continue
            if ident in _KTOR_GUARD_CONTROLS:
                tb[_KHI] = "cond"
                tb[_KPE] = "WHEN_ARMS" if ident == "when" else "INHERIT"
                if ident in ("do", "try", "else", "finally"):
                    k = _peek_nontrivia(stripped, i, n)
                    if k == -1 or stripped[k] != "{":
                        tb[_KPE] = None
                        tb[_KST] = True
                continue
            last, links, i2 = _read_chain_tail(stripped, i, n, ident)
            line += stripped.count("\n", i, i2)
            i = i2
            if links > 1:
                if last == "routing" and tb[_KRO]:
                    tb[_KPE] = "ROOT"
                    tb[_KHI] = "root"
                continue
            name = last
            if name == "routing":
                if tb[_KRO]:
                    tb[_KPE] = "ROOT"
                    tb[_KHI] = "root"
                elif tb[_KB]:
                    tb[_KPE] = "BUILDER"
                    tb[_KHI] = ("builder", "routing")
            elif name in _KTOR_GUARD_BUILDERS and tb[_KB]:
                tb[_KPE] = "BUILDER"
                tb[_KHI] = ("builder", name)
            elif name in _KTOR_VERBS or name == "handle":
                tb[_KHI] = "verb"
                tb[_KPE] = "REQUEST"
                if tb[_KM]:
                    tb[_KML] = line
            continue
        if c == "(":
            if in_paren:
                stack.append(["plain", None, 2, None, False, None, top_brace, None])
            else:
                owner = p[_KHI] or "plain"
                p[_KHI] = None
                if owner == "verb":
                    stack.append(["verb", None, 0, p[_KML], False, None, top_brace, None])
                elif isinstance(owner, tuple):
                    # a builder call: ("builder", its name)
                    stack.append(["builder", None, 0, None, False, None, top_brace, owner[1]])
                else:
                    stack.append([owner, None, 2, None, False, None, top_brace, None])
                p[_KML] = None
            prev = "open"
            i += 1
            continue
        if c == ")":
            if in_paren:
                owner = p[_PO]
                if owner == "verb" and p[_PF] == 1 and p[_PVL] is not None:
                    _fire(p[_PVL])
                stack.pop()
                if owner == "cond":
                    k = _peek_nontrivia(stripped, i + 1, n)
                    if k == -1 or stripped[k] != "{":
                        tb = _tb()
                        tb[_KPE] = None
                        tb[_KST] = True
                elif (
                    owner == "builder"
                    and p[_PN] == "route"
                    and (p[_PRE] or _ktorg_chain_is_regex(p[_PCH]))
                ):
                    tb = _tb()
                    if tb[_KPE] == "BUILDER":
                        tb[_KPE] = "OPAQUE"
            prev = "close"
            i += 1
            continue
        if c == "{":
            if in_paren:
                if p[_PO] == "root" and p[_PLA] == "build" and prev == "eq":
                    # C-6: no pending classification is cleared here -- before
                    # B4 this `_tb()` read the new frame (a no-op); now it
                    # would wrongly clear the enclosing frame's state. The
                    # new frame's `_KPE` is already `None`.
                    stack.append(
                        ["BUILDER", True, True, True, False, False, 2, True, None, None, None]
                    )
                    has_region = True
                elif (
                    p[_PO] == "builder"
                    and p[_PLA] == "build"
                    and prev == "eq"
                    # B-4: a regex route's body is opaque, named `build` or not
                    # (only `route` takes the regex veto, as in discovery)
                    and not (
                        p[_PN] == "route"
                        and (p[_PRE] or _ktorg_chain_is_regex(p[_PCH]))
                    )
                ):
                    # m3: a direct `build = {` argument of a recognized
                    # builder call opens a builder body inheriting the region.
                    tb = _tb()
                    stack.append(
                        ["BUILDER", tb[_KR], True, tb[_KR] and tb[_KM], False, False, 2, True, None, None, None]
                    )
                elif p[_PO] == "verb":
                    stack.append(
                        ["REQUEST", _tb()[_KR], False, False, False, False, 2, True, None, None, None]
                    )
                else:
                    pending = None
                    if p[_PO] in ("fun", "anno"):
                        # m5: a lambda inside a control header never reads or
                        # clears the control's pending body classification.
                        tb = _tb()
                        pending = tb[_KPE]
                        tb[_KPE] = None
                    if pending == "FN":
                        # C-5: root search flips with the region here too --
                        # a lambda in a local function's default parameter
                        # inside a routing body opens no region.
                        stack.append(
                            ["FN", _tb()[_KR], False, False, not _tb()[_KR], False, 2, True, None, None, None]
                        )
                    elif pending == "CLASS":
                        stack.append(
                            ["CLASS", _tb()[_KR], False, False, False, False, 1, True, None, None, None]
                        )
                    else:
                        tb = _tb()
                        stack.append(
                            # B5: root search is off inside a region, on
                            # outside one.
                            ["OPAQUE", tb[_KR], False, False, not tb[_KR], False, 2, True, None, None, None]
                        )
            else:
                pending = p[_KPE]
                p[_KPE] = None
                p[_KHI] = None
                p[_KML] = None
                if pending == "ROOT":
                    stack.append(
                        ["BUILDER", True, True, True, False, False, 2, True, None, None, None]
                    )
                    has_region = True
                elif pending == "BUILDER":
                    stack.append(
                        ["BUILDER", p[_KR], True, p[_KR] and p[_KM], False, False, 2, True, None, None, None]
                    )
                elif pending == "WHEN_ARMS":
                    # m8: no statement head at frame entry (only a direct
                    # arm `->` makes one); B5: root search flips with the
                    # region.
                    stack.append(
                        ["WHEN_ARMS", p[_KR], p[_KB], p[_KM], not p[_KR], False, 2, False, None, None, None]
                    )
                elif pending == "FN":
                    stack.append(
                        ["FN", p[_KR], False, False, not p[_KR], False, 2, True, None, None, None]
                    )
                elif pending == "CLASS":
                    stack.append(
                        # B-5: group eligibility is inherited, never re-derived from scope
                        ["CLASS", p[_KR], False, False, False, p[_KG], 1, True, None, None, None]
                    )
                elif pending == "REQUEST":
                    stack.append(
                        ["REQUEST", p[_KR], False, False, False, False, 2, True, None, None, None]
                    )
                elif pending in ("INHERIT", "ARM"):
                    # B5: a control body inherits the frame it belongs to,
                    # with root search flipped by the region. C-2: EVERY
                    # control body pushed from a `when` frame is
                    # builder-shaped -- m8's LF rule must not leak into an
                    # `if`/`for` body at arm level.
                    kind = "BUILDER" if p[_KK] == "WHEN_ARMS" else p[_KK]
                    stack.append(
                        [kind, p[_KR], p[_KB], p[_KM], not p[_KR], False, 2, True, None, None, None]
                    )
                else:
                    stack.append(
                        ["OPAQUE", p[_KR], False, False, not p[_KR], False, 2, True, None, None, None]
                    )
            top_brace = len(stack) - 1
            prev = "open"
            i += 1
            continue
        if c == "}":
            if in_paren:
                # parens opened INSIDE the closing brace are damaged headers:
                # drop them -- a damaged `(` never consumes an outer brace
                while len(stack) > 1 and stack[-1][0] not in _BRACE_KINDS:
                    stack.pop()
            if len(stack) > 1:
                stack.pop()
                nxt = _peek_nontrivia(stripped, i + 1, n)
                if (
                    nxt != -1
                    and stripped[nxt] in ",).?"
                    and stack[-1][0] not in _BRACE_KINDS
                ):
                    # B-6: the text right after the brace continues the call
                    # (`,`, `)`, `.`, or `?` of `?.` / `?:`) whose argument the
                    # lambda was -- that parenthesis stays
                    # open and closes at its own `)`. No statement head is
                    # re-armed inside an argument list, so a verb-shaped later
                    # argument is never read as a registration.
                    top_brace = stack[-1][_PB]
                else:
                    # parens still open above the closed brace with no
                    # continuation are damaged headers (`if (flag { … }`):
                    # drop them so classification resumes here
                    while len(stack) > 1 and stack[-1][0] not in _BRACE_KINDS:
                        stack.pop()
                    stack[-1][_KST] = True
                    top_brace = len(stack) - 1
            else:
                top_brace = 0
            prev = "close"
            i += 1
            continue
        if c == ";":
            if not in_paren:
                p[_KST] = True
                p[_KPE] = None
            else:
                # R-12: a `;` cannot occur inside an argument list, so a
                # parenthesis still open here is a damaged header -- drop the
                # parentheses above the top brace and re-arm the statement head
                while len(stack) > 1 and stack[-1][0] not in _BRACE_KINDS:
                    stack.pop()
                top_brace = len(stack) - 1
                stack[-1][_KST] = True
                stack[-1][_KPE] = None
            prev = "semicolon"
            i += 1
            continue
        if c == "=":
            if not in_paren:
                p[_KPE] = None  # an initializer or expression body follows
            prev = "eq"
            i += 1
            continue
        if c == ",":
            if in_paren:
                if p[_PO] == "verb":
                    if p[_PF] == 1 and p[_PVL] is not None:
                        _fire(p[_PVL])
                    p[_PF] = 2
                elif p[_PO] == "builder":
                    p[_PF] = 2
                p[_PLA] = None
            prev = "comma"
            i += 1
            continue
        if c == ".":
            if not in_paren:
                p[_KST] = False  # a chain link is not a new statement
                p[_KPE] = None  # m6: nor a pending builder classification
            prev = "dot"
            i += 1
            continue
        if c == "?":
            if i + 1 < n and stripped[i + 1] == ".":
                if not in_paren:
                    p[_KST] = False
                    p[_KPE] = None  # m6
                prev = "qdot"
                i += 2
            else:
                if in_paren and p[_PO] == "verb":
                    p[_PF] = 2
                if not in_paren:
                    p[_KST] = False  # m4: a lone `?` continues the statement
                prev = "op"
                i += 1
            continue
        if c == ":":
            if i + 1 < n and stripped[i + 1] == ":":
                if not in_paren:
                    p[_KST] = False
                prev = "ref"
                i += 2
            else:
                if in_paren and p[_PO] == "verb":
                    p[_PF] = 2
                prev = "colon"
                i += 1
            continue
        if c == "-":
            if i + 1 < n and stripped[i + 1] == ">":
                tb = _tb()
                tb[_KST] = True
                if tb[_KK] == "WHEN_ARMS":
                    tb[_KPE] = "ARM"
                prev = "arrow"
                i += 2
            else:
                if in_paren and p[_PO] == "verb":
                    p[_PF] = 2
                if not in_paren:
                    p[_KST] = False  # m4: a lone `-` continues the statement
                prev = "op"
                i += 1
            continue
        if c == "@":
            j = i + 1
            k = _peek_nontrivia(stripped, j, n)
            if k != -1 and (stripped[k].isalpha() or stripped[k] == "_"):
                j2 = k + 1
                while j2 < n and (stripped[j2].isalnum() or stripped[j2] == "_"):
                    j2 += 1
                chain, j3 = _read_chain(stripped, j2, n, stripped[k:j2])
                j = j3
                k2 = _peek_nontrivia(stripped, j, n)
                if (
                    k2 != -1
                    and stripped[k2] == ":"
                    and (k2 + 1 >= n or stripped[k2 + 1] != ":")
                ):
                    k3 = _peek_nontrivia(stripped, k2 + 1, n)
                    if k3 != -1 and (stripped[k3].isalpha() or stripped[k3] == "_"):
                        j = k3 + 1
                        while j < n and (stripped[j].isalnum() or stripped[j] == "_"):
                            j += 1
                line += stripped.count("\n", i, j)
                i = j
                if not in_paren:
                    p[_KHI] = "anno"
            else:
                i += 1
            prev = "ident"
            continue
        if c == "<":
            prev = "lt"
            i += 1
            continue
        if c == ">":
            prev = "gt"
            i += 1
            continue
        if in_paren and p[_PO] == "verb":
            p[_PF] = 2
        if in_paren and p[_PO] == "builder":
            p[_PF] = 2
        if c == "/" and i + 1 < n and stripped[i + 1] == "*":
            pass  # a comment cannot survive the mask; treat as an operator
        if not in_paren:
            p[_KST] = False  # m4: an operator token continues the statement
        prev = "op"
        i += 1
        continue
    return _KtorGuardCoverage(has_region, lost_count, tuple(first_lost))


def _ktor_guard_suffix(text: str, emitted_lines: set[int], *, had_error: bool) -> str:
    """The guard's contribution to `Module.parse_error`, appended after every
    existing note: the lost literal-path verb lines first, then the coarse
    path-less clause once. Empty unless the ORIGINAL parse had errors; the
    membership set is built only under `had_error`. Report only."""
    if not had_error:
        return ""
    coverage = _scan_ktor_guard(strip_noncode(text, ktor_guard=True), emitted_lines)
    suffix = ""
    if coverage.lost_count:
        shown = ", ".join(str(ln) for ln in coverage.first_lost_lines)
        if coverage.lost_count > 5:
            shown += ", …"
        count = coverage.lost_count
        suffix += (
            f"; {count} Ktor route{'s' if count != 1 else ''} not parsed"
            f" ({'line' if count == 1 else 'lines'} {shown})"
        )
    if coverage.has_region:
        suffix += "; Ktor routes without a path literal in this file were not checked"
    return suffix


def module_name(package: str, first_type: str | None, rel: str) -> str:
    """`<package>.<FirstTopLevelType>`; with no top-level type, `<file stem>Kt` (design 5.3)."""
    stem = rel.rsplit("/", 1)[-1]
    if "." in stem:
        stem = stem[: stem.rindex(".")]
    base = first_type if first_type else stem + "Kt"
    return f"{package}.{base}" if package else base


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node: Any) -> int:
    return node.start_point[0] + 1


def _decl_line(node: Any) -> int:
    """Line of the `fun` keyword; `modifiers` (annotations, `suspend`) and any
    interleaved comment lines sit above it and are not counted."""
    for c in node.children:
        if c.type not in ("modifiers", "block_comment", "line_comment"):
            return c.start_point[0] + 1
    return _line(node)


def _end_line(node: Any) -> int:
    return node.end_point[0] + 1


def _child_of_type(node: Any, type_name: str) -> Any | None:
    if node is None:
        return None
    for c in node.children:
        if c.type == type_name:
            return c
    return None


def _clean_docstring(text: str) -> str:
    """Extract first line of docstring from a KDoc block comment."""
    cleaned: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("/**"):
            line = line[3:].strip()
        elif line.startswith("/*"):
            line = line[2:].strip()
        if line.endswith("*/"):
            line = line[:-2].strip()
        if line.startswith("*"):
            line = line[1:].strip()
        if line and not line.startswith("@"):
            cleaned.append(line)
    return cleaned[0] if cleaned else ""


def _kdoc(node: Any) -> str:
    """First line of the KDoc comment directly preceding a declaration, if any."""
    prev = node.prev_sibling
    if prev is not None and prev.type == "block_comment" and _text(prev).startswith("/**"):
        return _clean_docstring(_text(prev))
    return ""


def _type_decl_name(node: Any) -> str:
    name_node = node.child_by_field_name("name")
    return _text(name_node) if name_node is not None else ""


def _companion_name(node: Any) -> str:
    named = _child_of_type(node, "identifier")
    return _text(named) if named is not None else "Companion"


def _bases(node: Any) -> list[str]:
    """Base names of a class/object/interface: each `delegation_specifier`'s
    `user_type` -- through `constructor_invocation` for `object T : IntIdTable("t")`
    forms -- with type arguments stripped (`JpaRepository<Order, Long>` -> `JpaRepository`)."""
    bases: list[str] = []
    for child in node.named_children:
        if child.type != "delegation_specifiers":
            continue
        for ds in child.named_children:
            if ds.type != "delegation_specifier":
                continue
            ut = _child_of_type(ds, "user_type")
            if ut is None:
                inv = _child_of_type(ds, "constructor_invocation")
                ut = _child_of_type(inv, "user_type") if inv is not None else None
            if ut is not None:
                bases.append(_base_name(_text(ut)))
    return bases


def _declared_type(node: Any) -> str | None:
    """Declared type of a `parameter`/`variable_declaration`/`class_parameter`
    child scan; a nullable type keeps Kotlin's `?` spelling."""
    ptype: str | None = None
    for c in node.children:
        if c.type == "user_type":
            ptype = _text(c)
        elif c.type == "nullable_type":
            inner = _child_of_type(c, "user_type")
            ptype = (_text(inner) or _text(c)) + "?"
    return ptype


def _scope_type(type_text: str | None) -> str | None:
    """Type as stored in the scope maps: type arguments stripped
    (`KafkaTemplate<String, Order>` -> `KafkaTemplate`), `?` kept off."""
    if not type_text:
        return type_text
    base = type_text.rstrip("?")
    lt = base.find("<")
    return base[:lt] if lt != -1 else base


def _constructor_type(expr: Any) -> str | None:
    """Type of a direct `TypeName(...)` initializer (PascalCase callee), else
    None. A trailing config block (`HttpClient(CIO) { install(...) }`) unwraps
    to its inner constructor call: exactly one `[call_expression,
    annotated_lambda]` shape per step, comments ignored (PR 2, Q12); a
    navigation chain and a parenthesized initializer still do not infer."""
    if expr is None or expr.type != "call_expression":
        return None
    while True:
        named = [c for c in expr.named_children if c.type not in _KTOR_COMMENT_NODES]
        if (
            len(named) != 2
            or named[0].type != "call_expression"
            or named[1].type != "annotated_lambda"
        ):
            break
        # Each step descends into a strictly smaller subtree, so the loop is
        # bounded by the node's depth and never rescans a span.
        expr = named[0]
    callee = expr.named_children[0] if expr.named_children else None
    if callee is not None and callee.type == "identifier":
        name = _text(callee)
        if name[:1].isupper():
            return name
    return None


def _property_decl(node: Any) -> tuple[str, str | None, bool, str | None]:
    """(name, declared type, is a val/var property, type inferred from `= TypeName(...)`)"""
    name = ""
    ptype: str | None = None
    is_property = False
    for c in node.children:
        if c.type in ("val", "var"):
            is_property = True
        elif c.type == "variable_declaration":
            pname_node = _child_of_type(c, "identifier")
            name = _text(pname_node)
            ptype = _declared_type(c)
    init_type: str | None = None
    named = node.named_children
    if named and named[-1].type not in ("variable_declaration", "modifiers"):
        init_type = _constructor_type(named[-1])
    return name, ptype, is_property, init_type


class _ClassScope:
    """Property scope of one class/object/companion in the file's scope chain."""

    def __init__(self, parent: "_ClassScope | None") -> None:
        self.parent = parent  # the containing class, for a companion object
        self.props: dict[str, str | None] = {}
        self.ctor_params: dict[str, str | None] = {}
        self.companion: "_ClassScope | None" = None
        self.methods: set[str] = set()  # declared member-method names (complete: built before members walk)


class _FileContext:
    """Per-file facts shared by the declaration and body walks."""

    def __init__(
        self,
        module_name: str,
        package: str,
        imports: dict[str, str],
        wildcards: list[str],
        top_level_fn_names: set[str],
        top_level_props: dict[str, str | None],
        file_types: dict[str, list[str]],
        file_type_methods: dict[str, set[str]],
        exposed_evidence: bool,
        rel: str,
    ) -> None:
        self.module_name = module_name
        self.package = package
        self.imports = imports
        # Simple name of each imported type, computed once per file (never
        # per call): `alias` -> last segment of the imported path. The shared
        # string keeps an import alias to a long type name from retaining a
        # fresh copy per call (R8).
        self.import_simples = {alias: path.rsplit(".", 1)[-1] for alias, path in imports.items()}
        self.wildcards = wildcards
        self.top_level_fn_names = top_level_fn_names
        self.top_level_props = top_level_props
        self.file_types = file_types
        self.exposed_evidence = exposed_evidence
        self.rel = rel
        self.emitted_lines: set[int] = set()  # annotation + method lines of emitted entries
        self.file_type_methods = file_type_methods
        # Type-derived classifier facts, memoized per file for type texts
        # above `_TYPE_FACTS_MEMO_MIN_LENGTH` characters (item 43): the
        # scope maps hold one string object per declaration and CPython
        # caches a string's hash, so a call's lookup is O(1) instead of
        # re-splitting a long type text on every call. Short types re-derive
        # cheaply, so only the long ones enter the cache and it stays small
        # (item 55); results are unchanged either way.
        self.type_facts: dict[str, _TypeFacts] = {}
        # Ktor route occurrences found by the Task 1 discovery pass (PR 2),
        # computed once per file from the final parse tree before Pass 2 and
        # consumed by Tasks 2-3; empty for files without Ktor routes.
        self.ktor_routes: list[_KtorRoute] = []
        # Task 2's walk-time records (N5), keyed by each handler lambda's byte
        # span: the on-the-spot collection (N6/N7) fills their three output
        # lists, the N8 safety net collects anything no walk ever met, and the
        # N9 emit turns them into synthetic functions. Empty without Ktor.
        self.ktor_handlers: dict[tuple[int, int], _KtorHandler] = {}
        # PR 2 Task 4: CST bodies of this file's functions, keyed by
        # qualname, recorded by Pass 2 only when the file has Ktor routes
        # (non-Ktor files do zero extra work); a route's `::handler`
        # reference scans them for input reads, everything else never
        # touches this map. Empty without Ktor.
        self.fn_bodies: dict[str, list[Any]] = {}
        # Ruling V: simple names of this file's local functions (declared
        # neither top-level nor as a class/object member), collected once
        # per file only when some route carries a `::reference` (non-Ktor
        # and reference-free files do zero extra work). A `::reference`
        # whose simple name is in this set is shadowed and unresolved --
        # PR 1 does not index local functions, so it must not silently
        # resolve to a top-level namesake.
        self.ktor_local_fn_names: set[str] = set()
        # Ruling V (fix C10): functions declared directly inside each class/
        # object/companion body -- a class's set includes its companion
        # object's members -- keyed by that class-like node's byte span
        # `(start_byte, end_byte)`, never by a name (same-named classes and
        # `_member_qualname`'s cut both break a name key), collected under
        # the same gate. A route's enclosing class-like spans pick the
        # visible member sets; a `::reference` naming one of those members
        # binds to the member (the implicit receiver), so it must not
        # silently resolve to a top-level namesake either.
        self.ktor_member_fn_names: dict[tuple[int, int], frozenset[str]] = {}
        # Ruling W: the registration line of the first route whose handler's
        # input reads were cut at `_KTOR_MAX_INPUTS`, or None; `analyze`
        # turns it into one `parse_error` note after the other Ktor notes.
        self.ktor_inputs_cut_line: int | None = None


class _TypeFacts(NamedTuple):
    """Everything the call classifier derives from a receiver's declared
    type, computed once per distinct type text per file (item 43)."""

    module: str  # `_type_module`'s module name
    tqualname: str  # `_type_module`'s type qualname; the classifier's simple key
    fqn: str  # `_type_fqn`
    decl_stripped: str  # the written type without a trailing `?`
    same_file_type: bool  # R5: declared in this file, not an import
    spring_data_base: bool  # resolves to a same-file Spring Data base


# Minimum type-text length for a `_TypeFacts` entry to enter the per-file
# memo (item 55): short types re-derive in microseconds, so memoizing them
# would only grow the cache; 64 characters is far above every real
# parameter type that repeats across many calls.
_TYPE_FACTS_MEMO_MIN_LENGTH = 64


def _type_facts_of(decl_type: str, ctx: _FileContext) -> _TypeFacts:
    """`_TypeFacts` for a receiver's declared type, memoized per file for
    type texts above `_TYPE_FACTS_MEMO_MIN_LENGTH` characters (item 43):
    the scope maps hold one string object per declaration and CPython caches
    a string's hash, so a call's lookup is O(1) instead of re-splitting a
    long type text on every call."""
    facts = ctx.type_facts.get(decl_type)
    if facts is None:
        module, tqualname = _type_module(
            decl_type, ctx.imports, ctx.package, ctx.file_types, ctx.import_simples
        )
        decl_stripped = decl_type.rstrip("?")
        shadow_first = decl_stripped.split(".")[0]
        bases = ctx.file_types.get(decl_stripped, ())
        facts = _TypeFacts(
            module=module,
            tqualname=tqualname,
            fqn=_type_fqn(decl_type, ctx.imports, ctx.package, ctx.file_types),
            decl_stripped=decl_stripped,
            same_file_type=shadow_first in ctx.file_types and shadow_first not in ctx.imports,
            spring_data_base=decl_stripped in ctx.file_types
            and any(_base_name(b) in SPRING_DATA_BASES for b in bases),
        )
        if len(decl_type) > _TYPE_FACTS_MEMO_MIN_LENGTH:
            ctx.type_facts[decl_type] = facts
    return facts


def _class_scope(node: Any, parent: _ClassScope | None) -> _ClassScope:
    """Scope of a class/object/companion: its properties, then its
    primary-constructor `val`/`var` parameters, then (for a class/object) the
    properties of a declared companion object -- built eagerly so a companion
    declared after a member still resolves. Nested companions are linked with
    an explicit loop, not recursion, so input depth cannot exhaust the
    Python stack; when a body declares several companions the last one wins,
    as the recursive walk did."""
    root = _ClassScope(parent)
    scope = root
    current: Any = node
    while True:
        body = _child_of_type(current, "class_body")
        if body is None:
            # R-10: an enum's members sit in its `enum_class_body`
            body = _child_of_type(current, "enum_class_body")
        companion_node: Any = None
        if body is not None:
            for c in body.named_children:
                if c.type == "property_declaration":
                    name, ptype, is_property, init_type = _property_decl(c)
                    if name and is_property:
                        scope.props[name] = (_scope_type(ptype) or init_type) if ptype else init_type
                elif c.type == "companion_object":
                    companion_node = c
                elif c.type == "function_declaration":
                    name_node = c.child_by_field_name("name")
                    if name_node is not None:
                        scope.methods.add(_text(name_node))
        primary = _child_of_type(current, "primary_constructor")
        params_node = _child_of_type(primary, "class_parameters") if primary is not None else None
        if params_node is not None:
            for c in params_node.named_children:
                if c.type != "class_parameter":
                    continue
                if not any(ch.type in ("val", "var") for ch in c.children):
                    continue
                pname_node = _child_of_type(c, "identifier")
                pname = _text(pname_node)
                if pname:
                    scope.ctor_params[pname] = _scope_type(_declared_type(c))
        if companion_node is None:
            return root
        scope.companion = _ClassScope(scope)
        scope = scope.companion
        current = companion_node


def _lookup(
    name: str,
    locals_map: MutableMapping[str, str | None],
    class_scope: _ClassScope | None,
    top_level_props: dict[str, str | None],
) -> Any:
    """Receiver type through the scope maps, innermost first (design 5.4)."""
    if name in locals_map:
        return locals_map[name]
    scope = class_scope
    while scope is not None:
        for table in (scope.props, scope.ctor_params):
            if name in table:
                return table[name]
        if scope.companion is not None and name in scope.companion.props:
            return scope.companion.props[name]
        scope = scope.parent
    if name in top_level_props:
        return top_level_props[name]
    return _UNRESOLVED


def _lookup_member(name: str, class_scope: _ClassScope | None) -> Any:
    """Property/constructor-parameter type through the class scope chain
    only: `this.X` names a member of `this`, and neither a local nor a
    top-level property can shadow it (Kotlin scoping)."""
    scope = class_scope
    while scope is not None:
        for table in (scope.props, scope.ctor_params):
            if name in table:
                return table[name]
        if scope.companion is not None and name in scope.companion.props:
            return scope.companion.props[name]
        scope = scope.parent
    return _UNRESOLVED


def _strip_comments_text(text: str) -> str:
    """`//` line comments and `/* */` block comments removed, replaced by a
    space, in one left-to-right scan: whichever marker comes first in the
    text wins, Kotlin block comments nest (depth tracked to the matching
    `*/`), and `//` or `/*` inside a string literal is literal text (item
    42) -- a quote opens a string and a backslash inside it escapes the next
    character. One scan keeps the cost linear in the text length (item 37;
    substituting the innermost pair once per nesting level was quadratic).
    A leftover `/*` fragment with no closing `*/` (e.g. text cut by the
    400-byte receiver cap) stays as written; an unterminated line comment
    strips the rest of the text."""
    out: list[str] = []
    i, n = 0, len(text)
    quote = ""  # the quote character that opened the current string
    while i < n:
        c = text[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            out.append(" ")
            i = n if j == -1 else j
        elif text.startswith("/*", i):
            depth = 1
            j = i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if depth:  # no matching `*/`: the fragment stays as written
                out.append(text[i:])
                break
            out.append(" ")
            i = j
        else:
            if c == '"' or c == "'":
                # A string or char literal; the closing quote must match the
                # opening one, so a `'"'` char literal changes nothing
                # (item 49).
                quote = c
            out.append(c)
            i += 1
    return "".join(out)


def _strip_string_literals(text: str) -> str:
    """String-literal contents blanked, quotes kept, so a token scan sees
    code only (item 42): a quote opens a string and a backslash inside it
    escapes the next character; the closing quote must match the opening one.
    Unbalanced quotes (text cut mid-literal) blank the rest, like a cut
    literal."""
    out: list[str] = []
    i, n = 0, len(text)
    quote = ""  # the quote character that opened the current string
    while i < n:
        c = text[i]
        if quote:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = ""
                out.append(c)
            i += 1
        elif c == '"' or c == "'":
            quote = c
            out.append(c)
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _receiver_text(raw: str) -> str:
    """Navigation receiver as the resolver sees it: comments removed in one
    pass (they nest; string literals are left alone), whitespace collapsed
    and whitespace around `.` dropped, so a receiver split over lines or
    interrupted by a comment keeps its identifier path. PR 1's call-recording
    callers cap before this runs (R3); `_ktor_callback` caps after it (ruling
    M). Fast paths with identical results (item 35): text with no `/` holds
    no comments to strip, and
    text with no whitespace makes the whitespace passes no-ops -- both
    skips keep the final `rstrip(".?")`."""
    text = raw
    if "/" in text:
        text = _strip_comments_text(text)
    if re.search(r"\s", text) is not None:
        text = re.sub(r"\s+", " ", text).strip()
        return re.sub(r"\s*\.\s*", ".", text).rstrip(".?")
    return text.rstrip(".?")


def _type_module(
    type_text: str,
    imports: dict[str, str],
    package: str,
    file_types: dict[str, list[str]] | None = None,
    simples: dict[str, str] | None = None,
) -> tuple[str, str]:
    """(module name, type qualname) of a type reference: imported types use the
    import's full path, everything else lives in the file's own package. An
    import alias maps back to the imported type's own last segment -- taken
    from `simples` (the per-file cache) when given, so a long imported name is
    never re-sliced per call -- and a dotted reference whose first segment is a
    lowercase package name (neither an import nor a type of this file) is
    already fully qualified -- never prefixed with the file's package."""
    tref = type_text.rstrip("?")
    first = tref.split(".")[0]
    if (
        "." in tref
        and first not in imports
        and not (file_types and first in file_types)
        and first[:1].islower()
    ):
        module, _, _ = tref.rpartition(".")
        return module, tref.rsplit(".", 1)[-1]
    if first in imports:
        if tref == first:
            simple = simples[first] if simples is not None else imports[first].rsplit(".", 1)[-1]
            return imports[first], simple
        return imports[first], tref
    base = f"{package}.{first}" if package else first
    return base, tref


def _type_fqn(
    type_text: str,
    imports: dict[str, str],
    package: str,
    file_types: dict[str, list[str]] | None = None,
) -> str:
    """Full type name of a reference: `com.stripe.model.Charge`, `pkg.Outer.Inner`.
    A dotted reference whose first segment is a lowercase package name
    (neither an import nor a type of this file) is already fully qualified;
    an import alias maps back to the imported type."""
    tref = type_text.rstrip("?")
    first = tref.split(".")[0]
    if (
        "." in tref
        and first not in imports
        and not (file_types and first in file_types)
        and first[:1].islower()
    ):
        return tref
    if first in imports:
        if tref == first:
            return imports[first]  # the alias alone: share the import's string
        return imports[first] + tref[len(first):]
    return f"{package}.{tref}" if package else tref


def _display_call(prefix: str, method: str) -> str:
    """`prefix.method` as an effect's display text, capped in the same style
    as `detail` (`[:119] + "…"` -- item 39): the would-be string is never
    built when the length check says it would be truncated, so a long
    receiver or enclosing-class name cannot be rebuilt per call. Every
    receiver or class-qualified effect's display text is built here; the one
    exception is a bare call in a top-level function (`display_call =
    method`): such a call must match a classifier table by method name to
    produce an effect at all, so its display text is far under the cap
    (item 53)."""
    room = _CALL_NAME_CAP - 1  # kept characters before the ellipsis
    if len(prefix) + len(method) + 1 <= _CALL_NAME_CAP:
        return f"{prefix}.{method}"
    if len(prefix) >= room:
        return prefix[:room] + "…"
    keep = room - len(prefix) - 1
    if keep < 1:
        # Make room so the truncated form always keeps some of the name
        # (item 55): `prefix.…` names nothing.
        keep = 1
        prefix = prefix[: room - 2]
    return f"{prefix}.{method[:keep]}…"


def _qualified_call_name(
    module: str, tqualname: str, method: str, receiver: str | None
) -> str:
    """`<module>.<type>.<method>` for a resolved receiver; a call whose full
    name would exceed `_CALL_NAME_CAP` is recorded as written instead -- the
    long string is never built (R8)."""
    if len(module) + len(tqualname) + len(method) + 2 > _CALL_NAME_CAP:
        return f"{receiver}.{method}" if receiver else method
    return f"{module}.{tqualname}.{method}"


def _base_name(base_text: str) -> str:
    """`CrudRepository<Owner, Long>` -> `CrudRepository` (generics stripped)."""
    return base_text.split("<", 1)[0].strip().rstrip("?")


def _first_string_arg(call_node: Any) -> str | None:
    """Unquoted text of the first `value_argument` when it is a string literal, else None.
    A call recovered from the comparison mis-parse has no `value_arguments`
    (the grammar parked them in a bare `parenthesized_expression` right of
    `>`): read it there when that child is a lone string literal. Only calls
    recovered that way are `binary_expression`s, so the fallback never fires
    for a real comparison."""
    args = _child_of_type(call_node, "value_arguments")
    if args is not None:
        for arg in args.named_children:
            if arg.type != "value_argument":
                continue
            lit = _child_of_type(arg, "string_literal")
            if lit is None:
                return None
            frags = [
                c for c in lit.named_children
                if c.type in ("string_fragment", "string_content", "escape_sequence")
            ]
            return "".join(_text(c) for c in frags) if frags else ""
        return None
    kids = call_node.children
    if len(kids) >= 3 and kids[2].type == "parenthesized_expression":
        inner = list(kids[2].named_children)
        if len(inner) == 1 and inner[0].type == "string_literal":
            return _string_value(inner[0])
    return None


def _scan_file_types(root: Any, file_types: dict[str, list[str]], file_type_methods: dict[str, set[str]]) -> None:
    """Every class/object/companion declared in the file, with its super types
    and its declared member-method names (collected up front so later bodies
    still see types declared after them). Explicit stack: valid files can nest
    deeper than Python's recursion limit, and the pipeline never catches
    analyzer exceptions. Children are pushed in reverse so the traversal order
    matches the old recursive preorder. Declarations nested deeper than
    `_MAX_NESTING_DEPTH` levels are not read: their qualified names would cost
    quadratic time and memory on deeply nested input (the walk reports the cap).
    Frames carry whether the parent was already an `annotated_expression`: a
    chain continuation must not re-run `_wrapped_class` (the head classified
    the whole chain; a re-walk per level costs quadratic time on long chains,
    item 38). Type-reference subtrees (`user_type`, `qualified_identifier`)
    are not descended into: they hold only identifier names, never a
    declaration, so a 200,000-character type reference must not cost the
    walk one frame per dot (item 43)."""
    stack: list[tuple[Any, str, int, bool]] = [
        (root, "", 0, False)
    ]  # (node, prefix, enclosing depth, parent was an annotation chain)
    while stack:
        node, prefix, depth, in_chain = stack.pop()
        for child in reversed(node.named_children):
            kind = child.type
            if kind in ("user_type", "qualified_identifier"):
                continue
            if kind in ("class_declaration", "object_declaration", "companion_object"):
                if depth >= _MAX_NESTING_DEPTH:
                    continue  # this child sits below the nesting cap
                if kind == "companion_object":
                    name = _companion_name(child)
                else:
                    name = _type_decl_name(child)
                if not name:
                    continue
                qualname = prefix + name
                bases = _bases(child)
                if qualname not in file_types or bases:
                    file_types[qualname] = bases
                methods = file_type_methods.setdefault(qualname, set())
                body = _child_of_type(child, "class_body")
                if body is not None:
                    for member in body.named_children:
                        if member.type == "function_declaration":
                            member_node = member.child_by_field_name("name")
                            if member_node is not None:
                                methods.add(_text(member_node))
                stack.append((child, qualname + ".", depth + 1, False))
            elif kind == "annotated_expression":
                # The grammar-quirk wrap: a class the parser swallowed into an
                # annotation expression is a type of this file like any other
                # (R5 shadowing, `_type_module` resolution), so it is indexed
                # here too. Nested types inside its lambda body keep their
                # qualified prefix; a body-less recovered class has none, and
                # its terminal's trailing children are the declarations that
                # follow it at the same level.
                wrapped = (
                    _wrapped_class(child)
                    if depth < _MAX_NESTING_DEPTH and not in_chain
                    else None  # a continuation, or the class sits below the cap
                )
                if wrapped is None:
                    stack.append((child, prefix, depth, True))
                else:
                    _, cname, body, terminal = wrapped
                    qualname = prefix + cname
                    if qualname not in file_types:
                        file_types[qualname] = []
                    methods = file_type_methods.setdefault(qualname, set())
                    if body is not None:
                        for member in body.named_children:
                            if member.type == "function_declaration":
                                member_node = member.child_by_field_name("name")
                                if member_node is not None:
                                    methods.add(_text(member_node))
                        stack.append((body, qualname + ".", depth + 1, False))
                    else:
                        stack.append((terminal, prefix, depth, False))
            elif kind not in ("function_declaration", "user_type", "qualified_identifier"):
                # Type-reference subtrees hold only identifier names -- no
                # declaration kinds, no `annotated_expression` -- so a long
                # declared type must not cost one frame per dot (item 43).
                stack.append((child, prefix, depth, False))


def _params_of(fn_node: Any, imports: dict[str, str] | None = None) -> list[Param]:
    """One annotation-aware `Param` list per formal parameter, shared by the
    `Function` record and its entry points (java parity): the name comes from
    the spring annotation's `name`/`value`/first positional argument else the
    identifier, the location from `_PARAM_LOCATIONS`, and `required` is False
    on `required = false` or a nullable type. The annotations live on the
    `parameter_modifiers` sibling of each `parameter`; written names resolve
    through the file's imports, so an aliased `@RequestParam` keeps its
    location."""
    fvp = _child_of_type(fn_node, "function_value_parameters")
    if fvp is None:
        return []
    params: list[Param] = []
    pending: list[tuple[str, list[tuple[str | None, str]], int]] = []
    for c in fvp.named_children:
        if c.type == "parameter_modifiers":
            pending = [_annotation(a) for a in c.named_children if a.type == "annotation"]
        elif c.type == "parameter":
            pname = _text(_child_of_type(c, "identifier"))
            ptype = _declared_type(c)
            location: str | None = None
            ann_name: str | None = None
            forced_optional = False
            for written, ann_args, _ in pending:
                short = _annotation_identity(written, imports)
                if short not in PARAM_LOCATIONS:
                    continue
                location = PARAM_LOCATIONS[short]
                named = {k: v for k, v in ann_args if k}
                positional = [v for k, v in ann_args if k is None]
                ann_name = named.get("name") or named.get("value") or (positional[0] if positional else None)
                if named.get("required") == "false":
                    forced_optional = True
                break
            final_name = ann_name if ann_name else pname
            required = not ((ptype or "").endswith("?") or forced_optional)
            if final_name:
                params.append(Param(name=final_name, type=ptype, required=required, location=location))
            pending = []
    return params


def _annotations_of(node: Any) -> list[tuple[Any, str | None]] | None:
    """`(annotation node, argument payload or None)` pairs of an
    `annotated_expression`, in source order (the grammar nests them); None when
    the expression contains anything else -- such an orphaned group must not be
    adopted as a declaration's modifiers. The quirk form parks the arguments in
    a bare parenthesized expression after the annotation."""
    found: list[tuple[Any, str | None]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        for child in current.named_children:
            if child.type == "annotation":
                found.append((child, None))
            elif child.type == "annotated_expression":
                stack.append(child)
            elif child.type == "parenthesized_expression":
                # The preceding annotation's arguments sit in this bare
                # expression: keep their text as its payload.
                inner = list(child.named_children)
                payload: str | None = child.text.decode("utf-8", errors="replace")
                if len(inner) == 1 and inner[0].type == "string_literal":
                    payload = _string_value(inner[0])
                if found:
                    found[-1] = (found[-1][0], payload)
            else:
                return None
    return found


def _wrapped_class(node: Any) -> tuple[list[Any], str, Any, Any] | None:
    """`(annotation nodes, class name, body, terminal)` when `node` is the
    grammar quirk that swallows a type declaration into an annotation
    expression. Three spellings. A multi-annotation group can wrap the whole
    declaration in an `infix_expression` inside the innermost
    `annotated_expression` with the body parsed as a `lambda_literal` --
    `class Ctl { … }` and `interface Ctl { … }` land there directly
    (`class`|`interface`, the name, the lambda) -- and the same shape with a
    leading modifier token (`internal class Ctl …`, `enum class Ctl …`,
    `data object Ctl …`), where the modifier, the keyword and a
    `call_expression` take their place, the name becomes that call's callee
    and the body its `annotated_lambda` argument around the `lambda_literal`.
    Or the declaration has no body and no primary constructor at all (those
    parse as a normal `class_declaration`): the terminal is an
    `infix_expression`(`class`|`interface`, the name, …) and the grammar
    nests the rest of the file inside it -- `body` is None and `terminal` is
    that infix expression, whose children after the name are the following
    declarations. Matches only those exact shapes; None for anything else."""
    anns: list[Any] = []
    current = node
    while current.type == "annotated_expression":
        kids = current.named_children
        if not kids or kids[0].type != "annotation":
            return None
        anns.append(kids[0])
        if len(kids) < 2:
            return None
        last = kids[-1]
        if last.type == "annotated_expression":
            current = last
            continue
        if last.type == "infix_expression":
            parts = last.named_children
            if (
                len(parts) >= 2
                and parts[0].type == "identifier"
                and parts[1].type == "identifier"
            ):
                keyword = _text(parts[0])
                if (
                    keyword in ("class", "interface")
                    and len(parts) == 3
                    and parts[2].type == "lambda_literal"
                ):
                    return anns, _text(parts[1]), parts[2], None
                if (
                    keyword in _CLASS_MODIFIERS
                    and _text(parts[1]) in ("class", "interface", "object")
                    and len(parts) >= 3
                    and parts[2].type == "call_expression"
                ):
                    call_parts = parts[2].named_children
                    lam = _child_of_type(parts[2], "annotated_lambda")
                    if (
                        len(call_parts) >= 2
                        and call_parts[0].type == "identifier"
                        and lam is not None
                    ):
                        body = _child_of_type(lam, "lambda_literal")
                        if body is not None:
                            return anns, _text(call_parts[0]), body, None
                if keyword in ("class", "interface") and not (
                    len(parts) >= 3 and parts[2].type == "call_expression"
                ):
                    # Body-less (`class Ctl` with nothing after it): no
                    # lambda and no garbage that parses as a call -- the
                    # `class Name garbage { … }` mis-parse keeps its
                    # parse-error note (the safety net). The rest of the
                    # file nests inside the same infix expression.
                    return anns, _text(parts[1]), None, last
        return None
    return None


def _unrecovered_decl_line(node: Any) -> int | None:
    """Line of a declaration the grammar swallowed into an annotation
    expression but `_wrapped_class` could not recover: the chain's terminal
    is an `infix_expression` whose first child is the bare keyword `class`,
    `interface`, `object` or `fun` -- or, for a modifier-led spelling
    (`internal class C unknown { … }`, item 41), an inner infix expression
    holding the modifier, the keyword and the name. Such a declaration must
    never vanish silently -- the parse-error note names this line (item
    27)."""
    current = node
    while current.type == "annotated_expression":
        kids = [k for k in current.named_children if k.type != "annotation"]
        if not kids:
            return None
        current = kids[-1]
    if current.type != "infix_expression":
        return None
    parts = current.children
    if not parts or parts[0].type != "identifier":
        if parts and parts[0].type == "infix_expression":
            # Modifier-led terminal: `internal class C` groups into an inner
            # infix expression beside the mis-parsed tail. The grammar folds
            # the modifiers, the keyword and the name into infix expressions
            # along the left spine -- one modifier groups flat
            # (`internal class`), three nest (`((a b c) class Name)`).
            # Reading the spine's identifiers in source order, any number of
            # modifiers followed by the `class`/`interface`/`object` keyword
            # reports the line; anything else is not a swallowed declaration
            # (item 51: two modifiers used to slip past).
            levels: list[list[str]] = []
            spine = parts[0]
            while spine.type == "infix_expression":
                kids = spine.children
                if not kids or kids[0].type not in ("identifier", "infix_expression"):
                    return None
                if any(k.type != "identifier" for k in kids[1:]):
                    return None
                levels.append([_text(k) for k in kids if k.type == "identifier"])
                spine = kids[0]
            words = [w for level in reversed(levels) for w in level]
            for i, word in enumerate(words):
                if word in ("class", "interface", "object"):
                    return (
                        _line(current)
                        if all(w in _CLASS_MODIFIERS for w in words[:i])
                        else None
                    )
                if word not in _CLASS_MODIFIERS:
                    return None
        return None
    if _text(parts[0]) in ("class", "interface", "object", "fun"):
        return _line(current)
    return None


def _class_scope_from_body(body: Any, parent: _ClassScope | None) -> _ClassScope:
    """Scope of a class the grammar wrapped in an expression: the properties
    and member-method names of its lambda-literal body (a primary constructor
    cannot survive that shape)."""
    scope = _ClassScope(parent)
    for c in body.named_children:
        if c.type == "property_declaration":
            name, ptype, is_property, init_type = _property_decl(c)
            if name and is_property:
                scope.props[name] = (_scope_type(ptype) or init_type) if ptype else init_type
        elif c.type == "function_declaration":
            name_node = c.child_by_field_name("name")
            if name_node is not None:
                scope.methods.add(_text(name_node))
    return scope


def _extension_receiver(fn_node: Any) -> str | None:
    """Declared type of an extension function's receiver -- the `user_type`
    sitting between `fun` and the name (`fun Route.go()` -> `Route`)."""
    receiver = None
    for c in fn_node.named_children:
        if c.type == "function_value_parameters":
            break
        if c.type == "user_type":
            receiver = _text(c)
            break
    return receiver


def _function_from(
    node: Any,
    prefix: str,
    owner_methods: list[str],
    imports: dict[str, str] | None = None,
) -> tuple[Function | None, dict[str, str | None]]:
    """The Function record plus the parameter scope map (name -> declared type).

    `params` are the annotation-aware objects entry points reuse (java parity);
    the scope map keeps the raw identifier names code refers to."""
    name_node = node.child_by_field_name("name")
    fname = _text(name_node) if name_node is not None else ""
    if not fname:
        return None, {}
    qualname = _member_qualname(prefix, fname)

    is_async = False
    modifiers = _child_of_type(node, "modifiers")
    if modifiers is not None:
        for mod in modifiers.named_children:
            if mod.type == "function_modifier" and "suspend" in _text(mod):
                is_async = True

    param_types: dict[str, str | None] = {}
    fvp = _child_of_type(node, "function_value_parameters")
    if fvp is not None:
        for c in fvp.named_children:
            if c.type != "parameter":
                continue
            pname_node = _child_of_type(c, "identifier")
            pname = _text(pname_node)
            if pname:
                param_types[pname] = _scope_type(_declared_type(c))

    owner_methods.append(qualname)
    return (
        Function(
            qualname=qualname,
            line=_decl_line(node),
            end_line=_end_line(node),
            params=_params_of(node, imports),
            docstring=_kdoc(node),
            is_async=is_async,
        ),
        param_types,
    )


def _string_value(node: Any) -> str:
    """Unquoted text of a string literal, else the node's text."""
    if node is not None and node.type == "string_literal":
        parts = [
            c for c in node.named_children
            if c.type in ("string_content", "string_fragment", "escape_sequence")
        ]
        return "".join(_text(c) for c in parts)
    return _text(node)


def _annotation_value(node: Any) -> str:
    """Unquoted text for a bare string-literal argument, raw text otherwise."""
    if node.type == "string_literal":
        return _string_value(node)
    named = node.named_children
    if node.type == "value_argument" and len(named) == 1 and named[0].type == "string_literal":
        return _string_value(named[0])
    return _text(node)


def _annotation(node: Any, payload: str | None = None) -> tuple[str, list[tuple[str | None, str]], int]:
    """(written name, [(arg name or None, text)], line) of an `annotation` node.

    `written` is the annotation's `user_type` as spelled, possibly dotted
    (`Get`, `org.springframework…GetMapping`); callers resolve identities
    through `_annotation_identity` and take the last segment for short-name
    tables. A use-site target (`@field:`) is not part of it. String-literal
    values are unquoted. `payload` carries the argument text of the
    grammar-quirk form, whose arguments sit in a bare parenthesized
    expression beside the annotation instead of inside it."""
    inv = _child_of_type(node, "constructor_invocation")
    ut = _child_of_type(inv, "user_type") if inv is not None else _child_of_type(node, "user_type")
    written = _text(ut)
    args: list[tuple[str | None, str]] = []
    if inv is not None:
        va = _child_of_type(inv, "value_arguments")
        if va is not None:
            for arg in va.named_children:
                if arg.type != "value_argument":
                    continue
                named = arg.named_children
                if named and any(c.type == "=" for c in arg.children):
                    label, value_node = _text(named[0]), named[-1]
                else:
                    label, value_node = None, arg
                args.append((label, _annotation_value(value_node)))
    elif payload is not None:
        args.append((None, payload))
    return written, args, _line(node)


def _route_path(ann_args: list[tuple[str | None, str]]) -> str:
    """Route of a mapping annotation: `path`, `value`, first positional;
    first alternative only."""
    named = {k: v for k, v in ann_args if k}
    positional = [v for k, v in ann_args if k is None]
    raw = named.get("path") or named.get("value") or (positional[0] if positional else "")
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].split(",")[0].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    return raw


def _class_route_and_security(
    node: Any,
    frameworks: set[str],
    class_prefix: str,
    class_middleware: list[str],
    adopted: list[Any] | None = None,
    imports: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Class-level `@RequestMapping` prefix and security middleware. `adopted`
    carries orphaned annotation nodes the grammar stripped from `modifiers`.
    Annotation names are resolved through `imports` like the entry walk's."""
    prefix = class_prefix
    middleware = list(class_middleware)
    anns: list[tuple[str, list[tuple[str | None, str]], int]] = []
    mods = _child_of_type(node, "modifiers")
    if mods is not None:
        anns.extend(_annotation(a) for a in mods.named_children if a.type == "annotation")
    anns.extend(_annotation(a, payload) for a, payload in (adopted or []))
    for short, ann_args, _ in (
        (_annotation_identity(w, imports), args, line) for w, args, line in anns
    ):
        if short in ("RestController", "Controller"):
            frameworks.add("spring")
        elif short == "RequestMapping":
            frameworks.add("spring")
            prefix = join_route(class_prefix, _route_path(ann_args))
        elif short in _SPRING_AUTH_ANNOTATIONS:
            mw = f"spring_security.{short}"
            if mw not in middleware:
                middleware.append(mw)
    return prefix, middleware


def _class_from(node: Any, prefix: str) -> Class | None:
    if node.type == "companion_object":
        cname = _companion_name(node)
    else:
        cname = _type_decl_name(node)
    if not cname:
        return None
    return Class(
        name=prefix + cname,
        line=_line(node),
        bases=_bases(node),
        docstring=_kdoc(node),
    )


def _merge_overloads(functions: list[Function]) -> list[Function]:
    """One record per qualname: line of the first overload, end line of the last,
    parameters of the first, union of calls/call sites/effects (design 5.3, D7).
    Call dedup tracks a set per qualname so a function with many overloads
    merges in time linear in the number of calls. Pure: the input records are
    never mutated -- a merged group gets a new record -- so the same list can
    be merged twice (the emit lookup of X3 and `analyze`'s own merge) and see
    the same values."""
    groups: dict[str, list[Function]] = {}
    for fn in functions:
        groups.setdefault(fn.qualname, []).append(fn)
    merged: list[Function] = []
    for fns in groups.values():
        first = fns[0]
        if len(fns) == 1:
            merged.append(first)
            continue
        calls: list[str] = []
        seen_calls: set[str] = set()
        call_sites: dict[str, int] = {}
        side_effects: list[SideEffect] = []
        end_line = first.end_line
        for fn in fns:
            end_line = max(end_line, fn.end_line)
            for call in fn.calls:
                if call not in seen_calls:
                    seen_calls.add(call)
                    calls.append(call)
            for site, line in fn.call_sites.items():
                call_sites.setdefault(site, line)
            side_effects.extend(fn.side_effects)
        merged.append(
            replace(
                first,
                end_line=end_line,
                calls=calls,
                call_sites=call_sites,
                side_effects=side_effects,
            )
        )
    return sorted(merged, key=lambda f: (f.line, f.qualname))


def _generic_call_callee(node: Any) -> Any | None:
    """Callee of the comparison-shaped mis-parse of a call with explicit type
    arguments: `callee<Type>(args)` never becomes a `call_expression` (grammar
    limitation), it parses as nested `binary_expression`s -- `<callee> < Type >
    ( args )`. Return the callee node (a bare identifier or a navigation
    expression) when `node` is exactly that shape, else None. The right operand
    of `>` must be a `parenthesized_expression`: a real comparison
    (`item.remove < x > y`) has a plain operand there and is not a call."""
    kids = node.children
    if len(kids) < 3 or kids[1].type != ">" or kids[0].type != "binary_expression":
        return None
    if kids[2].type != "parenthesized_expression":
        return None
    left = kids[0].children
    if len(left) < 3 or left[1].type != "<":
        return None
    callee = left[0]
    if callee.type not in ("identifier", "navigation_expression"):
        return None
    return callee


class KotlinAnalyzer:
    """Offline analyzer for Kotlin sources (`.kt` and `.kts`); parse, never execute."""

    languages = LANGUAGES

    def __init__(self) -> None:
        if not available():
            raise RuntimeError("tree-sitter-kotlin is not installed")
        self._parser = _PARSER
        self._source_bytes = b""  # the bytes behind the current tree; set per analyze()

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        rel = source.rel
        module = Module(
            path=rel,
            language="kotlin",
            name="",
            lines=len(text.splitlines()),
        )
        result = FileResult(module=module)

        if text.startswith("\ufeff"):
            text = text[1:]  # a BOM is not code; dropping it keeps line numbers
        try:
            source_bytes = text.encode("utf-8")
            has_surrogates = False
        except UnicodeEncodeError:
            # Lone surrogates cannot encode; replace them so parsing proceeds.
            source_bytes = text.encode("utf-8", errors="replace")
            has_surrogates = True
        self._source_bytes = source_bytes
        tree = self._parser.parse(source_bytes)
        root = tree.root_node
        had_error = root.has_error
        if had_error and ("\ufffd" in text or has_surrogates):
            # The text reached the parser with replacement characters (or held
            # surrogates that became them): re-parse once with them replaced so
            # the text around them still parses. The file still reports its
            # parse error.
            repaired_text = re.sub("[\ufffd\ud800-\udfff]", "_", text)
            repaired_bytes = repaired_text.encode("utf-8", errors="replace")
            repaired = self._parser.parse(repaired_bytes)
            if not repaired.root_node.has_error:
                tree = repaired
                root = repaired.root_node
                self._source_bytes = repaired_bytes
        if had_error or has_surrogates:
            module.parse_error = PARSE_ERROR

        # Pass 1: package, imports, module name, top-level functions and properties.
        package_name = ""
        wildcard_imports: list[str] = []
        ktor_import = False
        first_type: str | None = None
        top_level_fn_names: set[str] = set()
        top_level_props: dict[str, str | None] = {}
        for child in root.named_children:
            if child.type == "package_header":
                path_node = next(iter(child.named_children), None)
                if path_node is not None:
                    package_name = _text(path_node)
            elif child.type == "import":
                named = child.named_children
                if not named:
                    continue
                path = _text(named[0])
                if path.startswith(_KTOR_IMPORT_PREFIX):
                    ktor_import = True
                if any(c.type == "*" for c in child.children):
                    wildcard_imports.append(path)
                elif len(named) > 1:
                    module.imports[_text(named[1])] = path
                else:
                    module.imports[path.rsplit(".", 1)[-1]] = path
            elif child.type == "function_declaration":
                name_node = child.child_by_field_name("name")
                if name_node is not None:
                    top_level_fn_names.add(_text(name_node))
            elif child.type == "property_declaration":
                name, ptype, is_property, init_type = _property_decl(child)
                if name and is_property:
                    top_level_props[name] = (_scope_type(ptype) or init_type) if ptype else init_type
            elif child.type in ("class_declaration", "object_declaration") and first_type is None:
                first_type = _type_decl_name(child) or None
            elif child.type == "annotated_expression" and first_type is None:
                # A class the grammar wrapped in an annotation expression can
                # be the file's first type; it names the module like any other
                # (design 5.3).
                wrapped = _wrapped_class(child)
                if wrapped is not None:
                    first_type = wrapped[1] or None

        module.name = module_name(package_name, first_type, rel)
        file_types: dict[str, list[str]] = {}
        file_type_methods: dict[str, set[str]] = {}
        _scan_file_types(root, file_types, file_type_methods)
        exposed_evidence = any(
            path.startswith(EXPOSED_IMPORT_PREFIX)
            for path in (*module.imports.values(), *wildcard_imports)
        ) or any(_base_name(b).endswith("Table") for bases in file_types.values() for b in bases)
        ctx = _FileContext(
            module.name,
            package_name,
            module.imports,
            wildcard_imports,
            top_level_fn_names,
            top_level_props,
            file_types,
            file_type_methods,
            exposed_evidence,
            rel,
        )

        # Ktor route discovery (PR 2, Task 1): the occurrences Task 2 turns
        # into entry points. Computed once from the final `root` before Pass 2
        # attributes request bodies to declarations; nothing else changes here
        # (no entry point, no function, no effect); Task 7: `has_root` carries
        # the walked-root evidence `analyze` needs for the `ktor` file tag. A
        # builder nest past `_MAX_NESTING_DEPTH` (fix F7) is reported through
        # the same `parse_error` channel PR 1 uses for its declaration cap.
        # Task 5: the pass also indexes this file's `fun Route.x()` groups
        # (it reads `ctx.imports`, built above, for the explicit-import
        # shadow check) and expands them at same-file call sites.
        discovery = _ktor_routes(root, text, ctx.imports)
        ctx.ktor_routes = discovery.routes
        if discovery.nesting_cap_line is not None:
            note = (
                f"Ktor routing nested deeper than {_MAX_NESTING_DEPTH} levels"
                f" was not read (line {discovery.nesting_cap_line})"
            )
            module.parse_error = (
                f"{module.parse_error}; {note}" if module.parse_error else note
            )
        if discovery.path_cap_line is not None:
            # Fix Q4 (D5): one line-bearing note per file, after the existing
            # error and after the nesting note.
            note = (
                "Ktor route path truncated to"
                f" {_KTOR_DISPLAY_PATH_CAP} characters"
                f" (line {discovery.path_cap_line})"
            )
            module.parse_error = (
                f"{module.parse_error}; {note}" if module.parse_error else note
            )
        if discovery.group_notes:
            # Task 5 (T7): the group notes ride the same channel, in
            # first-occurrence order, after the path-cap note -- joined once,
            # so the prefix is never re-copied per note.
            parts = [module.parse_error] if module.parse_error else []
            parts.extend(discovery.group_notes)
            module.parse_error = "; ".join(parts)
        # N5: one walk-time record per occurrence with a callback, registered
        # before Pass 2 so every body walk and the declaration walk can meet
        # and collect the lambdas on the spot.
        self._register_ktor_handlers(ctx)
        # Ruling V: collect the local-function names and the per-class member
        # names once per file, only when some route carries a `::reference`
        # (nothing else reads them).
        if any(o.reference is not None for o in ctx.ktor_routes):
            ctx.ktor_local_fn_names = _ktor_local_function_names(root)
            ctx.ktor_member_fn_names = _ktor_member_function_names(root)

        # Pass 2: declarations and bodies, walking through ERROR nodes.
        classes: list[Class] = []
        functions: list[Function] = []
        entry_points: list[EntryPoint] = []
        frameworks: set[str] = set()
        if ktor_import or discovery.has_root:
            # Task 7: the `ktor` file tag -- an `io.ktor.` import (explicit
            # or wildcard) or any recognized root. The pipeline unions the
            # root-manifest tags of `from_manifests` with each file's set
            # into `summary.frameworks`; this per-file set never holds a
            # manifest tag.
            frameworks.add("ktor")
        lost_wrapped: list[int] = []
        cap_line = self._walk_declarations(
            root, "", classes, functions, [], None, ctx, entry_points, frameworks,
            lost_wrapped=lost_wrapped,
        )
        # N8: nothing a walk met stays uncollected. N9: the synthetic
        # functions join `_merge_overloads`' input and the entry points join
        # `entry_points` before their existing sorts.
        self._collect_unmet_ktor_handlers(ctx)
        ktor_functions, ktor_entries = self._emit_ktor(ctx, functions)
        functions.extend(ktor_functions)
        entry_points.extend(ktor_entries)
        if ctx.ktor_inputs_cut_line is not None:
            # Ruling W: one note per file, after the error, nesting and
            # truncated-path notes.
            note = (
                "Ktor handler inputs cut at"
                f" {_KTOR_MAX_INPUTS} reads (line {ctx.ktor_inputs_cut_line})"
            )
            module.parse_error = f"{module.parse_error}; {note}" if module.parse_error else note
        module.classes = sorted(classes, key=lambda c: (c.line, c.name))
        module.functions = _merge_overloads(functions)
        result.entry_points = sorted(entry_points, key=lambda e: e.line)
        result.frameworks = frameworks
        if had_error:
            module.parse_error += self._guard_suffix(text, module.functions, ctx.emitted_lines, ctx.imports)
        if cap_line is not None:
            note = (
                f"declarations nested deeper than {_MAX_NESTING_DEPTH} levels"
                f" were not read (line {cap_line})"
            )
            module.parse_error = f"{module.parse_error}; {note}" if module.parse_error else note
        if lost_wrapped:
            # A declaration-level annotation expression the parser swallowed
            # and that could not be recovered (item 27): never silent.
            shown = ", ".join(str(line) for line in lost_wrapped[:5])
            if len(lost_wrapped) > 5:
                shown += ", …"
            n = len(lost_wrapped)
            plural = "s" if n != 1 else ""
            note = f"{n} declaration{plural} not parsed (line{plural} {shown})"
            module.parse_error = f"{module.parse_error}; {note}" if module.parse_error else note
        # Task 8: the Ktor parser-coverage guard rides the same channel last,
        # after the declaration-cap and wrapped-declaration notes. The gate is
        # the ORIGINAL parse flag (`had_error`, captured before any repair);
        # the emitted-line membership set is built only under it, from the
        # Ktor-only entries returned by `_emit_ktor`. Report only: nothing is
        # recovered, re-parsed, or rewritten, and the lost lines never reach
        # Spring's declaration exclusion above.
        if had_error:
            module.parse_error += _ktor_guard_suffix(
                text, {e.line for e in ktor_entries if e.line > 0}, had_error=True
            )
        return result

    def _guard_suffix(
        self, text: str, functions: list[Function], emitted_lines: set[int], imports: dict[str, str]
    ) -> str:
        """Name what the parse error cost us: entry markers with no emitted
        entry, then `fun` declarations outside every known function span."""
        stripped = strip_noncode(text)
        suffix = ""
        lost = lost_entry_lines(entry_marker_lines(stripped, imports), emitted_lines)
        if lost:
            shown = ", ".join(str(line) for line in lost[:5])
            if len(lost) > 5:
                shown += ", …"
            n = len(lost)
            plural = "s" if n != 1 else ""
            suffix += f"; {n} entry point{plural} not parsed (line{plural} {shown})"
        spans = sorted((f.line, f.end_line) for f in functions)
        # One linear pass: matches arrive in position (== line) order, the
        # newline scan advances a single cursor, and the span cursor only ever
        # moves forward, so a 1 MB file costs O(N) instead of O(N * matches).
        starts = [m.start() for m in _FUN_DECL_RE.finditer(stripped)]
        match_lines: list[int] = []
        pos = 0
        line_no = 1
        for start in starts:
            while pos < start:
                nl = stripped.find("\n", pos, start)
                if nl == -1:
                    pos = start
                    break
                line_no += 1
                pos = nl + 1
            match_lines.append(line_no)
        # The `fun` line each lost marker belongs to is that marker's own
        # declaration, not an extra lost declaration (m6).
        excluded: set[int] = set()
        mi = 0
        for marker in lost:
            while mi < len(match_lines) and match_lines[mi] < marker:
                mi += 1
            if mi < len(match_lines):
                excluded.add(match_lines[mi])
                mi += 1
        span_idx = 0
        unparsed = 0
        for line_no in match_lines:
            if line_no in excluded:
                continue
            while span_idx < len(spans) and spans[span_idx][1] < line_no:
                span_idx += 1
            if not (span_idx < len(spans) and spans[span_idx][0] <= line_no):
                unparsed += 1
        if unparsed:
            suffix += f"; about {unparsed} other declaration{'s' if unparsed != 1 else ''} not parsed"
        return suffix

    def _walk_declarations(
        self,
        node: Any,
        prefix: str,
        classes: list[Class],
        functions: list[Function],
        owner_methods: list[str],
        class_scope: _ClassScope | None,
        ctx: _FileContext,
        entry_points: list[EntryPoint],
        frameworks: set[str],
        class_prefix: str = "",
        class_middleware: list[str] | None = None,
        lost_wrapped: list[int] | None = None,
    ) -> int | None:
        """Declarations and bodies in source order via an explicit stack: valid
        files can nest deeper than Python's recursion limit, and the pipeline
        never catches analyzer exceptions. Each frame's work runs when the frame
        is popped; children are pushed in reverse so the pop order (and every
        emission order, including `classes`, which the golden files pin) matches
        the old recursive preorder. Function bodies are never descended into
        from here -- `_collect_calls` owns them. Declarations nested deeper than
        `_MAX_NESTING_DEPTH` levels are not read: their qualified names would
        cost quadratic time and memory. Returns the line of the first skipped
        declaration (pop order is source order), or None when nothing was
        skipped."""
        if class_middleware is None:
            class_middleware = []
        if lost_wrapped is None:
            lost_wrapped = []
        cap_line: int | None = None
        stack: list[tuple[Any, str, list[str], _ClassScope | None, str, list[str], list[Any], int]] = [
            (node, prefix, owner_methods, class_scope, class_prefix, class_middleware, [], 0)
        ]
        while stack:
            node, prefix, owner_methods, class_scope, class_prefix, class_middleware, adopted, depth = stack.pop()
            kind = node.type
            if _is_declaration_kind(kind) and depth > _MAX_NESTING_DEPTH:
                # Below the nesting cap: not read (pop order is source order,
                # so this is the line where the cap was first hit).
                if cap_line is None:
                    cap_line = _line(node)
                continue
            if kind in ("class_declaration", "object_declaration", "companion_object"):
                cls = _class_from(node, prefix)
                if cls is None:
                    continue
                classes.append(cls)
                class_prefix, class_middleware = _class_route_and_security(
                    node, frameworks, class_prefix, class_middleware, adopted, ctx.imports
                )
                if kind == "companion_object":
                    if class_scope is not None and class_scope.companion is not None:
                        scope = class_scope.companion  # built eagerly by _class_scope
                    else:
                        scope = _class_scope(node, class_scope)
                        if class_scope is not None:
                            class_scope.companion = scope
                    class_scope = scope
                else:
                    class_scope = _class_scope(node, None)
                owner_methods = cls.methods
                prefix = cls.name + "."
            elif kind == "function_declaration":
                fn, param_types = _function_from(node, prefix, owner_methods, ctx.imports)
                if fn is not None:
                    functions.append(fn)
                    if ctx.ktor_routes:
                        # Task 4: keep the body for a route's `::handler`
                        # reference to scan (overloads each keep theirs; the
                        # scan itself runs only when a reference names this
                        # qualname). Pure recording: nothing is walked here.
                        fn_body = _child_of_type(node, "function_body")
                        if fn_body is not None:
                            ctx.fn_bodies.setdefault(fn.qualname, []).append(fn_body)
                    calls: list[str] = []
                    call_sites: dict[str, int] = {}
                    side_effects: list[SideEffect] = []
                    body = _child_of_type(node, "function_body")
                    if body is not None:
                        self._collect_calls(
                            body, dict(param_types), class_scope, prefix[:-1] or "",
                            _scope_type(_extension_receiver(node)),
                            class_scope.methods if class_scope is not None else set(),
                            calls, call_sites, side_effects, ctx
                        )
                    fn.calls = sorted(set(calls))
                    fn.call_sites = call_sites
                    fn.side_effects = side_effects
                    self._entries_for_function(
                        node, fn, class_prefix, class_middleware, entry_points, frameworks, ctx, adopted
                    )
                    continue  # bodies are not declaration scope; never descend
            elif kind == "anonymous_initializer" and class_scope is not None:
                # An `init { }` block counts as a body (design 5.3); it has no
                # declared name, so it gets the JVM constructor qualname.
                calls: list[str] = []
                call_sites: dict[str, int] = {}
                side_effects: list[SideEffect] = []
                self._collect_calls(
                    node, {}, class_scope, prefix[:-1] or "", None, set(),
                    calls, call_sites, side_effects, ctx
                )
                functions.append(
                    Function(
                        qualname=_member_qualname(prefix, "<init>"),
                        line=_line(node),
                        end_line=_end_line(node),
                        calls=calls,
                        call_sites=call_sites,
                        side_effects=side_effects,
                    )
                )
                continue  # never descend
            if kind in ("annotated_lambda", "lambda_literal") and ctx.ktor_handlers:
                record = ctx.ktor_handlers.get((node.start_byte, node.end_byte))
                if record is not None and not record.collected:
                    # N7, ruling N (G2): a handler lambda inside a property
                    # initializer, met outside every function body -- a
                    # named-argument handler has no `annotated_lambda` node,
                    # so its `lambda_literal` carries the registered span.
                    # Collect it on the spot with an empty locals map and this
                    # frame's class context (the property keeps the class's
                    # scope, prefix and methods; a property has no extension
                    # receiver), then descend no further.
                    record.collected = True
                    if record.body is not None:
                        self._collect_calls(
                            record.body, {}, class_scope, prefix[:-1] or "", None,
                            class_scope.methods if class_scope is not None else set(),
                            record.calls, record.call_sites, record.side_effects, ctx
                        )
                    continue  # no descent
            # Pair orphaned annotation groups (grammar quirk: a type or function
            # with 2+ annotations after a comment loses its `modifiers` node)
            # with the declaration sibling that follows them, when that
            # declaration has no `modifiers` of its own (never double-apply).
            children = list(node.named_children)
            adopted_map: dict[int, list[Any]] = {}
            handled: set[int] = set()
            pending: list[Any] = []
            for child in children:
                child_kind = child.type
                if child_kind == "annotated_expression":
                    # A nested frame of the same kind is deeper inside the
                    # same annotation chain: report the unrecovered line once,
                    # from the frame that holds the chain head.
                    wrapped = (
                        _wrapped_class(child)
                        if depth < _MAX_NESTING_DEPTH and kind != "annotated_expression"
                        else None  # the wrapped class would sit below the cap
                    )
                    if wrapped is not None:
                        # The grammar wrapped the declaration itself (a
                        # multi-annotation class group swallowed into an
                        # expression). Treat it as the class declaration it
                        # is: the annotations are its modifiers, the lambda
                        # literal is its class body. The frame values stay
                        # untouched so later siblings do not inherit this
                        # class's route prefix. Body-less: the class has no
                        # body frame; its terminal's trailing children are
                        # the declarations that follow, so the terminal goes
                        # back on the stack to be walked like this frame's
                        # siblings (the next wrapped chain nests inside it
                        # and is recovered the same way).
                        ann_nodes, cname, body, terminal = wrapped
                        cls = Class(name=prefix + cname, line=_line(child), bases=[], docstring=_kdoc(child))
                        classes.append(cls)
                        local_prefix, local_middleware = _class_route_and_security(
                            child, frameworks, class_prefix, class_middleware,
                            [(a, None) for a in (*[a for a, _ in pending], *ann_nodes)],
                            ctx.imports,
                        )
                        if body is not None:
                            stack.append(
                                (
                                    body, cls.name + ".", cls.methods,
                                    _class_scope_from_body(body, None),
                                    local_prefix, local_middleware, [], depth + 1,
                                )
                            )
                        else:
                            stack.append(
                                (
                                    terminal, prefix, owner_methods, class_scope,
                                    class_prefix, class_middleware, [], depth,
                                )
                            )
                        pending = []
                        handled.add(id(child))
                        continue
                    lost_line = (
                        _unrecovered_decl_line(child)
                        if depth < _MAX_NESTING_DEPTH and kind != "annotated_expression"
                        else None
                    )
                    if lost_line is not None:
                        # A swallowed declaration that matches no recovered
                        # shape: report its line instead of dropping it.
                        lost_wrapped.append(lost_line)
                    # The group is computed once, at the chain head: a chain
                    # continuation frame would re-walk every annotation below
                    # it, which costs quadratic time on long chains (item 38).
                    # Nothing inside a chain frame consumes `pending`, so the
                    # continuation frames need no group of their own.
                    group = (
                        _annotations_of(child)
                        if kind != "annotated_expression"
                        else None
                    )
                    if group is not None:
                        pending.extend(group)
                    else:
                        pending = []
                    continue
                if child_kind in ("block_comment", "line_comment"):
                    continue
                if child_kind == "ERROR":
                    # Parser debris on a broken file, not an unrelated
                    # declaration (item 52): it must not clear a pending
                    # group whose class follows it.
                    continue
                if child_kind in ("class_declaration", "object_declaration", "companion_object", "function_declaration"):
                    if pending:
                        # Never double-apply: a declaration that carries
                        # annotations of its own keeps them. But a
                        # `modifiers` node holding only bare class keywords
                        # (`data`, `internal`, … -- no annotations) must
                        # still adopt the orphaned group: the quirk stripped
                        # the annotations from beside those keywords (item
                        # 34), and refusing adoption there loses the
                        # declaration's class-level route prefix.
                        mods = _child_of_type(child, "modifiers")
                        if mods is None or not any(
                            m.type == "annotation" for m in mods.named_children
                        ):
                            adopted_map[id(child)] = pending
                        pending = []
                else:
                    # Any other sibling breaks the group's adjacency (item
                    # 40): a group is adopted only by the declaration that
                    # follows it directly (comments may sit between). A
                    # property or statement between the group and the next
                    # declaration means the group belongs to nothing and
                    # must not leak onto that declaration.
                    pending = []
            for child in reversed(children):
                if id(child) in handled:
                    continue
                if child.type in ("user_type", "qualified_identifier"):
                    # A type reference holds only identifier names -- never a
                    # declaration -- so a 200,000-character declared type must
                    # not cost one frame per dot (item 43). The child loop
                    # above still sees it, so a group's adjacency is cleared
                    # by it exactly as before.
                    continue
                child_depth = depth + 1 if _is_declaration_kind(child.type) else depth
                stack.append(
                    (
                        child, prefix, owner_methods, class_scope, class_prefix,
                        class_middleware, adopted_map.get(id(child), []), child_depth,
                    )
                )
        return cap_line

    def _collect_calls(
        self,
        node: Any,
        locals_map: MutableMapping[str, str | None],
        class_scope: _ClassScope | None,
        enclosing: str,
        fn_receiver: str | None,
        declared_methods: set[str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        ctx: _FileContext,
    ) -> None:
        """Body walk in source order via an explicit stack: expression nesting
        (e.g. `a.b() * 600`) can exceed Python's recursion limit. Each frame's
        work runs when the frame is popped; children are pushed in reverse so
        registration and recording keep the source order the scope maps rely on."""
        stack: list[tuple[Any, str]] = [(node, "")]
        while stack:
            current, parent_type = stack.pop()
            if type(current) is _KtorRestore:
                # N6.3: a handler walk is finished; restore the enclosing
                # walk's own four outputs on the same stack.
                locals_map = current.locals_map
                calls = current.calls
                call_sites = current.call_sites
                side_effects = current.side_effects
                continue
            kind = current.type
            if kind in ("annotated_lambda", "lambda_literal") and ctx.ktor_handlers:
                record = ctx.ktor_handlers.get((current.start_byte, current.end_byte))
                if record is not None and not record.collected:
                    # N6, ruling N (G2): a registered handler lambda -- a
                    # named-argument handler has no `annotated_lambda` node,
                    # so its `lambda_literal` carries the registered span. The
                    # enclosing walk never pushes its children; the handler's
                    # own walk runs on the spot, swapped in through a sentinel
                    # frame and starting at the lambda_literal child (N6.4 --
                    # starting at the annotated_lambda would skip the
                    # handler's own body).
                    record.collected = True
                    if record.body is not None:
                        stack.append((_KtorRestore(locals_map, calls, call_sites, side_effects), ""))
                        # N6.1: the captured lexical snapshot -- every
                        # local declared before the registration stays
                        # visible through the shared parent map (never a
                        # copy: locals x handlers must not multiply), and
                        # anything declared inside the lambda -- its own
                        # parameters first of all -- lands in the first
                        # map and shadows. The walk runs to completion
                        # before the enclosing walk registers anything
                        # else, so the parent map holds exactly the
                        # pre-registration locals.
                        locals_map = ChainMap({}, locals_map)
                        calls = record.calls
                        call_sites = record.call_sites
                        side_effects = record.side_effects
                        stack.append((record.body, kind))
                    continue
                # record.collected (the handler walk's own start node, which
                # must fall through so its body is walked) or no record: the
                # normal branches decide.
            if kind == "call_expression":
                self._record_call(
                    current, locals_map, class_scope, enclosing, fn_receiver, declared_methods,
                    calls, call_sites, side_effects, ctx
                )
            elif kind == "binary_expression":
                # A call with explicit type arguments never becomes a
                # call_expression (grammar limitation): recover the
                # comparison-shaped mis-parse so the call is recorded and
                # classified like any other, for a bare callee (explicit
                # import, else recorded as written) and for a
                # receiver-qualified one alike.
                callee = _generic_call_callee(current)
                if callee is not None:
                    self._record_call(
                        current, locals_map, class_scope, enclosing, fn_receiver, declared_methods,
                        calls, call_sites, side_effects, ctx, callee
                    )
            elif kind == "property_declaration":
                name, ptype, is_property, init_type = _property_decl(current)
                if name and is_property:
                    locals_map[name] = (_scope_type(ptype) or init_type) if ptype else init_type
            elif kind == "variable_declaration" and parent_type != "property_declaration":
                # A for-loop / when-subject variable (properties handled above).
                pname_node = _child_of_type(current, "identifier")
                name = _text(pname_node)
                if name:
                    locals_map[name] = _scope_type(_declared_type(current))
            for child in reversed(current.named_children):
                stack.append((child, kind))

    def _register_ktor_handlers(self, ctx: _FileContext) -> None:
        """N5: one walk-time record per occurrence that has a callback, keyed
        by the lambda's byte span (Task 1 guarantees the spans are distinct:
        no handler lambda sits inside another). Built before Pass 2 so every
        walk can meet the lambdas; the record's `body` is the
        `lambda_literal` the walk starts at (N6.4) -- the node itself for a
        named-argument handler (ruling N), else the trailing lambda's child.
        It is also what the N8 safety net walks for a record no walk ever
        met."""
        for occurrence in ctx.ktor_routes:
            handler = occurrence.handler
            if handler is None:
                continue
            body = (
                handler
                if handler.type == "lambda_literal"
                else _child_of_type(handler, "lambda_literal")
            )
            key = (handler.start_byte, handler.end_byte)
            if key not in ctx.ktor_handlers:
                # Task 5 (T9): one record per handler span, ever -- a group
                # mounted under several prefixes repeats the same lambda, and
                # a second allocation could replace a record Pass 2 already
                # collected. First occurrence wins.
                ctx.ktor_handlers[key] = _KtorHandler(body)

    def _collect_unmet_ktor_handlers(self, ctx: _FileContext) -> None:
        """N8: after Pass 2, every record still uncollected -- for example
        under the declaration nesting cap, where `_walk_declarations` does not
        descend -- is collected once with an empty locals map and no class
        context. Every handler is therefore collected exactly once, and none
        is left empty by an unmet walk."""
        for record in ctx.ktor_handlers.values():
            if record.collected:
                continue
            record.collected = True
            if record.body is not None:
                self._collect_calls(
                    record.body, {}, None, "", None, set(),
                    record.calls, record.call_sites, record.side_effects, ctx
                )

    def _ktor_receiver_text(self, nav: Any) -> str | None:
        """A navigation chain normalized the way the resolver reads receivers
        (`_receiver_text` over the node's own bytes, comment-blind and
        whitespace-collapsed, capped like `_record_call`'s 400 so long chains
        stay O(1)), plus the `this.` strip: `this.call.x` reads as `call.x`.
        Ruling X: a chain whose own span is longer than the 400 bytes read
        here is never a tabled read -- the visible prefix of a truncated
        chain (`call.parameters…….other`) must not read as its first link.
        The chain is read whole -- its last link is part of what a binding
        receiver names (`call.parameters`) or is the method (`call.receive`)
        -- so the slice covers the node's own span. None when the chain has
        no links or is overlong."""
        named = nav.named_children
        if not named:
            return None
        if nav.end_byte - nav.start_byte > 400:
            return None
        raw = self._source_bytes[nav.start_byte : nav.end_byte]
        text = _receiver_text(raw.decode("utf-8", errors="replace"))
        if text.startswith("this."):
            text = text[len("this.") :]
        return text or None

    def _ktor_receive_type(self, call: Any) -> tuple[Any | None, str | None]:
        """(top-level type node, text as written, capped at `_CALL_NAME_CAP`)
        of a `receive` call's first type argument: `type_arguments` -> first
        `type_projection` -> its first non-comment, non-modifier type child,
        so `out Order?` and `out /* c */ Order?` read the same
        `nullable_type` as `Order?`. Nullability is that child's own node
        type -- the top-level one, never a `?` in the text -- so
        `List<Order?>` is non-nullable while `Order?` is nullable. The text
        is capped like every retained per-call string (ruling Z: a huge
        `List<  …  String>` reaches quadratic regexes downstream). (None,
        None) when there are no type arguments (`call.receive()`)."""
        type_args = _child_of_type(call, "type_arguments")
        if type_args is None:
            return None, None
        projection = next(
            (kid for kid in type_args.named_children if kid.type == "type_projection"),
            None,
        )
        type_node = (
            next(
                (
                    kid
                    for kid in projection.named_children
                    if kid.type not in _KTOR_TYPE_PROJECTION_SKIP
                ),
                None,
            )
            if projection is not None
            else None
        )
        return type_node, _ktor_cap(_text(type_node)) if type_node is not None else None

    def _ktor_raw_input(self, node: Any) -> tuple[str, str | None, bool, str] | None:
        """One binding-table input read as a route-independent raw tuple
        `(name, type, required, raw location)` (Task 4), or None when the
        node is no read or its key is not a literal. Receivers are matched by
        their exact normalized chain text, so `other.parameters` and
        `foo.call.parameters` never match. The raw location is
        `path_or_query` for `call.parameters` reads -- it resolves against a
        route's own path names -- or a concrete `query`/`header`/`cookie`/
        `body`/`form`. A generic call the grammar mis-parses as a comparison
        (`call.receive<Order>(typeInfo)`) is recovered through
        `_generic_call_callee`."""
        if node.type == "index_expression":
            named = node.named_children
            receiver = (
                self._ktor_receiver_text(named[0])
                if named and named[0].type == "navigation_expression"
                else None
            )
            base = _KTOR_INDEX_RECEIVERS.get(receiver or "")
            if base is None:
                return None
            # Only the first index argument is the key: `parameters["a", b]`
            # reads "a", `parameters[key, "fallback"]` reads no literal.
            index_arg = next(
                (kid for kid in named[1:] if kid.type not in _KTOR_COMMENT_NODES),
                None,
            )
            key = _ktor_string_key(index_arg)
            if key is None:
                return None
            return (key, "String?", False, base)
        if node.type == "call_expression":
            callee = node.named_children[0] if node.named_children else None
            if callee is None or callee.type != "navigation_expression":
                return None
            receiver = self._ktor_receiver_text(callee) or ""
            if receiver == "call.receive":
                type_node, type_text = self._ktor_receive_type(node)
                return ("body", type_text, type_node is None or type_node.type != "nullable_type", "body")
            if receiver == "call.receiveOrNull":
                _, type_text = self._ktor_receive_type(node)
                return ("body", type_text, False, "body")
            if receiver == "call.receiveParameters":
                return ("form", "Parameters", True, "form")
            if receiver == "call.receiveMultipart":
                return ("multipart", "MultiPartData", True, "form")
            if receiver in _KTOR_GETALL_RECEIVERS:
                args = _child_of_type(node, "value_arguments")
                first = next((kid for kid in args.named_children if kid.type == "value_argument"), None) if args is not None else None
                key = _ktor_string_key(_ktor_arg_expr(first)) if first is not None else None
                if key is None:
                    return None
                return (key, "List<String>", False, _KTOR_GETALL_RECEIVERS[receiver])
            return None
        if node.type == "binary_expression":
            return self._ktor_recovered_receive(node)
        return None

    def _ktor_recovered_receive(self, node: Any) -> tuple[str, str | None, bool, str] | None:
        """Raw `receive` tuple recovered from the comparison-shaped mis-parse
        of a generic call: `callee<Type>(args)` never becomes a
        `call_expression`, it parses as `<callee> < Type > ( args )`, so
        `_generic_call_callee` recovers the `call.receive` chain and the
        type text is the inner binary's `right` field. Only `receive` and
        `receiveOrNull` recover here (a nullable type argument parses as a
        real call and never reaches this shape)."""
        callee = _generic_call_callee(node)
        if callee is None or callee.type != "navigation_expression":
            return None
        receiver = self._ktor_receiver_text(callee) or ""
        if receiver not in ("call.receive", "call.receiveOrNull"):
            return None
        left = node.children[0] if node.children else None
        type_node = left.child_by_field_name("right") if left is not None else None
        # Capped like `_ktor_receive_type` (ruling Z): the recovered branch
        # of `call.receive<...>(args)` is the same retained per-call string,
        # not an uncapped copy.
        type_text = _ktor_cap(_text(type_node)) if type_node is not None else None
        return ("body", type_text, receiver == "call.receive", "body")

    def _ktor_extract_raw_inputs(
        self,
        ctx: _FileContext,
        start: Any,
        raws: list[tuple[str, str | None, bool, str]] | None = None,
        seen_raw: set[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str | None, bool, str]]:
        """The raw input reads of one body scope (Task 4): an explicit-stack
        walk (binding rule -- no recursion on nesting depth), matching each
        binding-table read in source order and deduplicating by
        `(name, raw location)` (first wins). When `raws`/`seen_raw` are
        passed (fix C6: a `::handler`'s overload bodies), the walk CONTINUES
        the caller's lists -- one ordered deduplication and one
        `_KTOR_MAX_INPUTS` budget across all of the bodies -- instead of
        giving each body its own. The walk stops at nested declarations and
        other registered Ktor handler spans -- everything else, including
        helper lambdas and control flow, stays in scope. Route-independent:
        the per-route classification (`_ktor_classify_raw`) runs separately,
        so a `::handler` body shared by many routes is scanned once, not
        once per route."""
        if raws is None:
            raws = []
            seen_raw = set()
        own = (start.start_byte, start.end_byte)
        stack = [start]
        while stack:
            node = stack.pop()
            kind = node.type
            if (node.start_byte, node.end_byte) != own and (
                kind in _KTOR_INPUT_STOP_KINDS
                or (node.start_byte, node.end_byte) in ctx.ktor_handlers
            ):
                continue
            raw = self._ktor_raw_input(node)
            if raw is not None and (raw[0], raw[3]) not in seen_raw:
                seen_raw.add((raw[0], raw[3]))
                raws.append(raw)
                if len(raws) > _KTOR_MAX_INPUTS:
                    # Ruling W: a 65th distinct read is collected and then
                    # the whole walk stops -- the caller tells "exactly 64"
                    # from "cut" by the raws' length and truncates to 64.
                    break
            stack.extend(reversed(node.named_children))
        return raws

    def _emit_ktor(
        self, ctx: _FileContext, functions: list[Function]
    ) -> tuple[list[Function], list[EntryPoint]]:
        """N9: after Pass 2 and N8, one synthetic Function and one entry point
        per occurrence, in discovery order (N1-N4).

        The qualname is `<METHOD /path>` the first time that base text is used
        in the file, then `<METHOD /path> #2`, `#3`, ... counted per base, in
        discovery order; the base text is `f"{method} {path}"`, cut to
        `_CALL_NAME_CAP` characters in the project's style (`text[:119] +
        "…"`, length 120) when longer. The entry keeps the whole display path
        as its name. A callback yields the record the walk filled (N2); a
        reference delegates by the exact registered key when -- and only when
        -- the reference names a function of this file collected in Pass 2
        and its text is not one of the three shadowing sources (ruling V and
        fixes C8/C10: a local function's name, a member function of a
        class-like enclosing the route's routing root -- matched by the
        class-like's declaration span, never by a name -- or an explicitly
        imported name; PR 1 does not index local functions and an
        unqualified reference binds to the implicit receiver or the import
        first; an inherited member, a `with(x) { }` receiver's member, or a
        top-level extension function whose receiver is an enclosing class
        does not shadow -- the extension is recorded under its plain
        function name, so with a same-name top-level function the two
        records merge by qualname), never a bare
        name (an unresolvable reference must not
        silently resolve to a namesake), and the named function keeps its
        own effects (N3). No synthetic Function is registered when the
        analyzer could not read the handler (rulings V′ and V″): an
        unresolvable or shadowed reference, a function-typed variable, or no
        handler at all -- only the entry point, with its path params, so the
        flow tracer's explicit unresolved-handler path takes over and no
        empty stub reports an unread handler as read."""
        functions_out: list[Function] = []
        entries: list[EntryPoint] = []
        counts: dict[str, int] = {}
        # X3: the reference target's span is the merged record's (first
        # overload's `line`, last overload's `end_line`) -- the record the
        # resolver and the flow tracer hold. Lookup only: `analyze` still
        # merges the full list exactly as before. Built only when some
        # occurrence carries a reference -- the merge is wasted work
        # otherwise (every handler lambda bypasses this map).
        by_qualname: dict[str, Function] = {}
        if any(o.reference is not None for o in ctx.ktor_routes):
            by_qualname = {f.qualname: f for f in _merge_overloads(functions)}
        # Task 4: a `::handler` body shared by R routes is scanned once, not
        # R times -- the raw (route-independent) reads are cached by handler
        # key (the `::reference`, or the lambda's byte span) and classified
        # against each route's own path names. Ruling W(b): routes that share
        # a handler AND the same `path_names` share one list of input `Param`
        # objects; every route still gets its own `params` list and the
        # entry point its own copy.
        raw_by_key: dict[Any, list[tuple[str, str | None, bool, str]]] = {}
        inputs_by_key: dict[tuple[Any, tuple[str, ...]], list[Param]] = {}
        for occurrence in ctx.ktor_routes:
            base = f"{occurrence.method} {occurrence.path}"
            if len(base) > _CALL_NAME_CAP:
                base = base[:119] + "…"
            seen = counts.get(base, 0)
            counts[base] = seen + 1
            qualname = f"<{base}>" if seen == 0 else f"<{base}> #{seen + 1}"
            handler = occurrence.handler
            record = (
                ctx.ktor_handlers.get((handler.start_byte, handler.end_byte))
                if handler is not None else None
            )
            # Task 4: the route's own path parameters first (route order),
            # then the handler's input reads (source order), deduplicated by
            # `(name, location)` with the real path parameter winning a name
            # collision. The list lands on the synthetic Function --
            # pipeline `_resolve_handlers` copies it -- and on the entry
            # point; a `::handler` reference's named function keeps its own
            # params untouched, and its body is scanned only here (once for
            # all routes sharing the reference).
            path_params, route_names = _ktor_path_params(occurrence.path_names)
            seen_params = {(p.name, p.location) for p in path_params}
            inputs: list[Param] = []
            shadowed = (
                occurrence.reference is not None
                and (
                    _KTOR_CHAIN_TRUNCATED in occurrence.enclosing_classes
                    # Ruling V: a chain truncated at the depth cap is never
                    # resolved -- PR 1 does not read declarations that deep,
                    # so the member cannot be matched; fail closed.
                    or any(
                        occurrence.reference in ctx.ktor_member_fn_names.get(span, _EMPTY)
                        for span in occurrence.enclosing_classes
                    )
                )
            )
            resolved_ref = (
                occurrence.reference is not None
                and occurrence.reference not in ctx.ktor_local_fn_names  # ruling V
                and not shadowed  # ruling V (C10): an enclosing class-like member binds first
                and occurrence.reference not in ctx.imports  # ruling V (C8): an explicit import outranks the file
                and occurrence.reference in by_qualname
            )
            if handler is not None or resolved_ref:
                # Ruling W (fix C6): one scan and one classified list per
                # (handler, path_names); a reference's overload bodies share
                # one deduplication and one `_KTOR_MAX_INPUTS` budget, so at
                # most that many distinct reads survive, and a cut is
                # recorded once with the first route's line.
                key: Any = (
                    occurrence.reference if resolved_ref
                    else (handler.start_byte, handler.end_byte)
                )
                raws = raw_by_key.get(key)
                if raws is None:
                    if resolved_ref:
                        raws = []
                        seen: set[tuple[str, str]] = set()
                        for body in ctx.fn_bodies.get(occurrence.reference, ()):
                            self._ktor_extract_raw_inputs(ctx, body, raws, seen)
                            if len(raws) > _KTOR_MAX_INPUTS:
                                # C10's minor cut: once the shared budget is
                                # past the cap, the remaining overload bodies
                                # cannot add a read that survives the
                                # truncation -- do not enter them.
                                break
                    elif record is not None and record.body is not None:
                        raws = self._ktor_extract_raw_inputs(ctx, record.body)
                    else:
                        raws = []
                    raw_by_key[key] = raws
                cut = len(raws) > _KTOR_MAX_INPUTS
                if cut and ctx.ktor_inputs_cut_line is None:
                    ctx.ktor_inputs_cut_line = occurrence.line
                cache_key = (key, occurrence.path_names)
                shared = inputs_by_key.get(cache_key)
                if shared is None:
                    shared = []
                    for raw in raws[:_KTOR_MAX_INPUTS]:
                        param = _ktor_classify_raw(raw, route_names, seen_params)
                        if param is not None:
                            shared.append(param)
                    inputs_by_key[cache_key] = shared
                inputs = shared
            params = path_params + inputs
            fn: Function | None = None
            if handler is not None:
                # N2: what the on-the-spot collection recorded for the
                # lambda's body, in its own order.
                fn = Function(
                    qualname=qualname,
                    line=occurrence.line,
                    end_line=_end_line(handler),
                    params=params,
                    decorators=[],
                    calls=sorted(set(record.calls)) if record is not None else [],
                    call_sites=dict(record.call_sites) if record is not None else {},
                    side_effects=list(record.side_effects) if record is not None else [],
                    docstring="",
                    is_async=True,
                )
            elif resolved_ref:
                # N3: delegate by the exact local key; the named function
                # keeps its own calls and effects.
                named = by_qualname[occurrence.reference]
                target = f"{ctx.rel}::{occurrence.reference}"
                fn = Function(
                    qualname=qualname,
                    line=named.line,
                    end_line=named.end_line,
                    params=params,
                    decorators=[],
                    calls=[target],
                    call_sites={target: occurrence.line},
                    side_effects=[],
                    docstring="",
                    is_async=True,
                )
            else:
                # Rulings V′ and V″: the analyzer could not read the handler
                # -- an unresolvable or shadowed reference, a function-typed
                # variable, or no handler at all -- so no synthetic Function
                # at all; the entry point alone (below, with its path
                # params) keeps the route visible and the flow tracer's
                # explicit unresolved-handler path takes over.
                pass
            if fn is not None:
                functions_out.append(fn)
            entries.append(EntryPoint(
                kind="http_route",
                framework="ktor",
                handler=f"{ctx.rel}::{qualname}",
                file=ctx.rel,
                line=occurrence.line,
                name=f"{occurrence.method} {occurrence.path}",
                method=occurrence.method,
                path=occurrence.path,
                params=list(params),  # own list: fn and ep never alias
                middleware=list(occurrence.middleware),
            ))
        return functions_out, entries

    def _record_call(
        self,
        call_node: Any,
        locals_map: MutableMapping[str, str | None],
        class_scope: _ClassScope | None,
        enclosing: str,
        fn_receiver: str | None,
        declared_methods: set[str],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
        ctx: _FileContext,
        callee: Any | None = None,
    ) -> None:
        """Record one call and classify it. `callee` overrides the call node's
        own first child -- the comparison-shaped mis-parse of a generic call
        (`_generic_call_callee`) passes the callee it recovered."""
        if callee is None:
            callee = call_node.named_children[0] if call_node.named_children else None
        if callee is None:
            return
        line = _line(call_node)
        receiver: str | None = None
        if callee.type == "identifier":
            method = _text(callee)
            first = method.split(".")[0]
            if first[:1].isupper() and (method in ctx.file_types or first in ctx.imports):
                return  # a constructor call (`OrderService()`), not a method call
        elif callee.type == "navigation_expression":
            named = callee.named_children
            method_node = named[-1] if named else None
            if method_node is None or method_node.type != "identifier":
                return
            method = _text(method_node)
            # Receiver text from the node's own bytes, capped at 400: long
            # receiver chains are unresolvable by design, and the cap keeps
            # chain links O(1) instead of O(chain length) (R3). Comments and
            # line breaks inside the navigation are dropped so the receiver
            # stays the identifier path the scope maps can resolve.
            start = callee.start_byte
            gap_end = method_node.start_byte
            raw = self._source_bytes[start : min(gap_end, start + 400)]
            receiver = _receiver_text(raw.decode("utf-8", errors="replace"))
        else:
            return

        decl_type = ""  # declared type of the receiver, for the classifier
        known_type_ref = False  # receiver is a type declared/imported in this file
        facts: _TypeFacts | None = None  # type-derived classifier facts (item 43)

        name: str
        if receiver is None or receiver == "this":
            # Bare call precedence: an explicit import records its full path
            # (Kotlin imports top-level functions and classes alike); a
            # same-file top-level/extension function stays bare; an extension
            # receiver resolves its members through the receiver type; a
            # method the enclosing class declares is class-qualified; any
            # other bare call is recorded as written.
            if method in ctx.imports:
                name = ctx.imports[method]
            elif method in ctx.top_level_fn_names:
                name = method
            elif fn_receiver is not None:
                decl_type = fn_receiver
                facts = _type_facts_of(decl_type, ctx)
                name = _qualified_call_name(facts.module, facts.tqualname, method, receiver)
            elif class_scope is not None and enclosing and method in declared_methods:
                # Length check first (item 50): a long enclosing-class name
                # must not be rebuilt per call; the call is recorded as
                # written instead, like `_qualified_call_name` does.
                if len(ctx.module_name) + len(enclosing) + len(method) + 2 > _CALL_NAME_CAP:
                    name = method
                else:
                    name = f"{ctx.module_name}.{enclosing}.{method}"
            else:
                name = method
        elif "(" in receiver or "[" in receiver or "super" in receiver.split("."):
            # A call/index result or a super receiver: recorded as written;
            # the resolver never treats these as resolvable names. This branch
            # runs before the `this.<property>` one: `this.build()` contains a
            # call, so it is a call result, not a property path.
            name = f"{receiver}.{method}"
        elif receiver.startswith("this.") and receiver.count(".") == 1:
            # `this.X` names a property or constructor parameter of the
            # enclosing class chain; resolve it through the class tables
            # alone. Unresolved, it is recorded as written.
            found = _lookup_member(receiver[len("this."):], class_scope)
            if isinstance(found, str) and found:
                decl_type = found
            if decl_type:
                facts = _type_facts_of(decl_type, ctx)
                name = _qualified_call_name(facts.module, facts.tqualname, method, receiver)
            else:
                name = f"{receiver}.{method}"
        else:
            found = _lookup(receiver, locals_map, class_scope, ctx.top_level_props)
            if found is not _UNRESOLVED:
                # A declared-but-untyped local (inferred from a non-constructor
                # initializer) has no resolvable type: normalize to "" here so
                # it never reaches string methods, while lookups still tell
                # "unknown" apart from "undeclared" (R1).
                decl_type = found if isinstance(found, str) else ""
            elif receiver.split(".")[0][:1].isupper():
                # Not a variable: a type reference in this file, an import,
                # or the same package (design 5.4). A type declared in this
                # file without the method on itself is reached through its
                # companion (m4): `Outer.m()` -> `pkg.Outer.Outer.Companion.m`.
                decl_type = receiver
                first = receiver.split(".")[0]
                known_type_ref = first in ctx.file_types or first in ctx.imports
                if (
                    "." not in receiver
                    and receiver in ctx.file_types
                    and method not in ctx.file_type_methods.get(receiver, ())
                ):
                    decl_type = receiver + ".Companion"
            # else: unknown receiver, recorded as written with no declared type
            if decl_type:
                facts = _type_facts_of(decl_type, ctx)
                name = _qualified_call_name(facts.module, facts.tqualname, method, receiver)
            else:
                name = f"{receiver}.{method}"

        # Cap stored call strings: a call this long is unresolvable noise, and
        # the cap keeps long chains from growing without bound (R3). A resolved
        # name that would exceed the cap is already recorded as written above
        # (`_qualified_call_name`), so this only trims written receivers.
        if len(name) > _CALL_NAME_CAP:
            name = name[:119] + "…"
        if name not in call_sites:
            calls.append(name)
            call_sites[name] = line

        first_arg = _first_string_arg(call_node)
        effect = self._classify(
            receiver=receiver or "",
            method=method,
            decl_type=decl_type,
            facts=facts,
            known_type_ref=known_type_ref,
            enclosing=enclosing,
            call_node=call_node,
            line=line,
            first_arg=first_arg,
            ctx=ctx,
        )
        if effect is not None:
            if (
                len(effect.detail) > _CALL_NAME_CAP
                and not (first_arg is not None and effect.detail in first_arg)
            ):
                # Type-derived details are capped in the same style as the
                # call cap so one long type name cannot be kept alive per
                # call (R8). Literal-derived details (a URL, a queue topic,
                # a table name parsed from SQL) stay whole (item 44): rules
                # and the graph label resources by `detail`, and truncating
                # them would collapse distinct resources.
                effect.detail = effect.detail[:119] + "…"
            side_effects.append(effect)

    def _classify(
        self,
        *,
        receiver: str,
        method: str,
        decl_type: str,
        facts: _TypeFacts | None,
        known_type_ref: bool,
        enclosing: str,
        call_node: Any,
        line: int,
        first_arg: str | None,
        ctx: _FileContext,
    ) -> SideEffect | None:
        """(1) the Exposed evidence rule, (2) a same-file Spring Data base,
        (3) the Ktor `HttpClient` client calls the shared JVM tables do not
        know (PR 2, Task 6), (4) the shared JVM classifier (design 5.6); first
        match wins. A type declared in this file shadows any same-named
        client/repository type the shared classifier knows (R5), so steps 3
        and 4 are skipped for it. `facts` carries the receiver's memoized type
        facts (item 43); None when the call has no resolved declared type."""
        if receiver:
            display_call = _display_call(receiver, method)
        elif enclosing:
            display_call = _display_call(enclosing, method)
        else:
            # a bare call in a top-level function: no receiver, no class
            display_call = method

        if receiver and known_type_ref and ctx.exposed_evidence:
            if method in EXPOSED_WRITE_METHODS:
                return SideEffect(
                    kind="db", op="write", call=display_call, line=line, detail=receiver, verb=method
                )
            if method in EXPOSED_READ_METHODS:
                return SideEffect(
                    kind="db", op="read", call=display_call, line=line, detail=receiver, verb=method
                )

        if facts is not None and facts.spring_data_base:
            op: str | None = None
            if method in jvm.DB_READ_METHODS or method.startswith(("find", "get", "count")):
                op = "read"
            elif method in jvm.DB_WRITE_METHODS or method.startswith(
                ("save", "update", "delete", "remove", "insert")
            ):
                op = "write"
            if op is not None:
                return SideEffect(
                    kind="db", op=op, call=display_call, line=line,
                    detail=facts.decl_stripped, verb=method,
                )

        if facts is not None and facts.same_file_type:
            return None  # this file's own type, not the framework's (R5)

        simple = facts.tqualname if facts is not None else ""
        if (
            first_arg is not None
            and sql_effect(first_arg) is not None
            and method not in _SQL_EXEC_METHODS
            and simple not in jvm.DB_TYPES
            and not simple.endswith(("Repository", "Repo", "Dao", "Mapper"))
        ):
            # SQL-looking text only counts for a call that could execute SQL
            # (R4): `println("DELETE FROM orders")` is print noise. The gate
            # keys on the resolved simple type name, so an import alias and
            # the plain name behave identically.
            first_arg = None

        if simple == _KTOR_CLIENT_TYPE:  # [AB]: PR 1's evidence; R5 and R4 already applied above
            if method in _KTOR_CLIENT_WRITES:
                return SideEffect(
                    kind="http_out", op="write", call=display_call, line=line,
                    detail=first_arg or "", verb=_KTOR_CLIENT_WRITES[method],
                )
            if method in _KTOR_CLIENT_SESSIONS:
                return SideEffect(
                    kind="http_out", op="unknown", call=display_call, line=line,
                    detail=first_arg or "", verb=method,
                )

        return jvm.classify(
            method_name=method,
            obj_text=receiver,
            receiver_type=simple,
            receiver_fqn=facts.fqn if facts is not None else "",
            display_call=display_call,
            line=line,
            first_arg=first_arg,
            wildcard_imports=ctx.wildcards,
        )

    def _entries_for_function(
        self,
        fn_node: Any,
        fn: Function,
        class_prefix: str,
        class_middleware: list[str],
        entry_points: list[EntryPoint],
        frameworks: set[str],
        ctx: _FileContext,
        adopted: list[Any] | None = None,
    ) -> None:
        """Spring Boot routes and `@Scheduled` jobs from a method's annotations.
        `adopted` carries orphaned annotation nodes the grammar stripped from
        `modifiers`."""
        modifiers = _child_of_type(fn_node, "modifiers")
        ann_nodes: list[tuple[Any, str | None]] = []
        if modifiers is not None:
            ann_nodes.extend((a, None) for a in modifiers.named_children if a.type == "annotation")
        ann_nodes.extend(adopted or [])
        if not ann_nodes:
            return
        anns = [
            (_annotation_identity(written, ctx.imports), ann_args, line)
            for written, ann_args, line in (_annotation(a, payload) for a, payload in ann_nodes)
        ]

        emitted = False
        ann_lines = {_line(a) for a, _ in ann_nodes}
        method_name = fn.qualname.rsplit(".", 1)[-1]
        entry_line = _decl_line(fn_node)
        for short, _, _ in anns:
            if short == "Scheduled":
                entry_points.append(
                    EntryPoint(
                        kind="scheduled_job",
                        framework="spring",
                        handler=f"{ctx.rel}::{fn.qualname}",
                        file=ctx.rel,
                        line=entry_line,
                        name=f"job {method_name}",
                    )
                )
                emitted = True
                break

        middleware = list(class_middleware)
        for short, _, _ in anns:
            if short in _SPRING_AUTH_ANNOTATIONS:
                mw = f"spring_security.{short}"
                if mw not in middleware:
                    middleware.append(mw)

        params = list(fn.params)

        for short, ann_args, _ in anns:
            if short in _SPRING_MAPPINGS:
                frameworks.add("spring")
                verbs = [_SPRING_MAPPINGS[short]]
            elif short == "RequestMapping":
                frameworks.add("spring")
                method_spec = {k: v for k, v in ann_args if k}.get("method", "")
                # Whole enum-value tokens only, on comment- and string-stripped
                # text: a comment inside `method = […]` contributes nothing, a
                # string literal is not an enum reference (item 42), and
                # whitespace around the `.` (left behind by a removed comment)
                # still separates the tokens. `RequestMethod.GET2` must not
                # match `GET` mid-token.
                found = re.findall(
                    r"RequestMethod\s*\.\s*([A-Z][A-Z0-9_]*)\b",
                    _strip_string_literals(_strip_comments_text(method_spec)),
                )
                verbs = list(dict.fromkeys(v for v in found if v in _REQUEST_METHODS)) or ["ANY"]
            else:
                continue
            full_path = join_route(class_prefix, _route_path(ann_args))
            for verb in verbs:
                entry_points.append(
                    EntryPoint(
                        kind="http_route",
                        framework="spring",
                        handler=f"{ctx.rel}::{fn.qualname}",
                        file=ctx.rel,
                        line=entry_line,
                        name=f"{verb} {full_path}",
                        method=verb,
                        path=full_path,
                        params=list(params),
                        middleware=list(middleware),
                    )
                )
                emitted = True
        if emitted:
            ctx.emitted_lines.update(ann_lines)
            ctx.emitted_lines.add(entry_line)


# ---------------------------------------------------------------------------
# Ktor route discovery (PR 2, Task 1). One pass over the parse tree finds
# `routing` roots; each root's builder body is walked on an explicit stack and
# yields ordered route occurrences. Task 2 turns occurrences into entry
# points; Task 1 emits nothing.
# ---------------------------------------------------------------------------

# The eight routing verbs ([D Q5]: `query` included, `HttpMethod.Query`,
# Ktor 3.4.0+) and their entry-point method spellings (case-correct enum
# members select methods; verbs map to upper case).
_KTOR_VERBS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "query"}
)
_KTOR_METHODS = {
    "get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH",
    "delete": "DELETE", "head": "HEAD", "options": "OPTIONS", "query": "QUERY",
}

# Builder calls whose lambda -- the trailing one (R1) or a named-argument
# lambda (ruling N) -- is a builder body; a verb counts only when its
# statement's call chain starts with the bare verb identifier directly
# inside one of these bodies.
_KTOR_BUILDERS = frozenset({"routing", "route", "method", "authenticate"})

# Auth middleware markers one `authenticate` builder call adds (ruling R;
# design §5.5): the plain marker for a required strategy, the optional one
# when a labeled or parser-lost argument says "optional". The rule engine
# matches a middleware's final name segment, so these names carry no provider
# suffix and providers are not reported.
_KTOR_AUTH_REQUIRED = "ktor.authenticate"
_KTOR_AUTH_OPTIONAL = "ktor.authenticate_optional"

# Selector members `HttpMethod.<Member>`, case-sensitive (R8). `options` keeps
# its spelling and `Query` selects QUERY.
_KTOR_HTTP_METHODS = frozenset(
    {"Get", "Post", "Put", "Patch", "Delete", "Head", "Options", "Query"}
)

# Transparent statement containers (correction 2): only braced bodies are
# `block`/`catch_block`/`finally_block` nodes; an unbraced control body is the
# control node's direct child (see `_ktor_control_bodies`). The lambda of
# every other node is never entered.
_KTOR_BODY_BLOCKS = frozenset({"block", "catch_block", "finally_block"})
_KTOR_CONTROL = frozenset(
    {"for_statement", "while_statement", "do_while_statement",
     "if_expression", "when_expression", "try_expression"}
)

# Escape sequences with a shorter literal meaning (R5); any other escape
# keeps its source text.
_KTOR_ESCAPES = {"\\$": "$", "\\\\": "\\", "\\\"": '"'}


def _ktor_escape_text(raw: str) -> str:
    """The literal text of one `escape_sequence` (R5, ruling Y): the short
    escapes map through `_KTOR_ESCAPES`; `\\uXXXX` (four hex digits)
    resolves through `_ktor_resolve_unicode` (ruling Y′), because Kotlin
    resolves it at compile time and Ktor therefore sees the character -- a
    path spelled `\\u007Bid\\u007D` is `{id}`, a path parameter, not source
    text. An unpaired surrogate escape stays its six source characters. Any
    other escape keeps its source text."""
    mapped = _KTOR_ESCAPES.get(raw)
    if mapped is not None:
        return mapped
    if len(raw) == 6 and raw.startswith("\\u"):
        return _ktor_resolve_unicode(raw)
    return raw

# Comment nodes (fix round 1e E4, ruling M): a comment never decides a shape
# in `_ktor_arg_parts` and its readers -- it may sit between a label and its
# `=` or in front of the reference or path expression.
_KTOR_COMMENT_NODES = frozenset({"block_comment", "line_comment"})

# Raw `{...}` tokens in the literal pieces of a composed path (R7). Braces
# inside a dynamic marker never match: markers are scanned as pieces, not in
# the joined string.
_KTOR_PATH_NAME_RE = re.compile(r"\{[^{}]*\}")

# Selector state of a `method(...)` call (or a `route(..., X)` call) whose
# argument is present but not exactly `HttpMethod.<Member>` (R8): the
# innermost selector is unresolved, so a `handle` under it reports ANY rather
# than inheriting an outer selector.
_KTOR_UNRESOLVED: object = object()


class _KtorDiscovery(NamedTuple):
    """Task 1's seam result: the ordered occurrences, plus the line of the
    first builder call whose body was not read because of the nesting cap
    (fix F7) and the line of the first emitted occurrence whose display path
    was cut at `_KTOR_DISPLAY_PATH_CAP` (fix Q4); `analyze` turns each into
    a `parse_error` note. Task 5 adds `group_notes` -- the route-group
    notes in first-occurrence order, appended to `parse_error` after the
    path-cap note. Task 7 adds `has_root`: whether any root was recognized
    (a `routing` root, counted before its body is read) or walked (a Task 5
    fallback root) -- it, or an `io.ktor.` import, is a file's evidence for
    the `ktor` framework tag."""

    routes: list[_KtorRoute]
    nesting_cap_line: int | None
    path_cap_line: int | None
    group_notes: tuple[str, ...] = ()
    has_root: bool = False  # Task 7: a `routing` root was recognized, or a Task 5 fallback root was walked


class _KtorRoute(NamedTuple):
    """One Ktor route occurrence (Task 1 seam). Task 2 consumes `handler` and
    `reference`, Task 3 fills `middleware`; `path` is the display path with
    dynamic spans as `<SOURCE>` markers, cut to `_KTOR_DISPLAY_PATH_CAP`
    characters with a `<…>` tail when the composed path is longer (fix Q4);
    `path_names` holds the raw `{...}` tokens kept for that display path.
    `enclosing_classes` (fix C10) holds the byte spans of up to
    `_MAX_NESTING_DEPTH` class-like declarations enclosing the route's
    routing root, outermost FIRST, and the `_KTOR_CHAIN_TRUNCATED` sentinel
    in place of any further ones -- `_emit_ktor` looks each span up in the
    member-name buckets keyed by the same spans, and a name in any of those
    buckets can shadow a `::reference`; a truncated chain (the sentinel
    present) leaves every reference unresolved."""

    method: str
    path: str
    path_names: tuple[str, ...]
    line: int
    handler: Any  # the call's lambda per ruling N (`annotated_lambda`, or the `lambda_literal` itself for a named argument), or None
    reference: str | None  # `::name` callable reference, or None
    owner: str  # enclosing function/property, PR 1's naming
    middleware: tuple[str, ...]
    enclosing_classes: tuple[tuple[int, int], ...] = ()


class _KtorHandler:
    """N5's walk-time record of one handler lambda: the three output lists the
    on-the-spot collection fills (N6 in a body walk, N7 in a property
    initializer, N8 as the safety net) plus a `collected` flag. Kept in
    `ctx.ktor_handlers` keyed by the lambda's byte span -- never by
    `id(node)`, since tree-sitter returns a new Python object for every child
    access. `body` is the lambda's `lambda_literal` child (the walk starts
    there, N6.4); it is also what the N8 safety net walks for a record no
    walk ever met."""

    __slots__ = ("body", "call_sites", "calls", "collected", "side_effects")

    def __init__(self, body: Any) -> None:
        self.body = body
        self.calls: list[str] = []
        self.call_sites: dict[str, int] = {}
        self.side_effects: list[SideEffect] = []
        self.collected = False


class _KtorRestore:
    """N6.3's sentinel frame: the enclosing walk's four outputs, restored when
    a handler walk is finished on the same stack (the `_ktor_walk_builder`
    leave-sentinel pattern). Never a node: the body-walk loop checks for it
    before touching node fields."""

    __slots__ = ("call_sites", "calls", "locals_map", "side_effects")

    def __init__(
        self,
        locals_map: MutableMapping[str, str | None],
        calls: list[str],
        call_sites: dict[str, int],
        side_effects: list[SideEffect],
    ) -> None:
        self.locals_map = locals_map
        self.calls = calls
        self.call_sites = call_sites
        self.side_effects = side_effects


# Task 4's binding receiver chains (after `_receiver_text` and the `this.`
# strip): an indexed read and a `.getAll(...)` call can reach different
# chains, and `call.parameters` keys fall back to `query` unless the key is
# one of the route's own path parameters.
_KTOR_INDEX_RECEIVERS = {
    "call.parameters": "path_or_query",
    "call.request.queryParameters": "query",
    "call.request.headers": "header",
    "call.request.cookies": "cookie",
}
# `.getAll(...)` is matched by the whole normalized chain, method link
# included, so `call.parameters.foo` and a longer chain never match.
_KTOR_GETALL_RECEIVERS = {
    "call.parameters.getAll": "path_or_query",
    "call.request.queryParameters.getAll": "query",
    "call.request.headers.getAll": "header",
}

# Task 4's scan never descends into a nested declaration (its inputs are not
# the handler's) or into another registered Ktor handler lambda (each is
# scanned for its own route); ordinary blocks, control flow and helper
# lambdas (`run { ... }`, `forEach { ... }`) stay in scope.
_KTOR_INPUT_STOP_KINDS = frozenset(
    {"class_declaration", "object_declaration", "function_declaration"}
)

# Children of a `type_projection` that are not the type itself: comments
# never decide a shape (ruling M), and a variance/modifier node (`out T`,
# `in T`) or an annotation precedes the type child, which sits after them.
_KTOR_TYPE_PROJECTION_SKIP = _KTOR_COMMENT_NODES | frozenset(
    {"variance_modifier", "type_projection_modifiers", "type_modifiers", "annotation"}
)


def _ktor_string_key(expr: Any) -> str | None:
    """The literal key of an indexed read or `.getAll(...)` argument: a plain
    non-interpolated `string_literal`/`multiline_string_literal`, rendered by
    `_ktor_render_string` (escape sequences resolved); dynamic, interpolated,
    concatenated and empty keys (`key`, `"$x"`, `"a" + "b"`, `""`) give
    None. Ruling X′: a key longer than `_KTOR_MAX_KEY_LENGTH` is not a read
    -- nothing else bounds a key against the route count. Ruling Y′: a key
    whose resolved text still holds a surrogate escape is not a key -- no
    real parameter has such a name."""
    if expr is None or expr.type not in ("string_literal", "multiline_string_literal"):
        return None
    pieces = _ktor_render_string(expr)
    if any(dyn for _, dyn in pieces):
        return None
    joined = "".join(text for text, _ in pieces)
    if not joined or len(joined) > _KTOR_MAX_KEY_LENGTH:
        return None
    if _holds_surrogate_escape(joined):
        return None
    return joined


def _ktor_path_params(path_names: tuple[str, ...]) -> tuple[list[Param], frozenset[str]]:
    """Route path parameters from the raw `{...}` tokens collected in Task 1
    (never from the rendered path, so a brace inside a dynamic marker
    invents nothing). Each token loses its outer braces and then a trailing
    `?` (optional, `String`) or `...` (tailcard, `List<String>`); the bare
    name is the parameter, required unless marked otherwise. Anonymous and
    empty names (`{...}`, `{}`) are ignored, duplicates keep the first. The
    bare-name set is what classifies `call.parameters` reads and what a
    colliding non-path input is measured against."""
    params: list[Param] = []
    seen: set[tuple[str, str]] = set()
    names: set[str] = set()
    for raw in path_names:
        inner = raw[1:-1] if len(raw) >= 2 else ""
        if inner.endswith("..."):
            name, required, type_ = inner[:-3], False, "List<String>"
        elif inner.endswith("?"):
            name, required, type_ = inner[:-1], False, "String"
        else:
            name, required, type_ = inner, True, "String"
        if not name or (name, "path") in seen:
            continue
        seen.add((name, "path"))
        names.add(name)
        params.append(Param(name, type_, required, "path"))
    return params, frozenset(names)


def _ktor_classify_raw(
    raw: tuple[str, str | None, bool, str],
    route_names: frozenset[str],
    seen: set[tuple[str, str]],
) -> Param | None:
    """One raw input read classified against a route (Task 4): a
    `path_or_query` read is a path input exactly when its key names one of
    the route's own path parameters, else a query input; a non-path input
    whose name collides with a real path parameter is dropped (the real
    `path` parameter wins cleanly); `(name, location)` dedupes first-wins
    through the shared `seen` set (seeded with the route's path
    parameters)."""
    name, type_, required, base = raw
    if base == "path_or_query":
        location = "path" if name in route_names else "query"
    else:
        location = base
    key = (name, location)
    if key in seen:
        return None
    seen.add(key)
    if location != "path" and name in route_names:
        return None
    return Param(name, type_, required, location)


def _ktor_collapse(text: str) -> str:
    """A marker SOURCE: whitespace runs collapsed to single spaces (R4/R5)."""
    return " ".join(text.split())


def _ktor_cap(source: str) -> str:
    """`_CALL_NAME_CAP` + `…` bound, applied to every retained marker SOURCE
    and reference text."""
    if len(source) > _CALL_NAME_CAP:
        return source[:_CALL_NAME_CAP] + "…"
    return source


def _ktor_marker(node: Any) -> str:
    """SOURCE of a dynamic marker: whitespace collapsed and capped; the `<…>`
    brackets are added when the path is composed."""
    return _ktor_cap(_ktor_collapse(_text(node)))


def _ktor_template_name(text: str) -> str:
    """Name a simple `$name` template consumes: the first character must start
    an identifier (Python `str.isidentifier()` rule, R5), the rest runs over
    `[A-Za-z0-9_]`. Empty when the `$` is a literal dollar."""
    if not text or not text[:1].isidentifier():
        return ""
    end = 1
    while end < len(text):
        c = text[end]
        if c == "_" or (c.isascii() and c.isalnum()):
            end += 1
        else:
            break
    return text[:end]


def _ktor_append_literal(pieces: list[tuple[str, bool]], text: str) -> None:
    """One literal piece appended, plainly. One literal run is one piece:
    the only caller (`flush_run` in `_ktor_render_string`) runs at a dynamic
    boundary -- or at the end -- and joins its whole run first, so the
    previous piece is never literal here and nothing merges across a dynamic
    marker. A token assembled from `string_content` and escape nodes
    (`\\u007Bid\\u007D`) is joined inside its run, so the per-piece token
    scan finds it."""
    pieces.append((text, False))


# A `\uXXXX` escape in a string's content (ruling Y): Kotlin resolves it at
# compile time, so the rendered path is the character. The grammar (measured)
# keeps `\uXXXX` in `string_content` -- even split across content pieces --
# and only `\\`, `\$` and `\\"` become `escape_sequence` nodes.
_KTOR_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _ktor_resolve_unicode(text: str) -> str:
    """Ruling Y′: the `\\uXXXX` escapes of one literal run, resolved left to
    right exactly as Kotlin's string is. A high surrogate escape immediately
    followed by a low surrogate escape is the pair's one character (both
    consumed); any other surrogate escape is NOT resolved -- it stays its six
    source characters, because an unpaired surrogate cannot be encoded in the
    report's UTF-8 write and a path spelled with one is a literal nobody can
    call."""
    if "\\u" not in text:
        return text
    out: list[str] = []
    pos = 0
    matches = list(_KTOR_UNICODE_ESCAPE_RE.finditer(text))
    i = 0
    while i < len(matches):
        match = matches[i]
        out.append(text[pos:match.start()])
        code = int(match.group(1), 16)
        nxt = matches[i + 1] if i + 1 < len(matches) else None
        if (
            0xD800 <= code <= 0xDBFF
            and nxt is not None
            and nxt.start() == match.end()
            and 0xDC00 <= int(nxt.group(1), 16) <= 0xDFFF
        ):
            low = int(nxt.group(1), 16)
            out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
            pos = nxt.end()
            i += 2
            continue
        if not 0xD800 <= code <= 0xDFFF:
            out.append(chr(code))
        else:
            # An unpaired surrogate keeps its six source characters (ruling
            # Y′) -- the report stays encodable and the path stays the
            # literal nobody can call.
            out.append(match.group(0))
        pos = match.end()
        i += 1
    out.append(text[pos:])
    return "".join(out)


def _holds_surrogate_escape(text: str) -> bool:
    """Ruling Y′: does a resolved literal text still hold a surrogate escape
    (its six source characters)? A literal input KEY that does is not a key
    -- no real parameter has such a name."""
    return any(
        0xD800 <= int(match.group(1), 16) <= 0xDFFF
        for match in _KTOR_UNICODE_ESCAPE_RE.finditer(text)
    )


def _ktor_render_string(literal: Any) -> list[tuple[str, bool]]:
    """Pieces of a string-literal path: `(text, is_dynamic)` in order (R5).
    Braced `${expr}` and raw `$name` interpolations are `interpolation` nodes;
    in an escaped string the grammar puts a simple-template `$` in its own
    `string_content`, recognized by its sibling -- never by scanning for `$`
    in the joined text, which would mistake `\\$` (an `escape_sequence`) or a
    raw-string dollar for an ordinary dollar. The sibling that supplies a
    template name is consumed here and skipped by the loop. Each literal run
    lands as one piece (`_ktor_append_literal`), and a `string_content` run
    of an escaped string resolves its `\\uXXXX` sequences through
    `_ktor_resolve_unicode` (ruling Y′) -- a raw string processes no escapes,
    so its content stays literal. A literal run of any shape costs one join
    (fix C3): the pending run holds `(text, resolvable)` entries -- source
    content may hold `\\uXXXX`, an escape's DECODED text never does (a `\\\\`
    escape's `\\` must not combine with following `uXXXX` content into a
    fake escape) -- and `flush_run` joins each group once; an escape no
    longer concatenates onto the growing previous piece per node, which
    made thousands of adjacent escapes quadratic."""
    pieces: list[tuple[str, bool]] = []
    resolve_unicode = literal.type == "string_literal"
    named = literal.named_children
    run: list[tuple[str, bool]] = []  # pending (text, resolvable) of one literal run

    def flush_run() -> None:
        if not run:
            return
        parts: list[str] = []
        pending: list[str] = []

        def flush_pending() -> None:
            if pending:
                joined = "".join(pending)
                if resolve_unicode:
                    joined = _ktor_resolve_unicode(joined)
                parts.append(joined)
                pending.clear()

        for text, resolvable in run:
            if resolvable:
                pending.append(text)
            else:
                flush_pending()
                parts.append(text)
        flush_pending()
        _ktor_append_literal(pieces, "".join(parts))
        run.clear()

    i = 0
    while i < len(named):
        child = named[i]
        kind = child.type
        if kind == "string_content":
            text = _text(child)
            name = ""
            if text == "$" and i + 1 < len(named) and named[i + 1].type == "string_content":
                name = _ktor_template_name(_text(named[i + 1]))
            if name:
                flush_run()
                pieces.append((_ktor_cap(name), True))
                rest = _text(named[i + 1])[len(name):]
                if rest:
                    run.append((rest, resolve_unicode))
                i += 2  # the sibling was consumed as the template name
                continue
            run.append((text, resolve_unicode))
        elif kind == "escape_sequence":
            # The decoded escape text joins the pending run unresolvable --
            # never concatenated onto the previous piece per node (fix C3).
            run.append((_ktor_escape_text(_text(child)), False))
        elif kind == "interpolation":
            flush_run()
            expr = next(iter(child.named_children), None)
            pieces.append((_ktor_marker(expr), True))
        i += 1
    flush_run()
    return pieces


def _ktor_path_arg(args_node: Any) -> Any | None:
    """The path argument per ruling P (over `_ktor_non_lambda_args`): the
    first non-lambda argument whose label is not `method`; None when there
    is none -- a call with no such argument (all arguments are lambdas, or
    every non-lambda argument is labeled `method`) is path-less (the verb
    inherits the enclosing path, the `route` is an anonymous group).
    Ktor's `route` and verb signatures have only `path`, `method` and the
    lambda, so an argument labeled `path` is always also that first
    non-lambda, non-`method` argument; no separate label pass is needed."""
    plain = _ktor_non_lambda_args(args_node)
    for arg in plain:
        if _ktor_arg_parts(arg)[0] != "method":
            return arg
    return None


def _ktor_first_arg(args_node: Any) -> Any | None:
    """The path argument's expression (R4; rulings O and P):
    `_ktor_path_arg` read through `_ktor_arg_expr`, or None when there is no
    path argument."""
    if args_node is None:
        return None
    path = _ktor_path_arg(args_node)
    return _ktor_arg_expr(path) if path is not None else None


def _ktor_arg_parts(arg: Any) -> tuple[str | None, list[Any]]:
    """(label, children) of one `value_argument`: `label` is the text of the
    leading identifier when the argument is `name =` -- the `=` may follow
    after any number of comment nodes (ruling M), walked by index and sliced
    once -- and `children` is everything after the `=`; without a label the
    children are all of `arg.children`. The label is returned with its
    backticks stripped (ruling M extended): a backtick never decides a
    shape, so `` `method` = HttpMethod.Put`` selects PUT and
    `` `optional` = false`` still reads by the exact literal."""
    kids = arg.children
    if kids and kids[0].type == "identifier":
        i = 1
        while i < len(kids) and kids[i].type in _KTOR_COMMENT_NODES:
            i += 1
        if i < len(kids) and kids[i].type == "=":
            return _text(kids[0]).strip("`"), kids[i + 1:]
    return None, kids


def _ktor_arg_expr(arg: Any) -> Any | None:
    """Expression of one `value_argument` (`_ktor_arg_parts` past its
    label): the first named child that is not a comment, so a comment never
    decides the shape."""
    return next(
        (
            kid
            for kid in _ktor_arg_parts(arg)[1]
            if kid.is_named and kid.type not in _KTOR_COMMENT_NODES
        ),
        None,
    )


# Nodes that wrap exactly one expression around a lambda argument (ruling
# Q, Q′): `parenthesized_expression` (`handler = ({ … })`),
# `annotated_expression` (`handler = @X { … }`), `labeled_expression`
# (`handler = loop@{ … }`; the lambda is the wrapper's last named child) and
# `annotated_lambda` (the trailing-lambda node). Each has one expression, its
# last named non-comment child.
_KTOR_LAMBDA_WRAPPERS = frozenset(
    {"parenthesized_expression", "annotated_expression", "annotated_lambda",
     "labeled_expression"}
)


def _ktor_arg_lambda(arg: Any) -> Any | None:
    """The `lambda_literal` the argument holds (ruling Q), else None: the
    expression `_ktor_arg_expr` reads, followed through each wrapper layer
    (`_KTOR_LAMBDA_WRAPPERS`, one expression per layer, walked iteratively)
    to its last named non-comment child, counts only when it ends at a
    `lambda_literal`."""
    node = _ktor_arg_expr(arg)
    while node is not None and node.type in _KTOR_LAMBDA_WRAPPERS:
        named = [
            kid
            for kid in node.named_children
            if kid.type not in _KTOR_COMMENT_NODES
        ]
        node = named[-1] if named else None
    return node if node is not None and node.type == "lambda_literal" else None


def _ktor_lambda_arg(call: Any) -> Any | None:
    """The call's lambda per ruling N (G1) and ruling Q: the trailing
    `annotated_lambda` when there is one, else the only `value_argument`
    holding a lambda (`_ktor_arg_lambda`, past parentheses, annotations and
    labels).
    Two or more lambda arguments give nothing (ambiguous: do not guess). A
    named-argument lambda has no `annotated_lambda` node --
    `value_argument [handler = { … }]` holds the `lambda_literal` (directly
    or through its wrappers) -- so that node is what comes back."""
    named = call.named_children
    trailing = named[-1] if named and named[-1].type == "annotated_lambda" else None
    if trailing is not None:
        return trailing
    args = _child_of_type(call, "value_arguments")
    if args is None:
        return None
    lambdas = [
        lam
        for lam in (_ktor_arg_lambda(arg) for arg in _ktor_value_args(args))
        if lam is not None
    ]
    return lambdas[0] if len(lambdas) == 1 else None


def _ktor_non_lambda_args(args_node: Any) -> list[Any]:
    """`value_argument`s that hold no lambda (`_ktor_arg_lambda` returns
    None, ruling Q): a lambda argument is an argument of the call but never
    a selector or a path -- `method(HttpMethod.Get, body = { … })` selects
    GET, not ANY, and `route("/p", build = { … })` declares no method."""
    return [arg for arg in _ktor_value_args(args_node) if _ktor_arg_lambda(arg) is None]


def _ktor_auth_marker(args_node: Any) -> str:
    """The auth middleware marker one `authenticate` call adds (ruling R″):
    every value argument's label is read, and the marker is
    `ktor.authenticate_optional` when one of them says "optional", else
    `ktor.authenticate`. A damaged argument list (`has_error`) is optional
    outright (ruling S, fail-safe): `has_error` covers the whole
    `value_arguments` subtree, so a parse error anywhere inside it -- a
    named `build = { ... }` lambda body included -- also makes the marker
    optional (conservative side effect, parse-error files only). A labeled
    `optional` is optional unless its value's text is exactly `false`; a
    labeled `strategy` is optional unless its text
    is exactly `AuthenticationStrategy.FirstSuccessful` or
    `AuthenticationStrategy.Required`; an unlabeled argument whose whole
    text is exactly the bare `optional` or `strategy` identifier, backticks
    stripped (ruling R′ with ruling M extended), is read the same way; an
    unread value is optional, so a route is never
    reported as authenticated on a value the analyzer cannot read. Text is
    read comment-blind (`_receiver_text` over `_ktor_arg_expr`), so comments
    read clean and a provider string keeps its quotes and never matches; a
    labeled `build` (or any other label) is never read."""
    if args_node is not None and args_node.has_error:
        # Ruling S: a damaged argument list is fail-safe optional.
        return _KTOR_AUTH_OPTIONAL
    for arg in _ktor_value_args(args_node):
        label = _ktor_arg_parts(arg)[0]
        if label is None:
            # A lost `=` leaves the argument unlabeled (ruling S already
            # made every damaged argument list optional, so this branch
            # only sees valid source): match exactly the bare `optional`
            # or `strategy` identifier, backticks stripped (ruling R′
            # with ruling M extended). Compound provider expressions like
            # `optional + "-v2"`, with or without a comment inside or a
            # backticked head, never match and read required (accurate).
            label = _text(arg).strip("`")
        if label not in ("optional", "strategy"):
            continue
        text = _receiver_text(_text(_ktor_arg_expr(arg)))
        if label == "optional":
            if text != "false":
                return _KTOR_AUTH_OPTIONAL
        elif text not in (
            "AuthenticationStrategy.FirstSuccessful",
            "AuthenticationStrategy.Required",
        ):
            return _KTOR_AUTH_OPTIONAL
    return _KTOR_AUTH_REQUIRED


def _ktor_regex_chain(node: Any) -> list[str]:
    """Identifier chain of a callee (fix round 1d D4): walk the left edge of
    the left-nested `navigation_expression`s (one link per level, as
    `_ktor_chain_head` describes), taking each level's last identifier,
    innermost level first, reversed to source order; a head that is not an
    `identifier` (a `string_literal` in `"/x".toRegex()`) contributes no
    name. `kotlin.text.Regex.fromLiteral` gives
    `["kotlin", "text", "Regex", "fromLiteral"]`."""
    names: list[str] = []
    while node is not None and node.type == "navigation_expression":
        named = node.named_children
        last = named[-1] if named else None
        if last is not None and last.type == "identifier":
            names.append(_text(last))
        node = named[0] if named else None
    if node is not None and node.type == "identifier":
        names.append(_text(node))
    names.reverse()
    return names


def _ktor_regex_path(expr: Any) -> bool:
    """A path argument that is a regex (R4, fixes F4 and round 1d D4):
    rejected rather than guessed, by the callee's identifier chain (see
    `_ktor_regex_chain`) -- a chain ending in `Regex`
    (`Regex(…)`, `kotlin.text.Regex(…)`), in `toRegex`
    (`…"…".toRegex()`, `ORDERS.toRegex()`), in `Regex.fromLiteral`
    (`Regex.fromLiteral(…)`, `kotlin.text.Regex.fromLiteral(…)`) or in
    `Regex.Companion.fromLiteral` constructs or derives a regex. Any other
    call stays one marker: `Regex.escape(…)` returns a String (fix N1),
    and so do `makePath()` and `SomeObject.Companion.fromLiteral(…)`."""
    if expr is None:
        return False
    if expr.type == "call_expression":
        callee = next(iter(expr.named_children), None)
        if callee is None:
            return False
        chain = _ktor_regex_chain(callee)
    elif expr.type == "navigation_expression":
        chain = _ktor_regex_chain(expr)
    else:
        return False
    return bool(chain) and (
        chain[-1] in ("Regex", "toRegex")
        or chain[-2:] == ["Regex", "fromLiteral"]
        or chain[-3:] == ["Regex", "Companion", "fromLiteral"]
    )


def _ktor_path_pieces(expr: Any) -> list[tuple[str, bool]] | None:
    """Rendered pieces of a path argument (R4), or None when the argument is
    a regex (a verb yields no occurrence, a `route` body is not walked)."""
    if expr is None:
        return []
    if expr.type in ("string_literal", "multiline_string_literal"):
        return _ktor_render_string(expr)
    if _ktor_regex_path(expr):
        return None
    return [(_ktor_marker(expr), True)]


# Display cap for the composed Ktor route path (fix Q4): a longer path is
# cut to `exact[:253] + "<…>"` -- exactly 256 characters -- when it is
# emitted. Real paths are far shorter, and the deepest nest the builder
# cap can still read whole (64 levels of "/d" plus "/x") is 130
# characters, so nothing changes for any path of 256 characters or
# less. The composed state keeps only the first 256 characters
# and the exact length, which bounds retained path text to
# O(routes x 256) instead of one full composed copy per occurrence.
_KTOR_DISPLAY_PATH_CAP = 256
_KTOR_DISPLAY_PATH_CUT = "<…>"

# Ruling W: a handler yields at most this many distinct input reads. No
# real handler reads more, and a shared `::handler`'s reads would
# otherwise multiply by its route count -- 1,000 routes x 1,000 reads
# reached 551 MB of `Param` objects before the cap.
_KTOR_MAX_INPUTS = 64

# The empty member-name bucket (fix C10): the shared result of a span lookup
# that collected nothing, instead of a fresh `frozenset()` per reference per
# enclosing span.
_EMPTY: frozenset[str] = frozenset()

# Ruling V: the sentinel span a route's enclosing chain carries when more
# class-like declarations enclose its routing root than the root search can
# record (`_MAX_NESTING_DEPTH`). `(-1, -1)` matches no real span, and its
# presence leaves every `::reference` unresolved: PR 1 does not
# read declarations that deep either, so the member can never be resolved to
# the right record -- the fail-closed answer.
_KTOR_CHAIN_TRUNCATED: tuple[int, int] = (-1, -1)

# Ruling X′: a literal input key longer than `_CALL_NAME_CAP` (120
# characters) is not a read -- the same treatment as a dynamic key (no
# input listed, no note; Task 11 lists the limit). Nothing else bounds a
# key against the route count: one 4,096-character key shared through
# `::h` over 64 routes reached 262,528 bytes of param JSON.
_KTOR_MAX_KEY_LENGTH = _CALL_NAME_CAP


class _KtorPathState(NamedTuple):
    """The composed-path state of the builder prefix read so far (fix Q4):
    immutable, so the walk saves and restores it like the `selector`.
    `head` is the exact path's first `min(length, _KTOR_DISPLAY_PATH_CAP)`
    characters (the whole path while it fits the cap), `length` the exact
    composed length, `trailing_slashes` the exact path's trailing `/` count
    (the old `path.endswith("/")` rule), and `tokens` the `{...}` tokens of
    literal pieces with each one's 1-based end offset in the exact path,
    kept while the offset fits the cap."""

    head: str
    length: int
    trailing_slashes: int
    tokens: tuple[tuple[str, int], ...]


_KTOR_EMPTY_PATH = _KtorPathState("", 0, 0, ())


def _ktor_extend_path(prefix: _KtorPathState, pieces: Any) -> _KtorPathState:
    """One rendered segment joined onto the composed state (fix Q4) -- the
    old `_ktor_join_segments` fold, per segment: (a) when the path is not
    empty and ends in `/`, drop that one character (every
    `join_route(prefix, next)` fold drops one trailing slash of the prefix,
    even for an empty `next`); (b) when the stripped segment text is not
    empty, append exactly `join_route("", text)` -- the leading `/` it adds
    is applied without building the joined string. The composed path is
    never built (D3); a segment's own text is rendered once per segment, so
    the whole composition stays linear in the file: `head` takes only the
    characters that still fit the cap, the length check comes before the
    concatenation, and the `{...}` tokens of the literal pieces (never a
    dynamic marker, piece by piece so a token never spans pieces) are found
    once here, each with its 1-based end offset in the exact path and kept
    while the offset fits the cap."""
    raw_joined = "".join(f"<{t}>" if dynamic else t for t, dynamic in pieces)
    text = raw_joined.strip()
    head, length, slashes, tokens = prefix
    if length and slashes:
        length -= 1
        slashes -= 1
        if length < _KTOR_DISPLAY_PATH_CAP:
            head = head[:-1]  # the head was the whole path; a cut head never changes
    if text:
        lead = "" if text.startswith("/") else "/"
        if length < _KTOR_DISPLAY_PATH_CAP:
            room = _KTOR_DISPLAY_PATH_CAP - length - len(lead)
            head = (head + lead + text[:room])[:_KTOR_DISPLAY_PATH_CAP]
        start = length + len(lead)  # the segment's first character in the exact path
        strip_lead = len(raw_joined) - len(raw_joined.lstrip())
        kept: list[tuple[str, int]] = []
        pos = 0
        for piece_text, dynamic in pieces:
            if not dynamic:
                for match in _KTOR_PATH_NAME_RE.finditer(piece_text):
                    end = start + pos - strip_lead + match.end()
                    if end <= _KTOR_DISPLAY_PATH_CAP:
                        kept.append((match.group(0), end))
            # `pos` is the piece's offset in `raw_joined`, where a dynamic
            # piece occupies `<` + text + `>` -- two characters more than
            # its source text.
            pos += len(piece_text) + (2 if dynamic else 0)
        if kept:
            tokens = tokens + tuple(kept)
        length += len(text) + len(lead)
        tail = len(text)
        while tail and text[tail - 1] == "/":
            tail -= 1
        if tail == 0:
            # all-slash append: the run continues into the post-removal path -- carry its count
            slashes = slashes + len(text)
        else:
            slashes = len(text) - tail
    return _KtorPathState(head, length, slashes, tokens)


def _ktor_display_path(state: _KtorPathState) -> tuple[str, tuple[str, ...], bool]:
    """The emitted route path (D2), the `{...}` tokens kept for it (D4) and
    whether it was cut: the exact composed path while it fits
    `_KTOR_DISPLAY_PATH_CAP` (nothing changes for any such path), otherwise
    `exact[:253] + "<…>"` -- exactly 256 characters -- with only the tokens
    that end inside the kept part. An empty path is `/`."""
    if state.length == 0:
        return "/", (), False
    if state.length <= _KTOR_DISPLAY_PATH_CAP:
        return state.head, tuple(t for t, _ in state.tokens), False
    keep = _KTOR_DISPLAY_PATH_CAP - len(_KTOR_DISPLAY_PATH_CUT)
    return (
        state.head[:keep] + _KTOR_DISPLAY_PATH_CUT,
        tuple(t for t, end in state.tokens if end <= keep),
        True,
    )


def _ktor_join_segments(segments: Any) -> str:
    """The display path of `join_route` folded over the segment texts through
    the Q4 composer (`_ktor_extend_path`), one linear pass: for each rendered
    segment text (stripped), in order -- (a) when the current path ends with
    `/`, drop that one character; (b) when the text is not empty, append it
    with a leading `/`, exactly what the imported `join_route("", text)`
    returns. An empty path is `/`. The whitespace difference is pre-existing
    and stays: `route("/a /") { route("") { get("/b") { } } }` renders
    `/a /b` -- the single-pass composition strips a segment's ends only, the
    `join_route` fold would trim the inner space, and Ktor does not trim
    segments. Paths that fit `_KTOR_DISPLAY_PATH_CAP` are exact (the oracle
    test `test_ktor_routing_join_matches_join_route` pins the fold against
    `join_route` over 1,555 combinations); longer ones come back cut."""
    state = _KTOR_EMPTY_PATH
    for pieces in segments:
        state = _ktor_extend_path(state, pieces)
    return _ktor_display_path(state)[0]


def _ktor_value_args(args_node: Any) -> list[Any]:
    if args_node is None:
        return []
    return [a for a in args_node.named_children if a.type == "value_argument"]


def _ktor_resolves_method(arg: Any) -> str | None:
    """The selected method when the argument's expression (`_ktor_arg_expr`,
    past its label and past comments, ruling P) is exactly
    `HttpMethod.<Member>` (R8), else None."""
    expr = _ktor_arg_expr(arg)
    if expr is None:
        return None
    text = _text(expr).strip()
    prefix = "HttpMethod."
    if text.startswith(prefix):
        member = text[len(prefix):]
        if member in _KTOR_HTTP_METHODS:
            return _KTOR_METHODS[member.lower()]
    return None


def _ktor_route_selector(args_node: Any) -> str | None | object:
    """Selector state a `route` call opens (R8): the resolved method, None
    when the call selects no method (an outer selector keeps enclosing), or
    `_KTOR_UNRESOLVED` when selector arguments are present but do not
    resolve. The selector arguments are the non-lambda arguments
    (`_ktor_non_lambda_args`, ruling N) except the path argument
    (`_ktor_path_arg`, by identity, ruling P)."""
    plain = _ktor_non_lambda_args(args_node)
    path = _ktor_path_arg(args_node)
    # Both lists come from the one `args_node` wrapper, so the nodes are the
    # same objects; never compare across two wrappers (tree-sitter hands out
    # the same child objects for one wrapper, new ones for another).
    extra = [arg for arg in plain if arg is not path]
    if not extra:
        return None
    if len(extra) == 1:
        resolved = _ktor_resolves_method(extra[0])
        if resolved is not None:
            return resolved
    return _KTOR_UNRESOLVED


def _ktor_method_selector(args_node: Any) -> str | None | object:
    """Selector state a `method(X)` call opens (R8): resolved or unresolved;
    `method` always selects, so it never inherits an outer selector. Lambda
    arguments never count (ruling N): `method(HttpMethod.Get, body = { … })`
    selects GET, not ANY."""
    args = _ktor_non_lambda_args(args_node)
    if len(args) == 1:
        resolved = _ktor_resolves_method(args[0])
        if resolved is not None:
            return resolved
    return _KTOR_UNRESOLVED


def _ktor_reference_span(arg: Any) -> tuple[Any, Any] | None:
    """(callable_reference, chain end) of one `value_argument`, or None when
    the argument holds no `callable_reference`. Found structurally, never by
    a text scan: the expression is `_ktor_arg_expr`'s (`_ktor_arg_parts` past
    the label, ruling M), then through one `parenthesized_expression` layer
    (`(::listOrders)`), or along a left-nested `navigation_expression`'s left
    edge (`::Outer.Inner.list`, walked like `_ktor_chain_head` walks). Inside
    the parenthesized layer the node looked at is likewise the first named
    child that is not a comment, so a comment never decides a shape. The
    second element is the outermost node of the chain -- the reference itself
    when there is none -- so the pair pins where the reference's source text
    starts and ends (binding rule: it starts at the `::` and ends where the
    chain ends, never at a closing paren)."""
    expr = _ktor_arg_expr(arg)
    if expr is not None and expr.type == "parenthesized_expression":
        named = [
            kid for kid in expr.named_children
            if kid.type not in _KTOR_COMMENT_NODES
        ]
        expr = named[0] if named else None
    outer = None
    node = expr
    while node is not None and node.type == "navigation_expression":
        if outer is None:
            outer = node
        named = node.named_children
        node = named[0] if named else None
    if node is None or node.type != "callable_reference":
        return None
    return node, outer if outer is not None else node


def _ktor_callback(lam: Any, args_node: Any) -> tuple[str | None, Any]:
    """(reference, handler) of an occurrence (R9): the call's lambda per
    ruling N (G1) -- the trailing `annotated_lambda` or a named
    `lambda_literal` argument -- when there is one, else a callable-reference
    argument's name -- `::listOrders` gives `listOrders`, `::Service.list`
    gives `Service.list`, and the exotic spellings (`h = ::Service.list`,
    `(::listOrders)`, `::Outer.Inner.list`) too. The text starts at the
    `callable_reference` node's own `::` and ends where the outermost node of
    its left-edge chain ends (binding rule; no text scan); the leading `::`
    is dropped explicitly, then the rest goes through PR 1's
    `_receiver_text` before the cap (ruling M: comments removed, whitespace
    collapsed and whitespace around `.` dropped, so a line-wrapped or
    comment-interrupted chain keeps its identifier path); an occurrence may
    have neither. A reference still counts only when the call has no lambda
    at all. Only an argument that holds a `callable_reference` node counts: a
    path that merely contains `::` (`get("/a::b")`) carries no reference."""
    if lam is not None:
        return None, lam
    for arg in _ktor_value_args(args_node):
        span = _ktor_reference_span(arg)
        if span is None:
            continue
        ref, outer = span
        # The reference's text covers only its own link (`::Service`), so the
        # suffix that qualifies it (`::Service` -> `::Service.list`, S2) is
        # the source between the reference's start and the chain's end --
        # both slices come from the nodes, never from searching for `::`.
        head = _text(ref)
        if head.startswith("::"):
            head = head[2:]
        text = head + _text(outer)[len(_text(ref)):]
        return _ktor_cap(_receiver_text(text)), None
    return None, None


def _ktor_call_parts(call: Any) -> tuple[Any, Any, Any, Any]:
    """One normalized DSL-call view (P1-P3, P6, P13): `(callee,
    value_arguments, type_arguments, trailing annotated_lambda)` of an
    outer/inner call pair. `get("/x") { }` parses as an outer call holding an
    inner call plus the lambda; `get { }` and `handle { }` are one call; the
    trailing lambda always sits on the outer node."""
    named = call.named_children
    callee = named[0] if named else None
    trailing = named[-1] if named and named[-1].type == "annotated_lambda" else None
    if callee is not None and callee.type == "call_expression":
        inner = callee
        named = inner.named_children
        callee = named[0] if named else None
        return (
            callee,
            _child_of_type(inner, "value_arguments"),
            _child_of_type(inner, "type_arguments"),
            trailing,
        )
    return (
        callee,
        _child_of_type(call, "value_arguments"),
        _child_of_type(call, "type_arguments"),
        trailing,
    )


def _ktor_chain_head(node: Any) -> Any | None:
    """Head of a navigation chain (correction 1, fix F3): the chain is
    left-nested one link per node (`get("/x") { }.a.a` is
    `navigation [navigation [call, a], a]`), so unwrap while the first named
    child is itself a `navigation_expression`, and accept only a
    `call_expression` head (`client.get`'s head is the identifier `client`)."""
    while node is not None and node.type == "navigation_expression":
        node = node.named_children[0] if node.named_children else None
    return node if node is not None and node.type == "call_expression" else None


def _ktor_routing_root_lambda(call: Any) -> Any | None:
    """The `routing` root's lambda per ruling N (G1): the callee is the bare
    identifier `routing` or a navigation ending in `routing`
    (`application.routing { … }`), and the lambda is the trailing
    `annotated_lambda` or a named `lambda_literal` argument
    (`routing(build = { … })`)."""
    callee, _args, _type_args, _trailing = _ktor_call_parts(call)
    if callee is None:
        return None
    lam = _ktor_lambda_arg(call)
    if lam is None:
        return None
    if callee.type == "identifier" and _text(callee) == "routing":
        return lam
    if callee.type == "navigation_expression":
        last = callee.named_children[-1] if callee.named_children else None
        if last is not None and last.type == "identifier" and _text(last) == "routing":
            return lam
    return None


def _ktor_local_function_names(root: Any) -> set[str]:
    """Ruling V's pass: the simple names of every `function_declaration` that
    is neither a file-root child nor a class/object/companion/enum member --
    declared inside a function body, a lambda at any level, a control body,
    a block, a property initializer or a class's `init { }` block (an
    anonymous initializer is a local scope, and a function declared in it is
    local to it). The scope rule (fix C5): the FILE ROOT's direct children
    are `top`; inside a class, object, companion or enum body the scope is
    `member` (members' names are `Outer.h`, not local names -- even when the
    class itself sits inside a function), and a class body's own children
    carry `member` through; EVERYTHING ELSE is `local`. One bounded walk on
    an explicit stack; each frame carries the scope its node sits in. Only a
    name in this set, or a member function of a class-like enclosing the
    route's routing root (`_ktor_member_function_names`, matched by
    declaration spans since fix C10), or an explicitly imported name can
    shadow a `::reference` -- an inherited member, a `with(x) { }`
    receiver's member, or a top-level extension function whose receiver is
    an enclosing class does not (the first two are not indexed; PR 1
    records the extension under its plain function name, so with a
    same-name top-level function the two records merge by qualname) -- and
    a reference must not silently resolve to a top-level namesake."""
    names: set[str] = set()
    stack: list[tuple[Any, str]] = [(root, "top")]
    while stack:
        node, scope = stack.pop()
        kind = node.type
        if kind == "function_declaration":
            name_node = node.child_by_field_name("name")
            if name_node is not None and scope == "local":
                names.add(_text(name_node))
        if node is root:
            child_scope = "top"
        elif kind in ("class_declaration", "object_declaration", "companion_object"):
            child_scope = "member"
        elif kind in ("class_body", "enum_class_body"):
            # The class-like parent set `member`; the body's own children are
            # still members. An `init { }` block (`anonymous_initializer`) is
            # none of the class-like kinds, so the `else` branch below gives
            # its own children scope `local` -- there is no fall-through, the
            # node kind alone decides each level's scope.
            child_scope = "member"
        else:
            child_scope = "local"
        for child in node.named_children:
            stack.append((child, child_scope))
    return names


def _ktor_member_function_names(root: Any) -> dict[tuple[int, int], frozenset[str]]:
    """Ruling V (fix C10): the simple names of the functions declared DIRECTLY
    inside each class/object/companion body (its `class_body`, an enum's `enum_class_body`),
    keyed by that class-like node's byte span `(start_byte, end_byte)` --
    never by a name or display qualname, so two same-named classes never
    share a bucket and a class whose name `_member_qualname` cuts still
    matches the spans its routes carry. For a class or object, the body's
    `companion_object` child's member names are unioned into the same bucket
    (the companion's members are in the enclosing class's scope); the
    companion keeps its own bucket as well. One bounded pass on an explicit
    stack; no identity comparisons -- children are keyed by span -- and no
    per-chain unions anywhere: `_emit_ktor` looks each enclosing span up in
    O(chain length). A function declared inside a member's body is not a
    member name (it is `_ktor_local_function_names`' local). A bucket is
    seen only by a route whose routing root lies inside the same
    declaration: the root search hands out the spans it entered, so a route
    whose root a class-like does not enclose never carries its span."""
    members: dict[tuple[int, int], set[str]] = {}
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        kind = node.type
        if kind in ("class_declaration", "object_declaration", "companion_object"):
            body = _child_of_type(node, "class_body")
            if body is None:
                # an enum's members sit in its `enum_class_body`
                body = _child_of_type(node, "enum_class_body")
            # The body's byte span, not its identity: `body` and the children
            # below come from separate child accesses, and the binding may
            # return a fresh object per access -- only spans can be compared.
            body_span = (body.start_byte, body.end_byte) if body is not None else None
            if body is not None:
                bucket = members.setdefault((node.start_byte, node.end_byte), set())
                for child in body.named_children:
                    if child.type == "function_declaration":
                        name_node = child.child_by_field_name("name")
                        if name_node is not None:
                            bucket.add(_text(name_node))
                    elif kind != "companion_object" and child.type == "companion_object":
                        # The class's own companion: its members join this
                        # class's bucket (a companion cannot nest another).
                        companion_body = _child_of_type(child, "class_body")
                        if companion_body is not None:
                            for member in companion_body.named_children:
                                if member.type == "function_declaration":
                                    name_node = member.child_by_field_name("name")
                                    if name_node is not None:
                                        bucket.add(_text(name_node))
                    stack.append(child)
            stack.extend(
                c for c in node.named_children
                if body_span is None or (c.start_byte, c.end_byte) != body_span
            )
            continue
        stack.extend(node.named_children)
    return {span: frozenset(fns) for span, fns in members.items()}


# Task 5 (PR 2): same-file `fun Route.x()` route groups. The receivers a
# group declaration may declare (normalized by `_receiver_text`) and the
# per-file budget on call expansions (C5: successful entries only, counted
# across routing-root and fallback walks alike).
_KTOR_GROUP_RECEIVERS = frozenset({"Route", "io.ktor.server.routing.Route"})
_MAX_GROUP_EXPANSIONS = 64

# Fix round 1 (T11): the per-file statement budget. The expansion budget
# above bounds the NUMBER of entries into group bodies, not the work (64 x
# body size). Measured on a 450 KB hostile file -- `fun Route.big()` with
# 20,000 verbs called 64 times from `routing { }`: end to end 713.90 s and
# a 3,967 MB peak (1,280,000 entries); discovery alone 67.30 s / 297 MB.
# 4,096 statements bound an expanded body's discovery cost to well under a
# second (about 180 microseconds per verb statement, measured) and the
# routes emitted from expanded bodies to 4,096; a real file reads a few
# hundred statements in its groups (ktor-samples: 25 groups, at most a
# handful of verbs each). Every statement node of an expanded body costs
# one unit, comment nodes included -- a comment costs no work, but
# counting it keeps the bound simple and tight (confirmed by execution
# that `block.named_children` holds comment nodes).
_KTOR_MAX_GROUP_STATEMENTS = 4096


class _KtorGroup(NamedTuple):
    """One indexed `fun Route.x()` declaration (Task 5, T1). `stmts` holds
    the body's statements -- a `block`'s named children, or the named
    children of a non-block `function_body` (an expression body) -- or None
    for a bodyless declaration, which stays in the index (it counts for
    ambiguity and blocks resolution) but can never be walked. `scope` is the
    DECLARATION's `(owner qualname, enclosing class-like spans)` pair, with
    the truncation sentinel included in the spans; `declaring_class` is the
    innermost class-like span, or None for a top-level group."""

    span: tuple[int, int]
    name: str
    stmts: tuple[Any, ...] | None
    scope: tuple[str, tuple[tuple[int, int], ...]]
    line: int
    declaring_class: tuple[int, int] | None


class _KtorGroupState:
    """Task 5's per-file group index, blocker tables and expansion state.
    `by_name`/`vector` are the index (each bucket and the vector in source
    order); the blocker tables mirror Ruling V's shadow rules --
    `local_names` every function declared in executable scope, `top_names`
    the non-group top-level functions, `member_names` the non-group members
    of each class-like keyed by that class-like's byte span (a companion's
    members join the enclosing class's bucket too) -- and are consulted only
    when a call's name has an index bucket. `entered` holds the spans read
    whole under a mount or walked as a fallback root (fallback scheduling;
    never retracted), `active` the spans on the current stack (the cycle
    guard; retracted on leave).
    `notes` accumulates the group notes in first-occurrence order and lands
    on `_KtorDiscovery.group_notes` verbatim. Fix round 1 (T11) adds the
    per-file statement budget: `statements` counts down every statement read
    INSIDE an expanded group body (`mount_depth > 0`) and `statements_noted`
    dedups the cut note; `mount_depth` is how many bodies entered FROM A
    CALL SITE are on the walk's stack right now (a fallback root's own body
    does not count); `cut_depths` holds the `mount_depth` values at which a
    STATEMENT was denied. Fix round 3: an expansion joins `entered` at its
    LEAVE only when no statement was denied at its own `mount_depth`, so a
    body the budget denied mid-read is never entered and reports itself
    unprefixed from the fallback, while a body read whole under a mount
    never gets an unprefixed copy."""

    __slots__ = (
        "active",
        "budget_noted",
        "by_name",
        "cut_depths",
        "entered",
        "expansions",
        "imports",
        "local_names",
        "member_names",
        "mount_depth",
        "notes",
        "noted_names",
        "statements",
        "statements_noted",
        "top_names",
        "vector",
    )

    def __init__(self, imports: dict[str, str]) -> None:
        self.by_name: dict[str, list[_KtorGroup]] = {}
        self.vector: list[_KtorGroup] = []
        self.imports = imports
        self.local_names: set[str] = set()
        self.top_names: set[str] = set()
        self.member_names: dict[tuple[int, int], set[str]] = {}
        self.entered: set[tuple[int, int]] = set()
        self.active: set[tuple[int, int]] = set()
        self.expansions = 0
        self.notes: list[str] = []
        self.noted_names: set[str] = set()
        self.budget_noted = False
        self.statements = _KTOR_MAX_GROUP_STATEMENTS
        self.statements_noted = False
        self.mount_depth = 0
        self.cut_depths: set[int] = set()


def _ktor_routes(root: Any, text: str, imports: dict[str, str] | None = None) -> _KtorDiscovery:
    """Every Ktor route occurrence of a file, in discovery order (R11: roots
    in source order, statements in source order, a builder's body before the
    next statement). Two bounded walks on explicit stacks:

    - the root search visits the whole tree in source order -- `routing`
      roots are found through any lambda in a function body, including an
      `embeddedServer(…) { routing { … } }` bootstrap -- and never looks for
      further roots inside the lambda of a root it accepted (each routing
      body is walked exactly once) nor below an indexed group's body (Task 5,
      T2: a `routing { }` inside a group body is that body's builder
      statement, never an independent root);
    - the builder walk per root reads statements (R2-R9), entering builder
      bodies and transparent statement containers only -- and, since Task 5,
      expanding a same-file `fun Route.x()` group at each bare untyped call.

    The SAME pass indexes the groups (T1) and collects the blocker tables
    (T1b): one source-preorder walk where every frame knows whether it sits
    in executable scope (Ruling V's classification: file-root children are
    top-level, class-like and `class_body` children are members, everything
    else is local and executable). A declaration is a group iff its
    normalized receiver is exactly `Route` or `io.ktor.server.routing.Route`
    and it is NOT in executable scope. After the routing roots are walked,
    each indexed group with a body that no walk entered is walked from the
    empty state in source order (T6, the fallback), under the same file
    budget. Fix round 1 (T11) bounds the WORK of expansions too: every
    statement read inside a call-site expansion is charged to a per-file
    statement budget (`_KTOR_MAX_GROUP_STATEMENTS`); an expansion enters
    `entered` only at its LEAVE and only when no statement was denied at
    its own `mount_depth` (fix round 3), so a body denied mid-read is
    never entered and the fallback re-reads it whole, while a group read
    whole under any mount never gets an unprefixed fallback copy; one note
    names the first denied statement's line.

    Builder bodies nested deeper than `_MAX_NESTING_DEPTH` are not entered
    (fix F7); the line of the first builder call whose body would have been
    read (fix round 1c N3: a builder skipped for its own reasons -- no
    lambda, a regex route -- is never the cap) comes back as
    `nesting_cap_line`, the line of the first emitted occurrence whose
    display path was cut at `_KTOR_DISPLAY_PATH_CAP` (fix Q4) as
    `path_cap_line`, and the group notes (budget, ambiguous, unresolved) in
    first-occurrence order as `group_notes`, for the `parse_error` notes.
    Task 1: occurrences only -- no entry points, no effects. Task 7: the
    `has_root` flag reports whether any root (a `routing` root or a fallback
    root) was walked, the file-level evidence `analyze` needs for the
    `ktor` framework tag."""
    if "routing" not in text and "Route" not in text:
        # Task 5 (T8): the text gate accepts groups-only files too.
        return _KtorDiscovery([], None, None)
    roots: list[tuple[Any, str, tuple[tuple[int, int], ...]]] = []  # (the root's lambda per ruling N, owner, enclosing class-like spans)
    groups = _KtorGroupState(imports or {})
    # Root search + group index + blocker tables in ONE preorder pass. Each
    # frame carries PR 1's naming context (R10, ruling J): an enclosing
    # function wins over a property, and a property names the owner only
    # when no function encloses the root. Each level's prefix is bounded
    # by `_member_qualname` (fix F6), so deeply nested types stay linear.
    # Fix C10: the frames also carry the byte spans of the ENCLOSING
    # class-like declarations, outermost FIRST -- a span is appended when the
    # stack enters one (names never key the shadow sets: same-named classes
    # and `_member_qualname`'s cut both break a name key), and the tuple is
    # capped at `_MAX_NESTING_DEPTH` like every other nesting bound, with the
    # `_KTOR_CHAIN_TRUNCATED` sentinel in place of any further class-like
    # (ruling V: a chain truncated at the cap leaves every reference
    # unresolved). Task 5 frames add: `search` (root discovery; disabled
    # inside an accepted routing root's whole subtree and below an indexed
    # group's body -- the walk still descends there for the blocker tables,
    # Ruling V's classification unchanged), the frame's own declaration
    # scope ("top" at the file root, "member" inside a class-like or its
    # `class_body`, "local" -- i.e. executable -- everywhere else), and
    # `member_key`, the class-like span(s) whose member-name bucket a direct
    # `function_declaration` child joins (a companion's members join the
    # enclosing class's bucket as well, like `_ktor_member_function_names`).
    # Fix round 1 (Q11c) adds `in_exec`, the EXECUTABLE ancestry -- separate
    # from Ruling V's `decl_scope` (a class body's children stay `member`
    # even when the class sits in a function body): True as soon as any
    # ancestor is anything other than the file root or a class-like / class
    # body. It gates group INDEXING only; the blocker tables keep Ruling V's
    # classification (a `fun Route.x()` member of a local class is still a
    # member name).
    stack: list[tuple[Any, str, str, str, tuple[tuple[int, int], ...], bool, str, tuple[tuple[int, int], ...], bool]] = [
        (root, "", "", "", (), True, "top", (), False)
    ]
    while stack:
        node, prefix, fn_owner, prop_owner, classes, search, decl_scope, member_key, in_exec = stack.pop()
        kind = node.type
        is_group = False
        # This frame's children sit in executable scope unless every one of
        # their ancestors up to here was the file root or a class-like /
        # class body (fix round 1, Q11c). B-8: an enum's members sit in its
        # `enum_class_body` and are members like any other class's.
        child_in_exec = in_exec or (
            node is not root
            and kind
            not in (
                "class_declaration",
                "object_declaration",
                "companion_object",
                "class_body",
                "enum_class_body",
            )
        )
        if search and kind == "call_expression":
            root_lambda = _ktor_routing_root_lambda(node)
            if root_lambda is not None:
                roots.append((root_lambda, fn_owner or prop_owner, classes))
                # Never search inside an accepted root's lambda -- but keep
                # descending for the blocker tables (a local function there
                # shadows a group call by name just the same).
                for child in reversed(node.named_children):
                    stack.append(
                        (child, prefix, fn_owner, prop_owner, classes, False, "local", (), child_in_exec)
                    )
                continue
        if kind in ("class_declaration", "object_declaration"):
            cname = _type_decl_name(node)
            if cname:
                prefix = _member_qualname(prefix, cname + ".")
            if len(classes) < _MAX_NESTING_DEPTH:
                classes = classes + ((node.start_byte, node.end_byte),)
            elif len(classes) == _MAX_NESTING_DEPTH:
                # Ruling V: one sentinel marks the truncation; nothing is
                # appended after it, so the tuple stays at most 65 entries.
                classes = classes + (_KTOR_CHAIN_TRUNCATED,)
        elif kind == "companion_object":
            prefix = _member_qualname(prefix, _companion_name(node) + ".")
            if len(classes) < _MAX_NESTING_DEPTH:
                classes = classes + ((node.start_byte, node.end_byte),)
            elif len(classes) == _MAX_NESTING_DEPTH:
                classes = classes + (_KTOR_CHAIN_TRUNCATED,)
        elif kind == "function_declaration":
            fname_node = node.child_by_field_name("name")
            if fname_node is not None:
                fname = _text(fname_node)
                fn_owner = _member_qualname(prefix, fname)
                if decl_scope == "local":
                    # Ruling V's classification, unchanged: a function
                    # declared in executable scope shadows a group call by
                    # name alone (T1b; `_ktor_local_function_names` and its
                    # lazy use for references stay as they are).
                    groups.local_names.add(fname)
                else:
                    receiver = _extension_receiver(node)
                    if (
                        not in_exec
                        and receiver is not None
                        and _receiver_text(receiver) in _KTOR_GROUP_RECEIVERS
                    ):
                        # Task 5 (T1), fix round 1 (Q11c): an indexed group
                        # declaration -- the receiver matches AND no
                        # ancestor is executable scope (a `fun Route.x()`
                        # inside a function body or lambda, even inside a
                        # class declared there, is never indexed). A block
                        # body's named children are the statements; an
                        # expression body's are the function_body's own named
                        # children; no body stays in the index (it can never
                        # be walked, but it counts for ambiguity and blocks
                        # resolution).
                        body_node = _child_of_type(node, "function_body")
                        if body_node is None:
                            stmts = None
                        else:
                            block = _child_of_type(body_node, "block")
                            stmts = tuple((block if block is not None else body_node).named_children)
                        is_group = True
                        entry = _KtorGroup(
                            span=(node.start_byte, node.end_byte),
                            name=fname,
                            stmts=stmts,
                            scope=(_member_qualname(prefix, fname), classes),
                            line=_line(node),
                            declaring_class=(
                                classes[-1]
                                if classes and classes[-1] != _KTOR_CHAIN_TRUNCATED
                                else None
                            ),
                        )
                        groups.by_name.setdefault(fname, []).append(entry)
                        groups.vector.append(entry)
                    elif decl_scope == "top":
                        groups.top_names.add(fname)
                    else:
                        for key in member_key:
                            groups.member_names.setdefault(key, set()).add(fname)
        elif kind == "property_declaration":
            pname, _ptype, is_property, _init = _property_decl(node)
            if pname and is_property:
                prop_owner = pname
        # Push the children (reverse source order), computing each child's
        # declaration scope and member bucket from this frame. `search` dies
        # below an accepted routing root's subtree and below an indexed
        # group's body; the walk still descends there for the blockers.
        body_span: tuple[int, int] | None = None
        body_keys: tuple[tuple[int, int], ...] = ()
        if kind in ("class_declaration", "object_declaration", "companion_object"):
            body = _child_of_type(node, "class_body")
            if body is None:
                body = _child_of_type(node, "enum_class_body")
            if body is not None:
                body_span = (body.start_byte, body.end_byte)
                body_keys = ((node.start_byte, node.end_byte),)
                if (
                    kind == "companion_object"
                    and len(classes) >= 2
                    and classes[-2] != _KTOR_CHAIN_TRUNCATED
                ):
                    # The companion's members join the enclosing class's
                    # bucket too (a companion cannot nest another).
                    body_keys = body_keys + (classes[-2],)
        for child in reversed(node.named_children):
            if kind in ("class_body", "enum_class_body"):
                child_scope, child_keys = "member", member_key
            elif body_span is not None and (child.start_byte, child.end_byte) == body_span:
                child_scope, child_keys = "member", body_keys
            elif node is root:
                child_scope, child_keys = "top", ()
            else:
                child_scope, child_keys = "local", ()
            stack.append(
                (
                    child, prefix, fn_owner, prop_owner, classes,
                    search and not is_group, child_scope, child_keys, child_in_exec,
                )
            )
    routes: list[_KtorRoute] = []
    cap_line: int | None = None
    path_cap_line: int | None = None
    has_root = bool(roots)  # Task 7: a `routing` root counts as soon as it is recognized
    for root_lambda, owner, enclosing_classes in roots:
        # Ruling N: a named-lambda root's lambda is the `lambda_literal`
        # itself; a trailing lambda's body is its `lambda_literal` child.
        body = (
            root_lambda
            if root_lambda.type == "lambda_literal"
            else _child_of_type(root_lambda, "lambda_literal")
        )
        if body is not None:
            walked_cap, walked_path_cap = _ktor_walk_builder(
                tuple(body.named_children), (owner, enclosing_classes), routes, groups
            )
            if walked_cap is not None and cap_line is None:
                cap_line = walked_cap
            if walked_path_cap is not None and path_cap_line is None:
                path_cap_line = walked_path_cap
    for entry in groups.vector:
        # Task 5 (T6): the fallback -- every indexed group with a walkable
        # body that no walk entered is itself a root from the empty state,
        # in source order. `entered` holds the spans read whole under a
        # mount, or walked as a fallback root (fix round 3), and is never
        # retracted, so a group mounted whole by an earlier walk is never
        # also a fallback root; its own span is active for the duration,
        # so a self-call stays silent (C4).
        if entry.stmts is None or entry.span in groups.entered:
            continue
        groups.entered.add(entry.span)
        groups.active.add(entry.span)
        walked_cap, walked_path_cap = _ktor_walk_builder(
            entry.stmts, entry.scope, routes, groups
        )
        has_root = True  # Task 7: the group was walked as a fallback root
        groups.active.discard(entry.span)
        if walked_cap is not None and cap_line is None:
            cap_line = walked_cap
        if walked_path_cap is not None and path_cap_line is None:
            path_cap_line = walked_path_cap
    return _KtorDiscovery(routes, cap_line, path_cap_line, tuple(groups.notes), has_root)


def _ktor_control_bodies(node: Any) -> list[Any]:
    """A control node's body children (correction 2, fix F2): conditions,
    iterables and a `when_entry`'s condition are never statements, and an
    unbraced body is a direct child of the control node. Comment nodes are
    dropped before any indexing: a comment is never a body child, and one
    ahead of an `if` condition must not promote the condition to a
    statement."""
    named = [c for c in node.named_children if c.type not in _KTOR_COMMENT_NODES]
    kind = node.type
    if kind == "if_expression":
        return list(named[1:])  # the first child is the condition
    if kind in ("for_statement", "while_statement"):
        return [named[-1]] if named else []  # the last child is the body
    if kind == "do_while_statement":
        return list(named[:-1])  # the last child is the condition
    if kind == "try_expression":
        return [c for c in named if c.type in _KTOR_BODY_BLOCKS]
    if kind == "when_expression":
        return [c for c in named if c.type == "when_entry"]
    if kind == "when_entry":
        kids = node.children
        for i, child in enumerate(kids):
            if child.type == "->":
                return [
                    c
                    for c in kids[i + 1:]
                    if c.is_named and c.type not in _KTOR_COMMENT_NODES
                ]
        return []
    return []


def _ktor_body_frames(children: list[Any]) -> list[tuple[tuple[Any, ...], int]]:
    """Frames for a control node's body children (correction 2): a braced
    body (`block`/`catch_block`/`finally_block`) is a statement list, an
    unbraced body statement is a single-statement frame. Natural order; the
    caller pushes them reversed so they pop in source order."""
    frames: list[tuple[tuple[Any, ...], int]] = []
    for child in children:
        if child.type in _KTOR_BODY_BLOCKS:
            frames.append((tuple(child.named_children), 0))
        else:
            frames.append(((child,), 0))
    return frames


def _ktor_note_statement_cut(groups: _KtorGroupState, line: int) -> None:
    """Fix round 1 (T11), at the cut: the first denied statement (or the
    group call the budget denies when no statement was denied yet). One
    note per file at that line, nothing else -- fix round 3: a body the
    budget denied mid-read is detected at its own LEAVE (its `mount_depth`
    is in `cut_depths` there), never enters `entered`, and so reports
    itself whole from the fallback. Assert-free: a no-op once the note
    exists."""

    if groups.statements_noted:
        return
    groups.statements_noted = True
    groups.notes.append(
        f"Ktor route groups cut at {_KTOR_MAX_GROUP_STATEMENTS} statements (line {line})"
    )


def _ktor_walk_builder(
    stmts: tuple[Any, ...],
    scope: tuple[str, tuple[tuple[int, int], ...]],
    routes: list[_KtorRoute],
    groups: _KtorGroupState,
) -> tuple[int | None, int | None]:
    """Statements of one builder body (R2-R9, R11) on an explicit stack.
    `scope` is the `(owner, enclosing class-like spans)` pair every
    occurrence of this body carries -- the routing root's values, or the
    DECLARATION's values of the group whose body is being walked (Task 5,
    T5). `groups` is the file's group index/state: a bare untyped call whose
    name has an index bucket expands the group in place (T3), inheriting the
    live path state, marker list and selector and switching owner and class
    chain to the declaration's.

    Frames carry no path or marker state (fix F1): one immutable
    `_KtorPathState` for the composed prefix (fix Q4 -- a builder extends it
    once at push time and the leave sentinel restores the saved state, so
    entering a body never costs work proportional to the composed prefix
    (it costs the route's own segment) and the exact path is never built),
    one mutable `markers` list and one `selector` serve the whole walk, and
    a "leave" sentinel frame, pushed under the body frame, restores them
    when the body is finished. Since Task 5 the sentinel also restores
    `depth` and `scope` and, for a group entry, removes the group's span
    from `active` (T4) -- never from `entered` -- and unwinds one mount
    (fix round 1, T11); since fix round 3 it also marks the group read
    whole (entered) exactly when no statement was denied at the body's own
    `mount_depth`. Since fix round 1 every statement read while a
    call-site expansion is on the stack (`groups.mount_depth > 0`) is
    charged to the file's statement budget; a denied statement is not read
    (the frames unwind normally and the sentinels restore state). Verbs
    finalize their own extension of the current state; `handle` finalizes
    the state as it is. Builder bodies nested deeper than
    `_MAX_NESTING_DEPTH` are not entered (fix F7), and the first emitted
    occurrence whose display path was cut at `_KTOR_DISPLAY_PATH_CAP`
    (fix Q4) is recorded with its line. Returns (the line of the first
    builder call whose body would have been read -- fix round 1c N3: a
    builder skipped for its own reasons -- no lambda, a regex route -- is
    never the cap, the line of the first emitted cut occurrence) for the
    `parse_error` notes."""
    path = _KTOR_EMPTY_PATH
    markers: list[str] = []
    selector: str | None | object = None
    depth = 0
    cap_line: int | None = None
    path_cap_line: int | None = None
    stack: list[tuple[Any, ...]] = [(stmts, 0)]
    while stack:
        frame = stack.pop()
        if frame[0] is None:
            # Leave sentinel: (None, saved_path, saved_selector, had_marker,
            # saved_depth, saved_scope, leaving_group, was_expansion). A
            # group's sentinel removes the span from `active` (T4) -- never
            # from `entered` -- and unwinds one mount (T11). Fix round 3:
            # the span ENTERS `entered` here only when no statement was
            # denied at this body's own `mount_depth` (`cut_depths`): the
            # cut can be recorded at a call denial or inside a NESTED
            # expansion while this body itself was read whole, so "no
            # denial at my depth" is exactly "read whole" (after the one
            # cut no expansion is entered, so a depth is never reused by a
            # later body) -- a called group read whole never gets an
            # unprefixed fallback copy and a body denied mid-read always
            # reports itself from the fallback.
            if frame[1] is not None:
                path = frame[1]
            if frame[3]:
                markers.pop()
            selector = frame[2]
            depth = frame[4]
            scope = frame[5]
            if frame[6] is not None:
                groups.active.discard(frame[6])
            if frame[7]:
                if frame[6] is not None and groups.mount_depth not in groups.cut_depths:
                    groups.entered.add(frame[6])
                groups.mount_depth -= 1
            continue
        stmts, index = frame
        if index >= len(stmts):
            continue
        stack.append((stmts, index + 1))
        stmt = stmts[index]
        if groups.mount_depth > 0:
            # Fix round 1 (T11): statements read inside a call-site
            # expansion are charged to the file's statement budget (checked
            # before the rule-T annotated unwrap; the statement itself is
            # not read when denied). Statements read at `mount_depth == 0`
            # -- the routing roots, a fallback root's own body outside
            # every expansion -- are never charged, so every uncalled
            # group's literal routes stay O(file), read once like direct
            # verbs.
            if groups.statements <= 0:
                # Fix round 3: the denial marks THIS body's own depth --
                # a statement read inside the body mounted at this depth
                # was denied, so that body was not read whole.
                groups.cut_depths.add(groups.mount_depth)
                _ktor_note_statement_cut(groups, _line(stmt))
                continue
            groups.statements -= 1
        while stmt is not None and stmt.type == "annotated_expression":
            # Walk rule T: an annotated statement is transparent -- the
            # statement is its last named child that is not an `annotation`,
            # one level per annotation (the grammar nests them), then handled
            # exactly as below. Nothing else is entered: the annotation's own
            # arguments are never statements.
            named = [c for c in stmt.named_children if c.type != "annotation"]
            stmt = named[-1] if named else None
        if stmt is None:
            continue
        if stmt.type in _KTOR_CONTROL or stmt.type == "when_entry":
            # Transparent containers (correction 2): bodies are statement
            # lists or single unbraced statements; conditions, iterables and
            # `when_entry` conditions are never pushed.
            for body_frame in reversed(_ktor_body_frames(_ktor_control_bodies(stmt))):
                stack.append(body_frame)
            continue
        if stmt.type in _KTOR_BODY_BLOCKS:
            stack.append((tuple(stmt.named_children), 0))
            continue
        call = None
        if stmt.type == "navigation_expression":
            call = _ktor_chain_head(stmt)
        elif stmt.type == "call_expression":
            call = stmt
        if call is None:
            continue
        callee, args, type_args, _ = _ktor_call_parts(call)
        lam_call = call  # the call whose lambda ruling N reads (fix F3's unwrap re-reads it)
        while callee is not None and callee.type == "navigation_expression":
            # A chained statement (`get("/x") { … }.describe { … }.tag("t")…`
            # parses as calls whose callee is the navigation ending in the
            # last link): unwrap to the chain head, repeatedly (correction 1,
            # fix F3 -- the chain alternates navigation and call nodes). The
            # links and lambdas after the head are never entered.
            head = _ktor_chain_head(callee)
            if head is None:
                callee = None  # `client.get`, `a.b.c.get`: no call head
                break
            callee, args, type_args, _ = _ktor_call_parts(head)
            lam_call = head
        if callee is None or callee.type != "identifier" or type_args is not None:
            # A qualified callee (`client.get`, `hx.get`) and a typed-body
            # overload (`post<Order>(…)`) are never builders or verbs, and
            # their lambdas are never entered (R3).
            continue
        name = _text(callee)
        if name in _KTOR_VERBS:
            pieces = _ktor_path_pieces(_ktor_first_arg(args))
            if pieces is None:  # a regex path yields no occurrence (R4)
                continue
            display, names, cut = _ktor_display_path(_ktor_extend_path(path, pieces))
            if cut and path_cap_line is None:
                path_cap_line = _line(call)
            reference, handler = _ktor_callback(_ktor_lambda_arg(lam_call), args)
            routes.append(_KtorRoute(
                method=_KTOR_METHODS[name],
                path=display,
                path_names=names,
                line=_line(call),
                handler=handler,
                reference=reference,
                owner=scope[0],
                middleware=tuple(markers),
                enclosing_classes=scope[1],
            ))
        elif name == "handle":
            display, names, cut = _ktor_display_path(path)
            if cut and path_cap_line is None:
                path_cap_line = _line(call)
            reference, handler = _ktor_callback(_ktor_lambda_arg(lam_call), args)
            routes.append(_KtorRoute(
                method=selector if isinstance(selector, str) else "ANY",
                path=display,
                path_names=names,
                line=_line(call),
                handler=handler,
                reference=reference,
                owner=scope[0],
                middleware=tuple(markers),
                enclosing_classes=scope[1],
            ))
        elif name in _KTOR_BUILDERS:
            lam = _ktor_lambda_arg(lam_call)
            if lam is None:
                continue
            # Ruling N: a named-lambda builder body is the `lambda_literal`
            # itself; a trailing lambda's body is its `lambda_literal` child.
            inner_body = (
                lam
                if lam.type == "lambda_literal"
                else _child_of_type(lam, "lambda_literal")
            )
            if inner_body is None:
                continue
            route_pieces: list[tuple[str, bool]] | None = None
            if name == "route":
                route_pieces = _ktor_path_pieces(_ktor_first_arg(args))
                if route_pieces is None:  # a regex route's body is not walked (R4)
                    continue
            if depth >= _MAX_NESTING_DEPTH:
                # Fix F7, adjusted N3: the cap check runs after the rules
                # that skip a builder for its own reasons (no lambda, a regex
                # route), so the reported line names only a body that would
                # have been walked.
                if cap_line is None:
                    cap_line = _line(call)
                continue
            saved_selector = selector
            saved_path: _KtorPathState | None = None
            had_marker = False
            if name == "route":
                saved_path = path
                # D1: the prefix is composed once per builder body, at push
                # time, into the immutable state the sentinel restores.
                path = _ktor_extend_path(path, route_pieces)
                route_selector = _ktor_route_selector(args)
                if route_selector is not None:
                    # With no selector argument the outer selector keeps
                    # enclosing: a `handle` takes the innermost *selector*
                    # (R8), and `route(path)` declares none of its own.
                    selector = route_selector
            elif name == "method":
                selector = _ktor_method_selector(args)
            elif name == "authenticate":
                # Task 3: the call's marker rides the whole subtree (ruling
                # R), deduplicated so the list holds at most two entries;
                # the sentinel pops it back when this frame appended it.
                marker = _ktor_auth_marker(args)
                if marker not in markers:
                    markers.append(marker)
                    had_marker = True
            # `routing` pushes no segment, no selector and no marker. The
            # sentinel restores the exact saved depth and scope (T4); a
            # builder appends no group span and is never a mount (T11:
            # `was_expansion` False).
            stack.append((None, saved_path, saved_selector, had_marker, depth, scope, None, False))
            stack.append((tuple(inner_body.named_children), 0))
            depth += 1
        elif groups.by_name.get(name) is not None:
            # Task 5 (T3): a bare untyped call whose name names an indexed
            # group. Checked after the verb / `handle` / builder branches --
            # those win even when they decline the statement (a regex
            # route), and a group named like a verb or builder keeps its DSL
            # meaning. The call's arguments are never inspected and its
            # lambda arguments are never entered.
            bucket = groups.by_name[name]
            entry = bucket[0]
            call_line = _line(call)
            if len(bucket) > 1:
                # (b) several same-name declarations: ambiguous, one note
                # per name, no binding guessed (C2).
                if name not in groups.noted_names:
                    groups.noted_names.add(name)
                    groups.notes.append(
                        f"Ktor route group '{name}' is ambiguous (line {call_line})"
                    )
            elif (
                entry.stmts is None
                or name in groups.local_names
                or name in groups.imports
                or name in groups.top_names
                or any(name in groups.member_names.get(span, _EMPTY) for span in scope[1])
                or (
                    entry.declaring_class is not None
                    and entry.declaring_class not in scope[1]
                )
                or _KTOR_CHAIN_TRUNCATED in scope[1]
                or _KTOR_CHAIN_TRUNCATED in entry.scope[1]
            ):
                # (c) unresolved (Q11a/Q11b): no body, a file-local or
                # explicitly imported namesake, a known non-group top-level
                # or enclosing-class member namesake, a member group outside
                # the calling scope's class chain, or a truncated chain on
                # either side -- the caller's, or the group's own (fix
                # round 3, C2 fail-closed: there the sentinel makes
                # `declaring_class` None, which would skip the dispatch
                # check and wrongly mount the group).
                # One note per name; the note shares the ambiguity dedup.
                if name not in groups.noted_names:
                    groups.noted_names.add(name)
                    groups.notes.append(
                        f"Ktor route group '{name}' could not be resolved"
                        f" (line {call_line})"
                    )
            elif entry.span in groups.active:
                # (d) a cycle: silent, no note, no budget consumed (C4).
                pass
            elif groups.expansions >= _MAX_GROUP_EXPANSIONS:
                # (e) the file budget: one note per file, at the line of
                # the first call it denies (walking literal statements
                # continues). (b) and (c) above still diagnose.
                if not groups.budget_noted:
                    groups.budget_noted = True
                    groups.notes.append(
                        f"Ktor route group expansion cut at"
                        f" {_MAX_GROUP_EXPANSIONS} calls (line {call_line})"
                    )
            elif groups.statements <= 0:
                # (e2, fix round 1 T11) the statement budget denies the
                # expansion: the group is not entered, so it becomes a
                # fallback root. The note may not exist yet -- possible
                # when the file's last charged statement was exactly the
                # 4,096th -- and is then recorded at this call's line.
                # Fix round 3: this denial marks NOTHING in `cut_depths` --
                # it denies the CALLED body, not the body the call
                # appears in (that one may well have been read whole).
                _ktor_note_statement_cut(groups, call_line)
            else:
                # (f) expand: inherit the live path state, markers and
                # selector; switch to the declaration's scope; the builder
                # depth restarts inside (C8) and restores on leave. The
                # body frame sits on top of the sentinel, so the whole
                # group body is walked before the next statement here.
                # T11: the expansion is one mount -- `mount_depth` counts
                # it until the sentinel unwinds it. The span is NOT added
                # to `entered` here -- only its leave, and only when no
                # statement was denied at the body's own `mount_depth`
                # (fix round 3), marks it read whole (T6: no unprefixed
                # copy of a called group).
                groups.expansions += 1
                groups.active.add(entry.span)
                stack.append((None, path, selector, False, depth, scope, entry.span, True))
                groups.mount_depth += 1
                depth = 0
                scope = entry.scope
                stack.append((entry.stmts, 0))
    return cap_line, path_cap_line
