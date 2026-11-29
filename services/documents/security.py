"""Untrusted-document inspection performed before any Office/PDF parser runs."""

from __future__ import annotations

import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from .errors import DocumentSecurityError, DocumentValidationError

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF_MIME = "application/pdf"
SUPPORTED_MIMES = {DOCX_MIME, PPTX_MIME, XLSX_MIME, PDF_MIME}


@dataclass(frozen=True, slots=True)
class SecurityLimits:
    max_bytes: int = 50 * 1024 * 1024
    max_uncompressed_bytes: int = 200 * 1024 * 1024
    max_zip_entries: int = 2048
    max_compression_ratio: int = 200
    max_xml_bytes: int = 4 * 1024 * 1024


def _reject(message: str, code: str = "DOCUMENT_SECURITY_REJECTED") -> None:
    raise DocumentSecurityError(message, code=code)


def inspect_ooxml(data: bytes, limits: SecurityLimits) -> str:
    """Inspect ZIP and active-content relationships, returning the sniffed MIME."""

    if not isinstance(data, bytes) or not data:
        raise DocumentValidationError("Document is empty", code="DOCUMENT_EMPTY")
    if len(data) > limits.max_bytes:
        _reject("Document exceeds the compressed byte limit", "DOCUMENT_TOO_LARGE")
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > limits.max_zip_entries:
                _reject("OOXML contains too many ZIP entries", "ZIP_ENTRY_LIMIT")
            total = 0
            names: set[str] = set()
            for info in infos:
                name = info.filename
                lower = name.lower()
                if name in names:
                    _reject("Duplicate OOXML ZIP member", "ZIP_DUPLICATE_MEMBER")
                names.add(name)
                if (
                    not name
                    or "\x00" in name
                    or "\\" in name
                    or name.startswith("/")
                    or ":" in name
                    or any(part in ("..", ".") for part in name.split("/"))
                ):
                    _reject(f"Unsafe OOXML ZIP member path: {name!r}", "ZIP_PATH_TRAVERSAL")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_IFMT(mode) == stat.S_IFLNK:
                    _reject("Symbolic links are not allowed in OOXML", "ZIP_SYMLINK_REJECTED")
                if info.flag_bits & 0x1:
                    _reject("Encrypted OOXML members are not supported", "ENCRYPTED_DOCUMENT_REJECTED")
                total += info.file_size
                if info.file_size > limits.max_uncompressed_bytes or total > limits.max_uncompressed_bytes:
                    _reject("OOXML expands beyond the byte limit", "ZIP_BOMB_REJECTED")
                if info.file_size > 1024 * 1024:
                    compressed = max(info.compress_size, 1)
                    if info.file_size / compressed > limits.max_compression_ratio:
                        _reject("Suspicious OOXML compression ratio", "ZIP_BOMB_REJECTED")
                if any(token in lower for token in ("vbaproject", "activex", "/macros/")):
                    _reject("Macro/ActiveX content is not allowed", "MACRO_REJECTED")
                if lower.endswith(".rels") or lower == "[content_types].xml":
                    if info.file_size > limits.max_xml_bytes:
                        _reject("OOXML relationship XML is too large", "XML_LIMIT_REJECTED")
                    xml = archive.read(info)
                    if b"<!DOCTYPE" in xml.upper():
                        _reject("DTD is not allowed in OOXML relationships", "XML_DTD_REJECTED")
                    if lower == "[content_types].xml":
                        if b"macroenabled" in xml.lower() or b"vbaproject" in xml.lower():
                            _reject("Macro-enabled OOXML is not allowed", "MACRO_REJECTED")
                    else:
                        _inspect_relationships(xml)
            names_lower = {name.lower() for name in names}
            if "word/document.xml" in names_lower:
                return DOCX_MIME
            if "ppt/presentation.xml" in names_lower:
                return PPTX_MIME
            if "xl/workbook.xml" in names_lower:
                return XLSX_MIME
            _reject("ZIP is not a supported DOCX/PPTX/XLSX document", "DOCUMENT_TYPE_UNSUPPORTED")
    except zipfile.BadZipFile as exc:
        raise DocumentValidationError("Invalid OOXML ZIP container", code="DOCUMENT_ZIP_INVALID") from exc
    raise AssertionError("unreachable")


def _inspect_relationships(xml: bytes) -> None:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise DocumentValidationError("Malformed OOXML relationships", code="DOCUMENT_XML_INVALID") from exc
    for relationship in root.iter():
        if not relationship.tag.endswith("Relationship"):
            continue
        rel_type = relationship.attrib.get("Type", "").lower()
        target_mode = relationship.attrib.get("TargetMode", "").lower()
        if target_mode == "external" or "externallink" in rel_type:
            _reject("External OOXML relationships are not allowed", "EXTERNAL_LINK_REJECTED")
        if "oleobject" in rel_type or "attachedtemplate" in rel_type or "dde" in rel_type:
            _reject("OLE/template/DDE relationships are not allowed", "ACTIVE_LINK_REJECTED")


def sniff_media_type(data: bytes, limits: SecurityLimits) -> str:
    if data.startswith(b"%PDF-"):
        return PDF_MIME
    return inspect_ooxml(data, limits)


_FORMULA_DENY = re.compile(
    r"(?:\bDDE\s*\(|\bDDEAUTO\b|\bWEBSERVICE\s*\(|\bRTD\s*\(|_xll\.|"
    r"\bcmd\s*\||\bpowershell\b|\bEXEC\s*\(|https?\s*:|file\s*:|\\\\|\[[^\]]+\])",
    re.IGNORECASE,
)
_SAFE_FUNCTIONS = {"SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "ROUND", "ABS"}
#: ``\w`` is Unicode-aware on purpose: the product generates sheets named in
#: Chinese, and the sheet reference ``=COUNTA('验收'!A:A)-1`` is legitimate local
#: arithmetic. Rejecting CJK sheet names made every Chinese-named workbook fail
#: (found on VM202). Bracket/external refs, DDE, cmd| and URLs stay blocked by
#: ``_FORMULA_DENY`` above, and the quoting/backslash vectors are still not allowed.
_SAFE_FORMULA_CHARS = re.compile(r"^=[\w .,:!$'()+*/^%-]+$")


def reject_dangerous_formula(formula: str) -> None:
    if len(formula) > 1024 or _FORMULA_DENY.search(formula):
        _reject("Dangerous or external spreadsheet formula", "FORMULA_REJECTED")
    if formula.lstrip().lower().startswith(("=cmd", "=+cmd", "=-cmd", "=@cmd")):
        _reject("Command spreadsheet formula", "FORMULA_REJECTED")


def validate_generation_formula(formula: str) -> None:
    """Restrict caller-supplied formulas to local, simple arithmetic functions."""

    reject_dangerous_formula(formula)
    if not formula.startswith("=") or not _SAFE_FORMULA_CHARS.fullmatch(formula):
        _reject("Formula contains unsupported active syntax", "FORMULA_REJECTED")
    for function in re.findall(r"\b([A-Za-z_][A-Za-z0-9_.]*)\s*\(", formula):
        if function.upper() not in _SAFE_FUNCTIONS:
            _reject(f"Formula function is not allowlisted: {function}", "FORMULA_REJECTED")


def reject_pdf_active_content(reader: Any) -> None:
    """Walk the PDF object graph and reject script, launch and external actions.

    ``/OpenAction`` and ``/AA`` are *containers*: LibreOffice (and Word) legitimately
    put a ``/S /GoTo`` view instruction there to say "open on page 1", which is not
    active content. Rejecting the container outright made every real Office→PDF
    conversion fail its own validator (found on VM202 once soffice was installed).
    So the rule is about the action *type*: any action dictionary declaring script /
    launch / external navigation is rejected wherever it lives, while a plain page
    view action is allowed. The other keys in ``active_keys`` stay unconditionally
    rejected — those cannot be benign in a document we generate or convert.
    """
    active_keys = {
        "/JavaScript",
        "/JS",
        "/Launch",
        "/SubmitForm",
        "/GoToR",
        "/GoToE",
        "/RichMedia",
        "/XFA",
        "/URI",
        "/EmbeddedFile",
    }
    #: ``/S`` values that always mean "this document does something active".
    dangerous_action_types = {
        "/JavaScript",
        "/Launch",
        "/SubmitForm",
        "/GoToR",
        "/GoToE",
        "/ImportData",
        "/Rendition",
        "/RichMediaExecute",
    }
    seen: set[int] = set()
    budget = [20000]

    def walk(value: Any) -> None:
        budget[0] -= 1
        if budget[0] < 0:
            _reject("PDF object graph is too large", "PDF_OBJECT_LIMIT")
        if hasattr(value, "get_object") and not isinstance(value, (dict, list, tuple)):
            indirect_id = getattr(value, "idnum", None)
            if indirect_id is not None:
                if indirect_id in seen:
                    return
                seen.add(indirect_id)
            value = value.get_object()
        if isinstance(value, dict):
            action_type = value.get("/S")
            if action_type is not None and str(action_type) in dangerous_action_types:
                _reject(f"Active PDF action is not allowed: {action_type}",
                        "PDF_ACTIVE_CONTENT_REJECTED")
            for key, item in value.items():
                if str(key) in active_keys:
                    _reject(f"Active PDF content is not allowed: {key}", "PDF_ACTIVE_CONTENT_REJECTED")
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(reader.trailer["/Root"])
