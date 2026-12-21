from __future__ import annotations

import json

import pytest

from legacy2mcp.config import Legacy2McpConfig
from legacy2mcp.discovery.classify import build_config_from_contract
from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.openapi import contract_from_spec, load_spec_from_file

_SPEC = {
    "openapi": "3.0.0",
    "paths": {
        "/pets/{petId}": {
            "get": {
                "operationId": "getPetById",
                "summary": "Find pet by ID",
                "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "responses": {"200": {}, "404": {"description": "not found"}},
            }
        },
        "/pets": {
            "get": {
                "operationId": "findPetsByStatus",
                "parameters": [
                    {
                        "name": "status",
                        "in": "query",
                        "schema": {"type": "string", "enum": ["available", "pending", "sold"]},
                    }
                ],
                "responses": {"200": {}},
            },
            "post": {
                "operationId": "addPet",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["name"],
                                "properties": {"name": {"type": "string"}, "tag": {"type": "string"}},
                            }
                        }
                    }
                },
                "responses": {"200": {}, "400": {}},
            },
        },
    },
}


def _write_spec(tmp_path, suffix):
    path = tmp_path / f"spec{suffix}"
    if suffix == ".json":
        path.write_text(json.dumps(_SPEC))
    else:
        import yaml

        path.write_text(yaml.safe_dump(_SPEC))
    return str(path)


def test_load_spec_from_json_file(tmp_path):
    spec = load_spec_from_file(_write_spec(tmp_path, ".json"))
    assert "paths" in spec


def test_load_spec_from_yaml_file(tmp_path):
    spec = load_spec_from_file(_write_spec(tmp_path, ".yaml"))
    assert "paths" in spec


def test_load_spec_rejects_non_spec_file(tmp_path):
    path = tmp_path / "notaspec.json"
    path.write_text(json.dumps({"foo": "bar"}))
    with pytest.raises(ContractError):
        load_spec_from_file(str(path))


def test_contract_from_spec_captures_enum_and_error_codes():
    contract = contract_from_spec(_SPEC, "spec.json")
    by_name = {op.name: op for op in contract.operations}

    get_pet = by_name["getPetById"]
    assert get_pet.method == "GET"
    assert get_pet.path == "/pets/{petId}"
    assert get_pet.error_codes == ["404"]
    assert get_pet.confidence == "high"

    find_pets = by_name["findPetsByStatus"]
    status_field = next(f for f in find_pets.fields if f.name == "status")
    assert status_field.enum == ["available", "pending", "sold"]

    add_pet = by_name["addPet"]
    assert add_pet.side_effect == "write"
    assert add_pet.error_codes == ["400"]
    by_field = {f.name: f for f in add_pet.fields}
    assert by_field["name"].required is True
    assert by_field["tag"].required is False


def test_swagger2_json_body_reaches_generated_endpoint():
    spec = {
        "swagger": "2.0",
        "consumes": ["application/json"],
        "paths": {
            "/orders": {
                "post": {
                    "operationId": "createOrder",
                    "parameters": [
                        {"name": "order", "in": "body", "required": True, "schema": {"$ref": "#/definitions/Order"}}
                    ],
                }
            }
        },
        "definitions": {
            "Order": {
                "type": "object",
                "required": ["quantity"],
                "properties": {"quantity": {"type": "integer"}, "rush": {"type": "boolean"}},
            }
        },
    }

    config, _ = build_config_from_contract(contract_from_spec(spec, "swagger.json"))
    Legacy2McpConfig.model_validate(config)
    assert config["adapters"][0]["config"]["endpoints"][0]["params"] == [
        {"name": "quantity", "location": "body", "type": "integer", "required": True},
        {"name": "rush", "location": "body", "type": "boolean", "required": False},
    ]


def test_swagger2_body_does_not_replace_path_or_query_inputs():
    spec = {
        "swagger": "2.0",
        "consumes": ["application/json"],
        "paths": {
            "/orders/{id}": {
                "put": {
                    "parameters": [
                        {"name": "id", "in": "path", "type": "integer", "required": True},
                        {"name": "version", "in": "query", "type": "string"},
                        {"name": "order", "in": "body", "schema": {"$ref": "#/definitions/Order"}},
                    ]
                }
            }
        },
        "definitions": {
            "Order": {"properties": {"id": {"type": "string"}, "version": {"type": "integer"}, "rush": {"type": "boolean"}}}
        },
    }

    fields = contract_from_spec(spec, "swagger.json").operations[0].fields
    assert [(f.name, f.location) for f in fields] == [("id", "path"), ("version", "query"), ("rush", "body")]


_SWAGGER2_SPEC = {
    "swagger": "2.0",
    "paths": {
        "/pet/{petId}": {
            "get": {
                "operationId": "getPetById",
                "parameters": [
                    {"name": "petId", "in": "path", "required": True, "type": "integer", "format": "int64"},
                    {"name": "status", "in": "query", "type": "string", "enum": ["available", "sold"]},
                ],
                "responses": {"200": {}, "404": {}},
            }
        }
    },
}


def test_contract_from_spec_reads_swagger2_parameter_types():
    contract = contract_from_spec(_SWAGGER2_SPEC, "swagger.json")
    fields = {f.name: f for f in contract.operations[0].fields}

    assert fields["petId"].type == "integer"
    assert fields["petId"].needs_review is False
    assert fields["status"].type == "string"
    assert fields["status"].enum == ["available", "sold"]
    assert fields["status"].needs_review is False


def test_swagger2_parameter_types_reach_the_generated_endpoint():
    config, _todos = build_config_from_contract(contract_from_spec(_SWAGGER2_SPEC, "swagger.json"))
    Legacy2McpConfig.model_validate(config)
    endpoint = config["adapters"][0]["config"]["endpoints"][0]
    params = {p["name"]: p for p in endpoint["params"]}
    assert params["petId"] == {"name": "petId", "location": "path", "type": "integer", "required": True}
    assert params["status"]["enum"] == ["available", "sold"]


def test_openapi31_nullable_type_list_reaches_the_generated_endpoint():
    spec = {
        "openapi": "3.1.0",
        "paths": {
            "/pets/{petId}": {
                "get": {
                    "operationId": "getPetById",
                    "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {"type": ["integer", "null"]}}],
                    "responses": {"200": {}},
                }
            }
        },
    }
    contract = contract_from_spec(spec, "spec.json")
    field = contract.operations[0].fields[0]
    assert (field.type, field.needs_review) == ("integer", False)

    config, _todos = build_config_from_contract(contract)
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    params = {p["name"]: p for p in endpoints["getPetById"]["params"]}
    assert params["petId"] == {"name": "petId", "location": "path", "type": "integer", "required": True}


_PATH_LEVEL_SPEC = {
    "openapi": "3.0.0",
    "paths": {
        "/users/{userId}": {
            "parameters": [
                {"name": "userId", "in": "path", "required": True, "schema": {"type": "integer"}},
                {"name": "fields", "in": "query", "schema": {"type": "string"}},
            ],
            "get": {"operationId": "getUser", "responses": {"200": {}}},
            "delete": {
                "operationId": "deleteUser",
                "parameters": [
                    {"name": "fields", "in": "query", "schema": {"type": "string", "enum": ["id"]}},
                    {"name": "hard", "in": "query", "schema": {"type": "boolean"}},
                ],
                "responses": {"204": {}},
            },
        }
    },
}


def test_contract_from_spec_applies_path_level_parameters():
    contract = contract_from_spec(_PATH_LEVEL_SPEC, "spec.json")
    by_name = {op.name: op for op in contract.operations}

    get_fields = {f.name: f for f in by_name["getUser"].fields}
    assert get_fields["userId"].location == "path"
    assert get_fields["userId"].type == "integer"
    assert get_fields["userId"].required is True
    assert get_fields["fields"].location == "query"

    # The operation's own `fields` replaces the path item's; it is not listed twice.
    delete_fields = [f.name for f in by_name["deleteUser"].fields]
    assert sorted(delete_fields) == ["fields", "hard", "userId"]
    assert next(f for f in by_name["deleteUser"].fields if f.name == "fields").enum == ["id"]


def test_path_level_path_param_reaches_the_generated_endpoint():
    config, _todos = build_config_from_contract(contract_from_spec(_PATH_LEVEL_SPEC, "spec.json"))
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    params = {p["name"]: p for p in endpoints["getUser"]["params"]}
    assert params["userId"] == {"name": "userId", "location": "path", "type": "integer", "required": True}


_REF_PARAM_SPEC = {
    "openapi": "3.0.0",
    "components": {
        "parameters": {
            "UserId": {"name": "userId", "in": "path", "required": True, "schema": {"type": "integer"}},
            "Fields": {"name": "fields", "in": "query", "schema": {"type": "string"}},
        }
    },
    "paths": {
        "/users/{userId}": {
            "parameters": [
                {"$ref": "#/components/parameters/UserId"},
                {"$ref": "#/components/parameters/Fields"},
            ],
            "get": {"operationId": "getUser", "responses": {"200": {}}},
            "delete": {
                "operationId": "deleteUser",
                "parameters": [{"name": "fields", "in": "query", "schema": {"type": "string", "enum": ["id"]}}],
                "responses": {"204": {}},
            },
        }
    },
}


def test_contract_from_spec_resolves_ref_parameters():
    contract = contract_from_spec(_REF_PARAM_SPEC, "spec.json")
    by_name = {op.name: op for op in contract.operations}

    get_fields = {f.name: f for f in by_name["getUser"].fields}
    assert get_fields["userId"].location == "path"
    assert get_fields["userId"].type == "integer"
    assert get_fields["userId"].required is True
    assert get_fields["fields"].location == "query"

    # The operation's inline `fields` replaces the path item's ref'd one; it is not listed twice.
    delete_fields = [f.name for f in by_name["deleteUser"].fields]
    assert sorted(delete_fields) == ["fields", "userId"]
    assert next(f for f in by_name["deleteUser"].fields if f.name == "fields").enum == ["id"]


def test_ref_path_param_reaches_the_generated_endpoint():
    config, _todos = build_config_from_contract(contract_from_spec(_REF_PARAM_SPEC, "spec.json"))
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    params = {p["name"]: p for p in endpoints["getUser"]["params"]}
    assert params["userId"] == {"name": "userId", "location": "path", "type": "integer", "required": True}


_REF_BODY_SPEC = {
    "openapi": "3.0.0",
    "components": {
        "requestBodies": {
            "Order": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["total"],
                            "properties": {
                                "total": {"type": "number"},
                                "channel": {"type": "string", "enum": ["web", "store"]},
                            },
                        }
                    }
                }
            }
        }
    },
    "paths": {
        "/orders": {"post": {"operationId": "createOrder", "requestBody": {"$ref": "#/components/requestBodies/Order"}}}
    },
}


def test_contract_from_spec_resolves_ref_request_body():
    contract = contract_from_spec(_REF_BODY_SPEC, "spec.json")
    fields = {f.name: f for f in contract.operations[0].fields}

    assert sorted(fields) == ["channel", "total"]
    assert fields["total"].location == "body"
    assert fields["total"].type == "number"
    assert fields["total"].required is True
    assert fields["channel"].enum == ["web", "store"]


def test_ref_request_body_reaches_the_generated_endpoint():
    config, _todos = build_config_from_contract(contract_from_spec(_REF_BODY_SPEC, "spec.json"))
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    params = {p["name"]: p for p in endpoints["createOrder"]["params"]}
    assert params["total"] == {"name": "total", "location": "body", "type": "number", "required": True}
    assert params["channel"]["enum"] == ["web", "store"]


_NULLABLE_ENUM_SPEC = {
    "openapi": "3.1.0",
    "paths": {
        "/orders": {
            "get": {
                "operationId": "listOrders",
                "parameters": [
                    {"name": "sort", "in": "query", "schema": {"type": ["string", "null"], "enum": ["asc", "desc", None]}},
                    {"name": "page", "in": "query", "schema": {"type": "integer", "nullable": True, "enum": [1, 2, None]}},
                ],
            },
            "post": {
                "operationId": "createOrder",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "channel": {"type": "string", "nullable": True, "enum": ["web", "store", None]},
                                    "note": {"type": ["string", "null"], "enum": [None]},
                                },
                            }
                        }
                    }
                },
            },
        }
    },
}


def test_nullable_enum_keeps_its_non_null_values():
    contract = contract_from_spec(_NULLABLE_ENUM_SPEC, "spec.json")
    by_name = {op.name: {f.name: f for f in op.fields} for op in contract.operations}

    assert by_name["listOrders"]["sort"].type == "string"
    assert by_name["listOrders"]["sort"].enum == ["asc", "desc"]
    assert by_name["listOrders"]["page"].enum == ["1", "2"]
    assert by_name["createOrder"]["channel"].enum == ["web", "store"]
    assert by_name["createOrder"]["note"].enum is None


def test_nullable_enum_reaches_the_generated_endpoint():
    config, _todos = build_config_from_contract(contract_from_spec(_NULLABLE_ENUM_SPEC, "spec.json"))
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    list_params = {p["name"]: p for p in endpoints["listOrders"]["params"]}
    create_params = {p["name"]: p for p in endpoints["createOrder"]["params"]}

    assert list_params["sort"]["enum"] == ["asc", "desc"]
    assert list_params["page"]["enum"] == ["1", "2"]
    assert create_params["channel"]["enum"] == ["web", "store"]
    assert "enum" not in create_params["note"]


_CHARSET_BODY_SPEC = {
    "openapi": "3.0.1",
    "paths": {
        "/orders": {
            "post": {
                "operationId": "createOrder",
                "requestBody": {
                    "content": {
                        "application/json;charset=UTF-8": {
                            "schema": {
                                "type": "object",
                                "required": ["total"],
                                "properties": {
                                    "total": {"type": "number"},
                                    "channel": {"type": "string", "enum": ["web", "store"]},
                                },
                            }
                        }
                    }
                },
            }
        }
    },
}


def test_json_body_with_charset_reaches_the_generated_endpoint():
    contract = contract_from_spec(_CHARSET_BODY_SPEC, "spec.json")
    fields = {f.name: f for f in contract.operations[0].fields}
    assert sorted(fields) == ["channel", "total"]
    assert fields["channel"].enum == ["web", "store"]

    config, _todos = build_config_from_contract(contract)
    Legacy2McpConfig.model_validate(config)
    endpoints = {e["name"]: e for e in config["adapters"][0]["config"]["endpoints"]}
    params = {p["name"]: p for p in endpoints["createOrder"]["params"]}
    assert params["total"] == {"name": "total", "location": "body", "type": "number", "required": True}
    assert params["channel"]["enum"] == ["web", "store"]


def test_unresolvable_ref_parameter_is_skipped():
    spec = {
        "paths": {
            "/users": {
                "get": {
                    "operationId": "listUsers",
                    "parameters": [
                        {"$ref": "#/components/parameters/Missing"},
                        {"$ref": "other.yaml#/Limit"},
                        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                    ],
                }
            }
        }
    }
    contract = contract_from_spec(spec, "spec.json")
    assert [f.name for f in contract.operations[0].fields] == ["limit"]
