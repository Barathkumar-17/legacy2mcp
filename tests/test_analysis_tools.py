from __future__ import annotations

import itertools
import random
import textwrap
import time
from pathlib import Path

from legacy2mcp.analysis.model import Param
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.tools.propose import (
    _PLACEHOLDER_MARKER_RE,
    _strip_placeholder_markers,
    input_schema,
    json_type,
    tool_name,
)

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def test_tool_names():
    used: set[str] = set()
    assert tool_name("GET", "/api/orders", used) == "list_orders"
    assert tool_name("GET", "/api/orders/{id}", used) == "get_orders_by_id"
    assert tool_name("POST", "/api/v1/invoices/{invoiceId}/refund", used) == "refund_invoices_by_invoice_id"
    assert tool_name("GET", "/health", used) == "get_health"
    assert tool_name("POST", "/api/auth/login", used) == "login_auth"
    assert tool_name("POST", "/api/checkout", used) == "checkout"
    assert tool_name("GET", "/api/orders", used) == "list_orders_2"
    # A server action has no URL, so the exported function names the tool.
    used = set()
    assert tool_name("POST", None, used, "addItem") == "add_item"
    assert tool_name("POST", None, used, "listItems") == "list_items"
    assert tool_name("POST", None, used, "checkout") == "checkout"


def test_server_action_tool_proposals_keep_the_action_identity(tmp_path):
    """A server action's exported function is its only identity.

    Without the handler fallback every action in a module came out as `create`,
    `create_2`, ... described `POST None.`, which the report can't tell apart.
    """
    actions = tmp_path / "app" / "actions"
    actions.mkdir(parents=True)
    (actions / "cart.ts").write_text(
        textwrap.dedent("""\
        "use server";

        export async function addItem(sku: string) {
          await db.insert(sku);
        }

        export async function listItems() {
          return db.select();
        }
        """),
        encoding="utf-8",
    )
    # An anonymous default export is named after its file, not `default`.
    (actions / "checkout.ts").write_text(
        textwrap.dedent("""\
        "use server";

        export default async function () {
          return true;
        }
        """),
        encoding="utf-8",
    )

    tools = {t.name: t for t in run_analysis(tmp_path).tools}
    assert sorted(tools) == ["add_item", "checkout", "list_items"]
    assert tools["add_item"].description == "POST server action addItem."
    assert tools["list_items"].description == "POST server action listItems."
    for tool in tools.values():
        assert not tool.include, "a server action has no URL to wire"
        assert not tool.exposable
        assert any("server action has no URL" in note for note in tool.notes), tool.notes


def test_json_types_and_schema():
    assert json_type("int") == {"type": "integer"}
    assert json_type("int | None") == {"type": "integer"}
    assert json_type("Optional[str]") == {"type": "string"}
    assert json_type("list[str]") == {"type": "array"}
    assert json_type("string[]") == {"type": "array"}
    assert json_type("InvoiceIn")["type"] == "object"
    schema = input_schema([Param("id", "int", True, "path"), Param("q", None, False, "query"), Param("{ params }")])
    assert schema == {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "description": "URL path parameter"},
            "q": {"type": "string", "description": "query-string parameter"},
        },
        "additionalProperties": False,
        "required": ["id"],
    }
    header_cookie = input_schema([Param("token", "str", True, "header"), Param("sid", "str", True, "cookie")])
    assert header_cookie["properties"]["token"]["description"] == "HTTP header"
    assert header_cookie["properties"]["sid"]["description"] == "HTTP cookie"


def test_writes_start_excluded_and_reads_included():
    tools = {t.name: t for t in run_analysis(FIXTURES / "flask_shop").tools}
    assert tools["get_orders_by_order_id"].include and tools["get_orders_by_order_id"].safe
    checkout = tools["checkout_orders_by_order_id"]
    assert checkout.risk == "high_risk" and not checkout.include and not checkout.safe
    assert "no authentication detected on this write" in checkout.notes
    assert checkout.input_schema["required"] == ["order_id", "card_token"]


def test_non_http_flows_get_no_tools_and_any_method_is_not_exposable(tmp_path):
    a = run_analysis(FIXTURES / "express_store")
    assert {t.flow_id for t in a.tools} <= {f.id for f in a.flows if f.entry_kind == "http_route"}
    (tmp_path / "urls.py").write_text("from django.urls import path\nfrom ext import v\nurlpatterns = [path('x/', v.view)]\n")
    (tool,) = run_analysis(tmp_path).tools
    assert not tool.exposable and not tool.include


def test_placeholder_marker_strip_matches_the_regex():
    # F4: the linear strip removes exactly what `<[^>]*>` removes -- every
    # string of length 0-5 over a 9-character alphabet (66,430 strings) and
    # 2,000 pseudo-random longer ones agree -- and a long `<` run without
    # `>` (which made the regex x4-per-doubling quadratic) is linear and
    # kept unchanged.
    alphabet = "<>{}?./ a"
    strings = [
        "".join(chars)
        for length in range(6)
        for chars in itertools.product(alphabet, repeat=length)
    ]
    assert len(strings) == 66_430
    for s in strings:
        assert _strip_placeholder_markers(s) == _PLACEHOLDER_MARKER_RE.sub("", s)
    rng = random.Random(1234)
    for _ in range(2_000):
        s = "".join(rng.choice(alphabet) for _ in range(30))
        assert _strip_placeholder_markers(s) == _PLACEHOLDER_MARKER_RE.sub("", s)
    long = "/" + "<" * 200_000
    start = time.perf_counter()
    assert _strip_placeholder_markers(long) == long
    assert time.perf_counter() - start < 1.0
