from __future__ import annotations

import asyncio
import itertools
import json
import logging
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError as PydanticValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    GrpcAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    load_config,
)

# The grpc extra is optional: without it this module is skipped and the
# rest of the suite still runs on the core install.
pytest.importorskip("grpc")

import grpc  # noqa: E402
from google.protobuf import descriptor_pb2, descriptor_pool  # noqa: E402
from google.protobuf.descriptor_pb2 import FieldDescriptorProto as _FIELD  # noqa: E402

from legacy2mcp.adapters.grpc_adapter import GrpcAdapter, is_read_method  # noqa: E402
from legacy2mcp.capabilities import summarize_capabilities  # noqa: E402
from legacy2mcp.server import Legacy2McpApp  # noqa: E402
from tests.grpc_test_service import (  # noqa: E402
    CA_CERT,
    LEGACY_SERVICE,
    SERVICE,
    AccountServer,
    _field,
    file_descriptor,
    well_known_files,
    write_descriptor_set,
)


def _op(method: str, service: str = SERVICE, **flags: bool) -> dict[str, Any]:
    return {"service": service, "method": method, **flags}


def _config(
    descriptor_set: Path | None, target: str = "127.0.0.1:50051", **overrides: Any
) -> dict[str, Any]:
    """Adapter settings; a descriptor_set of None means server reflection."""
    config: dict[str, Any] = {
        "target": target,
        "insecure": True,
        "timeout_seconds": 5,
        "operations": [_op("GetAccount")],
    }
    if descriptor_set is not None:
        config["descriptor_set"] = str(descriptor_set)
    config.update(overrides)
    return config


def _adapter(descriptor_set: Path | None, **overrides: Any) -> GrpcAdapter:
    return GrpcAdapter(
        "bank", GrpcAdapterSettings.model_validate(_config(descriptor_set, **overrides))
    )


def _invoke(adapter: GrpcAdapter, tool: str, arguments: dict[str, Any] | None = None) -> Any:
    return asyncio.run(adapter.invoke(tool, arguments or {}))


@contextmanager
def _discovered(descriptor_set: Path | None, **overrides: Any) -> Iterator[GrpcAdapter]:
    """An adapter after discover_tools(), closed on exit."""
    with closing(_adapter(descriptor_set, **overrides)) as adapter:
        adapter.discover_tools()
        yield adapter


def _tools(descriptor_set: Path | None, **overrides: Any) -> list[Any]:
    """The tools discover_tools() returns, with the adapter closed again."""
    with closing(_adapter(descriptor_set, **overrides)) as adapter:
        return adapter.discover_tools()


def _load_error(descriptor_set: Path | None, **overrides: Any) -> AdapterError:
    """The error discover_tools() fails with, checked to carry no cause."""
    adapter = _adapter(descriptor_set, **overrides)
    with pytest.raises(AdapterError) as info:
        adapter.discover_tools()
    assert info.value.__cause__ is None
    assert adapter._channel is None
    return info.value


def _call_error(descriptor_set: Path, server: AccountServer, **overrides: Any) -> str:
    with _discovered(descriptor_set, target=server.target, **overrides) as adapter:
        with pytest.raises(AdapterError) as info:
            _invoke(adapter, "bank_GetAccount", {"accountId": "A-1"})
    assert info.value.__cause__ is None and info.value.__suppress_context__
    return str(info.value)


@contextmanager
def _app(
    tmp_path: Path, descriptor_set: Path | None, target: str, **overrides: Any
) -> Iterator[Legacy2McpApp]:
    """The full server, audit-logging to tmp_path, closed on exit."""
    config = _config(descriptor_set, target=target, **overrides)
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="test"),
            adapters=[AdapterConfig(id="bank", type="grpc", config=config)],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )
    try:
        yield app
    finally:
        app.close()


def _call(app: Legacy2McpApp, tool: str, arguments: dict[str, Any]) -> Any:
    """One tool call through the server's dispatch, as an MCP client makes it."""
    [content] = asyncio.run(app._dispatch(tool, arguments))
    return json.loads(content.text)


def _write_config(path: Path, config: dict[str, Any]) -> Path:
    """A config.yaml with one gRPC adapter, `bank`, using this config."""
    adapter = {"id": "bank", "type": "grpc", "config": config}
    path.write_text(yaml.safe_dump({"server": {"name": "test"}, "adapters": [adapter]}))
    return path


def _record_channels(monkeypatch: Any) -> list[Any]:
    """Every plaintext channel opened from now on, in order."""
    opened: list[Any] = []
    real_channel = grpc.insecure_channel

    def channel(target: str, options: Any) -> Any:
        opened.append(real_channel(target, options=options))
        return opened[-1]

    monkeypatch.setattr(grpc, "insecure_channel", channel)
    return opened


def _assert_closed(channel: Any) -> None:
    with pytest.raises(ValueError, match="closed channel"):
        channel.unary_unary(f"/{SERVICE}/GetAccount")(b"", timeout=5)


def _assert_nothing_decoded_was_logged(caplog: Any) -> None:
    for record in caplog.records:
        text = record.getMessage() + (str(record.exc_info[1]) if record.exc_info else "")
        assert "Exception deserializing" not in text
        assert "DecodeError" not in text and "parse" not in text.lower(), text
        assert record.exc_info is None, record.name


@pytest.fixture
def descriptor_set(tmp_path: Path) -> Path:
    return write_descriptor_set(tmp_path / "bank.protoset")


@pytest.fixture
def server() -> Iterator[AccountServer]:
    with AccountServer() as running:
        yield running


# --- settings -------------------------------------------------------------


def _rows(key: str, values: list[Any], match: str | None = None) -> list[Any]:
    """One (overrides, match) param per value of one setting."""
    return [
        pytest.param({key: v}, match, id=f"{key}={v!r}" if key != "operations" else f"{key}-{i}")
        for i, v in enumerate(values)
    ]


_BAD_TARGETS = [
    *"https://bank.example.com:443 dns:///bank:443 bank.example.com bank:0 bank:65536".split(),
    *"[::1:50051 999.1.1.1:443 bank..example.com:443 user@bank:443".split(),
    "",
    "bank.example.com:443\n",  # full-string match
]

_VALID_TARGETS = "bank.example.com:443 localhost:1 127.0.0.1:50051 [::1]:50051".split()

_BAD_OPERATION_NAMES = [
    _op("GetAccount", service="bank/AccountService"),
    _op("GetAccount", service=".bank.AccountService"),
    _op("Get.Account"),
    _op("/GetAccount"),
    _op("GetAccount", unknown=1),
    # full-string match: a trailing newline is not part of a name
    _op("GetAccount", service=SERVICE + "\n"),
    _op("GetAccount\n"),
    _op("GetAccount", service="bank..AccountService"),
    _op("GetAccount", service="bank.AccountService."),
    _op("GetAccount", service="bank.1Account"),
    _op("1GetAccount"),
    _op(""),
    _op("GetAccount", service=""),
]

_SAME_NAME = "same tool name.*GetAccount"

INVALID_SETTINGS = [
    *_rows("timeout_seconds", [float("inf"), float("nan"), 0, -1, 301], "timeout_seconds"),
    *_rows("max_response_bytes", [0, -1, 64 * 1024 * 1024 + 1], "max_response_bytes"),
    *_rows("target", _BAD_TARGETS, "target"),
    *_rows("operations", [[op] for op in _BAD_OPERATION_NAMES]),
    *_rows("retries", [3], "extra"),  # unknown keys
]


@pytest.mark.parametrize(("overrides", "match"), INVALID_SETTINGS)
def test_invalid_settings(descriptor_set, overrides, match):
    with pytest.raises(PydanticValidationError, match=match):
        GrpcAdapterSettings.model_validate({**_config(descriptor_set), **overrides})


@pytest.mark.parametrize(
    ("operations", "match"),
    [
        ([_op("AccountSummary", read_only=True, write=True)], "read_only.*write"),
        ([_op("GetAccount"), _op("GetAccount", service=LEGACY_SERVICE)], _SAME_NAME),
        ([_op("GetAccount"), _op("GetAccount", read_only=True)], _SAME_NAME),
    ],
    ids=["both-overrides", "same-method-two-services", "same-operation-twice"],
)
def test_conflicting_operations_are_an_error(descriptor_set, operations, match):
    with pytest.raises(PydanticValidationError, match=match):
        GrpcAdapterSettings.model_validate(_config(descriptor_set, operations=operations))


@pytest.mark.parametrize(
    ("overrides", "_"), [*_rows("timeout_seconds", [300]), *_rows("target", _VALID_TARGETS)]
)
def test_valid_settings(descriptor_set, overrides, _):
    settings = GrpcAdapterSettings.model_validate(_config(descriptor_set, **overrides))
    assert {key: getattr(settings, key) for key in overrides} == overrides


def test_defaults(descriptor_set):
    raw = _config(descriptor_set)
    del raw["insecure"], raw["timeout_seconds"]
    settings = GrpcAdapterSettings.model_validate(raw)
    assert settings.insecure is False
    assert settings.timeout_seconds == 15
    assert settings.max_response_bytes == 4 * 1024 * 1024
    assert settings.allow_write_operations is False
    [op] = settings.operations
    assert op.read_only is False and op.write is False


def test_adapter_config_accepts_grpc_type(descriptor_set):
    adapter_config = AdapterConfig(id="bank", type="grpc", config=_config(descriptor_set))
    assert adapter_config.grpc_settings().operations[0].method == "GetAccount"


# --- tools ----------------------------------------------------------------


def test_get_rpc_becomes_a_tool(descriptor_set):
    # Nothing listens on the target: discovery comes from the file alone.
    [tool] = _tools(descriptor_set)
    assert tool.name == "bank_GetAccount"
    assert tool.input_schema == {
        "type": "object",
        "properties": {"accountId": {"type": "string"}, "includeClosed": {"type": "boolean"}},
        "additionalProperties": False,
    }
    assert tool.metadata == {
        "adapter_type": "grpc",
        "adapter_id": "bank",
        "grpc_service": SERVICE,
        "grpc_method": "GetAccount",
        "write": False,
        "side_effect": "read",
        "classification_source": "verb",
    }


def test_empty_operations_expose_no_tools(descriptor_set):
    assert _adapter(descriptor_set, operations=[]).discover_tools() == []


# --- exposure and policy --------------------------------------------------


_READ_NAMES = "GetAccount getAccount get_account GET_ACCOUNT Get Get2 ListAccounts list_accounts"
_READ_NAMES += " ReadLedger FetchRates FindCustomer SearchAccounts DescribeAccount describe"
_WRITE_NAMES = "Getaway getaway Listen listen Fetcher Readme Finder Searchlight Describer"
_WRITE_NAMES += " TransferFunds Process AccountSummary Forget _GetAccount"


@pytest.mark.parametrize(
    ("name", "is_read"),
    [*((n, True) for n in _READ_NAMES.split()), *((n, False) for n in [*_WRITE_NAMES.split(), ""])],
)
def test_only_names_starting_with_a_read_verb_are_reads(name, is_read):
    assert is_read_method(name) is is_read


def _discover(descriptor_set: Path, *operations: dict[str, Any], **overrides: Any) -> dict:
    tools = _tools(descriptor_set, operations=list(operations), **overrides)
    return {tool.name: tool.metadata for tool in tools}


# One row per line of the exposure table (listed, unary rows).
@pytest.mark.parametrize(
    ("operation", "write", "source"),
    [
        (_op("GetAndResetBalance", write=True), True, "write_override"),
        (_op("TransferFunds", write=True), True, "write_override"),
        (_op("AccountSummary", read_only=True), False, "read_only_override"),
        (_op("GetAccount", read_only=True), False, "read_only_override"),
        (_op("GetAccount"), False, "verb"),
        (_op("TransferFunds"), True, "verb"),
        (_op("AccountSummary"), True, "verb"),
    ],
)
def test_exposure_table(descriptor_set, operation, write, source):
    tool_name = f"bank_{operation['method']}"
    exposed = _discover(descriptor_set, operation, allow_write_operations=True)
    assert exposed[tool_name]["write"] is write
    assert exposed[tool_name]["side_effect"] == ("write" if write else "read")
    assert exposed[tool_name]["classification_source"] == source

    gated = _discover(descriptor_set, operation)
    assert (tool_name in gated) is not write


def test_unlisted_methods_are_hidden(descriptor_set):
    exposed = _discover(descriptor_set, _op("GetAccount"), allow_write_operations=True)
    assert list(exposed) == ["bank_GetAccount"]


def test_writes_are_skipped_with_an_info_log(descriptor_set, caplog):
    caplog.set_level(logging.INFO, logger="legacy2mcp.grpc")
    exposed = _discover(descriptor_set, _op("GetAccount"), _op("TransferFunds"))
    assert list(exposed) == ["bank_GetAccount"]
    assert any(
        "TransferFunds" in r.getMessage() and "allow_write_operations" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize(("method", "warns"), [("Process", True), ("AccountSummary", False)])
def test_read_only_warns_on_a_write_looking_name(descriptor_set, caplog, method, warns):
    caplog.set_level(logging.WARNING, logger="legacy2mcp.grpc")
    exposed = _discover(descriptor_set, _op(method, read_only=True))
    assert exposed[f"bank_{method}"]["write"] is False
    warnings = [r for r in caplog.records if "read_only" in r.getMessage()]
    if warns:
        [record] = warnings
        assert record.levelno == logging.WARNING
        assert f"{SERVICE}/{method}" in record.getMessage()
    else:
        assert not warnings


# Streaming is refused before the method is classified, so the overrides are
# checked on one kind only.
@pytest.mark.parametrize(
    ("method", "flags"),
    [
        ("GetAccountStream", {}),
        ("UploadAccounts", {}),
        ("SyncAccounts", {}),
        ("GetAccountStream", {"read_only": True}),
        ("GetAccountStream", {"write": True}),
    ],
)
def test_streaming_methods_fail_startup(descriptor_set, method, flags):
    operations = [_op(method, **flags)]
    error = _load_error(descriptor_set, operations=operations, allow_write_operations=True)
    assert f"{SERVICE}/{method} is a streaming RPC" in str(error)


def test_describe_capabilities_shows_side_effect_only(descriptor_set):
    operations = [_op("GetAccount"), _op("TransferFunds")]
    with closing(
        _adapter(descriptor_set, operations=operations, allow_write_operations=True)
    ) as adapter:
        tools = {tool.name: (adapter, tool) for tool in adapter.discover_tools()}
    summary = {op["name"]: op for op in summarize_capabilities(tools)["tools"]}
    assert summary["bank_GetAccount"]["side_effect"] == "read"
    assert summary["bank_TransferFunds"]["side_effect"] == "write"
    assert all("classification_source" not in op for op in summary.values())


def test_exposed_write_is_callable(descriptor_set, server):
    overrides = {"operations": [_op("TransferFunds")], "allow_write_operations": True}
    with _discovered(descriptor_set, target=server.target, **overrides) as adapter:
        result = _invoke(adapter, "bank_TransferFunds", {"accountId": "A-1"})
    assert result["accountId"] == "A-1"
    assert server.calls_by_method == {"TransferFunds": 1}


# Two writes listed but hidden, one by verb and one by override.
_HIDING = [_op("GetAccount"), _op("TransferFunds"), _op("GetAndResetBalance", write=True)]


@pytest.mark.parametrize(
    "tool",
    ["bank_TransferFunds", "bank_GetAndResetBalance", "bank_Process"],
    ids=["write-by-verb", "write-override", "never-listed"],
)
def test_hidden_write_is_rejected_by_invoke(descriptor_set, server, tool):
    with closing(_adapter(descriptor_set, target=server.target, operations=_HIDING)) as adapter:
        assert [t.name for t in adapter.discover_tools()] == ["bank_GetAccount"]
        with pytest.raises(AdapterError, match="Unknown tool"):
            _invoke(adapter, tool, {"accountId": "A-1"})
    assert server.calls == 0


# DeleteEverything would be a hidden write: it must still exist. bank.Account
# exists, but as a message, not a service.
@pytest.mark.parametrize(
    ("operation", "problem"),
    [
        *(
            (_op(m), f"service '{SERVICE}' has no method '{m}'.")
            for m in ["GetNothing", "DeleteEverything"]
        ),
        *(
            (_op("GetAccount", service=s), f"service '{s}' is not in descriptor_set.")
            for s in ["bank.MissingService", "bank.Account", "other.AccountService"]
        ),
    ],
)
def test_missing_service_or_method_fails_startup(descriptor_set, operation, problem):
    assert str(_load_error(descriptor_set, operations=[operation])) == f"Adapter 'bank': {problem}"


def test_unreadable_descriptor_set_is_a_clear_error(tmp_path):
    assert "descriptor_set" in str(_load_error(tmp_path / "missing.protoset"))


# --- descriptor sets --------------------------------------------------------


def _write_set(path: Path, files: list[Any]) -> Path:
    path.write_bytes(descriptor_pb2.FileDescriptorSet(file=files).SerializeToString())
    return path


def _bank_files() -> dict[str, Any]:
    """bank.proto and its imports, by name: empty, timestamp, bank."""
    return {
        "empty": well_known_files()[0],
        "timestamp": well_known_files()[1],
        "bank": file_descriptor(),
    }


@pytest.mark.parametrize("order", list(itertools.permutations(["empty", "timestamp", "bank"])))
def test_files_load_in_any_order(tmp_path, server, order):
    files = _bank_files()
    path = _write_set(tmp_path / "shuffled.protoset", [files[name] for name in order])
    operations = [_op("GetAccount"), _op("GetServerTime")]
    with closing(_adapter(path, target=server.target, operations=operations)) as adapter:
        assert [t.name for t in adapter.discover_tools()] == [
            "bank_GetAccount",
            "bank_GetServerTime",
        ]
        result = _invoke(adapter, "bank_GetServerTime")
    assert result == {"now": "2026-01-01T00:00:00Z"}


def test_a_dependency_chain_loads_in_reverse_order(tmp_path):
    def chain_file(name: str, *deps: str) -> Any:
        proto = descriptor_pb2.FileDescriptorProto(
            name=f"{name}.proto", package=name, syntax="proto3"
        )
        proto.dependency.extend(f"{dep}.proto" for dep in deps)
        proto.message_type.add(name="M")
        return proto

    top = chain_file("top", "mid", "base")
    _field(top.message_type[0], "mid", 1, _FIELD.TYPE_MESSAGE, type_name=".mid.M")
    top.service.add(name="S").method.add(name="GetM", input_type=".top.M", output_type=".base.M")
    path = _write_set(
        tmp_path / "chain.protoset", [top, chain_file("mid", "base"), chain_file("base")]
    )
    adapter = _adapter(path, operations=[{"service": "top.S", "method": "GetM"}])
    assert [t.name for t in adapter.discover_tools()] == ["bank_GetM"]


@pytest.mark.parametrize(
    ("dropped", "missing"),
    [("timestamp", "google/protobuf/timestamp.proto"), ("empty", "google/protobuf/empty.proto")],
)
def test_a_missing_import_is_named(tmp_path, dropped, missing):
    files = _bank_files()
    del files[dropped]
    path = _write_set(tmp_path / "partial.protoset", list(files.values()))
    assert str(_load_error(path)) == (
        f"Adapter 'bank': descriptor_set '{path}' is missing '{missing}', which "
        f"'bank/bank.proto' imports. Rebuild it with protoc --include_imports."
    )


def _bank_set(change: Any = None) -> bytes:
    """The bank set, with `change(bank_file)` applied to bank.proto first."""
    bank = file_descriptor()
    if change is not None:
        change(bank)
    return descriptor_pb2.FileDescriptorSet(file=[*well_known_files(), bank]).SerializeToString()


def _message(bank: Any, name: str) -> Any:
    return next(m for m in bank.message_type if m.name == name)


def test_relative_descriptor_set_resolves_next_to_the_config_file(tmp_path, monkeypatch, server):
    config_dir = tmp_path / "conf"
    (config_dir / "protos").mkdir(parents=True)
    write_descriptor_set(config_dir / "protos" / "bank.protoset")
    config = _config(Path("protos/bank.protoset"), target=server.target)
    config_path = _write_config(config_dir / "config.yaml", config)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    [adapter_config] = load_config(str(config_path)).adapters
    settings = adapter_config.grpc_settings()
    assert settings.descriptor_set == str((config_dir / "protos" / "bank.protoset").resolve())
    with closing(GrpcAdapter(adapter_config.id, settings)) as adapter:
        assert [t.name for t in adapter.discover_tools()] == ["bank_GetAccount"]
        assert _invoke(adapter, "bank_GetAccount", {"accountId": "A-3"})["accountId"] == "A-3"


# --- invocation -----------------------------------------------------------


def test_invoke_returns_json(descriptor_set, server):
    with _discovered(descriptor_set, target=server.target) as adapter:
        result = _invoke(adapter, "bank_GetAccount", {"accountId": "A-1"})
    assert result == {
        "accountId": "A-1",
        "owner": "Ada",
        "balanceCents": "9007199254740993",
        "interestRate": 0.25,
        "active": True,
        "tag": "AAE=",
    }
    assert server.calls == 1
    assert server.last_request.account_id == "A-1"


def test_backend_status_is_reported_without_details(descriptor_set, server):
    server.fail_with = grpc.StatusCode.NOT_FOUND
    server.fail_details = "SECRET-DETAIL-123"
    assert _call_error(descriptor_set, server) == "bank_GetAccount: backend returned NOT_FOUND."


def test_malformed_response_is_sanitized_and_not_logged(descriptor_set, server, caplog):
    # A truncated length-delimited field: tag for field 2 (owner), length 100, 1 byte.
    server.malformed_response = b"\x12\x64S"
    caplog.set_level(logging.DEBUG)
    error = _call_error(descriptor_set, server)
    assert error == "bank_GetAccount: response could not be decoded as bank.Account."
    _assert_nothing_decoded_was_logged(caplog)


def test_channel_setup_failure_is_a_clean_error(descriptor_set, monkeypatch):
    adapter = _adapter(descriptor_set)
    adapter.discover_tools()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("SECRET-DETAIL-123")

    monkeypatch.setattr(grpc, "insecure_channel", broken)
    with pytest.raises(AdapterError) as info:
        _invoke(adapter, "bank_GetAccount", {})
    assert str(info.value) == (
        "bank_GetAccount: the gRPC channel to 127.0.0.1:50051 could not be set up."
    )
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_close_releases_the_channel(descriptor_set, server):
    adapter = _adapter(descriptor_set, target=server.target)
    adapter.discover_tools()
    _invoke(adapter, "bank_GetAccount", {"accountId": "A-1"})
    channel = adapter._channel
    adapter.close()
    adapter.close()  # idempotent
    _assert_closed(channel)


# --- deadline, response cap, retries ----------------------------------------


def test_deadline_is_enforced(descriptor_set, server):
    server.delay = 30
    started = time.monotonic()
    error = _call_error(descriptor_set, server, timeout_seconds=0.5)
    assert 0.4 < time.monotonic() - started < 5
    assert server.calls == 1  # it reached the handler, which then held it
    assert error == "bank_GetAccount: no response within 0.5s (DEADLINE_EXCEEDED)."


def test_response_cap_and_server_quota_give_the_same_message(descriptor_set, server):
    over_cap = _call_error(descriptor_set, server, max_response_bytes=10)
    assert server.calls == 1
    server.fail_with = grpc.StatusCode.RESOURCE_EXHAUSTED
    server.fail_details = "SECRET-DETAIL-123"
    assert _call_error(descriptor_set, server) == over_cap
    assert over_cap == ("bank_GetAccount: backend or transport limit reached (RESOURCE_EXHAUSTED).")


@pytest.mark.parametrize("retries_off, calls", [(True, 1), (False, 3)])
def test_a_retry_policy_cannot_repeat_a_call(
    descriptor_set, server, monkeypatch, retries_off, calls
):
    # The policy a server could publish. The second case drops the adapter's
    # option, showing the policy does retry when nothing disables it.
    policy = {
        "maxAttempts": 3,
        "initialBackoff": "0.01s",
        "maxBackoff": "0.01s",
        "backoffMultiplier": 1,
        "retryableStatusCodes": ["UNAVAILABLE"],
    }
    service_config = json.dumps({"methodConfig": [{"name": [{}], "retryPolicy": policy}]})
    real_channel = grpc.insecure_channel

    def channel(target: str, options: Any) -> Any:
        kept = [o for o in options if retries_off or o[0] != "grpc.enable_retries"]
        return real_channel(target, options=[*kept, ("grpc.service_config", service_config)])

    monkeypatch.setattr(grpc, "insecure_channel", channel)
    server.fail_with = grpc.StatusCode.UNAVAILABLE
    error = _call_error(descriptor_set, server)
    assert error == "bank_GetAccount: backend returned UNAVAILABLE."
    assert server.calls == calls


# --- transport --------------------------------------------------------------

TOKEN = "SECRET-TOKEN-123"


@pytest.fixture
def tls_server() -> Iterator[AccountServer]:
    with AccountServer(tls=True, token=TOKEN) as running:
        yield running


@pytest.fixture
def tls_env(monkeypatch) -> dict[str, Any]:
    """Config for `tls_server`, with the variables it names set."""
    monkeypatch.setenv("BANK_CA", str(CA_CERT))
    monkeypatch.setenv("BANK_TOKEN", TOKEN)
    return {"insecure": False, "ca_bundle_env": "BANK_CA", "token_env": "BANK_TOKEN"}


def test_token_over_plaintext_is_refused(descriptor_set):
    with pytest.raises(PydanticValidationError, match="token_env can't be used with insecure"):
        _adapter(descriptor_set, token_env="BANK_TOKEN")


def test_plaintext_warns(descriptor_set, caplog):
    _adapter(descriptor_set).discover_tools()
    [record] = [r for r in caplog.records if "insecure: true" in r.getMessage()]
    assert record.levelno == logging.WARNING


def test_tls_is_the_default_and_verifies_the_server(descriptor_set, tls_env, tls_server):
    # No ca_bundle_env: the default roots don't include the test CA.
    config = _config(descriptor_set, target=tls_server.target, token_env="BANK_TOKEN")
    del config["insecure"]
    with closing(GrpcAdapter("bank", GrpcAdapterSettings.model_validate(config))) as adapter:
        adapter.discover_tools()
        with pytest.raises(AdapterError, match="backend returned UNAVAILABLE"):
            _invoke(adapter, "bank_GetAccount", {})
    assert tls_server.calls == 0


def test_a_server_that_needs_a_token_refuses_a_call_without_one(
    descriptor_set, tls_env, tls_server
):
    error = _call_error(descriptor_set, tls_server, **{**tls_env, "token_env": None})
    assert error == "bank_GetAccount: backend returned UNAUTHENTICATED."
    assert tls_server.calls == 0


def test_token_over_tls_end_to_end_leaks_nothing(
    tmp_path, descriptor_set, tls_env, tls_server, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("BANK_TOKEN", f"{TOKEN}\n")  # as read from a file
    with _app(tmp_path, descriptor_set, tls_server.target, **tls_env) as app:
        assert _call(app, "bank_GetAccount", {"accountId": "A-7"})["accountId"] == "A-7"
        tls_server.fail_with = grpc.StatusCode.PERMISSION_DENIED
        tls_server.fail_details = "SECRET-DETAIL-123"
        with pytest.raises(ValueError, match="backend returned PERMISSION_DENIED") as info:
            _call(app, "bank_GetAccount", {"accountId": "A-8"})
    assert tls_server.calls == 2
    audit = app.audit.path.read_text()
    assert "PERMISSION_DENIED" in audit
    for text in (str(info.value), audit, caplog.text):
        for leak in (TOKEN, "SECRET-DETAIL-123", "debug_error_string", tls_server.target):
            assert leak not in text


@pytest.mark.parametrize(
    "variable, value, problem",
    [
        ("BANK_TOKEN", None, "is not set"),
        ("BANK_TOKEN", " \n", "is not set"),
        ("BANK_TOKEN", "SECRET\nTOKEN", "has a character that can't be sent"),
        ("BANK_TOKEN", "SECRET-caf\u00e9", "has a character that can't be sent"),
        ("BANK_CA", None, "is not set"),
        ("BANK_CA", "SECRET-missing.pem", "does not exist"),
        ("BANK_CA", __file__, "is not a PEM CA bundle"),
    ],
)
def test_bad_environment_values_fail_startup(
    descriptor_set, tls_env, monkeypatch, variable, value, problem
):
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    adapter = _adapter(descriptor_set, **tls_env)
    with pytest.raises(AdapterError, match=problem) as info:
        adapter.discover_tools()
    assert f"'{variable}'" in str(info.value)
    assert "SECRET" not in str(info.value) and __file__ not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert adapter._channel is None


# --- repeated discovery -----------------------------------------------------


# --- request shapes ---------------------------------------------------------

_INT64 = {"type": "string", "pattern": "^-?[0-9]{1,19}$(?!\\n)"}
_MONEY = {
    "type": "object",
    "properties": {"currency": {"type": "string"}, "units": _INT64},
    "additionalProperties": False,
}
_KIND = {"type": "string", "enum": ["ACCOUNT_KIND_UNSPECIFIED", "CHECKING", "SAVINGS"]}

# What `inspect` prints for bank_SearchAccounts.
SEARCH_ACCOUNTS_SCHEMA = {
    "type": "object",
    "properties": {
        "owner": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "kind": _KIND,
        "kinds": {"type": "array", "items": _KIND},
        "minBalance": _MONEY,
        "limits": {"type": "array", "items": _MONEY},
        "balancesByCurrency": {
            "type": "object",
            "patternProperties": {"^[\\s\\S]*$": _INT64},
            "additionalProperties": False,
        },
        "moneyByBranch": {
            "type": "object",
            "patternProperties": {"^(?:0|-?[1-9][0-9]*)$(?!\\n)": _MONEY},
            "additionalProperties": False,
        },
        "cursor": {"type": "string", "pattern": "^[0-9]{1,20}$(?!\\n)"},
        "accountId": {"type": "string"},
        "iban": {"type": "string"},
        "pageSize": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
        "branch": {"type": "string"},
    },
    "additionalProperties": False,
    "allOf": [{"not": {"anyOf": [{"required": ["accountId", "iban"]}]}}],
}

# Every field set to a non-default value, so the echoed response (which
# prints fields without presence even when they're defaults) comes back
# exactly as sent.
SEARCH_QUERY = {
    "owner": "Ada",
    "tags": ["vip", "eu"],
    "kind": "SAVINGS",
    "kinds": ["CHECKING", "SAVINGS"],
    "minBalance": {"currency": "EUR", "units": "9007199254740993"},
    "limits": [{"currency": "USD", "units": "-5"}],
    "balancesByCurrency": {"EUR": "-9223372036854775808"},
    "moneyByBranch": {"7": {"currency": "GBP", "units": "1"}},
    "cursor": "18446744073709551615",
    "iban": "DE00123",
    "pageSize": 25,
    "branch": "B-1",
}


def _shape_ops() -> list[dict[str, Any]]:
    return [_op("SearchAccounts"), _op("GetServerTime")]


def test_request_shapes_become_exact_tool_schemas(descriptor_set):
    with closing(_adapter(descriptor_set, operations=_shape_ops())) as adapter:
        tools = {tool.name: tool for tool in adapter.discover_tools()}
    assert tools["bank_SearchAccounts"].input_schema == SEARCH_ACCOUNTS_SCHEMA
    assert tools["bank_GetServerTime"].input_schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"minBalance": {"currency": "EUR", "extra": 1}},
        {"limits": [{"currency": "EUR", "units": 5}]},
        {"moneyByBranch": {"seven": {"currency": "EUR"}}},
        {"accountId": "A-1", "iban": "DE00"},
        {"kind": "GOLD"},
        {"branchCode": "B-1"},
        {"page_size": 1},
    ],
)
def test_bad_shapes_are_rejected_before_the_backend(tmp_path, descriptor_set, server, arguments):
    with _app(tmp_path, descriptor_set, server.target, operations=_shape_ops()) as app:
        with pytest.raises(ValueError, match="schema validation"):
            _call(app, "bank_SearchAccounts", arguments)
    assert server.calls == 0


def test_request_shapes_round_trip(descriptor_set, server):
    with _discovered(descriptor_set, target=server.target, operations=_shape_ops()) as adapter:
        result = _invoke(adapter, "bank_SearchAccounts", SEARCH_QUERY)
    assert result == SEARCH_QUERY

    request = server.last_request
    assert request.branch_code == "B-1"  # custom json_name
    assert request.money_by_branch[7].currency == "GBP"
    assert request.min_balance.units == 9007199254740993
    assert request.cursor == 2**64 - 1
    assert request.WhichOneof("lookup") == "iban"
    assert request.HasField("page_size")
    # The request types exist only in the adapter's own pool.
    with pytest.raises(KeyError):
        descriptor_pool.Default().FindMessageTypeByName("bank.AccountQuery")


def test_unset_optional_and_oneof_fields_stay_unset(descriptor_set, server):
    with _discovered(descriptor_set, target=server.target, operations=_shape_ops()) as adapter:
        result = _invoke(adapter, "bank_SearchAccounts", {"accountId": "A-1"})
    assert result["accountId"] == "A-1"
    assert "iban" not in result and "pageSize" not in result and "minBalance" not in result
    assert result["kind"] == "ACCOUNT_KIND_UNSPECIFIED"
    assert result["cursor"] == "0"
    assert not server.last_request.HasField("page_size")


def test_empty_request_and_timestamp_response(tmp_path, descriptor_set, server):
    with _app(tmp_path, descriptor_set, server.target, operations=_shape_ops()) as app:
        result = _call(app, "bank_GetServerTime", {})
    assert result == {"now": "2026-01-01T00:00:00Z"}
    assert server.calls_by_method == {"GetServerTime": 1}


def test_a_decode_error_names_the_rpcs_own_response_type(descriptor_set, server):
    server.malformed_response = b"\xff"
    with _discovered(descriptor_set, target=server.target, operations=_shape_ops()) as adapter:
        with pytest.raises(AdapterError) as info:
            _invoke(adapter, "bank_GetServerTime")
    assert str(info.value) == (
        "bank_GetServerTime: response could not be decoded as bank.ServerTime."
    )


def _clock_descriptor_set(tmp_path: Path) -> Path:
    """A service whose request type is a google.protobuf.Timestamp."""
    clock = descriptor_pb2.FileDescriptorProto(name="clock.proto", package="clock", syntax="proto3")
    clock.dependency.extend(["google/protobuf/empty.proto", "google/protobuf/timestamp.proto"])
    clock.service.add(name="Clock").method.add(
        name="GetAt", input_type=".google.protobuf.Timestamp", output_type=".google.protobuf.Empty"
    )
    return _write_set(tmp_path / "clock.protoset", [*well_known_files(), clock])


def test_unsupported_request_type_fails_startup(tmp_path):
    operations = [_op("GetAt", service="clock.Clock")]
    assert str(_load_error(_clock_descriptor_set(tmp_path), operations=operations)) == (
        "Adapter 'bank': clock.Clock/GetAt: request type: google.protobuf.Timestamp is a "
        "well-known type that is not supported in a gRPC request."
    )


# --- reflection -------------------------------------------------------------


@pytest.fixture
def reflecting_server() -> Iterator[AccountServer]:
    with AccountServer(reflection="test") as running:
        yield running


def _reflection_error(adapter: GrpcAdapter) -> str:
    with closing(adapter), pytest.raises(AdapterError) as info:
        adapter.discover_tools()
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert adapter._channel is None and adapter._pool is None and not adapter._tool_index
    return str(info.value)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_descriptor_set_is_optional():
    settings = GrpcAdapterSettings.model_validate(
        {"target": "bank:443", "operations": [{"service": SERVICE, "method": "GetAccount"}]}
    )
    assert settings.descriptor_set is None
    assert GrpcAdapterSettings.model_validate({"target": "bank:443", "descriptor_set": None})


@pytest.mark.parametrize("mode", ["test", "stock"])
def test_reflection_builds_the_same_tools_and_serves_calls(descriptor_set, monkeypatch, mode):
    operations = [_op("GetAccount"), *_shape_ops()]
    from_set = _adapter(descriptor_set, operations=operations)
    expected = from_set.discover_tools()
    from_set.close()

    opened = _record_channels(monkeypatch)
    with AccountServer(reflection=mode) as server:
        with closing(_adapter(None, target=server.target, operations=operations)) as adapter:
            tools = adapter.discover_tools()
            [reflection_channel] = opened
            _assert_closed(reflection_channel)
            assert [(t.name, t.input_schema, t.metadata) for t in tools] == [
                (t.name, t.input_schema, t.metadata) for t in expected
            ]
            echoed = _invoke(adapter, "bank_SearchAccounts", SEARCH_QUERY)
            assert echoed["owner"] == SEARCH_QUERY["owner"]
            now = _invoke(adapter, "bank_GetServerTime")
            assert now == {"now": "2026-01-01T00:00:00Z"}
    if mode == "test":
        # One file per answer: the two imports had to be fetched by name.
        assert server.reflection_requests == [
            "file_containing_symbol",
            "file_by_filename",
            "file_by_filename",
        ]


def test_no_reflection_points_at_descriptor_set(server):
    error = _reflection_error(_adapter(None, target=server.target))
    assert error == (
        f"Adapter 'bank': Server reflection is not available on {server.target}. Set "
        f"descriptor_set to a FileDescriptorSet built with protoc --include_imports."
    )
    assert server.calls == 0


def test_an_unreachable_target_does_not_mention_descriptor_sets():
    target = f"127.0.0.1:{_closed_port()}"
    error = _reflection_error(_adapter(None, target=target))
    assert error == f"Adapter 'bank': Could not reach {target} for server reflection (UNAVAILABLE)."


# bank.Account is a message: its file is served, but no service by that name.
@pytest.mark.parametrize(
    "service", ["bank.NoSuchService", "bank.Account"], ids=["unknown-symbol", "not-a-service"]
)
def test_a_service_the_server_does_not_have_is_named(reflecting_server, caplog, service):
    caplog.set_level(logging.DEBUG)
    target = reflecting_server.target
    adapter = _adapter(None, target=target, operations=[_op("GetAccount", service=service)])
    assert _reflection_error(adapter) == (
        f"Adapter 'bank': Service {service} was not found on {target}."
    )
    # The test servicer puts the marker in every ErrorResponse's error_message.
    assert "SECRET-DETAIL-123" not in caplog.text


def test_a_method_the_service_does_not_have_is_named(reflecting_server):
    adapter = _adapter(None, target=reflecting_server.target, operations=[_op("GetNothing")])
    assert _reflection_error(adapter) == (
        f"Adapter 'bank': service '{SERVICE}' has no method 'GetNothing'."
    )


@pytest.mark.parametrize(
    "code, problem",
    [
        ("PERMISSION_DENIED", "was refused (PERMISSION_DENIED). Check token_env."),
        ("INTERNAL", "failed (INTERNAL)."),
        ("UNIMPLEMENTED", "is not available"),
    ],
)
def test_reflection_error_responses_give_only_the_code(
    reflecting_server, monkeypatch, caplog, code, problem
):
    from grpc_reflection.v1alpha import reflection_pb2

    def refuse(request: Any) -> Any:
        return reflection_pb2.ServerReflectionResponse(
            error_response=reflection_pb2.ErrorResponse(
                error_code=getattr(grpc.StatusCode, code).value[0],
                error_message="SECRET-DETAIL-123",
            )
        )

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(reflecting_server, "_reflect", refuse)
    error = _reflection_error(_adapter(None, target=reflecting_server.target))
    assert problem in error
    assert "SECRET-DETAIL-123" not in error + caplog.text


def test_authenticated_reflection_end_to_end(tmp_path, tls_env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    with AccountServer(tls=True, token=TOKEN, reflection="test") as server:
        refused = _reflection_error(
            _adapter(None, target=server.target, **{**tls_env, "token_env": None})
        )
        assert refused == (
            f"Adapter 'bank': Server reflection on {server.target} was refused "
            f"(UNAUTHENTICATED). Check token_env."
        )
        assert server.reflection_requests == []  # refused before the servicer

        with _app(tmp_path, None, server.target, **tls_env) as app:
            assert _call(app, "bank_GetAccount", {"accountId": "A-7"})["accountId"] == "A-7"
    audit = app.audit.path.read_text()
    assert [json.loads(line)["event"] for line in audit.splitlines()] == [
        "tool_call_start",
        "tool_call_success",
    ]
    for text in (refused, audit, caplog.text):
        assert TOKEN not in text


# One answer slower than the deadline, or three quick ones that add up past it.
@pytest.mark.parametrize(("delay", "requests"), [(30, 1), (0.3, 2)], ids=["one-slow", "many-quick"])
def test_reflection_cannot_outlast_the_deadline(reflecting_server, delay, requests):
    reflecting_server.reflection_delay = delay
    started = time.monotonic()
    error = _reflection_error(_adapter(None, target=reflecting_server.target, timeout_seconds=0.5))
    assert 0.4 < time.monotonic() - started < 3
    assert error == (
        f"Adapter 'bank': Server reflection on {reflecting_server.target} did not finish "
        f"within 0.5s."
    )
    assert len(reflecting_server.reflection_requests) == requests


def test_the_number_of_reflected_files_is_capped(reflecting_server, monkeypatch):
    from legacy2mcp.adapters import grpc_adapter

    monkeypatch.setattr(grpc_adapter, "_MAX_REFLECTED_FILES", 2)
    target = reflecting_server.target
    assert _reflection_error(_adapter(None, target=target)) == (
        f"Adapter 'bank': Server reflection on {target} returned more than 2 descriptor files."
    )
    assert len(reflecting_server.reflection_requests) == 3


def test_the_receive_cap_applies_to_reflection(reflecting_server):
    error = _reflection_error(
        _adapter(None, target=reflecting_server.target, max_response_bytes=10)
    )
    assert error.endswith("failed (RESOURCE_EXHAUSTED).")


@pytest.mark.parametrize("failure", ["unimplemented", "not_found", "timeout", "unloadable"])
def test_a_failed_reflection_closes_its_channel(monkeypatch, failure):
    opened = _record_channels(monkeypatch)
    with AccountServer(reflection=None if failure == "unimplemented" else "test") as server:
        operations = [_op("GetAccount", service="bank.Nope" if failure == "not_found" else SERVICE)]
        if failure == "timeout":
            server.reflection_delay = 30
        if failure == "unloadable":
            del server.reflection_files["google/protobuf/empty.proto"]
        _reflection_error(
            _adapter(None, target=server.target, operations=operations, timeout_seconds=0.5)
        )
    [channel] = opened
    _assert_closed(channel)


def _recursive_request(bank: Any) -> None:
    request = _message(bank, "GetAccountRequest")
    _field(request, "SECRETself", 9, _FIELD.TYPE_MESSAGE, type_name=".bank.GetAccountRequest")


def test_descriptor_set_schema_errors_keep_their_detail(tmp_path):
    path = tmp_path / "recursive.protoset"
    path.write_bytes(_bank_set(_recursive_request))
    assert "bank.GetAccountRequest is recursive" in str(_load_error(path))


# --- end to end -----------------------------------------------------------


def test_end_to_end_call_is_audit_logged(tmp_path, descriptor_set, server):
    with _app(tmp_path, descriptor_set, server.target) as app:
        assert _call(app, "bank_GetAccount", {"accountId": "A-7"})["accountId"] == "A-7"

        server.fail_with = grpc.StatusCode.UNAVAILABLE
        server.fail_details = "SECRET-DETAIL-123"
        with pytest.raises(ValueError, match="backend returned UNAVAILABLE"):
            _call(app, "bank_GetAccount", {"accountId": "A-8"})

        # Rejected by the schema before the backend is called.
        with pytest.raises(ValueError, match="schema validation"):
            _call(app, "bank_GetAccount", {"account_id": "A-9"})

    log = app.audit.path.read_text()
    events = [json.loads(line)["event"] for line in log.splitlines()]
    assert events == [
        "tool_call_start",
        "tool_call_success",
        "tool_call_start",
        "tool_call_error",
        "tool_call_start",
        "tool_call_error",
    ]
    assert "SECRET-DETAIL-123" not in log
    assert server.calls == 2


def test_hidden_write_is_rejected_by_dispatch(tmp_path, descriptor_set, server):
    with _app(
        tmp_path,
        descriptor_set,
        server.target,
        operations=[_op("GetAccount"), _op("TransferFunds"), _op("GetAndResetBalance", write=True)],
    ) as app:
        for tool in ("bank_TransferFunds", "bank_GetAndResetBalance"):
            with pytest.raises(ValueError, match="Unknown tool"):
                _call(app, tool, {"accountId": "A-1"})
    assert server.calls == 0


# --- optional dependency --------------------------------------------------


def test_importing_the_adapter_does_not_import_grpc():
    code = (
        "import sys, legacy2mcp.server, legacy2mcp.adapters.grpc_adapter, "
        "legacy2mcp.schema.protobuf_to_jsonschema; "
        "loaded = [m for m in ('grpc', 'grpc_reflection', 'google.protobuf') if m in sys.modules]; "
        "assert not loaded, loaded"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
