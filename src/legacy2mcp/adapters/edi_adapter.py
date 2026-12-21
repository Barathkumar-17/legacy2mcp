"""Read-only EDI X12 / UN/EDIFACT document adapter.

Exposes two fixed read-only tools for allowlisted inbound directories:
  * `list_documents` -- lists bounded metadata (filename, format, interchange
    metadata, and transaction sets) for files inside an allowlisted folder.
  * `get_document` -- parses one EDI file into structured JSON grouped by
    transaction set (X12 `ST`/`SE`) or message (`UNH`/`UNT`).

Safety model:
  * Read-only in v1 (only `list_documents` and `get_document` are exposed).
  * File access is strictly confined to allowlisted folder roots after symlink
    resolution; parent traversal, absolute paths, disallowed extensions, and
    oversized files raise `AdapterError` without exposing host filesystem paths.
  * Parsing uses a built-in ANSI X12 and UN/EDIFACT envelope/segment parser
    so the adapter runs offline with no optional external dependencies.
  * `list_documents` orders candidates newest-first by modification time and
    caps candidate parsing with `max_scan_files`.
"""

from __future__ import annotations

import asyncio
import logging
import stat
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import EdiAdapterSettings, EdiFolderSettings

logger = logging.getLogger("legacy2mcp.adapters.edi")

_X12_TRANSACTION_NAMES = {
    "810": "Invoice",
    "850": "Purchase Order",
    "855": "Purchase Order Acknowledgment",
    "856": "Ship Notice/Manifest",
    "997": "Functional Acknowledgment",
}

_EDIFACT_MESSAGE_NAMES = {
    "INVOIC": "Invoice",
    "ORDERS": "Purchase Order",
    "ORDRSP": "Purchase Order Response",
    "DESADV": "Despatch Advice",
}


def _split_edifact_tokens(text: str, delimiter: str, release: str) -> list[str]:
    """Split `text` on unescaped `delimiter`, unescaping `release` pairs."""
    tokens: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif release and ch == release:
            escaped = True
        elif ch == delimiter:
            tokens.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    if escaped:
        buf.append(release)
    tokens.append("".join(buf))
    return tokens


def _x12_summary(code: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    if code in _X12_TRANSACTION_NAMES:
        summary["description"] = _X12_TRANSACTION_NAMES[code]

    parties: list[dict[str, str]] = []
    items: list[dict[str, Any]] = []
    for seg in segments:
        tag = seg["tag"]
        els = seg["elements"]
        if tag == "BEG" and len(els) >= 5:
            summary["purpose_code"] = els[0]
            summary["order_type"] = els[1]
            summary["purchase_order_number"] = els[2]
            summary["date"] = els[4]
        elif tag == "BIG" and len(els) >= 4:
            summary["invoice_date"] = els[0]
            summary["invoice_number"] = els[1]
            summary["purchase_order_number"] = els[3]
        elif tag == "BSN" and len(els) >= 4:
            summary["purpose_code"] = els[0]
            summary["shipment_id"] = els[1]
            summary["date"] = els[2]
            summary["time"] = els[3]
        elif tag == "TDS" and els:
            summary["total_amount_cents"] = els[0]
        elif tag == "N1" and len(els) >= 2:
            parties.append(
                {
                    "entity_id": els[0],
                    "name": els[1],
                    "id_qualifier": els[2] if len(els) > 2 else "",
                    "id": els[3] if len(els) > 3 else "",
                }
            )
        elif tag == "PO1" and len(els) >= 4:
            items.append(
                {
                    "line_number": els[0],
                    "quantity": els[1],
                    "unit": els[2],
                    "unit_price": els[3],
                    "product_ids": els[6:] if len(els) > 6 else [],
                }
            )
        elif tag == "IT1" and len(els) >= 4:
            items.append(
                {
                    "line_number": els[0],
                    "quantity": els[1],
                    "unit": els[2],
                    "unit_price": els[3],
                    "product_ids": els[6:] if len(els) > 6 else [],
                }
            )
        elif tag == "CTT" and els:
            summary["line_item_count"] = els[0]

    if parties:
        summary["parties"] = parties
    if items:
        summary["line_items"] = items
    return summary


def _parse_x12(raw: str) -> dict[str, Any]:
    text = raw.lstrip("\ufeff \t\r\n")
    if len(text) < 106 or not text.startswith("ISA"):
        raise AdapterError("Invalid X12 document: missing 106-character ISA interchange header.")

    element_sep = text[3]
    subelement_sep = text[104]
    segment_term = text[105]

    raw_segments = [
        seg.strip("\r\n")
        for seg in text.split(segment_term)
        if seg.strip("\r\n")
    ]
    if not raw_segments:
        raise AdapterError("Invalid X12 document: no segments found.")

    interchange: dict[str, Any] = {}
    transaction_sets: list[dict[str, Any]] = []
    current_group: dict[str, Any] | None = None
    current_tx: dict[str, Any] | None = None

    for raw_seg in raw_segments:
        parts = raw_seg.split(element_sep)
        tag = parts[0].strip()
        elements = parts[1:]
        if not tag:
            continue

        if tag == "ISA":
            if len(elements) < 16:
                raise AdapterError("Invalid X12 document: incomplete ISA segment.")
            interchange = {
                "sender_qualifier": elements[4].strip(),
                "sender_id": elements[5].strip(),
                "receiver_qualifier": elements[6].strip(),
                "receiver_id": elements[7].strip(),
                "date": elements[8].strip(),
                "time": elements[9].strip(),
                "version": elements[11].strip(),
                "control_number": elements[12].strip(),
                "subelement_separator": subelement_sep,
            }
        elif tag == "GS":
            current_group = {
                "functional_id": elements[0] if len(elements) > 0 else "",
                "sender_code": elements[1] if len(elements) > 1 else "",
                "receiver_code": elements[2] if len(elements) > 2 else "",
                "control_number": elements[5] if len(elements) > 5 else "",
                "version": elements[7] if len(elements) > 7 else "",
            }
        elif tag == "ST":
            if not elements or not elements[0].strip():
                raise AdapterError("Invalid X12 document: ST segment missing transaction set ID.")
            current_tx = {
                "transaction_set": elements[0].strip().upper(),
                "control_number": elements[1].strip() if len(elements) > 1 else "",
                "functional_group": dict(current_group) if current_group else None,
                "segments": [],
            }
        elif tag == "SE":
            if current_tx is None:
                raise AdapterError("Invalid X12 document: SE segment without matching ST.")
            current_tx["summary"] = _x12_summary(
                current_tx["transaction_set"], current_tx["segments"]
            )
            transaction_sets.append(current_tx)
            current_tx = None
        elif tag in {"GE", "IEA"}:
            if tag == "GE":
                current_group = None
        elif current_tx is not None:
            parsed_elements: list[Any] = [
                el.split(subelement_sep) if subelement_sep in el else el for el in elements
            ]
            current_tx["segments"].append({"tag": tag, "elements": parsed_elements})

    if current_tx is not None:
        raise AdapterError("Invalid X12 document: unclosed ST transaction set (missing SE).")
    if not transaction_sets:
        raise AdapterError("Invalid X12 document: no ST/SE transaction sets found.")

    return {
        "format": "x12",
        "interchange": interchange,
        "transaction_sets": transaction_sets,
    }


def _edifact_summary(message_type: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    if message_type in _EDIFACT_MESSAGE_NAMES:
        summary["description"] = _EDIFACT_MESSAGE_NAMES[message_type]

    parties: list[dict[str, Any]] = []
    dates: list[dict[str, str]] = []
    items: list[dict[str, Any]] = []
    amounts: list[dict[str, str]] = []

    for seg in segments:
        tag = seg["tag"]
        els = seg["elements"]
        if tag == "BGM":
            doc_code = els[0][0] if isinstance(els[0], list) else els[0] if els else ""
            summary["document_type_code"] = doc_code
            if len(els) > 1:
                summary["document_number"] = els[1][0] if isinstance(els[1], list) else els[1]
        elif tag == "DTM" and els:
            comp = els[0] if isinstance(els[0], list) else [els[0]]
            dates.append(
                {
                    "qualifier": comp[0] if len(comp) > 0 else "",
                    "value": comp[1] if len(comp) > 1 else "",
                    "format_code": comp[2] if len(comp) > 2 else "",
                }
            )
        elif tag == "NAD" and els:
            party_id = els[1][0] if len(els) > 1 and isinstance(els[1], list) else (
                els[1] if len(els) > 1 else ""
            )
            name = ""
            if len(els) > 3:
                name = els[3][0] if isinstance(els[3], list) else els[3]
            parties.append(
                {
                    "qualifier": els[0] if isinstance(els[0], str) else els[0][0],
                    "id": party_id,
                    "name": name,
                }
            )
        elif tag == "LIN" and els:
            item_num = els[2][0] if len(els) > 2 and isinstance(els[2], list) else (
                els[2] if len(els) > 2 else ""
            )
            items.append(
                {
                    "line_number": els[0] if isinstance(els[0], str) else els[0][0],
                    "item_id": item_num,
                }
            )
        elif tag == "MOA" and els:
            comp = els[0] if isinstance(els[0], list) else [els[0]]
            amounts.append(
                {
                    "qualifier": comp[0] if len(comp) > 0 else "",
                    "amount": comp[1] if len(comp) > 1 else "",
                    "currency": comp[2] if len(comp) > 2 else "",
                }
            )

    if dates:
        summary["dates"] = dates
    if parties:
        summary["parties"] = parties
    if items:
        summary["line_items"] = items
    if amounts:
        summary["monetary_amounts"] = amounts
    return summary


def _parse_edifact(raw: str) -> dict[str, Any]:
    text = raw.lstrip("\ufeff \t\r\n")

    component_sep = ":"
    element_sep = "+"
    release_char = "?"
    segment_term = "'"

    if text.startswith("UNA"):
        if len(text) < 9:
            raise AdapterError("Invalid EDIFACT document: truncated UNA service string advice.")
        component_sep = text[3]
        element_sep = text[4]
        release_char = text[6]
        segment_term = text[8]
        text = text[9:]

    raw_segments = [
        seg.strip("\r\n")
        for seg in _split_edifact_tokens(text, segment_term, release_char)
        if seg.strip("\r\n")
    ]
    if not raw_segments:
        raise AdapterError("Invalid EDIFACT document: no segments found.")

    interchange: dict[str, Any] = {}
    transaction_sets: list[dict[str, Any]] = []
    current_msg: dict[str, Any] | None = None

    for raw_seg in raw_segments:
        parts = _split_edifact_tokens(raw_seg, element_sep, release_char)
        tag = parts[0].strip()
        raw_elements = parts[1:]
        if not tag:
            continue

        elements = [
            _split_edifact_tokens(el, component_sep, release_char)
            if component_sep in el
            else _split_edifact_tokens(el, "\x00", release_char)[0]
            for el in raw_elements
        ]

        if tag == "UNB":
            if len(elements) < 5:
                raise AdapterError("Invalid EDIFACT document: incomplete UNB segment.")
            syntax = elements[0] if isinstance(elements[0], list) else [elements[0]]
            sender = elements[1] if isinstance(elements[1], list) else [elements[1]]
            recipient = elements[2] if isinstance(elements[2], list) else [elements[2]]
            dt = elements[3] if isinstance(elements[3], list) else [elements[3]]
            interchange = {
                "syntax_identifier": syntax[0] if syntax else "",
                "syntax_version": syntax[1] if len(syntax) > 1 else "",
                "sender_id": sender[0] if sender else "",
                "recipient_id": recipient[0] if recipient else "",
                "date": dt[0] if dt else "",
                "time": dt[1] if len(dt) > 1 else "",
                "control_reference": elements[4] if isinstance(elements[4], str) else elements[4][0],
            }
        elif tag == "UNH":
            if len(elements) < 2:
                raise AdapterError("Invalid EDIFACT document: incomplete UNH segment.")
            msg_id = elements[1] if isinstance(elements[1], list) else [elements[1]]
            msg_type = (msg_id[0] if msg_id else "").strip().upper()
            if not msg_type:
                raise AdapterError("Invalid EDIFACT document: UNH missing message type.")
            current_msg = {
                "transaction_set": msg_type,
                "control_number": elements[0] if isinstance(elements[0], str) else elements[0][0],
                "version": msg_id[1] if len(msg_id) > 1 else "",
                "release": msg_id[2] if len(msg_id) > 2 else "",
                "segments": [],
            }
        elif tag == "UNT":
            if current_msg is None:
                raise AdapterError("Invalid EDIFACT document: UNT segment without matching UNH.")
            current_msg["summary"] = _edifact_summary(
                current_msg["transaction_set"], current_msg["segments"]
            )
            transaction_sets.append(current_msg)
            current_msg = None
        elif tag == "UNZ":
            continue
        elif current_msg is not None:
            current_msg["segments"].append({"tag": tag, "elements": elements})

    if current_msg is not None:
        raise AdapterError("Invalid EDIFACT document: unclosed UNH message (missing UNT).")
    if not interchange or not transaction_sets:
        raise AdapterError("Invalid EDIFACT document: missing UNB/UNH interchange envelope.")

    return {
        "format": "edifact",
        "interchange": interchange,
        "transaction_sets": transaction_sets,
    }


def parse_edi_document(raw: str, expected_format: str = "auto") -> dict[str, Any]:
    """Parse raw EDI X12 or UN/EDIFACT text into structured JSON data."""
    stripped = raw.lstrip("\ufeff \t\r\n")
    detected: str | None = None
    if stripped.startswith("ISA"):
        detected = "x12"
    elif stripped.startswith(("UNA", "UNB")):
        detected = "edifact"

    if expected_format == "x12":
        if detected and detected != "x12":
            raise AdapterError(f"Expected X12 document, got '{detected}'.")
        return _parse_x12(raw)
    if expected_format == "edifact":
        if detected and detected != "edifact":
            raise AdapterError(f"Expected EDIFACT document, got '{detected}'.")
        return _parse_edifact(raw)
    if detected == "x12":
        return _parse_x12(raw)
    if detected == "edifact":
        return _parse_edifact(raw)
    raise AdapterError("Unrecognized EDI format: expected X12 (ISA) or EDIFACT (UNA/UNB).")


class EdiAdapter(BaseAdapter):
    """Read-only EDI adapter over allowlisted inbound folders."""

    adapter_type = "edi"

    def __init__(self, adapter_id: str, settings: EdiAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._folders: dict[str, EdiFolderSettings] = {
            folder.name: folder for folder in settings.folders
        }

    def discover_tools(self) -> list[ToolDefinition]:
        if not self._folders:
            return []

        folder_names = list(self._folders)
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_list_documents",
                description=(
                    "List inbound EDI (X12 or EDIFACT) documents from an allowlisted folder, "
                    "returning filenames and parsed transaction set metadata."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "enum": folder_names,
                            "description": "Configured inbound folder name.",
                        },
                        "transaction_set": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Optional transaction set / message filter (e.g. 850, 810, ORDERS).",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": self.settings.max_list_results,
                            "description": "Maximum number of documents to return.",
                        },
                    },
                    "required": ["folder"],
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "folders": folder_names,
                },
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_get_document",
                description=(
                    "Read and parse one inbound EDI (X12 or EDIFACT) file from an allowlisted "
                    "folder into structured JSON by transaction set."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "enum": folder_names,
                            "description": "Configured inbound folder name.",
                        },
                        "filename": {
                            "type": "string",
                            "minLength": 1,
                            "description": "File name within the allowlisted inbound folder.",
                        },
                    },
                    "required": ["folder", "filename"],
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "folders": folder_names,
                },
            ),
        ]

    def _get_folder(self, folder_name: str) -> tuple[EdiFolderSettings, Path]:
        folder = self._folders.get(folder_name)
        if folder is None:
            raise AdapterError(f"Folder '{folder_name}' is not configured in allowlist.")
        root = Path(folder.path).resolve()
        if not root.is_dir():
            raise AdapterError(
                f"Configured EDI folder '{folder.name}' does not exist or is not a directory."
            )
        return folder, root

    def _resolve_file(self, folder: EdiFolderSettings, root: Path, filename: str) -> Path:
        if "/" in filename or "\\" in filename or filename in {".", ".."}:
            raise AdapterError(
                f"Invalid filename '{filename}': subdirectories and path traversal are not allowed."
            )
        candidate = root / filename
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise AdapterError(
                f"EDI file '{filename}' in folder '{folder.name}' could not be accessed."
            ) from exc

        if not resolved.is_relative_to(root) or resolved == root:
            raise AdapterError(
                f"Access denied: '{filename}' resolves outside allowlisted folder '{folder.name}'."
            )
        if not resolved.is_file():
            raise AdapterError(
                f"EDI path '{filename}' in folder '{folder.name}' is not a regular file."
            )
        if resolved.suffix.lower() not in folder.file_extensions:
            raise AdapterError(
                f"File '{filename}' extension '{resolved.suffix}' is not allowlisted for folder '{folder.name}'."
            )
        return resolved

    def _read_and_parse(self, folder: EdiFolderSettings, file_path: Path) -> dict[str, Any]:
        try:
            size = file_path.stat().st_size
        except OSError as exc:
            raise AdapterError(
                f"Could not inspect EDI file '{file_path.name}' in folder '{folder.name}'."
            ) from exc

        if size > self.settings.max_file_bytes:
            raise AdapterError(
                f"EDI file '{file_path.name}' exceeds max_file_bytes ({size} > {self.settings.max_file_bytes})."
            )

        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            raise AdapterError(
                f"Could not read EDI file '{file_path.name}' in folder '{folder.name}'."
            ) from exc

        if folder.encoding is not None:
            try:
                raw = raw_bytes.decode(folder.encoding)
            except UnicodeDecodeError as exc:
                raise AdapterError(
                    f"Could not decode EDI file '{file_path.name}' in folder '{folder.name}' "
                    f"as {folder.encoding}."
                ) from exc
        else:
            try:
                raw = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raw = raw_bytes.decode("latin-1")

        parsed = parse_edi_document(raw, expected_format=folder.format)
        doc_sets = [tx["transaction_set"] for tx in parsed["transaction_sets"]]
        if folder.transaction_sets:
            allowed = set(folder.transaction_sets)
            filtered = [tx for tx in parsed["transaction_sets"] if tx["transaction_set"] in allowed]
            if not filtered:
                raise AdapterError(
                    f"Document '{file_path.name}' transaction sets {doc_sets} are not in allowlist "
                    f"{folder.transaction_sets}."
                )
            parsed["transaction_sets"] = filtered
        return parsed

    def _list_documents(
        self, folder_name: str, transaction_set: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        folder, root = self._get_folder(folder_name)
        max_items = min(limit or self.settings.max_list_results, self.settings.max_list_results)
        requested_tx = transaction_set.strip().upper() if transaction_set else None
        if requested_tx and folder.transaction_sets and requested_tx not in folder.transaction_sets:
            raise AdapterError(
                f"Transaction set '{requested_tx}' is not allowlisted for folder '{folder.name}'."
            )

        candidates: list[tuple[int, str, Path]] = []
        for entry in root.iterdir():
            if entry.suffix.lower() not in folder.file_extensions:
                continue
            try:
                resolved = entry.resolve(strict=True)
                st = resolved.stat()
            except OSError:
                continue
            if not resolved.is_relative_to(root) or resolved == root or not stat.S_ISREG(st.st_mode):
                continue
            candidates.append((st.st_mtime_ns, entry.name, resolved))

        candidates.sort(key=lambda item: (-item[0], item[1]))

        documents: list[dict[str, Any]] = []
        scanned = 0
        for _, filename, resolved in candidates[: self.settings.max_scan_files]:
            scanned += 1
            try:
                parsed = self._read_and_parse(folder, resolved)
            except AdapterError as exc:
                logger.debug(
                    "Skipping unreadable EDI file '%s' in folder '%s': %s",
                    filename,
                    folder.name,
                    exc,
                )
                continue

            tx_codes = [tx["transaction_set"] for tx in parsed["transaction_sets"]]
            if requested_tx and requested_tx not in tx_codes:
                continue

            documents.append(
                {
                    "filename": filename,
                    "format": parsed["format"],
                    "transaction_sets": tx_codes,
                    "control_number": parsed["interchange"].get("control_number")
                    or parsed["interchange"].get("control_reference", ""),
                }
            )
            if len(documents) >= max_items:
                break

        return {
            "folder": folder.name,
            "count": len(documents),
            "documents": documents,
            "truncated": len(candidates) > scanned and len(documents) < max_items,
        }

    def _get_document(self, folder_name: str, filename: str) -> dict[str, Any]:
        folder, root = self._get_folder(folder_name)
        file_path = self._resolve_file(folder, root, filename)
        parsed = self._read_and_parse(folder, file_path)
        return {
            "folder": folder.name,
            "filename": file_path.name,
            **parsed,
        }

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == f"{self.adapter_id}_list_documents":
            return await asyncio.to_thread(
                self._list_documents,
                arguments["folder"],
                arguments.get("transaction_set"),
                arguments.get("limit"),
            )
        if tool_name == f"{self.adapter_id}_get_document":
            return await asyncio.to_thread(
                self._get_document,
                arguments["folder"],
                arguments["filename"],
            )
        raise AdapterError(f"Unknown tool '{tool_name}'.")
