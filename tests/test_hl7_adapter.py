"""Offline tests for the read-only HL7 v2 (MLLP) adapter, against a fake endpoint."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import logging
import socket
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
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
    assert patient["properties"]["patient_id"]["pattern"] == "^(?:[A-Z0-9-]+)$"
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
        {"params": [{"name": "a", "field": 3, "pattern": "a)|(?:b"}]},
        {"params": [{"name": "a\n", "field": 3}]},
        {"name": "patient\n"},
        {"surprise": True},
    ],
)
def test_query_settings_reject_unsafe_shapes(bad):
    with pytest.raises(ValidationError):
        _settings(queries=[{**QBP_QUERY, **bad}])


@pytest.mark.skipif(sys.version_info < (3, 11), reason="only a deprecation warning before 3.11")
def test_pattern_that_would_break_the_tool_schema_is_refused():
    param = {"name": "a", "field": 3, "pattern": "(?i)abc"}
    with pytest.raises(ValidationError, match="not a valid regular expression"):
        _settings(queries=[{**QBP_QUERY, "params": [param]}])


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
        {"host": "emr.example:2575"},
        {"host": "[::1]:2575"},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": 601},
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
        adapter = Hl7Adapter("hl7", _settings(endpoint, receiving_application="EMR^1.2.3^ISO"))
        result = _call(adapter, "hl7_query_patient", {"patient_id": PATIENT, "limit": 3})

    sent = endpoint.requests[0].split("\r")
    assert sent[0].startswith("MSH|^~\\&|LEGACY2MCP|LEGACY2MCP|EMR^1.2.3^ISO||")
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
    assert result["acknowledgement_code"] == "AA"
    assert (result["segments"], result["segment_count"], result["truncated"]) == ([], 0, False)
    assert PATIENT not in json.dumps(result)  # not even the echoed query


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
    ["A|B", "A^B", "A~B", "A\\B", "A&B", "A\rPID|1", "A\nB", "A\x0bB", "A\x1cB", "A\x00B", "A\x85B", "A\ud800"],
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
        for arguments in ({"patient_id": "lowercase"}, {"patient_id": "GOOD bad"}, {"patient_id": "A" * 65}, {},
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
        (lambda r: rsp_k22(r, [(PATIENT, NAME)]).replace(b"\rQAK", b"\rMSA|AE|X\rQAK"), "more than one MSA"),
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


@pytest.mark.parametrize("end", [b"", b"\x1c"])
def test_reply_without_an_end_block_times_out(end):
    release = threading.Event()
    unfinished = b"\x0bMSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\rPID|1||" + PATIENT.encode() + end

    with FakeMllpEndpoint(lambda r: unfinished, hold_open=release) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, timeout_seconds=0.3))
        try:
            with pytest.raises(AdapterError, match="did not answer in time") as err:
                _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
        finally:
            release.set()
    assert PATIENT not in str(err.value)


def test_a_continued_reply_is_flagged_as_truncated():
    def responder(request):
        return rsp_k22(request, [(PATIENT, NAME)]).replace(b"\x1c", b"DSC|NEXT-PAGE|I\r\x1c")

    with FakeMllpEndpoint(responder) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint)), "hl7_query_patient",
                       {"patient_id": PATIENT})
    assert result["truncated"] is True and result["segment_count"] == len(result["segments"])


def _resolve_to(monkeypatch, *addresses):
    found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address) for address in addresses]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: found)


def test_every_address_of_a_host_shares_one_timeout(monkeypatch):
    _resolve_to(monkeypatch, *[("192.0.2.1", 1)] * 4)
    limits = []

    def stall(self, address):
        limits.append(self.gettimeout())
        time.sleep(self.gettimeout())
        raise TimeoutError

    monkeypatch.setattr(socket.socket, "connect", stall)
    with pytest.raises(AdapterError, match="did not answer in time"):
        _call(Hl7Adapter("hl7", _settings(host="emr.example", timeout_seconds=0.2)),
              "hl7_query_patient", {"patient_id": PATIENT})
    assert sum(limits) <= 0.2


def test_the_next_address_is_tried_when_one_refuses(monkeypatch):
    with FakeMllpEndpoint(_answering()) as closed:
        refused = (closed.host, closed.port)
    with FakeMllpEndpoint(_answering()) as endpoint:
        _resolve_to(monkeypatch, refused, (endpoint.host, endpoint.port))
        result = _call(Hl7Adapter("hl7", _settings(host="emr.example")), "hl7_query_patient",
                       {"patient_id": PATIENT})
    assert result["acknowledgement_code"] == "AA"


def test_slow_reply_cannot_outlast_the_timeout():
    # Every byte arrives well within the limit; only a total deadline stops this.
    slow = b"\x0bMSH|^~\\&|" + b"X" * 200
    with FakeMllpEndpoint(lambda r: slow, drip=0.05) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, timeout_seconds=0.4))
        started = time.monotonic()
        with pytest.raises(AdapterError, match="did not answer in time"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
    assert time.monotonic() - started < 3


def test_endless_reply_is_cut_off_at_the_size_limit():
    release = threading.Event()
    with FakeMllpEndpoint(lambda r: b"\x0b" + b"x" * 5000, hold_open=release) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, max_response_bytes=1024))
        try:
            with pytest.raises(AdapterError, match="max_response_bytes"):
                _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
        finally:
            release.set()


def test_host_name_that_cannot_be_encoded_is_an_adapter_error():
    with pytest.raises(AdapterError, match="Could not exchange"):
        _call(Hl7Adapter("hl7", _settings(host="a..b")), "hl7_query_patient", {"patient_id": PATIENT})


def test_oversized_reply_is_refused():
    big = frame("MSH|^~\\&|E|H|L|L|2026||RSP^K22|1|P|2.5\r" + "NTE|1||" + "x" * 5000 + "\r")
    with FakeMllpEndpoint(lambda r: big) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, max_response_bytes=1024))
        with pytest.raises(AdapterError, match="max_response_bytes"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})


def test_tls_against_a_plaintext_endpoint_fails_cleanly():
    with FakeMllpEndpoint(_answering()) as endpoint:
        adapter = Hl7Adapter("hl7", _settings(endpoint, tls=True, timeout_seconds=0.5))
        with pytest.raises(AdapterError, match="did not answer in time"):
            _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})
    assert endpoint.requests == []


def test_fake_endpoint_ignores_end_bytes_outside_an_mllp_frame():
    # A TLS greeting is mostly random, so it sometimes contains the end bytes.
    with FakeMllpEndpoint(_answering()) as endpoint:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=0.3) as sock:
            sock.sendall(b"\x16\x03\x01\x1c\x0d\xff")
            with pytest.raises(TimeoutError):
                sock.recv(1)
    assert endpoint.requests == []


def test_missing_hl7_package_is_a_clear_error_but_listing_still_works(monkeypatch):
    monkeypatch.setitem(sys.modules, "hl7", None)
    adapter = Hl7Adapter("hl7", _settings())
    assert len(adapter.discover_tools()) == 3
    with pytest.raises(AdapterError, match=r"legacy2mcp\[hl7\]"):
        _call(adapter, "hl7_parse_message", {"message": "MSH|^~\\&|A"})


# -- TLS -------------------------------------------------------------------------

KEY_PASSWORD = b"not-in-the-environment"


def _issue(name, issuer=None, *, is_ca=False):
    """A throwaway certificate for 127.0.0.1, signed by ``issuer`` or by itself."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_cert, issuer_key = issuer or (None, key)
    issuer_name = issuer_cert.subject if issuer_cert else subject
    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - day)
        .not_valid_after(now + day)
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .sign(issuer_key, hashes.SHA256())
    )
    return cert, key


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """Paths of a CA, and of server and client certificates it signed."""
    folder = tmp_path_factory.mktemp("pki")

    def write(name, data):
        path = folder / name
        path.write_bytes(data)
        return str(path)

    def key_pem(key, encryption):
        return key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption
        )

    pem = serialization.Encoding.PEM
    plain = serialization.NoEncryption()
    ca = _issue("test CA", is_ca=True)
    server, server_key = _issue("server", ca)
    client, client_key = _issue("client", ca)
    return SimpleNamespace(
        ca=write("ca.pem", ca[0].public_bytes(pem)),
        server_cert=write("server.pem", server.public_bytes(pem)),
        server_key=write("server.key", key_pem(server_key, plain)),
        client_cert=write("client.pem", client.public_bytes(pem)),
        client_key=write("client.key", key_pem(client_key, plain)),
        encrypted_key=write(
            "encrypted.key",
            key_pem(client_key, serialization.BestAvailableEncryption(KEY_PASSWORD)),
        ),
        not_pem=write("broken.pem", b"not a certificate"),
    )


def _server_context(pki, *, require_client=False):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(pki.server_cert, pki.server_key)
    if require_client:
        context.load_verify_locations(pki.ca)
        context.verify_mode = ssl.CERT_REQUIRED
    return context


def _tls_call(endpoint, **overrides):
    adapter = Hl7Adapter("hl7", _settings(endpoint, tls=True, **overrides))
    return _call(adapter, "hl7_query_patient", {"patient_id": PATIENT})


def test_tls_query_trusts_the_ca_named_by_the_environment(pki, monkeypatch):
    monkeypatch.setenv("HL7_CA", pki.ca)
    with FakeMllpEndpoint(_answering(), ssl_context=_server_context(pki)) as endpoint:
        result = _tls_call(endpoint, tls_ca_file_env="HL7_CA")
    assert result["segments"][-1]["fields"]["5"] == NAME


def test_tls_refuses_an_untrusted_server_before_sending_the_query(pki):
    with FakeMllpEndpoint(_answering(), ssl_context=_server_context(pki)) as endpoint:
        with pytest.raises(AdapterError, match="CERTIFICATE_VERIFY_FAILED"):
            _tls_call(endpoint)
    assert endpoint.requests == []


def test_tls_refuses_a_certificate_for_another_host(pki, monkeypatch):
    monkeypatch.setenv("HL7_CA", pki.ca)
    with FakeMllpEndpoint(_answering(), ssl_context=_server_context(pki)) as endpoint:
        with pytest.raises(AdapterError, match="CERTIFICATE_VERIFY_FAILED"):
            _tls_call(endpoint, host="localhost", tls_ca_file_env="HL7_CA")
    assert endpoint.requests == []


def test_mutual_tls_sends_the_client_certificate(pki, monkeypatch):
    monkeypatch.setenv("HL7_CA", pki.ca)
    monkeypatch.setenv("HL7_CERT", pki.client_cert)
    monkeypatch.setenv("HL7_KEY", pki.client_key)
    context = _server_context(pki, require_client=True)
    with FakeMllpEndpoint(_answering(), ssl_context=context) as endpoint:
        result = _tls_call(endpoint, tls_ca_file_env="HL7_CA",
                           tls_client_cert_env="HL7_CERT", tls_client_key_env="HL7_KEY")
        assert result["acknowledgement_code"] == "AA"
        with pytest.raises(AdapterError, match="Could not exchange"):
            _tls_call(endpoint, tls_ca_file_env="HL7_CA")
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize(
    ("env", "text"),
    [
        ({"HL7_CA": None}, "'HL7_CA' is not set"),
        ({"HL7_CA": "/no/such/file.pem"}, "'HL7_CA' does not exist"),
        ({"HL7_CA": "not_pem"}, "Could not load the HL7 TLS files"),
        ({"HL7_CERT": "not_pem"}, "Could not load the HL7 TLS files"),
        ({"HL7_KEY": "encrypted_key"}, "Could not load the HL7 TLS files"),
    ],
)
def test_bad_tls_files_are_a_clear_error_without_the_path(pki, monkeypatch, env, text):
    good = {"HL7_CA": "ca", "HL7_CERT": "client_cert", "HL7_KEY": "client_key"}
    for name, value in {**good, **env}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, getattr(pki, value, value))
    with FakeMllpEndpoint(_answering(), ssl_context=_server_context(pki)) as endpoint:
        with pytest.raises(AdapterError, match=text) as err:
            _tls_call(endpoint, tls_ca_file_env="HL7_CA",
                      tls_client_cert_env="HL7_CERT", tls_client_key_env="HL7_KEY")
    assert ".pem" not in str(err.value) and ".key" not in str(err.value)
    assert endpoint.requests == []


def test_encrypted_client_key_never_prompts_on_the_terminal(pki, monkeypatch):
    monkeypatch.setenv("HL7_CERT", pki.client_cert)
    monkeypatch.setenv("HL7_KEY", pki.encrypted_key)
    passwords = []

    def load(self, certfile, keyfile=None, password=None):
        passwords.append(password)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", load)
    Hl7Adapter("hl7", _settings(
        tls=True, tls_client_cert_env="HL7_CERT", tls_client_key_env="HL7_KEY"))._tls_context()
    assert passwords == [""]  # None would make OpenSSL ask


@pytest.mark.parametrize(
    "bad",
    [
        {"tls_ca_file_env": "HL7_CA"},
        {"tls_client_cert_env": "HL7_CERT", "tls_client_key_env": "HL7_KEY"},
        {"tls": True, "tls_client_cert_env": "HL7_CERT"},
        {"tls": True, "tls_client_key_env": "HL7_KEY"},
    ],
)
def test_tls_file_settings_need_tls_and_a_complete_pair(bad):
    with pytest.raises(ValidationError):
        _settings(**bad)


@pytest.mark.parametrize(
    ("overrides", "warned"),
    [({}, True), ({"tls": True}, False), ({"queries": []}, False)],  # parse_message never connects
)
def test_plain_tcp_is_warned_about_at_discovery(caplog, overrides, warned):
    with caplog.at_level(logging.WARNING):
        Hl7Adapter("hl7", _settings(**overrides)).discover_tools()
    assert ("unencrypted" in caplog.text) is warned


def test_inspect_prints_the_plain_tcp_warning_on_stderr(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({  # JSON is YAML
        "server": {"name": "t"},
        "adapters": [{"id": "hl7", "type": "hl7", "config": {
            "host": "emr.example", "port": 2575, "queries": [QBP_QUERY]}}],
        "security": {"audit": {"enabled": False}},
    }), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "legacy2mcp.cli", "inspect", "--config", str(config)],
        capture_output=True, text=True, timeout=60,
    )
    assert "tls is off" in done.stderr and "emr.example:2575" in done.stderr
    assert "hl7_query_patient" in {tool["name"] for tool in json.loads(done.stdout)}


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


@pytest.mark.parametrize("text", ["PID|1", "hello", "  ", "\r\r", "MSH|^~\\&|\ud800"])
def test_parse_message_rejects_text_that_is_not_hl7(text):
    with pytest.raises(AdapterError):
        _call(Hl7Adapter("hl7", _settings()), "hl7_parse_message", {"message": text})


def test_parse_message_respects_size_limit_and_never_connects():
    adapter = Hl7Adapter("hl7", _settings(port=1, max_response_bytes=1024))
    with pytest.raises(AdapterError, match="max_response_bytes"):
        _call(adapter, "hl7_parse_message", {"message": MESSAGE + "NTE|" + "x" * 2000})
    with pytest.raises(AdapterError, match="max_response_bytes"):  # bytes, not characters
        _call(adapter, "hl7_parse_message", {"message": MESSAGE + "NTE|" + "\u00e9" * 600})
    assert _call(adapter, "hl7_parse_message", {"message": MESSAGE})["segment_count"] == 3


def test_parsing_does_not_run_on_the_event_loop(monkeypatch):
    threads = []
    parse = Hl7Adapter._parse_message

    def spy(self, text):
        threads.append(threading.current_thread())
        return parse(self, text)

    monkeypatch.setattr(Hl7Adapter, "_parse_message", spy)
    _call(Hl7Adapter("hl7", _settings()), "hl7_parse_message", {"message": MESSAGE})
    assert threads and threads[0] is not threading.current_thread()


# -- masking ---------------------------------------------------------------------

SSN = "999-12-3456"
ADDRESS = "1 MAIN ST^^SPRINGFIELD"


def _segment_text(name, fields):
    return "|".join([name, *(fields.get(i, "") for i in range(1, max(fields) + 1))])


SENSITIVE_MESSAGE = "\r".join([
    "MSH|^~\\&|EMR|HOSP|LAB|LAB|20260101||ADT^A01|C9|P|2.5",
    _segment_text("PID", {1: "1", 5: NAME, 11: ADDRESS, 19: SSN}),
    _segment_text("NK1", {1: "1", 37: SSN}),
    _segment_text("GT1", {1: "1", 12: SSN}),
    _segment_text("IN2", {2: f"{SSN}~{SSN}"}),
]) + "\r"


def _parse_sensitive(text=SENSITIVE_MESSAGE, **overrides):
    adapter = Hl7Adapter("hl7", _settings(**overrides))
    result = _call(adapter, "hl7_parse_message", {"message": text})
    return result, {s["name"]: s["fields"] for s in result["segments"]}


def test_social_security_numbers_are_masked_by_default():
    result, fields = _parse_sensitive()
    assert SSN not in json.dumps(result)
    assert fields["PID"]["19"] == fields["NK1"]["37"] == "[masked]"
    assert fields["GT1"]["12"] == fields["IN2"]["2"] == "[masked]"
    assert fields["PID"]["5"] == NAME and fields["PID"]["11"] == ADDRESS


def test_mask_fields_adds_to_the_ssn_default():
    result, fields = _parse_sensitive(mask_fields=["PID-11", "MSH-10"])
    assert fields["PID"]["11"] == fields["PID"]["19"] == "[masked]"
    assert fields["PID"]["5"] == NAME
    assert result["message_control_id"] == "[masked]"  # the summary keys are masked too


def test_ssn_masking_is_turned_off_only_on_purpose():
    _, fields = _parse_sensitive(mask_ssn=False, mask_fields=["PID-11"])
    assert fields["PID"]["19"] == SSN and fields["PID"]["11"] == "[masked]"


def test_empty_fields_are_left_out_rather_than_masked():
    _, fields = _parse_sensitive(MESSAGE, mask_fields=["PID-4"])
    assert "4" not in fields["PID"] and "19" not in fields["PID"]


def test_query_results_are_masked():
    def responder(request):
        return rsp_k22(request, [(PATIENT, NAME)]).replace(
            NAME.encode(), f"{NAME}||||||{ADDRESS}||||||||{SSN}".encode())

    with FakeMllpEndpoint(responder) as endpoint:
        result = _call(Hl7Adapter("hl7", _settings(endpoint, mask_fields=["PID-11"])),
                       "hl7_query_patient", {"patient_id": PATIENT})
    pid = result["segments"][-1]["fields"]
    assert pid["11"] == pid["19"] == "[masked]" and pid["5"] == NAME


@pytest.mark.parametrize(
    "text",
    [
        # A stray line feed in PID-11, which would leave PID-19 in a line of its own.
        SENSITIVE_MESSAGE.replace("1 MAIN ST", "1 MAIN ST\nFLAT 2"),
        SENSITIVE_MESSAGE.replace("1 MAIN ST", "1 MAIN ST\rFLAT 2"),
        # The rest of the line can look like a segment, in any line-ending style.
        SENSITIVE_MESSAGE.replace("1 MAIN ST", "1 MAIN ST\rUSA|"),
        SENSITIVE_MESSAGE.replace("1 MAIN ST", "1 MAIN ST\rUSA|").replace("\r", "\n"),
        # A second header with other separators: the PID after it is not split.
        MESSAGE + SENSITIVE_MESSAGE.replace("|", "#"),
        # ADD continues the segment before it, so its fields can't be told apart.
        MESSAGE + _segment_text("ADD", {19: SSN}),
        SENSITIVE_MESSAGE.replace("PID|", " PID|"),
        SENSITIVE_MESSAGE.replace("PID|", "pid|"),
    ],
)
def test_text_that_would_slip_past_the_mask_is_refused(text):
    with pytest.raises(AdapterError) as err:
        _parse_sensitive(text)
    assert SSN not in str(err.value) and "MAIN" not in str(err.value)


def test_site_defined_segments_are_accepted():
    _, fields = _parse_sensitive(MESSAGE + "ZPD|1|local\r")
    assert fields["ZPD"]["2"] == "local"


@pytest.mark.parametrize("path", ["PID", "PID-0", "pid-19", "PID.19", "PID-19.1", "PID-19\n", "PDI-11", "ADD-1", ""])
def test_mask_fields_rejects_a_path_that_would_mask_nothing(path):
    with pytest.raises(ValidationError, match="not a field path"):
        _settings(mask_fields=[path])


def test_descriptions_name_the_masked_fields():
    for tool in Hl7Adapter("hl7", _settings(mask_fields=["PID-11"])).discover_tools():
        assert "[masked]: GT1-12, IN2-2, NK1-37, PID-11, PID-19." in tool.description
    for tool in Hl7Adapter("hl7", _settings(mask_ssn=False)).discover_tools():
        assert "[masked]" not in tool.description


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
        with pytest.raises(ValueError):  # the caller chose this name
            asyncio.run(app._dispatch("hl7_query_patient", {"DOE-JANE": "x", "DOE-JOHN": "x"}))
    events = _events(audit)
    assert events[0]["arguments"] == {"patient_id": "[redacted]", "[undeclared]": 1}
    assert events[2]["arguments"] == {"[undeclared]": 2}
    assert "DOE" not in audit.read_text()


@pytest.mark.parametrize("limit", ["SSN 999-12-3456", 999123456, True, None, ["999-12-3456"]])
def test_a_limit_that_is_not_a_valid_limit_is_redacted(tmp_path, limit):
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint)
        with pytest.raises(ValueError):
            asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": PATIENT, "limit": limit}))
    assert _events(audit)[0]["arguments"]["limit"] == "[redacted]"


def test_redaction_can_be_turned_off(tmp_path):
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint, redact_audit_arguments=False)
        asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": PATIENT}))
        with pytest.raises(ValueError):
            asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": "bad value"}))
    events = _events(audit)
    assert events[0]["arguments"] == {"patient_id": PATIENT}
    assert "bad value" in events[3]["error"]  # like any other adapter's


@pytest.mark.parametrize(("redact", "logged"), [(True, "KeyError"), (False, f"'{PATIENT}'")])
def test_an_unexpected_error_is_audited_by_type_only_when_redacting(
    tmp_path, monkeypatch, redact, logged
):
    async def fail(self, tool_name, arguments):
        raise KeyError(arguments["patient_id"])

    monkeypatch.setattr(Hl7Adapter, "invoke", fail)
    with FakeMllpEndpoint(_answering()) as endpoint:
        app, audit = _app(tmp_path, endpoint, redact_audit_arguments=redact)
        with pytest.raises(KeyError):
            asyncio.run(app._dispatch("hl7_query_patient", {"patient_id": PATIENT}))
    assert _events(audit)[1]["error"] == f"Unexpected error: {logged}"
