"""
The MCP server core.

Deliberately uses the MCP SDK's low-level `Server` (on_list_tools/
on_call_tool handlers, constructor-registered as of mcp>=2.0 -- 1.x used
`@server.list_tools()`/`@server.call_tool()` decorators instead; both are
the same "low-level" API, just a different registration mechanism) rather
than the MCPServer/FastMCP decorator API: that one infers a tool's input
schema from a Python function's type-hinted signature, which works well
when you're hand-writing tools but not when tools (and their schemas) are
discovered dynamically at startup from a WSDL that isn't known until
config is loaded. The low-level API lets us hand it an arbitrary JSON
Schema per tool, which is exactly what schema.xsd_to_jsonschema produces.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.cassandra_adapter import CassandraAdapter
from legacy2mcp.adapters.db_adapter import DbAdapter
from legacy2mcp.adapters.edi_adapter import EdiAdapter
from legacy2mcp.adapters.elasticsearch_adapter import ElasticsearchAdapter
from legacy2mcp.adapters.graphql_adapter import GraphQLAdapter
from legacy2mcp.adapters.grpc_adapter import GrpcAdapter
from legacy2mcp.adapters.hl7_adapter import Hl7Adapter
from legacy2mcp.adapters.jms_adapter import JmsAdapter
from legacy2mcp.adapters.mongodb_adapter import MongoAdapter
from legacy2mcp.adapters.mqtt_adapter import MqttAdapter
from legacy2mcp.adapters.queue_adapter import QueueAdapter
from legacy2mcp.adapters.redis_adapter import RedisAdapter
from legacy2mcp.adapters.rest_adapter import RestAdapter
from legacy2mcp.adapters.sap_rfc_adapter import SapRfcAdapter
from legacy2mcp.adapters.soap_adapter import SoapAdapter
from legacy2mcp.capabilities import (
    META_TOOL_NAME,
    build_describe_capabilities_entry,
    summarize_capabilities,
)
from legacy2mcp.config import LEGACY_TOKEN_LABEL, AdapterConfig, Legacy2McpConfig
from legacy2mcp.http_auth import ROLE_STATE_KEY, BearerTokenMiddleware
from legacy2mcp.security.audit import AuditLogger, redact_arguments
from legacy2mcp.security.authorization import ToolPolicy, short_tool_name
from legacy2mcp.security.validation import ValidationError, validate_arguments

logger = logging.getLogger("legacy2mcp.server")


def build_adapter(adapter_config: AdapterConfig) -> BaseAdapter:
    if adapter_config.type == "soap":
        return SoapAdapter(adapter_config.id, adapter_config.soap_settings())
    if adapter_config.type == "db":
        return DbAdapter(adapter_config.id, adapter_config.db_settings())
    if adapter_config.type == "rest":
        return RestAdapter(adapter_config.id, adapter_config.rest_settings())
    if adapter_config.type == "queue":
        return QueueAdapter(adapter_config.id, adapter_config.queue_settings())
    if adapter_config.type == "jms":
        return JmsAdapter(adapter_config.id, adapter_config.jms_settings())
    if adapter_config.type == "graphql":
        return GraphQLAdapter(adapter_config.id, adapter_config.graphql_settings())
    if adapter_config.type == "elasticsearch":
        return ElasticsearchAdapter(adapter_config.id, adapter_config.elasticsearch_settings())
    if adapter_config.type == "sap_rfc":
        return SapRfcAdapter(adapter_config.id, adapter_config.sap_rfc_settings())
    if adapter_config.type == "redis":
        return RedisAdapter(adapter_config.id, adapter_config.redis_settings())

    if adapter_config.type == "cassandra":
        return CassandraAdapter(adapter_config.id, adapter_config.cassandra_settings())
    if adapter_config.type == "edi":
        return EdiAdapter(adapter_config.id, adapter_config.edi_settings())
    if adapter_config.type == "mongodb":
        return MongoAdapter(adapter_config.id, adapter_config.mongodb_settings())
    if adapter_config.type == "mqtt":
        return MqttAdapter(adapter_config.id, adapter_config.mqtt_settings())
    if adapter_config.type == "hl7":
        return Hl7Adapter(adapter_config.id, adapter_config.hl7_settings())
    if adapter_config.type == "grpc":
        return GrpcAdapter(adapter_config.id, adapter_config.grpc_settings())
    raise ValueError(f"Unknown adapter type: '{adapter_config.type}'")


class Legacy2McpApp:
    """Wires config -> adapters -> discovered tools -> MCP Server handlers."""

    def __init__(self, config: Legacy2McpConfig):
        self.config = config
        self.audit = AuditLogger(
            path=config.security.audit.path, enabled=config.security.audit.enabled
        )

        self._adapters: dict[str, BaseAdapter] = {}
        self._tools: dict[str, tuple[BaseAdapter, ToolDefinition]] = {}
        # Tool name -> (its adapter's policy, its short name), only for tools of
        # an adapter with an `authorization.roles` map: these are checked
        # against the caller's role on every request.
        self._role_rules: dict[str, tuple[ToolPolicy, str]] = {}

        self._load_adapters()
        self._register_capabilities_tool()

        # Bound methods, not closures defined after construction -- mcp>=2.0
        # wires on_list_tools/on_call_tool in via the constructor rather than
        # decorators applied to an already-built Server.
        self.mcp_server = Server(
            config.server.name,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
        )

    def _load_adapters(self) -> None:
        for adapter_config in self.config.adapters:
            if not adapter_config.enabled:
                logger.info("Adapter '%s' is disabled, skipping.", adapter_config.id)
                continue

            adapter = build_adapter(adapter_config)
            self._adapters[adapter_config.id] = adapter

            tool_defs = self._authorized_tools(adapter_config, adapter.discover_tools())
            for tool_def in tool_defs:
                if tool_def.name in self._tools:
                    raise ValueError(
                        f"Duplicate tool name '{tool_def.name}' -- two adapters produced "
                        f"the same tool name. Give adapters distinct ids."
                    )
                self._tools[tool_def.name] = (adapter, tool_def)
            self._record_role_rules(adapter_config, tool_defs)

            logger.info(
                "Adapter '%s' (%s) exposed %d tool(s).",
                adapter_config.id,
                adapter_config.type,
                len(tool_defs),
            )

    @staticmethod
    def _authorized_tools(
        adapter_config: AdapterConfig, tool_defs: list[ToolDefinition]
    ) -> list[ToolDefinition]:
        """The adapter's `authorization` patterns applied to what its
        `discover_tools()` returned, so they can only narrow it. A hidden tool
        is never registered: it is absent from tools/list and
        describe_capabilities, and a call to it is an unknown tool."""
        if adapter_config.authorization is None:
            return tool_defs
        policy = ToolPolicy.from_config(adapter_config.authorization)
        short_names = [short_tool_name(adapter_config.id, t.name) for t in tool_defs]
        for pattern in policy.unmatched_patterns(short_names):
            logger.warning(
                "Adapter '%s': authorization pattern '%s' matches none of its discovered tools.",
                adapter_config.id,
                pattern,
            )
        kept = [t for t, short in zip(tool_defs, short_names) if policy.permits(short)]
        if len(kept) < len(tool_defs):
            logger.info(
                "Adapter '%s': authorization patterns hide %d of %d tool(s).",
                adapter_config.id,
                len(tool_defs) - len(kept),
                len(tool_defs),
            )
        return kept

    def _record_role_rules(
        self, adapter_config: AdapterConfig, tool_defs: list[ToolDefinition]
    ) -> None:
        """For an adapter with an `authorization.roles` map, remembers which
        policy each of its served tools is checked against per request, and
        warns about a role or a role pattern that can never match, so a typo
        shows at startup instead of as a caller who silently sees nothing."""
        authz = adapter_config.authorization
        if authz is None or authz.roles is None:
            return
        policy = ToolPolicy.from_config(authz)
        short_names = [short_tool_name(adapter_config.id, t.name) for t in tool_defs]
        if not authz.roles:
            logger.warning(
                "Adapter '%s': authorization.roles is empty, so no caller sees any of its tools.",
                adapter_config.id,
            )
        for role in sorted(set(authz.roles) - self._configured_roles()):
            logger.warning(
                "Adapter '%s': authorization role '%s' is neither in authorization.roles nor "
                "authorization.stdio_role, so no caller has it.",
                adapter_config.id,
                role,
            )
        for role, pattern in policy.unmatched_role_patterns(short_names):
            logger.warning(
                "Adapter '%s': role '%s' pattern '%s' matches none of its tools.",
                adapter_config.id,
                role,
                pattern,
            )
        for tool_def, short in zip(tool_defs, short_names):
            self._role_rules[tool_def.name] = (policy, short)

    def _configured_roles(self) -> set[str]:
        """Every role a caller can have: one with a token, or the stdio role."""
        authorization = self.config.authorization
        roles = set(authorization.roles)
        if authorization.stdio_role:
            roles.add(authorization.stdio_role)
        return roles

    def _caller(self, ctx: Any) -> tuple[str, str | None]:
        """The caller behind one MCP request, as (audit identity, role).

        Over stdio the role is authorization.stdio_role, logged as
        `stdio:<role>`. Over HTTP it is the label BearerTokenMiddleware put in
        the request's state for the token the request carried, logged as
        `http:<label>`. server.token_env's token is logged as
        `http:server.token_env` but has no role, so it gets nothing from an
        adapter with an `authorization.roles` map. With no role the identity
        is "unknown", as before roles existed. stdio_role is used only when
        the server really runs over stdio, so an HTTP call that somehow
        carries no request is never given that role."""
        request = getattr(ctx, "request", None)
        if request is None:
            role = self.config.authorization.stdio_role
            if role and self.config.server.transport == "stdio":
                return f"stdio:{role}", role
            return "unknown", None
        state = getattr(request, "scope", {}).get("state") or {}
        label = state.get(ROLE_STATE_KEY)
        if not label:
            return "unknown", None
        return f"http:{label}", None if label == LEGACY_TOKEN_LABEL else label

    def _permits(self, name: str, role: str | None) -> bool:
        """Whether a caller with `role` may see and call the registered tool
        `name`: always, unless its adapter has an `authorization.roles` map."""
        rule = self._role_rules.get(name)
        return rule is None or rule[0].permits_role(rule[1], role)

    def _visible_tools(self, role: str | None) -> dict[str, tuple[BaseAdapter, ToolDefinition]]:
        """The registered tools a caller with `role` may see and call."""
        if not self._role_rules:
            return self._tools
        return {name: entry for name, entry in self._tools.items() if self._permits(name, role)}

    def _register_capabilities_tool(self) -> None:
        """`describe_capabilities`: always on, read-only, no side effects --
        unlike every other toggle in this codebase (which all gate
        something with a real consequence: write access, audit logging),
        there's no meaningful "off" state worth a config flag for this."""
        adapter, tool_def = build_describe_capabilities_entry(self._tools)
        if tool_def.name in self._tools:
            raise ValueError(
                f"An adapter already produced a tool literally named '{tool_def.name}' -- rename it."
            )
        self._adapters[adapter.adapter_id] = adapter
        self._tools[tool_def.name] = (adapter, tool_def)

        if not self._tools:
            logger.warning(
                "No tools were discovered from any adapter. Check that adapters are "
                "enabled and reachable, and that operations aren't all filtered out."
            )

    async def _on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        _, role = self._caller(ctx)
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool_def.name,
                    description=tool_def.description,
                    inputSchema=tool_def.input_schema or {"type": "object"},
                )
                for _, tool_def in self._visible_tools(role).values()
            ]
        )

    async def _on_call_tool(
        self, ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = params.arguments or {}
        identity, role = self._caller(ctx)
        try:
            content = await self._dispatch(params.name, arguments, identity=identity, role=role)
        except Exception as exc:
            # Tool-execution failures (bad args, adapter/transport errors)
            # are reported as an error *result*, not a JSON-RPC protocol
            # error -- that's what lets a client show the LLM what went
            # wrong instead of surfacing a generic transport failure.
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))], isError=True
            )
        return types.CallToolResult(content=content)

    async def _dispatch(
        self,
        name: str,
        arguments: dict[str, Any],
        identity: str = "unknown",
        role: str | None = None,
    ) -> list[types.TextContent]:
        # A tool hidden by the allow/deny patterns was never registered, and
        # one the caller's role may not use fails _permits. Both get the same
        # answer as a tool that doesn't exist, before anything is logged.
        if name not in self._tools or not self._permits(name, role):
            raise ValueError(f"Unknown tool: '{name}'")

        adapter, tool_def = self._tools[name]
        # A tool that handles sensitive values names the only arguments whose
        # values may be logged; everything else is redacted.
        loggable = tool_def.metadata.get("audit_log_arguments")
        logged_arguments = (
            arguments if loggable is None
            else redact_arguments(arguments, tool_def.input_schema, loggable)
        )
        started_at = self.audit.log_call_start(name, logged_arguments, identity=identity)

        try:
            validate_arguments(arguments, tool_def.input_schema, name)
            if name == META_TOOL_NAME:
                # Summarizes only the tools this caller's role may see.
                result = summarize_capabilities(self._visible_tools(role))
            else:
                result = await adapter.invoke(name, arguments)
        except ValidationError as exc:
            # A schema message quotes the offending value, so a redacting tool
            # logs only that validation failed.
            logged = "Arguments failed schema validation." if loggable is not None else str(exc)
            self.audit.log_call_error(name, started_at, logged, identity=identity)
            raise ValueError(str(exc)) from exc
        except AdapterError as exc:
            self.audit.log_call_error(name, started_at, str(exc), identity=identity)
            raise ValueError(str(exc)) from exc
        except Exception as exc:  # defensive catch-all
            # Any text could quote a value here, so a redacting tool logs only the type.
            detail = type(exc).__name__ if loggable is not None else str(exc)
            self.audit.log_call_error(
                name, started_at, f"Unexpected error: {detail}", identity=identity
            )
            raise

        self.audit.log_call_success(name, started_at, identity=identity)
        return [types.TextContent(type="text", text=json.dumps(result, default=str))]

    def close(self) -> None:
        for adapter in self._adapters.values():
            adapter.close()

    def http_app(self) -> Any:
        """The ASGI app `run_http()` serves: the MCP SDK's Streamable HTTP app
        over this same Server (so the same tools, validation and audit log as
        stdio), behind the bearer-token check when server.token_env is set.
        On a loopback host the SDK also turns on DNS-rebinding protection: the
        Host and Origin headers must be local."""
        server_config = self.config.server
        app = self.mcp_server.streamable_http_app(
            streamable_http_path=server_config.path, host=server_config.host
        )
        # Each accepted token, server.token_env's and every authorization.roles
        # token, mapped to the label the audit log records for its caller.
        tokens = self.config.http_tokens()
        return BearerTokenMiddleware(app, tokens=tokens) if tokens else app

    async def run_http(self) -> None:
        import uvicorn

        server_config = self.config.server
        uvicorn_config = uvicorn.Config(
            self.http_app(),
            host=server_config.host,
            port=server_config.port,
            log_level="warning",
            lifespan="on",
        )
        await uvicorn.Server(uvicorn_config).serve()

    async def run_stdio(self) -> None:
        async with stdio_server() as (read_stream, write_stream):
            await self.mcp_server.run(
                read_stream,
                write_stream,
                self.mcp_server.create_initialization_options(),
            )
