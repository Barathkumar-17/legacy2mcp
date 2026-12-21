"""Offline tests for the read-only HL7 v2 (MLLP) adapter, against a fake endpoint."""

from __future__ import annotations

import asyncio
import json
import sys
import threading

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.hl7_adapter import Hl7Adapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Hl7AdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter
from tests.mock_mllp_service import FakeMllpEndpoint, field, frame, rsp_k22

PATIENT = "MRN-48151623"
NAME = "DOE^JANE"

QBP_QUERY = {
    "name": "patient",
    "message_type": "QBP",
    "trigger_event": "Q22",
    "message_structure": "QBP_Q21",
    "query_name": "Q22^Find Candidates^HL7",
    "max_rows": 5,
    "params": [
        {"name": "patient_id", "field": 3, "pattern": "[A-Z0-9-]+", "description": "MRN"},
        {"name": "family_name", "field": 4, "required": False},
    ],
}
QRY_QUERY = {
    "name": "demographics",
    "message_type": "QRY",
    "trigger_event": "A19",
    "query_name": "DEM",
    "params": [{"name": "patient_id", "field": 8}],
}


def _settings(endpoint=None, **overrides) -> Hl7AdapterSettings:
    values = {
        "host": endpoint.host if endpoint else "127.0.0.1",
        "port": endpoint.port if endpoint else 1,
        "timeout_seconds": 2.0,
        "queries": [QBP_QUERY, QRY_QUERY],
        **overrides,
    }
    return Hl7AdapterSettings(**values)


def _answering(patients=((PATIENT, NAME),)):
    return lambda request: rsp_k22(request, list(patients))


def _call(adapter, tool, arguments):
    return asyncio.run(adapter.invoke(tool, arguments))


# -- discovery ---------------------------------------------------------------


def test_discover_tools_are_closed_read_only_and_allowlisted():
    tools = {t.name: t for t in Hl7Adapter("hl7", _settings()).discover_tools()}
    assert set(tools) == {"hl7_query_patient", "hl7_query_demographics", "hl7_parse_message"}
    for tool in tools.values():
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"
        assert tool.metadata["adapter_type"] == "hl7"
    patient = tools["hl7_query_patient"].input_schema
    assert patient["required"] == ["patient_id"]
    assert patient["properties"]["limit"]["maximum"] == 5
    assert patient["properties"]["patient_id"]["maxLength"] == 64
    assert tools["hl7_query_patient"].metadata["audit_log_arguments"] == ["limit"]
    assert tools["hl7_parse_message"].metadata["audit_log_arguments"] == []


def test_allow_write_operations_adds_no_tools():
    default = {t.name for t in Hl7Adapter("hl7", _settings()).discover_tools()}
    opted_in = Hl7Adapter("hl7", _settings(allow_write_operations=True)).discover_tools()
    assert {t.name for t in opted_in} == default
    assert all(t.metadata["side_effect"] == "read" for t in opted_in)


def test_parse_tool_can_be_turned_off_and_redaction_too():
    adapter = Hl7Adapter(
        "hl7", _settings(enable_parse_tool=False, redact_audit_arguments=False)
    )
    tools = adapter.discover_tools()
    assert [t.name for t in tools] == ["hl7_query_patient", "hl7_query_demographics"]
    assert all("audit_log_arguments" not in t.metadata for t in tools)


@pytest.mark.parametrize(
    "bad",
    [
        {"message_type": "ADT"},
        {"message_type": "ORM"},
        {"trigger_event": "a19"},
        {"query_name": "Q22|x"},
        {"query_name": "Q22\rPID|1"},
        {"params": []},
        {"params": [{"name": "a", "field": 2}]},
        {"params": [{"name": "limit", "field": 3}]},
        {"params": [{"name": "a", "field": 3}, {"name": "b", "field": 3}]},
        {"params": [{"name": "a", "field": 3}, {"name": "a", "field": 4}]},
        {"params": [{"name": "a", "field": 3, "pattern": "("}]},
        {"surprise": True},
    ],
)
def test_query_settings_reject_unsafe_shapes(bad):
    with pytest.raises(ValidationError):
        _settings(queries=[{**QBP_QUERY, **bad}])


@pytest.mark.parametrize(
    "bad",
    [
        {"message_type": "QRY", "trigger_event": "A19", "query_name": "DEM",
         "params": [{"name": "a", "field": 9}]},
        {"message_type": "QRY", "trigger_event": "A19", "query_name": "DEM",
         "params": [{"name": "a", "field": 3}]},
        {"message_type": "QRY", "trigger_event": "A19", "query_name": "DEM",
         "params": [{"name": "a", "field": 13}]},
    ],
)
def test_qry_parameters_must_use_free_qrd_fields(bad):
    with pytest.raises(ValidationError):
        _settings(queries=[{**QRY_QUERY, **bad}])


@pytest.mark.parametrize(
    "bad",
    [
        {"host": ""},
        {"host": "http://emr.example"},
        {"host": "emr host"},
        {"port": 0},
        {"port": 70000},
        {"sending_application": "A|B"},
        {"hl7_version": "3.0"},
        {"timeout_seconds": 0},
        {"queries": [], "enable_parse_tool": False},
        {"queries": [QBP_QUERY, QBP_QUERY]},
        {"password": "x"},
    ],
)
def test_adapter_settings_reject_bad_values(bad):
    with pytest.raises(ValidationError):
        _settings(**bad)


@pytest.mark.parametrize("key", ["password", "token", "secret", "psk", "api_key", "username"])
def test_no_inline_secret_settings_exist(key):
    # MLLP has no login, so there is no credential to configure, in YAML or from
    # the environment; a secret pasted into the config is refused, not ignored.
    with pytest.raises(ValidationError):
        _settings(**{key: "hunter2"})


def test_default_tools_are_all_reads_and_nothing_can_send_a_write():
    tools = Hl7Adapter("hl7", _settings(allow_write_operations=False)).discover_tools()
    assert all(t.metadata["side_effect"] == "read" and not t.metadata.get("write") for t in tools)
    assert not any(w in t.name for t in tools for w in ("adt", "orm", "send", "write", "admit"))


def test_build_adapter_returns_hl7_adapter_and_rejects_wrong_type():
    config = AdapterConfig(id="hl7", type="hl7", config={"host": "h", "port": 2575})
    assert isinstance(build_adapter(config), Hl7Adapter)
    with pytest.raises(ValueError, match="not 'hl7'"):
        AdapterConfig(id="x", type="rest", config={}).hl7_settings()


# -- queries over MLLP ---------------------------------------------------------


def test_qbp_query_sends_a_well_formed_message_and_returns_parsed_segments():
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, receiving_application="EMR"))
        result = _call(adapter, "hl7_query_patient", {"patient_id": PATIENT, "limit": 3})

    sent = endpoint.requests[0].split("\r")
    assert sent[0].startswith("MSH|^~\\&|LEGACY2MCP|LEGACY2MCP|EMR||")
    assert field(endpoint.requests[0], "MSH", 9) == "QBP^Q22^QBP_Q21"
    assert field(endpoint.requests[0], "MSH", 12) == "2.5"
    ctrl = field(endpoint.requests[0], "MSH", 10)
    assert sent[1] == f"QPD|Q22^Find Candidates^HL7|{ctrl}|{PATIENT}|"
    assert sent[2] == "RCP|I|3^RD"
    assert [line[:3] for line in sent if line] == ["MSH", "QPD", "RCP"]

    assert result["message_type"] == "RSP^K22^RSP_K21"
    assert result["acknowledgement_code"] == "AA"
    assert result["query_status"] == "OK"
    assert [s["name"] for s in result["segments"]] == ["MSH", "MSA", "QAK", "QPD", "PID"]
    pid = result["segments"][-1]
    assert pid["fields"]["3"] == f"{PATIENT}^^^FAKE^MR"
    assert pid["fields"]["5"] == NAME
    assert "4" not in pid["fields"]  # empty fields are left out
    json.dumps(result)  # plain JSON


def test_msh_numbering_matches_the_standard():
    with FakeMllpEndpoint(_answering()) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint)), "hl7_query_patient",
                       {"patient_id": PATIENT})
    msh = result["segments"][0]["fields"]
    assert msh["1"] == "|" and msh["2"] == "^~\\&" and msh["9"] == "RSP^K22^RSP_K21"


def test_qry_query_uses_the_qrd_segment():
    def responder(request):
        ctrl = field(request, "MSH", 10)
        return frame(
            "MSH|^~\\&|EMR|HOSP|L|L|20260101||ADR^A19|1|P|2.3\r"
            f"MSA|AA|{ctrl}\rPID|1||{PATIENT}\r"
        )

    with FakeMllpEndpoint(responder) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint)), "hl7_query_demographics",
                       {"patient_id": PATIENT})
    sent = endpoint.requests[0].split("\r")
    assert field(endpoint.requests[0], "MSH", 9) == "QRY^A19"
    qrd = sent[1].split("|")
    assert qrd[0] == "QRD" and qrd[2:4] == ["R", "I"] and qrd[7] == "50^RD"
    assert qrd[8] == PATIENT and qrd[9] == "DEM"
    assert len(sent) == 3  # MSH, QRD, trailing empty: no RCP for QRY
    assert result["segments"][-1]["fields"]["3"] == PATIENT


def test_no_match_is_an_empty_result_not_an_error():
    with FakeMllpEndpoint(_answering(patients=())) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint)), "hl7_query_patient",
                       {"patient_id": PATIENT})
    assert result["query_status"] == "NF"
    assert [s["name"] for s in result["segments"]] == ["MSH", "MSA", "QAK", "QPD"]


def test_large_answers_are_cut_at_max_segments():
    patients = [(f"P{i}", "X^Y") for i in range(20)]
    with FakeMllpEndpoint(_answering(patients)) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint, max_segments=6)),
                       "hl7_query_patient", {"patient_id": PATIENT})
    assert result["truncated"] is True
    assert len(result["segments"]) == 6
    assert result["segment_count"] == 24


@pytest.mark.parametrize(
    "bad_value",
    ["A|B", "A^B", "A~B", "A\\B", "A&B", "A\rPID|1", "A\nB", "A\x0bB", "A\x1cB", "A\x00B"],
)
def test_values_with_hl7_syntax_never_reach_the_wire(bad_value):
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, queries=[
            {**QBP_QUERY, "params": [{"name": "patient_id", "field": 3}]}]))
        with pytest.raises(AdapterError) as err:
            _call(adapter, "hl7_query_patient", {"patient_id": bad_value})
    assert endpoint.requests == []
    assert bad_value not in str(err.value)


def test_adapter_rechecks_pattern_length_and_required_itself():
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint))
        adapter.discover_tools()
        for arguments in ({"patient_id": "lowercase"}, {"patient_id": "A" * 65}, {},
                          {"patient_id": ""}, {"patient_id": 5}):
            with pytest.raises(AdapterError):
                _call(adapter, "hl7_query_patient", arguments)
    assert endpoint.requests == []


@pytest.mark.parametrize("limit", [0, 6, True, "5|X", 2.5])
def test_adapter_rechecks_limit_itself(limit):
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint))
        with pytest.raises(AdapterError, match="'limit' must be"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT, "limit": limit})
    assert endpoint.requests == []


def test_unknown_tool_is_an_adapter_error():
    adapter = Hl7Adapter("hl7", _settings())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Unknown tool"):
        _call(adapter, "hl7_send_adt", {})


# -- backend failures ----------------------------------------------------------


@pytest.mark.parametrize(
    ("responder", "text"),
    [
        (lambda r: rsp_k22(r, [(PATIENT, NAME)], ack="AE"), "acknowledgement code AE"),
        (lambda r: rsp_k22(r, [(PATIENT, NAME)], ack="AR"), "acknowledgement code AR"),
        (lambda r: rsp_k22(r.replace("QPD|", "QPD|"), []).replace(b"|NF", b"|AE"), "query status AE"),
        (lambda r: frame("MSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\rMSA|AA|OTHER\r"), "control id"),
        (lambda r: frame(f"MSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\rPID|1||{PATIENT}\r"), "no MSA"),
        (lambda r: frame(f"MSH|^~\\&|E|H|L|L|2026||ACK|1|P|2.5\rMSA||{field(r, 'MSH', 10)}\r"),
         "no valid acknowledgement code"),
        (lambda r: frame(f"MSH|^~\\&|E|H|L|L|2026||ACK|1|P|2.5\rMSA|ZZ|{field(r, 'MSH', 10)}\r"),
         "no valid acknowledgement code"),
        (lambda r: b"HTTP/1.1 200 OK\r\n\r\n" + b"\x1c\x0d", "not an MLLP frame"),
        (lambda r: frame("this is not hl7"), "start with an MSH"),
        (lambda r: frame("MSH"), "could not be parsed"),
        (lambda r: frame("MSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\r").replace(b"MSH", b"MSH\xff", 1),
         "not valid UTF-8"),
        (lambda r: None, "closed the connection"),
        (lambda r: b"\x0bMSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\r", "closed the connection"),
    ],
)
def test_backend_failures_raise_adapter_error_without_phi(responder, text):
    with FakeMllpEndpoint(responder) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint))
        with pytest.raises(AdapterError, match=text) as err:
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
    assert PATIENT not in str(err.value) and NAME not in str(err.value)


def test_refused_connection_is_an_adapter_error():
    with FakeMllpEndpoint(_answering()) as endpoint:
        port = endpoint.port
    adapter = Hl7Adapter("hl7", _settings(host="127.0.0.1", port=port))
    with pytest.raises(AdapterError, match=f"127.0.0.1:{port}"):
        _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})


def test_silent_endpoint_times_out():
    release = threading.Event()

    def hang(_request):
        release.wait(5)
        return None

    with FakeMllpEndpoint(hang) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, timeout_seconds=0.3))
        try:
            with pytest.raises(AdapterError, match="did not answer in time"):
                _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
        finally:
            release.set()


def test_oversized_reply_is_refused():
    big = frame("MSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\r" + "NTE|1||" + "x" * 5000 + "\r")
    with FakeMllpEndpoint(lambda r: big) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, max_response_bytes=1024))
        with pytest.raises(AdapterError, match="max_response_bytes"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})


def test_tls_against_a_plaintext_endpoint_fails_cleanly():
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, tls=True, timeout_seconds=0.5))
        with pytest.raises(AdapterError, match="Could not exchange"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})


def test_missing_hl7_package_is_a_clear_error_but_listing_still_works(monkeypatch):
    monkeypatch.setitem(sys.modules, "hl7", None)
    adapter = Hl7Adapter("hl7", _settings())
    assert len(adapter.discover_tools()) == 3
    with pytest.raises(AdapterError, match=r"legacy2mcp\[hl7\]"):
        _call(adapter, "hl7_parse_message", {"message": "MSH|^~\\&|A"})


# -- parse tool ----------------------------------------------------------------

MESSAGE = (
    "MSH|^~\\&|EMR|HOSP|LAB|LAB|20260101||ORU^R01|C9|P|2.5\r"
    "PID|1||123^^^MR||DOE^JANE~ROE^J\r"
    "OBX|1|NM|GLU||5.4|mmol/L\r"
)


@pytest.mark.parametrize(
    "text",
    [MESSAGE, MESSAGE.replace("\r", "\n"), MESSAGE.replace("\r", "\r\n"),
     "\x0b" + MESSAGE + "\x1c\r"],
)
def test_parse_message_accepts_common_line_endings_and_framing(text):
    adapter = Hl7Adapter("hl7", _settings())
    result = _call(adapter, "hl7_parse_message", {"message": text})
    assert result["message_type"] == "ORU^R01"
    assert result["message_control_id"] == "C9"
    assert result["acknowledgement_code"] is None
    assert [s["name"] for s in result["segments"]] == ["MSH", "PID", "OBX"]
    assert result["segments"][1]["fields"]["5"] == "DOE^JANE~ROE^J"


@pytest.mark.parametrize("text", ["PID|1", "hello", "  ", "\r\r"])
def test_parse_message_rejects_text_that_is_not_hl7(text):
    with pytest.raises(AdapterError):
        _call(Hl7Adapter("hl7", _settings()), "hl7_parse_message", {"message": text})


def test_parse_message_respects_size_limit_and_never_connects():
    adapter = Hl7Adapter("hl7", _settings(port=1, max_response_bytes=1024))
    with pytest.raises(AdapterError, match="max_response_bytes"):
        _call(adapter, "hl7_parse_message", {"message": MESSAGE + "NTE|" + "x" * 2000})
    assert _call(adapter, "hl7_parse_message", {"message": MESSAGE})["segment_count"] == 3


# -- through the server: audit logging and redaction -----------------------------


def _app(tmp_path, endpoint, **overrides):
    audit = tmp_path / "audit.jsonl"
    config = Legacy2McpConfig(
        server=ServerConfig(name="t"),
        adapters=[AdapterConfig(id="hl7", type="hl7", config={
            "host": endpoint.host, "port": endpoint.port, "timeout_seconds": 2.0,
            "queries": [QBP_QUERY], **overrides})],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit))),
    )
    return Legacy2McpApp(config), audit


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_end_to_end_call_is_audited_without_patient_identifiers(tmp_path):
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint)
        assert {"hl7_query_patient", "hl7_parse_message"} <= set(app._tools)
        content = asyncio.run(app._dispatch("hl7_query_patient",
                                            {"patient_id": PATIENT, "limit": 2}))
        asyncio.run(app._dispatch("hl7_parse_message", {"message": MESSAGE}))
    assert json.loads(content[0].text)["acknowledgement_code"] == "AA"

    events = _events(audit)
    assert [e["event"] for e in events] == [
        "tool_call_start", "tool_call_success", "tool_call_start", "tool_call_success"]
    assert events[0]["tool"] == "hl7_query_patient"
    assert events[0]["arguments"] == {"patient_id": "[redacted]", "limit": 2}
    assert events[2]["arguments"] == {"message": "[redacted]"}
    assert PATIENT not in audit.read_text() and "DOE" not in audit.read_text()


def test_failures_are_audited_without_echoing_values(tmp_path):
    with FakeMllpEndpoint(lambda r: rsp_k22(r, [], ack="AR")) as endpoint:
        app, audit = _app(tmp_path, endpoint)
        with pytest.raises(ValueError, match="rejected"):
            asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": PATIENT}))
        with pytest.raises(ValueError):  # fails the pattern: schema validation
            asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": "bad value"}))
    events = _events(audit)
    assert [e["event"] for e in events] == [
        "tool_call_start", "tool_call_error", "tool_call_start", "tool_call_error"]
    assert "acknowledgement code AR" in events[1]["error"]
    assert events[3]["error"] == "Arguments failed schema validation."
    assert "bad value" not in audit.read_text() and PATIENT not in audit.read_text()


def test_undeclared_arguments_are_redacted_too(tmp_path):
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint)
        with pytest.raises(ValueError):  # not in the schema
            asyncio.run(app._dispatch("hl7_query_patient",
                                      {"patient_id": PATIENT, "patient_name": "DOE"}))
    assert _events(audit)[0]["arguments"] == {
        "patient_id": "[redacted]", "patient_name": "[redacted]"}
    assert "DOE" not in audit.read_text()


def test_redaction_can_be_turned_off(tmp_path):
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint, redact_audit_arguments=False)
        asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": PATIENT}))
    assert _events(audit)[0]["arguments"] == {"patient_id": PATIENT}
