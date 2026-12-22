"""
Audit logging.

v0.1 keeps this intentionally simple: one JSON line per tool call,
appended to a local file. That's enough to answer "who called what,
when, with what arguments, and did it succeed" during an incident --
which is the actual question audit logs get used to answer in
practice. OpenTelemetry export and pluggable sinks (stdout, OTLP) are
straightforward additions later (see docs/roadmap.md) but add
dependencies and configuration surface this MVP doesn't need yet.

`identity` is the caller's role, prefixed with its transport:
`stdio:<authorization.stdio_role>`, or `http:<role>` for the role whose
bearer token the HTTP request carried (see http_auth.py). It is "unknown"
when no role applies, which is every call when no `authorization` block
is configured.

A tool that handles sensitive values has its arguments passed through
`redact_arguments` first. The HL7 adapter uses this for patient identifiers
and whole messages.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

import jsonschema

REDACTED = "[redacted]"
UNDECLARED = "[undeclared]"


def redact_arguments(
    arguments: dict[str, Any], input_schema: dict[str, Any], loggable: Collection[str]
) -> dict[str, Any]:
    """What may be logged of a call to a tool that handles sensitive values.

    Only a value named in ``loggable`` is kept, and only when it fits its own
    schema: calls are logged before validation, so a caller could otherwise put
    anything there. Every other value is replaced. Arguments the tool never
    declared are only counted, since the caller made up their names too."""
    properties = input_schema.get("properties", {})

    def shown(name: str, value: Any) -> Any:
        if name not in loggable:
            return REDACTED
        try:
            jsonschema.validate(instance=value, schema=properties[name])
        except jsonschema.ValidationError:
            return REDACTED
        return value

    logged = {name: shown(name, value) for name, value in arguments.items() if name in properties}
    if len(logged) < len(arguments):
        logged[UNDECLARED] = len(arguments) - len(logged)
    return logged


class AuditLogger:
    def __init__(self, path: str, enabled: bool = True):
        self.path = Path(path)
        self.enabled = enabled
        self._lock = threading.Lock()
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: dict[str, Any]) -> None:
        if not self.enabled:
            return
        line = json.dumps(record, default=str)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def log_call_start(self, tool_name: str, arguments: dict[str, Any], identity: str = "unknown") -> float:
        started_at = time.time()
        self._write(
            {
                "event": "tool_call_start",
                "tool": tool_name,
                "identity": identity,
                "arguments": arguments,
                "timestamp": started_at,
            }
        )
        return started_at

    def log_call_success(self, tool_name: str, started_at: float, identity: str = "unknown") -> None:
        now = time.time()
        self._write(
            {
                "event": "tool_call_success",
                "tool": tool_name,
                "identity": identity,
                "duration_ms": round((now - started_at) * 1000, 2),
                "timestamp": now,
            }
        )

    def log_call_error(self, tool_name: str, started_at: float, error: str, identity: str = "unknown") -> None:
        now = time.time()
        self._write(
            {
                "event": "tool_call_error",
                "tool": tool_name,
                "identity": identity,
                "error": error,
                "duration_ms": round((now - started_at) * 1000, 2),
                "timestamp": now,
            }
        )
