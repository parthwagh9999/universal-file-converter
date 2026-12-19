"""Spreadsheet and tabular inspection & conversion engine.

Pure-Python offline support for:
XLSX, XLSM, XLTX, XLTM, XLS, XLT, ODS, OTS, FODS, CSV, TSV, DIF, SYLK (SLK), DBF, PRN,
plus export to PDF, HTML, XHTML, MD, TXT, XML, and optional LibreOffice integration (including XLSB).
"""

from __future__ import annotations

import csv
import html
import io
import re
import shutil
import struct
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET

import chardet
import openpyxl
import xlrd
import xlwt
from odf import dc as odf_dc
from odf import meta as odf_meta
from odf import table as odf_table
from odf import text as odf_text
from odf.opendocument import OpenDocumentSpreadsheet
from openpyxl.styles import Font

from core.models import (
    ConversionOptions,
    DangerousContentFlag,
    FileInspection,
    FormatCategory,
)
from engines.documents import convert_via_libreoffice
from engines.pdf_ops import html_to_pdf
from security.archive_safe import inspect_archive
from security.dangerous_files import inspect_dangerous_file, parse_xml_safely
from security.validation import validate_input_file, validate_output_path

ProgressCallback = Callable[[float, str], None]


class SpreadsheetEngineError(RuntimeError):
    """Raised when spreadsheet parsing or conversion fails."""


@dataclass
class SheetData:
    name: str
    rows: list[list[Any]] = field(default_factory=list)
    col_widths: dict[int, float] = field(default_factory=dict)


@dataclass
class WorkbookModel:
    sheets: list[SheetData] = field(default_factory=list)
    title: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""
    warnings: list[str] = field(default_factory=list)


def _decode_bytes(raw: bytes, preferred_encoding: str = "utf-8") -> str:
    for enc in (preferred_encoding, "utf-8-sig", "utf-8"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    detected = chardet.detect(raw)
    return raw.decode(detected.get("encoding") or "latin-1", errors="replace")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _coerce_cell(text: str) -> Any:
    s = text.strip()
    if s == "":
        return ""
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            return text
    if re.fullmatch(r"-?\d+\.\d+", s):
        try:
            return float(s)
        except ValueError:
            return text
    return text


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _prepare_ooxml_xlsx_copy(source_path: Path, work_dir: Path, strip_macros: bool = True) -> Path:
    inspect_archive(source_path, raise_on_violation=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    staged = work_dir / f"_norm_{source_path.stem}.xlsx"
    with zipfile.ZipFile(source_path, "r") as zin, zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if strip_macros and item.filename.lower().endswith("vbaproject.bin"):
                continue
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                for old, new in (
                    (b"spreadsheetml.template.main+xml", b"spreadsheetml.sheet.main+xml"),
                    (b"spreadsheetml.sheet.macroEnabled.main+xml", b"spreadsheetml.sheet.main+xml"),
                    (b"spreadsheetml.template.macroEnabled.main+xml", b"spreadsheetml.sheet.main+xml"),
                    (b"ms-excel.sheet.macroEnabled.main+xml", b"spreadsheetml.sheet.main+xml"),
                    (b"ms-excel.template.macroEnabled.main+xml", b"spreadsheetml.sheet.main+xml"),
                ):
                    data = data.replace(old, new)
            zout.writestr(item, data)
    return staged


def inspect_spreadsheet_file(
    path: Path,
    base_inspection: FileInspection | None = None,
) -> FileInspection:
    """Inspect spreadsheet/tabular file metadata, sheet counts, dimensions, and macros."""
    validated = validate_input_file(path, allow_symlinks=False)
    ext = validated.suffix.lower().lstrip(".")
    danger_report = inspect_dangerous_file(validated, raise_on_dangerous=False)

    info = base_inspection or FileInspection(
        path=validated,
        filename=validated.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.SPREADSHEET,
        file_size_bytes=validated.stat().st_size,
    )
    info.dangerous_flags = [
        DangerousContentFlag(
            category=f.category,
            severity=f.severity.value,
            description=f.description,
            details={"title": f.title, "location": f.location},
        )
        for f in danger_report.findings
    ]

    try:
        if ext in {"xlsx", "xlsm", "xltx", "xltm"}:
            # Read-only safe inspection via zipfile + openpyxl
            inspect_archive(validated, raise_on_violation=True)
            wb = openpyxl.load_workbook(str(validated), read_only=True, data_only=True)
            info.tabular_stats["sheets"] = list(wb.sheetnames)
            info.tabular_stats["sheet_count"] = len(wb.sheetnames)
            if wb.active is not None:
                info.tabular_stats["rows"] = wb.active.max_row
                info.tabular_stats["columns"] = wb.active.max_column
            if wb.properties:
                if wb.properties.title:
                    info.metadata["title"] = wb.properties.title
                if wb.properties.creator:
                    info.metadata["author"] = wb.properties.creator
            wb.close()
        elif ext in {"xls", "xlt"}:
            rb = xlrd.open_workbook(str(validated), on_demand=True)
            info.tabular_stats["sheets"] = rb.sheet_names()
            info.tabular_stats["sheet_count"] = rb.nsheets
            if rb.nsheets > 0:
                sh = rb.sheet_by_index(0)
                info.tabular_stats["rows"] = sh.nrows
                info.tabular_stats["columns"] = sh.ncols
            rb.release_resources()
        elif ext in {"csv", "tsv"}:
            delim = "\t" if ext == "tsv" else ","
            text = _decode_bytes(validated.read_bytes())
            rows = list(csv.reader(io.StringIO(text), delimiter=delim))
            info.tabular_stats["sheet_count"] = 1
            info.tabular_stats["rows"] = len(rows)
            info.tabular_stats["columns"] = max((len(r) for r in rows), default=0)
    except Exception as exc:
        info.warnings.append(f"Partial spreadsheet inspection: {exc}")

    return info


def read_xlsx(source_path: Path, work_dir: Path, options: ConversionOptions) -> WorkbookModel:
    staged = _prepare_ooxml_xlsx_copy(source_path, work_dir)
    wb = openpyxl.load_workbook(str(staged), data_only=False)
    model = WorkbookModel()
    if wb.properties:
        model.title = wb.properties.title or ""
        model.author = wb.properties.creator or ""
        model.subject = wb.properties.subject or ""
        model.keywords = wb.properties.keywords or ""

    names = [options.sheet_name] if (options.sheet_name and options.sheet_name in wb.sheetnames) else wb.sheetnames
    for name in names:
        ws = wb[name]
        rows: list[list[Any]] = []
        for row in ws.iter_rows(values_only=True):
            rows.append(["" if v is None else v for v in row])
        # Trim trailing completely empty rows
        while rows and all(c == "" for c in rows[-1]):
            rows.pop()
        col_widths: dict[int, float] = {}
        for col_letter, dim in ws.column_dimensions.items():
            if dim.width:
                try:
                    col_widths[openpyxl.utils.column_index_from_string(col_letter) - 1] = float(dim.width)
                except Exception:
                    pass
        model.sheets.append(SheetData(name=name, rows=rows, col_widths=col_widths))
    wb.close()
    return model


def read_xls(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    rb = xlrd.open_workbook(str(source_path))
    model = WorkbookModel()
    sheet_names = [options.sheet_name] if (options.sheet_name and options.sheet_name in rb.sheet_names()) else rb.sheet_names()
    for name in sheet_names:
        sh = rb.sheet_by_name(name)
        rows: list[list[Any]] = []
        for r in range(sh.nrows):
            row_vals: list[Any] = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        dt = xlrd.xldate_as_datetime(cell.value, rb.datemode)
                        row_vals.append(dt.isoformat())
                    except Exception:
                        row_vals.append(cell.value)
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    row_vals.append(bool(cell.value))
                else:
                    row_vals.append(cell.value)
            rows.append(row_vals)
        model.sheets.append(SheetData(name=name, rows=rows))
    return model


def _parse_odf_spreadsheet_xml(content_root: ET.Element, meta_root: ET.Element | None = None, sheet_filter: str | None = None) -> WorkbookModel:
    model = WorkbookModel()
    if meta_root is not None:
        for el in meta_root.iter():
            lt = _local_tag(el.tag)
            txt = (el.text or "").strip()
            if not txt:
                continue
            if lt == "title":
                model.title = txt
            elif lt in {"creator", "initial-creator"} and not model.author:
                model.author = txt
            elif lt == "subject":
                model.subject = txt

    office_ns = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    table_ns = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"

    for tbl in content_root.iter():
        if _local_tag(tbl.tag) != "table":
            continue
        tname = tbl.attrib.get(f"{{{table_ns}}}name") or tbl.attrib.get("name") or f"Sheet{len(model.sheets) + 1}"
        if sheet_filter and tname != sheet_filter:
            continue
        rows: list[list[Any]] = []
        for tr in tbl:
            if _local_tag(tr.tag) != "table-row":
                continue
            rep_row = int(tr.attrib.get(f"{{{table_ns}}}number-rows-repeated", "1"))
            row_vals: list[Any] = []
            for tc in tr:
                if _local_tag(tc.tag) not in {"table-cell", "covered-table-cell"}:
                    continue
                rep_col = int(tc.attrib.get(f"{{{table_ns}}}number-columns-repeated", "1"))
                vtype = tc.attrib.get(f"{{{office_ns}}}value-type", "")
                raw_val = tc.attrib.get(f"{{{office_ns}}}value")
                if vtype == "float" and raw_val is not None:
                    try:
                        fval = float(raw_val)
                        val: Any = int(fval) if fval.is_integer() else fval
                    except ValueError:
                        val = "".join(tc.itertext()).strip()
                elif vtype == "boolean":
                    bval = tc.attrib.get(f"{{{office_ns}}}boolean-value", "false")
                    val = bval.lower() == "true"
                else:
                    val = "".join(tc.itertext()).strip()
                # Avoid exploding 16384 empty trailing columns
                if val == "" and rep_col > 64:
                    continue
                for _ in range(min(rep_col, 512)):
                    row_vals.append(val)
            while row_vals and row_vals[-1] == "":
                row_vals.pop()
            if not row_vals and rep_row > 32:
                continue
            for _ in range(min(rep_row, 512)):
                rows.append(list(row_vals))
        while rows and not rows[-1]:
            rows.pop()
        model.sheets.append(SheetData(name=tname, rows=rows))
    return model


def read_ods(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    inspect_archive(source_path, raise_on_violation=True)
    with zipfile.ZipFile(source_path, "r") as zf:
        croot = parse_xml_safely(zf.read("content.xml"))
        mroot = parse_xml_safely(zf.read("meta.xml")) if "meta.xml" in zf.namelist() else None
    return _parse_odf_spreadsheet_xml(croot, mroot, sheet_filter=options.sheet_name)


def read_fods(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    root = parse_xml_safely(source_path.read_bytes())
    return _parse_odf_spreadsheet_xml(root, root, sheet_filter=options.sheet_name)


def read_csv_or_tsv(source_path: Path, ext: str, options: ConversionOptions) -> WorkbookModel:
    text = _decode_bytes(source_path.read_bytes(), options.encoding)
    delim = options.delimiter or ("\t" if ext == "tsv" else ",")
    rows = [[_coerce_cell(c) for c in row] for row in csv.reader(io.StringIO(text), delimiter=delim)]
    return WorkbookModel(sheets=[SheetData(name=source_path.stem[:31] or "Sheet1", rows=rows)], title=source_path.stem)


def read_dif(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    """Parse ASCII Data Interchange Format (.dif)."""
    text = _decode_bytes(source_path.read_bytes(), options.encoding)
    lines = text.splitlines()
    rows: list[list[Any]] = []
    cur_row: list[Any] = []
    in_data = False
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not in_data:
            if line == "DATA":
                in_data = True
                i += 2  # skip 0,0 and ""
                continue
            i += 1
            continue
        if i + 1 >= len(lines):
            break
        pair = lines[i].strip()
        val_line = lines[i + 1].strip()
        i += 2
        if "," not in pair:
            continue
        t_str, n_str = pair.split(",", 1)
        t_code = int(t_str.strip())
        if t_code == -1:
            if val_line == "BOT":
                if cur_row:
                    rows.append(cur_row)
                cur_row = []
            elif val_line == "EOD":
                if cur_row:
                    rows.append(cur_row)
                break
        elif t_code == 0:
            num_s = n_str.strip()
            try:
                f = float(num_s)
                cur_row.append(int(f) if f.is_integer() else f)
            except ValueError:
                cur_row.append(num_s)
        elif t_code == 1:
            if val_line.startswith('"') and val_line.endswith('"'):
                val_line = val_line[1:-1].replace('""', '"')
            cur_row.append(val_line)
    return WorkbookModel(sheets=[SheetData(name=source_path.stem[:31] or "Sheet1", rows=rows)], title=source_path.stem)


def read_sylk(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    """Parse Symbolic Link (.slk / .sylk) spreadsheet format."""
    text = _decode_bytes(source_path.read_bytes(), options.encoding)
    grid: dict[tuple[int, int], Any] = {}
    cur_r = 1
    cur_c = 1
    max_r = 0
    max_c = 0
    for raw_line in text.splitlines():
        if not raw_line.startswith("C;"):
            continue
        parts = raw_line.split(";")[1:]
        val: Any = None
        for p in parts:
            if p.startswith("Y"):
                cur_r = int(p[1:])
            elif p.startswith("X"):
                cur_c = int(p[1:])
            elif p.startswith("K"):
                kval = p[1:]
                if kval.startswith('"') and kval.endswith('"'):
                    val = kval[1:-1].replace('""', '"')
                elif kval in {"TRUE", "FALSE"}:
                    val = kval == "TRUE"
                else:
                    val = _coerce_cell(kval)
        if val is not None:
            grid[(cur_r, cur_c)] = val
            max_r = max(max_r, cur_r)
            max_c = max(max_c, cur_c)
    rows = [[grid.get((r, c), "") for c in range(1, max_c + 1)] for r in range(1, max_r + 1)]
    return WorkbookModel(sheets=[SheetData(name=source_path.stem[:31] or "Sheet1", rows=rows)], title=source_path.stem)


def read_dbf(source_path: Path) -> WorkbookModel:
    """Pure-Python dBase III/IV/V (.dbf) reader."""
    data = source_path.read_bytes()
    if len(data) < 32:
        raise SpreadsheetEngineError("Invalid DBF file: header too short.")
    num_records, header_len, record_len = struct.unpack_from("<IHH", data, 4)
    fields: list[tuple[str, str, int]] = []
    pos = 32
    while pos + 32 <= header_len and data[pos] != 0x0D:
        raw_name = data[pos : pos + 11].split(b"\x00", 1)[0]
        fname = raw_name.decode("latin-1", errors="replace").strip()
        ftype = chr(data[pos + 11])
        flen = data[pos + 16]
        fields.append((fname, ftype, flen))
        pos += 32

    rows: list[list[Any]] = [[f[0] for f in fields]]
    rec_pos = header_len
    for _ in range(num_records):
        if rec_pos + record_len > len(data):
            break
        rec = data[rec_pos : rec_pos + record_len]
        rec_pos += record_len
        if rec[:1] == b"*":  # deleted record
            continue
        offset = 1
        row_vals: list[Any] = []
        for _, ftype, flen in fields:
            raw_field = rec[offset : offset + flen].decode("utf-8", errors="replace").strip()
            offset += flen
            if ftype in {"N", "F"} and raw_field:
                row_vals.append(_coerce_cell(raw_field))
            elif ftype == "L":
                row_vals.append(raw_field.upper() in {"T", "Y"})
            else:
                row_vals.append(raw_field)
        rows.append(row_vals)
    return WorkbookModel(sheets=[SheetData(name=source_path.stem[:31] or "Sheet1", rows=rows)], title=source_path.stem)


def read_prn(source_path: Path, options: ConversionOptions) -> WorkbookModel:
    """Parse space-padded/fixed-width PRN text table."""
    text = _decode_bytes(source_path.read_bytes(), options.encoding)
    rows: list[list[Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        cols = [_coerce_cell(c) for c in re.split(r"\s{2,}|\t", line.strip())]
        rows.append(cols)
    return WorkbookModel(sheets=[SheetData(name=source_path.stem[:31] or "Sheet1", rows=rows)], title=source_path.stem)


def write_xlsx(
    model: WorkbookModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    as_template: bool = False,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    # Remove default empty sheet
    default_ws = wb.active
    for idx, sh in enumerate(model.sheets):
        ws = default_ws if idx == 0 else wb.create_sheet(title=sh.name[:31] or f"Sheet{idx + 1}")
        if idx == 0:
            ws.title = sh.name[:31] or "Sheet1"
        for r_idx, row in enumerate(sh.rows, start=1):
            for c_idx, val in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                if r_idx == 1:
                    cell.font = Font(bold=True)
        for col_idx, width in sh.col_widths.items():
            col_letter = openpyxl.utils.get_column_letter(col_idx + 1)
            ws.column_dimensions[col_letter].width = width

    if options.preserve_metadata:
        wb.properties.title = model.title or None
        wb.properties.creator = model.author or None
        wb.properties.subject = model.subject or None
        wb.properties.keywords = model.keywords or None

    if not as_template:
        wb.save(str(target_path))
        return

    tmp_xlsx = work_dir / f"_tpl_{target_path.stem}.xlsx"
    wb.save(str(tmp_xlsx))
    with zipfile.ZipFile(tmp_xlsx, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(
                    b"spreadsheetml.sheet.main+xml",
                    b"spreadsheetml.template.main+xml",
                )
            zout.writestr(item, data)


def write_xls(model: WorkbookModel, target_path: Path) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    wb = xlwt.Workbook(encoding="utf-8")
    bold_style = xlwt.easyxf("font: bold on")
    seen_names: set[str] = set()
    for idx, sh in enumerate(model.sheets):
        base = re.sub(r"[\[\]:*?/\\]", "_", sh.name)[:31] or f"Sheet{idx + 1}"
        name = base
        suffix = 1
        while name in seen_names:
            name = f"{base[:27]}_{suffix}"
            suffix += 1
        seen_names.add(name)
        ws = wb.add_sheet(name)
        for r_idx, row in enumerate(sh.rows[:65535]):
            for c_idx, val in enumerate(row[:255]):
                out_val = val if isinstance(val, (int, float, bool, str)) else _cell_str(val)
                if r_idx == 0:
                    ws.write(r_idx, c_idx, out_val, bold_style)
                else:
                    ws.write(r_idx, c_idx, out_val)
    wb.save(str(target_path))


def write_ods(
    model: WorkbookModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    as_template: bool = False,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    odoc = OpenDocumentSpreadsheet()
    if options.preserve_metadata:
        if model.title:
            odoc.meta.addElement(odf_dc.Title(text=model.title))
        if model.author:
            odoc.meta.addElement(odf_meta.InitialCreator(text=model.author))
        if model.subject:
            odoc.meta.addElement(odf_dc.Subject(text=model.subject))

    for sh in model.sheets:
        tbl = odf_table.Table(name=sh.name or "Sheet1")
        max_cols = max((len(r) for r in sh.rows), default=1)
        for _ in range(max_cols):
            tbl.addElement(odf_table.TableColumn())
        for row in sh.rows:
            tr = odf_table.TableRow()
            for val in row:
                if isinstance(val, bool):
                    tc = odf_table.TableCell(valuetype="boolean", booleanvalue="true" if val else "false")
                    tc.addElement(odf_text.P(text="TRUE" if val else "FALSE"))
                elif isinstance(val, (int, float)):
                    tc = odf_table.TableCell(valuetype="float", value=str(val))
                    tc.addElement(odf_text.P(text=_cell_str(val)))
                else:
                    tc = odf_table.TableCell(valuetype="string")
                    tc.addElement(odf_text.P(text=_cell_str(val)))
                tr.addElement(tc)
            tbl.addElement(tr)
        odoc.spreadsheet.addElement(tbl)

    if not as_template:
        odoc.save(str(target_path))
        return

    tmp_ods = work_dir / f"_tpl_{target_path.stem}.ods"
    odoc.save(str(tmp_ods))
    with zipfile.ZipFile(tmp_ods, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "mimetype":
                data = b"application/vnd.oasis.opendocument.spreadsheet-template"
            zout.writestr(item, data)


def write_fods(model: WorkbookModel, target_path: Path, options: ConversionOptions) -> None:
    """Write Flat XML OpenDocument Spreadsheet (.fods)."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    office = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    table = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    text_ns = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"

    ET.register_namespace("office", office)
    ET.register_namespace("table", table)
    ET.register_namespace("text", text_ns)

    doc = ET.Element(
        f"{{{office}}}document",
        attrib={
            f"{{{office}}}version": "1.2",
            f"{{{office}}}mimetype": "application/vnd.oasis.opendocument.spreadsheet",
        },
    )
    body = ET.SubElement(doc, f"{{{office}}}body")
    sp = ET.SubElement(body, f"{{{office}}}spreadsheet")
    for sh in model.sheets:
        tbl = ET.SubElement(sp, f"{{{table}}}table", attrib={f"{{{table}}}name": sh.name or "Sheet1"})
        for row in sh.rows:
            tr = ET.SubElement(tbl, f"{{{table}}}table-row")
            for val in row:
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    tc = ET.SubElement(
                        tr,
                        f"{{{table}}}table-cell",
                        attrib={f"{{{office}}}value-type": "float", f"{{{office}}}value": str(val)},
                    )
                else:
                    tc = ET.SubElement(tr, f"{{{table}}}table-cell", attrib={f"{{{office}}}value-type": "string"})
                p = ET.SubElement(tc, f"{{{text_ns}}}p")
                p.text = _cell_str(val)

    tree = ET.ElementTree(doc)
    ET.indent(tree, space="  ")
    tree.write(str(target_path), encoding="utf-8", xml_declaration=True)


def write_csv_or_tsv(model: WorkbookModel, target_path: Path, ext: str, options: ConversionOptions) -> list[str]:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    delim = options.delimiter or ("\t" if ext == "tsv" else ",")
    sheet = model.sheets[0] if model.sheets else SheetData(name="Sheet1")
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delim, lineterminator="\n")
    for row in sheet.rows:
        writer.writerow([_cell_str(v) for v in row])
    target_path.write_text(buf.getvalue(), encoding=options.encoding or "utf-8")
    warnings: list[str] = []
    if len(model.sheets) > 1 and not options.sheet_name:
        warnings.append(
            f"Workbook has {len(model.sheets)} sheets; exported active/first sheet '{sheet.name}' to .{ext}."
        )
    return warnings


def write_dif(model: WorkbookModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    sheet = model.sheets[0] if model.sheets else SheetData(name="Sheet1")
    max_cols = max((len(r) for r in sheet.rows), default=0)
    lines = [
        "TABLE",
        "0,1",
        f'"{sheet.name}"',
        "VECTORS",
        f"0,{len(sheet.rows)}",
        '""',
        "TUPLES",
        f"0,{max_cols}",
        '""',
        "DATA",
        "0,0",
        '""',
    ]
    for row in sheet.rows:
        lines.extend(["-1,0", "BOT"])
        for col_idx in range(max_cols):
            val = row[col_idx] if col_idx < len(row) else ""
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                lines.extend([f"0,{val}", "V"])
            else:
                escaped = _cell_str(val).replace('"', '""')
                lines.extend(["1,0", f'"{escaped}"'])
    lines.extend(["-1,0", "EOD"])
    target_path.write_text("\n".join(lines) + "\n", encoding=options.encoding or "utf-8")


def write_sylk(model: WorkbookModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    sheet = model.sheets[0] if model.sheets else SheetData(name="Sheet1")
    max_cols = max((len(r) for r in sheet.rows), default=0)
    lines = ["ID;PUFC", f"B;Y{len(sheet.rows)};X{max_cols}"]
    for r_idx, row in enumerate(sheet.rows, start=1):
        for c_idx, val in enumerate(row, start=1):
            if val == "" or val is None:
                continue
            if isinstance(val, bool):
                lines.append(f"C;Y{r_idx};X{c_idx};K{'TRUE' if val else 'FALSE'}")
            elif isinstance(val, (int, float)):
                lines.append(f"C;Y{r_idx};X{c_idx};K{val}")
            else:
                escaped = _cell_str(val).replace(";", ";;").replace('"', '""')
                lines.append(f'C;Y{r_idx};X{c_idx};K"{escaped}"')
    lines.append("E")
    target_path.write_text("\n".join(lines) + "\n", encoding=options.encoding or "utf-8")


def write_dbf(model: WorkbookModel, target_path: Path) -> None:
    """Pure-Python dBase III (.dbf) writer."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    sheet = model.sheets[0] if model.sheets else SheetData(name="Sheet1")
    rows = sheet.rows
    if not rows:
        headers = ["COL1"]
        data_rows: list[list[Any]] = []
    else:
        headers = [_cell_str(h) or f"COL{i + 1}" for i, h in enumerate(rows[0])]
        data_rows = rows[1:]

    num_fields = len(headers)
    field_specs: list[tuple[str, str, int, int]] = []
    for c_idx, h in enumerate(headers):
        fname = re.sub(r"[^A-Za-z0-9_]", "_", h)[:10].upper() or f"F{c_idx + 1}"
        col_vals = [r[c_idx] for r in data_rows if c_idx < len(r) and r[c_idx] != ""]
        is_num = bool(col_vals) and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in col_vals)
        if is_num:
            has_float = any(isinstance(v, float) and not v.is_integer() for v in col_vals)
            field_specs.append((fname, "N", 18, 4 if has_float else 0))
        else:
            max_len = max([len(_cell_str(v).encode("utf-8")) for v in col_vals] + [16])
            field_specs.append((fname, "C", min(254, max(1, max_len)), 0))

    header_len = 32 + 32 * num_fields + 1
    record_len = 1 + sum(f[2] for f in field_specs)
    now = datetime.now()

    buf = bytearray()
    buf.extend(
        struct.pack(
            "<BBBBIHH20x",
            3,
            now.year % 100,
            now.month,
            now.day,
            len(data_rows),
            header_len,
            record_len,
        )
    )
    for fname, ftype, flen, fdec in field_specs:
        name_bytes = fname.encode("ascii", errors="replace")[:11].ljust(11, b"\x00")
        buf.extend(struct.pack("<11sc4xBB14x", name_bytes, ftype.encode("ascii"), flen, fdec))
    buf.append(0x0D)

    for row in data_rows:
        buf.append(0x20)  # active record
        for c_idx, (_, ftype, flen, fdec) in enumerate(field_specs):
            val = row[c_idx] if c_idx < len(row) else ""
            if ftype == "N":
                if val == "" or val is None:
                    s = " " * flen
                elif fdec > 0:
                    s = f"{float(val):>{flen}.{fdec}f}"[-flen:]
                else:
                    s = f"{int(float(val)):>{flen}d}"[-flen:]
                buf.extend(s.encode("ascii", errors="replace"))
            else:
                raw = _cell_str(val).encode("utf-8", errors="replace")[:flen].ljust(flen, b" ")
                buf.extend(raw)
    buf.append(0x1A)
    target_path.write_bytes(bytes(buf))


def write_prn(model: WorkbookModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    sheet = model.sheets[0] if model.sheets else SheetData(name="Sheet1")
    max_cols = max((len(r) for r in sheet.rows), default=0)
    widths = [
        max((len(_cell_str(r[c])) if c < len(r) else 0 for r in sheet.rows), default=4) + 2
        for c in range(max_cols)
    ]
    lines = [
        "".join((_cell_str(r[c]) if c < len(r) else "").ljust(widths[c]) for c in range(max_cols)).rstrip()
        for r in sheet.rows
    ]
    target_path.write_text("\n".join(lines) + "\n", encoding=options.encoding or "utf-8")


def _workbook_to_html(model: WorkbookModel, xhtml: bool = False) -> str:
    sections: list[str] = []
    for sh in model.sheets:
        rows_html: list[str] = []
        for r_idx, row in enumerate(sh.rows):
            tag = "th" if r_idx == 0 else "td"
            cells = "".join(f"<{tag}>{html.escape(_cell_str(c))}</{tag}>" for c in row)
            rows_html.append(f"<tr>{cells}</tr>")
        sections.append(f"<h2>{html.escape(sh.name)}</h2>\n<table>\n" + "\n".join(rows_html) + "\n</table>")

    css = (
        "body{font-family:Calibri,Arial,sans-serif;font-size:9.5pt;color:#111827;}"
        "h2{margin-top:16px;margin-bottom:6px;font-size:12pt;}"
        "table{border-collapse:collapse;width:100%;margin-bottom:14px;}"
        "th,td{border:1px solid #cbd5e1;padding:4px 6px;text-align:left;}"
        "th{background:#f1f5f9;font-weight:600;}"
    )
    title = html.escape(model.title or "Spreadsheet")
    body = "\n".join(sections)
    if xhtml:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">\n'
            f"<head><meta charset=\"utf-8\" /><title>{title}</title><style>{css}</style></head>\n"
            f"<body>{body}</body></html>\n"
        )
    return (
        f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{title}</title><style>{css}</style></head>"
        f"<body>{body}</body></html>\n"
    )


def convert_spreadsheet(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    libreoffice_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Convert between spreadsheet and tabular formats."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    src = source_ext.lower().lstrip(".")
    dst = target_ext.lower().lstrip(".")

    if progress_cb:
        progress_cb(15.0, f"Reading .{src} spreadsheet")

    if src == "xlsb":
        if libreoffice_exe is None:
            raise SpreadsheetEngineError(".XLSB conversion requires LibreOffice (soffice).")
        return convert_via_libreoffice(
            source_path, target_path, dst, options, work_dir, libreoffice_exe, cancel_event=cancel_event
        )

    # Fast macro-stripping OOXML upgrade
    if src in {"xlsm", "xltx", "xltm"} and dst == "xlsx":
        staged = _prepare_ooxml_xlsx_copy(source_path, work_dir, strip_macros=True)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staged, target_path)
        warns = ["Stripped VBA macro project while converting to .xlsx."] if src in {"xlsm", "xltm"} else []
        if progress_cb:
            progress_cb(100.0, "Conversion complete")
        return warns, {"engine": "openpyxl", "macro_stripped": src in {"xlsm", "xltm"}}

    if src in {"xlsx", "xlsm", "xltx", "xltm"}:
        model = read_xlsx(source_path, work_dir, options)
    elif src in {"xls", "xlt"}:
        model = read_xls(source_path, options)
    elif src in {"ods", "ots"}:
        model = read_ods(source_path, options)
    elif src == "fods":
        model = read_fods(source_path, options)
    elif src in {"csv", "tsv"}:
        model = read_csv_or_tsv(source_path, src, options)
    elif src == "dif":
        model = read_dif(source_path, options)
    elif src in {"sylk", "slk"}:
        model = read_sylk(source_path, options)
    elif src == "dbf":
        model = read_dbf(source_path)
    elif src == "prn":
        model = read_prn(source_path, options)
    else:
        raise SpreadsheetEngineError(f"Unsupported spreadsheet source: .{src}")

    if cancel_event and cancel_event.is_set():
        raise SpreadsheetEngineError("Conversion cancelled.")

    if progress_cb:
        progress_cb(60.0, f"Writing .{dst} spreadsheet")

    warnings = list(model.warnings)
    if dst in {"xlsx", "xltx"}:
        write_xlsx(model, target_path, work_dir, options, as_template=(dst == "xltx"))
    elif dst in {"xls", "xlt"}:
        write_xls(model, target_path)
    elif dst in {"ods", "ots"}:
        write_ods(model, target_path, work_dir, options, as_template=(dst == "ots"))
    elif dst == "fods":
        write_fods(model, target_path, options)
    elif dst in {"csv", "tsv"}:
        warnings.extend(write_csv_or_tsv(model, target_path, dst, options))
    elif dst == "dif":
        write_dif(model, target_path, options)
    elif dst in {"sylk", "slk"}:
        write_sylk(model, target_path, options)
    elif dst == "dbf":
        write_dbf(model, target_path)
    elif dst == "prn":
        write_prn(model, target_path, options)
    elif dst in {"html", "htm"}:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(_workbook_to_html(model, xhtml=False), encoding=options.encoding or "utf-8")
    elif dst == "xhtml":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(_workbook_to_html(model, xhtml=True), encoding=options.encoding or "utf-8")
    elif dst in {"md", "markdown"}:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        parts: list[str] = []
        for sh in model.sheets:
            parts.append(f"## {sh.name}")
            if sh.rows:
                cols = max(len(r) for r in sh.rows)
                hdr = [_cell_str(sh.rows[0][c]) if c < len(sh.rows[0]) else "" for c in range(cols)]
                parts.append(
                    "| " + " | ".join(hdr) + " |\n| " + " | ".join("---" for _ in range(cols)) + " |\n"
                    + "\n".join(
                        "| " + " | ".join(_cell_str(row[c]) if c < len(row) else "" for c in range(cols)) + " |"
                        for row in sh.rows[1:]
                    )
                )
        target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")
    elif dst == "txt":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        parts = [
            f"=== {sh.name} ===\n" + "\n".join("\t".join(_cell_str(c) for c in r) for r in sh.rows)
            for sh in model.sheets
        ]
        target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")
    elif dst == "xml":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        root = ET.Element("workbook")
        for sh in model.sheets:
            s_el = ET.SubElement(root, "sheet", attrib={"name": sh.name})
            for r_idx, row in enumerate(sh.rows, start=1):
                r_el = ET.SubElement(s_el, "row", attrib={"index": str(r_idx)})
                for c_idx, val in enumerate(row, start=1):
                    c_el = ET.SubElement(r_el, "cell", attrib={"col": str(c_idx)})
                    c_el.text = _cell_str(val)
        tree = ET.ElementTree(root)
        ET.indent(tree, space="  ")
        tree.write(str(target_path), encoding="utf-8", xml_declaration=True)
    elif dst == "pdf":
        # Landscape Letter/A4 for spreadsheets
        html_str = _workbook_to_html(model, xhtml=False)
        meta = {"title": model.title, "author": model.author, "subject": model.subject} if options.preserve_metadata else None
        html_to_pdf(html_str, target_path, page_width_pt=842.0, page_height_pt=595.0, margin_pt=(36, 36, 36, 36), metadata=meta)
    else:
        raise SpreadsheetEngineError(f"Unsupported spreadsheet target: .{dst}")

    if progress_cb:
        progress_cb(100.0, "Spreadsheet conversion complete")

    return warnings, {
        "engine": "openpyxl/xlrd/odfpy",
        "sheets": len(model.sheets),
        "total_rows": sum(len(s.rows) for s in model.sheets),
    }
