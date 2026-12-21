"""
Cross-module name resolution shared by the pipeline and the graph builder.

Analyzers record calls the way they were written, qualified through the
file's imports -- `shop.services.payments.charge_card` (Python) or
`src/services/payments.chargeCard` (JS). This turns such a name back into a
function key (`<file>::<qualname>`) when it points into the scanned repo,
and returns None for anything external (a package, a builtin) or ambiguous.
"""

from __future__ import annotations

from legacy2mcp.analysis.model import Class, Function, Module

_ASYNC_SUFFIXES = (".delay", ".apply_async", ".send_task")


class Resolver:
    def __init__(self, modules: list[Module]):
        self.modules = modules
        self.plsql_functions: dict[str, list[str]] = {}
        self.elixir_by_base: dict[str, list[tuple[str, str, int]]] = {}
        # Scala: `OrderRepository.insert` -> every file::qualname that declares
        # it. Scala names no file in a wildcard import (`import models._`), so
        # a call is qualified by the type the receiver was declared with and
        # resolved here instead.
        self.scala_by_type: dict[str, list[str]] = {}
        self.by_name: dict[str, Module] = {}
        self.functions: dict[str, tuple[Module, Function]] = {}
        self.classes: dict[str, tuple[Module, Class]] = {}
        for m in modules:
            for alias in self._aliases(m):
                self.by_name.setdefault(alias, m)
            for f in m.functions:
                self.functions[f"{m.path}::{f.qualname}"] = (m, f)
                if m.language == "plsql":
                    self.plsql_functions.setdefault(
                        f.qualname, []
                    ).append(f"{m.path}::{f.qualname}")
                if m.language == "elixir":
                    # `Mod.fun/2` is filed under `Mod.fun`, so a call resolves
                    # by one lookup instead of a scan of every function.
                    head, sep, arity = f.qualname.rpartition("/")
                    base = head if sep and arity.isdigit() else f.qualname
                    self.elixir_by_base.setdefault(base, []).append(
                        (f"{m.path}::{f.qualname}", f.qualname, len(f.params))
                    )
            for c in m.classes:
                self.classes[f"{m.path}::{c.name}"] = (m, c)
                if m.language == "scala":
                    for method in c.methods:
                        self.scala_by_type.setdefault(f"{c.name}.{method}", []).append(
                            f"{m.path}::{c.name}.{method}"
                        )

    @staticmethod
    def _aliases(m: Module) -> list[str]:
        names = [m.name] if m.name else []
        if m.language != "python" and m.name:
            if m.name.endswith("/index"):
                names.append(m.name[: -len("/index")])
        return names

    def module(self, spec: str) -> Module | None:
        """A module by name, trying JS path aliases (`@/x`, `~/x`)."""
        found = self.by_name.get(spec)
        if found is not None:
            return found
        for prefix in ("@/", "~/"):
            if spec.startswith(prefix):
                rest = spec[len(prefix) :]
                for candidate in (rest, f"src/{rest}"):
                    if candidate in self.by_name:
                        return self.by_name[candidate]
        return None

    def split(self, qualified: str) -> tuple[Module, str] | None:
        """Longest module prefix of `qualified`, plus the remaining attribute path."""
        whole = self.module(qualified)
        if whole is not None:
            return whole, ""
        parts = qualified.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod = self.module(".".join(parts[:i]))
            if mod is not None:
                return mod, ".".join(parts[i:])
        return None

    def _in_module(self, mod: Module, attr: str) -> str | None:
        if not attr:
            attr = "default"
        head, _, rest = attr.partition(".")
        local = mod.exports.get(head, head) if mod.exports else head
        if mod.language != "python" and head == "default" and "default" not in mod.exports:
            return None
        qualname = f"{local}.{rest}" if rest else local
        key = f"{mod.path}::{qualname}"
        if key in self.functions:
            return key
        if mod.language == "elixir" and mod.name:
            key = f"{mod.path}::{mod.name}.{qualname}"
            if key in self.functions:
                return key
        return None

    def function(
        self, name: str, caller_module: Module | None = None, caller_qualname: str = ""
    ) -> str | None:
        """Resolve a call name to `<file>::<qualname>`, or None."""
        if "::" in name:
            # An exact registered key: its file or function name may hold `()` or `[]`.
            if name in self.functions:
                return name
            if "/" in name or "." not in name:
                return None
            # A Ruby constant path (`Admin::OrdersController.index`) carries no
            # file part, so it falls through to the normal resolution below.
        if "()" in name or "[]" in name:
            return None
        if name.startswith("plsql:"):
            matches = self.plsql_functions.get(name[6:], [])
            return matches[0] if len(matches) == 1 else None

        if caller_module is not None and caller_module.language == "plsql":
            if "." not in name and "." in caller_qualname:
                package = caller_qualname.rpartition(".")[0]
                local = f"{caller_module.path}::{package}.{name}"

                if local in self.functions:
                    return local

            matches = self.plsql_functions.get(name, [])
            return matches[0] if len(matches) == 1 else None

        call_arity = None
        if caller_module is not None and caller_module.language == "elixir":
            base, sep, raw_arity = name.rpartition("/")
            if sep and raw_arity.isdigit():
                name, call_arity = base, int(raw_arity)
            if caller_module.language == "elixir" and "." in name:
                head, suffix = name.split(".", 1)
                owner = caller_qualname.rpartition(".")[0]
                imported = caller_module.imports.get(
                    f"{owner}::{head}"
                ) or caller_module.imports.get(head)
                if imported:
                    name = f"{imported}.{suffix}"
        # Indexed by base name (see __init__) rather than scanning every
        # function on every call, which made resolution O(calls x functions).
        exact = [
            key
            for key, qualname, n_params in self.elixir_by_base.get(name, ())
            if (qualname == name and (call_arity is None or n_params == call_arity))
            or (call_arity is not None and qualname == f"{name}/{call_arity}")
            or (call_arity is None and qualname.startswith(f"{name}/"))
        ]
        if len(exact) == 1:
            return exact[0]
        if caller_module is not None:
            if "." not in name:
                key = f"{caller_module.path}::{name}"
                if key in self.functions:
                    return key
                if caller_module.language == "elixir" and caller_module.name:
                    owner = caller_qualname.rpartition(".")[0] or caller_module.name
                    suffix = f"/{call_arity}" if call_arity is not None else ""
                    key = f"{caller_module.path}::{owner}.{name}{suffix}"
                    if key in self.functions:
                        return key
                    key = f"{caller_module.path}::{owner}.{name}"
                    if key in self.functions:
                        target = self.functions[key]
                        if call_arity is None or len(target[1].params) == call_arity:
                            return key
            for prefix in ("self.", "this.", "cls."):
                if name.startswith(prefix) and "." in caller_qualname:
                    cls = caller_qualname.split(".")[0]
                    key = f"{caller_module.path}::{cls}.{name[len(prefix) :]}"
                    if key in self.functions:
                        return key
        found = self.split(name)
        if found is None:
            if caller_module is not None and caller_module.language == "scala":
                # `OrderRepository.insert`: resolved by the type the analyzer
                # read off the receiver, when exactly one Scala type declares it.
                matches = self.scala_by_type.get(name, [])
                return matches[0] if len(matches) == 1 else None
            # A local class used qualified by its own module path is the only other case.
            return None
        mod, attr = found
        return self._in_module(mod, attr)

    def async_target(self, name: str, caller_module: Module | None = None) -> str | None:
        """`sync_inventory.delay` -> the `sync_inventory` function (enqueued, not called)."""
        for suffix in _ASYNC_SUFFIXES:
            if name.endswith(suffix):
                return self.function(name[: -len(suffix)], caller_module)
        return None

    def cls(self, name: str) -> tuple[Module, Class] | None:
        if "::" in name:
            return self.classes.get(name)
        found = self.split(name)
        if found is None:
            return None
        mod, attr = found
        return self.classes.get(
            f"{mod.path}::{mod.exports.get(attr, attr) if mod.exports else attr}"
        )
