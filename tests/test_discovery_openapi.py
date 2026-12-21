from __future__ import annotations

import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from legacy2mcp.discovery import openapi

REF_SPEC = {
    "paths": {
        "/pet": {
            "post": {
                "operationId": "addPet",
                "requestBody": {
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}},
                },
            }
        }
    },
    "components": {
        "schemas": {
            "Pet": {
                "type": "object",
                "required": ["name"],
                "properties": {"name": {"type": "string"}, "status": {"type": "string"}},
            }
        }
    },
}

SPEC = {
    "paths": {
        "/orders/{order_id}": {
            "get": {
                "operationId": "get_order",
                "summary": "Fetch one order.",
                "parameters": [
                    {"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}},
                    {"name": "verbose", "in": "query", "required": False, "schema": {"type": "boolean"}},
                    {"name": "x-trace-id", "in": "header", "required": False, "schema": {"type": "string"}},
                ],
            },
            "post": {
                "operationId": "create_order",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"total": {"type": "number"}, "tags": {"type": "array"}},
                                "required": ["total"],
                            }
                        }
                    }
                },
            },
        }
    }
}


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def iter_content(self, chunk_size):
        yield json.dumps(self._payload).encode()


def test_discover_finds_spec_at_first_candidate_path(monkeypatch):
    calls = []

    def fake_get(url, timeout, **kwargs):
        calls.append(url)
        if url.endswith("/openapi.json"):
            return _FakeResponse(200, SPEC)
        return _FakeResponse(404)

    monkeypatch.setattr("requests.get", fake_get)

    routes = openapi.discover("https://api.example.com")

    assert calls[0] == "https://api.example.com/openapi.json"
    by_name = {r.name: r for r in routes}
    assert set(by_name) == {"get_order", "create_order"}


def test_discover_maps_params_and_skips_header_location(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, SPEC) if url.endswith("/openapi.json") else _FakeResponse(404))

    routes = openapi.discover("https://api.example.com")
    by_name = {r.name: r for r in routes}

    get_order_params = {p.name: p for p in by_name["get_order"].params}
    assert get_order_params["order_id"].location == "path"
    assert get_order_params["order_id"].type == "integer"
    assert get_order_params["verbose"].location == "query"
    assert "x-trace-id" not in get_order_params

    create_order_params = {p.name: p for p in by_name["create_order"].params}
    assert create_order_params["total"].location == "body"
    assert create_order_params["total"].required is True
    assert create_order_params["tags"].needs_review is True  # array type -- not one of our scalars


def test_swagger2_body_uses_operation_consumes(monkeypatch):
    spec = {
        "swagger": "2.0",
        "consumes": ["application/xml"],
        "parameters": {
            "Order": {"name": "order", "in": "body", "schema": {"properties": {"quantity": {"type": "integer"}}}}
        },
        "paths": {
            "/orders": {
                "parameters": [{"$ref": "#/parameters/Order"}],
                "post": {"consumes": ["Application/JSON; charset=utf-8"]},
                "put": {},
            }
        },
    }
    monkeypatch.setattr("requests.get", lambda *args, **kwargs: _FakeResponse(200, spec))

    routes = {r.method: r for r in openapi.discover("https://api.example.com")}
    assert [(p.name, p.location, p.type) for p in routes["POST"].params] == [("quantity", "body", "integer")]
    assert routes["PUT"].params == []

    spec["consumes"] = ["application/json"]
    spec["paths"]["/orders"]["put"]["consumes"] = ["application/xml"]
    routes = {r.method: r for r in openapi.discover("https://api.example.com")}
    assert routes["PUT"].params == []


def test_discover_reads_swagger2_parameter_types(monkeypatch):
    spec = {
        "swagger": "2.0",
        "paths": {
            "/pet/{petId}": {
                "get": {
                    "operationId": "getPetById",
                    "parameters": [
                        {"name": "petId", "in": "path", "required": True, "type": "integer", "format": "int64"},
                        {"name": "verbose", "in": "query", "type": "boolean"},
                    ],
                }
            }
        },
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/swagger.json") else _FakeResponse(404)
    )

    params = {p.name: p for p in openapi.discover("https://api.example.com")[0].params}

    assert params["petId"].type == "integer"
    assert params["petId"].needs_review is False
    assert params["verbose"].type == "boolean"
    assert params["verbose"].needs_review is False


def test_discover_reads_openapi31_nullable_type_lists(monkeypatch):
    spec = {
        "openapi": "3.1.0",
        "paths": {
            "/orders/{order_id}": {
                "patch": {
                    "operationId": "update_order",
                    "parameters": [
                        {"name": "order_id", "in": "path", "required": True, "schema": {"type": ["integer", "null"]}},
                        {"name": "notify", "in": "query", "schema": {"type": ["null", "boolean"]}},
                        {"name": "ref", "in": "query", "schema": {"type": ["string", "integer"]}},
                    ],
                    "requestBody": {
                        "content": {"application/json": {"schema": {"properties": {"total": {"type": ["number", "null"]}}}}}
                    },
                }
            }
        },
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/openapi.json") else _FakeResponse(404)
    )

    routes = openapi.discover("https://api.example.com")
    params = {p.name: p for p in routes[0].params}

    assert (params["order_id"].type, params["order_id"].needs_review) == ("integer", False)
    assert (params["notify"].type, params["notify"].needs_review) == ("boolean", False)
    assert (params["total"].type, params["total"].needs_review) == ("number", False)
    # Two real types is still a guess, so it stays a string flagged for review.
    assert (params["ref"].type, params["ref"].needs_review) == ("string", True)


def test_discover_resolves_dollar_ref_request_body(monkeypatch):
    # Mirrors the real Swagger Petstore spec: requestBody.schema is a
    # $ref to #/components/schemas/Pet rather than inline properties.
    monkeypatch.setattr(
        "requests.get",
        lambda url, timeout, **kwargs: _FakeResponse(200, REF_SPEC) if url.endswith("/openapi.json") else _FakeResponse(404),
    )

    routes = openapi.discover("https://api.example.com")
    params = {p.name: p for p in routes[0].params}

    assert params["name"].location == "body"
    assert params["name"].required is True
    assert params["status"].required is False


def test_discover_resolves_ref_request_body(monkeypatch):
    # The whole requestBody can be a $ref to #/components/requestBodies/...,
    # not only its schema.
    spec = {
        "paths": {"/pet": {"post": {"operationId": "addPet", "requestBody": {"$ref": "#/components/requestBodies/Pet"}}}},
        "components": {
            "requestBodies": {
                "Pet": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Pet"}}}}
            },
            "schemas": REF_SPEC["components"]["schemas"],
        },
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/openapi.json") else _FakeResponse(404)
    )

    routes = openapi.discover("https://api.example.com")
    params = {p.name: p for p in routes[0].params}

    assert sorted(params) == ["name", "status"]
    assert params["name"].location == "body"
    assert params["name"].required is True
    assert params["status"].required is False


def test_discover_reads_json_body_with_media_type_parameters(monkeypatch):
    # Spring's APPLICATION_JSON_UTF8_VALUE gives `application/json;charset=UTF-8`;
    # media types are case-insensitive too. Neither is a different body format.
    spec = {
        "paths": {
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "requestBody": {
                        "content": {
                            "application/json;charset=UTF-8": {
                                "schema": {"type": "object", "required": ["total"], "properties": {"total": {"type": "number"}}}
                            }
                        }
                    },
                }
            },
            "/notes": {
                "post": {
                    "operationId": "addNote",
                    "requestBody": {"content": {"Application/JSON": {"schema": {"properties": {"text": {"type": "string"}}}}}},
                }
            },
            "/upload": {
                "post": {
                    "operationId": "upload",
                    "requestBody": {"content": {"application/xml": {"schema": {"properties": {"doc": {"type": "string"}}}}}},
                }
            },
        }
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/openapi.json") else _FakeResponse(404)
    )

    routes = {r.name: r for r in openapi.discover("https://api.example.com")}

    order = {p.name: p for p in routes["createOrder"].params}
    assert sorted(order) == ["total"]
    assert order["total"].location == "body"
    assert order["total"].type == "number"
    assert order["total"].required is True
    assert [p.name for p in routes["addNote"].params] == ["text"]
    assert routes["upload"].params == []


def test_discover_resolves_ref_parameters(monkeypatch):
    spec = {
        "components": {
            "parameters": {"OrderId": {"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}}
        },
        "paths": {
            "/orders/{order_id}": {
                "parameters": [{"$ref": "#/components/parameters/OrderId"}],
                "get": {"operationId": "get_order"},
            }
        },
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/openapi.json") else _FakeResponse(404)
    )

    routes = openapi.discover("https://api.example.com")
    params = {p.name: p for p in routes[0].params}

    assert params["order_id"].location == "path"
    assert params["order_id"].type == "integer"
    assert params["order_id"].required is True


def test_discover_raises_when_no_spec_found(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, timeout, **kwargs: _FakeResponse(404))

    with pytest.raises(openapi.OpenApiError):
        openapi.discover("https://api.example.com")


class _StreamResponse(_FakeResponse):
    def __init__(self, text, *, status=200, chunks=None):
        super().__init__(status)
        self.text = text
        self.chunks = chunks if chunks is not None else [text.encode()]
        self.closed = False
        self.read_chunks = 0
        self.headers = {"Content-Length": "1"}  # Not a trusted download bound.

    def json(self):
        return json.loads(self.text)

    def iter_content(self, chunk_size):
        for chunk in self.chunks:
            self.read_chunks += 1
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


@pytest.mark.parametrize("path,text", [
    ("/api-docs", "openapi: 3.0.1\npaths:\n  /metadata:\n    get:\n      operationId: metadata\n"),
    ("/v3/api-docs", '{"openapi":"3.0.1","paths":{"/metadata":{"get":{"operationId":"metadata"}}}}'),
])
def test_discover_extra_candidates_with_json_or_yaml(monkeypatch, path, text):
    calls = []
    responses = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        response = _StreamResponse(text if url.endswith(path) else "", status=200 if url.endswith(path) else 404)
        responses.append(response)
        return response

    monkeypatch.setattr("requests.get", get)
    [route] = openapi.discover("https://example.test/r4/", timeout=7)
    assert route.name == "metadata"
    assert route.path == "/metadata"
    assert calls[-1][0] == "https://example.test/r4" + path
    assert all(c[1] == {"timeout": 7, "stream": True} for c in calls)
    assert all(r.closed for r in responses)


@pytest.mark.parametrize("text", ["<html>oops</html>", "{broken", "paths: [", "[]", "null", "{}", "paths: scalar", "paths: [not-a-map]"])
def test_discover_ignores_invalid_documents_and_keeps_probing(monkeypatch, text):
    invalid = _StreamResponse(text)
    good = _StreamResponse(json.dumps(SPEC))
    monkeypatch.setattr("requests.get", lambda url, **kw: invalid if url.endswith("/openapi.json") else good)
    assert len(openapi.discover("https://example.test")) == 2
    assert invalid.closed and good.closed


def test_stream_cap_counts_actual_bytes_and_stops_reading(monkeypatch):
    monkeypatch.setattr(openapi, "_MAX_SPEC_BYTES", 32, raising=False)
    response = _StreamResponse("", chunks=[b" " * 25, b" " * 25, b"never-read"])
    monkeypatch.setattr("requests.get", lambda url, **kw: response)
    with pytest.raises(openapi.OpenApiError, match="exceeds.*32"):
        openapi.discover("https://example.test")
    assert response.read_chunks == 2
    assert response.closed


def test_stream_exact_byte_limit_is_allowed(monkeypatch):
    text = json.dumps(SPEC)
    monkeypatch.setattr(openapi, "_MAX_SPEC_BYTES", len(text.encode()), raising=False)
    response = _StreamResponse(text, chunks=[b"", text[:10].encode(), text[10:].encode()])
    monkeypatch.setattr("requests.get", lambda url, **kw: response)
    assert len(openapi.discover("https://example.test")) == 2
    assert response.closed


def test_redirected_gzip_spec_is_discovered_and_decoded_bytes_are_bounded(monkeypatch):
    document = ("openapi: 3.0.1\ninfo:\n  description: " + "x" * 10000
                + "\npaths:\n  /metadata:\n    get:\n      operationId: metadata\n").encode()
    compressed = gzip.compress(document)
    visited = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visited.append(self.path)
            if self.path == "/r4/api-docs":
                self.send_response(302)
                self.send_header("Location", "/r4/api-docs/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/r4/api-docs/":
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(compressed)))
                self.end_headers()
                self.wfile.write(compressed)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/r4"
        [route] = openapi.discover(base)
        assert route.name == "metadata"
        assert visited[-2:] == ["/r4/api-docs", "/r4/api-docs/"]
        assert len(compressed) < 128 < len(document)
        monkeypatch.setattr(openapi, "_MAX_SPEC_BYTES", 128)
        with pytest.raises(openapi.OpenApiError, match="exceeds.*128"):
            openapi.discover(base)
        assert visited[-2:] == ["/r4/api-docs", "/r4/api-docs/"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_stream_failure_closes_response_and_tries_next_candidate(monkeypatch):
    import requests

    bad = _StreamResponse("", chunks=[requests.exceptions.ChunkedEncodingError("disconnected")])
    good = _StreamResponse(json.dumps(SPEC))
    monkeypatch.setattr("requests.get", lambda url, **kw: bad if url.endswith("/openapi.json") else good)
    assert len(openapi.discover("https://example.test")) == 2
    assert bad.closed and good.closed


def test_failed_discovery_lists_all_bounded_candidates(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return _StreamResponse("", status=404)

    monkeypatch.setattr("requests.get", get)
    paths = ["/openapi.json", "/swagger.json", "/v1/openapi.json", "/api/openapi.json", "/api-docs", "/v3/api-docs"]
    with pytest.raises(openapi.OpenApiError) as error:
        openapi.discover("https://example.test/base")
    assert calls == ["https://example.test/base" + path for path in paths]
    assert all(path in str(error.value) for path in paths)


@pytest.mark.parametrize("text", ["paths: scalar", "paths: [not-a-map]", "<html>oops</html>"])
def test_file_and_url_reject_the_same_invalid_spec_shapes(tmp_path, text):
    from legacy2mcp.discovery.contract import ContractError

    path = tmp_path / "spec.yaml"
    path.write_text(text)
    with pytest.raises(ContractError):
        openapi.load_spec_from_file(str(path))


def test_discover_applies_path_level_parameters(monkeypatch):
    spec = {
        "paths": {
            "/orders/{order_id}": {
                "parameters": [{"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "get": {"operationId": "get_order"},
            }
        }
    }
    monkeypatch.setattr(
        "requests.get", lambda url, timeout, **kwargs: _FakeResponse(200, spec) if url.endswith("/openapi.json") else _FakeResponse(404)
    )

    routes = openapi.discover("https://api.example.com")
    params = {p.name: p for p in routes[0].params}

    assert params["order_id"].location == "path"
    assert params["order_id"].type == "integer"
    assert params["order_id"].required is True
