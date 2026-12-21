"""Tree-sitter based Elixir analyzer. Scanned source is parsed, never executed."""

from __future__ import annotations

import re

from legacy2mcp.analysis.analyzers.base import FileResult
from legacy2mcp.analysis.model import EntryPoint, Function, Module, Param, SideEffect
from legacy2mcp.analysis.walk import SourceFile

tree_sitter = None
tree_sitter_elixir = None
try:
    import tree_sitter as _tree_sitter
    import tree_sitter_elixir as _tree_sitter_elixir
except ImportError:  # pragma: no cover - optional dependency
    pass
else:
    tree_sitter = _tree_sitter
    tree_sitter_elixir = _tree_sitter_elixir

LANGUAGES = ("elixir",)
_READ = {"all", "get", "one"}
_WRITE = {"insert", "update", "delete", "insert!", "update!", "delete!", "transaction"}
_HTTP = {
    "get": "GET",
    "head": "HEAD",
    "options": "OPTIONS",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
}
_STRIPE_RESOURCES = {
    "Account",
    "Balance",
    "Charge",
    "Checkout",
    "Coupon",
    "Customer",
    "Invoice",
    "PaymentIntent",
    "PaymentMethod",
    "Payout",
    "Price",
    "Product",
    "Refund",
    "SetupIntent",
    "Source",
    "Subscription",
    "Token",
    "Transfer",
}


def available() -> bool:
    return tree_sitter is not None and tree_sitter_elixir is not None


def _txt(node) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _name(call) -> str:
    # Calls in the Elixir grammar carry their callee as a named child. Only
    # call nodes are considered; arbitrary identifiers never become calls.
    for child in call.named_children:
        if child.type in {"identifier", "dot"}:
            return _txt(child).replace(" ", "")
    return ""


def _definition(node):
    """Return the guarded or unguarded function head and its argument nodes."""
    args = next((c for c in node.named_children if c.type == "arguments"), None)
    if args is None or not args.named_children:
        return None
    head = args.named_children[0]
    while head.type in {"binary_operator", "unary_operator"}:
        left = head.child_by_field_name("left")
        if left is None:
            break
        head = left
    if head.type in {"identifier", "alias"}:
        return _txt(head), []
    if head.type != "call":
        return None
    name = _name(head)
    params = next((c for c in head.named_children if c.type == "arguments"), None)
    return (name, list(params.named_children) if params else []) if name else None


def _arity(node) -> int:
    args = next((c for c in node.named_children if c.type == "arguments"), None)
    return len(args.named_children) if args is not None else 0


def _param_name(node) -> str:
    """Use the AST shape of a binding pattern, preserving nested/default forms."""
    if node.type == "call":
        target = node.child_by_field_name("target")
        if target is not None and target.type == "identifier":
            return _txt(target)
    if node.type == "binary_operator":
        left = node.child_by_field_name("left")
        if left is not None:
            return _param_name(left)
    if node.type in {"identifier", "alias"}:
        return _txt(node)
    # Tuple/map/list patterns have no single binding name in the current model.
    # Keep their source pattern as one argument rather than inventing multiple
    # positional arguments by splitting commas inside nested syntax.
    return _txt(node).strip()


def _join_path(prefix: str, path: str) -> str:
    joined = "/".join(part.strip("/") for part in (prefix, path) if part)
    return "/" + joined if joined else "/"


def _pipeline_names(nodes: list[object]) -> list[str]:
    names: list[str] = []
    for node in nodes:
        for match in re.findall(r":([A-Za-z_][\w]*)", _txt(node)):
            if match not in names:
                names.append(match)
    return names


def _literal(node) -> str | None:
    if node is None:
        return None
    value = _txt(node)
    if value.startswith(('"', "'")) and value.endswith(value[0]):
        return value[1:-1]
    return None


def _owner_at(node, ranges: list[tuple[int, int, str]]) -> str:
    owners = [
        (end - start, owner) for start, end, owner in ranges if start <= node.start_byte <= end
    ]
    return min(owners)[1] if owners else ""


def _sql_code(sql: str) -> str:
    """Remove SQL comments and quoted content while keeping token boundaries."""
    clean = list(sql)
    i = 0
    size = len(sql)
    while i < size:
        if sql.startswith("--", i):
            end = sql.find("\n", i + 2)
            end = size if end < 0 else end
            clean[i:end] = " " * (end - i)
            i = end
            continue
        if sql.startswith("/*", i):
            start = i
            i += 2
            depth = 1
            while i < size and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            clean[start:i] = " " * (i - start)
            continue
        if sql[i] == "'":
            start = i
            i += 1
            while i < size:
                if sql[i] == "'":
                    if i + 1 < size and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                if sql[i] == "\\" and i + 1 < size:
                    i += 2
                else:
                    i += 1
            clean[start:i] = " " * (i - start)
            continue
        if sql[i] == '"':
            start = i
            i += 1
            while i < size:
                if sql[i] == '"':
                    if i + 1 < size and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            clean[start:i] = "Q" + " " * (i - start - 1)
            continue
        if sql[i] == "$":
            delimiter = re.match(r"\$[A-Za-z_0-9]*\$", sql[i:])
            if delimiter:
                marker = delimiter.group(0)
                start = i
                close = sql.find(marker, i + len(marker))
                i = size if close < 0 else close + len(marker)
                clean[start:i] = " " * (i - start)
                continue
        i += 1
    return "".join(clean)


def _sql_word(code: str, position: int) -> tuple[str, int]:
    match = re.match(r"\s*([A-Z_][A-Z_0-9]*)\b", code[position:])
    if not match:
        return "", position
    return match.group(1), position + match.end()


def _sql_close_paren(code: str, position: int) -> int:
    if position >= len(code) or code[position] != "(":
        return -1
    depth = 0
    for index in range(position, len(code)):
        if code[index] == "(":
            depth += 1
        elif code[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _sql_statement_verb(code: str, position: int = 0) -> str:
    """Read a statement verb, walking WITH CTEs and their main statement."""
    verb, end = _sql_word(code, position)
    if verb != "WITH":
        return verb

    position = end
    next_word, next_end = _sql_word(code, position)
    if next_word == "RECURSIVE":
        position = next_end

    while True:
        _cte_name, position = _sql_word(code, position)
        if not _cte_name:
            return ""
        while position < len(code) and code[position].isspace():
            position += 1
        if position < len(code) and code[position] == "(":
            close = _sql_close_paren(code, position)
            if close < 0:
                return ""
            position = close + 1

        keyword, position = _sql_word(code, position)
        if keyword != "AS":
            return ""
        keyword, keyword_end = _sql_word(code, position)
        if keyword == "NOT":
            keyword, position = _sql_word(code, keyword_end)
            if keyword != "MATERIALIZED":
                return ""
        elif keyword == "MATERIALIZED":
            position = keyword_end

        while position < len(code) and code[position].isspace():
            position += 1
        close = _sql_close_paren(code, position)
        if close < 0:
            return ""
        cte_verb = _sql_statement_verb(code, position + 1)
        if cte_verb in {"INSERT", "UPDATE", "DELETE"}:
            return cte_verb
        position = close + 1
        while position < len(code) and code[position].isspace():
            position += 1
        if position < len(code) and code[position] == ",":
            position += 1
            continue
        return _sql_statement_verb(code, position)


def _sql_verb(node) -> str:
    """Classify SQL operations, including data-modifying PostgreSQL CTEs."""
    args = next((c for c in node.named_children if c.type == "arguments"), None)
    sql = (
        next((_literal(arg) for arg in args.named_children if _literal(arg) is not None), None)
        if args
        else None
    )
    if sql is None:
        return ""
    code = _sql_code(sql).upper()
    return _sql_statement_verb(code)


def _sql_effect(callee: str, node) -> SideEffect:
    verb = _sql_verb(node)
    op = (
        "read"
        if verb == "SELECT"
        else "write"
        if verb in {"INSERT", "UPDATE", "DELETE"}
        else "unknown"
    )
    return SideEffect("db", op, callee, node.start_point[0] + 1, detail=verb, verb=verb)


class ElixirAnalyzer:
    languages = LANGUAGES

    def __init__(self) -> None:
        if not available():
            raise RuntimeError("tree-sitter-elixir is not installed")
        language = tree_sitter.Language(tree_sitter_elixir.language())
        self._parser = tree_sitter.Parser(language)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        module = Module(
            path=source.rel,
            language="elixir",
            name=source.rel.rsplit(".", 1)[0],
            lines=len(text.splitlines()),
        )
        result = FileResult(module=module)
        tree = self._parser.parse(text.encode("utf-8", errors="replace"))
        root = tree.root_node
        if root.has_error:
            module.parse_error = "tree-sitter reported syntax errors; parsed partially"

        calls: list[tuple[object, str]] = []
        modules: list[tuple[object, str]] = []
        declarations: list[tuple[object, str, str, list[object]]] = []
        definition_heads: set[int] = set()
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type == "call":
                name = _name(node)
                calls.append((node, name))
                if name in {"defmodule", "def", "defp"}:
                    args = next((c for c in node.named_children if c.type == "arguments"), None)
                    value = _txt(args.named_children[0]) if args and args.named_children else ""
                    if name == "defmodule":
                        modules.append((node, value))
                    else:
                        definition = _definition(node)
                        if definition:
                            fname, params = definition
                            declarations.append((node, name, fname, params))
                            head_args = next(
                                (
                                    c
                                    for c in args.named_children
                                    if c.type in {"binary_operator", "call"}
                                ),
                                None,
                            )
                            while head_args is not None and head_args.type == "binary_operator":
                                head_args = head_args.child_by_field_name("left")
                            if head_args is not None:
                                definition_heads.add(head_args.id)
            stack.extend(reversed(node.named_children))

        module_ranges: list[tuple[int, int, str]] = []
        for node, name in modules:
            if name:
                module_ranges.append((node.start_byte, node.end_byte, name))
        module_ranges.sort()
        module_imports: dict[str, dict[str, str]] = {}
        # Imports are scoped to their enclosing defmodule. Store scoped keys
        # in the shared model so the resolver can select by caller qualname.
        for node, name in calls:
            if name not in {"alias", "import"}:
                continue
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            alias_node = args.named_children[0] if args and args.named_children else None
            if alias_node is None:
                continue
            owner = _owner_at(node, module_ranges)
            if not owner:
                continue
            expanded: list[tuple[str, str]] = []
            if alias_node.type == "dot":
                left = _txt(alias_node.child_by_field_name("left"))
                right = alias_node.child_by_field_name("right")
                if right is not None and right.type == "tuple":
                    expanded.extend(
                        (f"{left}.{_txt(item)}", _txt(item)) for item in right.named_children
                    )
            if not expanded:
                target = _txt(alias_node).split(",", 1)[0].strip()
                alias_match = re.search(r"\bas:\s*([A-Za-z_]\w*)", _txt(node))
                local = alias_match.group(1) if alias_match else target.rsplit(".", 1)[-1]
                expanded.append((target, local))
            for target, local in expanded:
                module_imports.setdefault(owner, {})[local] = target
                module.imports[f"{owner}::{local}"] = target

        phoenix_router_modules = set()
        for node, name in calls:
            if name != "use":
                continue
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            use_args = list(args.named_children) if args else []
            used = _txt(use_args[0]) if use_args else ""
            owner = _owner_at(node, module_ranges)
            used = module_imports.get(owner, {}).get(used, used)
            router_macro = (
                used == "Phoenix.Router"
                or len(use_args) >= 2
                and use_args[1].type == "atom"
                and _txt(use_args[1]).strip() == ":router"
            )
            if owner and router_macro:
                phoenix_router_modules.add(owner)
                result.frameworks.add("phoenix")

        declared: list[tuple[object, str, str, list[object], list[int]]] = []
        arities_by_name: dict[tuple[str, str], set[int]] = {}
        for node, _kind, fname, param_nodes in declarations:
            owner = _owner_at(node, module_ranges)
            defaults = sum("\\\\" in _txt(param) for param in param_nodes)
            max_arity = len(param_nodes)
            arities = list(range(max_arity - defaults, max_arity + 1))
            if not arities:
                arities = [max_arity]
            declared.append((node, owner, fname, param_nodes, arities))
            arities_by_name.setdefault((owner, fname), set()).update(arities)

        groups: dict[tuple[str, str, int], list[dict]] = {}
        arities_by_node = {node.id: arities for node, _owner, _name, _params, arities in declared}
        implementations: dict[tuple[str, str, int], list[tuple[object, list[object]]]] = {}
        declaration_only: set[int] = set()
        for node, owner, fname, param_nodes, _arities in declared:
            has_body = any(child.type == "do_block" for child in node.named_children) or bool(
                re.search(r",\s*do\s*:", _txt(node))
            )
            if has_body:
                implementations.setdefault((owner, fname, len(param_nodes)), []).append(
                    (node, param_nodes)
                )
            else:
                declaration_only.add(node.id)
        for node, _kind, fname, param_nodes in declarations:
            owner = _owner_at(node, module_ranges)
            target_declarations = [(node, param_nodes)]
            arities = arities_by_node[node.id]
            if node.id in declaration_only and len(arities) > 1:
                matched = implementations.get((owner, fname, len(param_nodes)), [])
                if matched:
                    target_declarations = matched
                    arities = arities[:-1]
            for target_node, target_params in target_declarations:
                clause_calls: set[str] = set()
                clause_sites: dict[str, int] = {}
                clause_effects: list[SideEffect] = []
                descendants = [target_node]
                while descendants:
                    cur = descendants.pop()
                    if cur is not target_node and cur.type == "call" and cur.id not in definition_heads:
                        callee = _name(cur)
                        if callee and callee not in {"def", "defp"}:
                            clause_calls.add(callee)
                            signature = f"{callee}/{_arity(cur)}"
                            clause_sites.setdefault(signature, cur.start_point[0] + 1)
                            effect = _effect(callee, cur, module_imports.get(owner, {}))
                            if effect:
                                clause_effects.append(effect)
                    descendants.extend(cur.named_children)
                for arity in arities:
                    groups.setdefault((owner, fname, arity), []).append(
                        {
                            "node": target_node,
                            "params": target_params[:arity],
                            "calls": clause_calls,
                            "sites": clause_sites,
                            "effects": clause_effects,
                        }
                    )

        functions: list[Function] = []
        for (owner, fname, arity), clauses in sorted(groups.items()):
            overloaded = len(arities_by_name[(owner, fname)]) > 1
            qual = f"{owner}.{fname}" if owner else fname
            if overloaded:
                qual += f"/{arity}"
            sites: dict[str, int] = {}
            for clause in clauses:
                for call, line in clause["sites"].items():
                    sites[call] = min(line, sites.get(call, line))
            effects = sorted(
                (effect for clause in clauses for effect in clause["effects"]), key=lambda e: e.line
            )
            functions.append(
                Function(
                    qualname=qual,
                    line=min(clause["node"].start_point[0] + 1 for clause in clauses),
                    end_line=max(clause["node"].end_point[0] + 1 for clause in clauses),
                    params=[Param(name=_param_name(p)) for p in clauses[0]["params"]],
                    calls=sorted({call for clause in clauses for call in clause["calls"]}),
                    call_sites=sites,
                    side_effects=effects,
                )
            )
        module.functions = functions
        if modules:
            module.name = modules[0][1]

        for node, name in calls:
            if name in {"alias", "import", "use"}:
                args = next((c for c in node.named_children if c.type == "arguments"), None)
                val = _txt(args.named_children[0]) if args and args.named_children else ""
                if name == "use":
                    if "Phoenix" in val:
                        result.frameworks.add("phoenix")
                    if "Oban" in val:
                        result.frameworks.add("oban")
                    if "Broadway" in val:
                        result.frameworks.add("broadway")
                    if "Quantum" in val:
                        result.frameworks.add("quantum")

        # Router DSL declarations. Scope and pipeline context are inherited
        # while walking blocks, avoiding unrelated pipeline declarations.
        def routes(node, prefix="", middleware=(), scope_alias="", depth=0):
            if depth > 64:
                return
            name = _name(node) if node.type == "call" else ""
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            vals = list(args.named_children) if args else []
            in_phoenix_router = _owner_at(node, module_ranges) in phoenix_router_modules
            local_prefix, local_mw = prefix, tuple(middleware)
            local_alias = scope_alias
            if name == "scope" and vals:
                scope_prefix = _literal(vals[0]) or ""
                local_prefix = _join_path(prefix, scope_prefix)
                alias_node = next((v for v in vals[1:] if v.type == "alias"), None)
                if alias_node is not None:
                    declared_alias = _txt(alias_node)
                    if scope_alias and "." not in declared_alias:
                        local_alias = f"{scope_alias}.{declared_alias}"
                    else:
                        local_alias = declared_alias
            if name == "pipe_through":
                local_mw = (*local_mw, *(f"phoenix.pipeline:{p}" for p in _pipeline_names(vals)))
            if in_phoenix_router and name in _HTTP and len(vals) >= 3:
                path = _literal(vals[0])
                controller = _txt(vals[1])
                action = _txt(vals[2]).strip().lstrip(":")
                if path:
                    path = _join_path(local_prefix, path)
                    imports = module_imports.get(_owner_at(node, module_ranges), {})
                    controller = imports.get(controller, controller)
                    if local_alias and "." not in controller:
                        controller = f"{local_alias}.{controller}"
                    handler = f"{controller}.{action}"
                    result.entry_points.append(
                        EntryPoint(
                            kind="http_route",
                            framework="phoenix",
                            handler=handler,
                            file=source.rel,
                            line=node.start_point[0] + 1,
                            name=f"{_HTTP[name]} {path}",
                            method=_HTTP[name],
                            path=path,
                            middleware=list(dict.fromkeys(local_mw)),
                        )
                    )
            if in_phoenix_router and name == "resources" and len(vals) >= 2:
                path, controller = _literal(vals[0]), _txt(vals[1])
                if path:
                    path = _join_path(local_prefix, path)
                    imports = module_imports.get(_owner_at(node, module_ranges), {})
                    controller = imports.get(controller, controller)
                    if local_alias and "." not in controller:
                        controller = f"{local_alias}.{controller}"
                    resource_routes = (
                        ("index", "GET", ""),
                        ("show", "GET", "/:id"),
                        ("new", "GET", "/new"),
                        ("create", "POST", ""),
                        ("edit", "GET", "/:id/edit"),
                        ("update", "PUT", "/:id"),
                        ("update", "PATCH", "/:id"),
                        ("delete", "DELETE", "/:id"),
                    )
                    only = re.search(r"\bonly:\s*\[([^\]]*)\]", _txt(node))
                    excluded = re.search(r"\bexcept:\s*\[([^\]]*)\]", _txt(node))
                    allowed = set(re.findall(r":([\w]+)", only.group(1))) if only else None
                    denied = set(re.findall(r":([\w]+)", excluded.group(1))) if excluded else set()
                    for action, method, suffix in resource_routes:
                        if (allowed is not None and action not in allowed) or action in denied:
                            continue
                        p = path.rstrip("/") + suffix
                        result.entry_points.append(
                            EntryPoint(
                                kind="http_route",
                                framework="phoenix",
                                handler=f"{controller}.{action}",
                                file=source.rel,
                                line=node.start_point[0] + 1,
                                name=f"{method} {p}",
                                method=method,
                                path=p,
                                middleware=list(dict.fromkeys(local_mw)),
                            )
                        )
            # pipe_through affects subsequent declarations in the enclosing
            # router block. Keep that state local to this block so it cannot
            # leak to siblings outside a nested scope.
            child_mw = tuple(local_mw)
            for child in node.named_children:
                if child.type == "call" and _name(child) == "pipe_through":
                    child_args = next(
                        (c for c in child.named_children if c.type == "arguments"), None
                    )
                    child_mw = (
                        *child_mw,
                        *(
                            f"phoenix.pipeline:{p}"
                            for p in _pipeline_names(
                                list(child_args.named_children) if child_args else []
                            )
                        ),
                    )
                    continue
                routes(child, local_prefix, child_mw, local_alias, depth + 1)

        routes(root)

        # Static Quantum config form: config :app, App.Scheduler,
        # jobs: [{"* * * * *", {App.Worker, :run, []}}]. Dynamic expressions
        # are ignored because their target cannot be established from the AST.
        for node, name in calls:
            if name != "config":
                continue
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            vals = list(args.named_children) if args else []
            scheduler = next(
                (
                    value
                    for value in vals
                    if value.type == "alias" and _txt(value).endswith("Scheduler")
                ),
                None,
            )
            jobs_pair = next(
                (
                    pair
                    for value in vals
                    if value.type == "keywords"
                    for pair in value.named_children
                    if pair.type == "pair"
                    and _txt(pair.child_by_field_name("key")).strip().rstrip(":") == "jobs"
                ),
                None,
            )
            jobs = jobs_pair.child_by_field_name("value") if jobs_pair is not None else None
            if scheduler is None or jobs is None or jobs.type != "list":
                continue
            for scheduled in jobs.named_children:
                pair = list(scheduled.named_children) if scheduled.type == "tuple" else []
                if len(pair) != 2 or _literal(pair[0]) is None or pair[1].type != "tuple":
                    continue
                task = list(pair[1].named_children)
                if (
                    len(task) != 3
                    or task[0].type != "alias"
                    or task[1].type != "atom"
                    or task[2].type != "list"
                ):
                    continue
                target_module = _txt(task[0])
                target_function = _txt(task[1]).lstrip(":")
                if not target_function.isidentifier():
                    continue
                handler = f"{target_module}.{target_function}"
                result.entry_points.append(
                    EntryPoint(
                        kind="scheduled_job",
                        framework="quantum",
                        handler=handler,
                        file=source.rel,
                        line=scheduled.start_point[0] + 1,
                        name=f"Quantum {_literal(pair[0])} {handler}",
                    )
                )
                result.frameworks.add("quantum")

        oban_modules = {
            owner
            for node, name in calls
            if name == "use" and "Oban.Worker" in _txt(node)
            for start, end, owner in module_ranges
            if start <= node.start_byte <= end
        }
        broadway_modules = {
            owner
            for node, name in calls
            if name == "use" and "Broadway" in _txt(node)
            for start, end, owner in module_ranges
            if start <= node.start_byte <= end
        }
        for fn in functions:
            if (
                fn.qualname.rpartition(".")[0] in oban_modules
                and fn.qualname.endswith(".perform")
                and len(fn.params) == 1
            ):
                result.entry_points.append(
                    EntryPoint(
                        kind="scheduled_job",
                        framework="oban",
                        handler=f"{source.rel}::{fn.qualname}",
                        file=source.rel,
                        line=fn.line,
                        name=f"Oban {fn.qualname}",
                    )
                )
            elif fn.qualname.rpartition(".")[0] in broadway_modules and (
                fn.qualname.endswith(".handle_message")
                and len(fn.params) == 3
                or fn.qualname.endswith(".handle_batch")
                and len(fn.params) == 4
            ):
                result.entry_points.append(
                    EntryPoint(
                        kind="message_handler",
                        framework="broadway",
                        handler=f"{source.rel}::{fn.qualname}",
                        file=source.rel,
                        line=fn.line,
                        name=f"Broadway {fn.qualname}",
                    )
                )
        return result


def _effect(callee: str, node, imports: dict[str, str] | None = None) -> SideEffect | None:
    parts = callee.split(".")
    receiver, method = (".".join(parts[:-1]), parts[-1]) if len(parts) > 1 else ("", parts[0])
    imports = imports or {}
    receiver = imports.get(receiver, receiver)
    line = node.start_point[0] + 1
    normalized_method = method.rstrip("!")
    if receiver.endswith("Repo") and normalized_method in _READ | {
        "insert",
        "insert_all",
        "update",
        "update_all",
        "delete",
        "delete_all",
        "transaction",
        "query",
    }:
        if normalized_method == "query":
            return _sql_effect(callee, node)
        return SideEffect(
            "db", "read" if normalized_method in _READ else "write", callee, line, verb=method
        )
    if receiver.endswith("Ecto.Adapters.SQL") and normalized_method == "query":
        return _sql_effect(callee, node)
    if receiver in {"HTTPoison", "Req", "Tesla"} and normalized_method in _HTTP:
        verb = _HTTP[normalized_method]
        return SideEffect(
            "http_out",
            "read" if verb in {"GET", "HEAD", "OPTIONS"} else "write",
            callee,
            line,
            verb=verb,
        )
    resolved_receiver = imports.get(receiver, receiver)
    mailer_call = resolved_receiver.startswith(
        ("Swoosh.Mailer", "Bamboo.Mailer")
    ) or resolved_receiver.endswith(".Mailer")
    if mailer_call and method.lower() in {
        "deliver",
        "deliver_now",
        "deliver_later",
        "mail",
        "send",
    }:
        return SideEffect("email", "write", callee, line, verb=method)
    stripe_ops = {
        "create",
        "create!",
        "update",
        "update!",
        "delete",
        "delete!",
        "cancel",
        "capture",
        "confirm",
        "refund",
        "retrieve",
        "list",
        "search",
        "all",
        "get",
    }
    stripe_resource = receiver.removeprefix("Stripe.").split(".")[0]
    if (
        receiver.startswith("Stripe.")
        and stripe_resource in _STRIPE_RESOURCES
        and method in stripe_ops
    ):
        return SideEffect(
            "payment",
            "read" if method in {"retrieve", "list", "search", "all", "get"} else "write",
            callee,
            line,
            verb=method,
        )
    if receiver == "File" and method in {
        "write",
        "write!",
        "write_link",
        "write_link!",
        "mkdir",
        "mkdir!",
        "rm",
        "rm!",
        "rename",
        "cp",
        "cp!",
        "ln",
        "ln!",
        "chmod",
        "chmod!",
        "chown",
        "chown!",
        "touch",
        "touch!",
        "mkdir_p",
        "mkdir_p!",
    }:
        return SideEffect("file", "write", callee, line, verb=method)
    if receiver == "Oban" and method in {"insert", "insert!"}:
        return SideEffect("queue", "write", callee, line, verb=method)
    return None
