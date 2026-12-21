"""
OpenAPI/Swagger discovery for the "REST API URL" `legacy2mcp init` path --
the one case where there's no source code to statically scan, only a live
base URL. Probes the handful of conventional spec locations and, if one
resolves, turns its `paths` into the same `RouteFinding`/`RouteParam`
shapes `discovery/scan.py` produces from source so `classify.py`'s REST
config logic (write-gating, LLM refinement, etc.) runs unchanged regardless
of which path fed it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from legacy2mcp.discovery.contract import ContractError, ContractField, ContractOperation, LegacyInterfaceContract
from legacy2mcp.discovery.heuristics import looks_like_write
from legacy2mcp.discovery.scan import RouteFinding, RouteParam

_CANDIDATE_PATHS = ("/openapi.json", "/swagger.json", "/v1/openapi.json", "/api/openapi.json", "/api-docs", "/v3/api-docs")
_MAX_SPEC_BYTES = 25 * 1024 * 1024
_HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
_OPENAPI_TYPE_MAP = {"integer": "integer", "number": "number", "boolean": "boolean", "string": "string"}


class OpenApiError(Exception):
    """Raised when no OpenAPI/Swagger spec could be found at the given base URL."""


def _parse_spec(text: str | bytes) -> dict:
    import yaml

    try:
        spec = yaml.safe_load(text)  # JSON and YAML share the same validation boundary.
    except yaml.YAMLError as exc:
        raise ContractError(f"not valid JSON/YAML: {exc}") from exc
    if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
        raise ContractError("doesn't look like an OpenAPI/Swagger spec (no top-level 'paths' mapping).")
    return spec


def _param_type(schema: dict | None) -> tuple[str, bool]:
    schema_type = (schema or {}).get("type")
    if isinstance(schema_type, list):
        # OpenAPI 3.1 (JSON Schema) writes a nullable value as a type list,
        # `type: [integer, "null"]`; one type besides null is still that type.
        non_null = [t for t in schema_type if t != "null"]
        schema_type = non_null[0] if len(non_null) == 1 else None
    if schema_type in _OPENAPI_TYPE_MAP:
        return _OPENAPI_TYPE_MAP[schema_type], False
    return "string", True  # array/object/unknown -- flagged for manual review, not guessed


def _operation_name(operation: dict, method: str, path: str) -> str:
    if operation.get("operationId"):
        return operation["operationId"]
    return f"{method}_{path}".strip("/").replace("/", "_").replace("{", "").replace("}", "")


def _resolve_ref(spec: dict, schema: dict | None) -> dict:
    """Request bodies very commonly point at a shared `#/components/...`
    schema (e.g. Swagger Petstore's `addPet`) rather than inlining their
    properties -- resolve that one level of indirection so those fields
    aren't silently dropped. Only local (`#/...`) refs are handled; an
    external ref falls back to an empty schema, same as no schema at all."""
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if not ref or not ref.startswith("#/"):
        return schema
    node: Any = spec
    for part in ref[2:].split("/"):
        if not isinstance(node, dict):
            return {}
        node = node.get(part, {})
    return node if isinstance(node, dict) else {}


def _parameter_schema(spec: dict, param: dict) -> dict:
    """OpenAPI 3 puts a parameter's type under `schema`; Swagger 2.0 (what
    `/swagger.json` usually serves) keeps `type`, `enum` and `format` on the
    parameter itself. Read whichever the spec uses."""
    if "schema" in param:
        return _resolve_ref(spec, param.get("schema"))
    return param


def _is_json_media_type(media_type: str) -> bool:
    return str(media_type).split(";", 1)[0].strip().lower() == "application/json"


def _json_media(content: Any) -> dict:
    """The `application/json` entry of a `content` map. Media types are
    case-insensitive and may carry parameters, so a Spring service that
    declares `application/json;charset=UTF-8` (or `Application/JSON`) still
    takes the JSON body the rest adapter sends."""
    if not isinstance(content, dict):
        return {}
    for media_type, media in content.items():
        if _is_json_media_type(media_type):
            return media if isinstance(media, dict) else {}
    return {}


def _json_body_schema(spec: dict, operation: dict, parameters: list) -> dict:
    """The operation's JSON request body schema. `requestBody` itself may be
    a local `$ref` to a shared `#/components/requestBodies/...` entry rather
    than an inline object, so resolve it before reading `content`, then
    resolve the schema the same way."""
    if spec.get("swagger") == "2.0":
        consumes = operation.get("consumes", spec.get("consumes")) or []
        if not any(_is_json_media_type(media) for media in consumes):
            return {}
        body = next((p for p in parameters if p.get("in") == "body"), None)
        if not body:
            return {}
        schema = _parameter_schema(spec, body)
        # The REST adapter maps each argument name to a single location.
        taken = {p["name"] for p in parameters if p.get("in") in {"path", "query"}}
        properties = schema.get("properties") or {}
        return {**schema, "properties": {k: v for k, v in properties.items() if k not in taken}}

    request_body = _resolve_ref(spec, operation.get("requestBody"))
    raw_schema = _json_media(request_body.get("content")).get("schema", {})
    return _resolve_ref(spec, raw_schema)


def _body_params(spec: dict, schema: dict) -> list[RouteParam]:
    required = set(schema.get("required") or [])
    params = []
    for field_name, field_schema in (schema.get("properties") or {}).items():
        param_type, needs_review = _param_type(_resolve_ref(spec, field_schema))
        params.append(
            RouteParam(name=field_name, location="body", type=param_type, required=field_name in required, needs_review=needs_review)
        )
    return params


def _operation_parameters(spec: dict, path_item: dict, operation: dict) -> list:
    """Parameters declared on the path item apply to every operation under
    it (`/users/{id}: parameters: [id]`); one the operation declares again
    with the same `name` and `in` replaces it. A parameter given as a local
    `$ref` (`#/components/parameters/UserId`) is resolved first, so it is
    kept and can be overridden by name like an inline one."""
    merged: dict[tuple, Any] = {}
    declared = [*(path_item.get("parameters") or []), *(operation.get("parameters") or [])]
    for index, raw_param in enumerate(declared):
        param = _resolve_ref(spec, raw_param) if isinstance(raw_param, dict) else raw_param
        if isinstance(param, dict) and "name" in param and "in" in param:
            merged[(param["name"], param["in"])] = param
        else:
            merged[("#", index)] = param
    return list(merged.values())


def _routes_from_spec(spec: dict) -> list[RouteFinding]:
    routes: list[RouteFinding] = []
    for path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(operation, dict):
                continue

            params: list[RouteParam] = []
            parameters = _operation_parameters(spec, methods, operation)
            for param in parameters:
                location = param.get("in")
                if location not in {"path", "query"}:
                    continue  # header/cookie params: not a location the rest adapter supports yet
                param_type, needs_review = _param_type(_parameter_schema(spec, param))
                params.append(
                    RouteParam(
                        name=param["name"],
                        location=location,
                        type=param_type,
                        required=bool(param.get("required", location == "path")),
                        needs_review=needs_review,
                    )
                )
            params.extend(_body_params(spec, _json_body_schema(spec, operation, parameters)))

            routes.append(
                RouteFinding(
                    name=_operation_name(operation, method.lower(), path),
                    method=method.upper(),
                    path=path,
                    description=(operation.get("summary") or "").strip(),
                    params=params,
                    file="<openapi spec>",
                )
            )
    return routes


def discover(base_url: str, timeout: float = 10.0) -> list[RouteFinding]:
    """Try each conventional spec path under `base_url` in turn; return the
    routes from the first one that parses as an OpenAPI/Swagger document
    (has a `paths` mapping). Raises OpenApiError if none do -- callers should
    fall back to an empty scaffold, not guess at endpoints that were never
    actually found."""
    import requests

    base = base_url.rstrip("/")
    attempted: list[str] = []
    for suffix in _CANDIDATE_PATHS:
        attempted.append(suffix)
        try:
            # Retain normal redirects; bound the final decompressed response below.
            with requests.get(f"{base}{suffix}", timeout=timeout, stream=True) as response:
                if response.status_code != 200:
                    continue
                body = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    # Count decompressed bytes actually received, not Content-Length.
                    if len(body) + len(chunk) > _MAX_SPEC_BYTES:
                        raise OpenApiError(
                            f"OpenAPI spec at {base}{suffix} exceeds {_MAX_SPEC_BYTES} bytes; "
                            f"download and review a smaller spec (tried {', '.join(attempted)})."
                        )
                    body.extend(chunk)
                spec = _parse_spec(bytes(body))
        except (requests.exceptions.RequestException, ContractError):
            continue
        return _routes_from_spec(spec)

    raise OpenApiError(f"No OpenAPI/Swagger spec found at {base} (tried {', '.join(_CANDIDATE_PATHS)}).")


def load_spec_from_file(path: str) -> dict:
    """Load a local OpenAPI/Swagger spec file -- JSON or YAML, by content.
    Used by `legacy2mcp discover --openapi-file`, for a spec that isn't
    served at a live URL (checked into a repo, handed over as a file, ...)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as exc:
        raise ContractError(f"Could not read OpenAPI spec '{path}': {exc}") from exc

    try:
        return _parse_spec(text)
    except ContractError as exc:
        raise ContractError(f"'{path}' {exc}") from exc


def _field_enum(spec: dict, schema: dict | None) -> list[str] | None:
    resolved = _resolve_ref(spec, schema)
    enum = resolved.get("enum")
    if not isinstance(enum, list):
        return None
    # A nullable enum lists `null` among its values (OpenAPI 3.0 `nullable:
    # true`, or 3.1 `type: [string, "null"]`). The param's type already
    # decides whether null is allowed, so keep the other values instead of
    # dropping the whole constraint.
    values = [v for v in enum if v is not None]
    if values and all(isinstance(v, (str, int, float, bool)) for v in values):
        return [str(v) for v in values]
    return None


def _error_codes(operation: dict) -> list[str]:
    codes = []
    for status in (operation.get("responses") or {}):
        status_str = str(status)
        if status_str[:1] in ("4", "5"):
            codes.append(status_str)
    return sorted(codes)


def contract_from_spec(spec: dict, source_label: str) -> LegacyInterfaceContract:
    """Build a Legacy Interface Contract directly from a parsed OpenAPI/
    Swagger spec -- a declared spec is as trustworthy as a live WSDL
    (confidence="high"), so this captures the extra detail a spec can carry
    that a plain RouteFinding can't: enums and declared error responses."""
    operations: list[ContractOperation] = []

    for path, methods in (spec.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(operation, dict):
                continue

            fields: list[ContractField] = []
            parameters = _operation_parameters(spec, methods, operation)
            for param in parameters:
                location = param.get("in")
                if location not in {"path", "query"}:
                    continue
                schema = _parameter_schema(spec, param)
                param_type, needs_review = _param_type(schema)
                fields.append(
                    ContractField(
                        name=param["name"],
                        location=location,
                        type=param_type,
                        required=bool(param.get("required", location == "path")),
                        enum=_field_enum(spec, schema),
                        confidence="high",
                        needs_review=needs_review,
                        description=(param.get("description") or "").strip(),
                    )
                )

            body_schema = _json_body_schema(spec, operation, parameters)
            required_body = set(body_schema.get("required") or [])
            for field_name, field_schema in (body_schema.get("properties") or {}).items():
                resolved_field = _resolve_ref(spec, field_schema)
                param_type, needs_review = _param_type(resolved_field)
                fields.append(
                    ContractField(
                        name=field_name,
                        location="body",
                        type=param_type,
                        required=field_name in required_body,
                        enum=_field_enum(spec, field_schema),
                        confidence="high",
                        needs_review=needs_review,
                        description=(resolved_field.get("description") or "").strip(),
                    )
                )

            name = _operation_name(operation, method.lower(), path)
            operations.append(
                ContractOperation(
                    name=name,
                    source_kind="rest",
                    method=method.upper(),
                    path=path,
                    description=(operation.get("summary") or "").strip(),
                    side_effect="write" if (method.lower() != "get" or looks_like_write(name)) else "read",
                    fields=fields,
                    error_codes=_error_codes(operation),
                    confidence="high",
                )
            )

    return LegacyInterfaceContract(
        source_label=source_label,
        generated_at=datetime.now(timezone.utc).isoformat(),
        operations=operations,
    )
