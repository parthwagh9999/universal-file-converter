"""Database and personal-information/mail exchange conversion engine.

Supports:
- SQLite databases: DB, SQLITE, SQLITE3, DB3 <-> SQL dump/import, plus table export/import
  with CSV, TSV, JSON, JSONL, NDJSON, XLSX, PARQUET, YAML, HTML, MD.
- Contacts: VCF (vCard 2.1/3.0/4.0 pure-Python RFC parser/writer) <-> CSV, JSON, JSONL, XLSX, YAML, HTML, MD, TXT.
- Calendars: ICS (iCalendar RFC 5545 via `icalendar` + pure-Python fallback) <-> CSV, JSON, JSONL, XLSX, YAML, HTML, MD, TXT.
- Mail: EML (RFC 5322 via `email`) <-> MBOX (`mailbox.mbox`) -> JSON, JSONL, CSV, XLSX, HTML, MD, TXT.
"""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import html
import io
import json
import mailbox
import os
import re
import shutil
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import openpyxl
import pandas as pd
import yaml

from security.validation import sanitize_filename, validate_input_file, validate_output_path

try:
    import icalendar
except ImportError:  # pragma: no cover
    icalendar = None  # type: ignore[assignment]

try:
    import pyarrow as pa
    import pyarrow.parquet as pa_parquet
except ImportError:  # pragma: no cover
    pa = None  # type: ignore[assignment]
    pa_parquet = None  # type: ignore[assignment]


ProgressCB = Callable[[float, str], None]

SQLITE_EXTS: frozenset[str] = frozenset({"db", "sqlite", "sqlite3", "db3"})
EXCHANGE_EXTS: frozenset[str] = frozenset({"sql", "vcf", "ics", "eml", "mbox"})


@dataclass
class DatabaseInspectionInfo:
    ext: str
    tables: list[str] = field(default_factory=list)
    row_counts: dict[str, int] = field(default_factory=dict)
    record_count: int | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class DatabaseConversionSummary:
    source_ext: str
    target_ext: str
    engine_used: str
    record_count: int = 0
    tables: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Database/exchange conversion cancelled by user.")


def _safe_identifier(name: str, fallback: str = "table_1") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", str(name).strip())
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"t_{cleaned}" if cleaned else fallback
    return cleaned


def _json_safe(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        if isinstance(val, float) and val != val:
            return None
        return val
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, (dt.datetime, dt.date, dt.time)):
        return val.isoformat()
    if isinstance(val, (list, tuple)):
        return [_json_safe(x) for x in val]
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    return str(val)


# ---------------------------------------------------------------------------
# SQLite & SQL Dump/Import
# ---------------------------------------------------------------------------

def _sqlite_list_tables(conn: sqlite3.Connection) -> list[str]:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [row[0] for row in cur.fetchall()]


def _sqlite_dump_sql(db_path: Path) -> str:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return "\n".join(conn.iterdump()) + "\n"
    finally:
        conn.close()


def _sqlite_read_tables(db_path: Path, table_filter: str | None = None) -> dict[str, pd.DataFrame]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = _sqlite_list_tables(conn)
        if table_filter and table_filter in tables:
            tables = [table_filter]
        result: dict[str, pd.DataFrame] = {}
        for tbl in tables:
            quoted = '"' + tbl.replace('"', '""') + '"'
            result[tbl] = pd.read_sql_query(f"SELECT * FROM {quoted}", conn)
        return result
    finally:
        conn.close()


def _sql_to_sqlite_file(sql_text: str, out_db: Path) -> list[str]:
    if out_db.exists():
        out_db.unlink()
    conn = sqlite3.connect(str(out_db))
    try:
        conn.executescript(sql_text)
        conn.commit()
        return _sqlite_list_tables(conn)
    finally:
        conn.close()


def _dataframe_to_sqlite_file(
    tables: dict[str, pd.DataFrame],
    out_db: Path,
) -> list[str]:
    if out_db.exists():
        out_db.unlink()
    conn = sqlite3.connect(str(out_db))
    try:
        created: list[str] = []
        for raw_name, df in tables.items():
            tbl = _safe_identifier(raw_name)
            df.to_sql(tbl, conn, if_exists="replace", index=False)
            created.append(tbl)
        conn.commit()
        return created
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# vCard (.vcf) RFC 2426 / 6350 pure-Python parser & writer
# ---------------------------------------------------------------------------

def _unfold_ical_lines(text: str) -> list[str]:
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded: list[str] = []
    for line in raw_lines:
        if (line.startswith(" ") or line.startswith("\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def _unescape_vcard_val(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _escape_vcard_val(val: str) -> str:
    return (
        str(val)
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def parse_vcf(text: str) -> list[dict[str, Any]]:
    """Parse one or more vCard contacts from a VCF string."""
    contacts: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in _unfold_ical_lines(text):
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VCARD":
            current = {"emails": [], "phones": [], "addresses": []}
            continue
        if upper == "END:VCARD":
            if current is not None:
                contacts.append(
                    {
                        "fn": current.get("fn", ""),
                        "n": current.get("n", ""),
                        "org": current.get("org", ""),
                        "title": current.get("title", ""),
                        "email": "; ".join(current["emails"]),
                        "tel": "; ".join(current["phones"]),
                        "adr": "; ".join(current["addresses"]),
                        "url": current.get("url", ""),
                        "note": current.get("note", ""),
                        "version": current.get("version", "3.0"),
                    }
                )
            current = None
            continue
        if current is None or ":" not in stripped:
            continue

        prop_part, val_part = stripped.split(":", 1)
        prop_name = prop_part.split(";", 1)[0].split(".", 1)[-1].upper()
        val = _unescape_vcard_val(val_part.strip())

        if prop_name == "FN":
            current["fn"] = val
        elif prop_name == "N":
            current["n"] = val.replace(";", " ").strip()
        elif prop_name == "ORG":
            current["org"] = val.replace(";", ", ").strip(", ")
        elif prop_name == "TITLE":
            current["title"] = val
        elif prop_name == "EMAIL":
            if val:
                current["emails"].append(val)
        elif prop_name == "TEL":
            if val:
                current["phones"].append(val)
        elif prop_name == "ADR":
            clean_adr = ", ".join(p.strip() for p in val.split(";") if p.strip())
            if clean_adr:
                current["addresses"].append(clean_adr)
        elif prop_name == "URL":
            current["url"] = val
        elif prop_name == "NOTE":
            current["note"] = val
        elif prop_name == "VERSION":
            current["version"] = val
    return contacts


def write_vcf(records: list[dict[str, Any]]) -> str:
    """Serialize contact dicts into RFC 6350 vCard 3.0 text."""
    blocks: list[str] = []
    for rec in records:
        lower_rec = {str(k).lower(): v for k, v in rec.items() if v is not None and str(v).strip() != ""}
        fn = str(lower_rec.get("fn") or lower_rec.get("name") or lower_rec.get("full_name") or "Contact")
        lines = ["BEGIN:VCARD", f"VERSION:{lower_rec.get('version', '3.0')}", f"FN:{_escape_vcard_val(fn)}"]
        if "n" in lower_rec:
            lines.append(f"N:{_escape_vcard_val(str(lower_rec['n']))}")
        else:
            parts = fn.split(None, 1)
            last = parts[1] if len(parts) > 1 else ""
            first = parts[0] if parts else fn
            lines.append(f"N:{_escape_vcard_val(last)};{_escape_vcard_val(first)};;;")
        if "org" in lower_rec or "organization" in lower_rec:
            lines.append(f"ORG:{_escape_vcard_val(str(lower_rec.get('org') or lower_rec.get('organization')))}")
        if "title" in lower_rec:
            lines.append(f"TITLE:{_escape_vcard_val(str(lower_rec['title']))}")
        email_raw = str(lower_rec.get("email") or lower_rec.get("emails") or "")
        for em in [e.strip() for e in re.split(r"[;,]", email_raw) if e.strip()]:
            lines.append(f"EMAIL;TYPE=INTERNET:{em}")
        tel_raw = str(lower_rec.get("tel") or lower_rec.get("phone") or lower_rec.get("phones") or "")
        for ph in [p.strip() for p in re.split(r"[;,]", tel_raw) if p.strip()]:
            lines.append(f"TEL;TYPE=CELL:{ph}")
        if "adr" in lower_rec or "address" in lower_rec:
            adr = str(lower_rec.get("adr") or lower_rec.get("address"))
            lines.append(f"ADR:;;{_escape_vcard_val(adr)};;;;")
        if "url" in lower_rec:
            lines.append(f"URL:{str(lower_rec['url']).strip()}")
        if "note" in lower_rec:
            lines.append(f"NOTE:{_escape_vcard_val(str(lower_rec['note']))}")
        lines.append("END:VCARD")
        blocks.append("\r\n".join(lines))
    return "\r\n".join(blocks) + ("\r\n" if blocks else "")


# ---------------------------------------------------------------------------
# iCalendar (.ics) RFC 5545 parser & writer
# ---------------------------------------------------------------------------

def parse_ics(text: str) -> list[dict[str, Any]]:
    """Parse VEVENT/VTODO/VJOURNAL entries from an ICS calendar string."""
    if icalendar is not None:
        cal = icalendar.Calendar.from_ical(text)
        events: list[dict[str, Any]] = []
        for comp in cal.walk():
            if comp.name not in ("VEVENT", "VTODO", "VJOURNAL"):
                continue
            dtstart = comp.get("dtstart")
            dtend = comp.get("dtend")
            events.append(
                {
                    "type": comp.name,
                    "uid": str(comp.get("uid", "")),
                    "summary": str(comp.get("summary", "")),
                    "dtstart": _json_safe(dtstart.dt) if dtstart is not None else "",
                    "dtend": _json_safe(dtend.dt) if dtend is not None else "",
                    "location": str(comp.get("location", "")),
                    "description": str(comp.get("description", "")),
                    "status": str(comp.get("status", "")),
                }
            )
        return events

    # Pure-Python fallback
    events = []
    cur: dict[str, Any] | None = None
    for line in _unfold_ical_lines(text):
        s = line.strip()
        if s.upper() in ("BEGIN:VEVENT", "BEGIN:VTODO", "BEGIN:VJOURNAL"):
            cur = {"type": s.split(":", 1)[1].upper()}
            continue
        if s.upper() in ("END:VEVENT", "END:VTODO", "END:VJOURNAL"):
            if cur is not None:
                events.append(cur)
            cur = None
            continue
        if cur is not None and ":" in s:
            k, v = s.split(":", 1)
            prop = k.split(";", 1)[0].lower()
            cur[prop] = _unescape_vcard_val(v)
    return events


def write_ics(records: list[dict[str, Any]]) -> str:
    """Serialize event dicts into RFC 5545 iCalendar text."""
    if icalendar is not None:
        cal = icalendar.Calendar()
        cal.add("prodid", "-//Universal File Converter//EN")
        cal.add("version", "2.0")
        for rec in records:
            lower = {str(k).lower(): v for k, v in rec.items() if v is not None and str(v).strip() != ""}
            ev = icalendar.Event()
            ev.add("uid", str(lower.get("uid") or f"{uuid.uuid4()}@ufc.local"))
            ev.add("summary", str(lower.get("summary") or lower.get("title") or "Event"))
            if "dtstart" in lower:
                try:
                    dt_val = dt.datetime.fromisoformat(str(lower["dtstart"]).replace("Z", "+00:00"))
                    ev.add("dtstart", dt_val)
                except ValueError:
                    ev.add("dtstart", dt.date.today())
            else:
                ev.add("dtstart", dt.datetime.now(dt.timezone.utc))
            if "dtend" in lower:
                try:
                    dt_val = dt.datetime.fromisoformat(str(lower["dtend"]).replace("Z", "+00:00"))
                    ev.add("dtend", dt_val)
                except ValueError:
                    pass
            if "location" in lower:
                ev.add("location", str(lower["location"]))
            if "description" in lower:
                ev.add("description", str(lower["description"]))
            if "status" in lower:
                ev.add("status", str(lower["status"]))
            cal.add_component(ev)
        return cal.to_ical().decode("utf-8")

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Universal File Converter//EN"]
    for rec in records:
        lower = {str(k).lower(): v for k, v in rec.items() if v is not None}
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{lower.get('uid') or uuid.uuid4()}@ufc.local",
                f"SUMMARY:{_escape_vcard_val(str(lower.get('summary', 'Event')))}",
                f"DTSTART:{str(lower.get('dtstart', '20260101T000000Z')).replace('-', '').replace(':', '')}",
            ]
        )
        if lower.get("location"):
            lines.append(f"LOCATION:{_escape_vcard_val(str(lower['location']))}")
        if lower.get("description"):
            lines.append(f"DESCRIPTION:{_escape_vcard_val(str(lower['description']))}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------
# Email (.eml) & Mailbox (.mbox) pure-Python parsers & writers
# ---------------------------------------------------------------------------

def _extract_email_record(msg: email.message.Message, index: int = 0) -> dict[str, Any]:
    body_text = ""
    body_html = ""
    attachments: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            cdisp = str(part.get_content_disposition() or "").lower()
            ctype = str(part.get_content_type() or "").lower()
            fname = part.get_filename()
            if cdisp == "attachment" or fname:
                attachments.append(sanitize_filename(fname or f"attachment_{len(attachments) + 1}"))
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain" and not body_text:
                body_text = decoded
            elif ctype == "text/html" and not body_html:
                body_html = decoded
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if str(msg.get_content_type()).lower() == "text/html":
                body_html = decoded
            else:
                body_text = decoded

    return {
        "index": index,
        "subject": str(msg.get("Subject", "")),
        "from": str(msg.get("From", "")),
        "to": str(msg.get("To", "")),
        "cc": str(msg.get("Cc", "")),
        "date": str(msg.get("Date", "")),
        "message_id": str(msg.get("Message-ID", "")),
        "body_text": body_text,
        "body_html": body_html,
        "attachments": attachments,
    }


def _parse_eml(path: Path) -> tuple[list[email.message.Message], list[dict[str, Any]]]:
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    return [msg], [_extract_email_record(msg, index=0)]


def _parse_mbox(path: Path) -> tuple[list[email.message.Message], list[dict[str, Any]]]:
    mbox = mailbox.mbox(str(path), create=False)
    try:
        msgs: list[email.message.Message] = []
        records: list[dict[str, Any]] = []
        for idx, msg in enumerate(mbox):
            msgs.append(msg)
            records.append(_extract_email_record(msg, index=idx))
        return msgs, records
    finally:
        mbox.close()


def _write_mbox(messages: list[email.message.Message], target_path: Path) -> None:
    if target_path.exists():
        target_path.unlink()
    mbox = mailbox.mbox(str(target_path), create=True)
    try:
        for msg in messages:
            mbox.add(msg)
        mbox.flush()
    finally:
        mbox.close()


# ---------------------------------------------------------------------------
# Generic Record / Table Output Helpers
# ---------------------------------------------------------------------------

def _records_to_table_target(
    records: list[dict[str, Any]],
    target_path: Path,
    dst_ext: str,
    *,
    title: str,
    pretty: bool = True,
    encoding: str = "utf-8",
) -> str:
    df = pd.DataFrame(records)
    if dst_ext == "csv":
        df.to_csv(target_path, index=False, encoding=encoding)
        return "pandas"
    if dst_ext == "tsv":
        df.to_csv(target_path, index=False, sep="\t", encoding=encoding)
        return "pandas"
    if dst_ext == "xlsx":
        df.to_excel(target_path, index=False, engine="openpyxl")
        return "openpyxl/pandas"
    if dst_ext == "parquet":
        if pa_parquet is None or pa is None:
            raise RuntimeError("pyarrow is required for Parquet.")
        # Normalize nested list fields (e.g. attachments) to strings for clean Parquet export
        norm_df = df.copy()
        for col in norm_df.columns:
            if norm_df[col].apply(lambda v: isinstance(v, (list, dict))).any():
                norm_df[col] = norm_df[col].apply(lambda v: json.dumps(v) if isinstance(v, (list, dict)) else v)
        pa_parquet.write_table(pa.Table.from_pandas(norm_df, preserve_index=False), target_path)
        return "pyarrow"
    if dst_ext == "json":
        target_path.write_text(json.dumps(_json_safe(records), indent=2 if pretty else None, ensure_ascii=False), encoding=encoding)
        return "python-stdlib"
    if dst_ext in {"jsonl", "ndjson"}:
        lines = [json.dumps(_json_safe(r), ensure_ascii=False) for r in records]
        target_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding=encoding)
        return "python-stdlib"
    if dst_ext == "yaml":
        target_path.write_text(yaml.safe_dump(_json_safe(records), sort_keys=False, allow_unicode=True), encoding=encoding)
        return "pyyaml"
    if dst_ext == "html":
        tbl = df.to_html(index=False, border=1)
        doc = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>{html.escape(title)}</title></head><body>{tbl}</body></html>"
        )
        target_path.write_text(doc, encoding=encoding)
        return "pandas"
    if dst_ext == "md":
        cols = [str(c) for c in df.columns]
        if not cols:
            target_path.write_text("_Empty_\n", encoding=encoding)
            return "python-stdlib"
        lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
        for r in records:
            vals = [str(r.get(c, "")).replace("|", "\\|").replace("\n", " ") for c in df.columns]
            lines.append("| " + " | ".join(vals) + " |")
        target_path.write_text("\n".join(lines) + "\n", encoding=encoding)
        return "python-stdlib"
    if dst_ext == "txt":
        blocks = []
        for idx, r in enumerate(records, 1):
            lines = [f"--- Record {idx} ---"]
            for k, v in r.items():
                lines.append(f"{k}: {v}")
            blocks.append("\n".join(lines))
        target_path.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding=encoding)
        return "python-stdlib"
    raise ValueError(f"Unsupported database/exchange target format: .{dst_ext}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def inspect_database_file(
    source_path: str | Path,
    *,
    ext_override: str | None = None,
) -> DatabaseInspectionInfo:
    """Safely inspect SQLite, SQL, VCF, ICS, EML, or MBOX files."""
    src = validate_input_file(source_path, allow_symlinks=False)
    ext = (ext_override or src.suffix).lower().lstrip(".")

    if ext in SQLITE_EXTS:
        tables_dict = _sqlite_read_tables(src)
        return DatabaseInspectionInfo(
            ext=ext,
            tables=list(tables_dict.keys()),
            row_counts={k: int(len(df)) for k, df in tables_dict.items()},
            record_count=sum(int(len(df)) for df in tables_dict.values()),
        )
    if ext == "sql":
        text = src.read_text(encoding="utf-8", errors="replace")
        tbls = re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?([A-Za-z0-9_]+)", text, re.IGNORECASE)
        return DatabaseInspectionInfo(ext="sql", tables=tbls)
    if ext == "vcf":
        contacts = parse_vcf(src.read_text(encoding="utf-8", errors="replace"))
        return DatabaseInspectionInfo(ext="vcf", record_count=len(contacts))
    if ext == "ics":
        events = parse_ics(src.read_text(encoding="utf-8", errors="replace"))
        return DatabaseInspectionInfo(ext="ics", record_count=len(events))
    if ext == "eml":
        _, recs = _parse_eml(src)
        return DatabaseInspectionInfo(ext="eml", record_count=len(recs))
    if ext == "mbox":
        _, recs = _parse_mbox(src)
        return DatabaseInspectionInfo(ext="mbox", record_count=len(recs))
    raise ValueError(f"Unsupported database/exchange format: .{ext}")


def convert_database_or_exchange(
    source_path: str | Path,
    target_path: str | Path,
    *,
    work_dir: str | Path,
    source_ext_override: str | None = None,
    target_ext_override: str | None = None,
    sheet_name: str | None = None,
    pretty: bool = True,
    encoding: str = "utf-8",
    progress_cb: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> DatabaseConversionSummary:
    """Convert SQLite/SQL, VCF, ICS, EML, or MBOX files cleanly inside `work_dir`."""
    src = validate_input_file(source_path, allow_symlinks=False)
    dst = validate_output_path(target_path, allow_symlinks=False)
    src_ext = (source_ext_override or src.suffix).lower().lstrip(".")
    dst_ext = (target_ext_override or dst.suffix).lower().lstrip(".")

    work_root = Path(os.path.abspath(os.fspath(work_dir)))
    work_root.mkdir(parents=True, exist_ok=True)
    temp_out = work_root / f"out_{sanitize_filename(dst.stem)}.{dst_ext}"
    warnings: list[str] = []

    if progress_cb:
        progress_cb(0.2, f"Reading .{src_ext}")
    _check_cancelled(cancel_event)

    # 1. SQLite -> *
    if src_ext in SQLITE_EXTS:
        if dst_ext in SQLITE_EXTS:
            shutil.copy2(src, temp_out)
            tables_list = list(_sqlite_read_tables(temp_out).keys())
            engine = "python-stdlib(sqlite3)"
            rec_count = 0
        elif dst_ext == "sql":
            temp_out.write_text(_sqlite_dump_sql(src), encoding="utf-8")
            tables_list = list(_sqlite_read_tables(src).keys())
            engine = "python-stdlib(sqlite3)"
            rec_count = 0
        else:
            tables_dict = _sqlite_read_tables(src, table_filter=sheet_name)
            tables_list = list(tables_dict.keys())
            rec_count = sum(int(len(df)) for df in tables_dict.values())
            if dst_ext == "xlsx":
                with pd.ExcelWriter(temp_out, engine="openpyxl") as writer:
                    if not tables_dict:
                        pd.DataFrame().to_excel(writer, sheet_name="empty", index=False)
                    for tbl, df in tables_dict.items():
                        df.to_excel(writer, sheet_name=tbl[:31] or "table", index=False)
                engine = "sqlite3 -> openpyxl"
            elif dst_ext == "json":
                if len(tables_dict) == 1:
                    only_df = next(iter(tables_dict.values()))
                    payload: Any = _json_safe(only_df.to_dict(orient="records"))
                else:
                    payload = {tbl: _json_safe(df.to_dict(orient="records")) for tbl, df in tables_dict.items()}
                temp_out.write_text(json.dumps(payload, indent=2 if pretty else None, ensure_ascii=False), encoding=encoding)
                engine = "sqlite3 -> json"
            elif dst_ext == "yaml":
                payload = {tbl: _json_safe(df.to_dict(orient="records")) for tbl, df in tables_dict.items()}
                temp_out.write_text(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding=encoding)
                engine = "sqlite3 -> pyyaml"
            else:
                if not tables_dict:
                    df_out = pd.DataFrame()
                elif len(tables_dict) == 1:
                    df_out = next(iter(tables_dict.values()))
                else:
                    first_tbl = tables_list[0]
                    df_out = tables_dict[first_tbl]
                    warnings.append(
                        f"Database contains {len(tables_list)} tables ({', '.join(tables_list)}); exported '{first_tbl}'."
                    )
                engine = _records_to_table_target(
                    df_out.to_dict(orient="records"),
                    temp_out,
                    dst_ext,
                    title=src.stem,
                    pretty=pretty,
                    encoding=encoding,
                )

    # 2. SQL -> SQLite or tabular
    elif src_ext == "sql":
        sql_text = src.read_text(encoding=encoding, errors="replace")
        if dst_ext in SQLITE_EXTS:
            tables_list = _sql_to_sqlite_file(sql_text, temp_out)
            engine = "python-stdlib(sqlite3)"
            rec_count = 0
        else:
            staged_db = work_root / "_staged.sqlite"
            tables_list = _sql_to_sqlite_file(sql_text, staged_db)
            res_sum = convert_database_or_exchange(
                staged_db,
                temp_out,
                work_dir=work_root / "_sql_sub",
                source_ext_override="sqlite",
                target_ext_override=dst_ext,
                sheet_name=sheet_name,
                pretty=pretty,
                encoding=encoding,
            )
            warnings.extend(res_sum.warnings)
            engine = f"sqlite3 -> {res_sum.engine_used}"
            rec_count = res_sum.record_count

    # 3. VCF -> *
    elif src_ext == "vcf":
        contacts = parse_vcf(src.read_text(encoding=encoding, errors="replace"))
        tables_list = ["contacts"]
        rec_count = len(contacts)
        if dst_ext == "vcf":
            temp_out.write_text(write_vcf(contacts), encoding="utf-8")
            engine = "python-stdlib(vcard)"
        else:
            engine = _records_to_table_target(
                contacts, temp_out, dst_ext, title=src.stem, pretty=pretty, encoding=encoding
            )

    # 4. ICS -> *
    elif src_ext == "ics":
        events = parse_ics(src.read_text(encoding=encoding, errors="replace"))
        tables_list = ["events"]
        rec_count = len(events)
        if dst_ext == "ics":
            temp_out.write_text(write_ics(events), encoding="utf-8")
            engine = "icalendar" if icalendar is not None else "python-stdlib"
        else:
            engine = _records_to_table_target(
                events, temp_out, dst_ext, title=src.stem, pretty=pretty, encoding=encoding
            )

    # 5. EML / MBOX -> *
    elif src_ext in {"eml", "mbox"}:
        msgs, records = _parse_eml(src) if src_ext == "eml" else _parse_mbox(src)
        tables_list = ["messages"]
        rec_count = len(records)
        if dst_ext == "mbox":
            _write_mbox(msgs, temp_out)
            engine = "python-stdlib(mailbox)"
        elif dst_ext == "eml":
            if not msgs:
                raise ValueError("MBOX file contains no messages to export to .eml.")
            if len(msgs) > 1:
                warnings.append(f"MBOX contains {len(msgs)} messages; exported message #1 to .eml (use JSON/CSV/MBOX for all).")
            temp_out.write_bytes(msgs[0].as_bytes())
            engine = "python-stdlib(email)"
        elif dst_ext == "html":
            blocks = []
            for r in records:
                body = r["body_html"] if r["body_html"] else f"<pre>{html.escape(r['body_text'])}</pre>"
                blocks.append(
                    f"<article><h2>{html.escape(r['subject'] or '(no subject)')}</h2>"
                    f"<p><b>From:</b> {html.escape(r['from'])}<br>"
                    f"<b>To:</b> {html.escape(r['to'])}<br>"
                    f"<b>Date:</b> {html.escape(r['date'])}</p>{body}</article><hr>"
                )
            temp_out.write_text(
                f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(src.stem)}</title></head>"
                f"<body>{''.join(blocks)}</body></html>",
                encoding=encoding,
            )
            engine = "python-stdlib(email)"
        elif dst_ext == "md":
            blocks = []
            for r in records:
                blocks.append(
                    f"# {r['subject'] or '(no subject)'}\n\n"
                    f"- **From:** {r['from']}\n- **To:** {r['to']}\n- **Date:** {r['date']}\n"
                    + (f"- **Attachments:** {', '.join(r['attachments'])}\n" if r["attachments"] else "")
                    + f"\n{r['body_text'].strip()}\n"
                )
            temp_out.write_text("\n---\n\n".join(blocks), encoding=encoding)
            engine = "python-stdlib(email)"
        else:
            engine = _records_to_table_target(
                records, temp_out, dst_ext, title=src.stem, pretty=pretty, encoding=encoding
            )

    # 6. Tabular/JSON -> SQLite / SQL / VCF / ICS
    elif src_ext in {"csv", "tsv", "json", "jsonl", "ndjson", "xlsx", "parquet"} and (
        dst_ext in SQLITE_EXTS or dst_ext in {"sql", "vcf", "ics"}
    ):
        if src_ext == "csv":
            tables_map = {src.stem: pd.read_csv(src)}
        elif src_ext == "tsv":
            tables_map = {src.stem: pd.read_csv(src, sep="\t")}
        elif src_ext == "xlsx":
            xl = pd.ExcelFile(src, engine="openpyxl")
            tables_map = {sh: xl.parse(sh) for sh in xl.sheet_names}
        elif src_ext == "parquet":
            if pa_parquet is None:
                raise RuntimeError("pyarrow is required to read Parquet.")
            tables_map = {src.stem: pa_parquet.read_table(src).to_pandas()}
        elif src_ext in {"jsonl", "ndjson"}:
            rows = [json.loads(ln) for ln in src.read_text(encoding="utf-8").splitlines() if ln.strip()]
            tables_map = {src.stem: pd.DataFrame(rows)}
        else:  # json
            obj = json.loads(src.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and obj and all(isinstance(v, list) for v in obj.values()):
                tables_map = {k: pd.DataFrame(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                tables_map = {src.stem: pd.DataFrame(obj)}
            else:
                tables_map = {src.stem: pd.DataFrame([obj])}

        tables_list = list(tables_map.keys())
        rec_count = sum(int(len(df)) for df in tables_map.values())

        if dst_ext in SQLITE_EXTS:
            tables_list = _dataframe_to_sqlite_file(tables_map, temp_out)
            engine = "python-stdlib(sqlite3)"
        elif dst_ext == "sql":
            staged_db = work_root / "_staged.sqlite"
            tables_list = _dataframe_to_sqlite_file(tables_map, staged_db)
            temp_out.write_text(_sqlite_dump_sql(staged_db), encoding="utf-8")
            engine = "python-stdlib(sqlite3)"
        elif dst_ext == "vcf":
            first_df = next(iter(tables_map.values()))
            temp_out.write_text(write_vcf(first_df.to_dict(orient="records")), encoding="utf-8")
            engine = "python-stdlib(vcard)"
        else:  # ics
            first_df = next(iter(tables_map.values()))
            temp_out.write_text(write_ics(first_df.to_dict(orient="records")), encoding="utf-8")
            engine = "icalendar" if icalendar is not None else "python-stdlib"
    else:
        raise ValueError(f"Unsupported database/exchange conversion route: .{src_ext} -> .{dst_ext}")

    _check_cancelled(cancel_event)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_out), str(dst))
    if progress_cb:
        progress_cb(1.0, "Database/exchange conversion complete")

    return DatabaseConversionSummary(
        source_ext=src_ext,
        target_ext=dst_ext,
        engine_used=engine,
        record_count=rec_count,
        tables=tables_list,
        warnings=warnings,
    )
