"""Lightweight static analysis of Oracle PL/SQL source files."""

from __future__ import annotations

import re
from dataclasses import dataclass

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import EntryPoint, Function, Module, SideEffect
from legacy2mcp.analysis.walk import SourceFile


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    line: int

    def is_word(self, value: str) -> bool:
        return self.kind == "word" and self.value == value


class _ParseError(ValueError):
    """An invalid or unterminated PL/SQL construct."""


_TOKEN = re.compile(
    r"\s+|--[^\n]*|/\*|(?:nq|q)'|n?'|\"|"
    r"[a-z_][a-z0-9_$#]*|[0-9]+|"
    r":=|=>|<=|>=|<>|!=|[^\s]",
    re.IGNORECASE,
)

_QUOTE_PAIRS = {
    "[": "]",
    "{": "}",
    "(": ")",
    "<": ">",
}


def _read_quoted(
    text: str,
    start: int,
    quote: str,
    line: int,
) -> tuple[str, int]:
    """Read a quoted value, including doubled quote escapes."""
    parts: list[str] = []
    position = start

    while position < len(text):
        end = text.find(quote, position)

        if end == -1:
            break

        parts.append(text[position:end])

        if end + 1 < len(text) and text[end + 1] == quote:
            parts.append(quote)
            position = end + 2
            continue

        return "".join(parts), end + 1

    raise _ParseError(f"Unterminated quoted value at line {line}")


def _read_alternative_quote(
    text: str,
    start: int,
    line: int,
) -> tuple[str, int]:
    """Read Oracle alternative quoting, such as q'[some text]'."""
    if start >= len(text) or text[start].isspace():
        raise _ParseError(f"Invalid alternative quote at line {line}")

    opening = text[start]
    closing = _QUOTE_PAIRS.get(opening, opening)
    terminator = closing + "'"

    end = text.find(terminator, start + 1)

    if end == -1:
        raise _ParseError(
            f"Unterminated alternative quote at line {line}"
        )

    return text[start + 1:end], end + len(terminator)


def _tokenize(text: str) -> list[_Token]:
    """Tokenize source without evaluating or executing any SQL."""
    tokens: list[_Token] = []
    position = 0
    line = 1

    while position < len(text):
        match = _TOKEN.match(text, position)

        if match is None:
            raise _ParseError(f"Unexpected input at line {line}")

        raw = match.group()
        end = match.end()
        normalized = raw.lower()

        if raw.isspace() or raw.startswith("--"):
            pass

        elif raw == "/*":
            closing = text.find("*/", end)

            if closing == -1:
                raise _ParseError(
                    f"Unterminated comment at line {line}"
                )

            end = closing + 2

        elif normalized in {"q'", "nq'"}:
            value, end = _read_alternative_quote(
                text, end, line
            )
            tokens.append(_Token("string", value, line))

        elif normalized in {"'", "n'"}:
            value, end = _read_quoted(
                text, end, "'", line
            )
            tokens.append(_Token("string", value, line))

        elif raw == '"':
            value, end = _read_quoted(
                text, end, '"', line
            )
            tokens.append(_Token("identifier", value, line))

        elif raw[0].isalpha() or raw[0] == "_":
            tokens.append(
                _Token("word", normalized, line)
            )

        elif raw.isdigit():
            tokens.append(_Token("number", raw, line))

        else:
            tokens.append(_Token("symbol", raw, line))

        line += text.count("\n", position, end)
        position = end

    return tokens


def _is_identifier(token: _Token) -> bool:
    return token.kind in {"word", "identifier"}


def _word(tokens: list[_Token], index: int) -> str:
    if 0 <= index < len(tokens):
        token = tokens[index]

        if token.kind == "word":
            return token.value

    return ""


def _symbol(
    tokens: list[_Token],
    index: int,
    value: str,
) -> bool:
    return (
        0 <= index < len(tokens)
        and tokens[index].kind == "symbol"
        and tokens[index].value == value
    )


def _read_name(
    tokens: list[_Token],
    start: int,
) -> tuple[str, int]:
    """Read an optionally qualified identifier."""
    if start >= len(tokens) or not _is_identifier(tokens[start]):
        return "", start

    parts = [tokens[start].value]
    index = start + 1

    while (
        _symbol(tokens, index, ".")
        and index + 1 < len(tokens)
        and _is_identifier(tokens[index + 1])
    ):
        parts.append(tokens[index + 1].value)
        index += 2

    return ".".join(parts), index


def _header_end(
    tokens: list[_Token],
    start: int,
) -> int:
    """Find the end of a declaration, ignoring parameter parentheses."""
    depth = 0

    for index in range(start, len(tokens)):
        if _symbol(tokens, index, "("):
            depth += 1

        elif _symbol(tokens, index, ")"):
            depth -= 1

            if depth < 0:
                raise _ParseError(
                    f"Unexpected ')' at line {tokens[index].line}"
                )

        elif depth == 0 and (
            _word(tokens, index) in {"is", "as"}
            or _symbol(tokens, index, ";")
        ):
            return index

    raise _ParseError(
        f"Incomplete declaration at line {tokens[start - 1].line}"
    )


def _block_end(
    tokens: list[_Token],
    start: int,
) -> int:
    """Find the matching END of a BEGIN block."""
    stack: list[str] = []
    index = start

    while index < len(tokens):
        word = _word(tokens, index)

        if word in {"begin", "if", "loop", "case"}:
            stack.append(word)

        elif word == "end":
            if not stack:
                raise _ParseError(
                    f"Unexpected END at line {tokens[index].line}"
                )

            following = _word(tokens, index + 1)
            expected = stack.pop()

            if following in {"if", "loop", "case"}:
                if following != expected:
                    raise _ParseError(
                        f"Mismatched END at line {tokens[index].line}"
                    )

                index += 1

            elif expected not in {"begin", "case"}:
                raise _ParseError(
                    f"Incomplete END at line {tokens[index].line}"
                )

            elif expected == "begin":
                if (
                    index + 1 < len(tokens)
                    and _is_identifier(tokens[index + 1])
                ):
                    index += 1

                if not _symbol(tokens, index + 1, ";"):
                    raise _ParseError(
                        f"Missing ';' at line {tokens[index].line}"
                    )

                if not stack:
                    return index + 2

        index += 1

    raise _ParseError(
        f"Unclosed BEGIN block at line {tokens[start].line}"
    )


@dataclass(frozen=True)
class _Routine:
    name: str
    package: str
    line: int
    end_line: int
    declaration: bool
    body: tuple[_Token, ...]

    @property
    def qualname(self) -> str:
        if self.package:
            return f"{self.package}.{self.name}"

        return self.name


def _read_routine(
    tokens: list[_Token],
    start: int,
    package: str = "",
) -> tuple[_Routine, int]:
    name, after_name = _read_name(tokens, start + 1)

    if not name:
        raise _ParseError(
            f"Missing routine name at line {tokens[start].line}"
        )

    header = _header_end(tokens, after_name)

    if _symbol(tokens, header, ";"):
        return (
            _Routine(
                name=name,
                package=package,
                line=tokens[start].line,
                end_line=tokens[header].line,
                declaration=True,
                body=(),
            ),
            header + 1,
        )

    index = header + 1

    while index < len(tokens):
        word = _word(tokens, index)

        if word == "begin":
            end = _block_end(tokens, index)

            return (
                _Routine(
                    name=name,
                    package=package,
                    line=tokens[start].line,
                    end_line=tokens[end - 1].line,
                    declaration=False,
                    body=tuple(tokens[header + 1:end]),
                ),
                end,
            )

        if word in {"procedure", "function"}:
            raise _ParseError(
                "Nested routine declarations are not supported "
                f"at line {tokens[index].line}"
            )

        index += 1

    raise _ParseError(
        f"Missing routine body at line {tokens[start].line}"
    )


def _read_package(
    tokens: list[_Token],
    start: int,
) -> tuple[list[_Routine], list[_Routine], int]:
    index = start + 1
    is_body = _word(tokens, index) == "body"

    if is_body:
        index += 1

    package, index = _read_name(tokens, index)

    if not package:
        raise _ParseError(
            f"Missing package name at line {tokens[start].line}"
        )

    header = _header_end(tokens, index)

    if _word(tokens, header) not in {"is", "as"}:
        raise _ParseError(
            f"Invalid package declaration at line {tokens[start].line}"
        )

    declarations: list[_Routine] = []
    definitions: list[_Routine] = []
    index = header + 1

    while index < len(tokens):
        word = _word(tokens, index)

        if word in {"procedure", "function"}:
            routine, index = _read_routine(
                tokens, index, package
            )

            if routine.declaration:
                if not is_body:
                    declarations.append(routine)
            else:
                definitions.append(routine)

            continue

        if word == "end":
            index += 1

            if (
                index < len(tokens)
                and _is_identifier(tokens[index])
            ):
                closing_name = tokens[index].value

                if closing_name != package.rsplit(".", 1)[-1]:
                    raise _ParseError(
                        f"Mismatched package name at line "
                        f"{tokens[index].line}"
                    )

                index += 1

            if not _symbol(tokens, index, ";"):
                raise _ParseError(
                    f"Missing package terminator at line "
                    f"{tokens[index - 1].line}"
                )

            return declarations, definitions, index + 1

        if word == "begin":
            end = _block_end(tokens, index)
            return declarations, definitions, end

        index += 1

    raise _ParseError(
        f"Unclosed package at line {tokens[start].line}"
    )


def _read_program(
    tokens: list[_Token],
) -> tuple[list[_Routine], list[_Routine]]:
    """Separate public declarations from executable definitions."""
    declarations: list[_Routine] = []
    definitions: list[_Routine] = []
    index = 0

    while index < len(tokens):
        if _word(tokens, index) != "create":
            index += 1
            continue

        index += 1

        if (
            _word(tokens, index) == "or"
            and _word(tokens, index + 1) == "replace"
        ):
            index += 2

        if _word(tokens, index) in {
            "editionable", "noneditionable"
        }:
            index += 1

        word = _word(tokens, index)

        if word == "package":
            public, private, index = _read_package(
                tokens, index
            )

            declarations.extend(public)
            definitions.extend(private)

        elif word in {"procedure", "function"}:
            routine, index = _read_routine(tokens, index)

            if routine.declaration:
                declarations.append(routine)
            else:
                definitions.append(routine)
                declarations.append(routine)

        else:
            index += 1

    return declarations, definitions


def _database_effect(
    tokens: list[_Token],
    index: int,
) -> SideEffect | None:
    """Recognize supported static SQL write statements."""
    verb = _word(tokens, index)
    following = _word(tokens, index + 1)

    if verb in {"insert", "merge"} and following == "into":
        table, _ = _read_name(tokens, index + 2)

    elif verb == "update" and following != "set":
        if _word(tokens, index - 1) == "for":
            return None

        table, _ = _read_name(tokens, index + 1)

    elif verb == "delete":
        if following == "from":
            table, _ = _read_name(tokens, index + 2)

        elif following and following not in {"where", "set"}:
            table, _ = _read_name(tokens, index + 1)

        else:
            return None

    else:
        return None

    if not table:
        return None

    return SideEffect(
        kind="db",
        op="write",
        call=verb.upper(),
        line=tokens[index].line,
        detail=table,
        verb=verb,
    )


def _package_effect(
    name: str,
    line: int,
) -> SideEffect | None:
    """Recognize calls to Oracle packages with external side effects."""
    package, separator, verb = name.rpartition(".")

    if not separator:
        return None

    if package == "utl_http":
        operation = (
            "write"
            if verb in {
                "begin_request",
                "request",
                "request_pieces",
                "write_text",
                "write_raw",
            }
            else "unknown"
        )
        kind = "http_out"

    elif package in {"utl_smtp", "utl_mail", "apex_mail"}:
        kind = "email"
        operation = "write"

    elif package == "dbms_aq" and verb == "enqueue":
        kind = "queue"
        operation = "write"

    elif package == "utl_file":
        kind = "file"

        if verb in {
            "get_line", "get_raw", "get_line_nchar",
            "fgetattr", "fgetpos", "is_open",
        }:
            operation = "read"

        elif verb in {
            "put", "put_line", "put_raw", "putf",
            "put_nchar", "put_line_nchar", "fremove",
            "fcopy", "frename", "fflush", "new_line",
        }:
            operation = "write"

        else:
            operation = "unknown"

    else:
        return None

    return SideEffect(
        kind=kind,
        op=operation,
        call=name,
        line=line,
        verb=verb,
    )


def _side_effects(body: tuple[_Token, ...]) -> list[SideEffect]:
    """Collect source-level effects without executing any statement."""
    tokens = list(body)
    effects: list[SideEffect] = []
    select_active = False
    merge_target = ""

    for index, token in enumerate(tokens):
        word = _word(tokens, index)

        if _symbol(tokens, index, ";"):
            select_active = False
            merge_target = ""

        if word == "select":
            select_active = True

        if select_active and word in {"from", "join"}:
            table, _ = _read_name(tokens, index + 1)

            if table:
                effects.append(
                    SideEffect(
                        kind="db",
                        op="read",
                        call="SELECT",
                        line=token.line,
                        detail=table,
                        verb="select",
                    )
                )

        if select_active and word == "for" and (
            _word(tokens, index + 1) == "update"
        ):
            effects.append(
                SideEffect(
                    kind="db",
                    op="unknown",
                    call="SELECT FOR UPDATE",
                    line=token.line,
                    verb="select for update",
                )
            )

        if (
            merge_target
            and word == "delete"
            and _word(tokens, index + 1) == "where"
        ):
            effects.append(
                SideEffect(
                    kind="db",
                    op="write",
                    call="MERGE DELETE",
                    line=token.line,
                    detail=merge_target,
                    verb="delete",
                )
            )

        if word in {"insert", "update", "delete", "merge"}:
            effect = _database_effect(tokens, index)

            if effect is not None:
                effects.append(effect)

                if word == "merge":
                    merge_target = effect.detail

        if (
            word == "execute"
            and _word(tokens, index + 1) == "immediate"
        ):
            effects.append(
                SideEffect(
                    kind="db",
                    op="unknown",
                    call="EXECUTE IMMEDIATE",
                    line=token.line,
                    verb="execute immediate",
                )
            )

        if (
            _is_identifier(token)
            and not _symbol(tokens, index - 1, ".")
            and _symbol(tokens, index + 1, ".")
        ):
            name, end = _read_name(tokens, index)

            if (
                _symbol(tokens, end, "(")
                or _symbol(tokens, end, ";")
            ):
                effect = _package_effect(name, token.line)

                if effect is not None:
                    effects.append(effect)

    return effects


_NON_CALL_WORDS = {
    "begin", "end", "if", "elsif", "else", "then", "loop",
    "case", "when", "return", "null", "exception", "raise",
    "select", "insert", "update", "delete", "merge",
    "into", "from", "join", "where", "values", "set",
    "in", "exists", "not", "and", "or", "over",
}


def _call_sites(body: tuple[_Token, ...]) -> dict[str, int]:
    """Collect routine calls with their first source location."""
    tokens = list(body)
    calls: dict[str, int] = {}

    for index, token in enumerate(tokens):
        if not _is_identifier(token):
            continue

        if _symbol(tokens, index - 1, "."):
            continue

        if token.kind == "word" and token.value in _NON_CALL_WORDS:
            continue

        if _word(tokens, index - 1) in {
            "into", "from", "join", "update", "end", "using",
        }:
            continue

        name, end = _read_name(tokens, index)

        with_arguments = _symbol(tokens, end, "(")

        without_arguments = (
            _symbol(tokens, end, ";")
            and (
                index == 0
                or _word(tokens, index - 1)
                in {"begin", "then", "else", "loop"}
                or _symbol(tokens, index - 1, ";")
            )
        )

        if with_arguments or without_arguments:
            calls.setdefault(name, token.line)

    return calls


class PLSQLAnalyzer:
    """Analyze PL/SQL source without connecting to Oracle."""

    languages = ("plsql",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        module = Module(
            path=source.rel,
            language="plsql",
            name=source.rel.rsplit(".", 1)[0],
            lines=len(text.splitlines()),
        )

        try:
            tokens = _tokenize(text)
            public, routines = _read_program(tokens)

            names: set[str] = set()

            for routine in routines:
                if routine.qualname in names:
                    raise _ParseError(
                        "Overloaded routines are not supported "
                        f"at line {routine.line}"
                    )

                names.add(routine.qualname)

            for routine in routines:
                calls = _call_sites(routine.body)

                module.functions.append(
                    Function(
                        qualname=routine.qualname,
                        line=routine.line,
                        end_line=routine.end_line,
                        calls=sorted(calls),
                        call_sites=calls,
                        side_effects=_side_effects(routine.body),
                    )
                )

            entry_points = [
                EntryPoint(
                    kind="stored_procedure",
                    framework="plsql",
                    handler=f"plsql:{routine.qualname}",
                    file=source.rel,
                    line=routine.line,
                    name=routine.qualname,
                )
                for routine in public
            ]

            entry_points.extend(
                _registration_entries(module, tokens)
            )

        except _ParseError as error:
            module.functions.clear()
            module.parse_error = str(error)
            return FileResult(module=module)

        return FileResult(
            module=module,
            entry_points=entry_points,
            frameworks={"plsql", *(ep.framework for ep in entry_points)},
        )


_REGISTRATIONS = {
    "ords.define_module": (
        "p_module_name", "p_base_path",
    ),
    "ords.define_template": (
        "p_module_name", "p_pattern",
    ),
    "ords.define_handler": (
        "p_module_name", "p_pattern", "p_method",
        "p_source_type", "p_source",
    ),
    "dbms_scheduler.create_job": (
        "job_name", "job_type", "job_action",
    ),
    "dbms_job.submit": (
        "job", "what",
    ),
}


def _argument_groups(
    tokens: list[_Token],
    start: int,
) -> list[list[_Token]]:
    """Split arguments at top-level commas."""
    groups: list[list[_Token]] = []
    current: list[_Token] = []
    depth = 0

    for index in range(start + 1, len(tokens)):
        token = tokens[index]

        if _symbol(tokens, index, "("):
            depth += 1

        elif _symbol(tokens, index, ")"):
            if depth == 0:
                if current:
                    groups.append(current)

                return groups

            depth -= 1

        elif depth == 0 and _symbol(tokens, index, ","):
            groups.append(current)
            current = []
            continue

        current.append(token)

    raise _ParseError(
        f"Unclosed arguments at line {tokens[start].line}"
    )


def _registration_calls(
    tokens: list[_Token],
) -> list[tuple[str, int, dict[str, list[_Token]]]]:
    registrations = []

    for index, token in enumerate(tokens):
        if not _is_identifier(token):
            continue

        if _symbol(tokens, index - 1, "."):
            continue

        name, end = _read_name(tokens, index)

        if (
            name not in _REGISTRATIONS
            or not _symbol(tokens, end, "(")
        ):
            continue

        arguments: dict[str, list[_Token]] = {}
        positional = _REGISTRATIONS[name]

        for position, group in enumerate(
            _argument_groups(tokens, end)
        ):
            if (
                len(group) >= 3
                and _is_identifier(group[0])
                and _symbol(group, 1, "=>")
            ):
                arguments[group[0].value] = group[2:]

            elif position < len(positional):
                arguments[positional[position]] = group

        registrations.append((name, token.line, arguments))

    return registrations


def _literal(
    arguments: dict[str, list[_Token]],
    name: str,
) -> _Token | None:
    value = arguments.get(name, [])

    if len(value) == 1 and value[0].kind == "string":
        return value[0]

    return None


def _literal_value(
    arguments: dict[str, list[_Token]],
    name: str,
    default: str = "",
) -> str:
    token = _literal(arguments, name)

    return token.value if token is not None else default


def _embedded_function(
    module: Module,
    name: str,
    source: _Token | None,
    registration_line: int,
) -> str:
    """Analyze a literal handler or job action as source, never execute it."""
    key = f"{module.path}::{name}"

    if source is None or not source.value.strip():
        module.functions.append(
            Function(
                qualname=name,
                line=registration_line,
                end_line=registration_line,
                side_effects=[
                    SideEffect(
                        kind="db",
                        op="unknown",
                        call="Unresolved PL/SQL source",
                        line=registration_line,
                        verb="unresolved source",
                    )
                ],
            )
        )
        return key

    tokens = tuple(
        _Token(
            token.kind,
            token.value,
            source.line + token.line - 1,
        )
        for token in _tokenize(source.value)
    )

    calls = _call_sites(tokens)

    module.functions.append(
        Function(
            qualname=name,
            line=source.line,
            end_line=source.line + source.value.count("\n"),
            calls=sorted(calls),
            call_sites=calls,
            side_effects=_side_effects(tokens),
        )
    )

    return key


def _route_path(base: str, pattern: str) -> str:
    """Build a route relative to the ORDS deployment root."""
    if pattern in {"", "."}:
        path = "/" + base.strip("/") + "/"

    else:
        path = "/" + "/".join(
            part.strip("/")
            for part in (base, pattern)
            if part.strip("/")
        )

    if path == "//":
        path = "/"

    return re.sub(
        r":([a-zA-Z_][a-zA-Z0-9_]*)",
        r"{\1}",
        path,
    )


def _registration_entries(
    module: Module,
    tokens: list[_Token],
) -> list[EntryPoint]:
    registrations = _registration_calls(tokens)

    modules: dict[str, str] = {}
    templates: set[tuple[str, str]] = set()
    entries: list[EntryPoint] = []

    for name, _, args in registrations:
        module_name = _literal_value(args, "p_module_name")

        if name == "ords.define_module":
            base = _literal(args, "p_base_path")

            if module_name and base is not None:
                modules[module_name] = base.value

        elif name == "ords.define_template":
            pattern = _literal(args, "p_pattern")

            if module_name and pattern is not None:
                templates.add((module_name, pattern.value))

    for number, (name, line, args) in enumerate(registrations):
        if name == "ords.define_handler":
            module_name = _literal_value(args, "p_module_name")
            pattern = _literal(args, "p_pattern")

            method = _literal_value(
                args, "p_method", default="GET"
            ).upper()

            if "p_method" in args and _literal(args, "p_method") is None:
                continue

            if (
                module_name not in modules
                or pattern is None
                or (module_name, pattern.value) not in templates
                or method not in {"GET", "POST", "PUT", "DELETE"}
            ):
                continue

            path = _route_path(
                modules[module_name], pattern.value
            )

            # Unique synthetic name, not an Oracle runtime object.
            name_key = f"<ords_{line}_{number}>"

            handler = _embedded_function(
                module,
                name_key,
                _literal(args, "p_source"),
                line,
            )

            entries.append(
                EntryPoint(
                    kind="http_route",
                    framework="ords",
                    handler=handler,
                    file=module.path,
                    line=line,
                    name=f"{method} {path}",
                    method=method,
                    path=path,
                )
            )

        elif name == "dbms_scheduler.create_job":
            job_name = _literal_value(args, "job_name")

            if not job_name:
                job_name = f"Scheduler job at line {line}"

            job_type = _literal_value(args, "job_type").upper()
            action = _literal(args, "job_action")
            key = f"<scheduler_{line}_{number}>"

            if job_type == "STORED_PROCEDURE" and action is not None:
                action_tokens = _tokenize(action.value)
                target, end = _read_name(action_tokens, 0)

                handler = (
                    f"plsql:{target}"
                    if target and end == len(action_tokens)
                    else f"{module.path}::{key}"
                )

            elif job_type == "PLSQL_BLOCK":
                handler = _embedded_function(module, key, action, line)

            else:
                handler = f"{module.path}::{key}"

            entries.append(
                EntryPoint(
                    kind="scheduled_job",
                    framework="dbms_scheduler",
                    handler=handler,
                    file=module.path,
                    line=line,
                    name=job_name,
                )
            )

        elif name == "dbms_job.submit":
            key = f"<dbms_job_{line}_{number}>"

            handler = _embedded_function(
                module, key, _literal(args, "what"), line
            )

            entries.append(
                EntryPoint(
                    kind="scheduled_job",
                    framework="dbms_job",
                    handler=handler,
                    file=module.path,
                    line=line,
                    name=f"DBMS_JOB.SUBMIT at line {line}",
                )
            )

    return entries
