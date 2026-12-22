from __future__ import annotations

import json
from pathlib import Path

import pytest

from legacy2mcp.config import Legacy2McpConfig
from legacy2mcp.discovery.classify import build_config_from_contract
from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.fhir import (
    contract_from_file,
    contract_from_metadata,
    contract_from_url,
    fetch_metadata,
)

FIXTURE = Path(__file__).parent / "fixtures" / "fhir" / "capability-statement-r4.json"


def test_fixture_emits_only_advertised_read_and_search_interactions():
    contract = contract_from_file(str(FIXTURE))
    by_name = {operation.name: operation for operation in contract.operations}

    assert set(by_name) == {
        "fhir_read_Patient",
        "fhir_search_Patient",
        "fhir_read_Observation",
    }
    assert by_name["fhir_read_Patient"].path == "/Patient/{id}"
    assert by_name["fhir_search_Patient"].path == "/Patient"
    assert by_name["fhir_read_Observation"].path == "/Observation/{id}"
    assert all(operation.method == "GET" and operation.side_effect == "read" for operation in by_name.values())
    assert not any("AuditEvent" in operation.name for operation in contract.operations)


def test_search_params_are_conservative_and_complex_shapes_are_review_notes():
    search = next(
        operation
        for operation in contract_from_file(str(FIXTURE)).operations
        if operation.name == "fhir_search_Patient"
    )
    fields = {field.name: field for field in search.fields}

    assert set(fields) == {"_count", "family", "identifier", "birthdate", "score"}
    assert fields["_count"].type == "integer"
    assert fields["family"].type == "string"
    assert fields["identifier"].type == "string"
    assert fields["birthdate"].type == "string" and fields["birthdate"].needs_review
    assert fields["score"].type == "number" and fields["score"].needs_review
    assert search.needs_review is True
    notes = " ".join(search.notes)
    assert "organization (reference)" in notes
    assert "name-value (composite)" in notes
    assert "subject.name (string)" in notes
    assert "repeated query values" in notes


def test_security_and_skipped_capabilities_are_notes_without_credentials():
    contract = contract_from_file(str(FIXTURE))
    notes = " ".join(contract.notes)

    assert "SMART-on-FHIR" in notes
    assert "FHIR version declared by the server: 4.0.1" in notes
    assert "create" in notes and "transaction" in notes and "custom $operations" in notes
    assert "password" not in notes.lower()
    assert "token_env" not in notes


def test_contract_converts_to_read_only_fhir_rest_config():
    contract = contract_from_file(str(FIXTURE))
    config, todos = build_config_from_contract(contract)
    adapter = config["adapters"][0]["config"]

    assert adapter["base_url"] == "REPLACE_ME_BASE_URL"
    assert adapter["accept"] == "application/fhir+json"
    assert adapter["allow_write_operations"] is False
    assert all(endpoint["write"] is False for endpoint in adapter["endpoints"])
    assert any("SMART-on-FHIR" in todo for todo in todos)
    Legacy2McpConfig.model_validate(config)


@pytest.mark.parametrize(
    "metadata, message",
    [
        ({"resourceType": "Patient"}, "not a FHIR CapabilityStatement"),
        ({"resourceType": "CapabilityStatement", "rest": [{"mode": "client"}]}, "no rest entry"),
        (
            {"resourceType": "CapabilityStatement", "rest": [{"mode": "server", "resource": []}]},
            "no supported read or search-type",
        ),
    ],
)
def test_invalid_or_unsupported_metadata_is_rejected(metadata, message):
    with pytest.raises(ContractError, match=message):
        contract_from_metadata(metadata, "fixture.json")


class _Response:
    def __init__(self, body: bytes, status_code: int = 200):
        self.body = body
        self.status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, chunk_size):
        yield self.body


def test_live_discovery_fetches_only_metadata_with_fhir_accept(monkeypatch):
    body = FIXTURE.read_bytes()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(body)

    monkeypatch.setattr("requests.get", fake_get)
    contract = contract_from_url("https://fhir.example.test/r4/")

    assert len(calls) == 1
    assert calls[0][0] == "https://fhir.example.test/r4/metadata"
    assert calls[0][1]["headers"] == {"Accept": "application/fhir+json"}
    assert calls[0][1]["allow_redirects"] is False
    assert contract.base_url == "https://fhir.example.test/r4"
    config, _ = build_config_from_contract(contract)
    assert config["adapters"][0]["config"]["base_url"] == "https://fhir.example.test/r4"


def test_metadata_url_is_normalized_without_fetching_twice(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(FIXTURE.read_bytes()))
    _metadata, base = fetch_metadata("https://fhir.example.test/r4/metadata")
    assert base == "https://fhir.example.test/r4"


def test_live_discovery_rejects_redirects(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(b"", status_code=302))

    with pytest.raises(ContractError, match="HTTP 302"):
        contract_from_url("https://fhir.example.test/r4")


def test_live_discovery_rejects_credentials_in_url(monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda *args, **kwargs: pytest.fail("credential-bearing URL was fetched")
    )

    with pytest.raises(ContractError, match="FHIR base URL"):
        contract_from_url("https://user:secret@fhir.example.test/r4")


def test_file_discovery_makes_no_network_request(monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda *args, **kwargs: pytest.fail("offline FHIR discovery made a request")
    )
    assert contract_from_file(str(FIXTURE)).operations


def test_credentials_or_patient_data_are_not_copied_from_unknown_metadata_fields():
    metadata = json.loads(FIXTURE.read_text())
    metadata["password"] = "secret"
    metadata["contained"] = [{"resourceType": "Patient", "name": [{"family": "Private"}]}]
    rendered = contract_from_metadata(metadata, "fixture.json").model_dump_json()

    assert '"password":"secret"' not in rendered
    assert "Private" not in rendered
