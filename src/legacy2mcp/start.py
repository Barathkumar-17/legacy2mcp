"""`legacy2mcp start`: ask what you have, then run the right command.

A thin guided router over `analyze` and `init`. It adds no logic of its own;
it builds the same argv a user would type and prints it, so people learn the
real commands as they go.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable
from pathlib import Path

from legacy2mcp import doctor

MENU = """\
What do you want to give AI agents access to?

  1) A codebase on this computer   (Python, JavaScript/TypeScript, Java, Kotlin)
  2) A SOAP service                (you have a WSDL URL)
  3) A REST API                    (you have its base URL)
  4) A website or web app          (it will be crawled)
"""

NEXT_STEPS_ANALYZE = """\

Next:
  1. Open {report} in your browser and tick the tools you want AI agents to have.
  2. Export selections.json from the report, then run:
       legacy2mcp generate {out} --selections selections.json --base-url <where your app runs>
  3. Run `legacy2mcp run --config config.yaml`, or paste the client snippet into Claude Desktop / Cursor.
Writes stay off unless you pass --allow-writes.
"""


def _ask(prompt: str, input_fn: Callable[[str], str]) -> str:
    try:
        return input_fn(prompt).strip()
    except EOFError:
        return ""


def build_argv(choice: str, value: str, out: str = "./legacy2mcp-analysis") -> list[str]:
    """The legacy2mcp argv for a menu choice and the path/URL typed for it."""
    if choice == "1":
        return ["analyze", value, "--no-ai", "--out", out]
    if choice == "2":
        return ["init", "--wsdl-url", value]
    if choice == "3":
        return ["init", "--rest-url", value]
    if choice == "4":
        return ["init", "--webpage-url", value]
    raise ValueError(f"unknown choice {choice!r}")


_PROMPTS = {
    "1": "Path to the codebase: ",
    "2": "WSDL URL: ",
    "3": "REST API base URL: ",
    "4": "Website URL: ",
}


def run_start(
    run_cli: Callable[[list[str]], None],
    *,
    interactive: bool | None = None,
    input_fn: Callable[[str], str] = input,
    out=None,
    err=None,
) -> int:
    """Guide the user to the right command. Returns a process exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print(MENU, file=err)
        print(
            "`start` is interactive. In scripts use the commands directly:\n"
            "  legacy2mcp analyze <path>   |   legacy2mcp init --wsdl-url|--rest-url|--webpage-url <url>",
            file=err,
        )
        return 2

    print(MENU, file=out)
    choice = _ask("Choose 1-4: ", input_fn)
    if choice not in _PROMPTS:
        print("error: please choose 1, 2, 3 or 4.", file=err)
        return 2

    value = _ask(_PROMPTS[choice], input_fn)
    if not value:
        print("error: nothing entered.", file=err)
        return 2

    if choice == "1":
        path = Path(value).expanduser()
        if not path.is_dir():
            print(f"error: '{value}' is not a directory.", file=err)
            return 1
        value = str(path)
        check = doctor.check_analyze()
        if check.status != "ok":
            # Only pathspec is required: without tree-sitter, Python projects
            # are still analysed and other languages are counted, not parsed.
            if not doctor._has_module("pathspec"):
                print(f"error: {check.detail}\n  fix: {check.fix}", file=err)
                return 1
            print(f"note: {check.detail}\n  for JS/TS, Java and Kotlin: {check.fix}", file=err)

    argv = build_argv(choice, value)
    print(f"\nRunning: legacy2mcp {' '.join(shlex.quote(a) for a in argv)}\n", file=out)
    run_cli(argv)
    if choice == "1":
        out_dir = argv[argv.index("--out") + 1]
        print(NEXT_STEPS_ANALYZE.format(report=f"{out_dir}/report.html", out=out_dir), file=out)
    return 0
