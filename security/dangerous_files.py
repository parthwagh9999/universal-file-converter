"""Static detection of dangerous file payloads without executing untrusted content.

Detects:
- Office/ODF VBA & OLE2 macros (.xlsm, .docm, .pptm, disguised OOXML, OLE2 binaries, ODF Basic/)
- Untrusted serialized data (pickle opcodes via pickletools ONLY, never pickle.load; marshal/.pyc; unsafe YAML tags)
- PDF active/dangerous actions (/JavaScript, /JS, /Launch, /OpenAction, /AA, /EmbeddedFile, hex-escaped names)
- XML External Entities (XXE), DTD/Billion Laughs bombs, and SVG <script>/event/URI payloads
  using defusedxml-grade Expat hardening.
"""

from __future__ import annotations

import io
import pickletools
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from xml.parsers import expat

from security.validation import (
    SecurityError,
    redact_path_for_log,
    sanitize_filename,
    validate_input_file,
)


class DangerousFileError(SecurityError):
    """Base exception raised when dangerous active content is detected."""


class XXEDetectedError(DangerousFileError):
    """Raised when an XML/SVG document contains a DOCTYPE, ENTITY, or XXE payload."""


class UntrustedSerializationError(DangerousFileError):
    """Raised when untrusted pickle/marshal/YAML object serialization is detected."""


class MacroDetectedError(DangerousFileError):
    """Raised when embedded VBA/ODF macros are detected."""


class DangerousPDFActionError(DangerousFileError):
    """Raised when a PDF contains JavaScript, Launch, or auto-execution actions."""


class DangerousSVGError(DangerousFileError):
    """Raised when an SVG contains <script>, event handlers, or dangerous URIs."""


class RiskLevel(str, Enum):
    SAFE = "safe"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


_RISK_ORDER = {
    RiskLevel.SAFE: 0,
    RiskLevel.LOW: 1,
    RiskLevel.MEDIUM: 2,
    RiskLevel.HIGH: 3,
    RiskLevel.CRITICAL: 4,
}


@dataclass(frozen=True)
class SecurityFinding:
    """Individual dangerous-content finding."""

    category: str
    severity: RiskLevel
    title: str
    description: str
    location: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "severity": self.severity.value,
            "title": self.title,
            "description": self.description,
            "location": self.location,
            "recommendation": self.recommendation,
        }


@dataclass
class DangerousContentReport:
    """Aggregated static inspection report for a file or byte buffer."""

    file_path: Path | None
    detected_type: str
    findings: list[SecurityFinding] = field(default_factory=list)

    @property
    def risk_level(self) -> RiskLevel:
        if not self.findings:
            return RiskLevel.SAFE
        return max((f.severity for f in self.findings), key=lambda r: _RISK_ORDER[r])

    @property
    def is_dangerous(self) -> bool:
        return _RISK_ORDER[self.risk_level] >= _RISK_ORDER[RiskLevel.MEDIUM]

    @property
    def blocked_by_default(self) -> bool:
        return _RISK_ORDER[self.risk_level] >= _RISK_ORDER[RiskLevel.HIGH]

    def to_dict(self) -> dict[str, object]:
        return {
            "file_path": redact_path_for_log(self.file_path) if self.file_path else None,
            "detected_type": self.detected_type,
            "risk_level": self.risk_level.value,
            "is_dangerous": self.is_dangerous,
            "blocked_by_default": self.blocked_by_default,
            "findings": [f.to_dict() for f in self.findings],
        }


_OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
_DANGEROUS_PICKLE_OPCODES = frozenset(
    {"GLOBAL", "STACK_GLOBAL", "REDUCE", "INST", "OBJ", "NEWOBJ", "NEWOBJ_EX", "BUILD"}
)
_DANGEROUS_PICKLE_MODULES = (
    "os",
    "posix",
    "nt",
    "subprocess",
    "builtins",
    "__builtin__",
    "sys",
    "ctypes",
    "importlib",
    "runpy",
    "marshal",
    "pickle",
    "cPickle",
    "codecs",
    "socket",
    "webbrowser",
    "shutil",
    "pty",
    "commands",
)
_YAML_UNSAFE_TAG_RE = re.compile(
    rb"!!python/(?:object|object/apply|object/new|module|name)\b"
)
_PDF_HEX_ESCAPE_RE = re.compile(rb"#([0-9A-Fa-f]{2})")
_XML_DOCTYPE_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SVG_SCRIPT_TEXT_RE = re.compile(rb"<\s*(?:[A-Za-z_][\w.-]*:)?script\b", re.IGNORECASE)
_DANGEROUS_URI_RE = re.compile(
    r"^\s*(?:javascript|vbscript|data\s*:\s*(?:text/html|application/javascript|text/javascript))\s*:",
    re.IGNORECASE,
)
_CSS_DANGEROUS_RE = re.compile(
    r"(?:expression\s*\(|javascript\s*:|vbscript\s*:|@import\s+url\s*\()",
    re.IGNORECASE,
)
_EXTERNAL_URI_RE = re.compile(r"^\s*(?:https?|ftp|file)://", re.IGNORECASE)
_EVENT_ATTR_RE = re.compile(r"^on[a-z]+$", re.IGNORECASE)


def _max_read_bytes(path: Path, limit: int = 32 * 1024 * 1024) -> bytes:
    with open(path, "rb") as f:
        return f.read(limit)


def _parse_ole2_directory_names(data: bytes) -> list[str]:
    """Read directory entry names from an OLE2 Compound Binary File safely."""
    if len(data) < 512 or not data.startswith(_OLE2_MAGIC):
        return []
    try:
        sector_shift = struct.unpack_from("<H", data, 0x1E)[0]
        if sector_shift < 9 or sector_shift > 16:
            return []
        sector_size = 1 << sector_shift
        first_dir_sector = struct.unpack_from("<I", data, 0x30)[0]
        difat = list(struct.unpack_from("<109I", data, 0x4C))
    except struct.error:
        return []

    fat_entries: list[int] = []
    for fat_sec in difat:
        if fat_sec >= 0xFFFFFFFC:
            continue
        offset = (fat_sec + 1) * sector_size
        if offset + sector_size > len(data):
            break
        count = sector_size // 4
        fat_entries.extend(struct.unpack_from(f"<{count}I", data, offset))
        if len(fat_entries) >= 65536:
            break

    names: list[str] = []
    visited: set[int] = set()
    sec = first_dir_sector
    max_sectors = 256
    while sec < 0xFFFFFFFC and len(visited) < max_sectors:
        if sec in visited:
            break
        visited.add(sec)
        offset = (sec + 1) * sector_size
        if offset + sector_size > len(data):
            break
        for entry_off in range(offset, offset + sector_size, 128):
            if entry_off + 128 > len(data):
                break
            name_len = struct.unpack_from("<H", data, entry_off + 64)[0]
            obj_type = data[entry_off + 66]
            if obj_type == 0 or name_len < 2 or name_len > 64:
                continue
            raw_name = data[entry_off : entry_off + name_len - 2]
            try:
                decoded = raw_name.decode("utf-16-le", errors="ignore").strip("\x00")
            except UnicodeDecodeError:
                continue
            if decoded:
                names.append(decoded)
        if sec < len(fat_entries):
            sec = fat_entries[sec]
        else:
            break
    return names


def _check_ole2_macros(data: bytes, findings: list[SecurityFinding]) -> None:
    names = _parse_ole2_directory_names(data)
    macro_markers = {"VBA", "_VBA_PROJECT", "_VBA_PROJECT_CUR", "MACROS", "__SRP_0", "PROJECT"}
    matched = [n for n in names if n.upper() in macro_markers]
    if matched or (b"_VBA_PROJECT" in data or b"VBA\x00" in data.decode("latin1", errors="ignore").encode("utf-16-le", errors="ignore")):
        findings.append(
            SecurityFinding(
                category="macro",
                severity=RiskLevel.HIGH,
                title="OLE2 VBA Macro Detected",
                description=(
                    "Compound binary document contains embedded VBA macro storage "
                    f"({', '.join(matched[:4]) or 'VBA stream'})."
                ),
                location="OLE2 Directory",
                recommendation="Strip macros or inspect document in a sandboxed viewer.",
            )
        )


def _check_zip_container_macros_and_payloads(
    data: bytes, filename: str, findings: list[SecurityFinding]
) -> None:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except zipfile.BadZipFile:
        return

    with zf:
        names = zf.namelist()
        lower_map = {n.lower(): n for n in names}

        for lower_name, orig_name in lower_map.items():
            base = lower_name.rsplit("/", 1)[-1]
            if base == "vbaproject.bin" or base.endswith("vbaproject.bin"):
                findings.append(
                    SecurityFinding(
                        category="macro",
                        severity=RiskLevel.HIGH,
                        title="Office VBA Macro Project Detected",
                        description=f"OOXML package contains embedded VBA macro binary '{orig_name}'.",
                        location=orig_name,
                        recommendation="Remove vbaProject.bin or convert without macros.",
                    )
                )
            elif lower_name.startswith(("basic/", "scripts/", "dialogs/")) and (
                lower_name.endswith((".xba", ".xlb", ".py", ".js", ".bsh", ".xml"))
            ):
                if "script-lc.xml" in lower_name or "dialog-lc.xml" in lower_name or lower_name.endswith((".xba", ".py", ".js")):
                    findings.append(
                        SecurityFinding(
                            category="macro",
                            severity=RiskLevel.HIGH,
                            title="ODF Embedded Script/Macro Detected",
                            description=f"OpenDocument container includes script/macro entry '{orig_name}'.",
                            location=orig_name,
                            recommendation="Strip Basic/Scripts directories before processing.",
                        )
                    )
            elif lower_name.endswith((".pkl", ".pickle")):
                try:
                    with zf.open(orig_name, "r") as pf:
                        pkl_bytes = pf.read(2 * 1024 * 1024)
                    _check_pickle_bytes(pkl_bytes, findings, location=orig_name)
                except (zipfile.BadZipFile, OSError, RuntimeError):
                    findings.append(
                        SecurityFinding(
                            category="untrusted_serialization",
                            severity=RiskLevel.HIGH,
                            title="Unreadable Embedded Pickle Entry",
                            description=f"Container holds pickle entry '{orig_name}' that could not be safely read.",
                            location=orig_name,
                            recommendation="Reject archive entries containing pickle files.",
                        )
                    )

        if "[content_types].xml" in lower_map:
            try:
                with zf.open(lower_map["[content_types].xml"], "r") as ct_fp:
                    ct_bytes = ct_fp.read(512 * 1024)
                if (b"vbaProject" in ct_bytes or b"macroEnabled" in ct_bytes) and not any(
                    f.category == "macro" for f in findings
                ):
                    findings.append(
                        SecurityFinding(
                            category="macro",
                            severity=RiskLevel.HIGH,
                            title="Macro-Enabled OOXML Content Type",
                            description="[Content_Types].xml declares macro-enabled or VBA project parts.",
                            location="[Content_Types].xml",
                            recommendation="Verify and strip macro parts before conversion.",
                        )
                    )
            except (zipfile.BadZipFile, OSError, RuntimeError):
                pass

    ext = Path(filename).suffix.lower()
    if ext in {".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm"} and not any(
        f.category == "macro" for f in findings
    ):
        findings.append(
            SecurityFinding(
                category="macro",
                severity=RiskLevel.MEDIUM,
                title="Macro-Capable Office Format",
                description=f"File uses macro-enabled Office extension '{ext}'.",
                location=sanitize_filename(filename),
                recommendation="Verify whether macros are required; prefer .docx/.xlsx/.pptx.",
            )
        )


def _looks_like_pickle(data: bytes, filename: str) -> bool:
    ext = Path(filename).suffix.lower()
    if ext in {".pkl", ".pickle", ".pck"}:
        return True
    if len(data) >= 2 and data[0] == 0x80 and 2 <= data[1] <= 5:
        return True
    # Protocol 0 ASCII pickle heuristic: starts with c / (d / ] / I and ends with '.'
    stripped = data.lstrip()
    return bool(
        stripped and stripped[:1] in (b"c", b"(", b"]", b"}") and stripped.rstrip().endswith(b".")
    )


def _check_pickle_bytes(
    data: bytes,
    findings: list[SecurityFinding],
    *,
    location: str = "",
    max_ops: int = 20_000,
) -> None:
    """Inspect a pickle stream statically via pickletools.genops (NEVER pickle.load)."""
    dangerous_ops: list[str] = []
    dangerous_refs: list[str] = []
    string_stack: list[str] = []
    valid_stream = False

    def _is_dangerous_symbol(symbol: str) -> bool:
        mod = symbol.split(".", 1)[0].split(" ", 1)[0]
        return mod in _DANGEROUS_PICKLE_MODULES or any(
            tok in symbol
            for tok in ("system", "popen", "eval", "exec", "__import__", "check_output")
        )

    try:
        for idx, (opcode, arg, _pos) in enumerate(pickletools.genops(data)):
            valid_stream = True
            if idx >= max_ops:
                break
            op_name = opcode.name
            if op_name in {
                "UNICODE",
                "BINUNICODE",
                "SHORT_BINUNICODE",
                "BINUNICODE8",
                "STRING",
                "BINSTRING",
                "SHORT_BINSTRING",
            } and isinstance(arg, str):
                string_stack.append(arg)
                if len(string_stack) > 64:
                    string_stack.pop(0)
            elif op_name in _DANGEROUS_PICKLE_OPCODES:
                dangerous_ops.append(op_name)
                if op_name == "STACK_GLOBAL" and len(string_stack) >= 2:
                    attr = string_stack.pop()
                    mod = string_stack.pop()
                    combined = f"{mod}.{attr}"
                    if _is_dangerous_symbol(combined):
                        dangerous_refs.append(combined)
                elif isinstance(arg, str) and _is_dangerous_symbol(arg):
                    dangerous_refs.append(arg)
    except (ValueError, struct.error, IndexError, KeyError, UnicodeDecodeError):
        # Malformed or truncated pickle still flagged if it looked like pickle.
        valid_stream = True

    if dangerous_refs:
        findings.append(
            SecurityFinding(
                category="untrusted_serialization",
                severity=RiskLevel.CRITICAL,
                title="Malicious/Executable Pickle RCE Gadget Detected",
                description=(
                    "Static opcode disassembly detected executable pickle gadgets referencing: "
                    f"{', '.join(sorted(set(dangerous_refs))[:6])}. Never executed."
                ),
                location=location or "pickle stream",
                recommendation="Reject untrusted pickle files; never call pickle.load().",
            )
        )
    elif dangerous_ops or valid_stream:
        severity = RiskLevel.HIGH if dangerous_ops else RiskLevel.MEDIUM
        findings.append(
            SecurityFinding(
                category="untrusted_serialization",
                severity=severity,
                title="Untrusted Python Pickle Stream Detected",
                description=(
                    "Pickle serialization stream detected"
                    + (
                        f" with object-construction opcodes ({', '.join(sorted(set(dangerous_ops))[:6])})."
                        if dangerous_ops
                        else "."
                    )
                ),
                location=location or "pickle stream",
                recommendation="Inspect metadata only; never deserialize untrusted pickle streams.",
            )
        )


def _check_marshal_or_pyc(data: bytes, filename: str, findings: list[SecurityFinding]) -> None:
    ext = Path(filename).suffix.lower()
    is_pyc = len(data) >= 16 and data[2:4] == b"\r\n" and ext == ".pyc"
    if ext in {".pyc", ".pyo", ".marshal"} or is_pyc:
        findings.append(
            SecurityFinding(
                category="untrusted_serialization",
                severity=RiskLevel.HIGH,
                title="Untrusted Python Marshal/Bytecode File Detected",
                description=f"File appears to contain Python marshal/bytecode ({ext or 'pyc header'}).",
                location=sanitize_filename(filename),
                recommendation="Do not call marshal.loads() or execute untrusted bytecode.",
            )
        )


def _check_yaml_unsafe_tags(data: bytes, filename: str, findings: list[SecurityFinding]) -> None:
    ext = Path(filename).suffix.lower()
    if ext not in {".yml", ".yaml", ""}:
        return
    matches = _YAML_UNSAFE_TAG_RE.findall(data)
    if matches:
        decoded = sorted({m.decode("ascii", errors="replace") for m in matches})
        findings.append(
            SecurityFinding(
                category="untrusted_serialization",
                severity=RiskLevel.CRITICAL,
                title="Unsafe YAML Python Object Tag Detected",
                description=f"YAML contains unsafe deserialization tags: {', '.join(decoded[:5])}.",
                location=sanitize_filename(filename),
                recommendation="Use yaml.safe_load() and reject !!python/* tags.",
            )
        )


def _unescape_pdf_names(data: bytes) -> bytes:
    """Decode PDF hex name escapes like #4a -> J so obfuscated action names are caught."""
    return _PDF_HEX_ESCAPE_RE.sub(lambda m: bytes.fromhex(m.group(1).decode("ascii")), data)


def _check_pdf_dangerous_actions(data: bytes, findings: list[SecurityFinding]) -> None:
    normalized = _unescape_pdf_names(data)

    checks = (
        (
            re.compile(rb"/(?:JavaScript|JS)\b"),
            RiskLevel.CRITICAL,
            "PDF JavaScript Action Detected",
            "PDF contains embedded JavaScript (/JS or /JavaScript).",
        ),
        (
            re.compile(rb"/Launch\b"),
            RiskLevel.CRITICAL,
            "PDF Launch Action Detected",
            "PDF contains a /Launch action capable of invoking external programs.",
        ),
        (
            re.compile(rb"/(?:OpenAction|AA)\b"),
            RiskLevel.HIGH,
            "PDF Automatic Trigger Action Detected",
            "PDF contains /OpenAction or /AA automatic trigger actions.",
        ),
        (
            re.compile(rb"/(?:SubmitForm|ImportData|GoToR|GoToE|RichMedia)\b"),
            RiskLevel.MEDIUM,
            "PDF External/Interactive Action Detected",
            "PDF contains external form submission, remote GoTo, or RichMedia action.",
        ),
    )

    for pattern, severity, title, desc in checks:
        if pattern.search(normalized):
            findings.append(
                SecurityFinding(
                    category="pdf_action",
                    severity=severity,
                    title=title,
                    description=desc,
                    location="PDF dictionary",
                    recommendation="Strip active actions/JavaScript with pikepdf before viewing or converting.",
                )
            )


def _parse_xml_hardened_expat(xml_bytes: bytes) -> ET.Element:
    """Parse XML strictly rejecting DOCTYPE, ENTITY declarations, and external entities.

    Provides defusedxml-grade protection in pure stdlib Expat (and also delegates
    to defusedxml if installed for defense in depth).
    """
    if _XML_DOCTYPE_RE.search(xml_bytes):
        raise XXEDetectedError(
            "XML DOCTYPE/ENTITY declarations are forbidden to prevent XXE and entity expansion attacks."
        )

    parser = expat.ParserCreate()

    def _forbid_dtd(*_args: object, **_kwargs: object) -> None:
        raise XXEDetectedError("XML DTD declaration rejected (XXE defense).")

    def _forbid_entity(*_args: object, **_kwargs: object) -> None:
        raise XXEDetectedError("XML ENTITY declaration rejected (XXE/entity-bomb defense).")

    def _forbid_external(*_args: object, **_kwargs: object) -> int:
        raise XXEDetectedError("XML external entity reference rejected (XXE defense).")

    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_entity
    parser.UnparsedEntityDeclHandler = _forbid_entity
    parser.NotationDeclHandler = _forbid_entity
    parser.AttlistDeclHandler = _forbid_dtd
    parser.ExternalEntityRefHandler = _forbid_external

    # Validate stream via hardened Expat first.
    try:
        parser.Parse(xml_bytes, True)
    except XXEDetectedError:
        raise
    except expat.ExpatError as exc:
        raise DangerousSVGError(f"Malformed XML/SVG document: {exc}") from exc

    # Build ElementTree safely (optionally via defusedxml if present).
    try:
        import defusedxml.ElementTree as DefusedET  # type: ignore

        return DefusedET.fromstring(xml_bytes)
    except ImportError:
        return ET.fromstring(xml_bytes)


def parse_xml_safely(xml_data: bytes | str) -> ET.Element:
    """Safely parse XML or SVG bytes/string with XXE and entity-bomb protections."""
    raw = xml_data.encode("utf-8") if isinstance(xml_data, str) else xml_data
    return _parse_xml_hardened_expat(raw)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[-1].lower()
    return tag.lower()


def _check_xml_and_svg(
    data: bytes, filename: str, findings: list[SecurityFinding]
) -> None:
    ext = Path(filename).suffix.lower()
    stripped = data.lstrip()
    looks_xml = (
        ext in {".svg", ".svgz", ".xml", ".xhtml", ".xsl", ".xslt", ".kml", ".ttml"}
        or stripped.startswith(b"<")
    )
    if not looks_xml:
        return

    if _XML_DOCTYPE_RE.search(data):
        findings.append(
            SecurityFinding(
                category="xxe",
                severity=RiskLevel.CRITICAL,
                title="XML DOCTYPE/ENTITY Declaration (XXE/Entity Bomb Risk)",
                description="Document declares <!DOCTYPE> or <!ENTITY>, which is blocked to prevent XXE and Billion Laughs.",
                location=sanitize_filename(filename) or "XML prolog",
                recommendation="Reject or strip DOCTYPE and ENTITY declarations before parsing.",
            )
        )

    if _SVG_SCRIPT_TEXT_RE.search(data):
        findings.append(
            SecurityFinding(
                category="svg_script",
                severity=RiskLevel.CRITICAL,
                title="SVG/XML Embedded <script> Tag Detected",
                description="Document contains an embedded <script> element.",
                location=sanitize_filename(filename) or "XML body",
                recommendation="Strip all <script> tags before rendering or converting SVG.",
            )
        )

    # Attempt hardened XML tree inspection if no DOCTYPE blocked it.
    if not _XML_DOCTYPE_RE.search(data):
        try:
            root = _parse_xml_hardened_expat(data)
        except XXEDetectedError as exc:
            findings.append(
                SecurityFinding(
                    category="xxe",
                    severity=RiskLevel.CRITICAL,
                    title="XXE Payload Rejected",
                    description=str(exc),
                    location=sanitize_filename(filename) or "XML",
                    recommendation="Reject document with external entities.",
                )
            )
            return
        except DangerousSVGError:
            return

        is_svg = _local_tag(root.tag) == "svg" or ext in {".svg", ".svgz"}
        if is_svg:
            for elem in root.iter():
                tag_name = _local_tag(elem.tag)
                if tag_name in {"iframe", "object", "embed", "applet"}:
                    findings.append(
                        SecurityFinding(
                            category="svg_script",
                            severity=RiskLevel.HIGH,
                            title=f"Dangerous Embedded Element <{tag_name}> in SVG",
                            description=f"SVG contains active/embedded <{tag_name}> element.",
                            location=f"<{tag_name}>",
                            recommendation="Remove active embedded HTML/plugin elements from SVG.",
                        )
                    )
                for attr_key, attr_val in elem.attrib.items():
                    attr_local = _local_tag(attr_key)
                    if _EVENT_ATTR_RE.match(attr_local):
                        findings.append(
                            SecurityFinding(
                                category="svg_script",
                                severity=RiskLevel.HIGH,
                                title=f"SVG Inline Event Handler '{attr_local}' Detected",
                                description=f"Element <{tag_name}> defines event handler attribute '{attr_local}'.",
                                location=f"<{tag_name} {attr_local}=...>",
                                recommendation="Strip all on* event attributes from SVG.",
                            )
                        )
                    if attr_local in {"href", "src", "action", "formaction"}:
                        if _DANGEROUS_URI_RE.match(attr_val):
                            findings.append(
                                SecurityFinding(
                                    category="svg_script",
                                    severity=RiskLevel.CRITICAL,
                                    title="SVG Executable URI Scheme Detected",
                                    description=f"Attribute '{attr_local}' uses a javascript:/vbscript:/executable data URI.",
                                    location=f"<{tag_name} {attr_local}>",
                                    recommendation="Remove executable URI schemes from SVG attributes.",
                                )
                            )
                        elif _EXTERNAL_URI_RE.match(attr_val):
                            findings.append(
                                SecurityFinding(
                                    category="svg_external_ref",
                                    severity=RiskLevel.MEDIUM,
                                    title="SVG External Resource Reference Detected",
                                    description=f"Attribute '{attr_local}' references an external network/file URI.",
                                    location=f"<{tag_name} {attr_local}>",
                                    recommendation="Disable remote resource fetching to prevent SSRF/tracking.",
                                )
                            )
                    if attr_local == "style" and _CSS_DANGEROUS_RE.search(attr_val):
                        findings.append(
                            SecurityFinding(
                                category="svg_script",
                                severity=RiskLevel.HIGH,
                                title="SVG Dangerous CSS Style Expression Detected",
                                description="Inline style contains javascript:, expression(), or @import url().",
                                location=f"<{tag_name} style=...>",
                                recommendation="Sanitize SVG CSS properties.",
                            )
                        )


def _raise_for_findings(report: DangerousContentReport) -> None:
    if not report.findings:
        return
    top = max(report.findings, key=lambda f: _RISK_ORDER[f.severity])
    if top.category == "xxe":
        raise XXEDetectedError(top.description)
    if top.category == "svg_script":
        raise DangerousSVGError(top.description)
    if top.category == "untrusted_serialization":
        raise UntrustedSerializationError(top.description)
    if top.category == "macro":
        raise MacroDetectedError(top.description)
    if top.category == "pdf_action":
        raise DangerousPDFActionError(top.description)
    raise DangerousFileError(top.description)


def inspect_dangerous_bytes(
    data: bytes,
    *,
    filename: str = "",
    file_path: Path | None = None,
    raise_on_dangerous: bool = False,
) -> DangerousContentReport:
    """Inspect raw bytes for macros, pickle/marshal RCE, PDF actions, XXE, and SVG scripts."""
    findings: list[SecurityFinding] = []
    ext = Path(filename).suffix.lower()
    detected_type = ext.lstrip(".") or "binary"

    if data.startswith(_OLE2_MAGIC):
        detected_type = "ole2"
        _check_ole2_macros(data, findings)
    elif data.startswith(b"PK\x03\x04"):
        detected_type = "zip_container"
        _check_zip_container_macros_and_payloads(data, filename, findings)
    elif data.lstrip().startswith(b"%PDF-") or ext == ".pdf":
        detected_type = "pdf"
        _check_pdf_dangerous_actions(data, findings)
    elif _looks_like_pickle(data, filename):
        detected_type = "pickle"
        _check_pickle_bytes(data, findings)
    elif ext in {".pyc", ".pyo", ".marshal"} or (len(data) >= 16 and data[2:4] == b"\r\n" and ext == ".pyc"):
        detected_type = "marshal"
        _check_marshal_or_pyc(data, filename, findings)
    elif ext in {".svg", ".svgz", ".xml", ".xhtml", ".xsl", ".xslt"} or data.lstrip().startswith(b"<"):
        detected_type = "svg" if ext in {".svg", ".svgz"} or b"<svg" in data[:2048].lower() else "xml"
        _check_xml_and_svg(data, filename, findings)
    else:
        _check_yaml_unsafe_tags(data, filename, findings)

    report = DangerousContentReport(
        file_path=file_path,
        detected_type=detected_type,
        findings=findings,
    )
    if raise_on_dangerous and report.is_dangerous:
        _raise_for_findings(report)
    return report


def inspect_dangerous_file(
    path: str | Path,
    *,
    max_scan_bytes: int = 32 * 1024 * 1024,
    raise_on_dangerous: bool = False,
) -> DangerousContentReport:
    """Safely read and statically inspect a file for dangerous active content.

    Never executes macros, pickle.load, marshal.loads, PDF scripts, or XML entities.
    """
    validated = validate_input_file(path, allow_symlinks=False)
    data = _max_read_bytes(validated, limit=max_scan_bytes)
    return inspect_dangerous_bytes(
        data,
        filename=validated.name,
        file_path=validated,
        raise_on_dangerous=raise_on_dangerous,
    )
