"""Read-only Elasticsearch and OpenSearch adapter with fixed query shapes."""

from __future__ import annotations

import asyncio
import copy
import math
import os
import re
from collections.abc import Mapping
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import ElasticsearchAdapterSettings, SearchIndexSettings

# Keep the exposed types explicit. In particular, objects and nested values
# need different query semantics and are not valid simple term filters.
_FILTER_TYPES: dict[str, str] = {
    "keyword": "string",
    "integer": "integer",
    "long": "integer",
    "short": "integer",
    "byte": "integer",
    "float": "number",
    "double": "number",
    "half_float": "number",
    "scaled_float": "number",
    "boolean": "boolean",
    "date": "string",
}
_SEARCH_TYPES = {"text", "match_only_text", "keyword", "constant_keyword"}


class ElasticsearchAdapter(BaseAdapter):
    """Expose configured search and get tools; never accepts raw Query DSL."""

    adapter_type = "elasticsearch"

    def _source_include_kwargs(self, fields: list[str] | None) -> dict[str, list[str]]:
        # elasticsearch-py renamed the REST `_source_includes` parameter to
        # `source_includes`; opensearch-py retains the REST parameter name.
        key = "source_includes" if self.settings.backend == "elasticsearch" else "_source_includes"
        return {key: fields or []}

    def __init__(self, adapter_id: str, settings: ElasticsearchAdapterSettings, client: Any = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._client = client
        # tool name -> (operation, allowlisted index, search fields, filter field types)
        self._tools: dict[str, tuple[str, SearchIndexSettings, list[str], dict[str, str]]] = {}

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        kwargs: dict[str, Any] = {"hosts": self.settings.hosts}
        credentials: tuple[str, str] | None = None
        api_key: str | None = None
        if self.settings.api_key_env:
            api_key = os.environ.get(self.settings.api_key_env)
            if not api_key:
                raise AdapterError(
                    f"Environment variable '{self.settings.api_key_env}' is missing or empty."
                )
        elif self.settings.username_env:
            username = os.environ.get(self.settings.username_env)
            password = os.environ.get(self.settings.password_env or "")
            if not username or not password:
                raise AdapterError("Configured search backend credentials are missing or empty.")
            credentials = (username, password)

        try:
            if self.settings.backend == "elasticsearch":
                kwargs["request_timeout"] = self.settings.timeout_seconds
                if api_key is not None:
                    kwargs["api_key"] = api_key
                elif credentials is not None:
                    kwargs["basic_auth"] = credentials
                try:
                    from elasticsearch import Elasticsearch
                except ImportError as exc:
                    raise AdapterError(
                        "Elasticsearch support requires `pip install legacy2mcp[elasticsearch]`."
                    ) from exc
                self._client = Elasticsearch(**kwargs)
            else:
                kwargs["timeout"] = self.settings.timeout_seconds
                if api_key is not None:
                    # opensearch-py accepts persistent custom headers on its
                    # transport; unlike elasticsearch-py it has no client-level
                    # api_key constructor option.
                    kwargs["headers"] = {"Authorization": f"ApiKey {api_key}"}
                elif credentials is not None:
                    kwargs["http_auth"] = credentials
                try:
                    from opensearchpy import OpenSearch
                except ImportError as exc:
                    raise AdapterError(
                        "OpenSearch support requires `pip install legacy2mcp[opensearch]`."
                    ) from exc
                self._client = OpenSearch(**kwargs)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError("Could not initialize the configured search backend.") from exc
        return self._client

    @staticmethod
    def _normalize_response(response: Any) -> Mapping[str, Any]:
        """Return a mapping body from either SDK dictionaries or response wrappers."""
        try:
            body = response.body
        except AttributeError:
            body = response
        except Exception as exc:
            raise ValueError("response body could not be read") from exc
        if not isinstance(body, Mapping):
            raise ValueError("response body must be a mapping")
        return body

    @staticmethod
    def _properties(mapping: Any, index_name: str) -> dict[str, Any]:
        """Extract and validate the configured index's mapping properties."""
        mapping = ElasticsearchAdapter._normalize_response(mapping)
        index_mapping = mapping.get(index_name)
        if not isinstance(index_mapping, Mapping):
            if mapping:
                raise ValueError(
                    "mapping response did not contain the configured name; aliases are unsupported"
                )
            raise ValueError("mapping response is empty or missing the configured index")
        mappings = index_mapping.get("mappings")
        if not isinstance(mappings, Mapping):
            raise ValueError("index mapping is missing its mappings object")
        properties = mappings.get("properties")
        if not isinstance(properties, Mapping) or not properties:
            raise ValueError("index mapping has no valid properties")
        return dict(properties)

    @staticmethod
    def _field(properties: dict[str, Any], name: str) -> dict[str, Any] | None:
        """Resolve a scalar property path through object properties or multi-fields."""
        current: Any = properties
        parts = name.split(".")
        for position, part in enumerate(parts):
            if not isinstance(current, dict):
                return None
            spec = current.get(part)
            if not isinstance(spec, dict):
                return None
            field_type = spec.get("type")
            if position == len(parts) - 1:
                if field_type in {None, "object", "nested"}:
                    return None
                return spec
            if field_type == "nested":
                # A nested query is required to search/filter these descendants.
                return None
            if isinstance(spec.get("properties"), dict):
                current = spec["properties"]
            elif isinstance(spec.get("fields"), dict):
                current = spec["fields"]
            else:
                return None
        return None

    @staticmethod
    def _source_field(properties: dict[str, Any], name: str) -> dict[str, Any] | None:
        """Resolve only actual `_source` properties, never mapping multi-fields."""
        current: Any = properties
        parts = name.split(".")
        for position, part in enumerate(parts):
            if not isinstance(current, Mapping):
                return None
            spec = current.get(part)
            if not isinstance(spec, Mapping):
                return None
            field_type = spec.get("type")
            if position == len(parts) - 1:
                if field_type in {None, "object", "nested"}:
                    return None
                return dict(spec)
            if field_type == "nested":
                return None
            current = spec.get("properties")
        return None

    def discover_tools(self) -> list[ToolDefinition]:
        client = self._get_client()
        tools: list[ToolDefinition] = []
        self._tools.clear()
        generated: dict[str, str] = {}
        for index in self.settings.indices:
            safe_index = re.sub(r"[^A-Za-z0-9_-]", "_", index.name)
            for operation in ("search", "get"):
                name = f"{self.adapter_id}_{operation}_{safe_index}"
                previous = generated.get(name)
                if previous is not None and previous != index.name:
                    raise AdapterError(
                        f"Configured indices '{previous}' and '{index.name}' generate the same tool name '{name}'."
                    )
                generated[name] = index.name
            try:
                response = client.indices.get_mapping(index=index.name)
            except AdapterError:
                raise
            except Exception as exc:
                raise AdapterError(
                    f"Could not read mapping for configured index '{index.name}'."
                ) from exc
            try:
                properties = self._properties(response, index.name)
            except ValueError as exc:
                if "aliases are unsupported" in str(exc):
                    raise AdapterError(
                        f"Configured index '{index.name}' must be a concrete index; aliases are unsupported."
                    ) from exc
                raise AdapterError(
                    f"Mapping for configured index '{index.name}' is empty or malformed."
                ) from exc

            search_fields: list[str] = []
            for name in index.search_fields:
                field = self._field(properties, name)
                if field is None or field.get("type") not in _SEARCH_TYPES:
                    raise AdapterError(
                        f"Configured search field '{name}' on index '{index.name}' is missing or unsupported."
                    )
                search_fields.append(name)

            filter_types: dict[str, str] = {}
            for name in index.filter_fields:
                field = self._field(properties, name)
                if field is None or field.get("type") not in _FILTER_TYPES:
                    raise AdapterError(
                        f"Configured filter field '{name}' on index '{index.name}' is missing or unsupported."
                    )
                filter_types[name] = field["type"]

            for name in index.return_fields or []:
                if self._source_field(properties, name) is None:
                    raise AdapterError(
                        f"Configured return field '{name}' on index '{index.name}' is missing or is not a source property."
                    )

            tools.append(self._make_tool("search", index, search_fields, filter_types))
            tools.append(self._make_tool("get", index, search_fields, {}))
        return tools

    def _make_tool(
        self,
        operation: str,
        index: SearchIndexSettings,
        search_fields: list[str],
        filter_types: dict[str, str],
    ) -> ToolDefinition:
        safe_index = re.sub(r"[^A-Za-z0-9_-]", "_", index.name)
        name = f"{self.adapter_id}_{operation}_{safe_index}"
        if operation == "search":
            properties: dict[str, Any] = {
                "query": {"type": "string", "minLength": 1},
                "size": {"type": "integer", "minimum": 1, "maximum": index.max_size},
            }
            for field, field_type in filter_types.items():
                properties[field] = {"type": _FILTER_TYPES[field_type]}
            schema = {
                "type": "object",
                "properties": properties,
                "required": ["query"],
                "additionalProperties": False,
            }
            description = index.description or f"Search configured fields in index '{index.name}'."
        else:
            schema = {
                "type": "object",
                "properties": {"id": {"type": "string", "minLength": 1}},
                "required": ["id"],
                "additionalProperties": False,
            }
            description = f"Retrieve one document by ID from configured index '{index.name}'."
        if name in self._tools:
            raise AdapterError(f"Generated duplicate tool name '{name}'.")
        self._tools[name] = (operation, index, search_fields, filter_types)
        return ToolDefinition(
            name=name,
            description=description,
            input_schema=schema,
            metadata={
                "adapter_type": self.adapter_type,
                "adapter_id": self.adapter_id,
                "index": index.name,
                "operation": operation,
                "side_effect": "read",
            },
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        tool = self._tools.get(tool_name)
        if tool is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        if not isinstance(arguments, dict):
            raise AdapterError("Tool arguments must be an object.")
        operation, index, search_fields, filter_types = tool
        expected = {"id"} if operation == "get" else {"query", "size", *filter_types}
        if set(arguments) - expected:
            raise AdapterError("Tool arguments contain unsupported fields.")

        try:
            client = self._get_client()
            if operation == "get":
                document_id = arguments.get("id")
                if not isinstance(document_id, str) or not document_id:
                    raise AdapterError("Document id must be a non-empty string.")
                try:
                    result = self._normalize_response(
                        await asyncio.to_thread(
                            client.get,
                            index=index.name,
                            id=document_id,
                            **self._source_include_kwargs(index.return_fields),
                        )
                    )
                except ValueError as exc:
                    raise AdapterError(
                        "Search backend returned a malformed document response."
                    ) from exc
                response_id = result.get("_id")
                source = result.get("_source", {})
                if not isinstance(response_id, str) or not isinstance(source, Mapping):
                    raise AdapterError("Search backend returned a malformed document response.")
                return {
                    "_id": response_id,
                    "_source": self._trim_source(source, index.return_fields or []),
                }

            query_text = arguments.get("query")
            if not isinstance(query_text, str) or not query_text.strip():
                raise AdapterError("query must be a non-empty string.")
            size = arguments.get("size", index.max_size)
            if type(size) is not int or size < 1:
                raise AdapterError("size must be a positive integer.")
            size = min(size, index.max_size)

            filters = []
            for field, value in arguments.items():
                if field in {"query", "size"}:
                    continue
                field_type = filter_types.get(field)
                if field_type is None or not self._valid_value(value, field_type):
                    raise AdapterError(f"Invalid filter value for configured field '{field}'.")
                filters.append({"term": {field: value}})

            body = {
                "query": {
                    "bool": {
                        "must": [{"multi_match": {"query": query_text, "fields": search_fields}}],
                        "filter": filters,
                    }
                },
                "size": size,
            }
            try:
                response = self._normalize_response(
                    await asyncio.to_thread(
                        client.search,
                        index=index.name,
                        body=body,
                        **self._source_include_kwargs(index.return_fields),
                    )
                )
            except ValueError as exc:
                raise AdapterError("Search backend returned a malformed search response.") from exc
            hits_container = response.get("hits")
            if not isinstance(hits_container, Mapping):
                raise AdapterError("Search backend returned a malformed search response.")
            raw_total = hits_container.get("total")
            if isinstance(raw_total, Mapping):
                relation = raw_total.get("relation")
                raw_total = raw_total.get("value")
                if not isinstance(relation, str) or relation not in {"eq", "gte"}:
                    raise AdapterError("Search backend returned a malformed search total.")
            else:
                relation = "eq"
            if type(raw_total) is not int or raw_total < 0:
                raise AdapterError("Search backend returned a malformed search total.")
            total = raw_total
            hits = hits_container.get("hits")
            if not isinstance(hits, list) or any(not isinstance(hit, Mapping) for hit in hits):
                raise AdapterError("Search backend returned malformed search hits.")
            normalized_hits = []
            for hit in hits:
                hit_id = hit.get("_id")
                score = hit.get("_score")
                source = hit.get("_source", {})
                if not isinstance(hit_id, str) or not isinstance(source, Mapping):
                    raise AdapterError("Search backend returned malformed search hits.")
                if score is not None and (
                    type(score) not in {int, float} or not math.isfinite(score)
                ):
                    raise AdapterError("Search backend returned malformed search hits.")
                normalized_hits.append(
                    {
                        "_id": hit_id,
                        "_score": score,
                        "_source": self._trim_source(source, index.return_fields or []),
                    }
                )
            return {"total": total, "total_relation": relation, "hits": normalized_hits}
        except AdapterError:
            raise
        except Exception as exc:
            # Backend exception text may include request/auth details.
            raise AdapterError(f"Search backend failed while invoking '{tool_name}'.") from exc

    @staticmethod
    def _trim_source(source: Mapping[str, Any], fields: list[str]) -> dict[str, Any]:
        terminal = object()
        missing = object()
        paths: dict[Any, Any] = {}
        for field in fields:
            node = paths
            for part in field.split("."):
                node = node.setdefault(part, {})
            node[terminal] = True

        def project(value: Any, node: dict[Any, Any], *, in_array: bool = False) -> Any:
            if terminal in node:
                return copy.deepcopy(value)
            if isinstance(value, list):
                projected = []
                for item in value:
                    if not isinstance(item, (Mapping, list)):
                        projected.append(copy.deepcopy(item))
                        continue
                    result = project(item, node, in_array=True)
                    if result is not missing:
                        projected.append(result)
                return projected
            if not isinstance(value, Mapping):
                return missing

            projected = {}
            for key, child_node in node.items():
                if key is terminal or key not in value:
                    continue
                result = project(value[key], child_node)
                if result is not missing:
                    projected[key] = result
            if not projected and not in_array:
                return missing
            return projected

        result = project(source, paths)
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _valid_value(value: Any, field_type: str) -> bool:
        expected_type = _FILTER_TYPES[field_type]
        if expected_type == "integer":
            return type(value) is int
        if expected_type == "number":
            if type(value) is int:
                return True
            return type(value) is float and math.isfinite(value)
        if expected_type == "boolean":
            return type(value) is bool
        return isinstance(value, str)

    def close(self) -> None:
        if self._client is None:
            return
        client, self._client = self._client, None
        try:
            client.close()
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError("Could not close the search backend client cleanly.") from exc
