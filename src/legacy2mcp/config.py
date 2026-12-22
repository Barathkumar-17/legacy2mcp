"""
Configuration schema for legacy2mcp.

Config is a single YAML file. Anything secret (passwords, API keys,
connection strings) is referenced by *_env fields and read from the
process environment at startup -- never written into the YAML
directly. This keeps config files safe to commit to a repo alongside
the app.

v0.1 implements the "soap" adapter type. v0.2 adds "db" (Postgres /
SQL Server / Oracle, table allowlist + named parameterized queries
only -- no arbitrary SQL from the LLM, ever). "queue" (RabbitMQ, IBM MQ
through pymqi, Kafka through confluent-kafka, or Amazon SQS through boto3)
publishes to and reads the queues or topics listed in config.
"""

from __future__ import annotations

import codecs
import ipaddress
import json
import math
import os
import re
import ssl
import unicodedata
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)


class ConfigError(Exception):
    """Raised when a config file is missing, unreadable, not valid YAML, or
    fails schema validation -- one exception type the CLI can turn into a
    clean `error: ...` line, same idea as `ContractError` for contracts."""


class BasicAuthConfig(BaseModel):
    type: Literal["basic"] = "basic"
    username: str
    password_env: str

    def resolve_password(self) -> str:
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set (required for basic auth)."
            )
        return value


class NoAuthConfig(BaseModel):
    type: Literal["none"] = "none"


class BearerAuthConfig(BaseModel):
    type: Literal["bearer"] = "bearer"
    token_env: str

    def resolve_token(self) -> str:
        value = os.environ.get(self.token_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.token_env}' is not set (required for bearer auth)."
            )
        return value


class OAuth2AuthConfig(BaseModel):
    type: Literal["oauth2"] = "oauth2"
    file: str | None = None
    token_url: str | None = None
    client_id: str | None = None
    client_secret_env: str | None = None
    scope: str | None = None

    def resolve_credentials(self) -> tuple[str, str, str, str | None]:
        if self.file:
            path = Path(self.file)
            if not path.is_file():
                raise ValueError(f"Auth file not found: '{self.file}'")
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                raise ValueError(f"Failed to read auth file '{self.file}': {exc}") from exc

            token_url = data.get("token_url") or data.get("url") or self.token_url
            client_id = data.get("client_id") or self.client_id
            client_secret = data.get("client_secret") or data.get("password")
            scope = data.get("scope") or self.scope

            if not token_url:
                raise ValueError(f"Auth file '{self.file}' is missing 'url' or 'token_url'.")
            if not client_id:
                raise ValueError(f"Auth file '{self.file}' is missing 'client_id'.")
            if not client_secret:
                raise ValueError(
                    f"Auth file '{self.file}' is missing 'password' or 'client_secret'."
                )
            return str(token_url), str(client_id), str(client_secret), scope

        if not self.token_url:
            raise ValueError("OAuth2 auth requires 'token_url' or 'file'.")
        if not self.client_id:
            raise ValueError("OAuth2 auth requires 'client_id' or 'file'.")
        if not self.client_secret_env:
            raise ValueError("OAuth2 auth requires 'client_secret_env' or 'file'.")

        secret = os.environ.get(self.client_secret_env)
        if not secret:
            raise ValueError(
                f"Environment variable '{self.client_secret_env}' is not set "
                f"(required for oauth2 auth)."
            )
        return self.token_url, self.client_id, secret, self.scope


SoapAuthConfig = BasicAuthConfig | BearerAuthConfig | OAuth2AuthConfig | NoAuthConfig
RestAuthConfig = BasicAuthConfig | BearerAuthConfig | NoAuthConfig
AuthConfig = SoapAuthConfig


def _resolve_file_from_env(env_name: str, purpose: str) -> str:
    value = os.environ.get(env_name)
    if not value:
        raise ValueError(f"Environment variable '{env_name}' is not set (required for {purpose}).")
    if not Path(value).is_file():
        raise ValueError(
            f"File named by environment variable '{env_name}' does not exist "
            f"(required for {purpose})."
        )
    return value


class SoapTlsSettings(BaseModel):
    """Mutual TLS files, all referenced through environment variables."""

    model_config = {"extra": "forbid"}

    client_cert_env: str = Field(min_length=1)
    client_key_env: str = Field(min_length=1)
    ca_bundle_env: str | None = None

    def resolve(self) -> tuple[tuple[str, str], bool | str]:
        cert = _resolve_file_from_env(self.client_cert_env, "the SOAP client certificate")
        key = _resolve_file_from_env(self.client_key_env, "the SOAP client private key")
        verify: bool | str = True
        if self.ca_bundle_env:
            verify = _resolve_file_from_env(self.ca_bundle_env, "the SOAP server CA bundle")
        return (cert, key), verify


class SoapUsernameTokenSettings(BaseModel):
    model_config = {"extra": "forbid"}

    username: str = Field(min_length=1)
    password_env: str = Field(min_length=1)
    digest: bool = False

    def resolve_password(self) -> str:
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set "
                "(required for the SOAP WS-Security UsernameToken)."
            )
        return value


class SoapSignatureSettings(BaseModel):
    """WS-Security XML Signature files referenced through environment variables."""

    model_config = {"extra": "forbid"}

    key_env: str = Field(min_length=1)
    cert_env: str = Field(min_length=1)
    key_password_env: str | None = None
    verify_response_signature: bool = True
    response_cert_env: str | None = None
    timestamp_ttl_seconds: int = Field(default=300, gt=0)
    require_response_timestamp: bool = False
    response_timestamp_clock_skew_seconds: int = Field(default=60, ge=0)

    @model_validator(mode="after")
    def require_response_certificate(self) -> SoapSignatureSettings:
        if self.verify_response_signature and not self.response_cert_env:
            raise ValueError(
                "SOAP WS-Security response signature verification requires 'response_cert_env'."
            )
        if self.require_response_timestamp and not self.verify_response_signature:
            raise ValueError(
                "SOAP WS-Security cannot require a response Timestamp when "
                "response signature verification is disabled."
            )
        return self

    def resolve(self) -> tuple[str, str, str | None, str | None]:
        key = _resolve_file_from_env(self.key_env, "the SOAP WS-Security signing key")
        cert = _resolve_file_from_env(self.cert_env, "the SOAP WS-Security signing certificate")
        password: str | None = None
        if self.key_password_env:
            password = os.environ.get(self.key_password_env)
            if password is None:
                raise ValueError(
                    f"Environment variable '{self.key_password_env}' is not set "
                    "(required for the SOAP WS-Security signing key password)."
                )
        response_cert: str | None = None
        if self.response_cert_env:
            response_cert = _resolve_file_from_env(
                self.response_cert_env,
                "the SOAP WS-Security service response certificate",
            )
        return key, cert, password, response_cert


class SoapWsseSettings(BaseModel):
    model_config = {"extra": "forbid"}

    username_token: SoapUsernameTokenSettings | None = None
    signature: SoapSignatureSettings | None = None


class SoapAdapterSettings(BaseModel):
    wsdl_url: str
    # Optional endpoint override for SOAP calls. Useful when the WSDL was
    # generated against another host, such as a shared login server.
    service_address: str | None = None
    auth: SoapAuthConfig = Field(default_factory=NoAuthConfig)
    tls: SoapTlsSettings | None = None
    wsse: SoapWsseSettings = Field(default_factory=SoapWsseSettings)
    include_operations: list[str] | None = None
    exclude_operations: list[str] = Field(default_factory=list)
    # Safety default: SOAP operations that look like writes (Create/Update/
    # Delete/Cancel/...) require this flag before they're exposed at all.
    allow_write_operations: bool = False
    timeout_seconds: float = 15.0

    @field_validator("service_address")
    @classmethod
    def validate_service_address(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ch.isspace() for ch in value)):
            raise ValueError("service_address must be a non-empty URL without whitespace")
        return value


class DbTableSettings(BaseModel):
    """One allowlisted table. Columns are introspected from the live DB schema
    at startup -- not hand-maintained here -- so tools can't drift from the
    database the way the SOAP adapter's tools can't drift from the WSDL."""

    name: str
    db_schema: str | None = Field(default=None, alias="schema")
    # Operations exposed for this table. "insert" additionally requires the
    # adapter-level allow_write_operations: true (defense in depth on top of
    # this already-explicit allowlist).
    operations: list[Literal["select", "insert"]] = Field(default_factory=lambda: ["select"])
    # Column allowlist. None = all introspected columns are exposed.
    columns: list[str] | None = None
    # Subset of `columns` usable as equality filters on select_<table>.
    filterable_columns: list[str] = Field(default_factory=list)
    max_rows: int = 200

    model_config = {"populate_by_name": True}


class DbQueryParamSettings(BaseModel):
    name: str
    type: Literal["string", "integer", "number", "boolean"] = "string"
    required: bool = True


class DbQuerySettings(BaseModel):
    """A named, parameterized query. `sql` is written by whoever owns the
    config file, with `:param_name` placeholders -- never by the LLM, which
    only ever supplies the placeholder values declared in `params`."""

    name: str
    sql: str
    description: str = ""
    params: list[DbQueryParamSettings] = Field(default_factory=list)
    # Write queries (INSERT/UPDATE/DELETE) also require allow_write_operations.
    write: bool = False
    max_rows: int = 200


class DbProcedureSettings(BaseModel):
    """One allowlisted stored procedure or function, exposed as a
    `proc_<name>` tool. Only the name lives here: parameters, their
    IN/OUT/INOUT modes and procedure-vs-function are read from the live
    catalog at startup, the same way table columns are. The LLM only ever
    supplies values for the IN/INOUT parameters -- it never names a
    procedure."""

    # The routine's name exactly as the catalog has it. Also the tool-name
    # suffix, hence the plain-identifier rule (it's still quoted in the SQL).
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    db_schema: str | None = Field(default=None, alias="schema")
    description: str = ""
    # We can't tell from the catalog what a procedure does, so every one
    # counts as a write (hidden unless allow_write_operations: true) unless
    # it's marked read_only here -- and a read_only call runs in a read-only
    # transaction, so Postgres and Oracle refuse any table write it attempts
    # anyway (SQL Server, which has no such transaction, rolls the call back).
    read_only: bool = False
    max_rows: int = 200  # caps a function's result set

    model_config = {"populate_by_name": True}


class DbAdapterSettings(BaseModel):
    dialect: Literal[
        "postgres",
        "mssql",
        "access",
        "oracle",
        "sqlite",
        "mysql",
        "db2",
        "teradata",
        "firebird",
        "sqlanywhere",
        "openedge",
        "sybase",
        "informix",
    ]
    dsn_env: str
    allow_write_operations: bool = False
    tables: list[DbTableSettings] = Field(default_factory=list)
    queries: list[DbQuerySettings] = Field(default_factory=list)
    procedures: list[DbProcedureSettings] = Field(default_factory=list)
    timeout_seconds: float = 15.0

    @model_validator(mode="after")
    def _check_procedures(self) -> DbAdapterSettings:
        if self.procedures and self.dialect not in ("postgres", "mssql", "oracle"):
            raise ValueError(
                f"procedures: is only supported for dialects 'postgres', 'mssql' and 'oracle' so far, "
                f"not '{self.dialect}'."
            )
        names = [p.name for p in self.procedures]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"procedures: lists {', '.join(duplicates)} more than once.")
        return self

    def resolve_dsn(self) -> str:
        value = os.environ.get(self.dsn_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.dsn_env}' is not set (required for the DB connection string)."
            )
        return value


class CassandraTableSettings(BaseModel):
    """One allowlisted Cassandra/ScyllaDB table."""

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Keyspace override; defaults to the adapter-level keyspace.
    keyspace: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Returned-column allowlist; every introspected column when unset.
    columns: list[str] | None = None
    max_rows: int = 200


class CassandraAdapterSettings(BaseModel):
    hosts: list[str] = Field(min_length=1)
    port: int = 9042
    keyspace: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Username is not a secret and may live here; the password never does.
    username: str | None = None
    password_env: str | None = None
    allow_write_operations: bool = False
    tables: list[CassandraTableSettings] = Field(default_factory=list)
    timeout_seconds: float = 15.0

    @model_validator(mode="after")
    def _check_tables(self) -> CassandraAdapterSettings:
        names = [t.name for t in self.tables]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"tables: lists {', '.join(duplicates)} more than once.")
        if self.password_env is not None and self.username is None:
            raise ValueError("username is required when password_env is set.")
        if self.username is not None and self.password_env is None:
            raise ValueError("password_env is required when username is set.")
        return self

    def resolve_password(self) -> str:
        if self.password_env is None:
            raise ValueError("password_env is not set, so there is no Cassandra password to read.")
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set (required for the Cassandra password)."
            )
        return value


class RestParamSettings(BaseModel):
    """One parameter of a REST endpoint, placed into the path, the query
    string, or a JSON request body at invoke time depending on `location`."""

    name: str
    location: Literal["path", "query", "body"] = "query"
    type: Literal["string", "integer", "number", "boolean"] = "string"
    required: bool = True
    # A closed set of values this param can take, when known (e.g. from an
    # OpenAPI spec's `enum` or a narrow set of observed values) -- enforced
    # by security/validation.py, not just descriptive. Comes from
    # `legacy2mcp discover` + `init --from-contract`; hand-written configs
    # leave it unset.
    enum: list[str] | None = None


class RestEndpointSettings(BaseModel):
    """One allowlisted REST endpoint. Unlike the SOAP/DB adapters there is no
    live schema to introspect a plain HTTP API from, so the shape here is
    whatever `legacy2mcp init` discovered from the source (or whatever you
    write by hand) -- there is nothing else to validate it against."""

    name: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    # e.g. "/orders/{id}" -- path params are matched against params[].location == "path"
    path: str
    description: str = ""
    params: list[RestParamSettings] = Field(default_factory=list)
    # Non-GET endpoints also require allow_write_operations, same posture as
    # the SOAP/DB adapters' write gating.
    write: bool = False
    # The following three are only ever populated by `legacy2mcp discover` +
    # `init --from-contract` (a Postman collection, a local OpenAPI file, a
    # HAR capture) -- how much to trust this finding, what error responses
    # are known, and whether a human should look at it before relying on it.
    # Left unset by the plain scan/OpenAPI-URL path, which has no concept of
    # "confidence" beyond its existing needs_review-per-param flagging.
    confidence: Literal["high", "medium", "low"] | None = None
    error_codes: list[str] = Field(default_factory=list)
    needs_review: bool = False

    @property
    def is_write(self) -> bool:
        # A non-GET method is a write even when `write: true` was left off.
        return self.write or self.method != "GET"


class RestAdapterSettings(BaseModel):
    base_url: str
    auth: RestAuthConfig = Field(default_factory=NoAuthConfig)
    accept: str | None = None
    allow_write_operations: bool = False
    timeout_seconds: float = 15.0
    endpoints: list[RestEndpointSettings] = Field(default_factory=list)

    @field_validator("accept")
    @classmethod
    def validate_accept(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9_.+-]+/[A-Za-z0-9_.+-]+(?:[ \t]*;[ \t]*[A-Za-z0-9_.+-]+=[A-Za-z0-9_.+-]+)*",
            value,
        ):
            raise ValueError(
                "accept must be one media type with optional unquoted parameters and no CR/LF"
            )
        return value


class GraphQLOperationSettings(BaseModel):
    """One allowlisted GraphQL operation. The whole document lives here,
    written by whoever owns the config -- the LLM never sends query text,
    only values for the variables the document declares."""

    # A typo, or a `write:` flag someone expects to matter, is an error
    # rather than silently ignored -- read vs write comes from the document.
    model_config = {"extra": "forbid"}

    # The tool-name suffix, hence the plain-identifier rule.
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    query: str
    # Required when `query` holds more than one operation.
    operation_name: str | None = None
    description: str = ""

    # Filled by GraphQLAdapterSettings from the parsed document, so each
    # document is parsed once, at config validation.
    _parsed: Any = PrivateAttr(default=None)

    @property
    def parsed(self) -> Any:
        return self._parsed


class GraphQLAdapterSettings(BaseModel):
    # e.g. `allow_write_operation: true` (missing "s") must fail loudly.
    model_config = {"extra": "forbid"}

    url: str
    auth: RestAuthConfig = Field(default_factory=NoAuthConfig)
    # Mutations are writes: none is exposed unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0)
    # Custom scalars a variable may use, mapped to the JSON type the server
    # accepts them as (e.g. DateTime: string). Any other non-built-in type
    # is a config error rather than an unchecked object.
    scalars: dict[str, Literal["string", "integer", "number", "boolean"]] = Field(
        default_factory=dict
    )
    operations: list[GraphQLOperationSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _parse_operations(self) -> GraphQLAdapterSettings:
        from legacy2mcp.schema.graphql_to_jsonschema import GraphQLDocumentError, parse_operation

        names = [op.name for op in self.operations]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"operations: lists {', '.join(duplicates)} more than once.")
        for op in self.operations:
            try:
                op._parsed = parse_operation(op.query, op.operation_name, dict(self.scalars))
            except GraphQLDocumentError as exc:
                raise ValueError(f"operation '{op.name}': {exc}") from exc
        return self


class SearchIndexSettings(BaseModel):
    """One explicitly allowlisted search index."""

    model_config = {"extra": "forbid"}

    name: str
    description: str = ""
    search_fields: list[str] = Field(min_length=1)
    filter_fields: list[str] = Field(default_factory=list)
    return_fields: list[str] | None = None
    max_size: int = Field(default=50, ge=1, le=1000)

    @field_validator("name")
    @classmethod
    def _valid_index_name(cls, name: str) -> str:
        # Elasticsearch/OpenSearch index names are lowercase, at most 255
        # UTF-8 bytes, and exclude these characters and leading markers.
        try:
            name_bytes = name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("index name must be valid UTF-8") from exc
        if (
            not name
            or len(name_bytes) > 255
            or name in {".", ".."}
            or name[0] in "_+-"
            or name != name.lower()
            or any(char in name for char in '\\/*?"<>| ,#:')
            or any(unicodedata.category(char) == "Cc" for char in name)
        ):
            raise ValueError("index name violates Elasticsearch/OpenSearch naming rules")
        return name

    @field_validator("search_fields", "filter_fields", "return_fields")
    @classmethod
    def _unique_fields(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return values
        if any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", value)
            or any(not part for part in value.split("."))
            for value in values
        ):
            raise ValueError("field names must be simple mapping paths")
        if len(values) != len(set(values)):
            raise ValueError("field names must be unique")
        return values

    @model_validator(mode="after")
    def _default_return_fields(self) -> SearchIndexSettings:
        if self.return_fields is None:
            self.return_fields = list(dict.fromkeys(self.search_fields + self.filter_fields))
        return self


class ElasticsearchAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    backend: Literal["elasticsearch", "opensearch"]
    hosts: list[str] = Field(min_length=1)
    username_env: str | None = Field(default=None, min_length=1)
    password_env: str | None = Field(default=None, min_length=1)
    api_key_env: str | None = Field(default=None, min_length=1)
    timeout_seconds: float = Field(default=15.0, gt=0)
    indices: list[SearchIndexSettings] = Field(min_length=1)

    @field_validator("timeout_seconds")
    @classmethod
    def _finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("timeout_seconds must be finite")
        return value

    @field_validator("username_env", "password_env", "api_key_env")
    @classmethod
    def _valid_environment_variable_name(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError(
                "credential environment variable names must start with a letter or '_' "
                "and contain only letters, digits, and '_'"
            )
        return value

    @field_validator("hosts")
    @classmethod
    def _valid_hosts(cls, hosts: list[str]) -> list[str]:
        from urllib.parse import urlparse

        normalized: set[tuple[str, str, int | None, str]] = set()
        for host in hosts:
            try:
                parsed = urlparse(host)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError as exc:
                raise ValueError("hosts must be valid HTTP(S) URLs") from exc
            if (
                not host
                or any(char.isspace() for char in host)
                or parsed.scheme not in {"http", "https"}
                or not hostname
                or (port is not None and port == 0)
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or "?" in host
                or "#" in host
            ):
                raise ValueError("hosts must be HTTP(S) URLs without embedded credentials")
            try:
                if ":" in hostname:
                    ipaddress.ip_address(hostname)
                elif any(not label for label in hostname.rstrip(".").split(".")):
                    raise ValueError("empty hostname label")
                else:
                    ascii_hostname = hostname.encode("idna").decode("ascii")
                    if any(
                        not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                        for label in ascii_hostname.rstrip(".").split(".")
                    ):
                        raise ValueError("invalid hostname label")
            except (UnicodeError, ValueError) as exc:
                raise ValueError("hosts must contain a valid hostname or IP address") from exc
            effective_port = port or (443 if parsed.scheme.lower() == "https" else 80)
            key = (parsed.scheme.lower(), hostname.lower(), effective_port, parsed.path.rstrip("/"))
            if key in normalized:
                raise ValueError("hosts must not contain duplicates")
            normalized.add(key)
        return hosts

    @model_validator(mode="after")
    def _auth_and_indices(self) -> ElasticsearchAdapterSettings:
        if (self.username_env is None) != (self.password_env is None):
            raise ValueError("username_env and password_env must be configured together")
        if self.api_key_env and self.username_env:
            raise ValueError("configure either api_key_env or username_env/password_env")
        if self.api_key_env or self.username_env:
            from urllib.parse import urlparse

            for host in self.hosts:
                parsed = urlparse(host)
                if parsed.scheme.lower() == "http" and parsed.hostname not in {
                    "localhost",
                    "127.0.0.1",
                    "::1",
                }:
                    raise ValueError("credentials cannot be sent to a remote HTTP host; use HTTPS")
        reserved = {"query", "size"}
        for index in self.indices:
            if reserved.intersection(index.filter_fields):
                raise ValueError(
                    "filter_fields must not use reserved tool argument names: query, size"
                )
        names = [item.name for item in self.indices]
        if len(names) != len(set(names)):
            raise ValueError("indices must not contain duplicate names")
        return self


class QueueFieldSettings(BaseModel):
    """One field of a queue's JSON message body. Same shape as a field in a
    `discover --queue-config` file, so its `queues:` list can be pasted in."""

    name: str
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


class QueueSettings(BaseModel):
    """One allowlisted queue. The LLM never names a queue: each entry becomes
    fixed `peek_<queue>` / `publish_<queue>` tools bound to this name."""

    name: str = Field(min_length=1)
    # read -> a peek tool, write -> a publish tool, both -> both.
    direction: Literal["read", "write", "both"] = "both"
    description: str = ""
    # Upper bound for one peek call; the tool's own max_messages can only lower it.
    max_messages: int = Field(default=10, ge=1, le=1000)
    # Peek requeues what it reads: RabbitMQ sets `redelivered`, and on a quorum
    # queue each peek counts toward its `delivery-limit`. False drops the peek
    # tool for this queue even when its direction is read or both.
    peek: bool = True
    # Amazon SQS only: this queue's URL, an explicit allowlist entry. Never
    # list queues through the API, and never put credentials in the URL.
    url: str | None = None
    # Amazon SQS only: ReceiveMessage still counts toward the queue's redrive
    # maxReceiveCount, so a peek can move messages to its dead-letter queue.
    # False leaves peeks refused on a queue that has a redrive policy.
    allow_redrive_peek: bool = False
    fields: list[QueueFieldSettings] = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _valid_queue_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            parts.scheme not in {"https", "http"}
            or (parts.scheme == "http" and not loopback)
            or not parts.hostname
            or any(ch.isspace() for ch in value)
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "must be an https:// queue URL (or http:// only for localhost) without "
                "credentials, query or fragment"
            )
        return value


def queue_tool_suffix(queue_name: str) -> str:
    """`order-events` -> `order_events`: the part of a tool name a queue adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", queue_name)


class QueueAdapterSettings(BaseModel):
    # `rabbitmq` speaks AMQP through pika; `ibmmq` speaks MQI through pymqi;
    # `kafka` speaks the Kafka protocol through confluent-kafka, with each
    # queue `name` being a topic; `sqs` speaks Amazon SQS through boto3, with
    # each queue `name` carrying its own allowlisted `url`. Each broker reads
    # its own connection keys (below); mixing them is a config error rather
    # than a silently ignored key.
    broker: Literal["rabbitmq", "ibmmq", "kafka", "sqs"] = "rabbitmq"
    # RabbitMQ: names the environment variable holding the broker URL
    # (amqp(s)://user:pass@host/vhost). Kafka: names the environment variable
    # holding the bootstrap servers (host:9092[,host2:9092]). Never the value
    # itself.
    url_env: str | None = None
    # Amazon SQS: region (when unset, the AWS chain / AWS_REGION decides) and
    # optional env var names for explicit credentials. When the credential env
    # names are unset, the standard AWS chain (profile, instance/task role,
    # environment) is used.
    region: str | None = None
    access_key_id_env: str | None = None
    secret_access_key_env: str | None = None
    session_token_env: str | None = None
    # IBM MQ: the queue manager, server-connection channel and listener to
    # connect to. `host` plus `port` becomes the MQI connection name,
    # "host(port)".
    queue_manager: str | None = None
    channel: str | None = None
    host: str | None = None
    port: int = Field(default=1414, ge=1, le=65535)
    # IBM MQ or Kafka SASL credentials: environment variable names, never
    # values. On IBM MQ both are optional -- an MQ client with no user connects
    # unauthenticated, which a channel set to MQCSP or TLS-only authentication
    # still accepts. On Kafka both are required with a SASL_* security_protocol
    # and refused without one.
    user_env: str | None = None
    password_env: str | None = None
    # IBM MQ TLS: the channel's SSLCIPH, and the environment variable naming
    # the client key repository (a directory holding the key database and its
    # stash file). Without a cipher spec the connection is plain TCP.
    ssl_cipher_spec: str | None = None
    ssl_key_repository_env: str | None = None
    # Kafka: how the client talks to the brokers (unset means PLAINTEXT), and
    # with SASL_PLAINTEXT / SASL_SSL the SASL mechanism to log in with.
    security_protocol: Literal["PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"] | None = None
    sasl_mechanism: Literal["PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"] | None = None
    # Publishing (or putting) is a write: no write tool exists unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=5.0, gt=0)
    # Largest body a write may send; a read body beyond it is cut short.
    max_body_bytes: int = Field(default=65536, ge=1)
    queues: list[QueueSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _broker_settings(self) -> QueueAdapterSettings:
        def stray(keys: tuple[str, ...]) -> list[str]:
            return [name for name in keys if getattr(self, name) not in (None, "")]

        if self.broker in ("rabbitmq", "kafka"):
            if not self.url_env:
                raise ValueError(f"url_env is required for broker '{self.broker}'")
            if found := stray(_IBMMQ_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'ibmmq'")
        if self.broker == "rabbitmq":
            if found := stray(_CREDENTIAL_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'ibmmq' or 'kafka'")
        if self.broker in ("rabbitmq", "ibmmq"):
            if found := stray(_KAFKA_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'kafka'")
        if self.broker == "ibmmq":
            missing = [name for name in ("queue_manager", "channel", "host") if not getattr(self, name)]
            if missing:
                plural = "are" if len(missing) > 1 else "is"
                raise ValueError(f"{', '.join(missing)} {plural} required for broker 'ibmmq'")
            if self.url_env:
                raise ValueError("url_env only applies to broker 'rabbitmq' or 'kafka'")
        if self.broker == "kafka":
            self._kafka_sasl_settings()
        if self.broker == "sqs":
            if self.url_env:
                raise ValueError("url_env only applies to broker 'rabbitmq' or 'kafka'")
            if found := stray((*_IBMMQ_KEYS, *_KAFKA_KEYS, *_CREDENTIAL_KEYS)):
                raise ValueError(f"{', '.join(found)} does not apply to broker 'sqs'")
            if bool(self.access_key_id_env) != bool(self.secret_access_key_env):
                raise ValueError(
                    "access_key_id_env and secret_access_key_env must be set together"
                )
            if self.session_token_env and not self.access_key_id_env:
                raise ValueError(
                    "session_token_env needs access_key_id_env and secret_access_key_env"
                )
            for queue in self.queues:
                if not queue.url:
                    raise ValueError(
                        f"queue '{queue.name}': url is required for broker 'sqs'"
                    )
                if queue.max_messages > 10:
                    raise ValueError(
                        f"queue '{queue.name}': max_messages cannot exceed 10 for SQS "
                        "(ReceiveMessage returns at most 10 messages)"
                    )
        else:
            if found := stray(_SQS_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'sqs'")
            for queue in self.queues:
                if queue.url:
                    raise ValueError(
                        f"queue '{queue.name}': url only applies to broker 'sqs'"
                    )
                if queue.allow_redrive_peek:
                    raise ValueError(
                        f"queue '{queue.name}': allow_redrive_peek only applies to broker 'sqs'"
                    )
        return self

    def _kafka_sasl_settings(self) -> None:
        protocol = self.kafka_security_protocol()
        if protocol.startswith("SASL_"):
            missing = [
                name for name in ("sasl_mechanism", *_CREDENTIAL_KEYS) if not getattr(self, name)
            ]
            if missing:
                plural = "are" if len(missing) > 1 else "is"
                raise ValueError(
                    f"{', '.join(missing)} {plural} required when security_protocol is {protocol}"
                )
        else:
            found = [
                name
                for name in ("sasl_mechanism", *_CREDENTIAL_KEYS)
                if getattr(self, name) not in (None, "")
            ]
            if found:
                raise ValueError(
                    f"{', '.join(found)} only applies when security_protocol is "
                    "SASL_PLAINTEXT or SASL_SSL"
                )

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> QueueAdapterSettings:
        seen: dict[str, str] = {}
        for queue in self.queues:
            suffix = queue_tool_suffix(queue.name)
            if suffix in seen:
                raise ValueError(
                    f"queues: '{seen[suffix]}' and '{queue.name}' would get the same tool name "
                    f"('{suffix}')."
                )
            seen[suffix] = queue.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env) if self.url_env else None
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the broker URL)."
            )
        return value

    def kafka_security_protocol(self) -> str:
        return self.security_protocol or "PLAINTEXT"

    def resolve_kafka_bootstrap(self) -> str:
        """The bootstrap servers from the environment variable named in
        `url_env`. The value is never echoed in an error."""
        value = os.environ.get(self.url_env) if self.url_env else None
        if not value or not value.strip():
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the Kafka "
                "bootstrap servers)."
            )
        return value.strip()

    def resolve_kafka_credentials(self) -> tuple[str, str] | None:
        """The SASL user and password from the environment variables named in
        config, or None when the security protocol has no SASL."""
        if not self.kafka_security_protocol().startswith("SASL_"):
            return None
        user = self._env_value(self.user_env, "the Kafka SASL user")
        password = self._env_value(self.password_env, "the Kafka SASL password")
        return user or "", password or ""

    def resolve_sqs_credentials(self) -> tuple[str | None, str | None, str | None]:
        """The SQS access key id, secret access key and optional session token
        from the environment variables named in config, or (None, None, None)
        when no explicit credentials are configured (the standard AWS chain
        then decides)."""
        access_key = self._env_value(self.access_key_id_env, "the SQS access key id")
        secret_key = self._env_value(self.secret_access_key_env, "the SQS secret access key")
        session_token = self._env_value(self.session_token_env, "the SQS session token")
        return access_key, secret_key, session_token

    def ibmmq_conn_info(self) -> str:
        """The MQI connection name, `host(port)`, built from config only."""
        return f"{self.host}({self.port})"

    def resolve_ibmmq_credentials(self) -> tuple[str | None, str | None]:
        """The MQ user and password from the environment variables named in
        config. Returns (None, None) when neither is configured."""
        user = self._env_value(self.user_env, "the MQ user")
        password = self._env_value(self.password_env, "the MQ password")
        if user and password is None:
            # pymqi refuses a user without a password string.
            password = ""
        return user, password

    @staticmethod
    def _env_value(name: str | None, what: str) -> str | None:
        if not name:
            return None
        value = os.environ.get(name)
        if value is None:
            raise ValueError(f"Environment variable '{name}' is not set (required for {what}).")
        return value


# The IBM MQ connection keys: a `broker: rabbitmq` or `kafka` config may not
# set them.
_IBMMQ_KEYS = (
    "queue_manager",
    "channel",
    "host",
    "ssl_cipher_spec",
    "ssl_key_repository_env",
)
# Credential env var names, read by IBM MQ and by Kafka SASL, not by RabbitMQ
# (its URL carries the credentials).
_CREDENTIAL_KEYS = ("user_env", "password_env")
# The Kafka-only keys.
_KAFKA_KEYS = ("security_protocol", "sasl_mechanism")
# The SQS-only keys.
_SQS_KEYS = (
    "region",
    "access_key_id_env",
    "secret_access_key_env",
    "session_token_env",
)


class JmsFieldSettings(BaseModel):
    """One field of a JMS destination's JSON message body."""

    name: str = Field(min_length=1)
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


class JmsDestinationSettings(BaseModel):
    """One allowlisted JMS destination. The LLM never names a destination:
    each entry becomes a fixed `browse_<name>` or `send_<name>` tool."""

    name: str = Field(min_length=1)
    kind: Literal["queue", "topic"] = "queue"
    direction: Literal["read", "write", "both"] = "both"
    description: str = ""
    # Upper bound for one browse call; the tool's max_messages can only lower it.
    max_messages: int = Field(default=10, ge=1, le=1000)
    # Browsing a queue hands back unacknowledged messages, which a broker can
    # mark redelivered. False drops the browse tool for this destination.
    browse: bool = True
    fields: list[JmsFieldSettings] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if value.startswith("/") or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value
        ):
            raise ValueError(
                "name must not start with '/' or contain whitespace or control characters"
            )
        return value

    @model_validator(mode="after")
    def _topics_are_send_only(self) -> JmsDestinationSettings:
        if self.kind == "topic" and self.direction in ("read", "both"):
            raise ValueError(
                "topic destinations support only direction: write; "
                "browsing a topic is not offered"
            )
        return self


class JmsAdapterSettings(BaseModel):
    # Names the environment variable holding the STOMP URL
    # (stomp(s)://user:pass@host:port) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # Sending is a write: no send tool exists unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=5.0, gt=0)
    # Largest body a send may publish; a longer browsed body is cut short.
    max_body_bytes: int = Field(default=65536, ge=1)
    destinations: list[JmsDestinationSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> JmsAdapterSettings:
        seen: dict[str, str] = {}
        for destination in self.destinations:
            suffix = queue_tool_suffix(destination.name)
            if suffix in seen:
                raise ValueError(
                    f"destinations: '{seen[suffix]}' and '{destination.name}' would get "
                    f"the same tool name ('{suffix}')."
                )
            seen[suffix] = destination.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the JMS URL)."
            )
        return value


class MqttFieldSettings(BaseModel):
    """One field of the JSON payload a `publish_<topic>` tool sends."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


def _mqtt_topic_problem(topic: str) -> str | None:
    """Why `topic` isn't a well-formed MQTT topic filter, or None. `+` must
    fill a whole level and `#` must be the whole last level."""
    if "\x00" in topic:
        return "must not contain a NUL character"
    levels = topic.split("/")
    for i, level in enumerate(levels):
        if "#" in level and (level != "#" or i != len(levels) - 1):
            return "'#' must be a whole level and the last one"
        if "+" in level and level != "+":
            return "'+' must be a whole level"
    return None


class MqttTopicSettings(BaseModel):
    """One allowlisted MQTT topic. The LLM never names a topic: each entry
    becomes fixed `latest_<name>` / `publish_<name>` tools bound to it."""

    model_config = {"extra": "forbid"}

    # The tool-name suffix (`boiler-temp` -> `latest_boiler_temp`).
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    topic: str = Field(min_length=1)
    # read -> latest tool, write -> publish tool, both -> both. Read by
    # default, so no topic can be published to unless it says so.
    direction: Literal["read", "write", "both"] = "read"
    # A topic with `+` or `#` subscribes to many topics at once, so it must
    # be marked here; it can only be read, never published to.
    wildcard: bool = False
    description: str = ""
    # QoS 2 isn't offered: its extra handshake buys nothing for one bounded read.
    qos: Literal[0, 1] = 0
    # Most messages one latest call returns; it stops as soon as it has this many.
    max_messages: int = Field(default=1, ge=1, le=100)
    # Publish only: ask the broker to keep the message as the topic's retained value.
    retain: bool = False
    fields: list[MqttFieldSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_topic(self) -> MqttTopicSettings:
        problem = _mqtt_topic_problem(self.topic)
        if problem:
            raise ValueError(f"topic '{self.topic}': {problem}")
        has_wildcard = "+" in self.topic or "#" in self.topic
        if has_wildcard and not self.wildcard:
            raise ValueError(
                f"topic '{self.topic}' has a wildcard; set wildcard: true to subscribe to it on purpose."
            )
        if self.wildcard and not has_wildcard:
            raise ValueError(f"topic '{self.topic}' has no '+' or '#' but wildcard is true.")
        if has_wildcard and self.direction != "read":
            raise ValueError(f"topic '{self.topic}': a wildcard topic can only be read, not published to.")
        return self


class MqttAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # Names the environment variable holding the broker URL
    # (mqtt(s)://user:pass@host:port) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # mqtts:// only. Each names an environment variable holding a file path:
    # a CA bundle to trust instead of the system's, and a client certificate
    # and key for mutual TLS.
    tls_ca_file_env: str | None = None
    tls_client_cert_env: str | None = None
    tls_client_key_env: str | None = None
    # Publishing is a write: no publish tool exists unless this is true.
    allow_write_operations: bool = False
    # Connecting, and waiting for the broker to confirm a subscribe or a QoS 1 publish.
    timeout_seconds: float = Field(default=5.0, gt=0)
    # How long a latest call waits for messages after subscribing. A retained
    # message arrives at once; without one, only what's published meanwhile is seen.
    wait_seconds: float = Field(default=2.0, gt=0, le=60)
    # Largest payload a publish sends; a longer received payload is cut short.
    max_payload_bytes: int = Field(default=65536, ge=1)
    topics: list[MqttTopicSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> MqttAdapterSettings:
        if (self.tls_client_cert_env is None) != (self.tls_client_key_env is None):
            raise ValueError("tls_client_cert_env and tls_client_key_env must be set together.")
        seen: dict[str, str] = {}
        for topic in self.topics:
            suffix = queue_tool_suffix(topic.name)
            if suffix in seen:
                raise ValueError(
                    f"topics: '{seen[suffix]}' and '{topic.name}' would get the same tool name ('{suffix}')."
                )
            seen[suffix] = topic.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the MQTT broker URL)."
            )
        return value

    def resolve_file(self, env_name: str | None) -> str | None:
        """The path held by `env_name`, or None when it isn't configured."""
        if env_name is None:
            return None
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"Environment variable '{env_name}' is not set (required for MQTT TLS).")
        return value


_REDIS_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Generated tools add these arguments themselves, so a placeholder with one of
# these names would be overwritten by the schema and the tool could never build
# its key.
_REDIS_RESERVED_PLACEHOLDERS = frozenset({"limit", "value", "ttl_seconds"})


class RedisKeySettings(BaseModel):
    """One allowlisted Redis key. The LLM never names a key: each entry becomes
    fixed `get_<name>` / `ttl_<name>` tools bound to this pattern, and the
    pattern's `{placeholders}` are the only arguments those tools accept, so a
    call can only reach keys the pattern describes."""

    name: str = Field(min_length=1)
    # e.g. "user:{id}:profile" -- placeholders become string arguments.
    key_pattern: str = Field(min_length=1)
    type: Literal["string", "hash", "list", "set"] = "string"
    description: str = ""
    # Upper bound for one list, set or hash read; the adapter's own max_items can only lower it.
    max_items: int = Field(default=100, ge=1, le=1000)
    # Deleting or overwriting this key is a write, so it needs this flag *and*
    # the adapter's allow_write_operations: true.
    writes: bool = False

    @property
    def placeholders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_REDIS_PLACEHOLDER_RE.findall(self.key_pattern)))

    @model_validator(mode="after")
    def _pattern_is_a_literal_template(self) -> "RedisKeySettings":
        # KEYS/SCAN are banned in this adapter, so a wildcard would silently
        # become part of a literal key name and never match anything.
        if "*" in self.key_pattern or "?" in self.key_pattern:
            raise ValueError(
                f"key_pattern: wildcards are not allowed ('{self.key_pattern}'); "
                "declare placeholders like {id} instead."
            )
        leftover = _REDIS_PLACEHOLDER_RE.sub("", self.key_pattern)
        if "{" in leftover or "}" in leftover:
            raise ValueError(
                f"key_pattern: '{self.key_pattern}' has a malformed placeholder; "
                "placeholders look like {name} with letters, digits and underscores."
            )
        if not self.placeholders and self.key_pattern.endswith(":"):
            raise ValueError(f"key_pattern: '{self.key_pattern}' ends with ':'.")
        reserved = sorted(set(self.placeholders) & _REDIS_RESERVED_PLACEHOLDERS)
        if reserved:
            raise ValueError(
                f"key_pattern: placeholder(s) {', '.join(reserved)} collide with "
                "generated tool arguments; rename them."
            )
        return self


class RedisAdapterSettings(BaseModel):
    # Names the environment variable holding the Redis URL
    # (redis://user:pass@host:port/db) -- never the URL itself.
    url_env: str
    # SET/DEL are writes: no write tool exists unless this is true, and each
    # key also needs writes: true.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=5.0, gt=0)
    # Largest list, set or hash read, whatever a key's own max_items says.
    max_items: int = Field(default=100, ge=1, le=1000)
    # Longest string, hash value, list element or set member returned; anything
    # longer is cut at this many UTF-8 bytes and flagged.
    max_value_bytes: int = Field(default=65536, ge=1)
    keys: list[RedisKeySettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> "RedisAdapterSettings":
        seen: dict[str, str] = {}
        for key in self.keys:
            suffix = redis_tool_suffix(key.name)
            if suffix in seen:
                raise ValueError(
                    f"keys: '{seen[suffix]}' and '{key.name}' would get the same tool name "
                    f"('{suffix}')."
                )
            seen[suffix] = key.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the Redis URL)."
            )
        return value


def redis_tool_suffix(key_name: str) -> str:
    """`user-profile` -> `user_profile`: the part of a tool name a key adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", key_name)


_MONGO_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MONGO_RANGE_TYPES = ("integer", "number", "datetime")


class MongoFieldSettings(BaseModel):
    """One allowlisted top-level document field. Every listed field is
    projected into results; `filter` decides whether the LLM can also
    filter on it (equality: `<name>`, range: `<name>_gte` / `<name>_lte`)."""

    model_config = {"extra": "forbid"}

    name: str
    type: Literal["string", "integer", "number", "boolean", "objectid", "datetime"] = "string"
    filter: Literal["none", "equality", "range"] = "none"
    description: str = ""

    @model_validator(mode="after")
    def _check(self) -> MongoFieldSettings:
        if not _MONGO_FIELD_NAME.match(self.name):
            raise ValueError(
                f"field '{self.name}': use a plain top-level field name (letters, digits, "
                f"underscore; no '$' or '.')."
            )
        if self.filter == "range" and self.type not in _MONGO_RANGE_TYPES:
            raise ValueError(
                f"field '{self.name}': range filters need type {', '.join(_MONGO_RANGE_TYPES)}, "
                f"not '{self.type}'."
            )
        return self

    def param_names(self) -> list[str]:
        if self.filter == "equality":
            return [self.name]
        if self.filter == "range":
            return [f"{self.name}_gte", f"{self.name}_lte"]
        return []


class MongoCollectionSettings(BaseModel):
    """One allowlisted collection, exposed as a fixed `find_<collection>` tool.
    Fields not listed here are never filterable and never returned."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    description: str = ""
    # Upper bound for one find call; the tool's own `limit` can only lower it.
    max_rows: int = Field(default=50, ge=1, le=1000)
    fields: list[MongoFieldSettings] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> MongoCollectionSettings:
        if "$" in self.name or self.name.startswith("system."):
            raise ValueError(f"collection '{self.name}': '$' and system.* collections are not allowed.")
        names = [f.name for f in self.fields]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"collection '{self.name}': fields lists {', '.join(duplicates)} more than once.")
        params = ["limit"] + [p for f in self.fields for p in f.param_names()]
        clashes = sorted({p for p in params if params.count(p) > 1})
        if clashes:
            raise ValueError(
                f"collection '{self.name}': tool parameter(s) {', '.join(clashes)} would be "
                f"defined twice (`limit` is reserved)."
            )
        return self


def mongo_tool_suffix(collection_name: str) -> str:
    """`order.events` -> `order_events`: the part of a tool name a collection adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", collection_name)


class MongoAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # Names the environment variable holding the connection string
    # (mongodb[+srv]://user:pass@host/...) -- never the URI itself.
    dsn_env: str = Field(min_length=1)
    database: str = Field(min_length=1)
    # No write tools exist yet; kept so the safety default is explicit in config.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0)
    collections: list[MongoCollectionSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> MongoAdapterSettings:
        seen: dict[str, str] = {}
        for collection in self.collections:
            suffix = mongo_tool_suffix(collection.name)
            if suffix in seen:
                raise ValueError(
                    f"collections: '{seen[suffix]}' and '{collection.name}' would get the same "
                    f"tool name ('{suffix}')."
                )
            seen[suffix] = collection.name
        return self

    def resolve_dsn(self) -> str:
        value = os.environ.get(self.dsn_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.dsn_env}' is not set (required for the MongoDB "
                f"connection string)."
            )
        return value


class SapConnectionSettings(BaseModel):
    """Environment-variable names for one direct SAP application-server login."""

    model_config = {"extra": "forbid"}

    user_env: str = Field(min_length=1)
    password_env: str = Field(min_length=1)
    client_env: str = Field(min_length=1)
    ashost_env: str = Field(min_length=1)
    sysnr_env: str = Field(min_length=1)
    lang: str = Field(default="EN", min_length=1, max_length=2)

    def resolve(self) -> dict[str, str]:
        env_fields = {
            "user": self.user_env,
            "passwd": self.password_env,
            "client": self.client_env,
            "ashost": self.ashost_env,
            "sysnr": self.sysnr_env,
        }
        resolved: dict[str, str] = {}
        for connection_key, env_name in env_fields.items():
            value = os.environ.get(env_name)
            if not value:
                raise ValueError(
                    f"Environment variable '{env_name}' is not set "
                    f"(required for SAP connection field '{connection_key}')."
                )
            resolved[connection_key] = value
        resolved["lang"] = self.lang.upper()
        return resolved


def sap_tool_suffix(function_name: str) -> str:
    """Map an SAP function name, including namespace slashes, to an MCP-safe suffix."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", function_name)


# Defense in depth for functions that remain dangerous regardless of a
# configured `write` label. The explicit allowlist is still the primary control.
_SAP_BLOCKED_FUNCTIONS = frozenset(
    {
        "/BODS/RFC_READ_TABLE",
        "BAPI_TRANSACTION_COMMIT",
        "BAPI_TRANSACTION_ROLLBACK",
        "BBP_RFC_READ_TABLE",
        "RFC_ABAP_INSTALL_AND_RUN",
        "RFC_GET_TABLE_ENTRIES",
        "RFC_READ_TABLE",
        "SXPG_CALL_SYSTEM",
        "SXPG_COMMAND_EXECUTE",
        "TABLE_ENTRIES_GET_VIA_RFC",
    }
)


class SapFunctionSettings(BaseModel):
    """One explicitly allowlisted RFC-enabled function module or BAPI."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=30)
    description: str = ""
    # Required rather than inferred from the name. The first SAP adapter PR
    # accepts write entries but deliberately exposes none of them.
    write: bool

    @field_validator("name")
    @classmethod
    def _canonical_name(cls, name: str) -> str:
        canonical = name.strip().upper()
        if not canonical:
            raise ValueError("SAP function name must not be empty.")
        return canonical


class SapAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    connection: SapConnectionSettings
    functions: list[SapFunctionSettings] = Field(default_factory=list)
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0)

    @model_validator(mode="after")
    def _safe_distinct_functions(self) -> SapAdapterSettings:
        seen: dict[str, str] = {}
        for function in self.functions:
            if function.name in _SAP_BLOCKED_FUNCTIONS:
                raise ValueError(f"functions: '{function.name}' cannot be exposed as an MCP tool.")
            suffix = sap_tool_suffix(function.name)
            if suffix in seen:
                raise ValueError(
                    f"functions: '{seen[suffix]}' and '{function.name}' would get the same "
                    f"tool name ('{suffix}')."
                )
            seen[suffix] = function.name
        return self


class EdiFolderSettings(BaseModel):
    """One explicitly allowlisted inbound directory holding EDI files."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    format: Literal["auto", "x12", "edifact"] = "auto"
    transaction_sets: list[str] = Field(default_factory=list)
    file_extensions: list[str] = Field(
        default_factory=lambda: [".edi", ".x12", ".edifact", ".txt"]
    )
    description: str = ""
    encoding: str | None = None

    @field_validator("encoding")
    @classmethod
    def _valid_encoding(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("encoding must not be blank.")
        try:
            codecs.lookup(stripped)
        except LookupError as exc:
            raise ValueError(f"unknown text encoding '{stripped}'.") from exc
        return stripped

    @field_validator("name", "path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank.")
        return stripped

    @field_validator("transaction_sets")
    @classmethod
    def _normalize_transaction_sets(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for item in values:
            code = item.strip().upper()
            if not code:
                raise ValueError("transaction_sets entries must not be blank.")
            normalized.append(code)
        return normalized

    @field_validator("file_extensions")
    @classmethod
    def _normalize_extensions(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("file_extensions must include at least one extension.")
        normalized: list[str] = []
        for ext in values:
            cleaned = ext.strip().lower()
            if not cleaned:
                raise ValueError("file_extensions entries must not be blank.")
            if not cleaned.startswith("."):
                cleaned = f".{cleaned}"
            normalized.append(cleaned)
        return normalized


class EdiAdapterSettings(BaseModel):
    """Configuration for the read-only EDI X12 / UN/EDIFACT document adapter."""

    model_config = {"extra": "forbid"}

    folders: list[EdiFolderSettings] = Field(min_length=1)
    max_file_bytes: int = Field(default=1_048_576, gt=0)
    max_list_results: int = Field(default=100, gt=0)
    max_scan_files: int = Field(default=500, gt=0)

    @model_validator(mode="after")
    def _distinct_folders(self) -> EdiAdapterSettings:
        seen: set[str] = set()
        for folder in self.folders:
            if folder.name in seen:
                raise ValueError(f"folders: duplicate folder name '{folder.name}'.")
            seen.add(folder.name)
        return self


# Characters that would change the shape of an HL7 v2 message if they appeared in
# a value spliced into one: the field, component, repetition, escape and
# sub-component separators, every control character (segment terminator, MLLP
# framing bytes and the rest), and lone surrogates, which UTF-8 cannot encode.
_HL7_SEPARATORS = frozenset("|^~\\&")
_HL7_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
# The segments HL7 v2.1 to v2.8 define, except ADD: it continues the segment
# before it, so its field numbers say nothing about what the fields hold.
_HL7_STANDARD_SEGMENTS = frozenset(
    """
    ABS ACC ADJ AFF AIG AIL AIP AIS AL1 APR ARQ ARV AUT BHS BLC BLG BPO BPX BTS BTX BUI
    CDM CDO CER CM0 CM1 CM2 CNS CON CSP CSR CSS CTD CTI DB1 DG1 DMI DON DPS DRG DSC DSP
    ECD ECR EDU EQL EQP EQU ERQ ERR EVN FAC FHS FT1 FTS GOL GP1 GP2 GT1 IAM IAR IIM ILT
    IN1 IN2 IN3 INV IPC IPR ISD ITM IVC IVT LAN LCC LCH LDP LOC LRL MCP MFA MFE MFI MRG
    MSA MSH NCK NDS NK1 NPU NSC NST NTE OBR OBX ODS ODT OM1 OM2 OM3 OM4 OM5 OM6 OM7 OMC
    ORC ORG ORO OVR PAC PCE PCR PD1 PDA PDC PEO PES PID PKG PM1 PMT PR1 PRA PRB PRC PRD
    PRT PSG PSH PSL PSS PTH PV1 PV2 PYE QAK QID QPD QRD QRF QRI RCP RDF RDT REL RF1 RFI
    RGS RMI ROL RQ1 RQD RX1 RXA RXC RXD RXE RXG RXO RXR RXV SAC SCD SCH SCP SDD SFT SGH
    SGT SHP SID SLT SPM SPR STF STZ TCC TCD TQ1 TQ2 TXA UAC UB1 UB2 URD URS VAR VND VTQ
    """.split()
)
_HL7_SITE_SEGMENT = re.compile(r"Z[A-Z0-9]{2}")
_HL7_FIELD_NUMBER = re.compile(r"[1-9][0-9]{0,2}")
# The fields the standard defines as a social security number: the patient's,
# next of kin's, guarantor's and insured's.
HL7_SSN_FIELDS = frozenset({"PID-19", "NK1-37", "GT1-12", "IN2-2"})


def is_hl7_segment_name(name: str) -> bool:
    """Whether ``name`` is a standard segment or a site-defined one (Z..)."""
    return name in _HL7_STANDARD_SEGMENTS or _HL7_SITE_SEGMENT.fullmatch(name) is not None


def hl7_unsafe_character(text: str, *, allow_components: bool = False) -> str | None:
    """The first character of ``text`` that cannot appear inside one HL7 field
    value, or None. ``allow_components`` permits '^' for fixed config values
    such as ``Q22^Find Candidates^HL70471``."""
    for char in text:
        if char == "^" and allow_components:
            continue
        code = ord(char)
        if char in _HL7_SEPARATORS or code < 32 or 127 <= code < 160 or 0xD800 <= code <= 0xDFFF:
            return char
    return None


def _hl7_fixed_value(value: str, label: str, *, allow_components: bool = False) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{label} must not be blank.")
    if hl7_unsafe_character(stripped, allow_components=allow_components) is not None:
        raise ValueError(f"{label} must not contain HL7 separators or control characters.")
    return stripped


class Hl7QueryParamSettings(BaseModel):
    """One value the model may supply to an allowlisted HL7 query. It lands in
    exactly one field of the query segment; the model never sends segment text."""

    model_config = {"extra": "forbid"}

    name: str
    # The 1-based field number in the query segment (QPD for QBP, QRD for QRY).
    field: int = Field(ge=3, le=40)
    description: str = ""
    required: bool = True
    max_length: int = Field(default=64, ge=1, le=512)
    # Optional extra constraint on top of the always-on separator check.
    pattern: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _HL7_NAME.fullmatch(value) or value == "limit":
            raise ValueError(
                "parameter names must start with a letter, use letters, digits and '_', "
                "and cannot be 'limit' (reserved for the row cap)."
            )
        return value

    @field_validator("pattern")
    @classmethod
    def _valid_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
                # The tool's JSON Schema wraps it like this, which a leading (?i) breaks.
                re.compile(f"^(?:{value})$")
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
        return value


class Hl7QuerySettings(BaseModel):
    """One allowlisted HL7 v2 query. Only the query message types QBP and QRY
    exist: there is deliberately no way to name an ADT, ORM or any other
    message type that changes data on the receiving system."""

    model_config = {"extra": "forbid"}

    name: str
    message_type: Literal["QBP", "QRY"]
    # MSH-9.2, e.g. "Q22" for QBP^Q22 or "A19" for QRY^A19.
    trigger_event: str = Field(pattern=r"^[A-Z][A-Z0-9]{2}$")
    # MSH-9.3, e.g. "QBP_Q21". Optional.
    message_structure: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,14}$")
    # QPD-1 (the query name) for QBP; QRD-9 (what subject filter) for QRY.
    query_name: str
    description: str = ""
    # Upper bound on the rows asked for (RCP-2 / QRD-7).
    max_rows: int = Field(default=50, ge=1, le=1000)
    params: list[Hl7QueryParamSettings] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _HL7_NAME.fullmatch(value):
            raise ValueError(
                "query names must start with a letter and use letters, digits and '_'."
            )
        return value

    @field_validator("query_name")
    @classmethod
    def _valid_query_name(cls, value: str) -> str:
        return _hl7_fixed_value(value, "query_name", allow_components=True)

    @model_validator(mode="after")
    def _params_fit_the_query_segment(self) -> "Hl7QuerySettings":
        # QPD-1 is the query name and QPD-2 the query tag; QRD-1..7 are fixed by
        # the adapter and QRD-9 holds the query name.
        first, reserved = (3, set()) if self.message_type == "QBP" else (8, {9})
        names: set[str] = set()
        fields: set[int] = set()
        for param in self.params:
            if param.name in names:
                raise ValueError(f"duplicate parameter name '{param.name}'.")
            names.add(param.name)
            if param.field in fields:
                raise ValueError(f"two parameters use field {param.field}.")
            fields.add(param.field)
            if param.field < first or param.field in reserved:
                segment = "QPD" if self.message_type == "QBP" else "QRD"
                raise ValueError(
                    f"parameter '{param.name}': field {param.field} is not available in "
                    f"{segment} for {self.message_type} (use {first} or higher"
                    f"{', not 9' if reserved else ''})."
                )
        if self.message_type == "QRY" and max(fields) > 12:
            raise ValueError("QRY parameters must use QRD fields 8 to 12.")
        return self


class Hl7AdapterSettings(BaseModel):
    """Configuration for the read-only HL7 v2 (MLLP) adapter."""

    model_config = {"extra": "forbid"}

    host: str
    port: int = Field(ge=1, le=65535)
    # Wrap the connection in TLS, verifying the server certificate and host
    # name. MLLP itself is plaintext.
    tls: bool = False
    # tls: true only. Each names an environment variable holding a file path:
    # a CA bundle to trust instead of the system's, and a client certificate
    # and key for mutual TLS.
    tls_ca_file_env: str | None = None
    tls_client_cert_env: str | None = None
    tls_client_key_env: str | None = None
    # v1 sends only allowlisted query messages, which do not change data. The
    # flag exists so every adapter reads the same, and has no effect today:
    # there is no write tool to turn on.
    allow_write_operations: bool = False
    timeout_seconds: float = Field(default=10.0, gt=0, le=600)
    # Largest MLLP response (and largest message to parse), in bytes. Parsing
    # can take several hundred times that in memory.
    max_response_bytes: int = Field(default=1_048_576, ge=1024)
    # Segments returned per message; the rest are counted and flagged.
    max_segments: int = Field(default=500, ge=1)
    # Offer `parse_message`, which parses text the caller already holds and
    # never touches the network.
    enable_parse_tool: bool = True
    # Field paths ("PID-11") whose value is replaced before a result is returned.
    mask_fields: list[str] = Field(default_factory=list)
    # Mask HL7_SSN_FIELDS too. Separate from `mask_fields`, so that listing
    # another field there cannot unmask these by accident.
    mask_ssn: bool = True
    # Keep argument values out of the audit log. The tool call is still logged
    # (tool, identity, time, outcome) but not the patient identifiers in it.
    redact_audit_arguments: bool = True
    # MSH-3..6, MSH-11 and MSH-12 of the query messages sent.
    sending_application: str = "LEGACY2MCP"
    sending_facility: str = "LEGACY2MCP"
    receiving_application: str = ""
    receiving_facility: str = ""
    processing_id: Literal["P", "T", "D"] = "P"
    hl7_version: str = Field(default="2.5", pattern=r"^2\.[1-8](\.[0-9])?$")
    queries: list[Hl7QuerySettings] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        stripped = value.strip()
        # One colon is a port left in the host; an IPv6 address has at least two.
        if (
            not stripped
            or any(c.isspace() or c in "/@?#[]" for c in stripped)
            or stripped.count(":") == 1
        ):
            raise ValueError("host must be a bare host name or IP address, without the port.")
        return stripped

    @field_validator(
        "sending_application", "sending_facility", "receiving_application", "receiving_facility"
    )
    @classmethod
    def _plain_identity(cls, value: str) -> str:
        # These fields may have components: namespace^universal id^type.
        if hl7_unsafe_character(value, allow_components=True) is not None:
            raise ValueError("must not contain HL7 separators other than '^', or control characters.")
        return value.strip()

    @field_validator("mask_fields")
    @classmethod
    def _valid_mask_fields(cls, value: list[str]) -> list[str]:
        for path in value:
            # A typo that masked nothing would expose the field it meant to hide.
            segment, _, number = path.partition("-")
            if not is_hl7_segment_name(segment) or not _HL7_FIELD_NUMBER.fullmatch(number):
                raise ValueError(f"'{path}' is not a field path such as 'PID-19'.")
        return value

    @model_validator(mode="after")
    def _tls_files_need_tls(self) -> "Hl7AdapterSettings":
        files = (self.tls_ca_file_env, self.tls_client_cert_env, self.tls_client_key_env)
        if not self.tls and any(name is not None for name in files):
            raise ValueError("tls_ca_file_env, tls_client_cert_env and tls_client_key_env need tls: true.")
        if (self.tls_client_cert_env is None) != (self.tls_client_key_env is None):
            raise ValueError("tls_client_cert_env and tls_client_key_env must be set together.")
        return self

    @model_validator(mode="after")
    def _something_to_expose(self) -> "Hl7AdapterSettings":
        seen: set[str] = set()
        for query in self.queries:
            if query.name in seen:
                raise ValueError(f"queries: duplicate query name '{query.name}'.")
            seen.add(query.name)
        if not self.queries and not self.enable_parse_tool:
            raise ValueError("configure at least one query, or leave enable_parse_tool on.")
        return self

    @property
    def masked_fields(self) -> frozenset[str]:
        """Every field path whose value is hidden from results."""
        return frozenset(self.mask_fields) | (HL7_SSN_FIELDS if self.mask_ssn else frozenset())

    def resolve_tls_files(self) -> tuple[str | None, str | None, str | None]:
        """The CA bundle, client certificate and client key paths, each None when not configured."""

        def path(env_name: str | None, purpose: str) -> str | None:
            return None if env_name is None else _resolve_file_from_env(env_name, purpose)

        return (
            path(self.tls_ca_file_env, "the HL7 server CA bundle"),
            path(self.tls_client_cert_env, "the HL7 client certificate"),
            path(self.tls_client_key_env, "the HL7 client private key"),
        )
# Matched with fullmatch, so a trailing newline can't slip past `$`.
_GRPC_SERVICE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_GRPC_METHOD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_GRPC_TARGET = re.compile(r"(?P<host>\[[^\]]*\]|[^:\[\]]+):(?P<port>[0-9]{1,5})")
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_GRPC_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def _valid_grpc_host(host: str) -> bool:
    """A bracketed IPv6 address, an IPv4 address, or a DNS name."""
    if host.startswith("["):
        address = host[1:-1]
        if "%" in address:  # IPv6Address accepts zone IDs (`%eth0`); a target doesn't
            return False
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return False
        return True
    labels = host.split(".")
    if labels[-1].isdigit():  # all-numeric last label: only a real IPv4 address
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return len(host) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)


class GrpcOperationSettings(BaseModel):
    """One explicitly allowlisted unary RPC.

    A method is a read when its name starts with a read verb (`Get`, `List`,
    ...); anything else is a write. `read_only: true` is an operator's
    assertion that an oddly named method is a read, and so bypasses the
    write gate; `write: true` forces a read-named method to be a write."""

    model_config = {"extra": "forbid"}

    # Fully qualified protobuf service name, e.g. `banking.AccountService`.
    service: str
    method: str
    read_only: bool = False
    write: bool = False

    @field_validator("service")
    @classmethod
    def _valid_service(cls, value: str) -> str:
        if not _GRPC_SERVICE_NAME.fullmatch(value):
            raise ValueError(
                f"service {value!r} must be a dot-separated protobuf name such as "
                f"'banking.AccountService'"
            )
        return value

    @field_validator("method")
    @classmethod
    def _valid_method(cls, value: str) -> str:
        if not _GRPC_METHOD_NAME.fullmatch(value):
            raise ValueError(f"method {value!r} must be a protobuf identifier such as 'GetAccount'")
        return value

    @model_validator(mode="after")
    def _one_override(self) -> GrpcOperationSettings:
        if self.read_only and self.write:
            raise ValueError(
                f"{self.service}/{self.method}: read_only and write can't both be true."
            )
        return self


class GrpcAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # host:port, no URL scheme.
    target: str
    # A FileDescriptorSet built with `protoc --descriptor_set_out --include_imports`.
    # load_config resolves a relative path against the config file's folder;
    # a settings object built directly resolves it against the working directory.
    # When absent, the message types come from the server's reflection service.
    descriptor_set: str | None = Field(default=None, min_length=1)
    # Plaintext needs this explicit opt-in; TLS is the default.
    insecure: bool = False
    # Names an environment variable holding a bearer token, sent on every call.
    token_env: str | None = Field(default=None, min_length=1)
    # Names an environment variable holding the path of a PEM CA bundle, used
    # instead of the default roots.
    ca_bundle_env: str | None = Field(default=None, min_length=1)
    # The bounds also refuse inf and NaN.
    timeout_seconds: float = Field(default=15.0, gt=0, le=300)
    max_response_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=_GRPC_MAX_RESPONSE_BYTES)
    allow_write_operations: bool = False
    operations: list[GrpcOperationSettings] = Field(default_factory=list)

    @field_validator("target")
    @classmethod
    def _valid_target(cls, value: str) -> str:
        match = _GRPC_TARGET.fullmatch(value)
        if (
            not match
            or not 1 <= int(match["port"]) <= 65535
            or not _valid_grpc_host(match["host"])
        ):
            raise ValueError(
                f"target {value!r} must be host:port with no URL scheme, e.g. "
                f"'banking.example.com:443'"
            )
        return value

    @field_validator("descriptor_set")
    @classmethod
    def _descriptor_set_has_no_nul(cls, value: str | None) -> str | None:
        # No filesystem accepts one, and pathlib raises ValueError, not OSError.
        if value is not None and "\x00" in value:
            raise ValueError("descriptor_set must not contain a NUL character")
        return value

    @model_validator(mode="after")
    def _no_token_over_plaintext(self) -> GrpcAdapterSettings:
        if self.token_env and self.insecure:
            raise ValueError("token_env can't be used with insecure: true; a token needs TLS.")
        return self

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> GrpcAdapterSettings:
        # Tools are named `<adapter_id>_<method>`, so the service isn't part of it.
        seen: dict[str, str] = {}
        for op in self.operations:
            label = f"{op.service}/{op.method}"
            if op.method in seen:
                raise ValueError(
                    f"operations: '{seen[op.method]}' and '{label}' would get the same "
                    f"tool name ('{op.method}')."
                )
            seen[op.method] = label
        return self

    def resolve_token(self) -> str | None:
        """The bearer token from token_env; None when no token_env is set."""
        if not self.token_env:
            return None
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ValueError(
                f"Environment variable '{self.token_env}' is not set "
                f"(required for the gRPC bearer token)."
            )
        # gRPC refuses such a header value on each call, as a misleading UNAVAILABLE.
        if not (token.isascii() and token.isprintable()):
            raise ValueError(
                f"Environment variable '{self.token_env}' has a character that can't be "
                f"sent in a gRPC bearer token."
            )
        return token

    def resolve_ca_bundle(self) -> bytes | None:
        """The PEM bytes ca_bundle_env points at; None when it isn't set."""
        if not self.ca_bundle_env:
            return None
        label = f"File named by environment variable '{self.ca_bundle_env}'"
        try:
            # The lookup is in here too: is_file() can raise an OSError with the path.
            path = _resolve_file_from_env(self.ca_bundle_env, "the gRPC server CA bundle")
            data = Path(path).read_bytes()
        except OSError:
            raise ValueError(f"{label} could not be read.") from None
        try:
            # gRPC accepts any bytes here and only fails each handshake later.
            # It also fails on a NUL anywhere, which ssl accepts in a comment.
            if b"\x00" in data:
                raise ValueError("NUL byte")
            # cadata must be ASCII, but a comment in a bundle need not be.
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(
                cadata=data.decode("ascii", "backslashreplace")
            )
        except (ssl.SSLError, ValueError):  # ValueError: a NUL or an empty file
            raise ValueError(f"{label} is not a PEM CA bundle.") from None
        return data


class AdapterAuthorizationConfig(BaseModel):
    """`adapters[].authorization`: glob patterns over this adapter's tool
    names, written without the `<adapter_id>_` prefix. They are applied to
    what `discover_tools()` returned, so they only ever narrow it: the
    write gates and operation filters stay the ceiling.

    `roles` maps a caller's role to the patterns that role may use. Once an
    adapter has it, a role it doesn't list (or a caller with no role) gets
    none of this adapter's tools."""

    model_config = {"extra": "forbid"}

    # None = every discovered tool passes this step; [] = none does.
    allowed_tool_patterns: list[str] | None = None
    # Deny wins over allow.
    denied_tool_patterns: list[str] = Field(default_factory=list)
    # None = every caller sees what the two lists above leave; {} = nobody does.
    roles: dict[str, list[str]] | None = None

    @field_validator("allowed_tool_patterns", "denied_tool_patterns")
    @classmethod
    def _non_empty_patterns(cls, patterns: list[str] | None) -> list[str] | None:
        for pattern in patterns or []:
            if not pattern.strip():
                raise ValueError("a tool pattern must not be empty")
        return patterns

    @field_validator("roles")
    @classmethod
    def _valid_role_patterns(
        cls, roles: dict[str, list[str]] | None
    ) -> dict[str, list[str]] | None:
        for name, patterns in (roles or {}).items():
            if not _ROLE_NAME.match(name):
                raise ValueError(f"role name '{name}' may only use letters, digits, '_' and '-'")
            for pattern in patterns:
                if not pattern.strip():
                    raise ValueError(f"a tool pattern for role '{name}' must not be empty")
        return roles


class AdapterConfig(BaseModel):
    id: str
    type: Literal[
        "soap",
        "db",
        "rest",
        "queue",
        "sap_rfc",
        "graphql",
        "elasticsearch",
        "redis",
        "cassandra",
        "jms",


        "edi",
        "mongodb",
        "mqtt",
        "hl7",
        "grpc",
    ]
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    authorization: AdapterAuthorizationConfig | None = None

    def soap_settings(self) -> SoapAdapterSettings:
        if self.type != "soap":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'soap'.")
        return SoapAdapterSettings.model_validate(self.config)

    def db_settings(self) -> DbAdapterSettings:
        if self.type != "db":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'db'.")
        return DbAdapterSettings.model_validate(self.config)

    def cassandra_settings(self) -> CassandraAdapterSettings:
        if self.type != "cassandra":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'cassandra'.")
        return CassandraAdapterSettings.model_validate(self.config)

    def rest_settings(self) -> RestAdapterSettings:
        if self.type != "rest":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'rest'.")
        return RestAdapterSettings.model_validate(self.config)

    def queue_settings(self) -> QueueAdapterSettings:
        if self.type != "queue":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'queue'.")
        return QueueAdapterSettings.model_validate(self.config)

    def graphql_settings(self) -> GraphQLAdapterSettings:
        if self.type != "graphql":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'graphql'.")
        return GraphQLAdapterSettings.model_validate(self.config)

    def elasticsearch_settings(self) -> ElasticsearchAdapterSettings:
        if self.type != "elasticsearch":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'elasticsearch'.")
        return ElasticsearchAdapterSettings.model_validate(self.config)

    def sap_rfc_settings(self) -> SapAdapterSettings:
        if self.type != "sap_rfc":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'sap_rfc'.")
        return SapAdapterSettings.model_validate(self.config)

    def redis_settings(self) -> RedisAdapterSettings:
        if self.type != "redis":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'redis'.")
        return RedisAdapterSettings.model_validate(self.config)

    def jms_settings(self) -> JmsAdapterSettings:
        if self.type != "jms":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'jms'.")
        return JmsAdapterSettings.model_validate(self.config)


    def edi_settings(self) -> EdiAdapterSettings:
        if self.type != "edi":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'edi'.")
        return EdiAdapterSettings.model_validate(self.config)

    def mongodb_settings(self) -> MongoAdapterSettings:
        if self.type != "mongodb":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'mongodb'.")
        return MongoAdapterSettings.model_validate(self.config)

    def mqtt_settings(self) -> MqttAdapterSettings:
        if self.type != "mqtt":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'mqtt'.")
        return MqttAdapterSettings.model_validate(self.config)

    def hl7_settings(self) -> Hl7AdapterSettings:
        if self.type != "hl7":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'hl7'.")
        return Hl7AdapterSettings.model_validate(self.config)
    def grpc_settings(self) -> GrpcAdapterSettings:
        if self.type != "grpc":
            raise ValueError(f"Adapter '{self.id}' is type '{self.type}', not 'grpc'.")
        return GrpcAdapterSettings.model_validate(self.config)


class AuditConfig(BaseModel):
    enabled: bool = True
    path: str = "./legacy2mcp-audit.log"


class SecurityConfig(BaseModel):
    audit: AuditConfig = Field(default_factory=AuditConfig)


class ServerConfig(BaseModel):
    name: str = "legacy2mcp"
    transport: Literal["stdio", "http"] = "stdio"
    # The HTTP transport's address. Localhost by default: listening beyond the
    # local machine is a choice, and needs a token (see
    # Legacy2McpConfig._http_needs_a_token).
    host: str = "127.0.0.1"
    port: int = 8000
    path: str = "/mcp"
    # The environment variable holding the bearer token HTTP callers must send.
    # Only its name is in the config, never the token.
    token_env: str | None = None

    @model_validator(mode="after")
    def _path_is_absolute(self) -> "ServerConfig":
        if not self.path.startswith("/"):
            raise ValueError(f"server.path must start with '/': '{self.path}'")
        return self

    def http_token(self) -> str | None:
        """The bearer token from token_env; None when no token_env is set."""
        if not self.token_env:
            return None
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ConfigError(
                f"Environment variable '{self.token_env}' is not set (server.token_env: the HTTP bearer token)."
            )
        return token


# What the audit log calls a caller that sent server.token_env's token, once
# authorization.roles is set (with no roles it stays "unknown", as before).
# Not a valid role name, so it can't collide with one.
LEGACY_TOKEN_LABEL = "server.token_env"
_ROLE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


class RoleConfig(BaseModel):
    model_config = {"extra": "forbid"}

    # The environment variable holding this role's bearer token.
    token_env: str


class AuthorizationConfig(BaseModel):
    """The top-level `authorization` block: who the caller is. Over stdio the
    role is `stdio_role`; over HTTP it is the role whose token the request
    carried."""

    model_config = {"extra": "forbid"}

    stdio_role: str | None = None
    roles: dict[str, RoleConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _valid_roles(self) -> "AuthorizationConfig":
        for name in self.roles:
            if not _ROLE_NAME.match(name):
                raise ValueError(f"role name '{name}' may only use letters, digits, '_' and '-'")
        if self.stdio_role is not None:
            if not _ROLE_NAME.match(self.stdio_role):
                raise ValueError(
                    f"stdio_role '{self.stdio_role}' may only use letters, digits, '_' and '-'"
                )
            if self.roles and self.stdio_role not in self.roles:
                raise ValueError(
                    f"stdio_role '{self.stdio_role}' is not one of authorization.roles "
                    f"({', '.join(sorted(self.roles))})"
                )
        seen: dict[str, str] = {}
        for name, role in self.roles.items():
            if role.token_env in seen:
                raise ValueError(
                    f"roles '{seen[role.token_env]}' and '{name}' use the same token_env "
                    f"'{role.token_env}'; each role needs its own token"
                )
            seen[role.token_env] = name
        return self


class Legacy2McpConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    authorization: AuthorizationConfig = Field(default_factory=AuthorizationConfig)
    adapters: list[AdapterConfig] = Field(default_factory=list)
    security: SecurityConfig = Field(default_factory=SecurityConfig)

    @model_validator(mode="after")
    def _http_needs_a_token(self) -> "Legacy2McpConfig":
        from legacy2mcp.http_auth import is_loopback

        server = self.server
        has_token = bool(server.token_env or self.authorization.roles)
        if server.transport == "http" and not is_loopback(server.host) and not has_token:
            raise ValueError(
                f"server.host '{server.host}' is reachable from other machines: set server.token_env "
                f"(or authorization.roles) to the environment variable holding a bearer token, "
                f"or use host 127.0.0.1"
            )
        return self

    def http_tokens(self) -> dict[str, str | None]:
        """Every bearer token the HTTP transport accepts, mapped to the label
        the audit log records for its caller: the role name for a role's
        token, and for server.token_env's token LEGACY_TOKEN_LABEL when roles
        are set, else None (an anonymous caller, as before roles existed).
        Empty when no token is configured. Raises ConfigError for an unset
        variable or two entries sharing one token."""
        named: list[tuple[str, str, str | None]] = []
        legacy = self.server.http_token()
        if legacy is not None:
            label = LEGACY_TOKEN_LABEL if self.authorization.roles else None
            named.append(("server.token_env", legacy, label))
        for name, role in self.authorization.roles.items():
            token = os.environ.get(role.token_env, "").strip()
            if not token:
                raise ConfigError(
                    f"Environment variable '{role.token_env}' is not set "
                    f"(authorization.roles.{name}.token_env: that role's HTTP bearer token)."
                )
            named.append((f"authorization.roles.{name}", token, name))

        tokens: dict[str, str | None] = {}
        owner: dict[str, str] = {}
        for where, token, label in named:
            if token in tokens:
                raise ConfigError(
                    f"{owner[token]} and {where} hold the same token; each needs its own"
                )
            tokens[token] = label
            owner[token] = where
        return tokens

    @field_validator("adapters")
    @classmethod
    def _unique_adapter_ids(cls, adapters: list[AdapterConfig]) -> list[AdapterConfig]:
        seen = set()
        for a in adapters:
            if a.id in seen:
                raise ValueError(f"Duplicate adapter id: '{a.id}'")
            seen.add(a.id)
        return adapters


def load_config(path: str) -> Legacy2McpConfig:
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: '{path}'") from exc
    except OSError as exc:
        raise ConfigError(f"could not read config file '{path}': {exc.strerror or exc}") from exc

    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        where = ""
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            where = f" (line {mark.line + 1}, column {mark.column + 1})"
        problem = getattr(exc, "problem", None) or "parse error"
        raise ConfigError(f"config file '{path}' is not valid YAML{where}: {problem}") from exc

    try:
        cfg = Legacy2McpConfig.model_validate(raw)
        config_dir = Path(path).resolve().parent
        for adapter in cfg.adapters:
            if adapter.type == "soap" and isinstance(adapter.config, dict):
                auth_cfg = adapter.config.get("auth")
                if isinstance(auth_cfg, dict) and auth_cfg.get("type") == "oauth2":
                    f_val = auth_cfg.get("file")
                    if f_val and not Path(f_val).is_absolute():
                        auth_cfg["file"] = str((config_dir / f_val).resolve())
            if adapter.type == "grpc":
                d_val = adapter.config.get("descriptor_set")
                # A NUL is left for GrpcAdapterSettings to refuse: resolve()
                # would raise a bare ValueError on it here.
                if (
                    isinstance(d_val, str)
                    and d_val
                    and "\x00" not in d_val
                    and not Path(d_val).is_absolute()
                ):
                    adapter.config["descriptor_set"] = str((config_dir / d_val).resolve())
        return cfg
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or '(top level)'}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigError(f"config file '{path}' is invalid: {problems}") from exc
