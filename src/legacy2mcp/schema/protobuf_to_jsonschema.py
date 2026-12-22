"""
Turns a gRPC request message descriptor into JSON Schema -- the gRPC
adapter's counterpart to graphql_to_jsonschema.py.

Only the *request* type is converted: it's what the caller sends, so the
schema is checked before anything reaches the backend. Responses are
never inspected here; they're converted at call time by
`json_format.MessageToDict`, which handles well-known types itself.

The schema describes the protobuf JSON mapping that `json_format.ParseDict`
reads: property names are each field's `json_name` (lowerCamelCase unless
the .proto overrides it), 64-bit integers are decimal strings (a JSON
number loses precision past 2**53), `bytes` are base64 strings, enums are
value names, repeated fields are arrays and maps are objects whose keys
are checked with a typed `patternProperties`. Nested messages are inlined,
and every object is closed with `additionalProperties: false`. A real
oneof with two or more members allows at most one of them; proto3
`optional` fields (wrapped in a synthetic oneof) are plain optional
properties.

Like the GraphQL mapper there is no permissive fallback: a shape this
module can't map -- a recursive message, a group, a well-known type with
a special JSON mapping (Timestamp, Any, Struct, the wrappers, ...) -- is a `ProtobufSchemaError`, never a
free-form `object`.

`google.protobuf` is imported lazily, inside the functions, so importing
this module doesn't need the grpc extra.
"""

from __future__ import annotations

import copy
import itertools
from typing import Any

_INT32 = {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1}
_UINT32 = {"type": "integer", "minimum": 0, "maximum": 2**32 - 1}
# jsonschema checks `pattern` with Python's re.search, where `$` also
# matches before a trailing newline; `(?!\n)` closes that (and is valid
# ECMA-262 regex for other validators).
_END = "$(?!\\n)"
# The pattern bounds the digit count; ParseDict enforces the exact range.
_INT64 = {"type": "string", "pattern": f"^-?[0-9]{{1,19}}{_END}"}
_UINT64 = {"type": "string", "pattern": f"^[0-9]{{1,20}}{_END}"}
# Base64 in the standard or URL-safe alphabet, padded or unpadded, as
# ParseDict reads it. The structure is checked too: ParseDict silently
# accepts malformed input such as "==" or "AA=", so the schema rejects it.
_B64 = "[A-Za-z0-9+/_-]"
_BYTES = {
    "type": "string",
    "pattern": f"^(?:{_B64}{{4}})*(?:{_B64}{{2}}(?:==)?|{_B64}{{3}}=?)?{_END}",
}

# Map keys are JSON object keys, so always strings; these say which strings
# a key type allows. String keys may be anything, newlines included (`.`
# would not match one). Integer keys must be canonical decimals: ParseDict
# reads "1" and "01" (or "0" and "-0") as the same key and silently merges
# their entries, so only one spelling of each number is allowed. Integer
# key ranges are left to ParseDict.
_STRING_KEY = "^[\\s\\S]*$"
_SIGNED_KEY = f"^(?:0|-?[1-9][0-9]*){_END}"
_UNSIGNED_KEY = f"^(?:0|[1-9][0-9]*){_END}"
_BOOL_KEY = f"^(true|false){_END}"

# Well-known types with a special JSON mapping this converter doesn't
# describe. Other types in the google.protobuf packages (Empty,
# compiler.Version, ...) are ordinary messages and go through the normal
# rules.
_UNSUPPORTED_WELL_KNOWN = frozenset(
    f"google.protobuf.{name}"
    for name in (
        "Any",
        "Struct",
        "Value",
        "ListValue",
        "NullValue",
        "Timestamp",
        "Duration",
        "FieldMask",
        "DoubleValue",
        "FloatValue",
        "Int64Value",
        "UInt64Value",
        "Int32Value",
        "UInt32Value",
        "BoolValue",
        "StringValue",
        "BytesValue",
    )
)


class ProtobufSchemaError(ValueError):
    """The request message can't be exposed as a tool input as written.

    The message names the types and fields involved. `reason` is the same
    problem in fixed text naming none of them, for when those names come
    from the backend (server reflection) rather than the operator."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


_WELL_KNOWN_REASON = (
    "well-known types other than google.protobuf.Empty are not supported in a gRPC request."
)


def _scalar_schemas() -> dict[int, dict[str, Any]]:
    from google.protobuf.descriptor import FieldDescriptor as F

    return {
        F.TYPE_STRING: {"type": "string"},
        F.TYPE_BOOL: {"type": "boolean"},
        F.TYPE_BYTES: _BYTES,
        F.TYPE_DOUBLE: {"type": "number"},
        F.TYPE_FLOAT: {"type": "number"},
        F.TYPE_INT32: _INT32,
        F.TYPE_SINT32: _INT32,
        F.TYPE_SFIXED32: _INT32,
        F.TYPE_UINT32: _UINT32,
        F.TYPE_FIXED32: _UINT32,
        F.TYPE_INT64: _INT64,
        F.TYPE_SINT64: _INT64,
        F.TYPE_SFIXED64: _INT64,
        F.TYPE_UINT64: _UINT64,
        F.TYPE_FIXED64: _UINT64,
    }


def _map_key_patterns() -> dict[int, str]:
    from google.protobuf.descriptor import FieldDescriptor as F

    return {
        F.TYPE_STRING: _STRING_KEY,
        F.TYPE_BOOL: _BOOL_KEY,
        F.TYPE_INT32: _SIGNED_KEY,
        F.TYPE_SINT32: _SIGNED_KEY,
        F.TYPE_SFIXED32: _SIGNED_KEY,
        F.TYPE_INT64: _SIGNED_KEY,
        F.TYPE_SINT64: _SIGNED_KEY,
        F.TYPE_SFIXED64: _SIGNED_KEY,
        F.TYPE_UINT32: _UNSIGNED_KEY,
        F.TYPE_FIXED32: _UNSIGNED_KEY,
        F.TYPE_UINT64: _UNSIGNED_KEY,
        F.TYPE_FIXED64: _UNSIGNED_KEY,
    }


def _refuse_well_known(full_name: str, where: str) -> None:
    if full_name in _UNSUPPORTED_WELL_KNOWN:
        raise ProtobufSchemaError(
            f"{where}: {full_name} is a well-known type that is not supported in a gRPC request.",
            _WELL_KNOWN_REASON,
        )


class _Converter:
    def __init__(self) -> None:
        self._scalars = _scalar_schemas()
        self._key_patterns = _map_key_patterns()
        # Finished schemas and the messages being built, both keyed by the
        # message's full name (never the descriptor object).
        self._built: dict[str, dict[str, Any]] = {}
        self._building: list[str] = []

    def message(self, message: Any) -> dict[str, Any]:
        name = message.full_name
        if name in self._built:
            return copy.deepcopy(self._built[name])
        if name in self._building:
            cycle = " -> ".join([*self._building[self._building.index(name) :], name])
            raise ProtobufSchemaError(
                f"{name} is recursive ({cycle}); recursive messages are not supported "
                f"in a gRPC request.",
                "recursive messages are not supported in a gRPC request.",
            )
        self._building.append(name)
        try:
            schema = self._object(message)
        finally:
            self._building.pop()
        # A reuse gets a copy (above), so no dict appears twice in one schema.
        self._built[name] = schema
        return schema

    def _object(self, message: Any) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in message.fields:
            properties[field.json_name] = self._field(field, f"{message.full_name}.{field.name}")
            if field.is_required:
                required.append(field.json_name)

        exclusions = []
        for oneof in message.oneofs:
            members = [field.json_name for field in oneof.fields]
            # A single-member oneof needs no constraint, and an empty anyOf
            # would be invalid JSON Schema. That includes every synthetic
            # oneof, which wraps exactly one proto3 `optional` field.
            if len(members) < 2:
                continue
            pairs = [{"required": list(pair)} for pair in itertools.combinations(members, 2)]
            exclusions.append({"not": {"anyOf": pairs}})

        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            schema["required"] = required
        if exclusions:
            schema["allOf"] = exclusions
        return schema

    def _field(self, field: Any, where: str) -> dict[str, Any]:
        from google.protobuf.descriptor import FieldDescriptor as F

        if field.type == F.TYPE_GROUP:
            raise ProtobufSchemaError(
                f"{where}: group fields are not supported in a gRPC request.",
                "group fields are not supported in a gRPC request.",
            )
        if (
            field.type == F.TYPE_MESSAGE
            and field.is_repeated
            and field.message_type.GetOptions().map_entry
        ):
            return self._map(field, where)
        value = self._value(field, where)
        if field.is_repeated:
            return {"type": "array", "items": value}
        return value

    def _value(self, field: Any, where: str) -> dict[str, Any]:
        """The schema of one value of `field`: a scalar, an enum or a message."""
        from google.protobuf.descriptor import FieldDescriptor as F

        if field.type == F.TYPE_ENUM:
            _refuse_well_known(field.enum_type.full_name, where)
            return {"type": "string", "enum": [value.name for value in field.enum_type.values]}
        if field.type == F.TYPE_MESSAGE:
            _refuse_well_known(field.message_type.full_name, where)
            return self.message(field.message_type)
        if field.type in self._scalars:
            return dict(self._scalars[field.type])
        raise ProtobufSchemaError(
            f"{where}: this field type is not supported in a gRPC request.",
            "a field type is not supported in a gRPC request.",
        )

    def _map(self, field: Any, where: str) -> dict[str, Any]:
        entry = field.message_type
        key = entry.fields_by_name["key"]
        pattern = self._key_patterns.get(key.type)
        if pattern is None:
            raise ProtobufSchemaError(
                f"{where}: this map key type is not supported.",
                "a map key type is not supported in a gRPC request.",
            )
        value = self._value(entry.fields_by_name["value"], f"{where} (map value)")
        return {
            "type": "object",
            "patternProperties": {pattern: value},
            "additionalProperties": False,
        }


def request_schema(message: Any) -> dict[str, Any]:
    """JSON Schema for a request message `Descriptor`."""
    _refuse_well_known(message.full_name, "request type")
    return _Converter().message(message)
