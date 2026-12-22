"""Conservative FHIR REST discovery from CapabilityStatement metadata."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from legacy2mcp.discovery.contract import (
    ContractError,
    ContractField,
    ContractOperation,
    LegacyInterfaceContract,
)

_FHIR_JSON = "application/fhir+json"
_MAX_METADATA_BYTES = 25 * 1024 * 1024
_RESOURCE_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
_SEARCH_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_SEARCH_TYPE_MAP = {"string": "string", "token": "string", "date": "string", "number": "number"}


def _parse_metadata(raw: str | bytes, source_label: str) -> dict[str, Any]:
    try:
        metadata = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContractError(f"'{source_label}' is not valid FHIR JSON: {exc}") from exc
    if not isinstance(metadata, dict) or metadata.get("resourceType") != "CapabilityStatement":
        raise ContractError(
            f"'{source_label}' is not a FHIR CapabilityStatement (resourceType must be 'CapabilityStatement')."
        )
    rest = metadata.get("rest")
    if not isinstance(rest, list) or not any(
        isinstance(entry, dict) and entry.get("mode") == "server" for entry in rest
    ):
        raise ContractError(
            f"'{source_label}' does not describe a FHIR REST server (no rest entry with mode 'server')."
        )
    return metadata


def load_metadata_file(path: str) -> dict[str, Any]:
    source = Path(path)
    try:
        if source.stat().st_size > _MAX_METADATA_BYTES:
            raise ContractError(
                f"FHIR CapabilityStatement '{path}' exceeds {_MAX_METADATA_BYTES} bytes."
            )
        raw = source.read_bytes()
    except ContractError:
        raise
    except OSError as exc:
        raise ContractError(f"Could not read FHIR CapabilityStatement '{path}': {exc}") from exc
    return _parse_metadata(raw, path)


def _base_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ContractError(
            "--fhir-url must be an http(s) FHIR base URL without credentials, a query, or a fragment."
        )
    path = parts.path.rstrip("/")
    if path.endswith("/metadata"):
        path = path[: -len("/metadata")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def fetch_metadata(base_url: str, timeout: float = 10.0) -> tuple[dict[str, Any], str]:
    """Fetch exactly one bounded metadata document, without following redirects."""
    import requests

    base = _base_url(base_url)
    metadata_url = f"{base}/metadata"
    try:
        with requests.get(
            metadata_url,
            headers={"Accept": _FHIR_JSON},
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ContractError(
                    f"FHIR metadata request returned HTTP {response.status_code}; expected 200 from '{metadata_url}'."
                )
            body = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(body) + len(chunk) > _MAX_METADATA_BYTES:
                    raise ContractError(
                        f"FHIR CapabilityStatement at '{metadata_url}' exceeds {_MAX_METADATA_BYTES} bytes."
                    )
                body.extend(chunk)
    except ContractError:
        raise
    except requests.exceptions.RequestException as exc:
        raise ContractError(
            f"Could not fetch FHIR CapabilityStatement from '{metadata_url}' ({type(exc).__name__})."
        ) from exc
    return _parse_metadata(bytes(body), metadata_url), base


def _interaction_codes(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {
        entry["code"]
        for entry in value
        if isinstance(entry, dict) and isinstance(entry.get("code"), str)
    }


def _security_notes(server_entries: list[dict[str, Any]]) -> list[str]:
    declarations: set[str] = set()
    for server in server_entries:
        security = server.get("security")
        if not isinstance(security, dict):
            continue
        for service in security.get("service") or []:
            if not isinstance(service, dict):
                continue
            for coding in service.get("coding") or []:
                if not isinstance(coding, dict):
                    continue
                label = coding.get("display") or coding.get("code")
                if isinstance(label, str) and label.strip():
                    declarations.add(label.strip())
    if not declarations:
        return []
    return [
        "FHIR server security declarations: " + ", ".join(sorted(declarations)) + ".",
        "Security declarations describe capabilities only; configure credentials separately and never put secrets in this contract.",
    ]


def _search_operation(resource: dict[str, Any], resource_type: str) -> ContractOperation:
    fields = [
        ContractField(
            name="_count",
            location="query",
            type="integer",
            confidence="high",
            description="Maximum number of Bundle entries requested for this page.",
        )
    ]
    skipped: list[str] = []
    for parameter in resource.get("searchParam") or []:
        if not isinstance(parameter, dict):
            skipped.append("malformed search parameter")
            continue
        name = parameter.get("name")
        parameter_type = parameter.get("type")
        if not isinstance(name, str) or not _SEARCH_NAME_RE.fullmatch(name):
            skipped.append(f"{name or '<unnamed>'} ({parameter_type or 'unknown'})")
            continue
        mapped_type = _SEARCH_TYPE_MAP.get(parameter_type)
        if mapped_type is None:
            skipped.append(f"{name} ({parameter_type or 'unknown'})")
            continue
        needs_review = parameter_type in {"date", "number"}
        description = str(parameter.get("documentation") or "").strip()
        if needs_review:
            suffix = "FHIR prefixes and repeated values are not modeled by this scalar field."
            description = f"{description} {suffix}".strip()
        fields.append(
            ContractField(
                name=name,
                location="query",
                type=mapped_type,
                confidence="high",
                needs_review=needs_review,
                description=description,
            )
        )

    notes = [
        "FHIR repeated query values, modifiers, and chaining are not modeled in this first discovery slice."
    ]
    if skipped:
        notes.append("Skipped unsupported or complex search parameters: " + ", ".join(skipped) + ".")
    return ContractOperation(
        name=f"fhir_search_{resource_type}",
        source_kind="rest",
        method="GET",
        path=f"/{resource_type}",
        description=f"Search {resource_type} resources and return one FHIR Bundle page.",
        side_effect="read",
        fields=fields,
        confidence="high",
        needs_review=True,
        notes=notes,
    )


def contract_from_metadata(
    metadata: dict[str, Any], source_label: str, *, base_url: str | None = None
) -> LegacyInterfaceContract:
    metadata = _parse_metadata(json.dumps(metadata), source_label)
    server_entries = [
        entry
        for entry in metadata["rest"]
        if isinstance(entry, dict) and entry.get("mode") == "server"
    ]
    operations: list[ContractOperation] = []
    emitted: set[tuple[str, str]] = set()
    skipped_interactions: set[str] = set()

    for server in server_entries:
        skipped_interactions.update(_interaction_codes(server.get("interaction")))
        for resource in server.get("resource") or []:
            if not isinstance(resource, dict):
                continue
            resource_type = resource.get("type")
            if not isinstance(resource_type, str) or not _RESOURCE_TYPE_RE.fullmatch(resource_type):
                continue
            interactions = _interaction_codes(resource.get("interaction"))
            skipped_interactions.update(interactions - {"read", "search-type"})
            if "read" in interactions and (resource_type, "read") not in emitted:
                operations.append(
                    ContractOperation(
                        name=f"fhir_read_{resource_type}",
                        source_kind="rest",
                        method="GET",
                        path=f"/{resource_type}/{{id}}",
                        description=f"Read one {resource_type} resource by logical id.",
                        side_effect="read",
                        fields=[
                            ContractField(
                                name="id",
                                location="path",
                                type="string",
                                required=True,
                                confidence="high",
                                description="FHIR logical id.",
                            )
                        ],
                        confidence="high",
                    )
                )
                emitted.add((resource_type, "read"))
            if "search-type" in interactions and (resource_type, "search-type") not in emitted:
                operations.append(_search_operation(resource, resource_type))
                emitted.add((resource_type, "search-type"))
            if resource.get("operation"):
                skipped_interactions.add("custom $operations")

    notes = []
    fhir_version = metadata.get("fhirVersion")
    if isinstance(fhir_version, str):
        notes.append(f"FHIR version declared by the server: {fhir_version}.")
    notes.extend(_security_notes(server_entries))
    omitted = sorted(skipped_interactions)
    if omitted:
        notes.append(
            "Capabilities not emitted by this read/search-only discovery slice: "
            + ", ".join(omitted)
            + "."
        )
    if not operations:
        raise ContractError(
            f"'{source_label}' advertises no supported read or search-type resource interactions."
        )

    return LegacyInterfaceContract(
        source_label=source_label,
        generated_at=datetime.now(timezone.utc).isoformat(),
        base_url=base_url,
        accept=_FHIR_JSON,
        notes=notes,
        operations=operations,
    )


def contract_from_file(path: str) -> LegacyInterfaceContract:
    return contract_from_metadata(load_metadata_file(path), path)


def contract_from_url(url: str, timeout: float = 10.0) -> LegacyInterfaceContract:
    metadata, base = fetch_metadata(url, timeout=timeout)
    return contract_from_metadata(metadata, base, base_url=base)
