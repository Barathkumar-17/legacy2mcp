from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.elasticsearch_adapter import ElasticsearchAdapter
from legacy2mcp.config import AdapterConfig, ElasticsearchAdapterSettings
from legacy2mcp.server import Legacy2McpApp, build_adapter


class FakeObjectApiResponse:
    """Non-dict stand-in for elasticsearch-py's ObjectApiResponse."""

    def __init__(self, body):
        self.body = body

    def __getitem__(self, key):
        return self.body[key]

    def __iter__(self):
        return iter(self.body)

    def __len__(self):
        return len(self.body)


class FakeIndices:
    def __init__(self, mappings=None, error=None):
        self.mappings = (
            mappings
            if mappings is not None
            else {
                "products": {
                    "mappings": {
                        "properties": {
                            "name": {"type": "text"},
                            "description": {"type": "text"},
                            "category": {"type": "keyword"},
                            "price": {"type": "double"},
                            "meta": {
                                "type": "object",
                                "properties": {"secret": {"type": "keyword"}},
                            },
                            "blob": {"type": "binary"},
                        }
                    }
                }
            }
        )
        self.error = error
        self.wrap_response = False

    def get_mapping(self, index):
        if self.error:
            raise self.error
        if index not in self.mappings:
            raise RuntimeError("index absent")
        response = {index: self.mappings[index]}
        return FakeObjectApiResponse(response) if self.wrap_response else response


class FakeClient:
    def __init__(self, **kwargs):
        self.indices = FakeIndices()
        self.kwargs = kwargs
        self.search_args = None
        self.get_args = None
        self.search_response = {
            "hits": {
                "total": {"value": 1, "relation": "eq"},
                "hits": [{"_id": "1", "_source": {"name": "item"}}],
            }
        }
        self.closed = False
        self.wrap_get_response = False
        self.get_source = {"name": "item"}

    def search(self, **kwargs):
        self.search_args = kwargs
        return self.search_response

    def get(self, **kwargs):
        self.get_args = kwargs
        response = {"_id": kwargs["id"], "_source": self.get_source}
        return FakeObjectApiResponse(response) if self.wrap_get_response else response

    def close(self):
        self.closed = True


def settings(**overrides):
    data = {
        "backend": "elasticsearch",
        "hosts": ["http://localhost:9200"],
        "indices": [
            {
                "name": "products",
                "search_fields": ["name", "description"],
                "filter_fields": ["category", "price"],
                "max_size": 10,
            }
        ],
    }
    data.update(overrides)
    return ElasticsearchAdapterSettings.model_validate(data)


def adapter(s=None, client=None):
    return ElasticsearchAdapter("catalog", s or settings(), client or FakeClient())


@pytest.mark.parametrize("backend", ["elasticsearch", "opensearch"])
def test_valid_backends(backend):
    assert settings(backend=backend).backend == backend


def test_return_fields_explicit_and_default():
    configured = settings().indices[0]
    assert configured.return_fields == ["name", "description", "category", "price"]
    assert settings(
        indices=[
            {
                "name": "products",
                "search_fields": ["name"],
                "filter_fields": ["category"],
                "return_fields": ["name"],
            }
        ]
    ).indices[0].return_fields == ["name"]


@pytest.mark.parametrize("return_fields", [["bad field"], ["name", "name"], ["meta.missing"]])
def test_invalid_return_fields_rejected(return_fields):
    with pytest.raises((ValidationError, AdapterError)):
        a = adapter(
            settings(
                indices=[
                    {
                        "name": "products",
                        "search_fields": ["name"],
                        "return_fields": return_fields,
                    }
                ]
            )
        )
        a.discover_tools()


def test_remote_http_credentials_rejected_and_https_localhost_accepted():
    for auth in ({"api_key_env": "KEY"}, {"username_env": "USER", "password_env": "PASS"}):
        with pytest.raises(ValidationError):
            settings(hosts=["http://remote.example", "https://secure.example"], **auth)
        assert settings(hosts=["https://remote.example"], **auth)
        assert settings(hosts=["http://localhost:9200"], **auth)
    assert settings(hosts=["http://remote.example"])


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_local_http_credentials_are_allowed(host):
    assert settings(hosts=[f"http://{host}:9200"], api_key_env="KEY")
    assert settings(hosts=[f"http://{host}:9200"], username_env="USER", password_env="PASS")


@pytest.mark.parametrize(
    "data",
    [
        {
            "backend": "wrong",
            "hosts": ["http://x"],
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": [],
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "api_key_env": "K",
            "username_env": "U",
            "password_env": "P",
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "username_env": "U",
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "indices": [
                {"name": "i", "search_fields": ["x"]},
                {"name": "i", "search_fields": ["x"]},
            ],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "typo": True,
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "timeout_seconds": float("inf"),
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
        {
            "backend": "elasticsearch",
            "hosts": ["http://x"],
            "api_key_env": "INVALID=NAME",
            "indices": [{"name": "i", "search_fields": ["x"]}],
        },
    ],
)
def test_invalid_config(data):
    with pytest.raises(ValidationError):
        ElasticsearchAdapterSettings.model_validate(data)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Upper",
        "_hidden",
        "-bad",
        "+bad",
        ".",
        "..",
        "bad/name",
        "bad\\name",
        "bad*name",
        "bad?name",
        "bad name",
        "bad,name",
        "bad#name",
        "bad:name",
        "x" * 256,
    ],
)
def test_invalid_index_names(name):
    with pytest.raises(ValidationError):
        settings(indices=[{"name": name, "search_fields": ["name"]}])


@pytest.mark.parametrize(
    "name", ["products", "products-v2", "products_v2", "products.v2", ".hidden"]
)
def test_valid_index_names(name):
    assert settings(indices=[{"name": name, "search_fields": ["name"]}]).indices[0].name == name


@pytest.mark.parametrize(
    "hosts",
    [
        [""],
        ["ftp://localhost:9200"],
        ["http://"],
        ["http://user:pass@localhost:9200"],
        ["http://host name:9200"],
        ["http://localhost:99999"],
        ["http://bad^host"],
        ["http://localhost:0"],
        ["http://localhost:9200", "http://localhost:9200/"],
        ["http://localhost", "http://localhost:80"],
    ],
)
def test_invalid_hosts(hosts):
    with pytest.raises(ValidationError):
        settings(hosts=hosts)


def test_multiple_unique_hosts_allowed():
    assert len(settings(hosts=["http://one:9200", "https://two:9200"]).hosts) == 2


@pytest.mark.parametrize(
    "host", ["http://localhost:9200", "https://search-node-2.example.internal:9243"]
)
def test_valid_hostname_labels(host):
    assert settings(hosts=[host]).hosts == [host]


@pytest.mark.parametrize(
    "host",
    [
        "http://-search.example:9200",
        "http://search-.example:9200",
        "http://search_node.example:9200",
        "http://search..example:9200",
    ],
)
def test_invalid_hostname_labels(host):
    with pytest.raises(ValidationError, match="valid hostname"):
        settings(hosts=[host])


@pytest.mark.parametrize("name", ["SEARCH_KEY", "_SEARCH_KEY", "Search2", "A"])
def test_valid_credential_environment_variable_names(name):
    assert settings(api_key_env=name).api_key_env == name


@pytest.mark.parametrize("name", ["9SEARCH", "SEARCH-KEY", "SEARCH.KEY", "A=B", "A\x00B"])
def test_invalid_credential_environment_variable_names(name):
    with pytest.raises(ValidationError, match="environment variable names must"):
        settings(api_key_env=name)


def test_empty_credential_environment_variable_name_is_rejected():
    with pytest.raises(ValidationError):
        settings(api_key_env="")


@pytest.mark.parametrize("fields", [[""], ["a..b"], ["a."], [".a"], ["a b"], ["a/b"], ["a", "a"]])
def test_invalid_field_paths_and_duplicates(fields):
    with pytest.raises(ValidationError):
        settings(indices=[{"name": "products", "search_fields": fields}])


def test_duplicate_filter_fields_rejected():
    with pytest.raises(ValidationError):
        settings(
            indices=[
                {
                    "name": "products",
                    "search_fields": ["name"],
                    "filter_fields": ["category", "category"],
                }
            ]
        )


@pytest.mark.parametrize("reserved", ["query", "size"])
def test_reserved_filter_field_rejected(reserved):
    with pytest.raises(ValidationError, match="reserved"):
        settings(
            indices=[{"name": "products", "search_fields": ["name"], "filter_fields": [reserved]}]
        )


def test_tools_are_allowlisted_and_mapping_filtered():
    a = adapter()
    tools = a.discover_tools()
    assert [t.name for t in tools] == ["catalog_search_products", "catalog_get_products"]
    search = tools[0]
    assert search.input_schema["additionalProperties"] is False
    assert set(search.input_schema["properties"]) == {"query", "size", "category", "price"}
    assert not any("delete" in t.name or "update" in t.name for t in tools)


async def test_search_builds_fixed_query_and_caps_size():
    client = FakeClient()
    a = adapter(client=client)
    a.discover_tools()
    result = await a.invoke(
        "catalog_search_products",
        {"query": "red shoes", "category": "footwear", "price": 3.5, "size": 1000},
    )
    args = client.search_args
    assert args["index"] == "products"
    assert args["body"]["size"] == 10
    assert args["body"]["query"]["bool"]["must"][0]["multi_match"] == {
        "query": "red shoes",
        "fields": ["name", "description"],
    }
    assert args["body"]["query"]["bool"]["filter"] == [
        {"term": {"category": "footwear"}},
        {"term": {"price": 3.5}},
    ]
    assert args["source_includes"] == ["name", "description", "category", "price"]
    assert result["hits"]


async def test_search_and_get_trim_sources_and_hit_metadata():
    client = FakeClient()
    client.search_response = {
        "hits": {
            "total": 1,
            "hits": [
                {
                    "_id": "1",
                    "_score": 1.0,
                    "_routing": "x",
                    "highlight": {},
                    "fields": {},
                    "_source": {"name": "item", "secret": "hidden", "category": "thing"},
                }
            ],
        }
    }
    a = adapter(client=client)
    a.discover_tools()
    result = await a.invoke("catalog_search_products", {"query": "item"})
    assert result["hits"] == [
        {
            "_id": "1",
            "_score": 1.0,
            "_source": {"name": "item", "category": "thing"},
        }
    ]
    client.get_source = {"name": "item", "secret": "hidden", "category": "thing"}
    get_result = await a.invoke("catalog_get_products", {"id": "1"})
    assert client.get_args["source_includes"] == ["name", "description", "category", "price"]
    # Backend-side includes are not the security boundary: extra returned fields
    # are removed locally for get responses too.
    assert get_result["_source"] == {"name": "item", "category": "thing"}


async def test_opensearch_uses_rest_source_include_parameter():
    client = FakeClient()
    a = adapter(settings(backend="opensearch"), client)
    a.discover_tools()
    await a.invoke("catalog_search_products", {"query": "item"})
    assert client.search_args["_source_includes"] == ["name", "description", "category", "price"]
    await a.invoke("catalog_get_products", {"id": "1"})
    assert client.get_args["_source_includes"] == ["name", "description", "category", "price"]


async def test_search_and_get_dispatch_through_to_thread(monkeypatch):
    import legacy2mcp.adapters.elasticsearch_adapter as module

    calls = []

    async def fake_to_thread(function, *args, **kwargs):
        calls.append(function.__name__)
        return function(*args, **kwargs)

    monkeypatch.setattr(module.asyncio, "to_thread", fake_to_thread)
    a = adapter()
    a.discover_tools()
    await a.invoke("catalog_search_products", {"query": "item"})
    await a.invoke("catalog_get_products", {"id": "1"})
    assert calls == ["search", "get"]


def test_tool_names_sanitize_index_and_reject_collisions():
    sanitized = settings(indices=[{"name": "products.v2", "search_fields": ["name"]}])
    client = FakeClient()
    client.indices.mappings["products.v2"] = client.indices.mappings["products"]
    assert [tool.name for tool in adapter(sanitized, client).discover_tools()] == [
        "catalog_search_products_v2",
        "catalog_get_products_v2",
    ]
    collision = settings(
        indices=[
            {"name": "products.v2", "search_fields": ["name"]},
            {"name": "products_v2", "search_fields": ["name"]},
        ]
    )
    with pytest.raises(AdapterError, match="same tool name"):
        adapter(collision, client).discover_tools()


def test_source_projection_filters_arrays_of_objects_without_mutating_input():
    source = {
        "items": [
            {"name": "first", "secret": "hidden"},
            {"name": "second", "secret": "also hidden"},
        ],
        "other": "hidden",
    }
    original = {
        "items": [
            {"name": "first", "secret": "hidden"},
            {"name": "second", "secret": "also hidden"},
        ],
        "other": "hidden",
    }

    projected = ElasticsearchAdapter._trim_source(source, ["items.name"])

    assert projected == {"items": [{"name": "first"}, {"name": "second"}]}
    assert source == original
    assert projected["items"][0] is not source["items"][0]


def test_source_projection_preserves_scalars_in_mixed_arrays():
    source = {
        "items": [
            {"name": "A", "secret": 1},
            "unexpected",
            {"name": "B", "secret": 2},
        ]
    }
    original = {
        "items": [
            {"name": "A", "secret": 1},
            "unexpected",
            {"name": "B", "secret": 2},
        ]
    }

    projected = ElasticsearchAdapter._trim_source(source, ["items.name"])

    assert projected == {"items": [{"name": "A"}, "unexpected", {"name": "B"}]}
    assert len(projected["items"]) == 3
    assert projected["items"][1] == "unexpected"
    assert source == original


def test_source_projection_preserves_scalars_in_nested_arrays():
    source = {
        "groups": [
            [{"name": "A", "secret": 1}, "inner scalar", {"name": "B", "secret": 2}],
            "outer scalar",
            [[{"name": "C", "secret": 3}, "deep scalar"]],
        ]
    }

    assert ElasticsearchAdapter._trim_source(source, ["groups.name"]) == {
        "groups": [
            [{"name": "A"}, "inner scalar", {"name": "B"}],
            "outer scalar",
            [[{"name": "C"}, "deep scalar"]],
        ]
    }


def test_source_projection_handles_nested_arrays_missing_values_and_empty_arrays():
    source = {
        "groups": [
            [{"name": "first", "secret": 1}, {"secret": 2}],
            [{"name": "second", "secret": 3}],
        ],
        "items": [{"secret": "missing name"}],
        "empty": [],
        "metadata": {"secret": "missing category"},
    }

    assert ElasticsearchAdapter._trim_source(
        source, ["groups.name", "items.name", "empty.value", "metadata.category"]
    ) == {
        "groups": [[{"name": "first"}, {}], [{"name": "second"}]],
        "items": [{}],
        "empty": [],
    }


def test_source_projection_parent_allowlist_wins_over_child_path():
    metadata = {"category": "tools", "secret": {"token": "keep because parent is allowed"}}
    source = {"metadata": metadata, "other": "hidden"}

    projected = ElasticsearchAdapter._trim_source(source, ["metadata.category", "metadata"])

    assert projected == {"metadata": metadata}
    assert projected["metadata"] is not metadata


def test_multifield_cannot_be_configured_as_return_source_field():
    client = FakeClient()
    client.indices.mappings["products"]["mappings"]["properties"]["name"]["fields"] = {
        "keyword": {"type": "keyword"}
    }
    a = adapter(
        settings(
            indices=[
                {
                    "name": "products",
                    "search_fields": ["name"],
                    "return_fields": ["name.keyword"],
                }
            ]
        ),
        client,
    )
    with pytest.raises(AdapterError, match="return field"):
        a.discover_tools()


@pytest.mark.parametrize(
    ("total", "expected", "relation"),
    [
        (10, 10, "eq"),
        ({"value": 12, "relation": "gte"}, 12, "gte"),
        ({"value": 12, "relation": "eq"}, 12, "eq"),
        (0, 0, "eq"),
        ({"value": 0, "relation": "eq"}, 0, "eq"),
    ],
)
async def test_search_normalizes_total_hits(total, expected, relation):
    client = FakeClient()
    client.search_response = {"hits": {"total": total, "hits": [{"_id": "1"}]}}
    a = adapter(client=client)
    a.discover_tools()
    result = await a.invoke("catalog_search_products", {"query": "item"})
    assert result == {
        "total": expected,
        "total_relation": relation,
        "hits": [{"_id": "1", "_score": None, "_source": {}}],
    }


@pytest.mark.parametrize(
    "total",
    [
        None,
        {},
        {"oops": 2},
        {"value": -1, "relation": "eq"},
        {"value": True, "relation": "eq"},
        {"value": 10},
        {"value": 10, "relation": []},
        "10",
        -1,
        True,
        1.0,
    ],
)
async def test_search_rejects_malformed_total_hits(total):
    client = FakeClient()
    client.search_response = {"hits": {"total": total, "hits": []}}
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed search total"):
        await a.invoke("catalog_search_products", {"query": "item"})


async def test_search_rejects_missing_total_hits():
    client = FakeClient()
    client.search_response = {"hits": {"hits": []}}
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed search total"):
        await a.invoke("catalog_search_products", {"query": "item"})


async def test_search_rejects_missing_hits_array():
    client = FakeClient()
    client.search_response = {"hits": {"total": 1}}
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed search hits"):
        await a.invoke("catalog_search_products", {"query": "item"})


@pytest.mark.parametrize("hits", [None, {}, "invalid"])
async def test_search_rejects_non_list_hits(hits):
    client = FakeClient()
    client.search_response = {"hits": {"total": 1, "hits": hits}}
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed search hits"):
        await a.invoke("catalog_search_products", {"query": "item"})


@pytest.mark.parametrize("hit", [None, 1, "not a hit", []])
async def test_search_rejects_hit_entries_that_are_not_mappings(hit):
    client = FakeClient()
    client.search_response = {"hits": {"total": 1, "hits": [hit]}}
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed search hits"):
        await a.invoke("catalog_search_products", {"query": "item"})


def test_mapping_discovery_accepts_object_api_response():
    client = FakeClient()
    client.indices.wrap_response = True
    tools = adapter(client=client).discover_tools()
    assert [tool.name for tool in tools] == ["catalog_search_products", "catalog_get_products"]


async def test_search_accepts_object_api_response():
    client = FakeClient()
    client.search_response = FakeObjectApiResponse(
        {"hits": {"total": {"value": 3, "relation": "eq"}, "hits": [{"_id": "3"}]}}
    )
    a = adapter(client=client)
    a.discover_tools()
    assert await a.invoke("catalog_search_products", {"query": "item"}) == {
        "total": 3,
        "total_relation": "eq",
        "hits": [{"_id": "3", "_score": None, "_source": {}}],
    }


async def test_get_accepts_object_api_response():
    client = FakeClient()
    client.wrap_get_response = True
    a = adapter(client=client)
    a.discover_tools()
    assert await a.invoke("catalog_get_products", {"id": "42"}) == {
        "_id": "42",
        "_source": {"name": "item"},
    }


def test_mapping_discovery_rejects_malformed_response_body():
    client = FakeClient()
    client.indices.get_mapping = lambda **kwargs: FakeObjectApiResponse([])
    with pytest.raises(AdapterError, match="malformed"):
        adapter(client=client).discover_tools()


@pytest.mark.parametrize(
    "response",
    [
        FakeObjectApiResponse([]),
        FakeObjectApiResponse({"unrelated": {}}),
    ],
)
async def test_search_rejects_malformed_response_body(response):
    client = FakeClient()
    client.search_response = response
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError, match="malformed"):
        await a.invoke("catalog_search_products", {"query": "item"})


async def test_get_rejects_malformed_response_body():
    client = FakeClient()
    client.get = lambda **kwargs: FakeObjectApiResponse([])
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError):
        await a.invoke("catalog_get_products", {"id": "42"})


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": ""},
        {"query": "  \t"},
        {"query": "item", "size": True},
        {"query": "item", "size": 0},
        {"query": "item", "size": -1},
        {"query": "item", "price": True},
        {"query": "item", "price": float("nan")},
        {"query": "item", "price": float("inf")},
        {"query": "item", "category": ["x"]},
        {"query": "item", "category": {"x": 1}},
    ],
)
async def test_runtime_validation_rejects_invalid_values(arguments):
    a = adapter()
    a.discover_tools()
    with pytest.raises(AdapterError):
        await a.invoke("catalog_search_products", arguments)


async def test_default_size_is_configured_maximum():
    client = FakeClient()
    a = adapter(client=client)
    a.discover_tools()
    await a.invoke("catalog_search_products", {"query": "item"})
    assert client.search_args["body"]["size"] == 10


async def test_boolean_filter_uses_boolean_type():
    a = _mapped_adapter(
        {"name": {"type": "text"}, "available": {"type": "boolean"}},
        configured_filters=("available",),
    )
    [search_tool, _] = a.discover_tools()
    assert search_tool.input_schema["properties"]["available"] == {"type": "boolean"}
    with pytest.raises(AdapterError):
        await a.invoke(search_tool.name, {"query": "item", "available": 1})


def _mapped_adapter(
    properties, configured_search=("name",), configured_filters=(), return_fields=None
):
    client = FakeClient()
    client.indices.mappings = {"products": {"mappings": {"properties": properties}}}
    a = adapter(
        settings(
            indices=[
                {
                    "name": "products",
                    "search_fields": list(configured_search),
                    "filter_fields": list(configured_filters),
                    **({"return_fields": list(return_fields)} if return_fields is not None else {}),
                }
            ]
        ),
        client=client,
    )
    return a


def test_nested_object_and_multifield_mapping_paths_are_resolved():
    a = _mapped_adapter(
        {
            "name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
            "address": {"type": "object", "properties": {"city": {"type": "keyword"}}},
            "metadata": {"properties": {"category": {"type": "keyword"}}},
        },
        configured_search=("name", "name.keyword", "address.city"),
        configured_filters=("metadata.category", "name.keyword"),
        return_fields=("name", "address.city", "metadata.category"),
    )
    [search_tool, _] = a.discover_tools()
    assert set(search_tool.input_schema["properties"]) == {
        "query",
        "size",
        "metadata.category",
        "name.keyword",
    }


@pytest.mark.parametrize(
    ("search_fields", "filter_fields", "properties"),
    [
        (("missing",), (), {"name": {"type": "text"}}),
        (("name",), ("missing",), {"name": {"type": "text"}}),
        (("blob",), (), {"blob": {"type": "binary"}}),
        (("name",), ("blob",), {"name": {"type": "text"}, "blob": {"type": "binary"}}),
        (
            ("name",),
            ("object",),
            {
                "name": {"type": "text"},
                "object": {"type": "object", "properties": {"child": {"type": "keyword"}}},
            },
        ),
        (
            ("name",),
            ("inner.value",),
            {
                "name": {"type": "text"},
                "inner": {"type": "nested", "properties": {"value": {"type": "keyword"}}},
            },
        ),
    ],
)
def test_missing_and_unsupported_mapping_fields_fail_discovery(
    search_fields, filter_fields, properties
):
    with pytest.raises(AdapterError):
        _mapped_adapter(properties, search_fields, filter_fields).discover_tools()


@pytest.mark.parametrize(
    "response", [{}, None, {"products": {}}, {"products": {"mappings": {"properties": []}}}]
)
def test_malformed_or_empty_mapping_fails_cleanly(response):
    client = FakeClient()
    client.indices.get_mapping = lambda **kwargs: response
    with pytest.raises(AdapterError, match="Mapping"):
        adapter(client=client).discover_tools()


@pytest.mark.parametrize(
    "backing_indices", [["products-000001"], ["products-000001", "products-000002"]]
)
def test_index_alias_mapping_is_rejected_without_selecting_a_backing_index(backing_indices):
    client = FakeClient()
    client.indices.get_mapping = lambda **kwargs: {
        name: {"mappings": {"properties": {"name": {"type": "text"}}}} for name in backing_indices
    }
    alias_settings = settings(indices=[{"name": "products-alias", "search_fields": ["name"]}])
    with pytest.raises(AdapterError, match="concrete index; aliases are unsupported"):
        ElasticsearchAdapter("catalog", alias_settings, client=client).discover_tools()


@pytest.mark.parametrize(
    "args",
    [
        {"query": "x", "query_dsl": {"match_all": {}}},
        {"query": "x", "index": "secrets"},
        {"query": "x", "unconfigured": "value"},
        {"query": "x", "category": {"script": "bad"}},
    ],
)
async def test_rejects_untrusted_search_arguments(args):
    a = adapter()
    a.discover_tools()
    with pytest.raises(AdapterError):
        await a.invoke("catalog_search_products", args)


async def test_get_by_id_and_arbitrary_index_not_accepted():
    client = FakeClient()
    a = adapter(client=client)
    a.discover_tools()
    assert (await a.invoke("catalog_get_products", {"id": "42"}))["_id"] == "42"
    assert client.get_args == {
        "index": "products",
        "id": "42",
        "source_includes": ["name", "description", "category", "price"],
    }


async def test_backend_error_is_clean_and_unknown_tool_fails():
    a = adapter()
    a.discover_tools()
    with pytest.raises(AdapterError):
        await a.invoke("catalog_missing", {})
    a._client.search = lambda **kw: (_ for _ in ()).throw(RuntimeError("secret-token"))
    with pytest.raises(AdapterError) as error:
        await a.invoke("catalog_search_products", {"query": "hi"})
    assert "secret-token" not in str(error.value)


def test_mapping_failure_is_adapter_error():
    client = FakeClient()
    client.indices.error = RuntimeError("credentials")
    with pytest.raises(AdapterError, match="mapping") as error:
        adapter(client=client).discover_tools()
    assert "credentials" not in str(error.value)


@pytest.mark.parametrize(
    ("backend", "module_name", "client_name", "timeout_name"),
    [
        ("elasticsearch", "elasticsearch", "Elasticsearch", "request_timeout"),
        ("opensearch", "opensearchpy", "OpenSearch", "timeout"),
    ],
)
def test_client_selection_hosts_and_timeout(
    monkeypatch, backend, module_name, client_name, timeout_name
):
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setitem(
        __import__("sys").modules, module_name, SimpleNamespace(**{client_name: Client})
    )
    client = ElasticsearchAdapter("catalog", settings(backend=backend))._get_client()
    assert isinstance(client, Client)
    assert captured["hosts"] == ["http://localhost:9200"]
    assert captured[timeout_name] == 15


@pytest.mark.parametrize(
    ("backend", "module_name", "client_name", "expected_key"),
    [
        ("elasticsearch", "elasticsearch", "Elasticsearch", "api_key"),
        ("opensearch", "opensearchpy", "OpenSearch", "headers"),
    ],
)
def test_client_api_key_auth_never_leaks(
    monkeypatch, backend, module_name, client_name, expected_key
):
    monkeypatch.setenv("SEARCH_KEY", "super-secret")
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setitem(
        __import__("sys").modules, module_name, SimpleNamespace(**{client_name: Client})
    )
    ElasticsearchAdapter(
        "catalog", settings(backend=backend, api_key_env="SEARCH_KEY")
    )._get_client()
    if expected_key == "api_key":
        assert captured[expected_key] == "super-secret"
    else:
        assert captured[expected_key] == {"Authorization": "ApiKey super-secret"}


@pytest.mark.parametrize("backend", ["elasticsearch", "opensearch"])
def test_client_basic_auth_and_empty_credentials_rejected(monkeypatch, backend):
    module_name, client_name = (
        ("elasticsearch", "Elasticsearch")
        if backend == "elasticsearch"
        else ("opensearchpy", "OpenSearch")
    )
    monkeypatch.setenv("SEARCH_USER", "alice")
    monkeypatch.setenv("SEARCH_PASSWORD", "secret")
    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setitem(
        __import__("sys").modules, module_name, SimpleNamespace(**{client_name: Client})
    )
    config = settings(backend=backend, username_env="SEARCH_USER", password_env="SEARCH_PASSWORD")
    ElasticsearchAdapter("catalog", config)._get_client()
    key = "basic_auth" if backend == "elasticsearch" else "http_auth"
    assert captured[key] == ("alice", "secret")
    monkeypatch.setenv("SEARCH_PASSWORD", "")
    with pytest.raises(AdapterError, match="missing or empty") as error:
        ElasticsearchAdapter("catalog", config)._get_client()
    assert "secret" not in str(error.value)


def test_missing_username_password_environment_variables_are_clean(monkeypatch):
    monkeypatch.delenv("SEARCH_USER", raising=False)
    monkeypatch.delenv("SEARCH_PASSWORD", raising=False)
    config = settings(username_env="SEARCH_USER", password_env="SEARCH_PASSWORD")
    with pytest.raises(AdapterError, match="missing or empty") as error:
        ElasticsearchAdapter("catalog", config)._get_client()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("backend", "module_name"), [("elasticsearch", "elasticsearch"), ("opensearch", "opensearchpy")]
)
def test_missing_optional_client_dependency_is_actionable(monkeypatch, backend, module_name):
    monkeypatch.setitem(__import__("sys").modules, module_name, None)
    with pytest.raises(AdapterError, match="pip install legacy2mcp"):
        ElasticsearchAdapter("catalog", settings(backend=backend))._get_client()


def test_missing_api_key_environment_variable_is_clean(monkeypatch):
    monkeypatch.delenv("MISSING_SEARCH_KEY", raising=False)
    with pytest.raises(AdapterError, match="MISSING_SEARCH_KEY") as error:
        ElasticsearchAdapter("catalog", settings(api_key_env="MISSING_SEARCH_KEY"))._get_client()
    assert "super-secret" not in str(error.value)


async def test_get_backend_failure_is_clean():
    client = FakeClient()
    client.get = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("credentials are secret"))
    a = adapter(client=client)
    a.discover_tools()
    with pytest.raises(AdapterError) as error:
        await a.invoke("catalog_get_products", {"id": "1"})
    assert "credentials are secret" not in str(error.value)


def test_client_close_closes_once_and_clears_reference():
    client = FakeClient()
    a = adapter(client=client)
    a.close()
    a.close()
    assert client.closed is True
    assert a._client is None


def test_close_error_is_wrapped_without_backend_details():
    client = FakeClient()
    client.close = lambda: (_ for _ in ()).throw(RuntimeError("private backend response"))
    with pytest.raises(AdapterError) as error:
        adapter(client=client).close()
    assert "private backend response" not in str(error.value)


def test_build_adapter_and_server_discovery_flow():
    config = AdapterConfig.model_validate(
        {"id": "catalog", "type": "elasticsearch", "config": settings().model_dump()}
    )
    assert isinstance(build_adapter(config), ElasticsearchAdapter)
    # Verify registration and policy path without a live service by replacing factory.
    from legacy2mcp.config import Legacy2McpConfig

    app_config = Legacy2McpConfig.model_validate(
        {
            "adapters": [
                {"id": "catalog", "type": "elasticsearch", "config": settings().model_dump()}
            ],
            "security": {"audit": {"enabled": False}},
        }
    )
    app = Legacy2McpApp.__new__(Legacy2McpApp)
    app.config = app_config
    app._adapters, app._tools, app._role_rules = {}, {}, {}
    import legacy2mcp.server as server

    original = server.build_adapter
    server.build_adapter = lambda _: adapter()
    try:
        app._load_adapters()
    finally:
        server.build_adapter = original
    assert "catalog_search_products" in app._tools
