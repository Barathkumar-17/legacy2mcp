"""
Perl analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is executed, and no Perl toolchain is needed.

Per file it extracts every `package` and the `sub`s inside it, the calls each
sub makes and its side effects (db, outbound HTTP, email, file, auth), the
request inputs it reads, and the entry points:

- CGI scripts: a `.cgi` (or `.pl`) file that `use`s CGI or calls
  `CGI->new` is one route at its own file path, `POST` when it reads form
  data and `GET` otherwise. The file's top-level code is its handler.
- Mojolicious::Lite: `get '/x' => sub { ... }` at the top level (and the
  other verbs, plus `any`). The block body becomes the handler.
- Mojolicious route tables: `$r->get('/x')->to('orders#create')` inside
  `startup`, including `$r->under('/admin')->to('auth#check')` bridges, whose
  path prefix and auth check are inherited by the routes taken off them.
  `->route('/x')->via('POST')` is read the same way.
- Dancer / Dancer2: `get '/x' => sub { ... }`, honouring `prefix '/api'`
  (both the statement form and the block form).
- Catalyst: the `:Path`, `:Local`, `:Global`, `:Chained` and `:Args` /
  `:CaptureArgs` attributes, with a chained action's path built from its
  ancestors, and auth checks in an ancestor recorded as the route's
  middleware.

Side effects are DBI (`do`/`prepare`/`execute` with the table and verb taken
from the SQL string, including SQL kept in a heredoc), DBIx::Class
(`create`/`update`/`delete` against the result class named in
`->model('DB::Order')` / `->resultset('Order')`), LWP::UserAgent, HTTP::Tiny,
Mojo::UserAgent and WWW::Mechanize, Net::SMTP / Email::Sender / MIME::Lite and
`open` pipes to `sendmail`, and file writes through `open` modes, `unlink`,
`rename`, File::Path, File::Slurp and Path::Tiny. Credential reads and writes
are recorded too, so the risk pass can tell an authenticated flow from a
public one.

Perl has no declared types, so a call through a variable is classified from
what that variable was assigned: `my $dbh = DBI->connect(...)` makes
`$dbh->do(...)` a database call, `my $ua = LWP::UserAgent->new` makes
`$ua->post(...)` an outbound send. A handle that arrives some other way (a
function parameter, a package global) is recorded as a call but not
classified; docs/analyze.md lists that and the other limits.
"""

from __future__ import annotations

import re
import warnings

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_perl
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None
    tree_sitter_perl = None

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
# `del` is Dancer's spelling of DELETE; `any` matches every verb.
_ROUTE_VERBS = {*HTTP_METHODS, "del", "head", "options", "any"}
_CALL_TYPES = {
    "method_call_expression",
    "function_call_expression",
    "ambiguous_function_call_expression",
    "func1op_call_expression",
    "func0op_call_expression",
}
_SUB_TYPES = {"subroutine_declaration_statement", "anonymous_subroutine_expression"}

# DBI handle methods that run SQL. `do` and `prepare` take the statement as an
# argument; `execute` runs whatever the handle was prepared with.
_DBI_SQL_METHODS = {"do", "prepare"}
_DBI_READ_METHODS = {
    "selectall_arrayref", "selectrow_array", "selectrow_arrayref", "selectrow_hashref",
    "selectall_hashref", "selectcol_arrayref", "fetchrow_array", "fetchrow_arrayref",
    "fetchrow_hashref", "fetchall_arrayref", "fetchall_hashref", "fetch", "table_info",
    "column_info", "primary_key_info", "foreign_key_info", "statistics_info",
}
_DBI_WRITE_METHODS = {"commit", "rollback", "begin_work"}
_DBI_HANDLE_VARS = {"$dbh", "$sth", "$db", "$handle", "$statement", "$stmt", "$res"}

# DBIx::Class. Reads and writes are told apart by the method, and the table
# comes from the result class the chain names.
_DBIX_WRITE = {
    "create", "create_related", "update", "update_all", "update_or_create",
    "update_or_insert", "update_or_new", "delete", "delete_all", "insert",
    "set_column", "set_columns", "populate", "discard_changes", "delete_related",
}
_DBIX_READ = {
    "search", "search_related", "search_rs", "search_literal", "find", "find_or_new",
    "all", "first", "single", "next", "count", "get_column", "resultset", "as_query",
    "columns", "hri", "get_from_storage", "related_resultset", "last",
}
_DBIX_CHAIN_MARKERS = ("->model(", "->resultset(", "->search(", "->search_rs(", "->find(")
# Building a client is not using it: `LWP::UserAgent->new` sends nothing.
_CONSTRUCTORS = {"new", "new_with", "clone", "connect", "open", "init"}

# Outbound HTTP clients, by the class the receiver was assigned from.
_UA_CLASSES = {
    "LWP::UserAgent", "HTTP::Tiny", "Mojo::UserAgent", "WWW::Mechanize", "Furl",
    "Net::HTTP", "HTTP::Request", "Mojo::UserAgent::Transactor", "HTTP::Async",
}
_HTTP_READ = {"get", "head", "mirror", "get_content", "request"}
_HTTP_WRITE = {"post", "put", "patch", "delete", "submit_form", "post_form", "upload", "send_request"}

# Mail senders.
_MAIL_CLASSES = {
    "Net::SMTP", "Net::SMTP::SSL", "Net::SMTPS", "Email::Sender::Simple", "Email::Sender",
    "MIME::Lite", "Mail::Sendmail", "Mail::Sender", "Email::Send", "Email::Send::SMTP",
    "Mail::RFC822::Address", "Net::SMTP::TLS",
}
_MAIL_METHODS = {"mail", "to", "cc", "bcc", "data", "send", "sendmail", "send_or_die", "sendmsg", "quit"}

# File helpers.
_FILE_WRITE_FUNCS = {
    "unlink", "rename", "mkdir", "rmdir", "chmod", "truncate", "symlink", "link", "utime",
    "chown", "mkfifo", "readlink",
}
_FILEPATH_WRITE = {"rmtree", "mkpath", "make_path", "remove_tree", "mkpath"}
_SLURP_WRITE = {"write_file", "append_file", "overwrite_file", "edit_file", "prepend_file"}
_SLURP_READ = {"slurp", "read_file", "read_dir", "slurp_raw"}
_PATH_TINY_WRITE = {
    "spew", "spew_raw", "append", "append_raw", "write", "remove", "move", "copy",
    "mkpath", "touch", "remove_tree", "append_utf8", "spew_utf8",
}
_PATH_TINY_READ = {"slurp", "slurp_raw", "slurp_utf8", "lines", "read", "children", "visit"}

_AUTH_WRITE_CALLS = {
    "login", "logout", "signin", "sign_in", "signout", "sign_out", "set_password",
    "change_password", "update_password", "set_credentials", "reset_password",
}
_AUTH_READ_CALLS = {
    "authenticate", "authenticated", "is_authenticated", "check_password",
    "validate_password", "verify_password", "password_matches", "authorize",
    "check_user", "user_exists", "require_login", "assert_authenticated", "current_user",
}
_AUTH_NAME_RE = re.compile(r"(auth|login|signin|permission|require_?user|verify|admin|session)", re.I)
_NOT_AUTH_NAME_RE = re.compile(r"(not_?required|exempt|public|anonymous|optional|csrf)", re.I)
# A bridge counts as an auth check only when its target says it checks
# something: `auth#check` yes, `admin#dashboard` no. Marking a route
# authenticated when nothing checks it is the worse error to make.
# Whole words, not substrings: `check_session` is a check, `author_list` is
# a list of authors, and treating the second as authentication would report a
# public page as protected.
_AUTH_TOKENS = {
    "auth", "authz", "authenticate", "authentication", "authorize", "authorization",
    "login", "signin", "session", "permission", "permissions", "verify", "guard",
    "protected", "authorised", "authorized",
}
_AUTH_CHECK_TOKENS = {"check", "ensure", "assert", "require", "requires", "validate", "enforce"}
_AUTH_CONTROLLER_RE = re.compile(r"^(auth|authz|authentication|login|session)$", re.I)
_NEGATION_TOKENS = {"public", "anonymous", "exempt", "optional", "skip", "csrf", "not", "no", "without"}

# A path segment from a Mojolicious / Dancer2 route (`:id`) or a wildcard (`*path`).
_PLACEHOLDER_RE = re.compile(r"[:*]([A-Za-z_]\w*)")


def _build_language():
    """Build the Perl language, or return None when it cannot be built.

    tree-sitter-perl 2.1.4 hands back a bare int, which current tree-sitter
    still accepts but warns about. The warning is silenced here so analyze
    output stays clean, and any failure to build the language is reported as
    "not available" instead of escaping into the caller.
    """
    if tree_sitter is None or tree_sitter_perl is None:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return tree_sitter.Language(tree_sitter_perl.language())
    except Exception:  # noqa: BLE001 - a broken grammar must not stop analyze
        return None


def available() -> bool:
    return _build_language() is not None


# -- small tree helpers -----------------------------------------------------


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _line(node) -> int:
    return node.start_point[0] + 1


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _walk_named(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.named_children))


def _walk_outside_subs(node):
    """Every node except the inside of a `sub`: a `get '/x' => sub {}` inside a
    sub body is not a route declaration, it is code that runs later."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if n.type in _SUB_TYPES:
            continue
        stack.extend(reversed(n.children))


def _string_value(node) -> str | None:
    """Literal value of a string node; an interpolation becomes `{}`."""
    if node is None:
        return None
    if node.type in ("string_literal", "interpolated_string_literal"):
        out = []
        for c in node.named_children:
            if c.type == "string_content":
                out.append(_text(c))
            elif c.type in ("scalar", "array", "hash", "escape_sequence"):
                out.append("{}" if c.type != "escape_sequence" else _text(c))
        return "".join(out)
    if node.type in ("bareword", "autoquoted_bareword"):
        return _text(node)
    return None


def _call_args(call) -> list:
    node = call.child_by_field_name("arguments")
    if node is None:
        return []
    if node.type == "list_expression":
        return list(node.named_children)
    return [node]


def _method_name(call) -> str:
    return _text(call.child_by_field_name("method"))


def _invocant(call):
    return call.child_by_field_name("invocant")


def _call_name(call) -> str:
    """The call as written: `$dbh->do` -> `$dbh.do`, `DBI->connect` ->
    `DBI.connect`, `Shop::Orders::refund` -> `Shop::Orders.refund`."""
    if call.type == "method_call_expression":
        method = _method_name(call)
        recv = _text(_invocant(call))
        return f"{recv}.{method}" if recv else method
    name = _text(call.child_by_field_name("function")) or ""
    if not name:
        return ""
    if "::" in name and "." not in name:
        head, _, tail = name.rpartition("::")
        if tail[:1].islower() or tail[:1] == "_":
            return f"{head}.{tail}"
    return name


def _call_method(call) -> str:
    if call.type == "method_call_expression":
        return _method_name(call)
    name = _call_name(call)
    return name.rpartition(".")[2]


def _comment_above(node) -> str:
    prev = node.prev_named_sibling
    if prev is None or prev.type != "comment":
        return ""
    for line in _text(prev).splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line
    return ""


def _statements(node) -> list:
    if node is None:
        return []
    if node.type in ("source_file", "block"):
        return list(node.named_children)
    return []


def _expression(node):
    """The call or expression a statement holds, if any."""
    if node is None:
        return None
    if node.type == "expression_statement" and node.named_children:
        return node.named_children[0]
    return node


# -- side effects -----------------------------------------------------------


class _Context:
    """What the enclosing file tells a call: which framework it is, the package
    a `$self->method` resolves into, and whether a bare `sendmail` here is the
    mail library's."""

    __slots__ = ("package", "framework", "is_controller", "uses_mail")

    def __init__(self, package: str = "", framework: str = "", is_controller: bool = False,
                 uses_mail: bool = False):
        self.package = package
        self.framework = framework
        self.is_controller = is_controller
        self.uses_mail = uses_mail


class _Env:
    """What the enclosing body assigned: the class each variable was made from
    (`my $dbh = DBI->connect(...)`) and the SQL each statement handle was
    prepared with (`my $sth = $dbh->prepare("DELETE ...")`)."""

    __slots__ = ("var_types", "var_sql")

    def __init__(self):
        self.var_types: dict[str, str] = {}
        self.var_sql: dict[str, str] = {}


def _literal_arg(call, index: int) -> str | None:
    args = _call_args(call)
    if len(args) <= index:
        return None
    node = args[index]
    value = _string_value(node)
    if value is not None:
        return value
    if node.type in _CALL_TYPES:
        for inner in _call_args(node):
            value = _string_value(inner)
            if value is not None:
                return value
    return None


def _receiver_type(recv: str, env: _Env, ctx: _Context) -> str:
    """The class a method call's receiver is known to be, or "" when the code
    does not say."""
    if not recv:
        return ""
    if recv.startswith("$"):
        known = env.var_types.get(recv)
        if known:
            return known
        if recv in {"$self", "$class"}:
            return ctx.package
        if recv in {"$c", "$ctx"}:
            if ctx.framework == "mojolicious":
                return "Mojo::Controller"
            if ctx.framework == "catalyst":
                return "Catalyst::Context"
        return ""
    if recv.endswith("->ua"):
        return "Mojo::UserAgent"
    if recv.endswith(("->req", "->request")):
        return "Catalyst::Request"
    return recv


def _open_effect(call, name: str) -> SideEffect | None:
    """`open(my $fh, '>', $path)` writes; a pipe to sendmail sends mail."""
    args = _call_args(call)
    if len(args) < 2:
        return None
    mode = _string_value(args[1]) or ""
    line = _line(call)
    if mode.startswith("|"):
        command = " ".join(v for v in (_string_value(a) for a in args[2:]) if v)
        if not command:
            command = mode.lstrip("|").strip()  # `open(my $mh, '|sendmail -t')`
        if re.search(r"sendmail|mail\b", command, re.I):
            return SideEffect(kind="email", op="write", call=name, line=line,
                              detail=command[:80], verb="open")
        return SideEffect(kind="file", op="write", call=name, line=line, detail=command[:80], verb="open")
    if mode[:1] in {"-"}:
        return None  # `open(my $fh, '-|', ...)`: reading a command's output
    if mode[:1] in {">", "+"} and not mode.startswith("+<"):
        path = _string_value(args[2]) if len(args) > 2 else None
        return SideEffect(kind="file", op="write", call=name, line=line, detail=path or "", verb="open")
    return None


def classify_perl_call(call, name: str, ctx: _Context, env: _Env) -> SideEffect | None:
    """(kind, op, detail) for one call, or None when it isn't a side effect."""
    method = _call_method(call)
    if not method:
        return None
    recv = _text(_invocant(call)) if call.type == "method_call_expression" else ""
    line = _line(call)
    chain = _text(call)

    def effect(kind: str, op: str, detail: str = "", verb: str | None = None) -> SideEffect:
        return SideEffect(kind=kind, op=op, call=name, line=line, detail=detail,
                          verb=verb if verb is not None else method)

    if call.type != "method_call_expression" and method == "open":
        return _open_effect(call, name)

    recv_type = _receiver_type(recv, env, ctx)
    if method in _CONSTRUCTORS:
        return None

    # Mail: Net::SMTP, Email::Sender, MIME::Lite and friends.
    if recv_type in _MAIL_CLASSES and method in _MAIL_METHODS:
        return effect("email", "write", recv_type)

    # Outbound HTTP: LWP::UserAgent, HTTP::Tiny, Mojo::UserAgent, ...
    if recv_type in _UA_CLASSES:
        op = "read" if method in _HTTP_READ else ("write" if method in _HTTP_WRITE else "unknown")
        if method == "request":
            op = _http_request_op(chain)
        return effect("http_out", op, _literal_arg(call, 0) or "")

    # DBI: the SQL string says whether it reads or writes, and to which table.
    if recv_type == "DBI" or (recv_type == "" and recv in _DBI_HANDLE_VARS):
        if method in _DBI_SQL_METHODS:
            args = _call_args(call)
            first = _text(args[0]) if args else ""
            sql = _literal_arg(call, 0) or env.var_sql.get(first, "") or env.var_sql.get(recv, "")
            parsed = sql_effect(sql) if sql else None
            if parsed:
                return effect("db", parsed[0], parsed[1], verb=parsed[2])
            return effect("db", "unknown")
        if method == "execute":
            parsed = sql_effect(env.var_sql.get(recv, "")) if env.var_sql.get(recv) else None
            if parsed:
                return effect("db", parsed[0], parsed[1], verb=parsed[2])
            return effect("db", "unknown")
        if method in _DBI_READ_METHODS:
            return effect("db", "read")
        if method in _DBI_WRITE_METHODS:
            return effect("db", "write", "transaction")

    # DBIx::Class: a chain that named a result class, or a row/resultset
    # variable that came from one.
    if _is_dbix(chain, recv, recv_type, method, env):
        detail = _dbix_result_class(chain, env, recv)
        if method in _DBIX_WRITE:
            return effect("db", "write", detail)
        if method in _DBIX_READ:
            return effect("db", "read", detail)

    # Files.
    if recv_type == "File::Path" and method in _FILEPATH_WRITE:
        return effect("file", "write", _literal_arg(call, 0) or "")
    if recv_type in {"File::Slurp", "File::Slurper"}:
        if method in _SLURP_WRITE:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if method in _SLURP_READ:
            return effect("file", "read", _literal_arg(call, 0) or "")
    if recv_type == "Path::Tiny":
        if method in _PATH_TINY_WRITE:
            return effect("file", "write", recv)
        if method in _PATH_TINY_READ:
            return effect("file", "read", recv)
    if recv_type in {"IO::File", "IO::Handle", "File::Temp"} and method in {"unlink", "close", "truncate"}:
        if method != "close":
            return effect("file", "write", recv)

    # Bare file helpers: unlink($path), rename($from, $to), mkdir($dir).
    if call.type != "method_call_expression":
        if method in _FILE_WRITE_FUNCS:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if method in _FILEPATH_WRITE:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if method in _SLURP_WRITE:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if method == "sendmail" and ctx.uses_mail:
            return effect("email", "write")

    # Credentials and sessions.
    if method in _AUTH_WRITE_CALLS:
        return effect("auth", "write")
    if method in _AUTH_READ_CALLS:
        return effect("auth", "read")
    return None


def _http_request_op(chain: str) -> str:
    """`->request(HTTP::Request->new('POST', ...))` is a write."""
    if re.search(r"HTTP::Request->new\(\s*['\"]?(POST|PUT|PATCH|DELETE)", chain):
        return "write"
    return "unknown"


def _is_dbix(chain: str, recv: str, recv_type: str, method: str, env: _Env) -> bool:
    if method not in _DBIX_WRITE and method not in _DBIX_READ:
        return False
    if any(marker in chain for marker in _DBIX_CHAIN_MARKERS):
        return True
    if recv_type.startswith("DBIx::Class"):
        return True
    return env.var_types.get(recv, "").startswith("DBIx::Class")


def _dbix_result_class(chain: str, env: _Env, recv: str) -> str:
    """`$c->model('DB::Order')->find(1)` -> `DB::Order`."""
    m = re.search(r"->(?:model|resultset)\(\s*['\"]([^'\"]+)['\"]", chain)
    if m:
        return m.group(1)
    known = env.var_types.get(recv, "")
    if known.startswith("DBIx::Class:"):
        return known.split(":", 1)[1]
    return ""


# -- path helpers -----------------------------------------------------------


def _braced(path: str) -> str:
    """Mojolicious and Dancer2 write a placeholder as `:id`; the pipeline
    reads `{id}`. A `*wildcard` becomes `{wildcard}` too: it can span slashes,
    which the generated tool path will not, and docs/analyze.md says so."""
    cleaned = _PLACEHOLDER_RE.sub(r"{\1}", path)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned or "/"


def _join_path(prefix: str, segment: str) -> str:
    head = (prefix or "").rstrip("/")
    tail = (segment or "").strip("/")
    joined = f"{head}/{tail}" if tail else head
    return joined or "/"


def _camel(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-]", name) if part)


def _perl_class_path(segment: str) -> str:
    """`admin/orders` -> `Admin::Orders`, the way a controller is named."""
    return "::".join(_camel(part) for part in segment.split("/") if part)


def _module_name(rel: str) -> str:
    for ext in (".pl", ".pm", ".cgi", ".t"):
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


def _package_from_path(rel: str) -> str:
    """`lib/Shop/Orders.pm` -> `Shop::Orders`."""
    stem = _module_name(rel)
    for prefix in ("lib/", "blib/lib/"):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]
            break
    return stem.replace("/", "::")


# -- request inputs ---------------------------------------------------------


def _hash_key(node) -> str | None:
    """The key of `->{name}`, or None for a computed key."""
    children = node.named_children
    if not children:
        return None
    key = children[-1]
    return _string_value(key) if key is not children[0] else None


def _params_from_call(call, ctx: _Context, params: dict[str, Param]) -> None:
    method = _call_method(call)
    recv = _text(_invocant(call)) if call.type == "method_call_expression" else ""
    if method == "param":
        name = _literal_arg(call, 0)
        if not name:
            return  # `$q->param` with no name lists every parameter: nothing to name
        location = "form" if ctx.framework == "cgi" else None
        params.setdefault(name, Param(name=name, required=False, location=location))
        return
    if method == "url_param":
        name = _literal_arg(call, 0)
        if name:
            params.setdefault(name, Param(name=name, required=False, location="query"))
        return
    if method == "cookie":
        name = _literal_arg(call, 0)
        if name:
            params.setdefault(name, Param(name=name, required=False, location="cookie"))
        return
    if method == "get":
        name = _literal_arg(call, 0)
        if not name:
            return
        location = None
        if recv.endswith("route_parameters") or recv.endswith("route_params"):
            location = "path"
        elif recv.endswith("body_parameters") or recv.endswith("body_params"):
            location = "form"
        elif recv.endswith("query_parameters") or recv.endswith("query_params"):
            location = "query"
        elif recv.endswith("header"):
            location = "header"
        if location:
            params.setdefault(name, Param(name=name, required=location == "path", location=location))


def _params_from_index(node, params: dict[str, Param]) -> None:
    """`$c->req->body_parameters->{note}` names a request input."""
    base = _text(node.named_children[0]) if node.named_children else ""
    key = _hash_key(node) if node.type == "hash_element_expression" else None
    if not key:
        return
    location = None
    if base.endswith(("body_parameters", "body_params")):
        location = "form"
    elif base.endswith(("query_parameters", "query_params")):
        location = "query"
    elif base.endswith("->json"):
        location = "body"
    elif base.endswith(("params", "->param")):
        location = None  # merged path/query/body values: the verb decides
    else:
        return
    params.setdefault(key, Param(name=key, required=False, location=location))


# -- one function body ------------------------------------------------------


class _BodyScanner:
    """Calls, side effects and request inputs for one sub body. A nested
    `sub` is its own function and is skipped; an anonymous sub passed as an
    argument runs inline, so its statements belong to this body."""

    def __init__(self, ctx: _Context, env: _Env):
        self.ctx = ctx
        self.env = env
        self.calls: set[str] = set()
        self.call_sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: dict[str, Param] = {}
        self.http_methods: set[str] = set()
        self._covered: set[tuple[int, int]] = set()
        self._heredocs: list[tuple[int, str]] = []
        self._used_heredocs: set[int] = set()

    def scan(self, node) -> None:
        self._collect_heredocs(node)
        stack = [node]
        while stack:
            n = stack.pop()
            if n is not node and n.type in _SUB_TYPES:
                continue
            if n.type == "assignment_expression":
                self._assign(n)
            if n.type in _CALL_TYPES:
                self._call(n)
            elif n.type in ("hash_element_expression", "array_element_expression"):
                _params_from_index(n, self.params)
            stack.extend(reversed(n.children))

    def _collect_heredocs(self, node) -> None:
        for n in _walk_named(node):
            if n.type != "heredoc_content":
                continue
            body = []
            for c in n.named_children:
                if c.type == "heredoc_end":
                    continue
                body.append(_text(c))
            text = "".join(body) or _text(n)
            self._heredocs.append((n.start_byte, text))

    def _next_heredoc(self, after: int) -> str:
        for index, (start, text) in enumerate(self._heredocs):
            if start > after and index not in self._used_heredocs:
                self._used_heredocs.add(index)
                return text
        return ""

    def _assign(self, node) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            return
        names = [_text(c) for c in left.named_children if c.type in ("scalar", "array", "hash")]
        if not names:
            return
        var = names[-1]
        if right.type == "heredoc_token":
            sql = self._next_heredoc(node.start_byte)
            if sql:
                self.env.var_sql[var] = sql
            return
        if right.type != "method_call_expression":
            return
        chain = _text(right)
        recv = _text(_invocant(right))
        method = _method_name(right)
        recv_type = _receiver_type(recv, self.env, self.ctx)
        if any(marker in chain for marker in _DBIX_CHAIN_MARKERS):
            result = _dbix_result_class(chain, self.env, recv)
            self.env.var_types[var] = f"DBIx::Class:{result}" if result else "DBIx::Class"
        elif recv_type and method in {"new", "connect", "new_with", "open", "create"}:
            self.env.var_types[var] = recv_type
        elif method == "ua":
            self.env.var_types[var] = "Mojo::UserAgent"
        if method == "prepare":
            sql = _literal_arg(right, 0) or ""
            if sql:
                self.env.var_sql[var] = sql

    def _call(self, n) -> None:
        name = _call_name(n)
        if not name:
            return
        qualified = self._qualify(name)
        forwarded = self._forward_target(n)
        if forwarded:
            self.calls.add(forwarded)
            self.call_sites.setdefault(forwarded, _line(n))
        self.calls.add(qualified)
        self.call_sites.setdefault(qualified, _line(n))
        _params_from_call(n, self.ctx, self.params)
        self._http_method(n)
        key = (n.start_byte, n.end_byte)
        if key in self._covered:
            return
        effect = classify_perl_call(n, name, self.ctx, self.env)
        if effect is not None:
            self.effects.append(effect)
            self._cover_receiver(n)

    def _forward_target(self, call) -> str:
        """`$c->forward('audit')` runs another action in this controller. That
        is how a public action reaches a `:Action` helper, so the call is
        recorded under the action's own name."""
        if not self.ctx.package or _call_method(call) not in {"forward", "detach", "go"}:
            return ""
        target = _literal_arg(call, 0)
        if not target or "::" in target or "#" in target:
            return ""
        return f"{self.ctx.package}.{target}"

    def _cover_receiver(self, call) -> None:
        """`$c->model('DB::Order')->find($id)->update({...})` is one write, not
        a read followed by a write: the calls its receiver is built from are
        part of the same chain."""
        node = _invocant(call)
        while node is not None:
            if node.type not in _CALL_TYPES:
                break
            self._covered.add((node.start_byte, node.end_byte))
            node = _invocant(node)

    def _http_method(self, n) -> None:
        """`if ($c->req->method eq 'POST')`: which verbs this handler serves."""
        if _call_method(n) not in {"method", "request_method"}:
            return
        parent = n.parent
        while parent is not None and parent.type not in ("expression_statement", "block", "source_file"):
            text = _text(parent)
            for verb in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
                if re.search(rf"['\"]{verb}['\"]", text):
                    self.http_methods.add(verb)
            return

    def _qualify(self, name: str) -> str:
        """A bare call runs in the enclosing package, so it is recorded under
        that package: `refund_order(...)` inside `Shop::Orders` becomes
        `Shop::Orders.refund_order` and resolves to that sub."""
        if "." in name:
            recv, _, rest = name.partition(".")
            if recv in {"$self", "$class", "$this"} and self.ctx.package and rest:
                # `$self->helper` is a call into the enclosing package.
                return f"{self.ctx.package}.{rest}"
            return name
        if not self.ctx.package:
            return name
        if name in _PERL_BUILTINS:
            return name
        if not (name[:1].islower() or name[:1] == "_"):
            return name
        return f"{self.ctx.package}.{name}"


_PERL_BUILTINS = {
    "print", "printf", "say", "die", "warn", "open", "close", "return", "shift", "unshift",
    "push", "pop", "splice", "keys", "values", "each", "defined", "ref", "bless", "use",
    "require", "eval", "exit", "sleep", "chomp", "chop", "split", "join", "map", "grep",
    "sort", "reverse", "length", "substr", "index", "rindex", "lc", "uc", "lcfirst",
    "ucfirst", "sprintf", "scalar", "wantarray", "local", "caller", "delete", "exists",
    "undef", "select", "sysopen", "sysread", "syswrite", "read", "write", "binmode",
    "flock", "seek", "tell", "truncate", "unlink", "mkdir", "rmdir", "rename", "chmod",
    "stat", "lstat", "time", "localtime", "gmtime", "rand", "srand", "int", "abs", "sqrt",
    "log", "exp", "sin", "cos", "atan2", "hex", "oct", "chr", "ord", "pack", "unpack",
    "formline", "study", "pos", "reset", "dump", "goto", "last", "next", "redo", "do",
    "no", "package", "format", "link", "symlink", "utime", "chown", "readlink", "kill",
    "system", "exec", "fork", "wait", "pipe", "socket", "bind", "listen", "accept",
    "connect", "send", "recv", "setsockopt", "getsockopt", "shutdown", "alarm", "chdir",
    "glob", "opendir", "readdir", "closedir", "rewinddir", "telldir", "seekdir", "fileno",
    "quotemeta", "vec", "crypt", "dbmopen", "tie", "untie", "tied", "prototype", "times",
    "umask", "getpwnam", "getgrnam", "gethostbyname", "getnetbyname", "getprotobyname",
    "getservbyname", "endpwent", "endgrent", "endhostent", "endnetent", "endprotoent",
    "endservent", "setpwent", "setgrent", "sethostent", "setnetent", "setprotoent",
    "setservent",
}


# -- declarations -----------------------------------------------------------


def _sub_name(node) -> str:
    return _text(node.child_by_field_name("name"))


def _attributes(node) -> dict[str, str | None]:
    """Catalyst attributes: `:Path('x') :Args(1)` -> {"Path": "x", "Args": "1"}."""
    out: dict[str, str | None] = {}
    attrs = node.child_by_field_name("attributes")
    if attrs is None:
        return out
    for attr in attrs.named_children:
        if attr.type != "attribute":
            continue
        name = _text(attr.child_by_field_name("name"))
        if not name:
            continue
        value_node = next((c for c in attr.named_children if c.type == "attribute_value"), None)
        value = None
        if value_node is not None:
            value = _text(value_node).strip().strip("'\"")
        out.setdefault(name, value)
    return out


def _strip_sigil(name: str) -> str:
    """`$id` -> `id`: a Perl variable's sigil is punctuation, not part of the
    name a caller sends."""
    return name[1:] if name[:1] in {"$", "@", "%"} else name


def _signature_params(node) -> list[Param]:
    signature = next((c for c in node.named_children if c.type == "signature"), None)
    if signature is None:
        return []
    out: list[Param] = []
    for p in signature.named_children:
        name = re.search(r"[\$@%](\w+)", _text(p))
        if not name:
            continue
        out.append(Param(name=name.group(1), required=p.type == "mandatory_parameter"))
    return out


def _assigned_params(body) -> list[Param]:
    """`my ($self, $c, $id) = @_;` and `my $self = shift;`."""
    if body is None:
        return []
    out: list[Param] = []
    for stmt in _statements(body):
        expr = _expression(stmt)
        if expr is None or expr.type != "assignment_expression":
            continue
        left = expr.child_by_field_name("left")
        right = expr.child_by_field_name("right")
        if left is None or right is None:
            continue
        names = [_text(c) for c in left.named_children if c.type in ("scalar", "array", "hash")]
        if right.type == "array" and _text(right).strip() == "@_":
            out.extend(Param(name=_strip_sigil(n), required=True) for n in names)
            continue
        if right.type == "func1op_call_expression" and _text(right.child_by_field_name("function")) == "shift":
            out.extend(Param(name=_strip_sigil(n), required=True) for n in names)
            continue
        if names:
            break  # the first real assignment: past the argument unpacking
    return out


def _drop_invocant(params: list[Param]) -> list[Param]:
    if params and params[0].name in {"self", "class", "this"}:
        return params[1:]
    return params


def _drop_plumbing(params: list[Param], framework: str) -> list[Param]:
    """The controller object a web handler is handed is not a caller input:
    Catalyst's `$c`, Mojolicious' `$c`, Dancer's `$self`."""
    if framework not in {"catalyst", "mojolicious", "dancer"}:
        return params
    return [p for p in params if p.name not in {"c", "ctx", "context", "app", "self"}]


def _auth_calls_in(node) -> list[str]:
    """Calls in a body that look like an authentication or authorization check."""
    found: list[str] = []
    for n in _walk_named(node):
        if n.type not in _CALL_TYPES:
            continue
        name = _call_method(n)
        if not name or not _AUTH_NAME_RE.search(name) or _NOT_AUTH_NAME_RE.search(name):
            continue
        if name not in found:
            found.append(name)
    return found


def _catalyst_namespace(package: str) -> str:
    """`MyApp::Controller::Admin::Orders` -> `admin/orders`; `...::Root` -> ''."""
    _, sep, tail = package.partition("::Controller::")
    if not sep:
        return ""
    segments: list[str] = []
    for part in tail.split("::"):
        if not part or part == "Root":
            continue
        words = re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", part)
        segments.append("-".join(w.lower() for w in words) if len(words) > 1 else part.lower())
    return "/".join(segments)


# -- the analyzer -----------------------------------------------------------


class PerlAnalyzer:
    languages = ("perl",)

    def __init__(self) -> None:
        language = _build_language()
        if language is None:
            raise RuntimeError("tree-sitter-perl is not installed or not usable")
        self._parser = tree_sitter.Parser(language)
        self._pending: list[Function] = []

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        self._pending = []  # a file that raises must not leak handlers into the next
        rel = source.rel
        module = Module(path=rel, language="perl", name=_module_name(rel),
                        lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        result = FileResult(module=module)
        tree = self._parser.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node
        if root.has_error:
            # tree-sitter recovers from errors; keep going but say so.
            module.parse_error = "syntax errors (partial parse)"

        uses = self._uses(root)
        module.imports = {name: name for name in sorted(uses)}
        framework = self._framework(root, uses)
        packages = self._packages(root)
        module.name = self._primary_package(packages, rel)
        uses_mail = any(name.startswith(("Email::Sender", "Mail::Sendmail")) for name in uses)

        exports: dict[str, str] = {}
        for pkg in packages:
            ctx = _Context(pkg["name"], framework, is_controller=framework == "catalyst",
                           uses_mail=uses_mail)
            methods: list[str] = []
            for sub in pkg["subs"]:
                name = _sub_name(sub)
                if not name:
                    continue
                qualname = f"{pkg['name']}.{name}" if pkg["name"] else name
                module.functions.append(self._function(qualname, sub, ctx))
                methods.append(name)
                if pkg["name"] == module.name:
                    exports.setdefault(name, qualname)
            if pkg["name"]:
                bases = self._bases(root, pkg)
                module.classes.append(Class(name=pkg["name"], line=pkg["line"], bases=bases,
                                            methods=methods, docstring=_comment_above(pkg["node"])))
        module.exports = dict(sorted(exports.items()))

        uses_mail = any(name.startswith(("Email::Sender", "Mail::Sendmail")) for name in uses)
        ctx = _Context(module.name if packages else "", framework,
                       is_controller=framework == "catalyst", uses_mail=uses_mail)
        if not packages:
            # A script with no package: its subs still belong to the file.
            for sub in [n for n in root.named_children if n.type == "subroutine_declaration_statement"]:
                name = _sub_name(sub)
                if name:
                    module.functions.append(self._function(name, sub, ctx))

        result.entry_points.extend(self._entry_points(root, rel, ctx, framework, packages, module))
        module.functions.extend(self._pending)
        module.functions.sort(key=lambda f: (f.line, f.qualname))
        self._pending = []
        if framework:
            result.frameworks.add(framework)
        return result

    # -- file facts ---------------------------------------------------------

    def _uses(self, root) -> set[str]:
        found: set[str] = set()
        for node in _walk_outside_subs(root):
            if node.type != "use_statement":
                continue
            name = _text(node.child_by_field_name("module"))
            if name:
                found.add(name)
        return found

    def _framework(self, root, uses: set[str]) -> str:
        if "Mojolicious::Lite" in uses:
            return "mojolicious"
        if "Dancer2" in uses or "Dancer" in uses:
            return "dancer"
        if "Catalyst" in uses or "Catalyst::Controller" in uses:
            return "catalyst"
        if uses & {"CGI", "CGI::Simple", "CGI::Fast"}:
            return "cgi"
        for node in _walk_named(root):
            if node.type == "use_statement":
                if _text(node.child_by_field_name("module")) == "Mojo::Base" and "Mojolicious" in _text(node):
                    return "mojolicious"
            elif node.type == "ambiguous_function_call_expression" and _call_method(node) == "extends" \
                    and "Catalyst::Controller" in _text(node):
                return "catalyst"
        return ""

    def _packages(self, root) -> list[dict]:
        """Every `package` in the file with the subs that belong to it."""
        starts = []
        for node in _walk_named(root):
            if node.type == "package_statement":
                name = _text(node.child_by_field_name("name"))
                if name:
                    starts.append((node.start_byte, name, node))
        if not starts:
            return []
        starts.sort(key=lambda item: item[0])
        out = []
        for index, (start, name, node) in enumerate(starts):
            end = starts[index + 1][0] if index + 1 < len(starts) else root.end_byte
            block = next((c for c in node.named_children if c.type == "block"), None)
            if block is not None:
                end = block.end_byte
            subs = [n for n in _walk_named(root)
                    if n.type == "subroutine_declaration_statement" and start <= n.start_byte < end]
            out.append({"name": name, "line": _line(node), "node": node, "start": start,
                        "end": end, "subs": subs})
        return out

    def _bases(self, root, pkg: dict) -> list[str]:
        """`use parent 'X'`, `use base 'X'`, `use Mojo::Base 'Mojolicious'`,
        `extends 'X'`."""
        bases: list[str] = []
        for node in _walk_named(root):
            if not (pkg["start"] <= node.start_byte < pkg["end"]):
                continue
            if node.type == "use_statement":
                module = _text(node.child_by_field_name("module"))
                if module not in {"parent", "base", "Mojo::Base", "Moose", "Moo"}:
                    continue
                for child in node.named_children:
                    value = _string_value(child)
                    if value and value != module and value not in bases:
                        bases.append(value)
            elif node.type == "ambiguous_function_call_expression" and _call_method(node) == "extends":
                value = _literal_arg(node, 0)
                if value and value not in bases:
                    bases.append(value)
        return bases

    def _primary_package(self, packages: list[dict], rel: str) -> str:
        """The package a file is named after: `lib/Shop/Orders.pm` is
        `Shop::Orders`. A file can declare helper packages too, so the path is
        the safer name than the first `package` statement."""
        wanted = _package_from_path(rel)
        for pkg in packages:
            if pkg["name"] == wanted:
                return wanted
        if packages:
            return packages[0]["name"]
        return wanted

    # -- functions ----------------------------------------------------------

    def _function(self, qualname: str, node, ctx: _Context) -> Function:
        body = node.child_by_field_name("body")
        params = _signature_params(node)
        if not params:
            params = _assigned_params(body)
        params = _drop_plumbing(_drop_invocant(params), ctx.framework)
        scanner = _BodyScanner(ctx, _Env())
        if body is not None:
            scanner.scan(body)
        known = {p.name for p in params}
        extra = [p for name, p in sorted(scanner.params.items()) if name not in known]
        return Function(
            qualname=qualname,
            line=_line(node),
            end_line=node.end_point[0] + 1,
            params=params + extra,
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(node),
            http_methods=sorted(scanner.http_methods),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )

    def _inline_function(self, qualname: str, node, ctx: _Context) -> Function:
        """A block body (a route handler, a CGI script's top level) as a
        function of its own."""
        scanner = _BodyScanner(ctx, _Env())
        body = node if node.type in ("block", "source_file") else node.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        fn = Function(
            qualname=qualname,
            line=_line(node),
            end_line=node.end_point[0] + 1,
            params=[param for _, param in sorted(scanner.params.items())],
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(node),
            http_methods=sorted(scanner.http_methods),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )
        self._pending.append(fn)
        return fn

    # -- entry points -------------------------------------------------------

    def _entry_points(self, root, rel: str, ctx: _Context, framework: str,
                      packages: list[dict], module: Module) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        if framework == "cgi":
            eps.extend(self._cgi_entry(root, rel, ctx))
        if framework == "mojolicious":
            eps.extend(self._mojo_lite(root, rel, ctx))
            eps.extend(self._mojo_routes(root, rel, ctx, module.name))
        if framework == "dancer":
            self._dancer_scope(root, "", rel, ctx, eps)
        if framework == "catalyst":
            eps.extend(self._catalyst_actions(rel, packages))
        return eps

    def _cgi_entry(self, root, rel: str, ctx: _Context) -> list[EntryPoint]:
        """A CGI script is one route at its own path. It is a POST when it
        reads form data, which is the same thing that makes it read `param`."""
        path = "/" + _module_name(rel).lstrip("/")
        reads_form = any(
            n.type in _CALL_TYPES and _call_method(n) in {"param", "Vars"}
            for n in _walk_named(root)
        )
        method = "POST" if reads_form else "GET"
        qualname = "<main>"
        handler = self._inline_function(qualname, root, ctx)
        return [EntryPoint(kind="http_route", framework="cgi", handler=f"{rel}::{qualname}",
                           file=rel, line=1, name=f"{method} {path}", method=method, path=path,
                           params=list(handler.params))]

    def _mojo_lite(self, root, rel: str, ctx: _Context) -> list[EntryPoint]:
        """`get '/x' => sub { ... }` from Mojolicious::Lite."""
        eps: list[EntryPoint] = []
        for node in _walk_outside_subs(root):
            if node.type not in _CALL_TYPES or node.type == "method_call_expression":
                continue
            verb = _call_method(node)
            if verb not in _ROUTE_VERBS:
                continue
            args = _call_args(node)
            raw = _string_value(args[0]) if args else None
            if raw is None:
                continue  # a regex or a computed path: no static route to report
            method = _verb(verb)
            path = _braced(raw)
            block = next((a for a in args if a.type == "anonymous_subroutine_expression"), None)
            params: list[Param] = []
            if block is not None:
                qualname = f"<{method} {path}>"
                params = list(self._inline_function(qualname, block, ctx).params)
                handler = f"{rel}::{qualname}"
            else:
                target = next((_string_value(a) for a in args[1:] if _string_value(a) and "#" in _string_value(a)), None)
                if target is None:
                    continue
                handler = _mojo_handler(target, ctx.package)
            eps.append(EntryPoint(kind="http_route", framework="mojolicious", handler=handler,
                                  file=rel, line=_line(node), name=f"{method} {path}",
                                  method=method, path=path, params=params))
        return eps

    def _mojo_routes(self, root, rel: str, ctx: _Context, app_package: str) -> list[EntryPoint]:
        """A Mojolicious route table: `$r->get('/x')->to('orders#create')`, and
        `$r->under('/admin')->to('auth#check')` bridges, whose path prefix and
        auth check the routes taken off them inherit."""
        routes_vars: set[str] = set()
        bridges: dict[str, tuple[str, list[str]]] = {}
        for node in _walk_named(root):
            if node.type != "assignment_expression":
                continue
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is None or right is None or right.type != "method_call_expression":
                continue
            names = [c for c in left.named_children if c.type == "scalar"]
            if not names:
                continue
            var = _text(names[-1])
            if _method_name(right) == "routes":
                routes_vars.add(var)
                continue
            chain = _text(right)
            match = re.search(r"->under\(\s*['\"]([^'\"]*)", chain)
            if match:
                routes_vars.add(var)
                bridges[var] = (match.group(1), _auth_targets(chain))

        eps: list[EntryPoint] = []
        for node in _walk_named(root):
            if node.type != "method_call_expression":
                continue
            verb = _method_name(node)
            if verb not in _ROUTE_VERBS and verb != "route":
                continue
            invocant = _text(_invocant(node))
            target = _to_target(node)
            if invocant not in routes_vars and not invocant.endswith("->routes"):
                # A route table can also arrive as a parameter
                # (`sub startup { my ($self, $r) = @_; }`). Only a `->to(...)`
                # target marks the call as a route: an HTTP client has no such
                # method, so `$ua->get('/x')` stays a request.
                if target is None:
                    continue
            args = _call_args(node)
            raw = _string_value(args[0]) if args else None
            if raw is None:
                continue
            prefix, middleware = bridges.get(invocant, ("", []))
            method = _verb(verb)
            if verb == "route":
                method = _via_of(node) or "ANY"
            path = _braced(_join_path(prefix, raw))
            block = next((a for a in args if a.type == "anonymous_subroutine_expression"), None)
            if target is not None:
                handler = _mojo_handler(target, app_package)
            elif block is not None:
                qualname = f"<{method} {path}>"
                self._inline_function(qualname, block, ctx)
                handler = f"{rel}::{qualname}"
            else:
                continue  # a bridge or a mount with no action of its own
            eps.append(EntryPoint(kind="http_route", framework="mojolicious", handler=handler,
                                  file=rel, line=_line(node), name=f"{method} {path}",
                                  method=method, path=path, middleware=list(middleware)))
        return eps

    def _dancer_scope(self, node, prefix: str, rel: str, ctx: _Context, eps: list[EntryPoint]) -> None:
        """Dancer2 routes, with `prefix '/api'` applying to the statements
        that follow it in the same block."""
        current = prefix
        for stmt in _statements(node):
            expr = _expression(stmt)
            if expr is None:
                continue
            if expr.type in _CALL_TYPES and expr.type != "method_call_expression":
                verb = _call_method(expr)
                args = _call_args(expr)
                if verb == "prefix":
                    value = _string_value(args[0]) if args else None
                    block = next((a for a in args if a.type == "anonymous_subroutine_expression"), None)
                    if block is not None:
                        inner = block.child_by_field_name("body") or block
                        self._dancer_scope(inner, _join_path(current, value or ""), rel, ctx, eps)
                    elif value is not None:
                        current = _join_path(current, value)
                    continue
                if verb in _ROUTE_VERBS:
                    raw = _string_value(args[0]) if args else None
                    if raw is not None:
                        self._dancer_route(expr, verb, args, raw, current, rel, ctx, eps)
                    continue
            for child in expr.named_children:
                if child.type == "block":
                    self._dancer_scope(child, current, rel, ctx, eps)

    def _dancer_route(self, node, verb: str, args: list, raw: str, prefix: str, rel: str,
                      ctx: _Context, eps: list[EntryPoint]) -> None:
        method = _verb(verb)
        path = _braced(_join_path(prefix, raw))
        params: list[Param] = []
        block = next((a for a in args if a.type == "anonymous_subroutine_expression"), None)
        if block is not None:
            qualname = f"<{method} {path}>"
            params = list(self._inline_function(qualname, block, ctx).params)
            handler = f"{rel}::{qualname}"
        else:
            target = next((_string_value(a) for a in args[1:] if _string_value(a) and "#" in _string_value(a)), None)
            if target is None:
                return
            handler = _mojo_handler(target, ctx.package)
        eps.append(EntryPoint(kind="http_route", framework="dancer", handler=handler, file=rel,
                              line=_line(node), name=f"{method} {path}", method=method, path=path,
                              params=params))

    def _catalyst_actions(self, rel: str, packages: list[dict]) -> list[EntryPoint]:
        """Catalyst actions, including chained ones whose path is built from
        their ancestors."""
        actions: dict[str, dict] = {}
        plain: list[tuple[str, dict]] = []
        for pkg in packages:
            namespace = _catalyst_namespace(pkg["name"])
            for sub in pkg["subs"]:
                attrs = _attributes(sub)
                if not attrs:
                    continue
                name = _sub_name(sub)
                if not name:
                    continue
                info = {
                    "package": pkg["name"],
                    "namespace": namespace,
                    "name": name,
                    "node": sub,
                    "line": _line(sub),
                    "middleware": _auth_calls_in(sub),
                    "part": attrs["PathPart"] if "PathPart" in attrs else name,
                    "capture_args": _int_attr(attrs.get("CaptureArgs")),
                    "args": _int_attr(attrs.get("Args")) if "Args" in attrs else None,
                    "has_args": "Args" in attrs,
                }
                if "Chained" in attrs:
                    info["parent"] = attrs.get("Chained") or ""
                    actions[name] = info
                elif attrs.keys() & {"Local", "Path", "Global"}:
                    # `:Action` alone gives an action no URL (Catalyst's own
                    # `end` hook is written that way). It stays a function, so
                    # `$c->forward` reaches it, but it is not a route.
                    plain.append((name, info))

        eps: list[EntryPoint] = []
        for name, info in plain:
            attrs = _attributes(info["node"])
            if "Global" in attrs:
                path = "/" + name
            elif "Path" in attrs:
                part = attrs.get("Path") or name
                path = part if part.startswith("/") else _join_path(info["namespace"], part)
            else:  # :Local('widget') names its own path part
                part = attrs.get("Local") or name
                path = _join_path(info["namespace"], part)
            path = _braced(path)
            captures = info["capture_args"] or (info["args"] or 0)
            path = _with_captures(path, captures, _capture_names(info["node"], captures))
            eps.append(self._catalyst_entry(rel, info, path))

        for name, info in actions.items():
            segments, captures, middleware = _catalyst_chain(actions, name)
            path = "/" + "/".join(segments)
            if not info["has_args"] and info["capture_args"] == 0:
                # A chain link that consumes nothing and serves nothing: it is
                # the parent of other actions, not a route of its own.
                if any(other["parent"].rsplit("/", 1)[-1] == name for other in actions.values()):
                    continue
            path = _with_captures(_braced(path), info["args"] or 0,
                                  _capture_names(info["node"], info["args"] or 0))
            eps.append(self._catalyst_entry(rel, {**info, "middleware": middleware}, path))
        return eps

    def _catalyst_entry(self, rel: str, info: dict, path: str) -> EntryPoint:
        handler = f"{info['package']}.{info['name']}" if info["package"] else info["name"]
        return EntryPoint(kind="http_route", framework="catalyst", handler=handler, file=rel,
                          line=info["line"], name=f"ANY {path}", method="ANY", path=path,
                          middleware=list(info["middleware"]))


def _verb(verb: str) -> str:
    if verb == "del":
        return "DELETE"
    if verb == "any":
        return "ANY"
    return verb.upper()


def _int_attr(value: str | None) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _with_captures(path: str, count: int, names: list[str] | None = None) -> str:
    """Catalyst's `:Args(1)` takes the next path segments positionally; the
    sub's own parameters name them, so `{sku}` beats `{capture1}`."""
    if count <= 0:
        return path
    names = names or []
    segments = [path.rstrip("/")] if path != "/" else []
    for i in range(count):
        segments.append("{%s}" % (names[i] if i < len(names) else f"capture{i + 1}"))
    return "/".join(segments) or "/"


def _capture_names(sub, count: int) -> list[str]:
    """The last `count` parameters of a Catalyst action, minus the context."""
    if count <= 0:
        return []
    params = _drop_invocant(_assigned_params(sub.child_by_field_name("body")))
    names = [p.name for p in params if p.name not in {"c", "ctx", "context"}]
    return names[-count:] if len(names) >= count else []


def _mojo_handler(target: str, app_package: str) -> str:
    """`orders#create` -> `MyApp::Controller::Orders.create`."""
    controller, _, action = target.partition("#")
    if not action:
        return target
    if not controller:
        return target  # `#action` names a controller this file does not show
    if "::" in controller:
        return f"{controller}.{action}"
    base = f"{app_package}::Controller::" if app_package else ""
    return f"{base}{_perl_class_path(controller)}.{action}"


def _chain_call(node, method: str):
    """The `-><method>(...)` a call is chained into: `$r->route('/x')` is
    chained through `->via('POST')` into `->to('health#ping')`."""
    parent = node.parent
    current = node
    while parent is not None and parent.type == "method_call_expression":
        invocant = _invocant(parent)
        if invocant is None or invocant.start_byte != current.start_byte:
            break
        if _method_name(parent) == method:
            return parent
        current = parent
        parent = parent.parent
    return None


def _to_target(node) -> str | None:
    """The `->to('orders#create')` a route call is chained into."""
    call = _chain_call(node, "to")
    return _literal_arg(call, 0) if call is not None else None


def _via_of(node) -> str | None:
    """`$r->route('/x')->via('POST')`."""
    call = _chain_call(node, "via")
    value = _literal_arg(call, 0) if call is not None else None
    return value.upper() if value else None


def _auth_targets(chain: str) -> list[str]:
    """The `->to('auth#check')` of an `under` bridge, when its name says it
    checks authentication. A bridge that does something else is not recorded
    as middleware: the pipeline would read any name there as an auth check."""
    match = re.search(r"->to\(\s*['\"]([^'\"]+)['\"]", chain)
    if not match:
        return []
    target = match.group(1)
    controller, _, action = target.partition("#")
    tokens = {token.lower() for token in re.split(r"[^A-Za-z]+", action or target) if token}
    if tokens & _NEGATION_TOKENS:
        return []
    if tokens & _AUTH_TOKENS:
        return [target]
    # `auth#check`: an auth controller doing a check. The controller alone
    # proves nothing -- `admin#dashboard` is a page, not a gate.
    if _AUTH_CONTROLLER_RE.match(controller.rsplit("::", 1)[-1]) and tokens & _AUTH_CHECK_TOKENS:
        return [target]
    return []


def _catalyst_chain(actions: dict, name: str, seen: frozenset[str] = frozenset()) -> tuple[list[str], int, list[str]]:
    """(path segments, captures so far, auth checks) for one chained action,
    walking up to the root and carrying each ancestor's captures and auth
    calls."""
    if name in seen:
        return [], 0, []
    info = actions.get(name)
    if info is None:
        return [], 0, []
    segments: list[str] = []
    captures = 0
    middleware: list[str] = []
    parent = info.get("parent", "")
    if parent and parent not in {"", "/"}:
        parent_name = parent.rsplit("/", 1)[-1]
        up_segments, captures, up_middleware = _catalyst_chain(actions, parent_name, seen | {name})
        segments.extend(up_segments)
        middleware.extend(up_middleware)
    if info["part"]:
        segments.append(info["part"])
    if info["capture_args"]:
        names = _capture_names(info["node"], info["capture_args"])
        for index in range(info["capture_args"]):
            captures += 1
            label = names[index] if index < len(names) else f"capture{captures}"
            segments.append("{%s}" % label)
    middleware.extend(info["middleware"])
    return segments, captures, middleware
