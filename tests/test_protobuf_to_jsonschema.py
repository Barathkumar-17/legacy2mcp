from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import jsonschema
import pytest

# The grpc extra is optional: without protobuf this module is skipped.
pytest.importorskip("google.protobuf")

from google.protobuf import (  # noqa: E402
    any_pb2,
    descriptor_pb2,
    descriptor_pool,
    duration_pb2,
    field_mask_pb2,
    struct_pb2,
    timestamp_pb2,
    wrappers_pb2,
)

from legacy2mcp.schema.protobuf_to_jsonschema import (  # noqa: E402
    ProtobufSchemaError,
    request_schema,
)

_F = descriptor_pb2.FieldDescriptorProto

SCALARS = [
    ("s", _F.TYPE_STRING),
    ("b", _F.TYPE_BOOL),
    ("raw", _F.TYPE_BYTES),
    ("d", _F.TYPE_DOUBLE),
    ("f", _F.TYPE_FLOAT),
    ("i32", _F.TYPE_INT32),
    ("si32", _F.TYPE_SINT32),
    ("sf32", _F.TYPE_SFIXED32),
    ("u32", _F.TYPE_UINT32),
    ("f32", _F.TYPE_FIXED32),
    ("i64", _F.TYPE_INT64),
    ("si64", _F.TYPE_SINT64),
    ("sf64", _F.TYPE_SFIXED64),
    ("u64", _F.TYPE_UINT64),
    ("f64", _F.TYPE_FIXED64),
    ("account_id", _F.TYPE_STRING),
]


def _message(
    fields: Sequence[tuple[Any, ...]],
    *,
    syntax: str = "proto3",
    extra: Callable[[Any, Any], Any] | None = None,
    name: str = "Req",
    deps: Sequence[Any] = (),
) -> Any:
    """A message descriptor `t.<name>` built from (name, type[, label]) tuples;
    `extra(file_proto, message_proto)` can add enums, oneofs and so on, and
    `deps` are `*_pb2` modules (well-known types) the file imports."""
    pool = descriptor_pool.DescriptorPool()
    f = descriptor_pb2.FileDescriptorProto(name=f"{name}.proto", package="t", syntax=syntax)
    for module in deps:
        dep = descriptor_pb2.FileDescriptorProto()
        module.DESCRIPTOR.CopyToProto(dep)
        pool.Add(dep)
        f.dependency.append(dep.name)
    message = f.message_type.add(name=name)
    for number, (field_name, field_type, *label) in enumerate(fields, start=1):
        message.field.add(
            name=field_name,
            number=number,
            type=field_type,
            label=label[0] if label else _F.LABEL_OPTIONAL,
        )
    if extra:
        extra(f, message)
    pool.Add(f)
    return pool.FindMessageTypeByName(f"t.{name}")


def _valid(schema: dict[str, Any], instance: Any) -> bool:
    try:
        jsonschema.validate(instance=instance, schema=schema)
    except jsonschema.ValidationError:
        return False
    return True


def test_scalar_schema_is_closed_and_meta_valid():
    schema = request_schema(_message(SCALARS))
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert "required" not in schema  # proto3 fields are never required
    assert schema["properties"]["s"] == {"type": "string"}
    assert schema["properties"]["b"] == {"type": "boolean"}
    assert schema["properties"]["d"] == {"type": "number"}


def test_property_names_are_json_names():
    schema = request_schema(_message(SCALARS))
    assert "accountId" in schema["properties"]
    assert "account_id" not in schema["properties"]
    assert not _valid(schema, {"account_id": "a"})
    assert _valid(schema, {"accountId": "a"})


# (fields, accepted, refused) per integer representation. 64-bit values are
# decimal strings: a JSON number loses precision past 2**53. "5\n" is refused
# because `$` alone would match before the newline.
_INTEGER_CASES = [
    (("i32", "si32", "sf32"), [-(2**31), 2**31 - 1], [2**31, "1"]),
    (("u32", "f32"), [2**32 - 1], [2**32, -1]),
    (
        ("i64", "si64", "sf64"),
        ["-9223372036854775808", "9007199254740993"],
        [5, "1.5", "12345678901234567890", "5\n"],
    ),
    (("u64", "f64"), ["18446744073709551615"], ["-1", "123456789012345678901", "5\n"]),
]


@pytest.mark.parametrize(
    ("name", "accepted", "refused"),
    [pytest.param(n, ok, bad, id=n) for names, ok, bad in _INTEGER_CASES for n in names],
)
def test_integer_bounds_and_representation(name, accepted, refused):
    schema = request_schema(_message(SCALARS))
    for value in accepted:
        assert _valid(schema, {name: value}), value
    for value in refused:
        assert not _valid(schema, {name: value}), value


# Every form ParseDict decodes correctly: padded and unpadded, standard and
# URL-safe alphabet.
VALID_BASE64 = ["", "AA==", "AA", "AAE=", "AAE", "AAEC", "AAECAw==", "+/8=", "-_8=", "-_8"]
# Malformed input, much of which ParseDict silently accepts anyway.
INVALID_BASE64 = [
    "==",
    "=",
    "A",
    "AA=",
    "AAAAA",
    "AAE==",
    "A===",
    "AA===",
    "AAE=AA",
    "AA==\n",
    "AAEC\n",
    "not base64!",
    "AA AA",
    "AA==AA==",
]


@pytest.mark.parametrize("value", VALID_BASE64)
def test_bytes_accept_protobuf_base64(value):
    from google.protobuf import json_format

    assert _valid(request_schema(_message(SCALARS)), {"raw": value})
    json_format.ParseDict(value, wrappers_pb2.BytesValue())  # and ParseDict agrees


@pytest.mark.parametrize("value", INVALID_BASE64 + [1, None])
def test_bytes_reject_malformed_base64(value):
    assert not _valid(request_schema(_message(SCALARS)), {"raw": value})


def test_empty_message():
    assert request_schema(_message([])) == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


def test_proto2_required_fields_are_required():
    schema = request_schema(
        _message(
            [("id", _F.TYPE_STRING, _F.LABEL_REQUIRED), ("note", _F.TYPE_STRING)], syntax="proto2"
        )
    )
    assert schema["required"] == ["id"]
    assert not _valid(schema, {"note": "x"})
    assert _valid(schema, {"id": "x"})


# --- shapes beyond scalars --------------------------------------------------


def _add(message: Any, name: str, number: int, field_type: int, **extra: Any) -> Any:
    extra.setdefault("label", _F.LABEL_OPTIONAL)
    return message.field.add(name=name, number=number, type=field_type, **extra)


def _add_map(
    message: Any, name: str, number: int, key_type: int, value_type: int, type_name: str = ""
) -> None:
    """A `map<key, value>` field, the way protoc writes it: a repeated
    reference to a nested `<Name>Entry` message marked `map_entry`."""
    entry_name = "".join(part.capitalize() for part in name.split("_")) + "Entry"
    entry = message.nested_type.add(name=entry_name)
    entry.options.map_entry = True
    _add(entry, "key", 1, key_type)
    _add(entry, "value", 2, value_type, **({"type_name": type_name} if type_name else {}))
    _add(
        message,
        name,
        number,
        _F.TYPE_MESSAGE,
        type_name=f".t.Req.{entry_name}",
        label=_F.LABEL_REPEATED,
    )


def _color_enum(f: Any) -> None:
    color = f.enum_type.add(name="Color")
    for number, value in enumerate(["COLOR_UNSPECIFIED", "RED", "GREEN"]):
        color.value.add(name=value, number=number)


def _money(f: Any) -> None:
    money = f.message_type.add(name="Money")
    _add(money, "currency", 1, _F.TYPE_STRING)
    _add(money, "units", 2, _F.TYPE_INT64)


def test_enums_are_value_names():
    schema = request_schema(
        _message(
            [],
            extra=lambda f, m: (
                _color_enum(f),
                _add(m, "color", 1, _F.TYPE_ENUM, type_name=".t.Color"),
            ),
        )
    )
    assert schema["properties"]["color"] == {
        "type": "string",
        "enum": ["COLOR_UNSPECIFIED", "RED", "GREEN"],
    }
    assert _valid(schema, {"color": "RED"})
    assert not _valid(schema, {"color": "BLUE"})
    assert not _valid(schema, {"color": 1})
    assert not _valid(schema, {"color": "red"})


def test_repeated_fields_are_arrays():
    schema = request_schema(
        _message(
            [
                ("tags", _F.TYPE_STRING, _F.LABEL_REPEATED),
                ("ids", _F.TYPE_INT64, _F.LABEL_REPEATED),
            ],
            extra=lambda f, m: (
                _color_enum(f),
                _money(f),
                _add(m, "colors", 3, _F.TYPE_ENUM, type_name=".t.Color", label=_F.LABEL_REPEATED),
                _add(
                    m, "limits", 4, _F.TYPE_MESSAGE, type_name=".t.Money", label=_F.LABEL_REPEATED
                ),
            ),
        )
    )
    assert schema["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}
    assert _valid(schema, {"tags": [], "ids": ["1", "-2"], "colors": ["RED", "GREEN"]})
    assert _valid(schema, {"limits": [{"currency": "EUR", "units": "5"}]})
    assert not _valid(schema, {"tags": "a"})
    assert not _valid(schema, {"tags": ["a", 1]})
    assert not _valid(schema, {"ids": [1]})
    assert not _valid(schema, {"colors": ["BLUE"]})
    assert not _valid(schema, {"limits": [{"currency": "EUR", "extra": 1}]})


def test_nested_messages_are_inlined_and_closed():
    schema = request_schema(
        _message(
            [],
            extra=lambda f, m: (
                _money(f),
                _add(m, "min_balance", 1, _F.TYPE_MESSAGE, type_name=".t.Money"),
            ),
        )
    )
    assert schema["properties"]["minBalance"] == {
        "type": "object",
        "properties": {
            "currency": {"type": "string"},
            "units": {"type": "string", "pattern": "^-?[0-9]{1,19}$(?!\\n)"},
        },
        "additionalProperties": False,
    }
    assert _valid(schema, {"minBalance": {"currency": "EUR", "units": "5"}})
    assert _valid(schema, {"minBalance": {}})
    assert not _valid(schema, {"minBalance": {"currency": "EUR", "extra": 1}})
    assert not _valid(schema, {"minBalance": {"Currency": "EUR"}})
    assert not _valid(schema, {"minBalance": "EUR"})


def test_a_message_used_twice_is_not_recursive():
    schema = request_schema(
        _message(
            [],
            extra=lambda f, m: (
                _money(f),
                _add(m, "low", 1, _F.TYPE_MESSAGE, type_name=".t.Money"),
                _add(m, "high", 2, _F.TYPE_MESSAGE, type_name=".t.Money"),
            ),
        )
    )
    assert schema["properties"]["low"] == schema["properties"]["high"]
    assert schema["properties"]["low"] is not schema["properties"]["high"]


def test_nested_proto2_required_fields_are_required():
    def extra(f: Any, m: Any) -> None:
        inner = f.message_type.add(name="Inner")
        _add(inner, "id", 1, _F.TYPE_STRING, label=_F.LABEL_REQUIRED)
        _add(m, "inner", 1, _F.TYPE_MESSAGE, type_name=".t.Inner")

    schema = request_schema(_message([], syntax="proto2", extra=extra))
    assert schema["properties"]["inner"]["required"] == ["id"]
    assert not _valid(schema, {"inner": {}})
    assert _valid(schema, {"inner": {"id": "x"}})


def _oneof(m: Any, name: str, *members: tuple[str, int]) -> None:
    index = len(m.oneof_decl)
    m.oneof_decl.add(name=name)
    for field_name, number in members:
        _add(m, field_name, number, _F.TYPE_STRING, oneof_index=index)


def test_a_real_oneof_allows_at_most_one_member():
    schema = request_schema(
        _message([], extra=lambda f, m: _oneof(m, "lookup", ("account_id", 1), ("iban", 2)))
    )
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["allOf"] == [
        {"not": {"anyOf": [{"required": ["accountId", "iban"]}]}},
    ]
    assert _valid(schema, {})
    assert _valid(schema, {"accountId": "A-1"})
    assert _valid(schema, {"iban": "DE00"})
    assert not _valid(schema, {"accountId": "A-1", "iban": "DE00"})

    # With three members, every pair is excluded.
    schema = request_schema(
        _message([], extra=lambda f, m: _oneof(m, "pick", ("a", 1), ("b", 2), ("c", 3)))
    )
    for one in ("a", "b", "c"):
        assert _valid(schema, {one: "x"})
    for pair in (("a", "b"), ("a", "c"), ("b", "c")):
        assert not _valid(schema, dict.fromkeys(pair, "x"))
    assert not _valid(schema, {"a": "x", "b": "x", "c": "x"})


def test_two_oneofs_get_one_constraint_each():
    def extra(f: Any, m: Any) -> None:
        _oneof(m, "first", ("a", 1), ("b", 2))
        _oneof(m, "second", ("c", 3), ("d", 4))

    schema = request_schema(_message([], extra=extra))
    assert len(schema["allOf"]) == 2
    assert _valid(schema, {"a": "x", "c": "x"})
    assert not _valid(schema, {"c": "x", "d": "x"})


def test_a_single_member_oneof_has_no_empty_anyof():
    schema = request_schema(_message([], extra=lambda f, m: _oneof(m, "only", ("a", 1))))
    jsonschema.Draft202012Validator.check_schema(schema)
    assert "allOf" not in schema
    assert schema["properties"] == {"a": {"type": "string"}}
    assert _valid(schema, {"a": "x"})


def test_proto3_optional_fields_are_not_exclusive():
    def extra(f: Any, m: Any) -> None:
        for index, name in enumerate(["page_size", "page_token"]):
            m.oneof_decl.add(name=f"_{name}")
            _add(m, name, index + 1, _F.TYPE_STRING, oneof_index=index, proto3_optional=True)

    schema = request_schema(_message([], extra=extra))
    jsonschema.Draft202012Validator.check_schema(schema)
    assert "allOf" not in schema
    assert _valid(schema, {"pageSize": "10", "pageToken": "t"})


def test_custom_json_names_are_used():
    schema = request_schema(
        _message(
            [], extra=lambda f, m: _add(m, "branch_code", 1, _F.TYPE_STRING, json_name="branch")
        )
    )
    assert list(schema["properties"]) == ["branch"]
    assert _valid(schema, {"branch": "B-1"})
    assert not _valid(schema, {"branchCode": "B-1"})
    assert not _valid(schema, {"branch_code": "B-1"})


# Spellings every integer key type must refuse: not decimal, not canonical
# (ParseDict would read "01" as 1 and "-0" as 0 and merge the entries), or
# a trailing newline the `$` alone would let through.
_NON_CANONICAL = ["abc", "1.5", "", "+5", " 5", "5\n", "1e3", "01", "007", "00", "-0", "-01"]
_SIGNED_GOOD = ["0", "5", "-5", "10", "-10"]
_UNSIGNED_GOOD = ["0", "5", "10"]


_MAP_KEY_CASES = [
    (_F.TYPE_STRING, ["", "a", "with space", "a\nb", "-1", "01", "-0"], []),
    (_F.TYPE_BOOL, ["true", "false"], ["yes", "True", "1", "0", "true\n", ""]),
    (_F.TYPE_INT32, _SIGNED_GOOD + ["2147483647", "-2147483648"], _NON_CANONICAL),
    (_F.TYPE_SINT32, _SIGNED_GOOD + ["-2147483648"], _NON_CANONICAL),
    (_F.TYPE_SFIXED32, _SIGNED_GOOD + ["2147483647"], _NON_CANONICAL),
    (_F.TYPE_INT64, _SIGNED_GOOD + ["9223372036854775807"], _NON_CANONICAL),
    (_F.TYPE_SINT64, _SIGNED_GOOD + ["-9223372036854775808"], _NON_CANONICAL),
    (_F.TYPE_SFIXED64, _SIGNED_GOOD + ["-9223372036854775808"], _NON_CANONICAL),
    (_F.TYPE_UINT32, _UNSIGNED_GOOD + ["4294967295"], _NON_CANONICAL + ["-1"]),
    (_F.TYPE_FIXED32, _UNSIGNED_GOOD + ["4294967295"], _NON_CANONICAL + ["-1"]),
    (_F.TYPE_UINT64, _UNSIGNED_GOOD + ["18446744073709551615"], _NON_CANONICAL + ["-1"]),
    (_F.TYPE_FIXED64, _UNSIGNED_GOOD + ["18446744073709551615"], _NON_CANONICAL + ["-1"]),
]


@pytest.mark.parametrize("key_type, good, bad", _MAP_KEY_CASES)
def test_map_keys_are_typed(key_type, good, bad):
    schema = request_schema(
        _message([], extra=lambda f, m: _add_map(m, "labels", 1, key_type, _F.TYPE_STRING))
    )
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["properties"]["labels"]["additionalProperties"] is False
    for key in good:
        assert _valid(schema, {"labels": {key: "v"}}), key
    for key in bad:
        assert not _valid(schema, {"labels": {key: "v"}}), key
    assert not _valid(schema, {"labels": [{"key": "a", "value": "v"}]})


def test_every_map_key_type_is_covered():
    """The cases above cover exactly the key types the converter maps."""
    from legacy2mcp.schema.protobuf_to_jsonschema import _map_key_patterns

    assert set(_map_key_patterns()) == {key_type for key_type, _, _ in _MAP_KEY_CASES}


@pytest.mark.parametrize("key_type", [_F.TYPE_INT32, _F.TYPE_UINT64])
def test_accepted_integer_keys_round_trip_unchanged(key_type):
    """Every key the schema accepts is one ParseDict keeps as written, so two
    accepted keys can never collapse into one entry."""
    from google.protobuf import json_format, message_factory

    descriptor = _message([], extra=lambda f, m: _add_map(m, "labels", 1, key_type, _F.TYPE_STRING))
    keys = {"0": "a", "5": "b", "10": "c"}
    if key_type == _F.TYPE_INT32:
        keys["-5"] = "d"
    assert _valid(request_schema(descriptor), {"labels": keys})
    message = json_format.ParseDict({"labels": keys}, message_factory.GetMessageClass(descriptor)())
    assert json_format.MessageToDict(message)["labels"] == keys


def test_map_values_are_typed():
    def extra(f: Any, m: Any) -> None:
        _color_enum(f)
        _money(f)
        _add_map(m, "totals", 1, _F.TYPE_STRING, _F.TYPE_INT64)
        _add_map(m, "colors", 2, _F.TYPE_STRING, _F.TYPE_ENUM, ".t.Color")
        _add_map(m, "money_by_branch", 3, _F.TYPE_INT32, _F.TYPE_MESSAGE, ".t.Money")

    schema = request_schema(_message([], extra=extra))
    assert schema["properties"]["moneyByBranch"] == {
        "type": "object",
        "patternProperties": {
            "^(?:0|-?[1-9][0-9]*)$(?!\\n)": {
                "type": "object",
                "properties": {
                    "currency": {"type": "string"},
                    "units": {"type": "string", "pattern": "^-?[0-9]{1,19}$(?!\\n)"},
                },
                "additionalProperties": False,
            }
        },
        "additionalProperties": False,
    }
    assert _valid(schema, {"totals": {"EUR": "-5"}, "colors": {"x": "RED"}})
    assert _valid(schema, {"moneyByBranch": {"7": {"currency": "EUR", "units": "1"}}})
    assert not _valid(schema, {"totals": {"EUR": 5}})
    assert not _valid(schema, {"colors": {"x": "BLUE"}})
    assert not _valid(schema, {"moneyByBranch": {"7": {"extra": 1}}})


def test_empty_well_known_type_is_an_empty_object():
    from google.protobuf import empty_pb2

    assert request_schema(empty_pb2.Empty.DESCRIPTOR) == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    schema = request_schema(
        _message(
            [],
            deps=[empty_pb2],
            extra=lambda f, m: _add(
                m, "nothing", 1, _F.TYPE_MESSAGE, type_name=".google.protobuf.Empty"
            ),
        )
    )
    assert _valid(schema, {"nothing": {}})
    assert not _valid(schema, {"nothing": {"x": 1}})


def test_the_full_schema_passes_the_meta_schema_check():
    def extra(f: Any, m: Any) -> None:
        _color_enum(f)
        _money(f)
        # Numbers from 101, after the SCALARS fields.
        _add(m, "color", 101, _F.TYPE_ENUM, type_name=".t.Color")
        _add(m, "limits", 102, _F.TYPE_MESSAGE, type_name=".t.Money", label=_F.LABEL_REPEATED)
        _add_map(m, "money_by_branch", 103, _F.TYPE_UINT64, _F.TYPE_MESSAGE, ".t.Money")
        _oneof(m, "lookup", ("iban", 104), ("swift", 105))
        m.oneof_decl.add(name="_page")
        _add(m, "page", 106, _F.TYPE_INT32, oneof_index=1, proto3_optional=True)

    schema = request_schema(_message(SCALARS, extra=extra))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.Draft7Validator.check_schema(schema)


# --- shapes that are refused ------------------------------------------------


def _recursive_self(f: Any, m: Any) -> None:
    _add(m, "parent", 1, _F.TYPE_MESSAGE, type_name=".t.Req")


def _recursive_indirect(f: Any, m: Any) -> None:
    node = f.message_type.add(name="Node")
    _add(node, "children", 1, _F.TYPE_MESSAGE, type_name=".t.Req", label=_F.LABEL_REPEATED)
    _add(m, "node", 1, _F.TYPE_MESSAGE, type_name=".t.Node")


def _recursive_map(f: Any, m: Any) -> None:
    _add_map(m, "by_name", 1, _F.TYPE_STRING, _F.TYPE_MESSAGE, ".t.Req")


@pytest.mark.parametrize(
    "extra, cycle",
    [
        (_recursive_self, "t.Req -> t.Req"),
        (_recursive_indirect, "t.Req -> t.Node -> t.Req"),
        (_recursive_map, "t.Req -> t.Req"),
    ],
)
def test_recursive_messages_are_refused(extra, cycle):
    with pytest.raises(ProtobufSchemaError, match="recursive") as info:
        request_schema(_message([], extra=extra))
    assert cycle in str(info.value)


_WELL_KNOWN = [
    (timestamp_pb2, "Timestamp"),
    (duration_pb2, "Duration"),
    (any_pb2, "Any"),
    (struct_pb2, "Struct"),
    (struct_pb2, "Value"),
    (struct_pb2, "ListValue"),
    (field_mask_pb2, "FieldMask"),
    (wrappers_pb2, "StringValue"),
    (wrappers_pb2, "Int64Value"),
    (wrappers_pb2, "BoolValue"),
]


# Each type as a plain field; the other shapes reach the check through
# different code paths, so they are tested once, with Timestamp.
@pytest.mark.parametrize(
    "module, name, shape",
    [pytest.param(module, name, "field", id=f"{name}-field") for module, name in _WELL_KNOWN]
    + [
        pytest.param(timestamp_pb2, "Timestamp", shape, id=f"Timestamp-{shape}")
        for shape in ("repeated", "map value", "request")
    ],
)
def test_well_known_types_other_than_empty_are_refused(module, name, shape):
    full_name = f"google.protobuf.{name}"
    if shape == "request":
        descriptor = getattr(module, name).DESCRIPTOR
    else:

        def extra(f: Any, m: Any) -> None:
            if shape == "map value":
                _add_map(m, "values", 1, _F.TYPE_STRING, _F.TYPE_MESSAGE, f".{full_name}")
            else:
                label = _F.LABEL_REPEATED if shape == "repeated" else _F.LABEL_OPTIONAL
                _add(m, "value", 1, _F.TYPE_MESSAGE, type_name=f".{full_name}", label=label)

        descriptor = _message([], deps=[module], extra=extra)

    with pytest.raises(ProtobufSchemaError, match=f"{full_name} is a well-known type") as info:
        request_schema(descriptor)
    if shape == "map value":
        assert "t.Req.values (map value)" in str(info.value)
    elif shape != "request":
        assert "t.Req.value" in str(info.value)


def test_other_google_protobuf_messages_are_ordinary():
    from google.protobuf.compiler import plugin_pb2

    schema = request_schema(plugin_pb2.Version.DESCRIPTOR)  # proto2, google.protobuf.compiler
    jsonschema.Draft202012Validator.check_schema(schema)
    assert set(schema["properties"]) == {"major", "minor", "patch", "suffix"}
    assert _valid(schema, {"major": 3, "suffix": "rc1"})
    assert not _valid(schema, {"major": "3"})
    assert not _valid(schema, {"build": 1})

    descriptor = _message(
        [],
        deps=[descriptor_pb2, plugin_pb2],  # plugin.proto imports descriptor.proto
        extra=lambda f, m: _add(
            m, "version", 1, _F.TYPE_MESSAGE, type_name=".google.protobuf.compiler.Version"
        ),
    )
    assert _valid(request_schema(descriptor), {"version": {"minor": 1}})


def test_well_known_enum_is_refused():
    descriptor = _message(
        [],
        deps=[struct_pb2],
        extra=lambda f, m: _add(m, "null", 1, _F.TYPE_ENUM, type_name=".google.protobuf.NullValue"),
    )
    with pytest.raises(ProtobufSchemaError, match="google.protobuf.NullValue"):
        request_schema(descriptor)


def test_well_known_types_deep_in_the_request_are_refused():
    def extra(f: Any, m: Any) -> None:
        inner = f.message_type.add(name="Inner")
        _add(inner, "at", 1, _F.TYPE_MESSAGE, type_name=".google.protobuf.Timestamp")
        _add(m, "inner", 1, _F.TYPE_MESSAGE, type_name=".t.Inner")

    with pytest.raises(ProtobufSchemaError, match=r"t\.Inner\.at: google\.protobuf\.Timestamp"):
        request_schema(_message([], deps=[timestamp_pb2], extra=extra))


def test_groups_are_refused():
    def extra(f: Any, m: Any) -> None:
        m.nested_type.add(name="Result")
        _add(m, "result", 1, _F.TYPE_GROUP, type_name=".t.Req.Result")

    with pytest.raises(ProtobufSchemaError, match=r"t\.Req\.result: group fields"):
        request_schema(_message([], syntax="proto2", extra=extra))
