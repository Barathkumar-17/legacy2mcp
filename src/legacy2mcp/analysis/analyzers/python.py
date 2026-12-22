"""
Python analyzer for `legacy2mcp analyze`, built on the standard library's
`ast` module. Nothing is imported or executed from the scanned repo.

Per file it extracts imports (alias -> fully qualified name), functions and
methods with their call sites, classes, side effects at each call site
(database, outbound HTTP, email, payment, queue, file, auth), and entry
points: Flask/FastAPI route decorators, Django URLconfs, click/typer
commands, argparse sub-commands, Celery tasks, APScheduler jobs and Django
management commands.

Static analysis is best effort. A call through a variable whose type isn't
visible locally (`client.get(...)` where `client` came from elsewhere) is
recorded as a call but not tagged as a side effect, rather than guessed.
"""

from __future__ import annotations

import ast
import re
from collections import Counter

from legacy2mcp.analysis.analyzers.base import FileResult, Mount
from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.analysis.model import Class, EntryPoint, Function, MethodBranch, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_SKIP_PARAMS = {"self", "cls", "request", "req", "response", "res"}
_FLASK_PATH_RE = re.compile(r"<(?:[\w]+:)?(\w+)>")
_DJANGO_REGEX_GROUP_RE = re.compile(r"\(\?P<(\w+)>[^)]*\)")

_HTTP_LIBS = ("requests.", "httpx.", "aiohttp.", "urllib.request.", "urllib3.")
_HTTP_READ_VERBS = {"get", "head", "options", "urlopen"}
_PAYMENT_LIBS = ("stripe.", "braintree.", "paypalrestsdk.", "square.", "adyen.", "razorpay.")
_PAYMENT_READ_VERBS = {"retrieve", "list", "search", "find", "get"}
_EMAIL_LIBS = ("smtplib.", "django.core.mail.", "sendgrid.", "flask_mail.", "yagmail.")
_EMAIL_CALLS = {"send_mail", "sendmail", "send_email", "send_mass_mail", "send_templated_mail"}
_QUEUE_CALLS = {"delay", "apply_async", "send_task", "basic_publish", "enqueue", "enqueue_call", "enqueue_in"}
_AUTH_WRITE = {
    "set_password", "login_user", "logout_user", "create_access_token", "create_refresh_token",
    "grant_permission", "add_permission", "set_unusable_password",
}
_AUTH_WRITE_QUALIFIED = {"django.contrib.auth.login", "django.contrib.auth.logout", "jwt.encode"}
_AUTH_READ = {"check_password", "authenticate", "verify_password", "get_jwt_identity"}
_AUTH_READ_QUALIFIED = {"jwt.decode"}
_SQLA_SESSION_WRITE = {"add", "add_all", "delete", "merge", "commit", "flush", "bulk_save_objects"}
_DJANGO_ORM_WRITE = {
    "create", "update", "delete", "bulk_create", "bulk_update", "get_or_create", "update_or_create",
}
_MONGO_WRITE = {
    "insert_one", "insert_many", "update_one", "update_many", "delete_one", "delete_many",
    "replace_one", "find_one_and_update", "find_one_and_delete",
}
_FILE_WRITE_QUALIFIED = {"os.remove", "os.unlink", "os.rename", "os.makedirs", "shutil.rmtree", "shutil.move", "shutil.copy"}
_FILE_WRITE_METHODS = {"write_text", "write_bytes", "unlink", "rmdir"}
_REQUEST_CONTAINERS = {
    "request.args": "query", "request.GET": "query", "request.query_params": "query",
    "request.form": "form", "request.POST": "form", "request.data": "body",
}
# set_defaults(<key>=handler) keys that name the function a sub-command dispatches to.
_ARGPARSE_HANDLER_KWARGS = {"func", "handler", "callback", "command", "cmd"}
_DB_RECEIVER_HINT = re.compile(r"(cursor|conn|connection|session|db|engine)", re.IGNORECASE)


def module_name_for(rel: str) -> str:
    parts = rel[: -len(".py")].split("/") if rel.endswith(".py") else rel.split("/")
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


_DRF_POLICY_DECORATORS = {"permission_classes", "authentication_classes"}


def _decorator_names(node: ast.AST, imports) -> list[str]:
    """Qualified decorator names. For DRF's @permission_classes([...]) /
    @authentication_classes([...]) the listed classes are recorded instead,
    because they, not the decorator, say whether the view is public
    (`AllowAny`) or protected (`IsAuthenticated`)."""
    names: list[str] = []
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = dotted(target)
        if not name:
            continue
        if (isinstance(dec, ast.Call) and name.split(".")[-1] in _DRF_POLICY_DECORATORS and dec.args
                and isinstance(dec.args[0], (ast.List, ast.Tuple))):
            classes = [dotted(e) for e in dec.args[0].elts]
            if classes and all(classes):
                names.extend(imports.qualify(c) for c in classes)
                continue
        names.append(imports.qualify(name))
    return names


def dotted(node: ast.AST) -> str | None:
    """Render a call target as written: `a.b().c[]`. None for anything exotic."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    if isinstance(node, ast.Call):
        base = dotted(node.func)
        return f"{base}()" if base else None
    if isinstance(node, ast.Subscript):
        base = dotted(node.value)
        return f"{base}[]" if base else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "''"
    return None


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _click_default_name(func_name: str) -> str | None:
    """The name click gives a group taken from its function, or None when click
    versions disagree (8.2+ drops a `_cmd`/`_group` ending, older click keeps it)."""
    name = func_name.lower().replace("_", "-")
    _, sep, suffix = name.rpartition("-")
    return None if sep and suffix in {"command", "cmd", "group", "grp"} else name


def _possible_names(func_name: str) -> set[str]:
    """Every name click or typer may give a command named from its function."""
    name = func_name.lower().replace("_", "-")
    return {name, _click_default_name(func_name) or name.rpartition("-")[0]}


def _module_level_nodes(tree: ast.Module) -> list[ast.AST]:
    """Nodes run at module level: function and class bodies have their own
    scope, but their decorators, defaults and bases don't."""
    top: list[ast.AST] = []
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        top.append(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            stack.extend([*getattr(node, "decorator_list", []), *node.args.defaults,
                          *(d for d in node.args.kw_defaults if d)])
        elif isinstance(node, ast.ClassDef):
            stack.extend([*node.decorator_list, *node.bases, *node.keywords])
        else:
            stack.extend(ast.iter_child_nodes(node))
    return top


def _bound_at_top(top: list[ast.AST]) -> Counter[str]:
    """How often each module-level name is bound."""
    bound: Counter[str] = Counter()
    for node in top:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound[node.id] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound[node.name] += 1
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound[node.rest] += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    bound[alias.asname or alias.name.split(".")[0]] += 1
    return bound


def _rebound_names(tree: ast.Module, top: list[ast.AST], bound: Counter[str]) -> set[str]:
    """Module-level names that may not hold what their first binding put there:
    bound twice, rebound through `global`, rebound and used inside a class
    body, or defined before a star import that may replace them. A star import
    also adds `*`: a group defined in a function may shadow a name it brought in."""
    names = {name for name, count in bound.items() if count > 1}
    top_ids = {id(node) for node in top}
    star_lines = [node.lineno for node in top
                  if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            names.update(node.names)
        elif isinstance(node, ast.ClassDef):  # a field only matters if the class body also uses it
            stored: set[str] = set()
            used: set[str] = set()
            body: list[ast.AST] = list(node.body)
            while body:
                child = body.pop()
                if isinstance(child, ast.Name):
                    (stored if isinstance(child.ctx, ast.Store) else used).add(child.id)
                elif isinstance(child, (ast.Import, ast.ImportFrom)):
                    stored.update(alias.asname or alias.name.split(".")[0] for alias in child.names)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    body.extend(getattr(child, "decorator_list", []))
                else:
                    body.extend(ast.iter_child_nodes(child))
            names |= stored & used
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and id(node) in top_ids
              and star_lines and max(star_lines) > node.lineno):
            names.add(node.name)
        elif (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) in top_ids
              and star_lines and max(star_lines) > node.lineno):
            names.add(node.id)
    if star_lines:
        names.add("*")
    return names


def _local_names(func: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> set[str]:
    """Parameters of `func` and names assigned in its own scope (not in nested
    functions, lambdas or comprehensions)."""
    args = func.args
    names = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if arg}
    stack: list[ast.AST] = list(func.body) if isinstance(func.body, list) else [func.body]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif not isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            stack.extend(ast.iter_child_nodes(node))
    return names


def _attached_as_values(tree: ast.Module, up: dict[int, ast.AST], top_ids: set[int], groups: set[str],
                        roots: set[str], many_roots: bool) -> set[str]:
    """Groups that may be attached under a name not read here:
    - passed as `commands=`/`sources=`/`typer_instance=`, merged by a
      CommandCollection, or turned into a click command by typer's `get_command`;
    - kept in a list, tuple, set or dict, or looped over (`for g in (db,):
      cli.add_command(g)`), where the name isn't a function's local;
    - renamed through typer's `.info.name`;
    - for a top group, when the file may have more than one program (a group
      object made outside a class, `click.Group(...)` or `typer.Typer()`, counts
      unless it is a module-level name already known), used as any other value.
    Calling a group or reading its attributes is fine."""
    locals_of: dict[int, set[str]] = {}

    def is_local(name: ast.Name) -> bool:  # a parameter of, or assigned in, the function using it
        child: ast.AST = name
        func = up.get(id(name))
        while func is not None:
            if isinstance(func, ast.Lambda) and func.body is child:
                break
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(n is child for n in func.body):
                break  # defaults, decorators and annotations run in the enclosing scope
            child, func = func, up.get(id(func))
        if func is None:
            return False
        if id(func) not in locals_of:
            locals_of[id(func)] = _local_names(func)
        return name.id in locals_of[id(func)]

    found: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in groups):
            continue
        direct = holder = up.get(id(node))
        called_or_read = isinstance(direct, ast.Attribute) or (isinstance(direct, ast.Call) and direct.func is node)
        while isinstance(holder, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Starred)):
            holder = up.get(id(holder))
        # In a list or loop, maybe to be attached (skipped where the name is a function's local).
        listed = (holder is not direct
                  or (isinstance(direct, (ast.For, ast.AsyncFor, ast.comprehension)) and direct.iter is node)
                  ) and (id(node) in top_ids or not is_local(node))
        attached = (listed
                    or (isinstance(holder, ast.keyword) and holder.arg in {"commands", "sources", "typer_instance"}))
        merged = isinstance(holder, ast.Call) and (dotted(holder.func) or "").endswith(
            ("CommandCollection", "get_command", "get_group"))  # typer.main.get_command(app) goes elsewhere
        renamed = False  # typer reads `sub.info.name` only when the CLI is built
        if isinstance(direct, ast.Attribute) and direct.attr == "info":
            outer = up.get(id(direct))
            renamed = isinstance(direct.ctx, ast.Store) or (isinstance(outer, ast.Attribute)
                                                            and isinstance(outer.ctx, ast.Store))
        if attached or merged or renamed or (node.id in roots and many_roots and not called_or_read):
            found.add(node.id)
    return found


_REGISTRIES = {"commands", "registered_groups"}  # click's dict of sub-commands, typer's list of sub-apps
# calls that change click's dict, or typer's list, in place
_DICT_EDITS = {"pop", "popitem", "update", "setdefault", "clear", "__setitem__", "__delitem__"}
_LIST_EDITS = {"append", "extend", "insert", "remove", "pop", "clear", "__setitem__", "__delitem__"}
# builtins that only read what they are given
_READS = {"sorted", "len", "list", "set", "frozenset", "tuple", "dict", "iter", "reversed", "enumerate", "zip",
          "map", "filter", "any", "all", "print", "pprint", "str", "repr", "min", "max", "bool", "isinstance"}


def _group_aliases(tree: ast.Module, groups: set[str]) -> dict[str, str]:
    """Names assigned a group (`p = db`), mapped to that group."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets, value = [node.target], node.value
        else:
            continue
        if isinstance(value, ast.Name) and value.id in groups:
            aliases.update({t.id: value.id for t in targets if isinstance(t, ast.Name) and t.id not in groups})
    return aliases


def _dict_value(node: ast.AST) -> bool:
    """A dict literal or comprehension, or a `dict()`/`OrderedDict()`-like call, maybe behind `or`."""
    if isinstance(node, ast.BoolOp):
        return any(_dict_value(value) for value in node.values)
    if isinstance(node, ast.IfExp):
        return _dict_value(node.body) or _dict_value(node.orelse)
    return isinstance(node, (ast.Dict, ast.DictComp)) or (
        isinstance(node, ast.Call) and (dotted(node.func) or "").lower().endswith("dict"))


def _enclosing(node: ast.AST, up: dict[int, ast.AST], kind: type | tuple[type, ...]) -> ast.AST | None:
    owner = up.get(id(node))
    while owner is not None and not isinstance(owner, kind):
        owner = up.get(id(owner))
    return owner


def _only_reads(call: ast.Call) -> bool:
    """`sorted(x)`, `", ".join(x)`, `click.echo(x)`, `get_close_matches(n, x)` and the like."""
    name = dotted(call.func) or ""
    return name in _READS or name.rpartition(".")[2] in {
        "join", "echo", "secho", "print", "pprint", "get_close_matches", "copy", "deepcopy",
        "debug", "info", "warning", "error", "exception", "log"}


_GROUP_CLASSES = {"click.Group", "click.core.Group", "click.MultiCommand", "click.core.MultiCommand",
                  "click.CommandCollection", "click.core.CommandCollection", "typer.core.TyperGroup"}


_ROOT_MODULES = {"click", "cloup", "asyncclick", "rich_click"}  # `@cloup.group()` makes a program too
_CLICK_FAMILY = ("click.", "click_", "cloup.", "typer.", "flask.", "rich_click.", "asyncclick.")  # click_aliases, ...


def _group_class_name(qualified: str) -> bool:
    """A group class from the click family: `click.Group`, `cloup.Group`,
    `click_default_group.DefaultGroup`, `flask.cli.FlaskGroup`, ... (not an `OptionGroup`)."""
    return qualified in _GROUP_CLASSES or (
        qualified.startswith(_CLICK_FAMILY) and qualified.endswith(("Group", "MultiCommand", "CommandCollection"))
        and not qualified.endswith("OptionGroup"))


def _class_kinds(tree: ast.Module, imports: "_Imports") -> tuple[set[str], set[str]]:
    """Classes defined here that are click groups (built on a click-family group
    class, maybe through other classes here), and those that may be: also any
    built on an unseen class from the click family or named like a group, and
    the mixins those are made from.
    `object`, `threading.Thread`, `pydantic.BaseModel` and the like are neither."""
    classes = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    groups: set[str] = set()
    maybe: set[str] = set()
    grew = True
    while grew:
        grew = False
        for name, node in classes.items():
            bases = [dotted(base) or "" for base in node.bases]
            is_group = any(_group_class_name(imports.qualify(b)) or b in groups for b in bases)
            may_be = is_group or any(b in maybe or (b not in classes and (
                imports.qualify(b).startswith(_CLICK_FAMILY) or b.endswith("Group"))) for b in bases)
            if (is_group and name not in groups) or (may_be and name not in maybe):
                groups |= {name} if is_group else set()
                maybe |= {name} if may_be else set()
                grew = True
    mixins: set[str] = set()  # classes here that a maybe-group is made from: part of one, without spreading
    todo = list(maybe)
    while todo:
        for base in classes[todo.pop()].bases:
            if (name := dotted(base)) in classes and name not in maybe | mixins:
                mixins.add(name)
                todo.append(name)
    return groups, maybe | mixins


def _registry_edited_by_hand(tree: ast.Module, up: dict[int, ast.AST], groups: set[str],
                             maybe_group_classes: set[str]) -> bool:
    """Whether this file changes a group's sub-commands by hand anywhere: stores
    into, deletes from or `pop`s/`update`s a `.commands` dict (through any
    name), gives a known group any new one or anything a new dict, touches typer's `.registered_groups` beyond
    a size check, or keeps a known group's dict under another name or hands it
    to a function. Any group's children may then be named other than declared.
    Reads (`sorted(cli.commands)`, `.get(...)`, a loop, `", ".join(...)`),
    `cli.commands["x"].hidden = True`, other objects' `.commands` lists, the
    own `self.commands` of a class that can't be a group, and a group class
    filling its own in `__init__` are fine."""
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and dotted(node.func) in {"setattr", "delattr"} and len(node.args) > 1
                and isinstance(node.args[0], ast.Name) and node.args[0].id in groups
                and _str_const(node.args[1]) in {None, *_REGISTRIES}):
            return True
        if not (isinstance(node, ast.Attribute) and node.attr in _REGISTRIES):
            continue
        own = isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}
        owner = _enclosing(node, up, ast.ClassDef)
        if own and owner is not None and owner.name not in maybe_group_classes:
            continue  # a plain class's own registry, not a group's
        known = own or (isinstance(node.value, ast.Name) and node.value.id in groups)
        typer = node.attr == "registered_groups"
        holder = up.get(id(node))
        if not isinstance(node.ctx, ast.Load):  # the whole registry replaced or deleted
            method = _enclosing(node, up, (ast.FunctionDef, ast.AsyncFunctionDef))
            if own and isinstance(node.ctx, ast.Store) and method is not None and method.name == "__init__":
                continue  # a group class setting up its own (`commands or OrderedDict()`)
            if (typer or known or isinstance(node.ctx, ast.Del) or isinstance(holder, ast.AugAssign)
                    or (isinstance(holder, (ast.Assign, ast.AnnAssign)) and _dict_value(holder.value))):
                return True
            continue
        if isinstance(holder, ast.Subscript) and holder.value is node:
            outer = up.get(id(holder))  # also `app.registered_groups[0].name = "x"`
            if not isinstance(holder.ctx, ast.Load) or (
                    isinstance(outer, ast.Attribute) and outer.attr in {"name", "typer_instance"}
                    and not isinstance(outer.ctx, ast.Load)):
                return True
        elif isinstance(holder, ast.Attribute) and holder.value is node:
            call = up.get(id(holder))
            if (isinstance(call, ast.Call) and call.func is holder
                    and holder.attr in (_LIST_EDITS if typer else _DICT_EDITS)):
                return True
        if typer and not (isinstance(holder, (ast.Compare, ast.UnaryOp))
                          or (isinstance(holder, ast.Call) and dotted(holder.func) in {"len", "bool"})
                          or (isinstance(holder, (ast.If, ast.While, ast.IfExp)) and holder.test is node)):
            return True  # typer's sub-app infos: anything but a size check may rename one
        if known and not typer and (
                (isinstance(holder, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.withitem, ast.keyword)))
                or (isinstance(holder, ast.Call) and node in holder.args and not _only_reads(holder))):
            return True  # the dict itself kept or handed on, to be changed elsewhere
    return False


def _passes_names_through(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """An `add_command(self, cmd, name=None)` override whose every call to the
    base `add_command` gets `cmd` and `name` untouched (it may still trim
    help text); `*args, **kwargs` passed on as they came count too."""
    args = func.args
    params = [arg.arg for arg in args.args[1:3]]
    calls = 0
    for node in ast.walk(func):
        if isinstance(node, ast.Name) and node.id in params and not isinstance(node.ctx, ast.Load):
            return False
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and params
                and node.value.id == params[0] and node.attr == "name" and not isinstance(node.ctx, ast.Load)):
            return False
        if not (isinstance(node, ast.Call) and (dotted(node.func) or "").endswith(".add_command")):
            continue
        given = list(node.args)
        if dotted(node.func) != "super().add_command":  # `click.Group.add_command(self, cmd, name)`
            if not (given and isinstance(given[0], ast.Name) and given[0].id == "self"):
                continue
            given = given[1:]
        names = [a.id if isinstance(a, ast.Name) else None for a in given]
        names += [k.value.id if isinstance(k.value, ast.Name) else None for k in node.keywords if k.arg in {"cmd", "name"}]
        forwarded = (args.vararg and args.kwarg and len(given) == 1 and isinstance(given[0], ast.Starred)
                     and isinstance(given[0].value, ast.Name) and given[0].value.id == args.vararg.arg
                     and [k.arg for k in node.keywords] == [None]
                     and isinstance(node.keywords[0].value, ast.Name)
                     and node.keywords[0].value.id == args.kwarg.arg)
        if names != params and not forwarded:
            return False
        calls += 1
    return calls > 0 and (len(params) == 2 or bool(args.vararg and args.kwarg))


def _renaming_group_class(tree: ast.Module, maybe_group_classes: set[str]) -> bool:
    """Whether a class here defines `add_command` other than to pass the name
    on (a mixin counts), or, being or maybe being a group class, overrides the
    `command` or `group` method: its groups may register children under other
    names. A `command` property of a plain class is something else."""
    return any(isinstance(node, ast.ClassDef) and any(
        isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef))
        and ((func.name == "add_command" and not _passes_names_through(func))
             or (func.name in {"command", "group"} and node.name in maybe_group_classes
                 and not any(dotted(dec) in {"property", "cached_property", "functools.cached_property"}
                             for dec in func.decorator_list)))
        for func in node.body) for node in ast.walk(tree))


def _str_template(node: ast.AST | None) -> str | None:
    """A string literal, or an f-string with each `{...}` part shown as `{}`
    (keeps the scheme and host of f"https://api.example.com/{path}")."""
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values)
    # "https://host/path?x={}".format(...)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _str_const(node.func.value)
    return _str_const(node)


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node)  # type: ignore[arg-type]
    return doc.strip().splitlines()[0].strip() if doc and doc.strip() else ""


def _segments(name: str) -> list[str]:
    return [s.rstrip("()[]") for s in name.split(".")]


class _Imports:
    def __init__(self, module_name: str, is_package: bool):
        self.module_name = module_name
        self.is_package = is_package
        self.map: dict[str, str] = {}

    def _resolve_relative(self, level: int, module: str | None) -> str:
        package = self.module_name.split(".") if self.is_package else self.module_name.split(".")[:-1]
        if level > 1:
            package = package[: len(package) - (level - 1)]
        base = ".".join(p for p in package if p)
        if module:
            return f"{base}.{module}" if base else module
        return base

    def add(self, node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    self.map[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    self.map[head] = head
            return
        source = self._resolve_relative(node.level, node.module) if node.level else (node.module or "")
        for alias in node.names:
            if alias.name == "*":
                continue
            target = f"{source}.{alias.name}" if source else alias.name
            self.map[alias.asname or alias.name] = target

    def qualify(self, name: str) -> str:
        """`post` -> `requests.post` if `from requests import post`."""
        head, _, rest = name.partition(".")
        target = self.map.get(head.rstrip("()[]"))
        if target is None:
            return name
        suffix = head[len(head.rstrip("()[]")):]
        return f"{target}{suffix}.{rest}" if rest else f"{target}{suffix}"


def classify_call(call: ast.Call, name: str, imports: _Imports) -> SideEffect | None:
    """Tag one call site with a side-effect kind, or None if it has none we can see."""
    qualified = imports.qualify(name)
    segs = _segments(qualified)
    last = segs[-1]
    receiver = ".".join(segs[:-1])
    line = call.lineno

    def effect(kind: str, op: str, detail: str | None = "", verb: str | None = None) -> SideEffect:
        return SideEffect(kind=kind, op=op, call=qualified, line=line, detail=detail or "",
                          verb=verb if verb is not None else qualified.split(".")[-1].rstrip("()[]"))

    if qualified.startswith(_PAYMENT_LIBS):
        return effect("payment", "read" if last in _PAYMENT_READ_VERBS else "write", segs[0])

    if qualified.startswith(_EMAIL_LIBS) or last in _EMAIL_CALLS or (last == "send" and "mail" in receiver.lower()):
        return effect("email", "write")

    if last in _QUEUE_CALLS or (last == "send_message" and re.search(r"sqs|queue", receiver, re.I)):
        return effect("queue", "write", receiver.split(".")[-1] if last in {"delay", "apply_async"} else "")

    if qualified.startswith(_HTTP_LIBS):
        url = _str_template(call.args[0]) if call.args else None
        if last == "request" and call.args:
            verb = (_str_const(call.args[0]) or "").lower()
            url = _str_const(call.args[1]) if len(call.args) > 1 else None
            op = "read" if verb in _HTTP_READ_VERBS else ("write" if verb else "unknown")
        else:
            op = "read" if last in _HTTP_READ_VERBS else ("write" if last in HTTP_METHODS else "unknown")
        return effect("http_out", op, url or "")

    if qualified in _AUTH_WRITE_QUALIFIED or last in _AUTH_WRITE:
        return effect("auth", "write")
    if qualified in _AUTH_READ_QUALIFIED or last in _AUTH_READ:
        return effect("auth", "read")

    # Django ORM: Model.objects.<op>(...)
    if "objects" in segs:
        idx = segs.index("objects")
        model = segs[idx - 1] if idx > 0 else ""
        ops = segs[idx + 1:]
        op = "write" if any(o in _DJANGO_ORM_WRITE for o in ops) else "read"
        return effect("db", op, model)
    # SQLAlchemy session / Flask-SQLAlchemy
    if "session" in segs and last in _SQLA_SESSION_WRITE:
        return effect("db", "write")
    if "session" in segs and last in {"query", "get", "scalars", "scalar"}:
        return effect("db", "read", _str_const(call.args[0]) or (dotted(call.args[0]) or "") if call.args else "")
    if "query" in segs and segs.index("query") > 0:
        model = segs[segs.index("query") - 1]
        return effect("db", "read", "" if model == "session" else model)
    if last in _MONGO_WRITE:
        return effect("db", "write", segs[-2] if len(segs) > 1 else "")
    if last in {"execute", "executemany"} and _DB_RECEIVER_HINT.search(receiver):
        sql = _str_template(call.args[0]) if call.args else None
        parsed = sql_effect(sql) if sql else None
        if parsed:
            return effect("db", parsed[0], parsed[1], verb=parsed[2])
        return effect("db", "unknown")
    if last in {"save", "delete"} and receiver and call.args == [] and not receiver.startswith(("self", "os", "Path")):
        owner = receiver.split(".")[-1]
        return effect("db", "write", owner if owner[:1].isupper() else "")

    # Files
    if qualified == "open" or last == "open" and receiver in {"io", "builtins"}:
        mode = _str_const(call.args[1]) if len(call.args) > 1 else None
        for kw in call.keywords:
            if kw.arg == "mode":
                mode = _str_const(kw.value)
        if mode and any(c in mode for c in "wax+"):
            return effect("file", "write", _str_const(call.args[0]) if call.args else "")
        return None
    if qualified in _FILE_WRITE_QUALIFIED or (last in _FILE_WRITE_METHODS and receiver):
        return effect("file", "write")

    return None


class _FunctionVisitor(ast.NodeVisitor):
    """Collect calls inside one function body, including nested defs/lambdas."""

    def __init__(self, imports: _Imports):
        self.imports = imports
        self.calls: set[str] = set()
        self.effects: list[SideEffect] = []
        self.request_methods: set[str] = set()
        self.request_params: dict[str, Param] = {}
        self.call_sites: dict[str, int] = {}
        self.branches: list[MethodBranch] = []
        self._chained: set[int] = set()

    def visit_Call(self, node: ast.Call) -> None:
        name = dotted(node.func)
        if name:
            qualified_name = self.imports.qualify(name)
            self.calls.add(qualified_name)
            self.call_sites.setdefault(qualified_name, node.lineno)
            # `Order.query.filter_by(...).all()`: tag only the outermost call of a
            # chain that matches a rule, so one statement doesn't count as several
            # side effects -- but fall through to inner calls when the outer one
            # (`.first()` on `session.execute(...)`) matches nothing.
            effect = None
            if id(node) not in self._chained:
                effect = classify_call(node, name, self.imports)
                if effect:
                    self.effects.append(effect)
            suppress_inner = effect is not None or id(node) in self._chained
            inner = node.func.value if suppress_inner and isinstance(node.func, ast.Attribute) else None
            while isinstance(inner, (ast.Call, ast.Attribute, ast.Subscript)):
                if isinstance(inner, ast.Call):
                    self._chained.add(id(inner))
                    inner = inner.func
                else:
                    inner = inner.value
            self._request_param(node, name)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # request.args["x"] / request.POST["x"] -> required input
        container = dotted(node.value) or ""
        key = _str_const(node.slice)
        location = _REQUEST_CONTAINERS.get(container)
        if location and key and key not in self.request_params:
            self.request_params[key] = Param(name=key, required=True, location=location)
        self.generic_visit(node)

    def _request_param(self, node: ast.Call, name: str) -> None:
        # request.args.get("x") / request.GET.get("x", default) -> optional input
        container, _, method = name.rpartition(".")
        location = _REQUEST_CONTAINERS.get(container)
        if location and method in {"get", "getlist"} and node.args:
            key = _str_const(node.args[0])
            if key and key not in self.request_params:
                self.request_params[key] = Param(name=key, required=False, location=location)

    def visit_If(self, node: ast.If) -> None:
        # `if request.method == "POST":` -> the body only runs for POST.
        test = node.test
        # Flask-WTF: `if form.validate_on_submit():` only passes on a POST.
        if isinstance(test, ast.Call) and (dotted(test.func) or "").endswith(".validate_on_submit") and node.body:
            start, end = node.body[0].lineno, node.body[-1].end_lineno or node.body[-1].lineno
            self.branches.append(MethodBranch(method="POST", start=start, end=end))
            self.request_methods.add("POST")
        elif isinstance(test, ast.Compare) and dotted(test.left) == "request.method" and node.body \
                and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.In)):
            comp = test.comparators[0]
            values = comp.elts if isinstance(comp, (ast.Tuple, ast.List, ast.Set)) else [comp]
            start, end = node.body[0].lineno, node.body[-1].end_lineno or node.body[-1].lineno
            for v in values:
                s = _str_const(v)
                if s:
                    self.branches.append(MethodBranch(method=s.upper(), start=start, end=end))
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        # Django function views branching on `request.method == "POST"`.
        if dotted(node.left) == "request.method":
            for comp in node.comparators:
                values = comp.elts if isinstance(comp, (ast.Tuple, ast.List, ast.Set)) else [comp]
                for v in values:
                    s = _str_const(v)
                    if s:
                        self.request_methods.add(s.upper())
        self.generic_visit(node)


def _params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[Param]:
    args = func.args
    positional = args.posonlyargs + args.args
    defaults: list[ast.AST | None] = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    pairs = list(zip(positional, defaults)) + list(zip(args.kwonlyargs, args.kw_defaults))
    params = []
    for arg, default in pairs:
        if arg.arg in _SKIP_PARAMS:
            continue
        if isinstance(default, ast.Call) and (dotted(default.func) or "").split(".")[-1] == "Depends":
            continue  # FastAPI dependency injection, not a caller-supplied input
        params.append(
            Param(
                name=arg.arg,
                type=ast.unparse(arg.annotation) if arg.annotation is not None else None,
                required=default is None,
            )
        )
    return params


def _argparse_param(call: ast.Call) -> Param | None:
    """One `add_argument()` call, named and typed as the handler sees it on
    `args`. None if it stores nothing or its name isn't a literal."""
    kwargs = {kw.arg: kw.value for kw in call.keywords if getattr(kw.value, "value", ...) is not None}  # x=None is unset
    # "store_true", or argparse.BooleanOptionalAction -> "BooleanOptionalAction"
    action, nargs = (_str_const(v) or (dotted(v) or "").split(".")[-1] for v in (kwargs.get("action"), kwargs.get("nargs")))
    flags = [_str_const(a) for a in call.args]
    if action in {"help", "version"}:
        return None
    if "dest" in kwargs:
        name, positional = _str_const(kwargs["dest"]), not flags
    elif flags and None not in flags:
        name = next((f for f in flags if f.startswith("--")), flags[0])
        positional = not name.startswith("-")
        if not positional:
            name = name.lstrip("-").replace("-", "_")
    else:
        name = None
    if not name:
        return None

    if action in {"store_true", "store_false", "BooleanOptionalAction"}:
        type_ = "bool"
    elif action == "count":
        type_ = "int"
    elif action in {"store_const", "append_const"}:
        type_ = None
    else:
        convert = kwargs.get("type")
        type_ = dotted(convert) if isinstance(convert, (ast.Name, ast.Attribute)) else None  # a lambda, FileType("r"), ...
        if convert is None:
            type_ = "str"
        if action in {"append", "extend"} or ("nargs" in kwargs and nargs not in {"?", "OPTIONAL"}):
            type_ = f"list[{type_ or 'Any'}]"
    if positional:
        required = nargs not in {"?", "*", "...", "OPTIONAL", "ZERO_OR_MORE", "REMAINDER"}
    else:
        required = getattr(kwargs.get("required"), "value", False) is True
    return Param(name=name, type=type_, required=required)


_REQUIRE_DECORATORS = {"require_GET": {"GET"}, "require_POST": {"POST"}, "require_safe": {"GET", "HEAD"}}


def _view_decorator_methods(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Methods pinned by Django's require_* decorators or DRF's @api_view([...])."""
    methods: set[str] = set()
    for dec in func.decorator_list:
        call = dec if isinstance(dec, ast.Call) else None
        last = (dotted(call.func if call else dec) or "").split(".")[-1]
        if last in _REQUIRE_DECORATORS:
            methods |= _REQUIRE_DECORATORS[last]
        elif last in {"require_http_methods", "api_view"} and call and call.args:
            arg = call.args[0]
            if isinstance(arg, (ast.List, ast.Tuple)):
                methods |= {m.upper() for m in (_str_const(e) for e in arg.elts) if m}
    return methods


def normalize_path(raw: str) -> str:
    path = _FLASK_PATH_RE.sub(r"{\1}", raw)
    return path if path.startswith("/") else "/" + path


def django_route(raw: str, regex: bool) -> str:
    if regex:
        raw = _DJANGO_REGEX_GROUP_RE.sub(r"<\1>", raw).lstrip("^").rstrip("$")
    return _FLASK_PATH_RE.sub(r"{\1}", raw)


def join_route(prefix: str, route: str) -> str:
    joined = prefix.rstrip("/") + "/" + route.lstrip("/") if prefix else route
    return joined if joined.startswith("/") else "/" + joined


class PythonAnalyzer:
    languages = ("python",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        name = module_name_for(source.rel)
        module = Module(path=source.rel, language="python", name=name, lines=text.count("\n") + (0 if text.endswith("\n") or not text else 1))
        result = FileResult(module=module)
        try:
            tree = ast.parse(text, filename=source.rel)
        except (SyntaxError, ValueError) as exc:
            module.parse_error = f"{type(exc).__name__}: {exc}"
            return result

        imports = _Imports(name, source.rel.endswith("__init__.py"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.add(node)
        module.imports = dict(sorted(imports.map.items()))
        result.frameworks |= self._frameworks(imports)

        prefixes = self._router_prefixes(tree, imports)
        groups = self._cli_group_paths(tree, imports)
        result.mounts.extend(self._include_router_mounts(tree, source.rel, imports, prefixes))

        def add_function(node: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str) -> None:
            visitor = _FunctionVisitor(imports)
            for stmt in node.body:
                visitor.visit(stmt)
            http_methods = set(visitor.request_methods)
            if http_methods:
                http_methods.add("GET")  # the non-POST branch of `if request.method == "POST"`
            http_methods |= _view_decorator_methods(node)
            module.functions.append(
                Function(
                    qualname=qualname,
                    line=node.lineno,
                    end_line=node.end_lineno or node.lineno,
                    params=_params(node) + [p for n, p in sorted(visitor.request_params.items())
                                            if n not in {a.arg for a in node.args.args + node.args.kwonlyargs}],
                    decorators=_decorator_names(node, imports),
                    calls=sorted(visitor.calls),
                    side_effects=sorted(visitor.effects, key=lambda e: (e.line, e.kind, e.call)),
                    docstring=_first_doc_line(node),
                    is_async=isinstance(node, ast.AsyncFunctionDef),
                    http_methods=sorted(http_methods),
                    call_sites=dict(sorted(visitor.call_sites.items())),
                    method_branches=sorted(visitor.branches, key=lambda b: (b.start, b.method)),
                )
            )
            result.entry_points.extend(self._decorator_entry_points(node, qualname, source.rel, imports, prefixes, groups))

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add_function(node, node.name)
            elif isinstance(node, ast.ClassDef):
                methods = []
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods.append(item.name)
                        add_function(item, f"{node.name}.{item.name}")
                bases = [imports.qualify(b) for b in (dotted(b) for b in node.bases) if b]
                module.classes.append(
                    Class(name=node.name, line=node.lineno, bases=bases, methods=methods, docstring=_first_doc_line(node))
                )
                if "/management/commands/" in f"/{source.rel}" and node.name == "Command" and "handle" in methods:
                    command = source.rel.rsplit("/", 1)[-1][: -len(".py")]
                    result.entry_points.append(
                        EntryPoint(
                            kind="cli_command", framework="django", handler=f"{source.rel}::Command.handle",
                            file=source.rel, line=node.lineno, name=f"manage.py {command}",
                        )
                    )
                    result.frameworks.add("django")

        if source.rel.endswith("urls.py"):
            eps, mounts = self._django_urls(tree, source.rel, imports)
            result.entry_points.extend(eps)
            result.mounts.extend(mounts)
            if eps or mounts:
                result.frameworks.add("django")

        call_eps = self._call_entry_points(tree, source.rel, imports, prefixes)
        if any(ep.framework == "flask" for ep in call_eps):
            result.frameworks.add("flask")
        result.entry_points.extend(call_eps)
        return result

    # -- frameworks ---------------------------------------------------------

    @staticmethod
    def _frameworks(imports: _Imports) -> set[str]:
        found = set()
        targets = set(imports.map.values())
        for fw in ("flask", "fastapi", "django", "celery", "click", "typer", "apscheduler"):
            if any(t == fw or t.startswith(fw + ".") for t in targets):
                found.add(fw)
        if "flask" not in found and any(t.startswith("flask_") for t in targets):
            found.add("flask")
        return found

    @staticmethod
    def _router_prefixes(tree: ast.Module, imports: _Imports) -> dict[str, str]:
        """`bp = Blueprint(..., url_prefix="/api")` / `router = APIRouter(prefix="/api")`."""
        prefixes: dict[str, str] = {}
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and len(node.targets) == 1):
                continue
            target = node.targets[0]
            ctor = imports.qualify(dotted(node.value.func) or "").split(".")[-1]
            if not isinstance(target, ast.Name) or ctor not in {"Blueprint", "APIRouter"}:
                continue
            for kw in node.value.keywords:
                if kw.arg in {"url_prefix", "prefix"} and _str_const(kw.value):
                    prefixes[target.id] = _str_const(kw.value) or ""
        return prefixes

    @staticmethod
    def _cli_group_paths(tree: ast.Module, imports: _Imports) -> dict[str, list[str]]:
        """Command path of each click group / typer app defined in this file:
        `@cli.group("apps")` and `app.add_typer(sub, name="apps")` nest under
        their parent, while `@click.group()` and an un-added `typer.Typer()`
        are the program itself.

        Only this file is read, so a group whose name could change in a way not
        read here is left out and its commands keep `cli <name>`: a name from a
        variable or `**kwargs`, a module-level name bound more than once, a group
        attached by hand (`add_command`, a loop, `commands=[...]`), a group that
        a same-named sibling may replace, a name that differs between
        click/typer versions, or any group in a file that edits `.commands` by
        hand or defines a group class that may rename what it adds. Cross-file renames aren't seen
        yet: a group that another file re-attaches or renames
        (`root.add_command(apps, "x")`) keeps the name declared here for now."""
        if not any(t.startswith(("click", "typer")) for t in imports.map.values()):
            return {}
        unknown = object()  # a parent or name we can't resolve
        parents: dict[str, list[tuple[object, object]]] = {}  # variable -> [(parent variable or None, name)]
        # parent variable -> [(owner, name or unknown)] for every child it may hold: two
        # children with the same name on one parent replace each other
        claims: dict[str, list[tuple[object, object]]] = {}

        def claim(parent: str, owner: object, names: object) -> None:
            for name in names if isinstance(names, set) else {names}:
                claims.setdefault(parent, []).append((owner, name))
        typers: dict[str, object] = {}  # module-level typer.Typer() variable -> its literal name, None, or unknown
        top = _module_level_nodes(tree)
        top_ids = {id(node) for node in top}
        top_bound = _bound_at_top(top)
        ambiguous = _rebound_names(tree, top, top_bound)  # names whose group may not be the one read here
        click_decorators = {node.targets[0].id for node in top if isinstance(node, ast.Assign)
                            and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                            and isinstance(node.value, ast.Call)
                            and imports.qualify(dotted(node.value.func) or "").startswith("click.")}

        up = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        declared: dict[str, list[object]] = {}  # decorated function -> names it may register under
        group_classes, maybe_group_classes = _class_kinds(tree, imports)
        built_roots: set[str] = set()  # module-level `cli = click.Group()` and the like
        added: set[str] = set()  # names handed to some `add_command`

        def literal(node: ast.AST | None) -> object:
            if node is None or (isinstance(node, ast.Constant) and node.value is None):
                return None
            return _str_const(node) or unknown

        def is_click(dec: ast.AST) -> bool:
            raw = dotted(dec.func if isinstance(dec, ast.Call) else dec) or ""
            return raw in click_decorators or imports.qualify(raw).startswith(
                (*(m + "." for m in _ROOT_MODULES), "click_option_group."))  # options and context, never a rename

        # 1. Groups from decorators, and module-level typer apps.
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for index, dec in enumerate(node.decorator_list):
                    call = dec if isinstance(dec, ast.Call) else None
                    raw = dotted(call.func if call else dec) or ""
                    kind = imports.qualify(raw).split(".")[-1]
                    receiver = raw.rpartition(".")[0]
                    if kind in {"command", "group"}:  # the name it registers under, for clashes
                        pos = call.args[0] if call and call.args else None
                        kw = next((k.value for k in call.keywords if k.arg == "name"), None) if call else None
                        name = literal(pos if pos is not None else kw)
                        if name is None:  # a wrapper below is taken to keep __name__ (functools.wraps)
                            kwargs = call and any(k.arg is None for k in call.keywords)
                            name = unknown if kwargs else _possible_names(node.name)
                        declared.setdefault(node.name, []).append(name)
                        if kind == "command" and receiver and imports.qualify(receiver) not in {*_ROOT_MODULES, "typer"}:
                            claim(receiver, id(dec), name)
                    if kind != "group" or imports.qualify(receiver).startswith("click_option_group"):
                        continue  # `@optgroup.group("Server")` groups options, not commands
                    if id(node) not in top_ids and (top_bound[node.name] or "*" in ambiguous):
                        ambiguous.add(node.name)  # a group in a function or class may shadow a module-level name
                    if (imports.qualify(receiver) in _ROOT_MODULES if receiver
                            else imports.qualify(raw).startswith(tuple(m + "." for m in _ROOT_MODULES))):
                        parents.setdefault(node.name, []).append((None, None))
                        continue
                    if not receiver:  # a project helper named `group`: its parent isn't known
                        parents.setdefault(node.name, []).append((unknown, unknown))
                        continue
                    pos = call.args[0] if call and call.args else None
                    kw = next((k.value for k in call.keywords if k.arg == "name"), None) if call else None
                    name = literal(pos if pos is not None else kw)
                    if pos is None and kw is None and call and any(k.arg is None for k in call.keywords):
                        name = unknown  # no explicit name, so `**kwargs` may carry one
                    if name is None:  # named from the function, unless a wrapper below may change __name__
                        wrapped = not all(is_click(below) for below in node.decorator_list[index + 1:])
                        name = unknown if wrapped else _click_default_name(node.name) or unknown
                        claim(receiver, node.name, _possible_names(node.name))  # as for a command
                    else:
                        claim(receiver, node.name, name)
                    parents.setdefault(node.name, []).append((receiver, name))
            elif (id(node) in top_ids and isinstance(node, (ast.Assign, ast.AnnAssign))
                  and isinstance(target := node.targets[0] if isinstance(node, ast.Assign) else node.target, ast.Name)
                  and (isinstance(node, ast.AnnAssign) or len(node.targets) == 1)
                  and isinstance(node.value, ast.Call)
                  and imports.qualify(dotted(node.value.func) or "") in {"typer.Typer", "typer.main.Typer"}):
                typers[target.id] = literal(next((k.value for k in node.value.keywords if k.arg == "name"), None))
            elif (id(node) in top_ids and isinstance(node, (ast.Assign, ast.AnnAssign))
                  and isinstance(target := node.targets[0] if isinstance(node, ast.Assign) else node.target, ast.Name)
                  and (isinstance(node, ast.AnnAssign) or len(node.targets) == 1)
                  and isinstance(node.value, ast.Call)
                  and (_group_class_name(imports.qualify(dotted(node.value.func) or ""))
                       or dotted(node.value.func) in group_classes)):
                parents.setdefault(target.id, []).append((None, None))  # `cli = click.Group()`: a program of its own
                built_roots.add(target.id)
        # 2. typer < 0.14 also took a name from sub.callback(...); read before add_typer below.
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "callback"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in typers
                    and (node.args or any(k.arg in {"name", None} for k in node.keywords))):
                typers[node.func.value.id] = unknown
        aliases = _group_aliases(tree, set(parents) | set(typers))
        built_names: dict[str, object] = {}  # `version = click.Command("version", ...)` -> "version"
        for node in top:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Call)
                    and imports.qualify(dotted(node.value.func) or "").startswith("click.")):
                given = node.value.args[0] if node.value.args else next(
                    (k.value for k in node.value.keywords if k.arg == "name"), None)
                built_names[node.targets[0].id] = _str_const(given) or unknown
        # 3. Groups attached by a call: add_command isn't followed, add_typer is.
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr == "add_command":
                cmd = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "cmd"), None)
                if isinstance(cmd, ast.Name):
                    ambiguous.add(cmd.id)
                    added.add(cmd.id)
                given = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords
                                                                      if k.arg == "name"), None)
                name = literal(given)
                if given is None and any(k.arg is None for k in node.keywords):
                    name = unknown
                elif name is None:  # its own name: as declared here, an import's is often its variable's
                    if isinstance(cmd, ast.Name):
                        known = declared.get(cmd.id) or (
                            [_possible_names(cmd.id)] if cmd.id in imports.map
                            else [built_names.get(cmd.id, unknown) if id(node) in top_ids and top_bound[cmd.id] == 1
                                  else unknown])
                    elif isinstance(cmd, ast.Attribute):  # `module.deploy`: likely named after itself
                        known = [_possible_names(cmd.attr)]
                    else:
                        known = [unknown]
                    name = unknown if unknown in known else set().union(*({n} if isinstance(n, str) else n
                                                                           for n in known))
                if receiver := dotted(node.func.value):
                    claim(receiver, id(node), name)
            elif node.func.attr == "add_typer" and node.args and isinstance(node.args[0], ast.Name):
                var = node.args[0].id
                if var not in typers:
                    continue
                if id(node) not in top_ids:  # inside a function or class, `var` may be a local
                    parents.setdefault(var, []).append((unknown, unknown))
                    continue
                kw = next((k for k in node.keywords if k.arg == "name"), None)
                if kw or any(k.arg is None for k in node.keywords):
                    # add_typer(name=) wins over Typer(name=); name=None merges the
                    # commands into the parent, and `**kwargs` may carry a name
                    name = literal(kw.value) if kw else unknown
                else:
                    name = typers[var]
                parents.setdefault(var, []).append((dotted(node.func.value) or unknown,
                                                    unknown if name is None else name))
                if receiver := dotted(node.func.value):
                    claim(receiver, var, unknown if name is None else name)
        for var in typers:
            parents.setdefault(var, [(None, None)])
        for alias, group in aliases.items():  # `p = db; p.add_command(x, "schema")` adds to db
            claims.setdefault(group, []).extend(claims.get(alias, []))
        for var, links in parents.items():  # another child of the same parent may take this name
            if len(links) == 1 and isinstance(links[0][0], str):
                parent, name = links[0]
                if any(owner != var and other in {name, unknown} for owner, other in claims.get(parent, [])):
                    ambiguous.add(var)
        if (_registry_edited_by_hand(tree, up, set(parents) | set(aliases), maybe_group_classes)
                or _renaming_group_class(tree, maybe_group_classes)):  # any group's children may differ
            ambiguous |= {var for var, links in parents.items() if links != [(None, None)]}
        roots = {var for var, links in parents.items() if links == [(None, None)]}
        # Programs in this file: roots not added under another group, plus group objects made other than as
        # module-level names (`ns.main = click.Group()`, one in a function or a plain class); ones a group
        # class makes are its own (dynamic) commands.
        made = sum(1 for node in ast.walk(tree) if isinstance(node, ast.Call)
                   and (_group_class_name(imports.qualify(dotted(node.func) or "")) or dotted(node.func) in group_classes
                        or imports.qualify(dotted(node.func) or "") in {"typer.Typer", "typer.main.Typer"})
                   and getattr(_enclosing(node, up, ast.ClassDef), "name", None) not in maybe_group_classes)
        named = len(set(typers) | built_roots)  # made at module level under a name: in `parents` already
        programs = len(roots - added) + made - named
        ambiguous |= _attached_as_values(tree, up, top_ids, set(parents), roots, programs > 1)

        # 4. Walk each chain child-first, without recursion: chains can be deep.
        paths: dict[str, list[str] | None] = {}
        for var in parents:
            chain: list[str] = []
            cur = var
            while cur not in paths:
                links = parents.get(cur)
                if cur in chain or not links or len(set(links)) > 1 or cur in ambiguous:
                    paths[cur] = None
                    break
                parent, name = links[0]
                if parent is None:
                    paths[cur] = []
                    break
                if not isinstance(parent, str) or not isinstance(name, str):
                    paths[cur] = None
                    break
                chain.append(cur)
                cur = parent
            base = paths[cur]
            for child in reversed(chain):
                base = None if base is None else [*base, parents[child][0][1]]
                paths[child] = base
        return {var: path for var, path in paths.items() if path is not None}

    @staticmethod
    def _include_router_mounts(tree: ast.Module, rel: str, imports: _Imports, own: dict[str, str]) -> list[Mount]:
        """FastAPI `app.include_router(router, prefix="/v1")` becomes a mount on the
        module that defines the router, limited to that router's routes. The
        including router's own prefix comes first."""
        if not any(t.startswith("fastapi") for t in imports.map.values()):
            return []
        routers = set()  # names bound to APIRouter() in this file
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and len(node.targets) == 1:
                ctor = imports.qualify(dotted(node.value.func) or "").split(".")[-1]
                if ctor == "APIRouter" and isinstance(node.targets[0], ast.Name):
                    routers.add(node.targets[0].id)

        def concat(prefix: str, route: str) -> str:
            return join_route(prefix, route) if prefix and route else prefix or route

        mounts: list[Mount] = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "include_router"):
                continue
            kwargs = {kw.arg: kw.value for kw in node.keywords}
            router = node.args[0] if node.args else kwargs.get("router")
            prefix = _str_const(kwargs["prefix"]) if "prefix" in kwargs else ""
            name = dotted(router) if router is not None else None
            if prefix is None or not name or "()" in name or "[]" in name:
                continue  # a prefix from a variable, or a router we can't name
            prefix = concat(own.get(dotted(node.func.value) or "", ""), prefix)
            if name in routers:  # a router in this file: chain through the router it was included on
                mounts.append(Mount(framework="fastapi", prefix=prefix, target=imports.module_name, file=rel,
                                    line=node.lineno, router=name, via=dotted(node.func.value)))
            elif "." in name or name in imports.map:
                target = imports.qualify(name)
                mounts.append(Mount(framework="fastapi", prefix=prefix, target=target, file=rel,
                                    line=node.lineno, router=target.rpartition(".")[2],
                                    via=dotted(node.func.value)))
        return mounts

    # -- entry points ---------------------------------------------------------

    @staticmethod
    def _route_methods(keywords: list[ast.keyword], default: str) -> list[str]:
        """Extract uppercase HTTP methods from a `methods=[...]` keyword, or `[default]`."""
        for kw in keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                return [m.upper() for m in (_str_const(e) for e in kw.value.elts) if m] or [default]
        return [default]

    def _decorator_entry_points(self, func, qualname, rel, imports, prefixes, groups) -> list[EntryPoint]:
        eps: list[EntryPoint] = []
        handler = f"{rel}::{qualname}"
        params = _params(func)
        for dec in func.decorator_list:
            call = dec if isinstance(dec, ast.Call) else None
            raw_name = dotted(call.func if call else dec)
            if not raw_name:
                continue
            qualified = imports.qualify(raw_name)
            segs = qualified.split(".")
            attr, receiver = segs[-1], raw_name.rsplit(".", 1)[0] if "." in raw_name else ""

            # Flask / FastAPI routes
            path_arg = None
            if call and attr in ("route", *HTTP_METHODS) and receiver:
                # Flask's `route(rule=...)` / FastAPI's `get(path=...)` keyword forms
                kw_name = "rule" if attr == "route" else "path"
                path_arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == kw_name), None)
            if path_arg is not None and _str_const(path_arg) is not None:
                raw_path = _str_const(path_arg) or ""
                methods = self._route_methods(call.keywords, "GET") if attr == "route" else [attr.upper()]
                framework = "fastapi" if any(t.startswith("fastapi") for t in imports.map.values()) else "flask"
                path = normalize_path(join_route(prefixes.get(receiver, ""), raw_path))
                for method in methods:
                    eps.append(
                        EntryPoint(
                            kind="http_route", framework=framework, handler=handler, file=rel, line=func.lineno,
                            name=f"{method} {path}", method=method, path=path, params=params,
                        )
                    )
                continue

            # Django REST framework / django.views.decorators method restrictions are
            # applied in _django_urls via func_methods; nothing to emit here.

            # click / typer
            if attr == "command" and any(t.startswith(("click", "typer")) for t in imports.map.values()):
                fw = "typer" if any(t.startswith("typer") for t in imports.map.values()) else "click"
                pos = call.args[0] if call and call.args else None
                kw = next((k.value for k in call.keywords if k.arg == "name"), None) if call else None
                cmd = _str_const(pos) or _str_const(kw) or func.name.replace("_", "-")
                eps.append(
                    EntryPoint(kind="cli_command", framework=fw, handler=handler, file=rel, line=func.lineno,
                               name=" ".join(["cli", *groups.get(receiver, []), cmd]), params=params)
                )
                continue

            # Celery tasks are consumed from a broker queue -> message handlers.
            if qualified in {"celery.shared_task"} or (attr == "task" and receiver and "celery" in {t.split(".")[0] for t in imports.map.values()}):
                eps.append(
                    EntryPoint(kind="message_handler", framework="celery", handler=handler, file=rel, line=func.lineno,
                               name=f"task {func.name}", params=params)
                )
                continue
            if attr in {"periodic_task", "scheduled_job"}:
                eps.append(
                    EntryPoint(kind="scheduled_job", framework="celery" if attr == "periodic_task" else "apscheduler",
                               handler=handler, file=rel, line=func.lineno, name=f"job {func.name}")
                )
        return eps

    def _call_entry_points(
        self,
        tree: ast.Module,
        rel: str,
        imports: _Imports,
        prefixes: dict[str, str] | None = None,
    ) -> list[EntryPoint]:
        """Entry points registered by a call rather than a decorator."""
        as_view_vars: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                callee = dotted(node.value.func) or ""
                if callee.endswith(".as_view"):
                    cls_target = callee[: -len(".as_view")]
                    if cls_target and "()" not in cls_target:
                        for target_node in node.targets:
                            if isinstance(target_node, ast.Name):
                                as_view_vars[target_node.id] = cls_target

        eps: list[EntryPoint] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = dotted(node.func) or ""
            last = name.split(".")[-1]
            receiver = name.rsplit(".", 1)[0] if "." in name else ""
            # Flask app.add_url_rule(rule, endpoint=None, view_func=None, ...)
            if last == "add_url_rule" and receiver:
                kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                raw_path = _str_const(node.args[0] if node.args else kwargs.get("rule"))
                view = kwargs.get("view_func") or (node.args[2] if len(node.args) >= 3 else None)
                if raw_path is None or view is None:
                    continue
                if isinstance(view, ast.Call) and (dotted(view.func) or "").endswith(".as_view"):
                    target = (dotted(view.func) or "")[: -len(".as_view")]
                    is_as_view = True
                else:
                    raw_view = dotted(view)
                    if raw_view and raw_view in as_view_vars:
                        target = as_view_vars[raw_view]
                        is_as_view = True
                    else:
                        target = raw_view
                        is_as_view = False
                if not target or "()" in target or "[]" in target:
                    continue
                local = target if "." not in target and target not in imports.map else None
                handler = f"{rel}::{local}" if local else imports.qualify(target)
                path = normalize_path(join_route((prefixes or {}).get(receiver, ""), raw_path))
                for method in self._route_methods(node.keywords, "ANY" if is_as_view else "GET"):
                    eps.append(
                        EntryPoint(
                            kind="http_route",
                            framework="flask",
                            handler=handler,
                            file=rel,
                            line=node.lineno,
                            name=f"{method} {path}",
                            method=method,
                            path=path,
                        )
                    )
            # scheduler.add_job(func, "cron", ...)
            elif last == "add_job" and node.args:
                target = dotted(node.args[0])
                if target and "()" not in target:
                    eps.append(EntryPoint(kind="scheduled_job", framework="apscheduler",
                                          handler=imports.qualify(target) if "." in target or target in imports.map else f"{rel}::{target}",
                                          file=rel, line=node.lineno, name=f"job {target.split('.')[-1]}"))
            # schedule.every(...).<unit>.do(func)
            elif last == "do" and name.startswith("schedule.every") and node.args:
                target = dotted(node.args[0])
                if target:
                    eps.append(EntryPoint(kind="scheduled_job", framework="schedule",
                                          handler=imports.qualify(target) if target in imports.map else f"{rel}::{target}",
                                          file=rel, line=node.lineno, name=f"job {target.split('.')[-1]}"))
            # channel.basic_consume(queue=..., on_message_callback=func)
            elif last == "basic_consume":
                for kw in node.keywords:
                    if kw.arg == "on_message_callback":
                        target = dotted(kw.value)
                        if target:
                            eps.append(EntryPoint(kind="message_handler", framework="pika",
                                                  handler=imports.qualify(target) if target in imports.map else f"{rel}::{target}",
                                                  file=rel, line=node.lineno, name=f"consumer {target.split('.')[-1]}"))
        eps.extend(self._argparse_entry_points(tree, rel, imports))
        return eps

    @staticmethod
    def _argparse_entry_points(tree: ast.Module, rel: str, imports: _Imports) -> list[EntryPoint]:
        """argparse sub-commands: `sub.add_parser("run")` plus `.set_defaults(func=handler)`
        on it, chained or through a variable. Nested sub-commands keep their
        full path ("cli db migrate"). Params are the sub-command's own
        `add_argument()` calls, not the options of the parsers above it."""
        parsers: dict[str, list[str]] = {}  # variable -> command path of a sub-command parser
        arguments: dict[str, list[Param]] = {}  # parser or argument-group variable -> its params
        helpers: dict[tuple[str, int], list[Param]] = {}  # (function, position) -> params it adds to that argument
        shared: list[tuple[list[Param], list[Param]]] = []  # (params, more params that also end up on it)
        groups: dict[str, list[str]] = {}  # variable -> command path an add_subparsers() hangs off
        classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        methods = {n for c in classes for n in c.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        local_defs = {n.name for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n not in methods}

        def receiver(node: ast.AST | None, method: str) -> ast.expr | None:
            """The `x` of an `x.<method>(...)` call."""
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == method:
                return node.func.value
            return None

        def parser_path(node: ast.AST) -> list[str] | None:
            if isinstance(node, ast.Call) and (group := receiver(node, "add_parser")) is not None:
                name = _str_const(node.args[0]) if node.args else next(
                    (_str_const(kw.value) for kw in node.keywords if kw.arg == "name"), None)
                return group_path(group) + [name] if name else None
            return parsers.get(dotted(node) or "")

        def group_path(node: ast.AST) -> list[str]:
            if (parser := receiver(node, "add_subparsers")) is not None:
                return parser_path(parser) or []
            return groups.get(dotted(node) or "", [])

        def add(params: list[Param], param: Param) -> bool:
            new = param.name not in {p.name for p in params}
            if new:
                params.append(param)
            return new

        def params_of(node: ast.AST | None) -> list[Param] | None:
            """The list an `add_argument()` on `node` adds to."""
            for method in ("add_argument_group", "add_mutually_exclusive_group"):
                if (parser := receiver(node, method)) is not None:
                    return params_of(parser)
            if not isinstance(node, ast.Call):
                return arguments.get(dotted(node) or "")
            made_by = node.func.attr if isinstance(node.func, ast.Attribute) else dotted(node.func)
            if made_by not in {"add_parser", "ArgumentParser"}:
                return None
            parents = next((kw.value for kw in node.keywords if kw.arg == "parents"), None)
            params: list[Param] = []
            shared.extend((params, known) for known in each_params(parents))
            return params

        def each_params(node: ast.AST | None) -> list[list[Param]]:
            """The params of every parser in a literal `[a, b]` or `(a, b)`."""
            elts = node.elts if isinstance(node, (ast.List, ast.Tuple)) else []
            return [params for e in elts if (params := params_of(e)) is not None]

        def handler(target: str, line: int) -> str | None:
            """Only names that point at a real function; a loop variable or a
            parameter (`func=fn`) would otherwise become a handler that doesn't exist."""
            head, _, attr = target.partition(".")
            owner = [c for c in classes if c.lineno <= line <= (c.end_lineno or c.lineno)]
            if not attr and owner:
                # A bare name reaches a method only in the class body itself, below
                # its `def`. Inside another method it means the module-level name.
                body = [f for f in owner[-1].body if f in methods]
                in_method = any(f.lineno <= line <= (f.end_lineno or f.lineno) for f in ast.walk(owner[-1])
                                if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)))
                if not in_method and any(f.name == target and f.lineno < line for f in body):
                    return f"{rel}::{owner[-1].name}.{target}"
            if head in imports.map:
                return imports.qualify(target)
            if not attr:
                return f"{rel}::{target}" if target in local_defs else None
            if head in {"self", "cls"} and "." not in attr:
                return f"{rel}::{owner[-1].name}.{attr}" if owner else None
            return f"{rel}::{target}" if head in {c.name for c in classes} else None

        eps: list[EntryPoint] = []
        # Source order matters: the usual `p = sub.add_parser("a"); p.set_defaults(...)`
        # reuses `p` for the next sub-command, so each set_defaults must see the
        # binding in force at that line, not the last one in the file.
        scoped = (ast.Assign, ast.AnnAssign, ast.For, ast.Call, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        nodes = [n for n in ast.walk(tree) if isinstance(n, scoped)]
        variables = (parsers, groups, arguments)
        # A helper is known by its name alone, so one defined twice is skipped.
        functions = Counter(n.name for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n not in methods)
        hidden: list[tuple[int, list[tuple[dict, str, list | None]]]] = []  # (function's last line, what its own names hide)
        for node in sorted(nodes, key=lambda n: (n.lineno, n.col_offset)):
            while hidden and node.lineno > hidden[-1][0]:
                for known, name, value in reversed(hidden.pop()[1]):
                    known.pop(name, None)
                    if value is not None:
                        known[name] = value
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                # A parameter is a new binding: `def register(sub)` must not
                # inherit some other function's `sub`.
                a = node.args
                names = [arg.arg for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg] if arg]
                hidden.append((node.end_lineno, [(known, n, known.pop(n, None)) for known in variables for n in names]))
                if not isinstance(node, ast.Lambda) and node not in methods and functions[node.name] == 1:
                    for i, arg in enumerate([*a.posonlyargs, *a.args]):
                        arguments[arg.arg] = helpers.setdefault((node.name, i), [])
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.For)):
                value = None if isinstance(node, ast.For) else node.value
                group = group_path(value) if receiver(value, "add_subparsers") is not None else None
                path = parser_path(value) if receiver(value, "add_parser") is not None else None
                params = params_of(value)
                if isinstance(node, ast.For) and (looped := each_params(node.iter)):
                    params = []  # for p in (run, show): p.add_argument(...)
                    shared.extend((known, params) for known in looped)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                unpacked = [e for t in targets if isinstance(t, (ast.Tuple, ast.List)) for e in t.elts]
                for target in [*targets, *unpacked]:
                    key = dotted(target)
                    if not key or "[]" in key:
                        continue
                    old = [(known, key, known.pop(key, None)) for known in variables]
                    if hidden and (isinstance(node, ast.For) or target in unpacked):
                        hidden[-1][1].extend(old)  # a loop in a handler mustn't hide the parser outside it
                    if params is not None:
                        arguments[key] = params
                    if group is not None:
                        groups[key] = group
                    elif path:
                        parsers[key] = path
                continue
            if (owner := receiver(node, "add_argument")) is not None:
                params, param = params_of(owner), _argparse_param(node)
                if params is not None and param:
                    add(params, param)
                continue
            if isinstance(node.func, ast.Name):
                # `add_common_args(p)`: whatever that function adds to its parameter lands on `p`.
                for i, arg in enumerate(node.args):
                    if (params := params_of(arg)) is not None:
                        shared.append((params, helpers.setdefault((node.func.id, i), [])))
            if (parser := receiver(node, "set_defaults")) is None:
                continue
            path = parser_path(parser)
            if not path:
                continue  # the top-level parser's defaults, or a receiver we can't trace
            for kw in node.keywords:
                if kw.arg not in _ARGPARSE_HANDLER_KWARGS or not isinstance(kw.value, (ast.Name, ast.Attribute)):
                    continue
                target = dotted(kw.value)
                ref = handler(target, node.lineno) if target else None
                if ref:
                    params = params_of(parser)
                    eps.append(EntryPoint(kind="cli_command", framework="argparse", handler=ref,
                                          file=rel, line=node.lineno, name="cli " + " ".join(path),
                                          params=[] if params is None else params))
                    break
        # A helper can call another helper, so repeat until nothing new turns up.
        while eps and any([add(params, param) for params, more in shared for param in list(more)]):
            pass
        return eps

    def _django_urls(self, tree, rel, imports) -> tuple[list[EntryPoint], list[Mount]]:
        """Every path()/re_path() is emitted with method "ANY"; the pipeline
        narrows that once the view function (often in another module) is known."""
        eps: list[EntryPoint] = []
        mounts: list[Mount] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = imports.qualify(dotted(node.func) or "")
            last = fn.split(".")[-1]
            if last not in {"path", "re_path", "url"} or len(node.args) < 2:
                continue
            raw = _str_const(node.args[0])
            if raw is None:
                continue
            route = django_route(raw, regex=last != "path")
            view = node.args[1]

            # include("app.urls") / include(("app.urls", "ns"))
            if isinstance(view, ast.Call) and (dotted(view.func) or "").split(".")[-1] == "include" and view.args:
                arg = view.args[0]
                if isinstance(arg, (ast.Tuple, ast.List)) and arg.elts:
                    arg = arg.elts[0]
                target = _str_const(arg)
                if target is None and dotted(arg):
                    target = imports.qualify(dotted(arg) or "")
                if target:
                    mounts.append(Mount(framework="django", prefix=route, target=target, file=rel, line=node.lineno))
                continue

            # Class-based view: SomeView.as_view() -> expanded per HTTP method by the pipeline.
            if isinstance(view, ast.Call) and (dotted(view.func) or "").endswith(".as_view"):
                target = (dotted(view.func) or "")[: -len(".as_view")]
            else:
                target = dotted(view)
            if not target or "()" in target:
                continue
            local = target if "." not in target and target not in imports.map else None
            handler = f"{rel}::{local}" if local else imports.qualify(target)
            path = join_route("", route)
            eps.append(
                EntryPoint(kind="http_route", framework="django", handler=handler, file=rel, line=node.lineno,
                           name=f"ANY {path}", method="ANY", path=path)
            )
        return eps, mounts
