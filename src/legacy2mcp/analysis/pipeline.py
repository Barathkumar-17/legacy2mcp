"""
`legacy2mcp analyze` pipeline: walk -> parse -> cross-module resolution.

Later milestones append stages (graph, flows, risk, AI enrichment, ...);
each one adds a section to the same `Analysis` object.
"""

from __future__ import annotations

import importlib.metadata
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from legacy2mcp.analysis import frameworks as fw_detect
from legacy2mcp.analysis.analyzers import Analyzer, FileResult, Mount, default_analyzers
from legacy2mcp.analysis.analyzers.base import NestJSGlobalPrefix
from legacy2mcp.analysis.analyzers.python import join_route
from legacy2mcp.analysis.flows import trace_flows
from legacy2mcp.analysis.graph import Resolver, build_graph
from legacy2mcp.analysis.orchestration import build_orchestration, find_multimodal
from legacy2mcp.analysis.roadmap import build_roadmap
from legacy2mcp.analysis.tools import propose_tools
from legacy2mcp.analysis.model import RISK_LEVELS, Analysis, EntryPoint, LanguageStats, Module, Param, ScanInfo, Summary
from legacy2mcp.analysis.walk import read_source_text, walk

_HTTP_VERBS = ("get", "post", "put", "patch", "delete")


def run_analysis(
    root: str | Path,
    exclude: list[str] | None = None,
    include_tests: bool = False,
    analyzers: list[Analyzer] | None = None,
) -> Analysis:
    root_path = Path(root).resolve()
    walked = walk(root_path, exclude=exclude, include_tests=include_tests)
    by_language: dict[str, Analyzer] = {}
    for analyzer in analyzers or default_analyzers():
        for lang in analyzer.languages:
            by_language[lang] = analyzer

    results: list[FileResult] = []
    unparsed: dict[str, int] = {}
    for source in walked.files:
        try:
            text = read_source_text(source.path, source.language)
        except OSError:  # permissions, or deleted since the walk: count it, don't abort
            walked.excluded["unreadable"] = walked.excluded.get("unreadable", 0) + 1
            continue
        analyzer = by_language.get(source.language)
        if analyzer is None:
            # Counted in the summary (size, languages) but not parsed.
            unparsed[source.language] = unparsed.get(source.language, 0) + 1
            lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
            results.append(FileResult(module=Module(path=source.rel, language=source.language,
                                                    name=source.rel.rsplit(".", 1)[0], lines=lines)))
            continue
        results.append(analyzer.analyze(source, text))

    notes = [
        f"{count} {lang} file(s) counted but not parsed: install the analyze extra "
        f"(pip install \"legacy2mcp[analyze]\") for tree-sitter support."
        for lang, count in sorted(unparsed.items())
    ]
    modules = [r.module for r in results]
    mounts = [m for r in results for m in r.mounts]
    entry_points = [e for r in results for e in r.entry_points]
    entry_points = _apply_mounts(entry_points, mounts, modules)
    entry_points = _apply_nestjs_global_prefixes(
        entry_points,
        [
            config
            for result in results
            for config in result.nestjs_global_prefixes
        ],
    )
    entry_points = _apply_cfml_application_guard(
        entry_points,
        [guard for result in results for guard in result.cfml_application_guard],
    )
    resolver = Resolver(modules)
    entry_points = _resolve_handlers(entry_points, resolver)
    entry_points = [_locate_params(e) for e in entry_points]
    entry_points.sort(key=lambda e: (e.kind, e.path or "", e.method or "", e.name, e.file, e.line))

    frameworks = set(fw_detect.from_manifests(root_path))
    for r in results:
        frameworks |= r.frameworks

    analysis = Analysis(
        project=root_path.name,
        scan=ScanInfo(
            included_files=len(results),
            excluded=dict(sorted(walked.excluded.items())),
            ignore_files=walked.ignore_files,
            exclude_patterns=list(exclude or []),
            notes=notes,
        ),
        modules=modules,
        entry_points=entry_points,
        graph=build_graph(modules, resolver),
        meta={
            "legacy2mcp_version": _version(),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "ai": False,
        },
    )
    analysis.flows = trace_flows(analysis)
    analysis.tools = propose_tools(analysis)
    analysis.orchestration = build_orchestration(analysis)
    analysis.multimodal = find_multimodal(analysis)
    analysis.roadmap = build_roadmap(analysis)
    analysis.summary = summarize(analysis, frameworks)
    return analysis


def summarize(analysis: Analysis, frameworks: set[str]) -> Summary:
    languages: dict[str, LanguageStats] = {}
    effects: dict[str, int] = {}
    functions = 0
    for m in analysis.modules:
        stats = languages.setdefault(m.language, LanguageStats())
        stats.files += 1
        stats.lines += m.lines
        functions += len(m.functions)
        for f in m.functions:
            for e in f.side_effects:
                effects[e.kind] = effects.get(e.kind, 0) + 1
    return Summary(
        files=len(analysis.modules),
        lines=sum(m.lines for m in analysis.modules),
        languages=dict(sorted(languages.items())),
        frameworks=sorted(frameworks),
        entry_points=len(analysis.entry_points),
        functions=functions,
        side_effects=dict(sorted(effects.items())),
        flows=len(analysis.flows),
        risk={level: sum(1 for f in analysis.flows if f.risk == level) for level in RISK_LEVELS},
    )


def _version() -> str:
    try:
        return importlib.metadata.version("legacy2mcp")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover
        return "unknown"


def _apply_mounts(entry_points: list[EntryPoint], mounts: list[Mount], modules: list[Module]) -> list[EntryPoint]:
    """Prefix routes declared in a mounted route table (Django include(), Express
    app.use(), FastAPI include_router())."""
    if not mounts:
        return entry_points
    resolver = Resolver(modules)
    path_of = {name: m.path for name, m in resolver.by_name.items()}
    # (file, router) -> list of (prefix, parent file, router there); router is None
    # for Django and Express, where the whole file is mounted
    parents: dict[tuple[str, str | None], list[tuple[str, str, str | None]]] = {}
    for mount in mounts:
        target_file = path_of.get(mount.target, mount.target)
        if mount.framework == "fastapi" and mount.target not in path_of:
            # `invoices.router` names a router inside the module `invoices`
            target_file = path_of.get(mount.target.rpartition(".")[0], target_file)
        parents.setdefault((target_file, mount.router), []).append((mount.prefix, mount.file, mount.via))

    def prefixes_for(key: tuple[str, str | None], seen: frozenset[tuple[str, str | None]] = frozenset()) -> list[str]:
        if key not in parents or key in seen:
            return [""]
        out = []
        for prefix, parent, via in parents[key]:
            for upper in prefixes_for((parent, via), seen | {key}):
                out.append(join_route(upper, prefix) if upper and prefix else upper or prefix)
        return out

    def router_of(ep: EntryPoint) -> str | None:
        """The router a FastAPI route was declared on: `user_router` for `@user_router.get(...)`."""
        found = resolver.functions.get(ep.handler)
        for name in found[1].decorators if found else []:
            head, _, verb = name.rpartition(".")
            router = head.rpartition(".")[2]
            if verb in _ROUTE_DECORATORS and (ep.file, router) in parents:  # skips e.g. @cache.get("key")
                return router
        return None

    result: list[EntryPoint] = []
    for ep in entry_points:
        key = (ep.file, router_of(ep) if ep.framework == "fastapi" else None)
        if ep.kind != "http_route" or key not in parents or ep.path is None:
            result.append(ep)
            continue
        for prefix in prefixes_for(key):
            path = join_route(prefix, ep.path) if prefix else ep.path
            if ep.framework == "express" and len(path) > 1:
                path = path.rstrip("/")  # Express treats "/api/orders/" and "/api/orders" alike
            result.append(replace(ep, path=path, name=f"{ep.method} {path}"))
    return result


def _apply_cfml_application_guard(entry_points: list[EntryPoint], guards: list[str]) -> list[EntryPoint]:
    """Apply a login check in an `Application.cfc` prelude to the pages it covers.

    ColdFusion picks the `Application.cfc` closest to the requested file up the
    directory tree and runs its `onRequestStart` before it, so a check there
    gates every page and remote component method in that application. `onRequest`
    wraps a template only, so it gates pages. A guard is
    `"<file>::<methods>"` for every prelude, empty when it does not check the
    caller, and a page is covered by the prelude in the nearest ancestor
    directory -- the one ColdFusion would actually run."""
    if not guards:
        return entry_points
    by_dir: dict[str, list[str]] = {}
    for guard in guards:
        file, _, methods = guard.rpartition("::")
        directory = file.rpartition("/")[0]
        by_dir[directory] = [m for m in methods.split(",") if m]
    for entry in entry_points:
        if entry.framework not in ("cfml", "coldbox", "fw1"):
            continue
        covering = [d for d in by_dir if d == "" or entry.file.startswith(d + "/")]
        if not covering:
            continue
        covered = max(covering, key=len)  # the closest Application.cfc wins
        page = entry.file.lower().endswith(".cfm")
        for method in by_dir[covered]:
            if method == "onRequest" and not page:
                continue  # onRequest wraps a template; onRequestStart runs for every request
            marker = f"{covered + '/' if covered else ''}Application.cfc::{method}"
            if marker not in entry.middleware:
                entry.middleware = sorted([*entry.middleware, marker])
    return entry_points


def _apply_nestjs_global_prefixes(
    entry_points: list[EntryPoint],
    configs: list[NestJSGlobalPrefix],
) -> list[EntryPoint]:
    """Apply a NestJS global prefix while respecting excluded routes.

    Conflicting or partially dynamic configurations are ignored rather
    than guessing which application configuration should take precedence.
    """

    if not configs:
        return entry_points

    # If any configuration is ambiguous, do not modify routes.
    if any(not config.valid or config.prefix is None for config in configs):
        return entry_points

    def normalize_path(path: str) -> str:
        normalized = "/" + path.strip("/")
        return normalized or "/"

    # Build normalized configurations so equivalent configurations
    # discovered in different files are treated as one configuration.
    normalized_configs = {
        (
            normalize_path(config.prefix),
            tuple(
                sorted(
                    (
                        # NestJS writes route params as `:id`; entry points carry `{id}`.
                        normalize_path(re.sub(r":(\w+)", r"{\1}", path)),
                        method.upper() if method else None,
                    )
                    for path, method in config.excluded_routes
                )
            ),
        )
        for config in configs
    }

    # Multiple different configurations cannot safely be assigned
    # to individual routes with the current cross-file analysis.
    if len(normalized_configs) != 1:
        return entry_points

    prefix, exclusions = next(iter(normalized_configs))

    result: list[EntryPoint] = []

    for ep in entry_points:
        if (
            ep.framework != "nestjs"
            or ep.kind != "http_route"
            or ep.path is None
        ):
            result.append(ep)
            continue

        original_path = normalize_path(ep.path)
        route_method = ep.method.upper()

        # Check exclusions against the original route, before prefixing.
        is_excluded = any(
            original_path == excluded_path
            and (
                excluded_method is None
                or excluded_method == "ALL"
                or route_method == excluded_method
            )
            for excluded_path, excluded_method in exclusions
        )

        if is_excluded:
            result.append(ep)
            continue

        # NestJS applies the global prefix unconditionally.
        # Do not skip routes that already contain the prefix.
        path = (
            prefix
            if original_path == "/"
            else join_route(prefix, original_path)
        )

        result.append(
            replace(
                ep,
                path=path,
                name=f"{ep.method} {path}",
            )
        )

    return result


def _resolve_handlers(entry_points: list[EntryPoint], resolver: Resolver) -> list[EntryPoint]:
    """Turn handler names into `<file>::<qualname>`, expand class-based views
    into one entry point per HTTP method, and narrow method "ANY" using what
    the view function visibly handles."""
    out: list[EntryPoint] = []
    for ep in entry_points:
        found_cls = resolver.cls(ep.handler) if ep.kind == "http_route" else None
        if found_cls is not None:
            mod, cls = found_cls
            verbs = [v for v in _HTTP_VERBS if v in cls.methods] if ep.method == "ANY" else [ep.method.lower()]
            for verb in verbs or ["get"]:
                method = verb.upper() if ep.method == "ANY" else ep.method
                key = f"{mod.path}::{cls.name}.{verb}"
                func = resolver.functions.get(key)
                out.append(replace(ep, handler=key if func else f"{mod.path}::{cls.name}", method=method,
                                   name=f"{method} {ep.path}", params=list(func[1].params) if func else ep.params))
            continue
        key = resolver.function(ep.handler)
        if key is not None:
            _, func = resolver.functions[key]
            # The function's params include request-derived inputs
            # (request.args.get(...)) that a decorator alone can't see. An argparse
            # handler only takes `args`; its inputs are the add_argument() calls.
            ep = replace(ep, handler=key, params=ep.params if ep.framework == "argparse" else list(func.params))
            if ep.kind == "http_route" and not ep.middleware:
                ep = replace(ep, middleware=[d for d in func.decorators if d.split(".")[-1] not in _ROUTE_DECORATORS])
            if ep.method == "ANY" and func.http_methods:
                for method in func.http_methods:
                    out.append(replace(ep, method=method, name=f"{method} {ep.path}"))
                continue
        out.append(ep)
    return out


_ROUTE_DECORATORS = {"route", "get", "post", "put", "patch", "delete", "head", "options", "api_view"}
_JS_FRAMEWORKS = {"express", "nextjs", "fastify"}
_RUBY_FRAMEWORKS = {"rails", "sinatra"}
# Perl's `param` merges query and body values the same way, so its frameworks
# take the same rule.
_PERL_FRAMEWORKS = {"cgi", "mojolicious", "dancer", "catalyst"}
_JS_PLUMBING = {"req", "res", "request", "response", "next", "ctx", "context"}

_PRIMITIVES = {None, "str", "int", "float", "bool", "Optional[str]", "Optional[int]", "int | None", "str | None",
               "float | None", "bool | None", "list[str]", "list[int]"}
_PATH_PARAM_RE = re.compile(r"\{(\w+)\}")


def _locate_params(ep: EntryPoint) -> EntryPoint:
    """Give every HTTP route param a location, and make sure every `{x}` in
    the path is a required param even when the handler signature hides it
    (a class-based view's `**kwargs`, say)."""
    if ep.kind != "http_route" or ep.path is None:
        return ep
    if ep.framework == "ktor":
        # Ktor's analyzer already classified each input authoritatively:
        # optional `{id?}` / `{rest...}` path params, query-vs-path by the
        # route's own names, and body/form reads even on GET/HEAD/DELETE
        # (`call.receive<Payload>()`). This pass's `{x}` regex would both
        # re-write those and invent phantom params from braces inside
        # dynamic path markers like /<m["{x}"]>, so Ktor is left as emitted.
        return ep
    path_names = _PATH_PARAM_RE.findall(ep.path)
    if ep.framework == "phoenix":
        path_names.extend(re.findall(r"(?<!:):([A-Za-z_]\w*)", ep.path))
    params = []
    for p in ep.params:
        if ep.framework == "phoenix" and p.name == "conn":
            continue  # Phoenix connection plumbing is not a caller input.
        if ep.framework == "phoenix" and p.name.startswith("_"):
            continue  # Elixir underscore-prefixed parameters are intentionally unused.
        if ep.framework in _JS_FRAMEWORKS and p.location is None:
            continue  # handler signature (req, res, { params }) is plumbing; inputs come from req.*
        if ep.method in {"GET", "HEAD", "DELETE"} and p.location in {"form", "body"}:
            continue  # read by another method's branch of the same view
        if p.name in path_names:
            p = replace(p, location="path", required=True)
        elif ep.framework in {"phoenix", "cfml", "coldbox", "fw1"}:
            # `params` (and ColdBox's `event.getValue()`, FW/1's `rc`) combine
            # path/query/body values without proving a location.
            params.append(p)
            continue
        elif p.location is None:
            if ep.framework in _RUBY_FRAMEWORKS or ep.framework in _PERL_FRAMEWORKS:
                # Ruby's `params` merges path, query and body values, so a bare
                # `params[:x]` has no location of its own: the verb decides.
                p = replace(p, location="query" if ep.method in {"GET", "HEAD", "DELETE", "OPTIONS"} else "body")
            else:
                primitive = p.type in _PRIMITIVES
                p = replace(p, location="query" if primitive or ep.method in {"GET", "DELETE", "HEAD"} else "body")
        params.append(p)
    known = {p.name for p in params}
    params = [Param(name=n, required=True, location="path") for n in path_names if n not in known] + params
    return replace(ep, params=params)
