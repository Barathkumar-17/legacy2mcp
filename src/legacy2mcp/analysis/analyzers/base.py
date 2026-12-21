"""Small plugin interface every language analyzer implements."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from legacy2mcp.analysis.model import EntryPoint, Module
from legacy2mcp.analysis.walk import SourceFile


@dataclass
class Mount:
    """A route table mounted under a prefix from somewhere else, e.g. Django's
    `path("api/", include("shop.urls"))` or Express's `app.use("/api", router)`.
    Resolved across modules by the pipeline once every file is parsed."""

    framework: str
    prefix: str
    target: str  # module name (Python) or module path (JS) whose routes get the prefix
    file: str
    line: int
    # FastAPI: only routes on this router in `target` get the prefix, and `via`
    # is the router in `file` it was included on (its own mounts apply too).
    router: str | None = None
    via: str | None = None

@dataclass
class NestJSGlobalPrefix:
    """A NestJS global prefix and its statically known exclusions."""

    prefix: str | None
    excluded_routes: list[tuple[str, str | None]] = field(default_factory=list)
    valid: bool = True

@dataclass
class FileResult:
    module: Module
    entry_points: list[EntryPoint] = field(default_factory=list)
    mounts: list[Mount] = field(default_factory=list)
    frameworks: set[str] = field(default_factory=set)
    nestjs_global_prefixes: list[NestJSGlobalPrefix] = field(default_factory=list)
    # CFML: an Application.cfc whose per-request prelude checks the caller
    # gates every page in the app, which is a cross-file fact the pipeline
    # applies once all files are read.
    cfml_application_guard: list[str] = field(default_factory=list)


class Analyzer(Protocol):
    languages: tuple[str, ...]

    def analyze(self, source: SourceFile, text: str) -> FileResult: ...
