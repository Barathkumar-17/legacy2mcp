"""
HL7 v2 adapter (MLLP): allowlisted queries and message parsing, read-only.

Tools:

  * `query_<name>` -- one per entry under `queries:`. It sends one QBP or QRY
    query message to the configured MLLP endpoint and returns the response as
    parsed segments. The model supplies only the values of the parameters the
    entry declares; each lands in one field of the query segment. It never
    supplies message text, a message type, a segment or an endpoint.
  * `parse_message` -- parses HL7 text the caller already holds. It makes no
    network call. Turn it off with `enable_parse_tool: false`.

Nothing else is reachable. The query message types are fixed to QBP and QRY by
the settings model, so no ADT, ORM or other message that changes data on the
receiving system can be configured, and `allow_write_operations` has no write
tool to enable in v1.

Everything that passes through is treated as PHI: error messages never quote a
value or message content, and the tools ask the server to keep their argument
values out of the audit log (`metadata["audit_log_arguments"]` names the
only values that may be logged, which is just `limit`; on by default,
`redact_audit_arguments: false` to turn it off). Results have the social
security number fields and every `mask_fields` path replaced by a marker;
every other field reaches the caller.

MLLP is a plain TCP framing (0x0B, message, 0x1C, 0x0D), so it is done here
with sockets, wrapped in TLS with `tls: true`. The `hl7` package is only used to
parse, and is imported lazily so listing tools works without it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import ssl
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    Hl7AdapterSettings,
    Hl7QueryParamSettings,
    Hl7QuerySettings,
    hl7_unsafe_character,
    is_hl7_segment_name,
)

logger = logging.getLogger(__name__)

MLLP_START = b"\x0b"
MLLP_END = b"\x1c\x0d"

# MSA-1 codes: the two that accept a message, and the four that do not.
_ACCEPTED_ACK_CODES = frozenset({"AA", "CA"})
_REJECTED_ACK_CODES = frozenset({"AE", "AR", "CE", "CR"})
# QAK-2 statuses that mean the other side could not run the query.
_REJECTED_QUERY_STATUS = frozenset({"AE", "AR"})
# QAK-2 status for a query that ran and matched nothing.
_NO_DATA_QUERY_STATUS = "NF"

MASKED = "[masked]"

_LIMIT_ARGUMENT = "limit"


def mllp_frame(message: str) -> bytes:
    """Wrap an HL7 message in MLLP framing."""
    return MLLP_START + message.encode("utf-8") + MLLP_END


def _connect(host: str, port: int, time_left: Callable[[], float]) -> socket.socket:
    """Connect to the first address of ``host`` that answers. Unlike
    ``socket.create_connection``, all addresses share one time limit."""
    error: OSError | None = None
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        try:
            sock = socket.socket(family, kind, proto)
        except OSError as exc:  # an address family this machine doesn't support
            error = exc
            continue
        try:
            sock.settimeout(time_left())
            sock.connect(address)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error or OSError("the host name has no address")


def mllp_exchange(
    host: str,
    port: int,
    payload: bytes,
    *,
    timeout: float,
    max_bytes: int,
    tls_context: ssl.SSLContext | None = None,
) -> bytes:
    """Send one framed message and return the body of the first framed reply.

    ``timeout`` covers connecting, the TLS handshake, sending, and reading up
    to the MLLP end block, but not the DNS lookup. Raises AdapterError for a
    connection problem, a reply that is not MLLP, a reply cut short, or one
    larger than ``max_bytes``. Never echoes the payload or the reply."""
    where = f"{host}:{port}"
    deadline = time.monotonic() + timeout
    buffer = b""

    def time_left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    try:
        raw = _connect(host, port, time_left)
        try:
            raw.settimeout(time_left())
            sock = tls_context.wrap_socket(raw, server_hostname=host) if tls_context else raw
        except BaseException:
            raw.close()
            raise
        with sock:
            sock.settimeout(time_left())
            sock.sendall(payload)
            while MLLP_END not in buffer:
                sock.settimeout(time_left())
                chunk = sock.recv(65536)
                if not chunk:
                    raise AdapterError(
                        f"The HL7 endpoint {where} closed the connection before a complete reply."
                    )
                buffer += chunk
                if len(buffer) > max_bytes + len(MLLP_START) + len(MLLP_END):
                    raise AdapterError(
                        f"The HL7 reply from {where} is larger than max_response_bytes."
                    )
    except TimeoutError as exc:
        raise AdapterError(f"The HL7 endpoint {where} did not answer in time.") from exc
    except (OSError, UnicodeError) as exc:  # UnicodeError: a host name IDNA can't encode
        raise AdapterError(
            f"Could not exchange a message with the HL7 endpoint {where}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if not buffer.startswith(MLLP_START):
        raise AdapterError(f"The reply from {where} is not an MLLP frame.")
    return buffer[len(MLLP_START) : buffer.index(MLLP_END)]


def _hl7_module() -> Any:
    try:
        import hl7
    except ImportError as exc:
        raise AdapterError(
            "The hl7 adapter needs the hl7 package: pip install 'legacy2mcp[hl7]'"
        ) from exc
    return hl7


def _parse(text: str) -> Any:
    """Parse ER7 text, tolerating CRLF or LF segment ends. Never echoes content.

    Masking goes by segment name and field number, so text where those cannot
    be trusted is refused: a stray line break would move the rest of a segment
    to a line of its own, under a name no mask matches."""
    hl7 = _hl7_module()
    cleaned = text.replace("\r\n", "\r").strip("\x0b\x1c\r\n ")
    if "\r" not in cleaned:
        cleaned = cleaned.replace("\n", "\r")
    if "\n" in cleaned:
        raise AdapterError("The HL7 message mixes line feeds with carriage-return segment ends.")
    if not cleaned.startswith("MSH"):
        raise AdapterError("The text is not an HL7 v2 message: it must start with an MSH segment.")
    try:
        message = hl7.parse(cleaned)
    except Exception as exc:
        raise AdapterError("The text could not be parsed as an HL7 v2 message.") from exc
    if not all(is_hl7_segment_name(str(segment[0])) for segment in message):
        raise AdapterError("The HL7 message has a line that is not a known segment.")
    return message


def _field(segment: Any | None, number: int) -> str:
    """The raw text of one field, or "" when the segment or the field is missing."""
    try:
        return "" if segment is None else str(segment[number])
    except IndexError:
        return ""


def _visible_fields(segment: Any, masked: frozenset[str]) -> dict[str, str]:
    """The non-empty fields of ``segment`` by number, with ``masked`` ones hidden."""
    name = str(segment[0])
    return {
        str(i): MASKED if f"{name}-{i}" in masked else value
        for i in range(1, len(segment))
        if (value := str(segment[i])) != ""
    }


def _first_segment(message: Any, name: str) -> Any | None:
    """The first segment called ``name``; hl7 raises KeyError when there is none."""
    try:
        return message.segments(name)[0]
    except KeyError:
        return None


def _summarize(message: Any, max_segments: int, masked: frozenset[str]) -> dict[str, Any]:
    """Segments as `{"name", "fields": {"<n>": raw text}}`. Field numbers are
    the HL7 ones (MSH-1 is the field separator); empty fields are left out,
    ``masked`` paths are replaced, and repetitions, components and escapes are
    kept as they came."""

    def header(name: str) -> dict[str, str] | None:
        segment = _first_segment(message, name)
        return None if segment is None else _visible_fields(segment, masked)

    msh = header("MSH") or {}
    ack = header("MSA")
    qak = header("QAK")
    # DSC-1 is a pointer to the rest of a reply the endpoint split up.
    continued = _field(_first_segment(message, "DSC"), 1) != ""
    total = len(message)
    return {
        "message_type": msh.get("9", ""),
        "message_control_id": msh.get("10", ""),
        "acknowledgement_code": None if ack is None else ack.get("1", ""),
        "query_status": None if qak is None else qak.get("2", ""),
        "segment_count": total,
        "truncated": total > max_segments or continued,
        "segments": [
            {"name": str(segment[0]), "fields": _visible_fields(segment, masked)}
            for segment in message[:max_segments]
        ],
    }


class Hl7Adapter(BaseAdapter):
    adapter_type = "hl7"

    def __init__(self, adapter_id: str, settings: Hl7AdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._queries = {self._query_tool_name(q): q for q in settings.queries}

    # -- discovery ----------------------------------------------------------

    def _query_tool_name(self, query: Hl7QuerySettings) -> str:
        return f"{self.adapter_id}_query_{query.name}"

    @property
    def _parse_tool_name(self) -> str:
        return f"{self.adapter_id}_parse_message"

    def _audit_policy(self, loggable: list[str]) -> dict[str, list[str]]:
        """Ask the server to log only these argument values and redact every
        other one, undeclared arguments included; nothing when redaction is off."""
        return {"audit_log_arguments": loggable} if self.settings.redact_audit_arguments else {}

    def _phi_note(self, subject: str) -> str:
        """What a tool description says about the patient data in its result."""
        masked = ", ".join(sorted(self.settings.masked_fields))
        hidden = f" These fields are returned as {MASKED}: {masked}." if masked else ""
        return f"{subject} is patient data (PHI).{hidden}"

    def discover_tools(self) -> list[ToolDefinition]:
        if self.settings.queries and not self.settings.tls:
            logger.warning(
                "Adapter '%s': tls is off, so patient data travels to and from %s:%d unencrypted. "
                "Set tls: true if the endpoint supports it.",
                self.adapter_id,
                self.settings.host,
                self.settings.port,
            )
        tools = [self._query_tool(query) for query in self.settings.queries]
        if self.settings.enable_parse_tool:
            tools.append(self._parse_tool())
        return tools

    def _query_tool(self, query: Hl7QuerySettings) -> ToolDefinition:
        name = self._query_tool_name(query)
        properties: dict[str, Any] = {}
        for param in query.params:
            prop: dict[str, Any] = {
                "type": "string",
                "minLength": 1,
                "maxLength": param.max_length,
                "description": (
                    (param.description or f"Value for field {param.field} of the query").rstrip(".")
                    + ". Must not contain | ^ ~ \\ & or control characters."
                ),
            }
            if param.pattern:
                # JSON Schema's `pattern` is a search; the adapter matches the whole value.
                prop["pattern"] = f"^(?:{param.pattern})$"
            properties[param.name] = prop
        properties[_LIMIT_ARGUMENT] = {
            "type": "integer",
            "minimum": 1,
            "maximum": query.max_rows,
            "description": f"Most rows to ask for (default {query.max_rows}).",
        }
        text = query.description or (
            f"Send the HL7 {query.message_type}^{query.trigger_event} query "
            f"'{query.query_name}' and return the response as parsed segments."
        )
        return ToolDefinition(
            name=name,
            description=f"{text} Read-only. {self._phi_note('The response')}",
            input_schema={
                "type": "object",
                "properties": properties,
                "required": [p.name for p in query.params if p.required],
                "additionalProperties": False,
            },
            metadata={
                "adapter_type": self.adapter_type,
                "side_effect": "read",
                "hl7_message_type": f"{query.message_type}^{query.trigger_event}",
                **self._audit_policy([_LIMIT_ARGUMENT]),
            },
        )

    def _parse_tool(self) -> ToolDefinition:
        return ToolDefinition(
            name=self._parse_tool_name,
            description=(
                "Parse an HL7 v2 message you already have (pipe-delimited text) into "
                "segments and fields. Makes no network call. "
                + self._phi_note("The message")
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": self.settings.max_response_bytes,
                        "description": "The HL7 v2 message, starting with its MSH segment.",
                    }
                },
                "required": ["message"],
                "additionalProperties": False,
            },
            metadata={
                "adapter_type": self.adapter_type,
                "side_effect": "read",
                **self._audit_policy([]),
            },
        )

    # -- invocation ---------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == self._parse_tool_name and self.settings.enable_parse_tool:
            # Parsing a large message takes seconds; other calls must not wait for it.
            return await asyncio.to_thread(self._parse_message, arguments["message"])
        query = self._queries.get(tool_name)
        if query is None:
            raise AdapterError(f"Unknown tool '{tool_name}'.")
        return await self._run_query(query, arguments)

    def _parse_message(self, text: str) -> dict[str, Any]:
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise AdapterError("The message is not valid Unicode text.") from exc
        if size > self.settings.max_response_bytes:
            raise AdapterError("The message is larger than max_response_bytes.")
        return self._result(_parse(text))

    def _result(self, message: Any) -> dict[str, Any]:
        return _summarize(message, self.settings.max_segments, self.settings.masked_fields)

    def _tls_context(self) -> ssl.SSLContext | None:
        """The TLS settings for one connection, or None for plain TCP."""
        if not self.settings.tls:
            return None
        try:
            ca_file, cert_file, key_file = self.settings.resolve_tls_files()
            context = ssl.create_default_context(cafile=ca_file)
            if cert_file is not None:
                # Without a password, an encrypted key would prompt on the
                # terminal and block the server; an empty one makes it an error.
                context.load_cert_chain(cert_file, key_file, password="")
        except OSError as exc:  # a file that can't be read or isn't valid PEM
            raise AdapterError(
                f"Could not load the HL7 TLS files: {exc.strerror or type(exc).__name__}"
            ) from exc
        except ValueError as exc:  # an unset env var or missing file
            raise AdapterError(str(exc)) from exc
        return context

    async def _run_query(self, query: Hl7QuerySettings, arguments: dict[str, Any]) -> dict[str, Any]:
        control_id = uuid.uuid4().hex[:20]
        limit = arguments.get(_LIMIT_ARGUMENT, query.max_rows)
        # Checked again for the same reason as the parameters: it goes into the message.
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= query.max_rows:
            raise AdapterError(f"'limit' must be a whole number from 1 to {query.max_rows}.")
        message = self._build_query(query, arguments, control_id, limit)
        body = await asyncio.to_thread(
            mllp_exchange,
            self.settings.host,
            self.settings.port,
            mllp_frame(message),
            timeout=self.settings.timeout_seconds,
            max_bytes=self.settings.max_response_bytes,
            tls_context=self._tls_context(),
        )
        return await asyncio.to_thread(self._read_answer, body, control_id)

    def _read_answer(self, body: bytes, control_id: str) -> dict[str, Any]:
        """Decode, parse and check one reply, and return what the caller may see of it."""
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            # Replacing bytes would hand the model altered patient data.
            raise AdapterError(
                "The HL7 reply is not valid UTF-8; other character sets (MSH-18) are not supported."
            ) from exc
        parsed = _parse(text)
        self._check_answers(parsed, control_id)
        result = self._result(parsed)
        if _field(_first_segment(parsed, "QAK"), 2) == _NO_DATA_QUERY_STATUS:
            # Only the envelope and an echo of the query are left; "no match" is all it says.
            result.update(segment_count=0, truncated=False, segments=[])
        return result

    @staticmethod
    def _check_answers(parsed: Any, control_id: str) -> None:
        """Refuse a rejection, and a reply that cannot be matched to this query.
        RSP, DSR and ACK replies all carry an MSA, so one without it is refused."""
        ack = _first_segment(parsed, "MSA")
        if ack is None:
            raise AdapterError("The HL7 reply has no MSA segment, so it cannot be matched to this query.")
        if len(parsed.segments("MSA")) > 1:
            raise AdapterError("The HL7 reply has more than one MSA segment, so its outcome is unclear.")
        code = _field(ack, 1)
        if code in _REJECTED_ACK_CODES:
            raise AdapterError(f"The HL7 endpoint rejected the query (acknowledgement code {code}).")
        if code not in _ACCEPTED_ACK_CODES:
            raise AdapterError("The HL7 reply has no valid acknowledgement code in MSA-1.")
        status = _field(_first_segment(parsed, "QAK"), 2)
        if status in _REJECTED_QUERY_STATUS:
            raise AdapterError(f"The HL7 endpoint could not run the query (query status {status}).")
        if _field(ack, 2) != control_id:
            raise AdapterError("The HL7 reply does not answer this query (control id mismatch).")

    # -- message building ---------------------------------------------------

    def _build_query(
        self,
        query: Hl7QuerySettings,
        arguments: dict[str, Any],
        control_id: str,
        limit: int,
    ) -> str:
        s = self.settings
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        mtype = f"{query.message_type}^{query.trigger_event}"
        if query.message_structure:
            mtype += f"^{query.message_structure}"
        msh = "|".join(
            [
                "MSH",
                "^~\\&",
                s.sending_application,
                s.sending_facility,
                s.receiving_application,
                s.receiving_facility,
                stamp,
                "",
                mtype,
                control_id,
                s.processing_id,
                s.hl7_version,
            ]
        )
        values = {p.field: self._value(p, arguments) for p in query.params}
        if query.message_type == "QBP":
            segment = self._segment("QPD", {1: query.query_name, 2: control_id, **values})
            return "\r".join([msh, segment, f"RCP|I|{limit}^RD"]) + "\r"
        fixed = {1: stamp, 2: "R", 3: "I", 4: control_id, 7: f"{limit}^RD", 9: query.query_name}
        return "\r".join([msh, self._segment("QRD", {**fixed, **values})]) + "\r"

    @staticmethod
    def _segment(name: str, fields: dict[int, str]) -> str:
        return "|".join([name, *(fields.get(i, "") for i in range(1, max(fields) + 1))])

    @staticmethod
    def _value(param: Hl7QueryParamSettings, arguments: dict[str, Any]) -> str:
        """The argument for one parameter, checked again here: the schema
        already ran, but this is the code that splices it into a message."""
        value = arguments.get(param.name)
        if value is None:
            if param.required:
                raise AdapterError(f"Missing required parameter '{param.name}'.")
            return ""
        if not isinstance(value, str) or not value or len(value) > param.max_length:
            raise AdapterError(
                f"Parameter '{param.name}' must be a non-empty string of at most "
                f"{param.max_length} characters."
            )
        if hl7_unsafe_character(value) is not None:
            raise AdapterError(
                f"Parameter '{param.name}' must not contain HL7 separators or control characters."
            )
        if param.pattern and not re.fullmatch(param.pattern, value):
            raise AdapterError(f"Parameter '{param.name}' does not match its allowed pattern.")
        return value
