"""Offline tests for the read-only EDI X12 / UN/EDIFACT adapter."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.edi_adapter import EdiAdapter, parse_edi_document
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    EdiAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "edi"


def _copy_fixtures(target_dir: Path, names: list[str] | None = None) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    for src in sorted(FIXTURES_DIR.iterdir()):
        if names is None or src.name in names:
            shutil.copy2(src, target_dir / src.name)
    return target_dir


def _settings(folder_path: Path, **folder_overrides) -> EdiAdapterSettings:
    folder = {
        "name": "inbound",
        "path": str(folder_path),
        **folder_overrides,
    }
    return EdiAdapterSettings(folders=[folder])


def test_discover_tools_exposes_closed_read_only_schemas(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound")
    adapter = EdiAdapter("edi", _settings(inbound))

    tools = adapter.discover_tools()
    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == {"edi_list_documents", "edi_get_document"}

    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert tool.input_schema["properties"]["folder"]["enum"] == ["inbound"]
        assert tool.metadata["adapter_type"] == "edi"
        assert tool.metadata["side_effect"] == "read"


def test_settings_reject_removed_noop_and_invalid_fields():
    with pytest.raises(ValidationError):
        EdiAdapterSettings(
            allow_write_operations=False,
            folders=[{"name": "inbound", "path": "/tmp/a"}],
        )

    with pytest.raises(ValidationError):
        EdiAdapterSettings(
            timeout_seconds=5.0,
            folders=[{"name": "inbound", "path": "/tmp/a"}],
        )

    with pytest.raises(ValidationError):
        EdiAdapterSettings(
            folders=[{"name": "inbound", "path": "/tmp/a", "write": False}],
        )

    with pytest.raises(ValidationError, match="unknown text encoding"):
        EdiAdapterSettings(
            folders=[{"name": "inbound", "path": "/tmp/a", "encoding": "not-a-codec"}],
        )

    with pytest.raises(ValidationError):
        EdiAdapterSettings(
            max_scan_files=0,
            folders=[{"name": "inbound", "path": "/tmp/a"}],
        )


def test_settings_reject_duplicate_folders_and_blank_values():
    with pytest.raises(ValidationError, match="duplicate folder name"):
        EdiAdapterSettings(
            folders=[
                {"name": "dup", "path": "/tmp/a"},
                {"name": "dup", "path": "/tmp/b"},
            ]
        )

    with pytest.raises(ValidationError):
        EdiAdapterSettings(folders=[{"name": "   ", "path": "/tmp/a"}])


def test_list_and_parse_x12_documents(tmp_path):
    inbound = _copy_fixtures(
        tmp_path / "inbound", ["po_850.x12", "invoice_810.x12", "asn_856.x12"]
    )
    adapter = EdiAdapter("edi", _settings(inbound, format="x12"))

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert listed["folder"] == "inbound"
    assert listed["count"] == 3
    assert listed["truncated"] is False
    assert {d["filename"] for d in listed["documents"]} == {
        "asn_856.x12",
        "invoice_810.x12",
        "po_850.x12",
    }

    filtered = asyncio.run(
        adapter.invoke(
            "edi_list_documents",
            {"folder": "inbound", "transaction_set": "850", "limit": 5},
        )
    )
    assert filtered["count"] == 1
    assert filtered["documents"][0]["filename"] == "po_850.x12"
    assert filtered["documents"][0]["control_number"] == "000000001"

    po = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "po_850.x12"}
        )
    )
    assert po["format"] == "x12"
    assert po["interchange"]["sender_id"] == "SENDER1"
    tx = po["transaction_sets"][0]
    assert tx["transaction_set"] == "850"
    assert tx["summary"]["purchase_order_number"] == "PO-2026-1001"
    assert tx["summary"]["line_items"][0]["quantity"] == "25"

    inv = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "invoice_810.x12"}
        )
    )
    assert inv["transaction_sets"][0]["summary"]["invoice_number"] == "INV-9001"
    assert inv["transaction_sets"][0]["summary"]["total_amount_cents"] == "48750"

    asn = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "asn_856.x12"}
        )
    )
    assert asn["transaction_sets"][0]["summary"]["shipment_id"] == "SHIP-777"


def test_list_and_parse_edifact_documents_with_release_escape(tmp_path):
    inbound = _copy_fixtures(
        tmp_path / "inbound", ["orders.edifact", "invoic.edifact"]
    )
    adapter = EdiAdapter("edi", _settings(inbound, format="edifact"))

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert listed["count"] == 2
    assert {tuple(d["transaction_sets"]) for d in listed["documents"]} == {
        ("INVOIC",),
        ("ORDERS",),
    }

    orders = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "orders.edifact"}
        )
    )
    assert orders["format"] == "edifact"
    assert orders["interchange"]["sender_id"] == "BUYER1"
    tx = orders["transaction_sets"][0]
    assert tx["transaction_set"] == "ORDERS"
    assert tx["summary"]["document_number"] == "PO-EDIFACT-42"
    assert tx["summary"]["parties"][0]["name"] == "Acme GmbH'Berlin"

    invoic = asyncio.run(
        adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "invoic.edifact"}
        )
    )
    assert invoic["transaction_sets"][0]["summary"]["monetary_amounts"][0] == {
        "qualifier": "77",
        "amount": "487.50",
        "currency": "EUR",
    }


def test_transaction_set_and_format_allowlists_enforced(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound")
    adapter = EdiAdapter(
        "edi",
        _settings(inbound, format="x12", transaction_sets=["850"]),
    )

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert [d["filename"] for d in listed["documents"]] == ["po_850.x12"]

    with pytest.raises(AdapterError, match="not in allowlist"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "invoice_810.x12"}
            )
        )

    with pytest.raises(AdapterError, match="Expected X12"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "orders.edifact"}
            )
        )

    with pytest.raises(AdapterError, match="not allowlisted"):
        asyncio.run(
            adapter.invoke(
                "edi_list_documents", {"folder": "inbound", "transaction_set": "810"}
            )
        )


def test_path_traversal_symlink_escape_and_size_caps(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound", ["po_850.x12"])
    outside = tmp_path / "secret.edi"
    shutil.copy2(FIXTURES_DIR / "po_850.x12", outside)
    symlink = inbound / "escape.edi"
    symlink.symlink_to(outside)

    bad_ext = inbound / "notes.json"
    bad_ext.write_text("{}", encoding="utf-8")

    corrupt = inbound / "broken.edi"
    corrupt.write_text("not-an-edi-file", encoding="utf-8")

    adapter = EdiAdapter("edi", _settings(inbound))

    for bad_name in ["../secret.edi", "sub/po_850.x12", "..", ".", "escape.edi"]:
        with pytest.raises(AdapterError):
            asyncio.run(
                adapter.invoke(
                    "edi_get_document", {"folder": "inbound", "filename": bad_name}
                )
            )

    with pytest.raises(AdapterError, match="extension"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "notes.json"}
            )
        )

    with pytest.raises(AdapterError, match="Unrecognized EDI format"):
        asyncio.run(
            adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "broken.edi"}
            )
        )

    tiny_adapter = EdiAdapter("edi", EdiAdapterSettings(folders=[{"name": "inbound", "path": str(inbound)}], max_file_bytes=32))
    with pytest.raises(AdapterError, match="max_file_bytes"):
        asyncio.run(
            tiny_adapter.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "po_850.x12"}
            )
        )


def test_missing_directory_and_malformed_envelopes():
    adapter = EdiAdapter(
        "edi",
        EdiAdapterSettings(folders=[{"name": "inbound", "path": "/nonexistent/edi/dir"}]),
    )
    with pytest.raises(AdapterError, match="does not exist"):
        asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))

    with pytest.raises(AdapterError, match="missing 106-character ISA"):
        parse_edi_document("ISA*00*short~", "x12")

    with pytest.raises(AdapterError, match="missing UNB/UNH"):
        parse_edi_document("UNA:+.? 'UNZ+0+1'", "edifact")


def test_server_end_to_end_call_is_audited(tmp_path):
    inbound = _copy_fixtures(tmp_path / "inbound", ["po_850.x12", "orders.edifact"])
    audit_path = tmp_path / "audit.jsonl"

    adapter_cfg = AdapterConfig(
        id="partner_edi",
        type="edi",
        config={
            "folders": [
                {
                    "name": "inbound",
                    "path": str(inbound),
                    "transaction_sets": ["850", "ORDERS"],
                }
            ]
        },
    )
    assert isinstance(build_adapter(adapter_cfg), EdiAdapter)

    config = Legacy2McpConfig(
        server=ServerConfig(name="edi-test"),
        adapters=[adapter_cfg],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit_path))),
    )
    app = Legacy2McpApp(config)
    try:
        assert "partner_edi_list_documents" in app._tools
        assert "partner_edi_get_document" in app._tools

        result = asyncio.run(
            app._dispatch(
                "partner_edi_get_document",
                {"folder": "inbound", "filename": "po_850.x12"},
            )
        )
        payload = json.loads(result[0].text)
        assert payload["transaction_sets"][0]["transaction_set"] == "850"

        events = [
            json.loads(line)["event"]
            for line in audit_path.read_text(encoding="utf-8").strip().splitlines()
        ]
        assert "tool_call_start" in events
        assert "tool_call_success" in events
    finally:
        app.close()


def test_list_documents_orders_newest_first_and_caps_max_scan_files(tmp_path):
    inbound = _copy_fixtures(
        tmp_path / "inbound", ["po_850.x12", "invoice_810.x12", "asn_856.x12"]
    )
    os.utime(inbound / "po_850.x12", (1_000, 1_000))
    os.utime(inbound / "invoice_810.x12", (2_000, 2_000))
    os.utime(inbound / "asn_856.x12", (3_000, 3_000))

    adapter = EdiAdapter(
        "edi",
        EdiAdapterSettings(
            folders=[{"name": "inbound", "path": str(inbound)}],
            max_scan_files=2,
        ),
    )

    listed = asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    assert [d["filename"] for d in listed["documents"]] == ["asn_856.x12", "invoice_810.x12"]
    assert listed["truncated"] is True

    # Oldest file (po_850.x12) lies past max_scan_files=2, so filtered scan stays bounded.
    missed = asyncio.run(
        adapter.invoke(
            "edi_list_documents",
            {"folder": "inbound", "transaction_set": "850"},
        )
    )
    assert missed["count"] == 0
    assert missed["documents"] == []
    assert missed["truncated"] is True


def test_invoke_offloads_file_work_to_asyncio_to_thread(tmp_path, monkeypatch):
    inbound = _copy_fixtures(tmp_path / "inbound", ["po_850.x12"])
    adapter = EdiAdapter("edi", _settings(inbound))

    calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)

    asyncio.run(adapter.invoke("edi_list_documents", {"folder": "inbound"}))
    asyncio.run(
        adapter.invoke("edi_get_document", {"folder": "inbound", "filename": "po_850.x12"})
    )
    assert calls == ["_list_documents", "_get_document"]


def test_error_messages_do_not_leak_host_paths(tmp_path):
    inbound = _copy_fixtures(tmp_path / "secret-host-dir", ["po_850.x12"])
    adapter = EdiAdapter("edi", _settings(inbound))

    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(
            adapter.invoke(
                "edi_get_document",
                {"folder": "inbound", "filename": "does_not_exist.x12"},
            )
        )
    msg = str(exc_info.value)
    assert "does_not_exist.x12" in msg
    assert "inbound" in msg
    assert "secret-host-dir" not in msg
    assert str(tmp_path) not in msg


def test_latin1_fallback_and_explicit_folder_encoding(tmp_path):
    inbound = tmp_path / "inbound"
    inbound.mkdir()
    latin1_edifact = (
        "UNA:+.? '"
        "UNB+UNOC:3+BUYER1:14+SELLER1:14+261218:1030+42'"
        "UNH+1+ORDERS:D:96A:UN'"
        "BGM+220+PO-42+9'"
        "NAD+BY+12345++M\u00fcller & Caf\u00e9 GmbH'"
        "UNT+4+1'"
        "UNZ+1+42'"
    )
    (inbound / "latin1.edifact").write_bytes(latin1_edifact.encode("latin-1"))

    default_adapter = EdiAdapter("edi", _settings(inbound, format="edifact"))
    doc = asyncio.run(
        default_adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "latin1.edifact"}
        )
    )
    assert doc["transaction_sets"][0]["summary"]["parties"][0]["name"] == "Müller & Café GmbH"

    strict_utf8 = EdiAdapter(
        "edi", _settings(inbound, format="edifact", encoding="utf-8")
    )
    with pytest.raises(AdapterError, match="as utf-8"):
        asyncio.run(
            strict_utf8.invoke(
                "edi_get_document", {"folder": "inbound", "filename": "latin1.edifact"}
            )
        )

    cp1252_edifact = latin1_edifact.replace("PO-42", "PO-\u20ac42")
    (inbound / "cp1252.edifact").write_bytes(cp1252_edifact.encode("cp1252"))
    cp1252_adapter = EdiAdapter(
        "edi", _settings(inbound, format="edifact", encoding="cp1252")
    )
    cp_doc = asyncio.run(
        cp1252_adapter.invoke(
            "edi_get_document", {"folder": "inbound", "filename": "cp1252.edifact"}
        )
    )
    assert cp_doc["transaction_sets"][0]["summary"]["document_number"] == "PO-€42"
