"""
Scala analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is compiled or executed, and no Scala toolchain is needed.

Per file it extracts the package, the imports, every class/object/trait with
its methods, each method's calls and side effects (db, outbound HTTP, email,
payment, queue, file, auth), and the entry points:

- Play: the `conf/routes` table, parsed line by line with its own tiny
  parser (`GET /orders/:id controllers.Orders.show(id: Long)`), including
  `->  /api  api.Routes` includes, `@`-prefixed injected controllers and the
  `+` route modifiers. Play's `:id`, `*file` and `$id<regex>` path syntax is
  rewritten to the `{id}` / `{file...}` form the rest of the pipeline uses.
- Akka HTTP and Apache Pekko HTTP: the directive DSL -- `path(...)`,
  `pathPrefix(...)`, `pathEnd`, `pathSingleSlash`, `concat(...)` and `~`,
  with the `get`/`post`/`put`/`patch`/`delete`/`head`/`options` method
  directives nested inside them. Each route becomes one entry point whose
  handler is a synthetic function holding that route's own body, so two
  routes in the same `Route` value don't inherit each other's effects.
- Auth: Play `Action` builders (`SecuredAction`, `AuthenticatedAction`,
  `UserAwareAction`, ...) become the handler's wrapping middleware, and the
  Akka/Pekko `authenticateBasic`/`authenticateOAuth2`/`authenticate`/
  `authorize` directives wrap the routes they enclose.

Scala is statically typed, so calls are resolved through the types the file
already spells out: a class parameter, a `def` parameter or a typed `val`
gives its calls a receiver type (`repo.create` with `repo: OrderRepository`
is recorded as `OrderRepository.create`), and a call to a type declared in
this file is recorded by its exact key. A call through a receiver whose type
is not visible in the file is recorded but not followed.

Files under `conf/` named `routes` or `*.routes` are the Play route table;
`.scala` files are source. A file the parser cannot read is flagged with
`parse_error` and still contributes whatever it could parse.
"""

from __future__ import annotations

import re

from legacy2mcp.analysis.analyzers.base import FileResult, Mount
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import (
    Class,
    EntryPoint,
    Function,
    Module,
    Param,
    SideEffect,
)
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_scala
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_METHOD_DIRECTIVES = (*HTTP_METHODS, "head", "options")
# Directives that add path segments. `path` matches the whole remaining path,
# `pathPrefix` only its head; both accumulate into the route's path.
_PATH_DIRECTIVES = {
    "path",
    "pathPrefix",
    "pathEnd",
    "pathEndOrSingleSlash",
    "pathSingleSlash",
    "pathSuffix",
    "pathPrefixTest",
    "rawPathPrefix",
    "rawPathPrefixTest",
}
_AUTH_DIRECTIVES = {
    "authenticateBasic",
    "authenticateBasicAsync",
    "authenticateBasicPF",
    "authenticateOAuth2",
    "authenticateOAuth2Async",
    "authenticateOAuth2PF",
    "authenticateOrRejectWithChallenge",
    "authenticate",
    "authorize",
    "authorizeAsync",
    "optionalAuthenticate",
}
# Directives that only pass the request through; their block holds the route.
_PASS_THROUGH = {
    "concat",
    "route",
    "respondWithHeader",
    "respondWithHeaders",
    "respondWithStatus",
    "respondWithDefaultHeaders",
    "withRequestTimeout",
    "withRequestTimeoutResponse",
    "mapRequest",
    "mapRouteResult",
    "mapRouteResultFuture",
    "extractRequestContext",
    "extractRequest",
    "extractUri",
    "extractMethod",
    "extractHost",
    "extractClientIP",
    "logRequest",
    "logRequestResult",
    "logResult",
    "withoutSizeLimit",
    "withSizeLimit",
    "decodeRequest",
    "encodeResponse",
    "entity",
    "parameter",
    "parameters",
    "formField",
    "formFields",
    "headerValue",
    "headerValueByName",
    "headerValuePF",
    "optionalHeaderValueByName",
    "cookie",
    "optionalCookie",
    "onSuccess",
    "onComplete",
    "onFailure",
    "completeOrRecoverWith",
    "handleExceptions",
    "handleRejections",
    "respondWithMediaType",
}
_CAPTURE_MATCHERS = {
    "LongNumber": "Long",
    "IntNumber": "Int",
    "DoubleNumber": "Double",
    "HexIntNumber": "Int",
    "HexLongNumber": "Long",
    "Segment": "String",
    "JavaUUID": "UUID",
    "Neutral": "String",
}
# Play action builders. `Action` is the unauthenticated base; anything else
# here names the check it wraps the action in.
_PLAY_WEB_IMPORTS = ("play.api.mvc", "play.api.routing", "play.api.http", "play.api.ApplicationLoader")
_PLAY_ACTION_BUILDERS = {
    "Action",
    "SecuredAction",
    "AuthenticatedAction",
    "UserAwareAction",
    "UnauthenticatedAction",
    "AuthorizedAction",
}
_PAYMENT_READ = {"retrieve", "list", "search", "all", "get", "find"}
_PAYMENT_PROVIDERS = {
    "com.stripe": "stripe",
    "stripe": "stripe",
    "com.paypal": "paypal",
    "paypal": "paypal",
    "com.braintreegateway": "braintree",
    "braintree": "braintree",
    "com.razorpay": "razorpay",
    "com.adyen": "adyen",
    "com.squareup": "square",
}
_PAYMENT_CLASSES = {
    "Charge",
    "Refund",
    "Customer",
    "PaymentIntent",
    "SetupIntent",
    "Payout",
    "Subscription",
    "Invoice",
    "InvoiceItem",
    "Transfer",
    "PaymentMethod",
    "Coupon",
    "Price",
    "Product",
    "Plan",
    "Dispute",
    "Balance",
    "Token",
    "Mandate",
    "Quote",
    "TaxRate",
    "Account",
    "ApplicationFee",
}
_HTTP_READ_METHODS = {"get", "head", "options"}
_HTTP_WRITE_METHODS = {"post", "put", "patch", "delete"}
_AUTH_WRITE_CALLS = {
    "hashpw",
    "gensalt",
    "hash",
    "checkpw",
    "signIn",
    "signOut",
    "signUp",
    "changePassword",
    "resetPassword",
    "updatePassword",
    "createSession",
    "invalidateSession",
}
_AUTH_READ_CALLS = {
    "verify",
    "decode",
    "verifyJwt",
    "validateToken",
    "isAuthenticated",
    "currentUser",
    "checkCredentials",
    "authenticate",
}
_MAIL_CALLS = {"send", "sendEmail", "sendMail", "sendHtml", "deliver", "sendMessage"}
_MAIL_TYPES = {"MailerClient", "Mailer", "MailService", "AmazonSimpleEmailService", "SES", "SendGrid", "MimeMessage", "Transport"}
_FILE_TYPES = {"Files", "FileOutputStream", "FileWriter", "PrintWriter", "BufferedWriter", "FileChannel", "Paths"}
_FILE_CALLS = {"write", "writeString", "newOutputStream", "delete", "deleteIfExists", "copy", "move", "createFile", "createDirectories"}
_DB_TYPES = {
    "Database",
    "DatabaseDef",
    "Transactor",
    "Session",
    "Connection",
    "JdbcTemplate",
    "JdbcConnection",
    "HikariDataSource",
    "DataSource",
}
_DB_RECEIVER_RE = re.compile(r"^(db|database|databaseRunner|dbio|conn|connection|session|xa|tx|txn|jdbc)$", re.IGNORECASE)
_QUEUE_TYPES = {"KafkaProducer", "KafkaTemplate", "Producer", "KafkaConsumer", "MessageProducer"}
_LIBRARY_TYPES = (
    _DB_TYPES
    | _QUEUE_TYPES
    | _MAIL_TYPES
    | _FILE_TYPES
    | {
        "WSClient",
        "WSRequest",
        "WSRequestHolder",
        "RequestT",
        "SttpBackend",
        "HttpExt",
        "Backend",
        "ActorSystem",
        "ExecutionContext",
        "H2Context",
        "PostgresContext",
        "MySQLContext",
        "SqliteContext",
        "SqlMirrorContext",
    }
)
_INTERPOLATION_RE = re.compile(r"\$\{[^}]*\}|\$\w+")
_PLAY_PARAM_RE = re.compile(r"^[:$](\w+)(?:<[^>]*>)?$")
_TRAILING_WS_RE = re.compile(r"\s+$")

PARSE_ERROR = "tree-sitter reported syntax errors; parsed partially"


def available() -> bool:
    return tree_sitter is not None


# -- small tree helpers -----------------------------------------------------


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _end_line(node) -> int:
    return node.end_point[0] + 1


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children))


def _child_of_type(node, type_name: str):
    for c in node.named_children:
        if c.type == type_name:
            return c
    return None


def _string_value(node) -> str | None:
    """The literal value of a plain string node, or None."""
    if node is None or node.type != "string":
        return None
    out: list[str] = []
    for c in node.named_children:
        if c.type in ("string_content", "escape_sequence"):
            out.append(_text(c))
    if not out:  # `""`, or a triple-quoted `"""..."""` with no escapes
        raw = _text(node)
        if len(raw) >= 6 and raw.startswith('"""') and raw.endswith('"""'):
            return raw[3:-3]
        return raw[1:-1] if len(raw) >= 2 else ""
    return "".join(out)


def _interpolated_sql(node) -> str | None:
    """The text of `sql"..."` / `SQL"..."` / `sqlu"..."` with each `$x` and
    `${...}` replaced by `?`, so `sql_effect` can read the verb and table."""
    if node is None or node.type != "interpolated_string_expression":
        return None
    raw = _text(node)
    quote = raw.find('"')
    if quote < 0 or not raw.rstrip().endswith('"'):
        return None
    inner = raw[quote + 1 : raw.rstrip().rfind('"')]
    return _INTERPOLATION_RE.sub("?", inner).strip()


def _interpolator(node) -> str:
    if node is None or node.type != "interpolated_string_expression":
        return ""
    head = node.child_by_field_name("interpolator")
    return _text(head) if head is not None else _text(node).split('"', 1)[0]


def _dotted(node) -> str:
    """`a.b.c` rendering of a callee / field chain, without argument text."""
    if node is None:
        return ""
    t = node.type
    if t in ("identifier", "type_identifier", "operator_identifier", "this", "super", "wildcard"):
        return _text(node)
    if t == "field_expression":
        base = _dotted(node.child_by_field_name("value"))
        field = node.child_by_field_name("field")
        name = _text(field)
        return f"{base}.{name}" if base else name
    if t == "call_expression":
        return _dotted(node.child_by_field_name("function"))
    if t == "generic_function":
        return _dotted(node.named_children[0]) if node.named_children else ""
    if t == "instance_expression":
        return _dotted(_child_of_type(node, "generic_type") or _child_of_type(node, "type_identifier"))
    if t == "parenthesized_expression":
        return _dotted(node.named_children[0]) if node.named_children else ""
    return ""


def _split_callee(call) -> tuple[str, str, object]:
    """(receiver text, method name, receiver node) for a call expression.

    `repo.create(x)` -> ("repo", "create", <identifier repo>);
    `ws.url(u).post(b)` -> ("ws.url", "post", <call ws.url(u)>);
    `create(x)` -> ("", "create", None)."""
    fn = call.child_by_field_name("function")
    if fn is None:
        return "", "", None
    if fn.type == "generic_function" and fn.named_children:
        fn = fn.named_children[0]
    if fn.type == "field_expression":
        value = fn.child_by_field_name("value")
        return _dotted(value), _text(fn.child_by_field_name("field")), value
    return "", _dotted(fn), None


def _args(call) -> list:
    """The arguments of a call. Scala writes `f(a) { b }` as a call whose
    function is the `f(a)` call itself, so the argument list can sit one
    level down."""
    fn = call.child_by_field_name("function")
    if fn is not None and fn.type in ("call_expression", "generic_function"):
        inner = fn.child_by_field_name("arguments")
        if inner is not None:
            return list(inner.named_children)
    arguments = call.child_by_field_name("arguments")
    return list(arguments.named_children) if arguments is not None else []


def _arg_value(node):
    """The expression of an argument, unwrapping `name = value` and `name -> value`."""
    if node is None:
        return None
    if node.type == "assignment_expression":
        return node.child_by_field_name("right")
    if node.type == "infix_expression":
        return node.child_by_field_name("right")
    return node


def _arg_name(node) -> str | None:
    """`file: Asset` -> "file"; `path = "/x"` -> "path"; else None."""
    if node is None:
        return None
    if node.type == "assignment_expression":
        return _text(node.child_by_field_name("left"))
    if node.type == "named_argument":
        name = node.child_by_field_name("name")
        return _text(name) if name is not None else None
    return None


def _first_literal_string(args: list) -> str | None:
    for arg in args:
        value = _arg_value(arg)
        found = _string_value(value)
        if found is not None:
            return found
    return None


def _url_in(node) -> str | None:
    """The first URL-shaped literal under `node` (a `uri"..."` interpolation,
    a `url("...")` argument, or any string starting with a scheme)."""
    if node is None:
        return None
    for n in _walk(node):
        if n.type == "interpolated_string_expression":
            text = _interpolated_sql(n)
            if text and ("://" in text or text.startswith("/")):
                return text
        elif n.type == "string":
            text = _string_value(n)
            if text and ("://" in text or text.startswith("/")):
                return text
    return None


def _base_type(type_text: str) -> str:
    """`slick.jdbc.PostgresProfile#Database` / `KafkaProducer[String, String]`
    -> the simple type name."""
    text = type_text.strip()
    for sep in ("[", "(", "{"):
        head, found, _ = text.partition(sep)
        if found:
            text = head
            break
    text = text.rpartition("#")[2].rpartition(".")[2]
    return text.strip()


def _type_text(node) -> str:
    return _text(node).strip() if node is not None else ""


def _parse_error_message(root) -> str | None:
    """`PARSE_ERROR` plus the first few lines the parser choked on."""
    if root is None or not root.has_error:
        return None
    lines = sorted({_line(n) for n in _walk(root) if n.type == "ERROR" or n.is_missing})
    if not lines:
        return PARSE_ERROR
    shown = ", ".join(str(n) for n in lines[:5])
    more = "" if len(lines) <= 5 else f" and {len(lines) - 5} more"
    return f"{PARSE_ERROR} (lines {shown}{more})"


# -- Play route table -------------------------------------------------------

_ROUTE_LINE_RE = re.compile(
    r"^\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|TRACE|CONNECT)\s+(\S+)\s+(\S.*?)\s*$",
    re.IGNORECASE,
)
_INCLUDE_LINE_RE = re.compile(r"^\s*->\s+(\S+)\s+(\S+)\s*$")
# Scala identifiers may be non-ASCII and may contain `$` (Play's own route
# tests use `πø7ß.ôü65t`), so a handler is not restricted to ASCII.
_HANDLER_RE = re.compile(r"^@?([^\W\d][\w$.]*)\.([^\W\d][\w$]*)(?:\((.*)\))?$", re.DOTALL)
_COMMENT_RE = re.compile(r"^\s*[#!]")


def routes_module_name(rel: str) -> str:
    return rel[: -len(".routes")] if rel.endswith(".routes") else rel


def play_path(raw: str) -> str:
    """Play's path syntax in the `{x}` form the rest of the pipeline uses:
    `:id` -> `{id}`, `$id<[0-9]+>` -> `{id}`, `*file` -> `{file...}`."""
    segments: list[str] = []
    for segment in raw.split("/"):
        if not segment:
            continue
        match = _PLAY_PARAM_RE.match(segment)
        if match:
            segments.append("{%s}" % match.group(1))
        elif segment.startswith("*"):
            name = segment[1:].split("<", 1)[0]
            if name:
                segments.append("{%s...}" % name)
        else:
            segments.append(segment)
    return "/" + "/".join(segments) if segments else "/"


def _split_args(text: str) -> list[str]:
    """Split a handler's argument list on top-level commas."""
    out: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    for char in text:
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
            current.append(char)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            out.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        out.append(tail)
    return out


def _handler_params(args_text: str | None) -> list[Param]:
    """`(id: Long, page: Int)` -> path/handler params; `(path = "/public")`
    is a default the route supplies, so it is not a caller input."""
    if not args_text or not args_text.strip():
        return []
    params: list[Param] = []
    for piece in _split_args(args_text):
        if not piece:
            continue
        if "=" in piece:
            continue  # `path = "/public"`: the route supplies it, the caller does not
        if ":" in piece:
            name, _, type_text = piece.partition(":")
            name = name.strip()
            if name:
                params.append(Param(name=name, type=type_text.strip() or None, required=True))
            continue
        params.append(Param(name=piece, required=True))
    return params


def _path_params(path: str) -> list[Param]:
    return [
        Param(name=name, required=True, location="path")
        for name in re.findall(r"\{(\w+)", path)
    ]


def parse_play_routes(rel: str, text: str) -> tuple[list[EntryPoint], list[Mount], list[int]]:
    """(entry points, includes, unparsed line numbers) for one route table."""
    entries: list[EntryPoint] = []
    mounts: list[Mount] = []
    bad: list[int] = []
    directory = rel.rpartition("/")[0]
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or _COMMENT_RE.match(line) or line.startswith("+"):
            continue
        include = _INCLUDE_LINE_RE.match(line)
        if include:
            prefix, target = include.group(1), include.group(2)
            router = target.split(".")[0]
            mounts.append(
                Mount(
                    framework="play",
                    prefix=play_path(prefix),
                    target=f"{directory}/{router}" if directory else router,
                    file=rel,
                    line=number,
                )
            )
            continue
        route = _ROUTE_LINE_RE.match(line)
        if route is None:
            bad.append(number)
            continue
        verb, raw_path, handler_text = route.group(1).upper(), route.group(2), route.group(3)
        handler = _HANDLER_RE.match(handler_text.strip())
        if handler is None:
            bad.append(number)
            continue
        controller, action, args_text = handler.group(1), handler.group(2), handler.group(3)
        path = play_path(raw_path)
        path_params = _path_params(path)
        declared = {p.name: p for p in _handler_params(args_text)}
        params = [
            Param(name=p.name, type=(declared[p.name].type if p.name in declared else None),
                  required=True, location="path")
            for p in path_params
        ] + [p for p in _handler_params(args_text) if p.name not in {q.name for q in path_params}]
        entries.append(
            EntryPoint(
                kind="http_route",
                framework="play",
                handler=f"{controller}.{action}",
                file=rel,
                line=number,
                name=f"{verb} {path}",
                method=verb,
                path=path,
                params=params,
            )
        )
    return entries, mounts, bad


def _analyze_play_routes(source: SourceFile, text: str) -> FileResult:
    module = Module(
        path=source.rel,
        language="play_routes",
        name=routes_module_name(source.rel),
        lines=len(text.splitlines()),
    )
    entries, mounts, bad = parse_play_routes(source.rel, text)
    if bad:
        shown = ", ".join(str(n) for n in bad[:5])
        more = "" if len(bad) <= 5 else f" and {len(bad) - 5} more"
        module.parse_error = (
            f"{len(bad)} line(s) in the route table could not be parsed "
            f"(lines {shown}{more}); they are not reported as entry points"
        )
    result = FileResult(module=module, entry_points=entries, mounts=mounts)
    result.frameworks.add("play")
    return result


# -- side-effect classification --------------------------------------------


def _payment_provider(state, receiver_type: str, receiver: str) -> str | None:
    for name in (receiver_type, _base_type(receiver), receiver.split(".")[0]):
        if name and name in state.payment_imports:
            return state.payment_imports[name]
    return None


def _slick_table(state, receiver: str) -> str | None:
    """The table a Slick query chain runs on: the first identifier of the
    receiver, when this file declares it as a `TableQuery`."""
    head = receiver.split(".")[0].strip()
    return state.table_vals.get(head)


def _classify_slick_argument(state: _FileState, node, line: int) -> SideEffect | None:
    """The DB effect of a Slick, Quill or plain-SQL expression passed to
    `db.run(...)`: the terminal of the query decides read vs write."""
    if node is None:
        return None
    for n in _walk(node):
        kind = n.type
        if kind == "interpolated_string_expression":
            interpolator = _interpolator(n).lower()
            if interpolator in ("sql", "sqlu", "sqlquery"):
                sql = _interpolated_sql(n)
                found = sql_effect(sql) if sql else None
                if found is not None:
                    op, detail, verb = found
                    if interpolator == "sqlu" and op == "read":
                        op = "write"  # `sqlu` is Slick's update interpolator
                    return SideEffect(kind="db", op=op, call=sql or "", line=line, detail=detail, verb=verb)
        elif kind == "field_expression":
            field = _text(n.child_by_field_name("field"))
            receiver = _dotted(n.child_by_field_name("value"))
            table = _slick_table(state, receiver)
            if table and field == "result":
                return SideEffect(kind="db", op="read", call=f"{receiver}.result", line=line,
                                  detail=table, verb="select")
            if table and field in ("delete", "deleteAll"):
                return SideEffect(kind="db", op="write", call=f"{receiver}.{field}", line=line,
                                  detail=table, verb="delete")
        elif kind == "call_expression":
            receiver, name, _ = _split_callee(n)
            if name == "quote":
                return _quill_effect(n, f"{receiver}.run" if receiver else "run", line)
            table = _slick_table(state, receiver)
            if table and name in ("update", "delete", "deleteAll", "insert", "insertOrUpdate",
                                  "insertOrUpdateAll", "insertAll"):
                return SideEffect(kind="db", op="write", call=f"{receiver}.{name}", line=line,
                                  detail=table, verb=name)
        elif kind == "infix_expression":
            operator = _text(n.child_by_field_name("operator"))
            left = _dotted(n.child_by_field_name("left"))
            table = _slick_table(state, left)
            if table and operator in ("+=", "++=", "-="):
                return SideEffect(kind="db", op="write", call=f"{left} {operator}", line=line,
                                  detail=table, verb="insert")
    return None


_SQL_TERMINALS = {
    "as",
    "asList",
    "asMap",
    "asOpt",
    "asTry",
    "execute",
    "executeInsert",
    "executeQuery",
    "executeUpdate",
    "list",
    "option",
    "single",
    "to",
    "transact",
    "unique",
}
_SQL_WRITE_TERMINALS = {"executeInsert", "executeUpdate", "execute", "addBatch"}


def _sql_in_receiver(call) -> str | None:
    """The SQL a terminal call runs: `SQL"..."` in the receiver chain, or a
    plain `SQL("...")` / `sql("...")` call there."""
    fn = call.child_by_field_name("function")
    if fn is None or fn.type != "field_expression":
        return None
    for node in _walk(fn.child_by_field_name("value")):
        if node.type == "interpolated_string_expression":
            text = _interpolated_sql(node)
            if text and sql_effect(text) is not None:
                return text
        if node.type == "call_expression":
            callee, name, _ = _split_callee(node)
            if name in ("SQL", "sql") and not callee:
                literal = _first_literal_string(_args(node))
                if literal and sql_effect(literal) is not None:
                    return literal
    return None


def _classify(state, call, receiver: str, name: str, receiver_type: str, line: int) -> SideEffect | None:
    """One side effect for one call, or None."""
    args = _args(call)
    first = _arg_value(args[0]) if args else None
    display = f"{receiver}.{name}" if receiver else name

    # Anorm / Doobie / Slick plain SQL: the literal sits in the receiver
    # chain (`SQL"select ...".as(...)`), so only the terminal call is tagged.
    if name in _SQL_TERMINALS:
        sql = _sql_in_receiver(call)
        if sql:
            found = sql_effect(sql)
            if found is not None:
                op, detail, verb = found
                if name in _SQL_WRITE_TERMINALS and op == "read":
                    op = "write"  # `execute("update ...")` is a write whatever the string says
                return SideEffect(kind="db", op=op, call=display, line=line, detail=detail, verb=verb)

    # SQL literals: Anorm `SQL"..."`, Doobie `sql"..."`, Slick `sqlu"..."`.
    for node in [first, *args]:
        if node is not None and node.type == "interpolated_string_expression":
            interpolator = _interpolator(node).lower()
            if interpolator in ("sql", "sqlu", "sqlquery"):
                sql = _interpolated_sql(node)
                found = sql_effect(sql) if sql else None
                if found is not None:
                    op, detail, verb = found
                    if interpolator == "sqlu" and op == "read":
                        op = "write"
                    return SideEffect(kind="db", op=op, call=display, line=line, detail=detail, verb=verb)

    # JDBC: stmt.executeUpdate("insert ...")
    if name in ("executeUpdate", "execute", "executeQuery", "addBatch", "prepareStatement", "prepareCall"):
        literal = _first_literal_string(args)
        found = sql_effect(literal) if literal else None
        if found is not None:
            op, detail, verb = found
            return SideEffect(kind="db", op=op, call=display, line=line, detail=detail, verb=verb)

    # Slick terminal calls outside `db.run`: `orders.filter(...).delete`
    table = _slick_table(state, receiver)
    if table:
        if name in ("update", "delete", "deleteAll", "insert", "insertOrUpdate"):
            return SideEffect(kind="db", op="write", call=display, line=line, detail=table, verb=name)
        if name == "result":
            return SideEffect(kind="db", op="read", call=display, line=line, detail=table, verb="select")

    # Quill: ctx.run(quote(query[Order].filter(...)))
    if name == "run" and (receiver_type in ("H2Context", "PostgresContext", "MySQLContext", "SqlMirrorContext")
                          or receiver.lower() in ("ctx", "context", "db", "database", "quill")):
        if first is not None and "quote" in _text(first):
            return _quill_effect(first, display, line)

    # Kafka
    if name == "send" and (
        receiver_type in _QUEUE_TYPES
        or any("ProducerRecord" in _text(a) for a in args)
        or receiver.lower() in ("producer", "kafkaproducer", "template", "kafkaTemplate")
    ):
        topic = _first_literal_string(args)
        if topic is None:
            for arg in args:
                record = _child_of_type(arg, "instance_expression") or arg
                if "ProducerRecord" in _text(record):
                    inner = _child_of_type(record, "arguments")
                    if inner is not None:
                        topic = _first_literal_string(list(inner.named_children))
                        break
        return SideEffect(kind="queue", op="write", call=display, line=line, detail=topic or "", verb="send")

    # Payment providers (Stripe and friends), matched on the imported class
    provider = _payment_provider(state, receiver_type, receiver)
    if provider and name not in ("apiKey",):
        op = "read" if name in _PAYMENT_READ else "write"
        return SideEffect(kind="payment", op=op, call=display, line=line, detail=provider, verb=name)

    # Email
    if name in _MAIL_CALLS and (
        receiver_type in _MAIL_TYPES
        or any("Email(" in _text(a) or "MimeMessage" in _text(a) for a in args)
        or receiver.lower() in ("mailer", "mailerclient", "mailservice", "transport", "emailservice")
    ):
        return SideEffect(kind="email", op="write", call=display, line=line, detail="", verb=name)

    # Outbound HTTP: Play WS, sttp, Akka/Pekko client, plain Java client
    if receiver_type in ("WSClient", "WSRequest", "WSRequestHolder") or receiver.endswith(".url"):
        if name in _HTTP_READ_METHODS or name in _HTTP_WRITE_METHODS:
            url = _url_in(call) or ""
            op = "read" if name in _HTTP_READ_METHODS else "write"
            return SideEffect(kind="http_out", op=op, call=display, line=line, detail=url, verb=name)
    if name == "singleRequest" or (name in ("send", "run") and receiver_type in ("HttpExt", "Backend", "SttpBackend")):
        url, verb = _akka_request(args)
        return SideEffect(kind="http_out", op=verb, call=display, line=line, detail=url, verb=name)
    if receiver_type in ("RequestT", "SttpRequest") and name in ("get", "post", "put", "patch", "delete", "head"):
        url = _url_in(call) or ""
        op = "read" if name in _HTTP_READ_METHODS else "write"
        return SideEffect(kind="http_out", op=op, call=display, line=line, detail=url, verb=name)

    # Files
    if receiver_type in _FILE_TYPES or receiver.split(".")[0] in _FILE_TYPES:
        if name in _FILE_CALLS:
            target = _first_literal_string(args) or ""
            op = "read" if name in ("readAllBytes", "readString", "newInputStream") else "write"
            return SideEffect(kind="file", op=op, call=display, line=line, detail=target, verb=name)

    # Auth
    if name in _AUTH_WRITE_CALLS and (
        receiver_type in ("BCrypt", "PasswordHasher", "Crypto", "JWT", "JWTCodec", "AuthService")
        or receiver.split(".")[0] in ("BCrypt", "Crypto", "JWT", "PasswordHasher")
    ):
        return SideEffect(kind="auth", op="write", call=display, line=line, detail="", verb=name)
    if name in _AUTH_READ_CALLS and (
        receiver_type in ("JWT", "JWTCodec", "JWK", "JwtVerifier", "JWTVerifier", "AuthService")
        or receiver.split(".")[0] in ("JWT", "JwtVerifier", "JWTCodec")
    ):
        return SideEffect(kind="auth", op="read", call=display, line=line, detail="", verb=name)
    return None


def _quill_effect(quote_node, display: str, line: int) -> SideEffect:
    """Quill's `ctx.run(quote(query[Order].filter(...)))`: a read unless the
    quoted query ends in insert/update/delete."""
    table = ""
    for n in _walk(quote_node):
        if n.type == "type_arguments":
            first = n.named_children[0] if n.named_children else None
            table = _base_type(_text(first))
            break
    text = _text(quote_node)
    for verb in ("insert", "update", "delete"):
        if re.search(rf"\.{verb}\b", text):
            return SideEffect(kind="db", op="write", call=display, line=line, detail=table, verb=verb)
    return SideEffect(kind="db", op="read", call=display, line=line, detail=table, verb="select")


def _akka_request(args: list) -> tuple[str, str]:
    """(url, op) for `Http().singleRequest(HttpRequest(uri = ..., method = ...))`."""
    url = ""
    op = "unknown"
    for arg in args:
        text = _text(arg)
        found = _url_in(arg)
        if found:
            url = found
        for method in ("POST", "PUT", "PATCH", "DELETE", "GET", "HEAD"):
            if f"HttpMethods.{method}" in text:
                op = "read" if method in ("GET", "HEAD") else "write"
                break
    return url, op


# -- per-file state ---------------------------------------------------------


class _FileState:
    """What the file tells us about itself: its package, imports, declared
    types and the `TableQuery` values Slick queries run on."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.package = ""
        self.imports: dict[str, str] = {}
        self.payment_imports: dict[str, str] = {}
        self.types: dict[str, str] = {}  # simple name -> qualname as declared
        self.methods: set[str] = set()  # every declared method qualname
        self.table_vals: dict[str, str] = {}  # `val orders` -> "orders"
        self.table_names: dict[str, str] = {}  # Table class -> its table name
        self.class_vars: dict[str, str] = {}  # class parameter / val -> its type
        self.framework = "akka-http"

    def qualify(self, receiver_type: str, name: str) -> str:
        """The name to record for a call on a receiver of a known type.

        A type this file declares resolves by its exact key; a type the file
        imports by name resolves through that import; anything else (a
        wildcard import, a type from the same package) is recorded as
        `<Type>.<method>` and matched by `Resolver.scala_by_type`, which only
        answers when exactly one Scala type in the repo declares it."""
        qualname = self.types.get(receiver_type)
        if qualname is not None and f"{qualname}.{name}" in self.methods:
            return f"{self.rel}::{qualname}.{name}"
        target = self.imports.get(receiver_type)
        if target:
            return f"{target}.{name}"
        return f"{receiver_type}.{name}"


def _collect_imports(root, state: _FileState) -> None:
    """`import a.b.C`, `import a.b.{C, D => E}` -> alias -> full path.

    A wildcard (`import a.b._`) binds no single name, so it is not recorded:
    the analyzer resolves a type from the annotation that spells it, not from
    a guess about what a package exports."""
    for node in _walk(root):
        if node.type != "import_declaration":
            continue
        base = ".".join(
            _text(child)
            for child in node.named_children
            if child.type in ("identifier", "operator_identifier", "type_identifier")
        )
        selectors = None
        wildcard = False
        for child in node.named_children:
            if child.type == "namespace_selectors":
                selectors = child
            elif child.type == "namespace_wildcard":
                wildcard = True
        if selectors is None:
            if not base or wildcard:
                continue
            simple = base.rsplit(".", 1)[-1]
            state.imports[simple] = base
            _note_payment_import(state, simple, base)
            continue
        for selector in selectors.named_children:
            if selector.type == "arrow_renamed_identifier":
                names = [_text(c) for c in selector.named_children if c.type == "identifier"]
                if len(names) < 2:
                    continue
                target, alias = names[0], names[1]
            elif selector.type == "identifier":
                target = alias = _text(selector)
            else:
                continue
            full = f"{base}.{target}" if base else target
            state.imports[alias] = full
            _note_payment_import(state, alias, full)


def _note_payment_import(state: _FileState, alias: str, full: str) -> None:
    for prefix, provider in _PAYMENT_PROVIDERS.items():
        if full == prefix or full.startswith(prefix + "."):
            if _base_type(alias) in _PAYMENT_CLASSES or alias in _PAYMENT_CLASSES:
                state.payment_imports[alias] = provider
            return


def _package_name(root) -> str:
    for node in root.named_children:
        if node.type == "package_clause":
            ident = _child_of_type(node, "package_identifier")
            if ident is not None:
                return _text(ident)
            parts = [c for c in node.named_children if c.type == "identifier"]
            if parts:
                return ".".join(_text(c) for c in parts)
    return ""


def _is_table_class(node) -> bool:
    """`class Orders(tag: Tag) extends Table[Order](tag, "orders")`."""
    return any(base.split("[")[0].split(".")[-1] in ("Table", "TableQuery") for base in _bases(node))


def _table_name_for_class(class_node) -> str | None:
    """`class Orders(tag: Tag) extends Table[Order](tag, "orders")` -> "orders"."""
    for n in _walk(class_node):
        if n.type == "arguments":
            literal = _first_literal_string(list(n.named_children))
            if literal:
                return literal
    return None


def _owns_route_body(node) -> bool:
    """A call whose block holds a *different* route (or none): the path,
    method and auth directives, plus `concat`/`route`. A pass-through
    wrapper's block still belongs to the route being scanned."""
    if node.type != "call_expression":
        return False
    receiver, name, _ = _split_callee(node)
    if receiver:
        return False
    if name in _PATH_DIRECTIVES or name in _AUTH_DIRECTIVES or name in ("concat", "route"):
        return True
    return name in _METHOD_DIRECTIVES and _block_argument(node) is not None


def _is_route_call(node) -> bool:
    """A call that starts or continues a route: `path(...)`, `get { }`,
    `concat(...)`, an auth directive, or a pass-through wrapper."""
    if node.type != "call_expression":
        return False
    receiver, name, _ = _split_callee(node)
    if receiver:
        return False
    if name in _PATH_DIRECTIVES or name in _AUTH_DIRECTIVES or name in _PASS_THROUGH:
        return True
    if name in _METHOD_DIRECTIVES:
        return _block_argument(node) is not None
    return False


def _block_argument(call):
    """The trailing `{ ... }` (or lambda) argument of a directive call."""
    for child in call.named_children:
        if child.type in ("block", "indented_block"):
            return child
    arguments = call.child_by_field_name("arguments")
    if arguments is not None:
        for arg in reversed(list(arguments.named_children)):
            if arg.type in ("lambda_expression", "block"):
                return arg
    return None


def _lambda_body(block):
    """The expression a `{ x => ... }` block evaluates; the block itself when
    it has no lambda."""
    if block is None:
        return None
    inner = [c for c in block.named_children]
    if len(inner) == 1 and inner[0].type == "lambda_expression":
        body = inner[0].child_by_field_name("body")
        return body if body is not None else block
    return block


def _lambda_names(block) -> list[str]:
    """The names a `{ id => ... }` / `{ (a, b) => ... }` block binds."""
    if block is None:
        return []
    lambda_node = None
    for child in block.named_children:
        if child.type == "lambda_expression":
            lambda_node = child
            break
    if lambda_node is None and block.type == "lambda_expression":
        lambda_node = block
    if lambda_node is None:
        return []
    names: list[str] = []
    for child in lambda_node.children:
        if child.type == "=>":
            break
        if child.type == "identifier":
            names.append(_text(child))
        elif child.type in ("bindings", "tuple", "tuple_pattern", "parenthesized_expression",
                            "case_class_pattern"):
            names.extend(_text(n) for n in _walk(child) if n.type == "identifier")
    return names


# -- body scanning: calls, effects, inputs ---------------------------------


class _Body:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: list[Param] = []

    def add_call(self, name: str, line: int) -> None:
        if not name:
            return
        if name not in self.sites:
            self.sites[name] = line
            self.calls.append(name)

    def add_param(self, param: Param) -> None:
        for index, existing in enumerate(self.params):
            if existing.name != param.name:
                continue
            if existing.type in ("JSON", "json") and param.type not in (None, "JSON", "json"):
                self.params[index] = param  # a typed body read beats `parse.json`
            return
        self.params.append(param)


def _record_call(state: _FileState, var_types: dict[str, str], owner: str, receiver: str, name: str) -> str:
    if not receiver:
        if owner and f"{owner}.{name}" in state.methods:
            return f"{state.rel}::{owner}.{name}"
        if name in state.methods:
            return f"{state.rel}::{name}"
        return state.imports.get(name, name)
    if "." in receiver:
        return f"{receiver}.{name}"
    receiver_type = _base_type(var_types.get(receiver, ""))
    if receiver_type:
        if receiver_type in _LIBRARY_TYPES:
            return f"{receiver}.{name}"  # `db.run`, `producer.send`: no repo type to resolve
        return state.qualify(receiver_type, name)
    if receiver in state.types:
        return f"{state.rel}::{state.types[receiver]}.{name}"
    target = state.imports.get(receiver)
    if target:
        return f"{target}.{name}"
    return f"{receiver}.{name}"


def _play_inputs(receiver: str, name: str, args: list, body: _Body) -> None:
    """`request.getQueryString("page")`, `request.body.as[X]`, headers, cookies."""
    literal = _first_literal_string(args)
    if not literal:
        return
    if name == "getQueryString":
        body.add_param(Param(name=literal, required=False, location="query"))
    elif receiver.endswith("headers") and name in ("get", "apply"):
        body.add_param(Param(name=literal, required=False, location="header"))
    elif receiver.endswith("cookies") and name in ("get", "apply"):
        body.add_param(Param(name=literal, required=False, location="cookie"))


def _directive_inputs(name: str, args: list, body: _Body) -> None:
    """Akka/Pekko directive inputs: `parameter("x")`, `entity(as[X])`, ..."""
    if name in ("parameter", "parameters", "formField", "formFields"):
        location = "form" if name.startswith("form") else "query"
        for arg in args:
            literal = _string_value(_arg_value(arg))
            if literal:
                body.add_param(Param(name=literal, required=True, location=location))
    elif name in ("headerValueByName", "optionalHeaderValueByName", "headerValue"):
        for arg in args:
            literal = _string_value(_arg_value(arg))
            if literal:
                body.add_param(Param(name=literal, required=not name.startswith("optional"), location="header"))
    elif name in ("cookie", "optionalCookie"):
        for arg in args:
            literal = _string_value(_arg_value(arg))
            if literal:
                body.add_param(Param(name=literal, required=not name.startswith("optional"), location="cookie"))
    elif name == "entity":
        type_name = ""
        for arg in args:
            for n in _walk(arg):
                if n.type == "type_arguments" and n.named_children:
                    type_name = _base_type(_text(n.named_children[0]))
                    break
        body.add_param(Param(name="body", type=type_name or None, required=True, location="body"))


def scan_body(node, state: _FileState, var_types: dict[str, str], owner: str, *, skip_routes: bool = True) -> _Body:
    """Every call, side effect and request input under `node`."""
    body = _Body()
    if node is None:
        return body
    stack = [(node, True)]
    while stack:
        current, effects_on = stack.pop()
        if skip_routes and _owns_route_body(current):
            continue
        kind = current.type
        if kind == "val_definition":
            pattern = current.child_by_field_name("pattern")
            declared = current.child_by_field_name("type")
            if pattern is not None and pattern.type == "identifier" and declared is not None:
                var_types[_text(pattern)] = _text(declared)
        elif kind == "call_expression":
            receiver, name, _ = _split_callee(current)
            line = _line(current)
            body.add_call(_record_call(state, var_types, owner, receiver, name), line)
            args = _args(current)
            _directive_inputs(name, args, body)
            _play_inputs(receiver, name, args, body)
            receiver_type = _base_type(var_types.get(receiver.split(".")[0], "")) if receiver else ""
            if effects_on:
                if name in ("run", "transactionally") and (
                    receiver_type in _DB_TYPES or _DB_RECEIVER_RE.match(receiver or "")
                ):
                    effect = _classify_slick_argument(state, _arg_value(args[0]) if args else None, line)
                    if effect is not None:
                        effect.call = f"{receiver}.{name}({effect.call})" if effect.call else f"{receiver}.{name}"
                        body.effects.append(effect)
                        effects_on = False
                else:
                    effect = _classify(state, current, receiver, name, receiver_type, line)
                    if effect is not None:
                        body.effects.append(effect)
        elif kind == "generic_function":
            function = current.named_children[0] if current.named_children else None
            receiver = _dotted(function)
            if receiver.endswith("body.as"):
                types = _child_of_type(current, "type_arguments")
                first = types.named_children[0] if types is not None and types.named_children else None
                body.add_param(Param(name="body", type=_base_type(_text(first)) or None,
                                     required=True, location="body"))
        elif kind == "field_expression":
            field = _text(current.child_by_field_name("field"))
            if field == "json" and _dotted(current) == "parse.json":
                body.add_param(Param(name="body", type="JSON", required=True, location="body"))
            if effects_on and field == "result":
                receiver = _dotted(current.child_by_field_name("value"))
                table = _slick_table(state, receiver)
                if table:
                    body.effects.append(
                        SideEffect(kind="db", op="read", call=receiver, line=_line(current), detail=table, verb="select")
                    )
        elif kind == "infix_expression":
            operator = _text(current.child_by_field_name("operator"))
            left = _dotted(current.child_by_field_name("left"))
            if effects_on and operator in ("+=", "++="):
                table = _slick_table(state, left)
                if table:
                    body.effects.append(
                        SideEffect(kind="db", op="write", call=f"{left} {operator}", line=_line(current),
                                   detail=table, verb="insert")
                    )
        for child in reversed(current.named_children):
            stack.append((child, effects_on))
    return body


# -- Akka / Pekko path composition -----------------------------------------


def _path_parts(arg) -> list:
    """Flatten `"orders" / LongNumber / "x"` into its parts."""
    if arg is None:
        return []
    if arg.type == "infix_expression" and _text(arg.child_by_field_name("operator")) == "/":
        return _path_parts(arg.child_by_field_name("left")) + _path_parts(arg.child_by_field_name("right"))
    return [arg]


def _path_segments(arg) -> tuple[list[str], list[str]]:
    """(segments, capture types). A capture is the empty string in segments."""
    segments: list[str] = []
    captures: list[str] = []
    for part in _path_parts(arg):
        if part.type == "string":
            literal = (_string_value(part) or "").strip("/")
            if literal:
                segments.append(literal)
        elif part.type in ("type_identifier", "identifier"):
            name = _text(part)
            if name in _CAPTURE_MATCHERS:
                segments.append("")
                captures.append(_CAPTURE_MATCHERS[name])
        elif part.type == "field_expression" and _text(part.child_by_field_name("field")) == "r":
            segments.append("")
            captures.append("String")
        elif part.type == "call_expression":
            receiver, name, _ = _split_callee(part)
            base = receiver or name
            if base in _CAPTURE_MATCHERS or base.split(".")[-1] in _CAPTURE_MATCHERS:
                segments.append("")
                captures.append(_CAPTURE_MATCHERS.get(base.split(".")[-1], "String"))
            elif name == "r":
                segments.append("")
                captures.append("String")
    return segments, captures


def _join_path(prefix: str, segments: list[str], names: list[str]) -> str:
    parts = [p for p in prefix.split("/") if p]
    pending = list(names)
    for segment in segments:
        if segment == "":
            name = pending.pop(0) if pending else f"id{len(parts)}"
            parts.append("{%s}" % name)
        else:
            parts.append(segment)
    return "/" + "/".join(parts)


# -- Akka / Pekko route DSL -------------------------------------------------


def _conjunction(node) -> list | None:
    """The directives joined by `&` in `(get & path(Segment))`, in order."""
    if node is None:
        return None
    if node.type == "parenthesized_expression":
        inner = [c for c in node.named_children if c.type != "comment"]
        return _conjunction(inner[0]) if len(inner) == 1 else None
    if node.type == "infix_expression" and _text(node.child_by_field_name("operator")) == "&":
        left = _conjunction(node.child_by_field_name("left")) or [node.child_by_field_name("left")]
        right = _conjunction(node.child_by_field_name("right")) or [node.child_by_field_name("right")]
        return [n for n in left + right if n is not None]
    if node.type in ("identifier", "call_expression"):
        return [node]
    return None


class _RouteState:
    """What the directives applied so far say about the route being built."""

    def __init__(self, path: str, method: str | None, middleware: list[str], params: list[Param]) -> None:
        self.path = path
        self.method = method
        self.middleware = list(middleware)
        self.params = list(params)


def _has_method_directive(node) -> bool:
    """Whether a route body names an HTTP method somewhere inside it,
    whether on its own (`get { }`) or in a conjunction (`(get & path(x))`)."""
    for n in _walk(node):
        if n.type != "call_expression" or _block_argument(n) is None:
            continue
        operands = _conjunction(n.child_by_field_name("function"))
        if operands:
            if any(_directive_name(o)[1] in _METHOD_DIRECTIVES for o in operands):
                return True
            continue
        receiver, name, _ = _split_callee(n)
        if not receiver and name in _METHOD_DIRECTIVES:
            return True
    return False


def _directive_name(node) -> tuple[str, str]:
    """(receiver, name) for a directive written as a call or a bare reference."""
    if node is None:
        return "", ""
    if node.type == "call_expression":
        receiver, name, _ = _split_callee(node)
        return receiver, name
    if node.type == "identifier":
        return "", _text(node)
    return "", ""


class _RouteWalker:
    """Turns the directive DSL into one entry point per (method, path)."""

    def __init__(self, state: _FileState, var_types: dict[str, str]) -> None:
        self.state = state
        self.var_types = var_types
        self.entries: list[EntryPoint] = []
        self.functions: list[Function] = []
        self.counts: dict[str, int] = {}

    def run(self, root, owner: str) -> None:
        self.visit(root, "", None, [], [], owner)

    def apply_directive(self, node, state: _RouteState, block, owner: str) -> None:
        """Fold one directive of a `&` conjunction into the route state."""
        receiver, name = _directive_name(node)
        if receiver:
            return
        if name in _PATH_DIRECTIVES:
            args = _args(node) if node.type == "call_expression" else []
            segments, captures = _path_segments(args[0] if args else None)
            names = _lambda_names(block)
            if len(names) != len(captures):
                names = ["id"] if len(captures) == 1 else [f"id{i + 1}" for i in range(len(captures))]
            state.path = _join_path(state.path, segments, names)
            state.params.extend(
                Param(name=n, type=t or None, required=True, location="path")
                for n, t in zip(names, captures)
            )
        elif name in _METHOD_DIRECTIVES:
            state.method = name.upper()
        elif name in _AUTH_DIRECTIVES:
            state.middleware.append(name)
        elif name in _PASS_THROUGH and node.type == "call_expression":
            inputs = _Body()
            _directive_inputs(name, _args(node), inputs)
            state.params.extend(inputs.params)

    def visit(self, node, prefix: str, method: str | None, middleware: list[str], params: list[Param], owner: str) -> None:
        if node is None:
            return
        kind = node.type
        if kind == "call_expression":
            receiver, name, _ = _split_callee(node)
            function = node.child_by_field_name("function")
            if function is not None and function.type in ("parenthesized_expression", "infix_expression"):
                operands = _conjunction(function)
                if operands and len(operands) > 1:
                    # `(get & path(Segment)) { ip => ... }`: every directive
                    # applies to the one block they share.
                    state = _RouteState(prefix, method, middleware, params)
                    block = _block_argument(node)
                    for operand in operands:
                        self.apply_directive(operand, state, block, owner)
                    if block is not None:
                        self.enter(state, block, _line(node), owner)
                    return
            if not receiver and name in _PATH_DIRECTIVES:
                block = _block_argument(node)
                args = _args(node)
                segments, captures = _path_segments(args[0] if args else None)
                names = _lambda_names(block)
                if len(names) != len(captures):
                    names = ["id"] if len(captures) == 1 else [f"id{i + 1}" for i in range(len(captures))]
                path = _join_path(prefix, segments, names)
                path_params = [
                    Param(name=n, type=t or None, required=True, location="path")
                    for n, t in zip(names, captures)
                ]
                self.enter(_RouteState(path, method, middleware, params + path_params), block, _line(node), owner)
                return
            if not receiver and name in _METHOD_DIRECTIVES and _block_argument(node) is not None:
                block = _block_argument(node)
                self.emit(prefix, name.upper(), middleware, params, block, _line(node), owner)
                self.visit(_lambda_body(block), prefix, name.upper(), middleware, params, owner)
                return
            if not receiver and name in _AUTH_DIRECTIVES and _block_argument(node) is not None:
                self.visit(_lambda_body(_block_argument(node)), prefix, method, middleware + [name], params, owner)
                return
            if name in ("concat", "route") and not receiver:
                for arg in _args(node):
                    self.visit(arg, prefix, method, middleware, params, owner)
                return
            block = _block_argument(node)
            if block is not None:
                inputs = _Body()
                _directive_inputs(name, _args(node), inputs)
                self.visit(_lambda_body(block), prefix, method, middleware, params + inputs.params, owner)
                return
            for arg in _args(node):
                self.visit(arg, prefix, method, middleware, params, owner)
            return
        if kind == "infix_expression" and _text(node.child_by_field_name("operator")) == "&":
            # `get & path(Segment) { ... }` without the parentheses
            state = _RouteState(prefix, method, middleware, params)
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            for operand in _conjunction(left) or [left]:
                self.apply_directive(operand, state, right, owner)
            self.visit(right, state.path, state.method, state.middleware, state.params, owner)
            return
        if kind == "infix_expression" and _text(node.child_by_field_name("operator")) == "~":
            self.visit(node.child_by_field_name("left"), prefix, method, middleware, params, owner)
            self.visit(node.child_by_field_name("right"), prefix, method, middleware, params, owner)
            return
        if kind == "lambda_expression":
            body = node.child_by_field_name("body")
            if body is not None:
                self.visit(body, prefix, method, middleware, params, owner)
            else:
                for child in node.named_children:
                    self.visit(child, prefix, method, middleware, params, owner)
            return
        for child in node.named_children:
            self.visit(child, prefix, method, middleware, params, owner)

    def enter(self, state: _RouteState, block, line: int, owner: str) -> None:
        """Enter a route body: emit it when nothing inside names a method,
        otherwise keep walking so each nested directive emits its own."""
        body = _lambda_body(block)
        if body is None:
            return
        if not _has_method_directive(body):
            self.emit(state.path, state.method or "ANY", state.middleware, state.params, block, line, owner)
        else:
            self.visit(body, state.path, state.method, state.middleware, state.params, owner)

    def emit(self, prefix: str, method: str, middleware: list[str], params: list[Param],
             block, line: int, owner: str) -> None:
        path = prefix or "/"
        base = f"{method} {path}"
        seen = self.counts.get(base, 0)
        self.counts[base] = seen + 1
        qualname = f"<{base}>" if seen == 0 else f"<{base}> #{seen + 1}"
        body = scan_body(_lambda_body(block), self.state, dict(self.var_types), owner, skip_routes=True)
        route_params = list(params) + body.params
        self.functions.append(
            Function(
                qualname=qualname,
                line=_line(block),
                end_line=_end_line(block),
                params=route_params,
                calls=body.calls,
                call_sites=body.sites,
                side_effects=body.effects,
                is_async=True,
            )
        )
        self.entries.append(
            EntryPoint(
                kind="http_route",
                framework=self.state.framework,
                handler=f"{self.state.rel}::{qualname}",
                file=self.state.rel,
                line=line,
                name=base,
                method=method,
                path=path,
                params=route_params,
                middleware=middleware,
            )
        )


# -- declarations -----------------------------------------------------------


def _function_params(node) -> list[Param]:
    params: list[Param] = []
    for child in node.named_children:
        if child.type != "parameters":
            continue
        for param in child.named_children:
            if param.type != "parameter":
                continue
            name = _text(param.child_by_field_name("name"))
            if name:
                params.append(Param(name=name, type=_type_text(param.child_by_field_name("type")) or None))
    return params


def _class_parameters(node) -> dict[str, str]:
    """`class Orders(repo: OrderRepository)` -> {"repo": "OrderRepository"}."""
    found: dict[str, str] = {}
    for child in node.children:
        if child.type != "class_parameters":
            continue
        for param in child.named_children:
            if param.type != "class_parameter":
                continue
            name = _text(param.child_by_field_name("name"))
            if name:
                found[name] = _type_text(param.child_by_field_name("type"))
    return found


def _annotations(node) -> list[str]:
    return [_text(a).lstrip("@").split("(")[0] for a in node.named_children if a.type == "annotation"]


def _action_builder(node) -> str | None:
    """The Play action builder a method returns: `Action`, `SecuredAction`, ..."""
    if node is None:
        return None
    if node.type in ("block", "indented_block"):
        inner = [c for c in node.named_children if c.type != "comment"]
        return _action_builder(inner[0]) if len(inner) == 1 else None
    if node.type == "call_expression":
        receiver, name, _ = _split_callee(node)
        head = receiver.split(".")[0] if receiver else name
        if head in _PLAY_ACTION_BUILDERS or head.endswith("Action"):
            return head
    return None


def _bases(node) -> list[str]:
    for child in node.named_children:
        if child.type == "extends_clause":
            return [_dotted(c) for c in child.named_children if c.type in ("type_identifier", "generic_type", "stable_type_identifier", "field_expression")]
    return []


def _collect_route_roots(node, owner: str, roots: list[tuple[object, str]]) -> None:
    """Top-most route expressions under a definition body."""
    if _is_route_call(node):
        roots.append((node, owner))
        return
    for child in node.named_children:
        if child.type in ("function_definition", "class_definition", "object_definition", "trait_definition"):
            continue
        if _is_route_call(child):
            roots.append((child, owner))
            continue
        _collect_route_roots(child, owner, roots)


class ScalaAnalyzer:
    languages = ("scala", "play_routes")

    def __init__(self) -> None:
        self._parser = None

    def _ensure_parser(self):
        if self._parser is None:
            language = tree_sitter.Language(tree_sitter_scala.language())
            self._parser = tree_sitter.Parser(language)
        return self._parser

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        if source.language == "play_routes":
            return _analyze_play_routes(source, text)
        return self._analyze_scala(source, text)

    def _analyze_scala(self, source: SourceFile, text: str) -> FileResult:
        parser = self._ensure_parser()
        tree = parser.parse(text.encode("utf-8"))
        root = tree.root_node
        module = Module(
            path=source.rel,
            language="scala",
            name="",
            lines=len(text.splitlines()),
        )
        result = FileResult(module=module)
        state = _FileState(source.rel)
        state.package = _package_name(root)
        _collect_imports(root, state)
        module.imports = dict(sorted(state.imports.items()))
        module.parse_error = _parse_error_message(root)

        if any(v.startswith("org.apache.pekko") for v in state.imports.values()):
            state.framework = "pekko-http"
        roots: list[tuple[object, str]] = []
        self._scan_scope(root, "", state, module, roots, "")
        module.name = _module_name(source.rel, state)
        module.exports = _exports(module)

        walker = _RouteWalker(state, dict(state.class_vars))
        for node, owner in roots:
            walker.run(node, owner)
        module.functions.extend(walker.functions)
        result.entry_points.extend(walker.entries)

        frameworks = {state.framework} if walker.entries else set()
        if any(v.startswith(_PLAY_WEB_IMPORTS) for v in state.imports.values()):
            frameworks.add("play")
        result.frameworks |= frameworks
        return result

    def _scan_scope(self, node, owner: str, state: _FileState, module: Module,
                    roots: list[tuple[object, str]], top_level: str) -> None:
        for child in node.named_children:
            kind = child.type
            if kind in ("class_definition", "object_definition", "trait_definition", "enum_definition"):
                name = _text(child.child_by_field_name("name"))
                if not name:
                    continue
                qualname = f"{owner}.{name}" if owner else name
                state.types.setdefault(name, qualname)
                body = child.child_by_field_name("body")
                methods = [
                    _text(m.child_by_field_name("name"))
                    for m in (body.named_children if body is not None else [])
                    if m.type == "function_definition"
                    and m.child_by_field_name("name") is not None
                    and re.fullmatch(r"[A-Za-z_]\w*", _text(m.child_by_field_name("name")))
                ]
                state.methods.update(f"{qualname}.{m}" for m in methods)
                for name_, type_text in _class_parameters(child).items():
                    state.class_vars[name_] = type_text
                table = _table_name_for_class(child) if _is_table_class(child) else None
                if table:
                    state.table_names[qualname] = table
                module.classes.append(
                    Class(name=qualname, line=_line(child), bases=_bases(child), methods=methods)
                )
                if body is not None:
                    self._scan_scope(body, qualname, state, module, roots, qualname)
                continue
            if kind == "function_definition":
                name = _text(child.child_by_field_name("name"))
                if not name:
                    continue
                qualname = f"{owner}.{name}" if owner else name
                state.methods.add(qualname)
                body = child.child_by_field_name("body")
                var_types = dict(state.class_vars)
                for param in _function_params(child):
                    if param.type:
                        var_types[param.name] = param.type
                scanned = scan_body(body, state, var_types, owner)
                decorators = _annotations(child)
                builder = _action_builder(body)
                if builder:
                    decorators.append(builder)
                module.functions.append(
                    Function(
                        qualname=qualname,
                        line=_line(child),
                        end_line=_end_line(child),
                        params=_function_params(child) + [p for p in scanned.params if p.name not in {q.name for q in _function_params(child)}],
                        decorators=decorators,
                        calls=scanned.calls,
                        call_sites=scanned.sites,
                        side_effects=scanned.effects,
                        is_async=False,
                    )
                )
                if body is not None:
                    _collect_route_roots(body, owner, roots)
                continue
            if kind in ("val_definition", "var_definition"):
                pattern = child.child_by_field_name("pattern")
                value = child.child_by_field_name("value")
                declared = child.child_by_field_name("type")
                if pattern is not None and pattern.type == "identifier":
                    name = _text(pattern)
                    if declared is not None:
                        state.class_vars[name] = _text(declared)
                    if value is not None and "TableQuery[" in _text(value):
                        inner = re.search(r"TableQuery\[(\w+)\]", _text(value))
                        table = state.table_names.get(inner.group(1)) if inner else None
                        state.table_vals[name] = table or name
                if value is not None:
                    _collect_route_roots(value, owner, roots)
                continue
            self._scan_scope(child, owner, state, module, roots, top_level)


def _module_name(rel: str, state: _FileState) -> str:
    """`app/controllers/Orders.scala` with `package controllers` -> `controllers.Orders`.

    The type the file is named after wins, so `orders.scala` declaring
    `class Orders` still resolves `controllers.Orders.show` from the route
    table; otherwise the first declared type is used, so a file holding one
    class resolves even when its name differs."""
    stem = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    declared = list(state.types)
    chosen = stem if stem in state.types else (declared[0] if declared else stem)
    return f"{state.package}.{chosen}" if state.package else chosen


def _exports(module: Module) -> dict[str, str]:
    """Class names and their methods, so a call from another file resolves."""
    exports: dict[str, str] = {}
    for cls in module.classes:
        exports.setdefault(cls.name, cls.name)
        exports.setdefault(cls.name.split(".")[0], cls.name.split(".")[0])
        for method in cls.methods:
            exports.setdefault(method, f"{cls.name}.{method}")
    return dict(sorted(exports.items()))
