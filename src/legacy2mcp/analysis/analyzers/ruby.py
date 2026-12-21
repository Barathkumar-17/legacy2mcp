"""
Ruby analyzer for `legacy2mcp analyze`, built on tree-sitter. Nothing from
the scanned repo is executed, and no Ruby toolchain is needed.

Per file it extracts the constant path of every class and module, each
method with the calls it makes and its side effects (db, outbound HTTP,
email, payment, queue, file, auth), the `params[...]` inputs a method reads,
and the entry points:

- Rails `config/routes.rb`: `get`/`post`/`put`/`patch`/`delete`, `match` and
  `root`; `resources`/`resource` expanded to their standard actions
  (honouring `only:`/`except:`); `namespace` and `scope` prefixes, nested
  resources, and `member`/`collection` blocks. A route's handler is the
  controller constant the route names (`Admin::OrdersController.index`),
  and the class is found in whichever file defines it: Ruby has no imports,
  and Rails links routes to controllers by naming convention rather than by
  a reference. Prefixes are applied while walking the route table, so
  `Mount` is not used -- a `namespace` block sits in the same file as the
  routes it wraps.
- Sinatra: `get "/x" do ... end` (and the other verbs) at the top level or
  inside a `Sinatra::Base` subclass.
- ActiveJob and Sidekiq `perform` methods, Rake `task` blocks, and `whenever`
  `every ... do runner "Class.method" end` schedules.

Devise-style `before_action` / `skip_before_action` filters are recorded as
the wrapping middleware of the actions they cover, which is how the pipeline
decides whether a route is authenticated.

Ruby has no declared types, so call resolution stays pragmatic. A call is
qualified through the constant path it was written with
(`OrderService.new(o).refund` -> `OrderService.refund`), a class file
registers its methods as `exports` so `Resolver` can find them from another
file, and a call through a variable whose type isn't visible is recorded but
not followed.
"""

from __future__ import annotations

import posixpath
import re

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

try:
    import tree_sitter
    import tree_sitter_ruby
except ImportError:  # pragma: no cover - exercised only without the extra installed
    tree_sitter = None

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_ROUTE_VERBS = (*HTTP_METHODS, "head", "options")
_CALL_TYPES = {"call", "command", "command_call"}
_SCOPE_TYPES = {"method", "singleton_method", "class", "module"}

# Rails `resources`/`resource` standard actions: action -> [(verb, path suffix)].
_RESOURCE_ACTIONS = {
    "index": (("GET", ""),),
    "create": (("POST", ""),),
    "new": (("GET", "/new"),),
    "edit": (("GET", "/{id}/edit"),),
    "show": (("GET", "/{id}"),),
    "update": (("PATCH", "/{id}"), ("PUT", "/{id}")),
    "destroy": (("DELETE", "/{id}"),),
}
_SINGULAR_RESOURCE_ACTIONS = {
    "create": (("POST", ""),),
    "new": (("GET", "/new"),),
    "edit": (("GET", "/edit"),),
    "show": (("GET", ""),),
    "update": (("PATCH", ""), ("PUT", "")),
    "destroy": (("DELETE", ""),),
}
_RESOURCE_ACTION_ORDER = ("index", "create", "new", "edit", "show", "update", "destroy")

_PAYMENT_ROOTS = {"Stripe", "Braintree", "Paypal", "PayPal", "Razorpay", "Adyen", "Square"}
_PAYMENT_READ = {"retrieve", "list", "search", "all", "get"}
_EMAIL_ROOTS = {"Postmark", "SendGrid", "Mailgun", "Resend"}
_MAIL_DELIVER = {"deliver_now", "deliver_later", "deliver_now_later", "deliver"}
_ENQUEUE_CALLS = {"perform_later", "perform_async", "perform_in", "perform_at", "perform_bulk", "enqueue"}
_AUTH_WRITE_CALLS = {
    "sign_in", "sign_out", "sign_up", "reset_password", "send_reset_password_instructions",
    "bypass_sign_in", "update_password", "invalidate_all_sessions", "change_password",
}
_AUTH_READ_CALLS = {
    "authenticate", "authenticate_user", "authenticate_admin", "require_login", "valid_password",
    "authenticated", "user_signed_in",
}
_HTTP_ROOTS = {"Net", "Faraday", "HTTParty", "RestClient", "HTTP", "Typhoeus", "Excon", "HTTPX"}
_HTTP_READ = {"get", "head", "get_response", "get_print"}
_HTTP_WRITE = {"post", "put", "patch", "delete", "post_form", "request"}
_RAW_SQL_CALLS = {"execute", "exec_query", "exec_update", "exec_insert", "exec_delete", "find_by_sql",
                  "select_all", "select_one", "select_value", "select_values", "select_rows"}
_AR_READ = {
    "find", "find_by", "where", "all", "first", "last", "take", "pluck", "count", "exists",
    "sum", "average", "minimum", "maximum", "order", "limit", "offset", "includes", "joins",
    "find_each", "find_in_batches", "select", "distinct", "group", "reorder", "none", "sole",
}
_AR_WRITE = {
    "create", "save", "update", "update_attribute", "update_attributes", "update_all", "upsert",
    "insert", "insert_all", "destroy", "destroy_all", "delete", "delete_all", "touch",
    "increment", "increment_counter", "decrement", "decrement_counter", "find_or_create_by",
    "find_or_initialize_by", "first_or_create",
}
_PASSWORD_WRITE_CALLS = {"update", "update_attribute", "update_attributes"}
_NOT_MODELS = {
    "Rails", "URI", "JSON", "Time", "Date", "SecureRandom", "Logger", "Kernel", "Struct", "Set",
    "Hash", "Array", "String", "Integer", "Float", "File", "Dir", "ENV", "Regexp", "Range",
    "Math", "Process", "Thread", "GC", "Object", "ApplicationRecord", "ActiveRecord",
}
_PATH_PARAM_RE = re.compile(r":([A-Za-z_]\w*)")
_FORMAT_SUFFIX_RE = re.compile(r"\(\.:format\)$")
# Sinatra writes an optional trailing slash as `/?`; it is not part of the path.
_TRAILING_SLASH_OPTIONAL_RE = re.compile(r"/\?$")


def available() -> bool:
    return tree_sitter is not None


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
        stack.extend(reversed(n.named_children))


def _walk_outside_methods(node):
    """Every node except the inside of a `def`: a route verb in a method body
    is an HTTP client call, not a route."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if n.type in ("method", "singleton_method"):
            continue
        stack.extend(reversed(n.named_children))


def _string_value(node) -> str | None:
    """Literal value of a string node; `#{...}` interpolations become `{}`."""
    if node is None or node.type != "string":
        return None
    out = []
    for c in node.named_children:
        if c.type == "string_content":
            out.append(_text(c))
        elif c.type == "interpolation":
            out.append("{}")
    return "".join(out)


def _symbol_value(node) -> str | None:
    """`:orders` -> `orders`, `"orders"` -> `orders`, a constant as written."""
    if node is None:
        return None
    if node.type in ("simple_symbol", "bare_symbol", "hash_key_symbol"):
        return _text(node).lstrip(":")
    if node.type == "string":
        return _string_value(node)
    if node.type in ("constant", "scope_resolution", "identifier"):
        return _text(node)
    return None


def _key_name(node) -> str | None:
    """A hash key as written, without the trailing colon: `only:` -> `only`."""
    if node is None:
        return None
    if node.type in ("hash_key_symbol", "simple_symbol", "bare_symbol", "identifier"):
        return _text(node).lstrip(":")
    if node.type == "string":
        return _string_value(node)
    return None


def _method_name(call) -> str:
    return _text(call.child_by_field_name("method")) if call is not None else ""


def _args(call) -> list:
    args = call.child_by_field_name("arguments")
    return list(args.named_children) if args is not None else []


def _receiver(node) -> str:
    """`a.b.c` as written, with `X.new(...)` collapsed to `X` so that
    `OrderService.new(o).refund` reads as `OrderService.refund`."""
    if node is None:
        return ""
    t = node.type
    if t in _CALL_TYPES:
        name = _method_name(node)
        inner = _receiver(node.child_by_field_name("receiver"))
        if not name:
            return inner
        if name == "new":
            return inner
        return f"{inner}.{name}" if inner else name
    if t in ("constant", "scope_resolution", "identifier", "instance_variable", "class_variable",
             "global_variable", "self", "super", "integer", "float"):
        return _text(node)
    if t == "element_reference":
        return _receiver(node.child_by_field_name("object")) + "[]"
    if t in ("parenthesized_statements", "begin"):
        return _receiver(node.named_children[0]) if node.named_children else ""
    return ""


def _call_name(call) -> str:
    name = _method_name(call)
    if not name:
        return ""
    recv = _receiver(call.child_by_field_name("receiver"))
    return f"{recv}.{name}" if recv else name


def _statements(node) -> list:
    """Statements of a program, class body, or block."""
    if node is None:
        return []
    if node.type in ("program", "body_statement", "block_body", "then", "else", "begin",
                     "when", "elsif"):
        return list(node.named_children)
    return _block_statements(node)


def _conditional_bodies(node) -> list:
    """Branches of a route table that depend on config (`if ENV[...]`, `case`).

    Both branches are analyzed: which one a deployment takes is a runtime
    decision, and a route that only exists in one of them is still a route
    someone can call."""
    if node is None:
        return []
    if node.type in ("if", "unless", "elsif"):
        bodies = [node.child_by_field_name("consequence"), node.child_by_field_name("alternative")]
        return [body for body in bodies if body is not None]
    if node.type == "case":
        return [child for child in node.named_children if child.type in ("when", "else")]
    return []


def _block_statements(block) -> list:
    """Statements of a `do ... end` / `{ ... }` block, or of a class body."""
    if block is None:
        return []
    body = block.child_by_field_name("body")
    if body is None:
        return []
    return list(body.named_children)


def _options(nodes) -> dict:
    """Hash options passed either braced or as trailing keyword pairs."""
    out: dict = {}
    for node in nodes:
        if node.type == "hash":
            items = node.named_children
        elif node.type == "pair":
            items = [node]
        else:
            continue
        for pair in items:
            if pair.type != "pair":
                continue
            key = _key_name(pair.child_by_field_name("key"))
            if key:
                out.setdefault(key, pair.child_by_field_name("value"))
    return out


def _split_args(args) -> tuple:
    """(first positional argument or None, options dict)."""
    first = None
    for node in args:
        if node.type in ("pair", "hash"):
            continue
        if first is None:
            first = node
    return first, _options(args)


def _name_list(node) -> list[str] | None:
    """`:show` / `[:show, :edit]` / `%i[show edit]` -> names, or None if absent."""
    if node is None:
        return None
    if node.type == "array":
        return [n for n in (_symbol_value(c) for c in node.named_children) if n]
    if node.type == "symbol_array":
        names = [_text(c).lstrip(":") for c in node.named_children if c.type in ("bare_symbol", "simple_symbol")]
        if names:
            return names
        return [n for n in (_symbol_value(c) for c in node.named_children) if n]
    value = _symbol_value(node)
    return [value] if value else None


def _superclass(node) -> str:
    sup = node.child_by_field_name("superclass")
    if sup is None:
        return ""
    if sup.named_children:
        return _text(sup.named_children[0])
    return _text(sup).lstrip("< ").strip()


def _comment_above(node) -> str:
    prev = node.prev_named_sibling
    if prev is None or prev.type != "comment":
        return ""
    for line in _text(prev).splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not line.startswith(("frozen_string_literal", "encoding", "typed:")):
            return line
    return ""


# -- side effects -----------------------------------------------------------


class _Context:
    """What the enclosing class tells a call: whether it is a mailer (a bare
    `mail(...)` sends), a model (`where(...)` reads its own table), and whether
    it uses `has_secure_password` (its own `update(password: ...)` is a
    credential change)."""

    __slots__ = ("class_name", "is_model", "is_mailer", "secure_password")

    def __init__(self, class_name: str = "", is_model: bool = False, is_mailer: bool = False,
                 secure_password: bool = False):
        self.class_name = class_name
        self.is_model = is_model
        self.is_mailer = is_mailer
        self.secure_password = secure_password


def _literal_arg(call, index: int) -> str | None:
    args = _args(call)
    if len(args) <= index:
        return None
    node = args[index]
    value = _string_value(node)
    if value is not None:
        return value
    # `URI("https://x")` / `Addressable::URI.parse("https://x")`
    if node.type in _CALL_TYPES:
        for inner in _args(node):
            value = _string_value(inner)
            if value is not None:
                return value
    return None


def _option_literal(call, key: str) -> str | None:
    for node in _args(call):
        if node.type != "pair":
            continue
        if _key_name(node.child_by_field_name("key")) != key:
            continue
        return _symbol_value(node.child_by_field_name("value"))
    return None


def _has_password_key(call) -> bool:
    for node in _args(call):
        if node.type == "pair" and _key_name(node.child_by_field_name("key")) in {"password", "password_confirmation"}:
            return True
    return False


def classify_ruby_call(call, name: str, ctx: _Context) -> SideEffect | None:
    """(kind, op, detail) for one call, or None when it isn't a side effect."""
    if not name:
        return None
    segs = name.split(".")
    last = segs[-1].rstrip("!?")
    root = segs[0].split("::")[0]
    line = _line(call)

    def effect(kind: str, op: str, detail: str = "", verb: str | None = None) -> SideEffect:
        return SideEffect(kind=kind, op=op, call=name, line=line, detail=detail,
                          verb=verb if verb is not None else last)

    # Payments: Stripe::Charge.create, Braintree::Transaction.sale, ...
    if root in _PAYMENT_ROOTS:
        return effect("payment", "read" if last in _PAYMENT_READ else "write", root.lower())

    # Email: ActionMailer delivery, Mail.deliver, a mailer's own `mail(...)`.
    if last in _MAIL_DELIVER or root in _EMAIL_ROOTS:
        return effect("email", "write")
    if last == "mail" and ctx.is_mailer:
        return effect("email", "write")

    # Queues: ActiveJob/Sidekiq enqueue, Sidekiq::Client.push, Bunny publish.
    if last in _ENQUEUE_CALLS:
        return effect("queue", "write", segs[0] if len(segs) > 1 else "")
    if last == "push" and segs[0] == "Sidekiq::Client":
        return effect("queue", "write", "Sidekiq")
    if last == "publish" and root == "Bunny":
        return effect("queue", "write", "Bunny")

    # Auth: Devise sign-in/out, password changes, credential checks.
    if last in _AUTH_WRITE_CALLS:
        return effect("auth", "write")
    if last in _AUTH_READ_CALLS:
        return effect("auth", "read")
    if _has_password_key(call) and last in _PASSWORD_WRITE_CALLS:
        return effect("auth", "write")
    if ctx.secure_password and last in _PASSWORD_WRITE_CALLS and (len(segs) == 1 or segs[0] == "self"):
        return effect("auth", "write", ctx.class_name)

    # Outbound HTTP.
    if root in _HTTP_ROOTS:
        if last == "execute" and root == "RestClient":
            method = (_option_literal(call, "method") or "").lower()
            op = "read" if method in _HTTP_READ else ("write" if method in _HTTP_WRITE else "unknown")
            return effect("http_out", op, _option_literal(call, "url") or _literal_arg(call, 0) or "")
        op = "read" if last in _HTTP_READ else ("write" if last in _HTTP_WRITE else "unknown")
        return effect("http_out", op, _literal_arg(call, 0) or "")

    # Files: File/FileUtils/Dir, and ActiveStorage `attach`.
    if root == "File":
        if last in {"write", "delete", "unlink", "truncate", "rename"}:
            return effect("file", "write", _literal_arg(call, 0) or "")
        if last == "open":
            mode = _literal_arg(call, 1) or _option_literal(call, "mode") or ""
            if any(ch in mode for ch in "wa+"):
                return effect("file", "write", _literal_arg(call, 0) or "")
        return None
    if root in ("FileUtils", "Dir") and last in {
        "rm", "rm_rf", "rm_r", "remove", "remove_file", "mv", "cp", "mkdir", "mkdir_p", "touch",
        "rmdir", "delete", "chmod",
    }:
        return effect("file", "write", _literal_arg(call, 0) or "")
    if last == "attach" and segs[0] not in ("", "params"):
        return effect("file", "write", "attachment")

    # Raw SQL: connection.execute("DELETE ..."), Model.find_by_sql("SELECT ...").
    if last in _RAW_SQL_CALLS:
        sql = _literal_arg(call, 0) or _option_literal(call, "sql")
        parsed = sql_effect(sql) if sql else None
        if parsed:
            return effect("db", parsed[0], parsed[1], verb=parsed[2])
        if last in {"execute", "exec_query", "exec_update", "exec_insert", "exec_delete"}:
            return effect("db", "unknown")
        return None

    # ActiveRecord: a model constant, `self`, an instance variable, or a
    # relation chain rooted at one of those.
    if last in _AR_READ or last in _AR_WRITE:
        op = "read" if last in _AR_READ else "write"
        if len(segs) == 1:
            # `where(...)` inside a model runs on `self`; elsewhere the receiver
            # is a variable whose type Ruby doesn't declare.
            return effect("db", op, ctx.class_name) if ctx.is_model else None
        head = segs[0]
        if head[:1].isupper() and head not in _NOT_MODELS:
            return effect("db", op, head)
        if head == "self":
            return effect("db", op, ctx.class_name) if ctx.is_model else effect("db", op)
        if head.startswith(("@", "@@", "$")):
            return effect("db", op)
        if head[:1].islower() and op == "write":
            # `order.update!` on a local: a write we can't name, but a write.
            return effect("db", op)
    return None


# -- filters (Devise-style before_action) -----------------------------------

_FILTER_CALLS = {"before_action", "prepend_before_action", "append_before_action",
                 "before_filter", "prepend_before_filter"}
_SKIP_FILTERS = {"skip_before_action", "skip_before_filter", "skip_filter"}


def _filter_rules(class_calls: list) -> tuple[list, list]:
    """(applied, skipped) filters declared on the class body, as
    (name, only names or None, except names or None)."""
    applied: list[tuple[str, list[str] | None, list[str] | None]] = []
    skipped: list[tuple[str, list[str] | None, list[str] | None]] = []
    for call in class_calls:
        method = _method_name(call)
        if method not in _FILTER_CALLS and method not in _SKIP_FILTERS:
            continue
        args = _args(call)
        if not args:
            continue
        name = _symbol_value(args[0])
        if not name:
            continue  # a block filter has no name to record
        opts = _options(args[1:])
        rule = (name, _name_list(opts.get("only")), _name_list(opts.get("except")))
        (applied if method in _FILTER_CALLS else skipped).append(rule)
    return applied, skipped


def _filter_applies(action: str, only: list[str] | None, except_: list[str] | None) -> bool:
    if only is not None and action not in only:
        return False
    if except_ is not None and action in except_:
        return False
    return True


def _filters_for(action: str, applied: list, skipped: list) -> list[str]:
    removed = {name for name, only, except_ in skipped if _filter_applies(action, only, except_)}
    out: list[str] = []
    for name, only, except_ in applied:
        if name in removed or not _filter_applies(action, only, except_):
            continue
        if name not in out:
            out.append(name)
    return out


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _primary_class(scopes: list, rel: str) -> str:
    """The constant a file is named after: `login_controller.rb` -> LoginController.

    A controller file often declares helper classes too (error types, value
    objects), so the first class in the file is not a safe guess. Ruby has no
    imports, and this name is how another file's call finds this one."""
    stem = posixpath.basename(rel).split(".", 1)[0]
    classes = [path for kind, _, path in scopes if kind == "class"]
    for path in classes:
        if _snake(path.split("::")[-1]) == stem:
            return path
    return classes[0] if classes else ""


def _module_name(rel: str) -> str:
    for ext in (".rb", ".rake", ".ru"):
        if rel.endswith(ext):
            return rel[: -len(ext)]
    return rel


def _scopes(root) -> list[tuple[str, object, str]]:
    """(kind, node, constant path) for every class and module, outermost first."""
    out: list[tuple[str, object, str]] = []

    def visit(node, prefix: str) -> None:
        for child in node.named_children:
            if child.type in ("class", "module"):
                name = _text(child.child_by_field_name("name")).strip()
                path = f"{prefix}::{name}" if prefix and name else (prefix or name)
                out.append((child.type, child, path))
                body = child.child_by_field_name("body")
                if body is not None:
                    visit(body, path)
            elif child.type in ("method", "singleton_method"):
                continue  # a class defined inside a method body is not a constant we can follow
            else:
                visit(child, prefix)

    visit(root, "")
    return out


def _enclosing_class(node, scopes: list) -> str:
    """Innermost class/module constant path that contains `node`, or ""."""
    best = ""
    for _kind, scope, path in scopes:
        if scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte:
            if len(path) >= len(best):
                best = path
    return best


def _params(node) -> list[Param]:
    params_node = node.child_by_field_name("parameters")
    if params_node is None:
        return []
    out: list[Param] = []
    for p in params_node.named_children:
        t = p.type
        if t == "identifier":
            out.append(Param(name=_text(p)))
        elif t in ("optional_parameter", "keyword_parameter"):
            name = _text(p.child_by_field_name("name")) or _text(p).split("=", 1)[0].strip().rstrip(":")
            has_default = p.child_by_field_name("value") is not None
            out.append(Param(name=name, required=(t == "keyword_parameter" and not has_default)))
        elif t in ("splat_parameter", "hash_splat_parameter", "block_parameter"):
            name = _text(p.child_by_field_name("name"))
            out.append(Param(name=f"*{name}" if name else "*", required=False))
        elif t == "destructured_parameter":
            out.append(Param(name=_text(p)))
    return out


class _BodyScanner:
    """Calls, side effects and `params[...]` reads for one method body.
    Nested `def`/`class` bodies are their own functions and are skipped;
    blocks run inline, so their statements belong to this body."""

    def __init__(self, ctx: _Context):
        self.ctx = ctx
        self.calls: set[str] = set()
        self.call_sites: dict[str, int] = {}
        self.effects: list[SideEffect] = []
        self.params: dict[str, Param] = {}
        self._covered: set[tuple[int, int]] = set()

    def scan(self, node) -> None:
        stack = [node]
        while stack:
            n = stack.pop()
            if n is not node and n.type in _SCOPE_TYPES:
                continue
            if n.type in _CALL_TYPES:
                self._call(n)
            elif n.type == "element_reference":
                self._params_index(n)
            stack.extend(reversed(n.named_children))

    def _call(self, n) -> None:
        name = _call_name(n)
        if not name:
            return
        qualified = self._qualify(name)
        self.calls.add(qualified)
        self.call_sites.setdefault(qualified, _line(n))
        key = (n.start_byte, n.end_byte)
        if key not in self._covered:
            effect = classify_ruby_call(n, name, self.ctx)
            if effect is not None:
                self.effects.append(effect)
                self._cover_receiver(n)
        self._strong_params(n)

    def _cover_receiver(self, call) -> None:
        """`Order.where(x).delete_all` is one write, not a read plus a write:
        the calls its receiver is built from are part of the same chain."""
        node = call.child_by_field_name("receiver")
        while node is not None:
            if node.type not in _CALL_TYPES:
                break
            self._covered.add((node.start_byte, node.end_byte))
            node = node.child_by_field_name("receiver")

    def _qualify(self, name: str) -> str:
        """A bare call runs on `self`, so it is recorded under the enclosing
        class: `set_order` inside `OrdersController#show` becomes
        `OrdersController.set_order` and resolves to that method."""
        if "." in name or not self.ctx.class_name:
            return name
        if not (name[:1].islower() or name[:1] == "_"):
            return name
        return f"{self.ctx.class_name}.{name}"

    def _params_index(self, n) -> None:
        obj = n.child_by_field_name("object")
        if obj is None or _text(obj) != "params":
            return
        key = next((c for c in n.named_children
                    if c.start_byte != obj.start_byte or c.end_byte != obj.end_byte), None)
        name = _symbol_value(key)
        if name:
            self.params.setdefault(name, Param(name=name, required=False))

    def _strong_params(self, n) -> None:
        """`params.require(:order).permit(:name)` -> `order`, `name`."""
        method = _method_name(n)
        recv = n.child_by_field_name("receiver")
        if method == "require" and recv is not None and _text(recv) == "params":
            args = _args(n)
            name = _symbol_value(args[0]) if args else None
            if name:
                self.params.setdefault(name, Param(name=name))
            return
        if method != "permit" or recv is None:
            return
        if recv.type in _CALL_TYPES and _method_name(recv) in {"require", "fetch"} \
                and _text(recv.child_by_field_name("receiver")) == "params":
            args = _args(recv)
            name = _symbol_value(args[0]) if args else None
            if name:
                self.params.setdefault(name, Param(name=name, required=_method_name(recv) == "require"))
        elif _text(recv) != "params":
            return
        for arg in _args(n):
            key = _symbol_value(arg)
            if key:
                self.params.setdefault(key, Param(name=key, required=False, location="body"))


class RubyAnalyzer:
    languages = ("ruby",)

    def __init__(self) -> None:
        if tree_sitter is None:
            raise RuntimeError("tree-sitter is not installed")
        self._parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_ruby.language()))
        self._pending: list[Function] = []

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        rel = source.rel
        module = Module(path=rel, language="ruby", name=_module_name(rel),
                        lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        result = FileResult(module=module)
        tree = self._parser.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node
        if root.has_error:
            # tree-sitter recovers from errors; keep going but say so.
            module.parse_error = "syntax errors (partial parse)"

        scopes = _scopes(root)
        exports: dict[str, str] = {}
        module.name = (_primary_class(scopes, rel)
                       or next((path for _, _, path in scopes), "")
                       or _module_name(rel))
        for kind, node, path in scopes:
            self._class(module, node, kind, path, rel, exports)
        module.exports = dict(sorted(exports.items()))
        module.functions.sort(key=lambda f: (f.line, f.qualname))

        self._pending = []
        result.entry_points.extend(self._rails_routes(root, rel))
        result.entry_points.extend(self._sinatra_routes(root, rel, scopes))
        result.entry_points.extend(self._job_entry_points(rel, scopes))
        result.entry_points.extend(self._rake_tasks(root, rel))
        result.entry_points.extend(self._whenever_schedules(root, rel))
        # Block bodies (Sinatra routes, Rake tasks) are functions too: the
        # pipeline reaches an entry point through its handler's function.
        module.functions.extend(self._pending)
        module.functions.sort(key=lambda f: (f.line, f.qualname))
        self._pending = []

        result.frameworks |= self._frameworks(root, rel, scopes, result.entry_points)
        return result

    def _class(self, module: Module, node, kind: str, path: str, rel: str, exports: dict[str, str]) -> None:
        body = node.child_by_field_name("body")
        stmts = list(body.named_children) if body is not None else []
        superclass = _superclass(node) if kind == "class" else ""
        class_calls = [s for s in stmts if s.type in _CALL_TYPES]
        bare = [_text(s) for s in stmts if s.type == "identifier"]
        ctx = _Context(
            path,
            is_model=superclass in {"ApplicationRecord", "ActiveRecord::Base"} or rel.startswith("app/models/"),
            is_mailer=superclass.endswith("Mailer") or superclass in {"ActionMailer::Base", "ActionMailer::MailDeliveryJob"},
            secure_password="has_secure_password" in bare
            or any(_method_name(c) == "has_secure_password" for c in class_calls),
        )
        applied, skipped = _filter_rules(class_calls)
        methods: list[str] = []
        for stmt in stmts:
            if stmt.type not in ("method", "singleton_method"):
                continue
            name = _text(stmt.child_by_field_name("name"))
            if not name:
                continue
            qualname = f"{path}.{name}"
            module.functions.append(self._function(qualname, stmt, ctx, _filters_for(name, applied, skipped)))
            methods.append(name)
            if path == module.name:
                exports.setdefault(name, qualname)
        if kind == "class" and path:
            module.classes.append(Class(name=path, line=_line(node), bases=[superclass] if superclass else [],
                                        methods=methods, docstring=_comment_above(node)))

    def _function(self, qualname: str, node, ctx: _Context, filters: list[str]) -> Function:
        params = _params(node)
        scanner = _BodyScanner(ctx)
        body = node.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        signature = {p.name for p in params}
        extra = [p for name, p in sorted(scanner.params.items()) if name not in signature]
        return Function(
            qualname=qualname,
            line=_line(node),
            end_line=node.end_point[0] + 1,
            params=params + extra,
            decorators=list(filters),
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(node),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )

    # -- frameworks ---------------------------------------------------------

    def _frameworks(self, root, rel: str, scopes: list, entry_points: list[EntryPoint]) -> set[str]:
        found = {ep.framework for ep in entry_points}
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "require":
                continue
            args = _args(node)
            spec = _string_value(args[0]) if args else None
            if spec in {"sinatra", "rails", "sidekiq", "activejob"}:
                found.add(spec)
        if "rails" not in found and rel.startswith(("app/controllers/", "app/models/", "app/jobs/")):
            for kind, node, _ in scopes:
                if kind == "class" and _superclass(node) in {
                    "ApplicationController", "ActionController::Base", "ApplicationRecord", "ActiveRecord::Base",
                }:
                    found.add("rails")
        return found & {"rails", "sinatra", "sidekiq", "activejob"}

    # -- Sinatra, jobs, Rake, whenever --------------------------------------

    def _sinatra_routes(self, root, rel: str, scopes: list) -> list[EntryPoint]:
        """`get "/x" do ... end` at the top level or inside a Sinatra class.

        Three things have to hold, because a route verb with a block is also
        what an HTTP client call looks like (`connection.post("/x") do ...`):
        the call has no receiver, it sits outside any `def`, and it is at the
        file's top level or in a class of a Sinatra app. The block body becomes
        the handler function."""
        sinatra_classes = {
            path for kind, node, path in scopes
            if kind == "class" and _superclass(node) in {"Sinatra::Base", "Sinatra::Application"}
        }
        sinatra_file = bool(sinatra_classes) or any(
            node.type in _CALL_TYPES and _method_name(node) == "require"
            and _string_value(_args(node)[0] if _args(node) else None) == "sinatra"
            for node in _walk_outside_methods(root)
        )
        filters = self._sinatra_filters(root, scopes)
        eps: list[EntryPoint] = []
        for node in _walk_outside_methods(root):
            if node.type not in _CALL_TYPES or _method_name(node) not in _ROUTE_VERBS:
                continue
            if node.child_by_field_name("receiver") is not None:
                continue  # `connection.post("/x") do ... end` is an HTTP client call
            owner = _enclosing_class(node, scopes)
            if owner and owner not in sinatra_classes and not sinatra_file:
                continue  # a verb call in some other class is not a Sinatra route
            block = node.child_by_field_name("block")
            args = _args(node)
            if block is None or not args:
                continue
            raw_path = _string_value(args[0])
            if raw_path is None:
                continue  # a regexp or a named pattern: no static path to report
            method = _method_name(node).upper()
            path = _braced(raw_path)
            qualname = f"<{method} {path}>"
            self._inline_function(qualname, block, _Context(owner), node)
            eps.append(EntryPoint(kind="http_route", framework="sinatra",
                                  handler=f"{rel}::{qualname}", file=rel, line=_line(node),
                                  name=f"{method} {path}", method=method, path=path,
                                  middleware=list(filters.get(owner, []))))
        return eps

    def _sinatra_filters(self, root, scopes: list) -> dict[str, list[str]]:
        """Auth-looking calls each `before do ... end` filter runs, keyed by the
        class that declares it ("" for the file's top level). The pipeline reads
        those names as the route's middleware."""
        found: dict[str, list[str]] = {}
        for node in _walk_outside_methods(root):
            if node.type not in _CALL_TYPES or _method_name(node) not in {"before", "before_filter"}:
                continue
            if node.child_by_field_name("receiver") is not None:
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            owner = _enclosing_class(node, scopes)
            for inner in _walk(block):
                if inner.type not in _CALL_TYPES:
                    continue
                name = _call_name(inner).split(".")[-1].rstrip("!?")
                if name and re.search(r"(auth|login|signin|permission|require_?user|verify|admin)", name, re.I) \
                        and not re.search(r"(not_?required|exempt|public|anonymous)", name, re.I):
                    names = found.setdefault(owner, [])
                    if name not in names:
                        names.append(name)
        return found

    def _job_entry_points(self, rel: str, scopes: list) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        for kind, node, path in scopes:
            if kind != "class":
                continue
            body = node.child_by_field_name("body")
            stmts = list(body.named_children) if body is not None else []
            includes = {
                _text(arg) for stmt in stmts if stmt.type in _CALL_TYPES and _method_name(stmt) == "include"
                for arg in _args(stmt)
            }
            superclass = _superclass(node)
            sidekiq = bool(includes & {"Sidekiq::Job", "Sidekiq::Worker"})
            active_job = superclass in {"ApplicationJob", "ActiveJob::Base"}
            if not (sidekiq or active_job):
                continue
            for stmt in stmts:
                if stmt.type != "method" or _text(stmt.child_by_field_name("name")) != "perform":
                    continue
                eps.append(EntryPoint(kind="message_handler",
                                      framework="sidekiq" if sidekiq else "activejob",
                                      handler=f"{rel}::{path}.perform", file=rel, line=_line(stmt),
                                      name=f"job {path}"))
                break
        return eps

    def _rake_tasks(self, root, rel: str) -> list[EntryPoint]:
        """`task :name do ... end`, including the tasks inside `namespace :x`."""
        if not (rel.endswith(".rake") or posixpath.basename(rel) == "Rakefile"):
            return []
        eps: list[EntryPoint] = []

        def visit(block, namespace: str) -> None:
            for stmt in _statements(block):
                if stmt.type not in _CALL_TYPES:
                    continue
                name = _method_name(stmt)
                inner_block = stmt.child_by_field_name("block")
                if inner_block is None:
                    continue
                args = _args(stmt)
                first, _ = _split_args(args)
                label = _symbol_value(first)
                if label is None:
                    # `task :cleanup => :environment do`
                    for arg in args:
                        if arg.type == "pair" and arg.child_by_field_name("key") is not None:
                            label = _symbol_value(arg.child_by_field_name("key"))
                            break
                if name == "namespace" and label:
                    visit(inner_block, f"{namespace}{label}:")
                elif name == "task" and label:
                    task = f"{namespace}{label}"
                    qualname = f"task {task}"
                    self._inline_function(qualname, inner_block, _Context(), stmt)
                    eps.append(EntryPoint(kind="cli_command", framework="rake",
                                          handler=f"{rel}::{qualname}", file=rel, line=_line(stmt),
                                          name=f"rake {task}"))

        visit(root, "")
        return eps

    def _whenever_schedules(self, root, rel: str) -> list[EntryPoint]:
        """`every 1.day do runner "Order.prune" end` from `whenever`'s schedule."""
        eps: list[EntryPoint] = []
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "every":
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            args = _args(node)
            spec = _text(args[0]).strip() if args else ""
            for stmt in _walk(block):
                if stmt.type not in _CALL_TYPES or _method_name(stmt) != "runner":
                    continue
                target_args = _args(stmt)
                target = _string_value(target_args[0]) if target_args else None
                if not target or "." not in target:
                    continue
                eps.append(EntryPoint(kind="scheduled_job", framework="whenever", handler=target,
                                      file=rel, line=_line(stmt),
                                      name=f"job {target}" + (f" ({spec})" if spec else "")))
        return eps

    def _inline_function(self, qualname: str, block, ctx: _Context, declaration) -> Function:
        """A block body (Sinatra route, Rake task) as a function of its own."""
        scanner = _BodyScanner(ctx)
        body = block.child_by_field_name("body")
        if body is not None:
            scanner.scan(body)
        # The function is attached by the caller through module.functions.
        fn = Function(
            qualname=qualname,
            line=_line(declaration),
            end_line=declaration.end_point[0] + 1,
            params=[param for _, param in sorted(scanner.params.items())],
            calls=sorted(scanner.calls),
            side_effects=sorted(scanner.effects, key=lambda e: (e.line, e.kind, e.call)),
            docstring=_comment_above(declaration),
            call_sites=dict(sorted(scanner.call_sites.items())),
        )
        self._pending.append(fn)
        return fn


    # -- Rails routes -------------------------------------------------------

    def _rails_routes(self, root, rel: str) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        for node in _walk(root):
            if node.type not in _CALL_TYPES or _method_name(node) != "draw":
                continue
            if not _text(node.child_by_field_name("receiver")).endswith("routes"):
                continue
            block = node.child_by_field_name("block")
            if block is None:
                continue
            self._route_scope(_statements(block), rel, "", "", eps)
        return eps

    def _route_scope(self, statements: list, rel: str, path_prefix: str, controller_prefix: str,
                     eps: list[EntryPoint]) -> None:
        for stmt in statements:
            if stmt.type not in _CALL_TYPES:
                for body in _conditional_bodies(stmt):
                    self._route_scope(_statements(body), rel, path_prefix, controller_prefix, eps)
                continue
            name = _method_name(stmt)
            if name in ("namespace", "scope"):
                self._nested_scope(stmt, rel, path_prefix, controller_prefix, eps)
            elif name in ("resources", "resource"):
                self._resource(stmt, rel, path_prefix, controller_prefix, eps,
                               singular=(name == "resource"))
            elif name in _ROUTE_VERBS or name == "match":
                self._single_route(stmt, rel, path_prefix, controller_prefix, eps)
            elif name == "root":
                args = _args(stmt)
                target = _string_value(args[0]) if args else None
                if target and "#" in target:
                    self._emit(eps, rel, stmt, "GET", "/", target, controller_prefix)

    def _nested_scope(self, stmt, rel: str, path_prefix: str, controller_prefix: str,
                      eps: list[EntryPoint]) -> None:
        block = stmt.child_by_field_name("block")
        if block is None:
            return
        name = _method_name(stmt)
        first, opts = _split_args(_args(stmt))
        path = path_prefix
        controllers = controller_prefix
        segment = _symbol_value(first)
        if segment:
            path = _join_path(path, segment)
            if name == "namespace":
                controllers = _join_segment(controller_prefix, segment)
        # `namespace :admin, path: "backoffice"` / `scope "/api", module: "v1"`
        explicit_path = _symbol_value(opts.get("path"))
        if explicit_path and name == "namespace":
            path = _join_path(path_prefix, explicit_path)
        module_opt = _symbol_value(opts.get("module"))
        if module_opt:
            controllers = _join_segment(controller_prefix, module_opt)
        self._route_scope(_statements(block), rel, path, controllers, eps)

    def _single_route(self, stmt, rel: str, path_prefix: str, controller_prefix: str,
                      eps: list[EntryPoint]) -> None:
        name = _method_name(stmt)
        args = _args(stmt)
        first, opts = _split_args(args)
        raw_path = _string_value(first) if first is not None else None
        if raw_path is None and first is not None and first.type in ("simple_symbol", "hash_key_symbol"):
            raw_path = "/" + (_symbol_value(first) or "")  # `get :health, to: "health#check"`
        target = _symbol_value(opts.get("to"))
        if raw_path is None:
            # `get "/health" => "health#check"` (hash-rocket form)
            for arg in args:
                if arg.type != "pair":
                    continue
                key = _key_name(arg.child_by_field_name("key"))
                value = _symbol_value(arg.child_by_field_name("value"))
                if key and key.startswith("/") and value and "#" in value:
                    raw_path, target = key, value
                    break
        if raw_path is None or not target or "#" not in target:
            # A redirect or a Rack app has no controller action to point at.
            return
        path = _join_path(path_prefix, raw_path)
        if name == "match":
            via = _name_list(opts.get("via"))
            verbs = [verb.upper() for verb in via] if via else ["ANY"]
        else:
            verbs = [name.upper()]
        for verb in verbs:
            self._emit(eps, rel, stmt, verb, path, target, controller_prefix)

    def _emit(self, eps: list[EntryPoint], rel: str, node, method: str, path: str, target: str,
              controller_prefix: str) -> None:
        controller, _, action = target.partition("#")
        if not action:
            return
        constant = _controller_constant(_join_segment(controller_prefix, controller))
        braced = _braced(path)
        eps.append(EntryPoint(kind="http_route", framework="rails", handler=f"{constant}.{action}",
                              file=rel, line=_line(node), name=f"{method} {braced}", method=method,
                              path=braced))

    def _resource(self, stmt, rel: str, path_prefix: str, controller_prefix: str,
                  eps: list[EntryPoint], singular: bool = False) -> None:
        first, opts = _split_args(_args(stmt))
        name = _symbol_value(first)
        if not name:
            return
        controller = _symbol_value(opts.get("controller")) or (_plural(name) if singular else name)
        path_name = _symbol_value(opts.get("path")) or name
        param = _symbol_value(opts.get("param")) or "id"
        only = _name_list(opts.get("only"))
        except_ = _name_list(opts.get("except"))
        actions = _SINGULAR_RESOURCE_ACTIONS if singular else _RESOURCE_ACTIONS
        controller_path = _join_segment(controller_prefix, controller)
        constant = _controller_constant(controller_path)
        base = _join_path(path_prefix, path_name)
        for action in _RESOURCE_ACTION_ORDER:
            if action not in actions:
                continue
            if only is not None and action not in only:
                continue
            if except_ is not None and action in except_:
                continue
            for verb, suffix in actions[action]:
                path = _braced(base + suffix.replace("{id}", "{%s}" % param))
                eps.append(EntryPoint(kind="http_route", framework="rails",
                                      handler=f"{constant}.{action}", file=rel, line=_line(stmt),
                                      name=f"{verb} {path}", method=verb, path=path))

        block = stmt.child_by_field_name("block")
        if block is None:
            return
        member_prefix = base if singular else f"{base}/{{{param}}}"
        self._resource_children(_statements(block), rel, base, member_prefix, controller_prefix,
                                constant, singular, name, eps)

    def _resource_children(self, statements: list, rel: str, base: str, member_prefix: str,
                           controller_prefix: str, constant: str, singular: bool, name: str,
                           eps: list[EntryPoint]) -> None:
        for inner in statements:
            if inner.type not in _CALL_TYPES:
                for body in _conditional_bodies(inner):
                    self._resource_children(_statements(body), rel, base, member_prefix,
                                            controller_prefix, constant, singular, name, eps)
                continue
            inner_name = _method_name(inner)
            if inner_name in ("member", "collection"):
                prefix = base if inner_name == "collection" else member_prefix
                for route in _statements(inner.child_by_field_name("block")):
                    if route.type in _CALL_TYPES and _method_name(route) in _ROUTE_VERBS:
                        self._verb_route(route, rel, prefix, controller_prefix, constant, eps)
            elif inner_name in ("resources", "resource"):
                child_prefix = base if singular else f"{base}/:{_singular(name)}_id"
                # A nested resource keeps its own controller: Rails gives
                # `resources :comments` inside `resources :posts` the path
                # /posts/:post_id/comments but still CommentsController.
                self._resource(inner, rel, child_prefix, controller_prefix, eps,
                               singular=(inner_name == "resource"))
            elif inner_name in _ROUTE_VERBS:
                # A route declared inside a `resources` block is a member route
                # unless it says `on: :collection`.
                on = _symbol_value(_options(_args(inner)[1:]).get("on"))
                prefix = base if on == "collection" else member_prefix
                self._verb_route(inner, rel, prefix, controller_prefix, constant, eps)

    def _verb_route(self, call, rel: str, prefix: str, controller_prefix: str, constant: str,
                    eps: list[EntryPoint]) -> None:
        """`post :upvote` and `post "hide", to: "hidden_stories#create"`."""
        args = _args(call)
        first, opts = _split_args(args)
        raw = _string_value(first)
        action = _symbol_value(first) if raw is None else None
        to_node = opts.get("to")
        handler_constant = constant
        handler_action = _symbol_value(opts.get("action")) or action
        if to_node is not None:
            target = _symbol_value(to_node)
            if not target or "#" not in target:
                return  # `to: redirect(...)` and other Rack endpoints have no action
            controller, _, handler_action = target.partition("#")
            handler_constant = _controller_constant(_join_segment(controller_prefix, controller))
        segment = raw or action
        if not segment:
            return
        if not handler_action:
            # `post "upvote"` inside `resources :stories`: the action is the
            # last segment of the path.
            handler_action = segment.strip("/").rsplit("/", 1)[-1].lstrip(":")
        verb = _method_name(call)
        path = _braced(_join_path(prefix, segment))
        eps.append(EntryPoint(kind="http_route", framework="rails",
                              handler=f"{handler_constant}.{handler_action}", file=rel,
                              line=_line(call), name=f"{verb.upper()} {path}",
                              method=verb.upper(), path=path))

# -- path and constant helpers ----------------------------------------------


def _camel_word(word: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\-]", word) if part)


def _controller_constant(controller: str) -> str:
    """`admin/order_reports` -> `Admin::OrderReportsController`."""
    segments = [_camel_word(seg) for seg in controller.split("/") if seg]
    if not segments:
        return "ApplicationController"
    return "::".join(segments) + "Controller"


def _join_segment(prefix: str, segment: str) -> str:
    head = (prefix or "").strip("/")
    tail = (segment or "").strip("/")
    if not tail:
        return head
    return f"{head}/{tail}" if head else tail


def _join_path(prefix: str, segment: str) -> str:
    head = (prefix or "").rstrip("/")
    tail = (segment or "").strip("/")
    joined = f"{head}/{tail}" if tail else head
    return joined or "/"


def _braced(path: str) -> str:
    """Rails `:id` segments become `{id}` so the pipeline marks them as path
    params, and the optional `(.:format)` suffix is dropped: it is on nearly
    every route and says nothing about which path the route serves."""
    cleaned = _TRAILING_SLASH_OPTIONAL_RE.sub("", _FORMAT_SUFFIX_RE.sub("", path))
    return _PATH_PARAM_RE.sub(r"{\1}", cleaned) or "/"


def _plural(name: str) -> str:
    """The controller name Rails gives a singular `resource :profile`.

    Rails runs a full inflector; this covers the regular cases and leaves an
    already-plural name alone (`resource :notification_subscriptions`). An
    irregular noun (`person`, `status`) lands on a controller that does not
    exist, which the report shows as an unresolved handler rather than
    guessing a file."""
    if name.endswith(("ss", "x", "z", "ch", "sh")):
        return name + "es"
    if name.endswith("s"):
        return name
    if name.endswith("y") and name[-2:-1] not in "aeiou":
        return name[:-1] + "ies"
    return name + "s"


def _singular(name: str) -> str:
    """The parameter name Rails gives a nested resource (`posts` -> `post_id`)."""
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith(("ses", "xes", "zes", "ches", "shes")):
        return name[:-2]
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name
