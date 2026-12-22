"""A small gRPC service for the gRPC adapter tests, built from Python
descriptors (no .proto files, no grpcio-tools).

`write_descriptor_set()` writes the FileDescriptorSet the adapter loads,
the way `protoc --descriptor_set_out --include_imports` would. The server
side builds its own message classes from a separate pool, so the adapter
never shares types with it -- exactly as against a real backend.
"""

from __future__ import annotations

import threading
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
from google.protobuf import (
    descriptor_pb2,
    descriptor_pool,
    empty_pb2,
    message_factory,
    timestamp_pb2,
)
from grpc_reflection.v1alpha import reflection as _reflection
from grpc_reflection.v1alpha import reflection_pb2

PACKAGE = "bank"
SERVICE = "bank.AccountService"
LEGACY_SERVICE = "bank.LegacyAccountService"

# Every unary method takes a GetAccountRequest and returns an Account:
# a read verb, a known write, a write behind a read verb (for `write: true`),
# and two names with no read verb (one for `read_only: true`).
UNARY_METHODS = ("GetAccount", "TransferFunds", "GetAndResetBalance", "AccountSummary", "Process")
# (name, client_streaming, server_streaming)
STREAMING_METHODS = (
    ("GetAccountStream", False, True),
    ("UploadAccounts", True, False),
    ("SyncAccounts", True, True),
)

# Two more unary reads with their own types: SearchAccounts takes (and
# echoes back) an AccountQuery using every request shape the schema
# converter supports; GetServerTime takes google.protobuf.Empty and returns
# a message holding a google.protobuf.Timestamp.
SHAPE_METHODS = ("SearchAccounts", "GetServerTime")
SERVER_TIME_SECONDS = 1767225600  # 2026-01-01T00:00:00Z

TLS_FIXTURES = Path(__file__).parent / "fixtures" / "grpc"
CA_CERT = TLS_FIXTURES / "TEST-ONLY-ca.crt"

_F = descriptor_pb2.FieldDescriptorProto


def _field(message: Any, name: str, number: int, field_type: int, **extra: Any) -> None:
    extra.setdefault("label", _F.LABEL_OPTIONAL)
    message.field.add(name=name, number=number, type=field_type, **extra)


def _map_field(
    message: Any, name: str, number: int, entry: str, key_type: int, value_type: int, **value: Any
) -> None:
    nested = message.nested_type.add(name=entry)
    nested.options.map_entry = True
    _field(nested, "key", 1, key_type)
    _field(nested, "value", 2, value_type, **value)
    _field(
        message,
        name,
        number,
        _F.TYPE_MESSAGE,
        type_name=f".bank.{message.name}.{entry}",
        label=_F.LABEL_REPEATED,
    )


def _well_known(module: Any) -> descriptor_pb2.FileDescriptorProto:
    proto = descriptor_pb2.FileDescriptorProto()
    module.DESCRIPTOR.CopyToProto(proto)
    return proto


def well_known_files() -> list[descriptor_pb2.FileDescriptorProto]:
    """The well-known files bank.proto imports, as --include_imports adds them."""
    return [_well_known(empty_pb2), _well_known(timestamp_pb2)]


def _add_shapes(f: descriptor_pb2.FileDescriptorProto) -> None:
    kind = f.enum_type.add(name="AccountKind")
    for number, name in enumerate(["ACCOUNT_KIND_UNSPECIFIED", "CHECKING", "SAVINGS"]):
        kind.value.add(name=name, number=number)

    money = f.message_type.add(name="Money")
    _field(money, "currency", 1, _F.TYPE_STRING)
    _field(money, "units", 2, _F.TYPE_INT64)

    query = f.message_type.add(name="AccountQuery")
    _field(query, "owner", 1, _F.TYPE_STRING)
    _field(query, "tags", 2, _F.TYPE_STRING, label=_F.LABEL_REPEATED)
    _field(query, "kind", 3, _F.TYPE_ENUM, type_name=".bank.AccountKind")
    _field(query, "kinds", 4, _F.TYPE_ENUM, type_name=".bank.AccountKind", label=_F.LABEL_REPEATED)
    _field(query, "min_balance", 5, _F.TYPE_MESSAGE, type_name=".bank.Money")
    _field(query, "limits", 6, _F.TYPE_MESSAGE, type_name=".bank.Money", label=_F.LABEL_REPEATED)
    _map_field(
        query, "balances_by_currency", 7, "BalancesByCurrencyEntry", _F.TYPE_STRING, _F.TYPE_INT64
    )
    _map_field(
        query,
        "money_by_branch",
        8,
        "MoneyByBranchEntry",
        _F.TYPE_INT32,
        _F.TYPE_MESSAGE,
        type_name=".bank.Money",
    )
    _field(query, "cursor", 9, _F.TYPE_UINT64)
    # A real oneof (oneof_index 0) and a proto3 `optional` field (its
    # synthetic oneof is index 1, declared after every real one).
    query.oneof_decl.add(name="lookup")
    _field(query, "account_id", 10, _F.TYPE_STRING, oneof_index=0)
    _field(query, "iban", 11, _F.TYPE_STRING, oneof_index=0)
    query.oneof_decl.add(name="_page_size")
    _field(query, "page_size", 12, _F.TYPE_INT32, oneof_index=1, proto3_optional=True)
    _field(query, "branch_code", 13, _F.TYPE_STRING, json_name="branch")

    server_time = f.message_type.add(name="ServerTime")
    _field(server_time, "now", 1, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")


def file_descriptor() -> descriptor_pb2.FileDescriptorProto:
    """bank.proto: account messages, an all-shapes query and two services."""
    f = descriptor_pb2.FileDescriptorProto(name="bank/bank.proto", package=PACKAGE, syntax="proto3")
    f.dependency.extend(["google/protobuf/empty.proto", "google/protobuf/timestamp.proto"])

    request = f.message_type.add(name="GetAccountRequest")
    _field(request, "account_id", 1, _F.TYPE_STRING)
    _field(request, "include_closed", 2, _F.TYPE_BOOL)

    account = f.message_type.add(name="Account")
    _field(account, "account_id", 1, _F.TYPE_STRING)
    _field(account, "owner", 2, _F.TYPE_STRING)
    _field(account, "balance_cents", 3, _F.TYPE_INT64)
    _field(account, "interest_rate", 4, _F.TYPE_DOUBLE)
    _field(account, "active", 5, _F.TYPE_BOOL)
    _field(account, "tag", 6, _F.TYPE_BYTES)

    _add_shapes(f)

    service = f.service.add(name="AccountService")
    for name in UNARY_METHODS:
        service.method.add(
            name=name, input_type=".bank.GetAccountRequest", output_type=".bank.Account"
        )
    for name, client_streaming, server_streaming in STREAMING_METHODS:
        service.method.add(
            name=name,
            input_type=".bank.GetAccountRequest",
            output_type=".bank.Account",
            client_streaming=client_streaming,
            server_streaming=server_streaming,
        )

    service.method.add(
        name="SearchAccounts", input_type=".bank.AccountQuery", output_type=".bank.AccountQuery"
    )
    service.method.add(
        name="GetServerTime",
        input_type=".google.protobuf.Empty",
        output_type=".bank.ServerTime",
    )

    # A second service reusing a method name, for tool-name collisions.
    legacy = f.service.add(name="LegacyAccountService")
    legacy.method.add(
        name="GetAccount", input_type=".bank.GetAccountRequest", output_type=".bank.Account"
    )
    return f


def write_descriptor_set(path: Path) -> Path:
    descriptor_set = descriptor_pb2.FileDescriptorSet()
    descriptor_set.file.extend([*well_known_files(), file_descriptor()])
    path.write_bytes(descriptor_set.SerializeToString())
    return path


class _RequireToken(grpc.ServerInterceptor):
    """Refuses every call without `authorization: Bearer <token>`, the
    streaming reflection RPC included."""

    def __init__(self, token: str) -> None:
        self._expected = ("authorization", f"Bearer {token}")

    def intercept_service(self, continuation: Any, details: Any) -> Any:
        handler = continuation(details)
        if handler is None or self._expected in details.invocation_metadata:
            return handler

        def refuse(request: Any, context: grpc.ServicerContext) -> Any:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "")

        if handler.request_streaming and handler.response_streaming:
            return grpc.stream_stream_rpc_method_handler(refuse)
        return grpc.unary_unary_rpc_method_handler(refuse)


_REFLECTION_SERVICE = "grpc.reflection.v1alpha.ServerReflection"


class AccountServer:
    """An in-process `grpc.server` on an ephemeral loopback port.

    Every unary method in `UNARY_METHODS` and `SHAPE_METHODS` is served:
    the `UNARY_METHODS` return an Account, SearchAccounts echoes its
    request, GetServerTime returns `SERVER_TIME_SECONDS`. `calls` counts
    backend invocations across all of them and `calls_by_method` per
    method. The failure switches apply to every served method alike: set
    `fail_with` to a status code to make each call abort with it (and
    `fail_details` as its details), or `malformed_response` to bytes the
    server sends instead of the serialized response. `delay` holds each
    call that many seconds, or until the server stops.

    `tls=True` serves over TLS with the TEST-ONLY certificate; `token`
    makes every call need that bearer token.

    `reflection="test"` serves grpc.reflection.v1alpha for the tests from
    `reflection_files` (file name -> FileDescriptorProto, the files served
    by default; tests may replace or drop entries). Unlike the stock
    servicer it answers with the one file asked for, so imports must be
    fetched by name. Each answer is held `reflection_delay` seconds;
    `reflection_requests` lists the kind of every request received.
    `reflection="stock"` uses grpc's own `enable_server_reflection` instead.
    With `reflection=None` the server has none.
    """

    def __init__(
        self, *, tls: bool = False, token: str | None = None, reflection: str | None = None
    ) -> None:
        pool = descriptor_pool.DescriptorPool()
        files = [*well_known_files(), file_descriptor()]
        for file_proto in files:
            pool.Add(file_proto)
        self._pool = pool
        self.reflection_files: dict[str, Any] = {f.name: f for f in files}
        self.reflection_delay = 0.0
        self.reflection_requests: list[str] = []
        message_class = message_factory.GetMessageClass
        self._query_cls = message_class(pool.FindMessageTypeByName("bank.AccountQuery"))
        self._empty_cls = message_class(pool.FindMessageTypeByName("google.protobuf.Empty"))
        self._server_time_cls = message_class(pool.FindMessageTypeByName("bank.ServerTime"))
        self._request_cls = message_factory.GetMessageClass(
            pool.FindMessageTypeByName("bank.GetAccountRequest")
        )
        self._account_cls = message_factory.GetMessageClass(
            pool.FindMessageTypeByName("bank.Account")
        )
        self.calls = 0
        self.calls_by_method: dict[str, int] = {}
        self.last_request: Any = None
        self.fail_with: grpc.StatusCode | None = None
        self.fail_details = ""
        self.malformed_response: bytes | None = None
        self.delay = 0.0
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=4),
            interceptors=[_RequireToken(token)] if token else [],
        )
        handlers = {
            name: grpc.unary_unary_rpc_method_handler(
                self._handler(name, self._account),
                request_deserializer=self._request_cls.FromString,
                response_serializer=self._serialize,
            )
            for name in UNARY_METHODS
        }
        handlers["SearchAccounts"] = grpc.unary_unary_rpc_method_handler(
            self._handler("SearchAccounts", lambda request, context: request),
            request_deserializer=self._query_cls.FromString,
            response_serializer=self._serialize,
        )
        handlers["GetServerTime"] = grpc.unary_unary_rpc_method_handler(
            self._handler("GetServerTime", self._server_time),
            request_deserializer=self._empty_cls.FromString,
            response_serializer=self._serialize,
        )
        handler = grpc.method_handlers_generic_handler(SERVICE, handlers)
        self._server.add_generic_rpc_handlers((handler,))
        if reflection == "test":
            info = grpc.stream_stream_rpc_method_handler(
                self._reflection_info,
                request_deserializer=reflection_pb2.ServerReflectionRequest.FromString,
                response_serializer=reflection_pb2.ServerReflectionResponse.SerializeToString,
            )
            self._server.add_generic_rpc_handlers(
                (
                    grpc.method_handlers_generic_handler(
                        _REFLECTION_SERVICE, {"ServerReflectionInfo": info}
                    ),
                )
            )
        elif reflection == "stock":
            names = (SERVICE, LEGACY_SERVICE, _reflection.SERVICE_NAME)
            _reflection.enable_server_reflection(names, self._server, pool=pool)
        elif reflection is not None:
            raise ValueError(f"unknown reflection mode {reflection!r}")
        if tls:
            key = (TLS_FIXTURES / "TEST-ONLY-server.key").read_bytes()
            cert = (TLS_FIXTURES / "TEST-ONLY-server.crt").read_bytes()
            self.port = self._server.add_secure_port(
                "127.0.0.1:0", grpc.ssl_server_credentials([(key, cert)])
            )
        else:
            self.port = self._server.add_insecure_port("127.0.0.1:0")
        self.target = f"127.0.0.1:{self.port}"

    def _reflection_info(self, request_iterator: Any, context: Any) -> Any:
        for request in request_iterator:
            kind = request.WhichOneof("message_request")
            with self._lock:
                self.reflection_requests.append(kind)
            if self.reflection_delay:
                self._stopping.wait(self.reflection_delay)
            yield self._reflect(request)

    def _reflect(self, request: Any) -> Any:
        kind = request.WhichOneof("message_request")
        try:
            if kind == "file_containing_symbol":
                name = self._pool.FindFileContainingSymbol(request.file_containing_symbol).name
            elif kind == "file_by_filename":
                name = request.file_by_filename
            else:
                raise KeyError(kind)
            served = self.reflection_files[name]
        except KeyError:
            return reflection_pb2.ServerReflectionResponse(
                original_request=request,
                error_response=reflection_pb2.ErrorResponse(
                    error_code=grpc.StatusCode.NOT_FOUND.value[0],
                    error_message="SECRET-DETAIL-123",
                ),
            )
        return reflection_pb2.ServerReflectionResponse(
            original_request=request,
            file_descriptor_response=reflection_pb2.FileDescriptorResponse(
                file_descriptor_proto=[served.SerializeToString()]
            ),
        )

    def _serialize(self, response: Any) -> bytes:
        if self.malformed_response is not None:
            return self.malformed_response
        return response.SerializeToString()

    def _handler(self, method: str, respond: Any) -> Any:
        def handle(request: Any, context: grpc.ServicerContext) -> Any:
            with self._lock:
                self.calls += 1
                self.calls_by_method[method] = self.calls_by_method.get(method, 0) + 1
                self.last_request = request
            if self.delay:
                self._stopping.wait(self.delay)
            if self.fail_with is not None:
                context.abort(self.fail_with, self.fail_details)
            return respond(request, context)

        return handle

    def _server_time(self, request: Any, context: grpc.ServicerContext) -> Any:
        response = self._server_time_cls()
        response.now.seconds = SERVER_TIME_SECONDS
        return response

    def _account(self, request: Any, context: grpc.ServicerContext) -> Any:
        return self._account_cls(
            account_id=request.account_id,
            owner="Ada",
            balance_cents=9007199254740993,  # past 2**53: survives only as a string
            interest_rate=0.25,
            active=not request.include_closed,
            tag=b"\x00\x01",
        )

    def __enter__(self) -> AccountServer:
        self._server.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stopping.set()
        self._server.stop(grace=None).wait()
