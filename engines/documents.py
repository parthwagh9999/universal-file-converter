"""Document and markup inspection & conversion engine.

Pure-Python offline support for:
DOCX, DOCM, DOTX, DOTM, ODT, OTT, RTF, TXT, MD, HTML, XHTML, XML, TEX, RST, ADOC, PY,
plus pure-Python OLE2 fallback for DOC/DOT and optional LibreOffice / Pandoc integration
(including WPD/WPS via LibreOffice).
"""

from __future__ import annotations

import html
import io
import os
import re
import shutil
import struct
import threading
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET

import chardet
import docx
import markdown as md_lib
from bs4 import BeautifulSoup
from docx.enum.section import WD_ORIENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from odf import dc as odf_dc
from odf import meta as odf_meta
from odf import style as odf_style
from odf import table as odf_table
from odf import text as odf_text
from odf.opendocument import OpenDocumentText, load as odf_load
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import PythonLexer
from striprtf.striprtf import rtf_to_text

from core.models import (
    ConversionOptions,
    DangerousContentFlag,
    FileInspection,
    FormatCategory,
)
from engines.pdf_ops import (
    MissingFontsError,
    enforce_font_policy,
    extract_pdf_page_dict_clean,
    html_to_pdf,
    inspect_docx_fonts,
    inspect_odf_fonts,
    is_rtl_text,
)
from security.archive_safe import inspect_archive
from security.dangerous_files import inspect_dangerous_file, parse_xml_safely
from security.subprocess_safe import run_safe
from security.validation import validate_input_file, validate_output_path

ProgressCallback = Callable[[float, str], None]

_OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"


class DocumentEngineError(RuntimeError):
    """Raised when document parsing or conversion fails."""


@dataclass
class DocRun:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    code: bool = False
    font_name: str | None = None
    font_size_pt: float | None = None
    color_hex: str | None = None
    link_url: str | None = None


@dataclass
class DocBlock:
    kind: str  # "heading", "paragraph", "list_item", "code", "table", "image", "page_break"
    runs: list[DocRun] = field(default_factory=list)
    level: int = 1  # heading level 1..6 or list ordered/unordered
    ordered: bool = False
    rows: list[list[str]] = field(default_factory=list)
    image_bytes: bytes | None = None
    image_ext: str = "png"
    language: str = ""


@dataclass
class DocPageSetup:
    width_pt: float = 595.0
    height_pt: float = 842.0
    margin_top_pt: float = 54.0
    margin_right_pt: float = 54.0
    margin_bottom_pt: float = 54.0
    margin_left_pt: float = 54.0
    orientation: str = "portrait"
    header_text: str = ""
    footer_text: str = ""


@dataclass
class DocumentModel:
    title: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""
    comments: list[str] = field(default_factory=list)
    tracked_changes_count: int = 0
    bookmarks: list[str] = field(default_factory=list)
    page_setup: DocPageSetup = field(default_factory=DocPageSetup)
    blocks: list[DocBlock] = field(default_factory=list)
    source_warnings: list[str] = field(default_factory=list)


def _decode_text_bytes(raw: bytes, preferred_encoding: str = "utf-8") -> str:
    for enc in (preferred_encoding, "utf-8-sig", "utf-8"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    detected = chardet.detect(raw)
    enc = detected.get("encoding") or "latin-1"
    return raw.decode(enc, errors="replace")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _prepare_ooxml_word_copy(source_path: Path, work_dir: Path, strip_macros: bool = True) -> Path:
    """Create a normalized DOCX copy inside work_dir so python-docx opens DOCM/DOTX/DOTM cleanly."""
    inspect_archive(source_path, raise_on_violation=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    staged = work_dir / f"_norm_{source_path.stem}.docx"
    with zipfile.ZipFile(source_path, "r") as zin, zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if strip_macros and item.filename.lower().endswith("vbaproject.bin"):
                continue
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                for old, new in (
                    (b"wordprocessingml.template.main+xml", b"wordprocessingml.document.main+xml"),
                    (b"wordprocessingml.document.macroEnabled.main+xml", b"wordprocessingml.document.main+xml"),
                    (b"wordprocessingml.template.macroEnabled.main+xml", b"wordprocessingml.document.main+xml"),
                    (b"ms-word.document.macroEnabled.12", b"wordprocessingml.document.main+xml"),
                    (b"ms-word.document.macroEnabled.main+xml", b"wordprocessingml.document.main+xml"),
                ):
                    data = data.replace(old, new)
            zout.writestr(item, data)
    return staged


def inspect_document_file(
    path: Path,
    base_inspection: FileInspection | None = None,
    *,
    custom_font_paths: tuple[Path, ...] = (),
) -> FileInspection:
    """Inspect document/markup file for fonts, metadata, macros, XXE, and structure."""
    validated = validate_input_file(path, allow_symlinks=False)
    ext = validated.suffix.lower().lstrip(".")
    danger_report = inspect_dangerous_file(validated, raise_on_dangerous=False)

    info = base_inspection or FileInspection(
        path=validated,
        filename=validated.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.DOCUMENT,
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

    if ext in {"docx", "docm", "dotx", "dotm"}:
        fonts, missing = inspect_docx_fonts(validated, custom_font_paths=custom_font_paths)
        info.fonts = fonts
        info.missing_fonts = missing
        try:
            with zipfile.ZipFile(validated, "r") as zf:
                names = set(zf.namelist())
                if "docProps/core.xml" in names:
                    root = parse_xml_safely(zf.read("docProps/core.xml"))
                    for el in root.iter():
                        lt = _local_tag(el.tag)
                        if lt in {"title", "creator", "subject", "keywords", "description"} and el.text:
                            info.metadata[lt if lt != "creator" else "author"] = el.text.strip()
                if "word/comments.xml" in names:
                    croot = parse_xml_safely(zf.read("word/comments.xml"))
                    info.technical_details["comments_count"] = sum(
                        1 for e in croot.iter() if _local_tag(e.tag) == "comment"
                    )
                if "word/document.xml" in names:
                    droot = parse_xml_safely(zf.read("word/document.xml"))
                    ins_cnt = sum(1 for e in droot.iter() if _local_tag(e.tag) == "ins")
                    del_cnt = sum(1 for e in droot.iter() if _local_tag(e.tag) == "del")
                    if ins_cnt or del_cnt:
                        info.technical_details["tracked_changes"] = ins_cnt + del_cnt
        except Exception as exc:
            info.warnings.append(f"Partial OOXML inspection: {exc}")
        if missing:
            info.warnings.append(f"Missing unembedded fonts: {', '.join(missing)}")

    elif ext in {"odt", "ott"}:
        fonts, missing = inspect_odf_fonts(validated, custom_font_paths=custom_font_paths)
        info.fonts = fonts
        info.missing_fonts = missing
        try:
            with zipfile.ZipFile(validated, "r") as zf:
                if "meta.xml" in zf.namelist():
                    mroot = parse_xml_safely(zf.read("meta.xml"))
                    for el in mroot.iter():
                        lt = _local_tag(el.tag)
                        if lt in {"title", "creator", "subject", "keyword", "initial-creator"} and el.text:
                            key = "author" if "creator" in lt else ("keywords" if lt == "keyword" else lt)
                            info.metadata.setdefault(key, el.text.strip())
        except Exception as exc:
            info.warnings.append(f"Partial ODF inspection: {exc}")
        if missing:
            info.warnings.append(f"Missing unembedded fonts: {', '.join(missing)}")

    elif ext in {"html", "htm", "xhtml"}:
        raw = validated.read_bytes()
        text = _decode_text_bytes(raw)
        soup = BeautifulSoup(text, "lxml")
        if soup.title and soup.title.string:
            info.metadata["title"] = soup.title.string.strip()
        for meta in soup.find_all("meta"):
            name = (meta.get("name") or "").lower()
            content = meta.get("content")
            if name in {"author", "keywords", "description", "subject"} and content:
                info.metadata[name] = str(content)

    return info


def read_docx(source_path: Path, work_dir: Path, options: ConversionOptions) -> DocumentModel:
    """Read DOCX/DOCM/DOTX/DOTM into DocumentModel with font/metadata/layout fidelity."""
    fonts, missing = inspect_docx_fonts(source_path, custom_font_paths=options.custom_font_paths)
    font_warnings = enforce_font_policy(
        missing,
        options,
        allow_visual_preserve=False,
        context_label=source_path.name,
    )

    with zipfile.ZipFile(source_path, "r") as zf:
        znames = set(zf.namelist())
        comments: list[str] = []
        if "word/comments.xml" in znames:
            croot = parse_xml_safely(zf.read("word/comments.xml"))
            for cel in croot.iter():
                if _local_tag(cel.tag) == "comment":
                    author = cel.attrib.get(qn("w:author")) or cel.attrib.get("author") or "Reviewer"
                    txt = "".join(t.text or "" for t in cel.iter() if _local_tag(t.tag) == "t").strip()
                    if txt:
                        comments.append(f"[{author}] {txt}")

    staged = _prepare_ooxml_word_copy(source_path, work_dir)
    doc = docx.Document(str(staged))

    model = DocumentModel(
        title=doc.core_properties.title or "",
        author=doc.core_properties.author or "",
        subject=doc.core_properties.subject or "",
        keywords=doc.core_properties.keywords or "",
        comments=comments,
        source_warnings=font_warnings,
    )

    if doc.sections:
        sec = doc.sections[0]
        w_pt = sec.page_width.pt if sec.page_width else 595.0
        h_pt = sec.page_height.pt if sec.page_height else 842.0
        model.page_setup = DocPageSetup(
            width_pt=float(w_pt),
            height_pt=float(h_pt),
            margin_top_pt=float(sec.top_margin.pt if sec.top_margin else 54.0),
            margin_right_pt=float(sec.right_margin.pt if sec.right_margin else 54.0),
            margin_bottom_pt=float(sec.bottom_margin.pt if sec.bottom_margin else 54.0),
            margin_left_pt=float(sec.left_margin.pt if sec.left_margin else 54.0),
            orientation="landscape" if sec.orientation == WD_ORIENT.LANDSCAPE or w_pt > h_pt else "portrait",
            header_text="\n".join(p.text for p in sec.header.paragraphs if p.text.strip()),
            footer_text="\n".join(p.text for p in sec.footer.paragraphs if p.text.strip()),
        )

    # Extract hyperlink relationship targets
    rel_urls: dict[str, str] = {}
    for rel_id, rel in doc.part.rels.items():
        if "hyperlink" in rel.reltype:
            rel_urls[rel_id] = rel.target_ref

    # Iterate body children in document order (paragraphs & tables)
    body = doc.element.body
    para_map = {p._element: p for p in doc.paragraphs}
    table_map = {t._element: t for t in doc.tables}

    for child in body:
        tag = _local_tag(child.tag)
        if tag == "p" and child in para_map:
            p = para_map[child]
            style_name = (p.style.name or "") if p.style else ""
            runs: list[DocRun] = []

            # Walk paragraph XML to preserve hyperlinks + runs + tracked insertions
            for p_child in child:
                ptag = _local_tag(p_child.tag)
                if ptag == "bookmarkStart":
                    bname = p_child.get(qn("w:name"))
                    if bname and not bname.startswith("_"):
                        model.bookmarks.append(bname)
                elif ptag == "ins":
                    model.tracked_changes_count += 1
                    for r_el in p_child.findall(qn("w:r")):
                        t_txt = "".join(t.text or "" for t in r_el.findall(qn("w:t")))
                        if t_txt:
                            runs.append(DocRun(text=t_txt))
                elif ptag == "del":
                    model.tracked_changes_count += 1
                elif ptag == "hyperlink":
                    rid = p_child.get(qn("r:id"))
                    href = rel_urls.get(rid or "", "")
                    htext = "".join(t.text or "" for t in p_child.iter() if _local_tag(t.tag) == "t")
                    if htext:
                        runs.append(DocRun(text=htext, link_url=href or None, underline=True))
                elif ptag == "r":
                    # Check for embedded drawing/blip images inside run
                    for blip in p_child.iter():
                        if _local_tag(blip.tag) == "blip":
                            embed_rid = blip.get(qn("r:embed"))
                            if embed_rid and embed_rid in doc.part.related_parts:
                                img_part = doc.part.related_parts[embed_rid]
                                ctype = getattr(img_part, "content_type", "image/png")
                                img_ext = ctype.split("/")[-1].replace("jpeg", "jpg")
                                model.blocks.append(
                                    DocBlock(kind="image", image_bytes=img_part.blob, image_ext=img_ext)
                                )
                    r_txt = "".join(t.text or "" for t in p_child.findall(qn("w:t")))
                    if not r_txt:
                        continue
                    rpr = p_child.find(qn("w:rPr"))
                    is_bold = False
                    is_italic = False
                    is_ul = False
                    fname = None
                    fsize = None
                    color_hex = None
                    if rpr is not None:
                        b_el = rpr.find(qn("w:b"))
                        is_bold = b_el is not None and b_el.get(qn("w:val"), "1") not in ("0", "false")
                        i_el = rpr.find(qn("w:i"))
                        is_italic = i_el is not None and i_el.get(qn("w:val"), "1") not in ("0", "false")
                        u_el = rpr.find(qn("w:u"))
                        is_ul = u_el is not None and u_el.get(qn("w:val"), "single") != "none"
                        rf = rpr.find(qn("w:rFonts"))
                        if rf is not None:
                            fname = rf.get(qn("w:ascii")) or rf.get(qn("w:hAnsi"))
                        sz = rpr.find(qn("w:sz"))
                        if sz is not None and sz.get(qn("w:val")):
                            try:
                                fsize = int(sz.get(qn("w:val"))) / 2.0
                            except ValueError:
                                pass
                        col = rpr.find(qn("w:color"))
                        if col is not None and col.get(qn("w:val")) not in (None, "auto"):
                            color_hex = col.get(qn("w:val"))
                    runs.append(
                        DocRun(
                            text=r_txt,
                            bold=is_bold,
                            italic=is_italic,
                            underline=is_ul,
                            font_name=fname,
                            font_size_pt=fsize,
                            color_hex=color_hex,
                        )
                    )

            if not runs and p.text:
                runs = [DocRun(text=p.text)]

            if style_name.startswith("Heading"):
                try:
                    lvl = max(1, min(6, int(style_name.replace("Heading", "").strip() or "1")))
                except ValueError:
                    lvl = 1
                model.blocks.append(DocBlock(kind="heading", level=lvl, runs=runs))
            elif style_name == "Title":
                model.blocks.append(DocBlock(kind="heading", level=1, runs=runs))
            elif "List" in style_name or (
                child.find(qn("w:pPr")) is not None
                and child.find(qn("w:pPr")).find(qn("w:numPr")) is not None
            ):
                model.blocks.append(DocBlock(kind="list_item", ordered="Number" in style_name, runs=runs))
            elif runs:
                model.blocks.append(DocBlock(kind="paragraph", runs=runs))

        elif tag == "tbl" and child in table_map:
            tbl = table_map[child]
            rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
            if rows:
                model.blocks.append(DocBlock(kind="table", rows=rows))

    return model


def read_odt(source_path: Path, work_dir: Path, options: ConversionOptions) -> DocumentModel:
    """Read ODT/OTT into DocumentModel via odfpy + hardened XML inspection."""
    _, missing = inspect_odf_fonts(source_path, custom_font_paths=options.custom_font_paths)
    font_warnings = enforce_font_policy(
        missing, options, allow_visual_preserve=False, context_label=source_path.name
    )

    inspect_archive(source_path, raise_on_violation=True)
    model = DocumentModel(source_warnings=font_warnings)

    with zipfile.ZipFile(source_path, "r") as zf:
        znames = set(zf.namelist())
        if "meta.xml" in znames:
            mroot = parse_xml_safely(zf.read("meta.xml"))
            for el in mroot.iter():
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
                elif lt == "keyword":
                    model.keywords = txt

        if "styles.xml" in znames:
            sroot = parse_xml_safely(zf.read("styles.xml"))
            for el in sroot.iter():
                if _local_tag(el.tag) == "page-layout-properties":
                    pw = el.attrib.get("{urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0}page-width", "")
                    ph = el.attrib.get("{urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0}page-height", "")
                    if pw.endswith("cm"):
                        model.page_setup.width_pt = float(pw[:-2]) * 28.3465
                    elif pw.endswith("in"):
                        model.page_setup.width_pt = float(pw[:-2]) * 72.0
                    if ph.endswith("cm"):
                        model.page_setup.height_pt = float(ph[:-2]) * 28.3465
                    elif ph.endswith("in"):
                        model.page_setup.height_pt = float(ph[:-2]) * 72.0
                    if model.page_setup.width_pt > model.page_setup.height_pt:
                        model.page_setup.orientation = "landscape"

        if "content.xml" in znames:
            croot = parse_xml_safely(zf.read("content.xml"))
            body_text = None
            for el in croot.iter():
                if _local_tag(el.tag) == "text" and el.tag.startswith("{urn:oasis:names:tc:opendocument:xmlns:office:"):
                    body_text = el
                    break
            if body_text is not None:
                def _extract_runs(node: ET.Element) -> list[DocRun]:
                    runs: list[DocRun] = []
                    if node.text:
                        runs.append(DocRun(text=node.text))
                    for ch in node:
                        lt = _local_tag(ch.tag)
                        if lt == "a":
                            href = ch.attrib.get("{http://www.w3.org/1999/xlink}href")
                            txt = "".join(ch.itertext())
                            if txt:
                                runs.append(DocRun(text=txt, link_url=href, underline=True))
                        elif lt == "s":
                            cnt = int(ch.attrib.get("{urn:oasis:names:tc:opendocument:xmlns:text:1.0}c", "1"))
                            runs.append(DocRun(text=" " * cnt))
                        elif lt == "tab":
                            runs.append(DocRun(text="\t"))
                        elif lt == "line-break":
                            runs.append(DocRun(text="\n"))
                        else:
                            runs.extend(_extract_runs(ch))
                        if ch.tail:
                            runs.append(DocRun(text=ch.tail))
                    return runs

                for child in body_text:
                    lt = _local_tag(child.tag)
                    if lt == "h":
                        lvl = int(child.attrib.get("{urn:oasis:names:tc:opendocument:xmlns:text:1.0}outline-level", "1"))
                        runs = _extract_runs(child)
                        if runs:
                            model.blocks.append(DocBlock(kind="heading", level=max(1, min(6, lvl)), runs=runs))
                    elif lt == "p":
                        runs = _extract_runs(child)
                        if any(r.text.strip() for r in runs):
                            model.blocks.append(DocBlock(kind="paragraph", runs=runs))
                    elif lt == "list":
                        for li in child:
                            if _local_tag(li.tag) == "list-item":
                                txt = "".join(li.itertext()).strip()
                                if txt:
                                    model.blocks.append(DocBlock(kind="list_item", runs=[DocRun(text=txt)]))
                    elif lt == "table":
                        rows: list[list[str]] = []
                        for tr in child:
                            if _local_tag(tr.tag) == "table-row":
                                row_vals = [
                                    "".join(tc.itertext()).strip()
                                    for tc in tr
                                    if _local_tag(tc.tag) in {"table-cell", "covered-table-cell"}
                                ]
                                if row_vals:
                                    rows.append(row_vals)
                        if rows:
                            model.blocks.append(DocBlock(kind="table", rows=rows))

    return model


def read_rtf(source_path: Path, options: ConversionOptions) -> DocumentModel:
    raw_bytes = source_path.read_bytes()
    raw_text = _decode_text_bytes(raw_bytes, "cp1252")
    plain = rtf_to_text(raw_text, errors="ignore")

    model = DocumentModel()
    for field_name, tag in (("title", "title"), ("author", "author"), ("subject", "subject")):
        m = re.search(rf"\{{\\{tag}\s+([^}}]+)\}}", raw_text)
        if m:
            setattr(model, field_name, m.group(1).strip())

    pw_m = re.search(r"\\paperw(\d+)", raw_text)
    ph_m = re.search(r"\\paperh(\d+)", raw_text)
    if pw_m:
        model.page_setup.width_pt = int(pw_m.group(1)) / 20.0
    if ph_m:
        model.page_setup.height_pt = int(ph_m.group(1)) / 20.0

    for line in plain.splitlines():
        s = line.strip()
        if s:
            model.blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=s)]))
    return model


def _html_to_model(html_text: str) -> DocumentModel:
    cleaned_html = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", html_text, flags=re.IGNORECASE)
    soup = BeautifulSoup(cleaned_html, "lxml")
    model = DocumentModel()
    if soup.title and soup.title.string:
        model.title = soup.title.string.strip()
    for meta in soup.find_all("meta"):
        name = (meta.get("name") or "").lower()
        content = meta.get("content")
        if name == "author" and content:
            model.author = str(content)
        elif name == "subject" and content:
            model.subject = str(content)
        elif name == "keywords" and content:
            model.keywords = str(content)

    root = soup.body or soup

    def _inline_runs(el: Any, bold: bool = False, italic: bool = False, code: bool = False, link: str | None = None) -> list[DocRun]:
        runs: list[DocRun] = []
        for child in el.children:
            if isinstance(child, str):
                txt = str(child)
                if txt:
                    runs.append(DocRun(text=txt, bold=bold, italic=italic, code=code, link_url=link))
            else:
                name = (child.name or "").lower()
                if name in {"strong", "b"}:
                    runs.extend(_inline_runs(child, True, italic, code, link))
                elif name in {"em", "i"}:
                    runs.extend(_inline_runs(child, bold, True, code, link))
                elif name in {"code", "kbd", "samp"}:
                    runs.extend(_inline_runs(child, bold, italic, True, link))
                elif name == "a":
                    href = child.get("href")
                    runs.extend(_inline_runs(child, bold, italic, code, str(href) if href else link))
                elif name == "br":
                    runs.append(DocRun(text="\n"))
                else:
                    runs.extend(_inline_runs(child, bold, italic, code, link))
        return runs

    def _walk_container(container: Any) -> None:
        for child in container.children:
            if isinstance(child, str):
                if child.strip():
                    model.blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=child.strip())]))
                continue
            tag = (child.name or "").lower()
            if tag in {"script", "style"}:
                continue
            if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                runs = _inline_runs(child)
                if runs:
                    model.blocks.append(DocBlock(kind="heading", level=int(tag[1]), runs=runs))
            elif tag in {"p", "blockquote"}:
                runs = _inline_runs(child)
                if any(r.text.strip() for r in runs):
                    model.blocks.append(DocBlock(kind="paragraph", runs=runs))
            elif tag == "pre":
                txt = child.get_text()
                if txt.strip():
                    model.blocks.append(DocBlock(kind="code", runs=[DocRun(text=txt.rstrip("\n"), code=True)]))
            elif tag in {"ul", "ol"}:
                ordered = tag == "ol"
                for li in child.find_all("li", recursive=False):
                    runs = _inline_runs(li)
                    if runs:
                        model.blocks.append(DocBlock(kind="list_item", ordered=ordered, runs=runs))
            elif tag == "table":
                rows: list[list[str]] = []
                for tr in child.find_all("tr"):
                    cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                    if cells:
                        rows.append(cells)
                if rows:
                    model.blocks.append(DocBlock(kind="table", rows=rows))
            elif tag in {"div", "section", "article", "main", "header", "body", "span"}:
                _walk_container(child)

    _walk_container(root)
    return model


def read_html(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    return _html_to_model(text)


def read_md(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    rendered = md_lib.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    model = _html_to_model(f"<html><body>{rendered}</body></html>")
    if not model.title:
        for blk in model.blocks:
            if blk.kind == "heading" and blk.level == 1:
                model.title = "".join(r.text for r in blk.runs).strip()
                break
    return model


def read_txt(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    model = DocumentModel(title=source_path.stem)
    for para in re.split(r"\r?\n\s*\r?\n", text.strip()):
        cleaned = para.strip()
        if cleaned:
            model.blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=cleaned)]))
    return model


def read_xml(source_path: Path, options: ConversionOptions) -> DocumentModel:
    raw = source_path.read_bytes()
    root = parse_xml_safely(raw)
    model = DocumentModel(title=source_path.stem)

    def _walk(node: ET.Element, depth: int = 1) -> None:
        tag = _local_tag(node.tag)
        txt = (node.text or "").strip()
        children = list(node)
        if children:
            if depth <= 4:
                model.blocks.append(DocBlock(kind="heading", level=min(6, depth), runs=[DocRun(text=tag)]))
            if txt:
                model.blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=txt)]))
            for ch in children:
                _walk(ch, depth + 1)
        elif txt:
            model.blocks.append(
                DocBlock(
                    kind="paragraph",
                    runs=[DocRun(text=f"{tag}: ", bold=True), DocRun(text=txt)],
                )
            )

    _walk(root, 1)
    if not model.blocks:
        model.blocks.append(DocBlock(kind="code", runs=[DocRun(text=raw.decode("utf-8", errors="replace"), code=True)]))
    return model


def _parse_inline_markup(text: str, mode: str) -> list[DocRun]:
    """Parse inline bold/italic/code/links for TeX, RST, or AsciiDoc."""
    if mode == "tex":
        pattern = re.compile(r"\\(textbf|textit|texttt|emph)\{([^{}]*)\}|\\href\{([^{}]*)\}\{([^{}]*)\}")
        runs: list[DocRun] = []
        pos = 0
        for m in pattern.finditer(text):
            if m.start() > pos:
                runs.append(DocRun(text=text[pos : m.start()]))
            cmd, arg, url, ltext = m.groups()
            if cmd == "textbf":
                runs.append(DocRun(text=arg, bold=True))
            elif cmd in {"textit", "emph"}:
                runs.append(DocRun(text=arg, italic=True))
            elif cmd == "texttt":
                runs.append(DocRun(text=arg, code=True))
            elif url is not None:
                runs.append(DocRun(text=ltext, link_url=url, underline=True))
            pos = m.end()
        if pos < len(text):
            runs.append(DocRun(text=text[pos:]))
        return runs or [DocRun(text=text)]

    if mode == "rst":
        pattern = re.compile(r"``([^`]+)``|\*\*([^*]+)\*\*|\*([^*]+)\*|`([^`<]+)\s*<([^>]+)>`_")
    else:  # adoc
        pattern = re.compile(r"`([^`]+)`|\*([^*]+)\*|_([^_]+)_|(https?://[^\s\[]+)\[([^\]]+)\]")

    runs = []
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            runs.append(DocRun(text=text[pos : m.start()]))
        g = m.groups()
        if g[0] is not None:
            runs.append(DocRun(text=g[0], code=True))
        elif g[1] is not None:
            runs.append(DocRun(text=g[1], bold=True))
        elif g[2] is not None:
            runs.append(DocRun(text=g[2], italic=True))
        elif g[3] is not None and g[4] is not None:
            if mode == "rst":
                runs.append(DocRun(text=g[3].strip(), link_url=g[4].strip(), underline=True))
            else:
                runs.append(DocRun(text=g[4].strip(), link_url=g[3].strip(), underline=True))
        pos = m.end()
    if pos < len(text):
        runs.append(DocRun(text=text[pos:]))
    return runs or [DocRun(text=text)]


def read_tex(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    model = DocumentModel()
    for attr, cmd in (("title", "title"), ("author", "author")):
        m = re.search(rf"\\{cmd}\{{([^{{}}]*)\}}", text)
        if m:
            setattr(model, attr, m.group(1).strip())

    body_m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", text, re.DOTALL)
    body = body_m.group(1) if body_m else text
    body = re.sub(r"\\maketitle\b", "", body)

    lines = body.splitlines()
    i = 0
    para_buf: list[str] = []

    def _flush_para() -> None:
        if para_buf:
            joined = " ".join(x.strip() for x in para_buf if x.strip())
            if joined:
                model.blocks.append(DocBlock(kind="paragraph", runs=_parse_inline_markup(joined, "tex")))
            para_buf.clear()

    while i < len(lines):
        line = lines[i].strip()
        if not line or line.startswith("%"):
            _flush_para()
            i += 1
            continue
        sec_m = re.match(r"\\(part|chapter|section|subsection|subsubsection)\*?\{([^{}]*)\}", line)
        if sec_m:
            _flush_para()
            lvl_map = {"part": 1, "chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4}
            model.blocks.append(
                DocBlock(kind="heading", level=lvl_map[sec_m.group(1)], runs=_parse_inline_markup(sec_m.group(2), "tex"))
            )
            i += 1
            continue
        if line.startswith("\\begin{itemize}") or line.startswith("\\begin{enumerate}"):
            _flush_para()
            ordered = "enumerate" in line
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("\\end{"):
                li = lines[i].strip()
                if li.startswith("\\item"):
                    item_txt = li[5:].strip()
                    model.blocks.append(
                        DocBlock(kind="list_item", ordered=ordered, runs=_parse_inline_markup(item_txt, "tex"))
                    )
                i += 1
            i += 1
            continue
        if line.startswith("\\begin{verbatim}") or line.startswith("\\begin{lstlisting}"):
            _flush_para()
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("\\end{"):
                code_lines.append(lines[i])
                i += 1
            model.blocks.append(DocBlock(kind="code", runs=[DocRun(text="\n".join(code_lines), code=True)]))
            i += 1
            continue
        if line.startswith("\\begin{tabular}"):
            _flush_para()
            rows: list[list[str]] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("\\end{tabular}"):
                row_s = lines[i].strip()
                if row_s and not row_s.startswith("\\hline"):
                    row_s = row_s.rstrip("\\").strip()
                    rows.append([c.strip() for c in row_s.split("&")])
                i += 1
            if rows:
                model.blocks.append(DocBlock(kind="table", rows=rows))
            i += 1
            continue
        para_buf.append(line)
        i += 1
    _flush_para()
    return model


def read_rst(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    lines = text.splitlines()
    model = DocumentModel()
    heading_chars = "=-~^\"`#+"
    heading_order: list[str] = []
    i = 0
    para_buf: list[str] = []

    def _flush() -> None:
        if para_buf:
            model.blocks.append(DocBlock(kind="paragraph", runs=_parse_inline_markup(" ".join(para_buf), "rst")))
            para_buf.clear()

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            _flush()
            i += 1
            continue
        if i + 1 < len(lines) and len(lines[i + 1].strip()) >= 3:
            nxt = lines[i + 1].strip()
            if len(set(nxt)) == 1 and nxt[0] in heading_chars and len(nxt) >= len(stripped):
                _flush()
                ch = nxt[0]
                if ch not in heading_order:
                    heading_order.append(ch)
                lvl = min(6, heading_order.index(ch) + 1)
                if lvl == 1 and not model.title:
                    model.title = stripped
                model.blocks.append(DocBlock(kind="heading", level=lvl, runs=_parse_inline_markup(stripped, "rst")))
                i += 2
                continue
        if stripped.startswith(".. code-block::"):
            _flush()
            lang = stripped.split("::", 1)[1].strip()
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            code_lines: list[str] = []
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                code_lines.append(lines[i].lstrip())
                i += 1
            model.blocks.append(DocBlock(kind="code", language=lang, runs=[DocRun(text="\n".join(code_lines).rstrip(), code=True)]))
            continue
        if re.match(r"^[-*+]\s+", stripped):
            _flush()
            model.blocks.append(DocBlock(kind="list_item", ordered=False, runs=_parse_inline_markup(stripped[2:].strip(), "rst")))
            i += 1
            continue
        if re.match(r"^\d+\.\s+", stripped):
            _flush()
            txt = re.sub(r"^\d+\.\s+", "", stripped)
            model.blocks.append(DocBlock(kind="list_item", ordered=True, runs=_parse_inline_markup(txt, "rst")))
            i += 1
            continue
        para_buf.append(stripped)
        i += 1
    _flush()
    return model


def read_adoc(source_path: Path, options: ConversionOptions) -> DocumentModel:
    text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    lines = text.splitlines()
    model = DocumentModel()
    i = 0
    para_buf: list[str] = []

    def _flush() -> None:
        if para_buf:
            model.blocks.append(DocBlock(kind="paragraph", runs=_parse_inline_markup(" ".join(para_buf), "adoc")))
            para_buf.clear()

    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            _flush()
            i += 1
            continue
        if stripped.startswith(":author:"):
            model.author = stripped.split(":", 2)[2].strip()
            i += 1
            continue
        hm = re.match(r"^(={1,6})\s+(.+)$", stripped)
        if hm:
            _flush()
            lvl = len(hm.group(1))
            if lvl == 1 and not model.title:
                model.title = hm.group(2).strip()
            model.blocks.append(DocBlock(kind="heading", level=lvl, runs=_parse_inline_markup(hm.group(2).strip(), "adoc")))
            i += 1
            continue
        if stripped in {"----", "...."}:
            _flush()
            delim = stripped
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip() != delim:
                code_lines.append(lines[i])
                i += 1
            model.blocks.append(DocBlock(kind="code", runs=[DocRun(text="\n".join(code_lines), code=True)]))
            i += 1
            continue
        if stripped == "|===":
            _flush()
            rows: list[list[str]] = []
            i += 1
            while i < len(lines) and lines[i].strip() != "|===":
                row_s = lines[i].strip()
                if row_s.startswith("|"):
                    cells = [c.strip() for c in row_s.split("|")[1:]]
                    if cells:
                        rows.append(cells)
                i += 1
            if rows:
                model.blocks.append(DocBlock(kind="table", rows=rows))
            i += 1
            continue
        if re.match(r"^\*+\s+", stripped):
            _flush()
            txt = re.sub(r"^\*+\s+", "", stripped)
            model.blocks.append(DocBlock(kind="list_item", ordered=False, runs=_parse_inline_markup(txt, "adoc")))
            i += 1
            continue
        if re.match(r"^\.+\s+", stripped):
            _flush()
            txt = re.sub(r"^\.+\s+", "", stripped)
            model.blocks.append(DocBlock(kind="list_item", ordered=True, runs=_parse_inline_markup(txt, "adoc")))
            i += 1
            continue
        para_buf.append(stripped)
        i += 1
    _flush()
    return model


def read_py(source_path: Path, options: ConversionOptions) -> tuple[DocumentModel, str]:
    code_text = _decode_text_bytes(source_path.read_bytes(), options.encoding)
    model = DocumentModel(title=source_path.name)
    model.blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=source_path.name)]))
    model.blocks.append(DocBlock(kind="code", language="python", runs=[DocRun(text=code_text, code=True)]))
    return model, code_text


def read_ole2_doc(source_path: Path) -> DocumentModel:
    """Pure-Python best-effort OLE2 .doc/.dot text extractor (when LibreOffice is absent)."""
    data = source_path.read_bytes()
    if not data.startswith(_OLE2_MAGIC):
        # Some .doc files in the wild are actually RTF or HTML
        if data.lstrip().startswith(b"{\\rtf"):
            return read_rtf(source_path, ConversionOptions())
        if b"<html" in data[:512].lower():
            return _html_to_model(_decode_text_bytes(data))
        raise DocumentEngineError("File is not a valid OLE2 Word binary (.doc/.dot).")

    # Extract readable ASCII/UTF-16LE runs from WordDocument stream heuristic
    text_chunks: list[str] = []
    for m in re.finditer(rb"(?:[\x20-\x7e\r\n\t]{12,})|(?:(?:[\x20-\x7e]\x00){8,})", data):
        chunk = m.group(0)
        if b"\x00" in chunk:
            decoded = chunk.decode("utf-16-le", errors="ignore")
        else:
            decoded = chunk.decode("cp1252", errors="ignore")
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]+", " ", decoded).strip()
        if len(cleaned) >= 6 and not cleaned.startswith(("Root Entry", "WordDocument", "Microsoft Word")):
            text_chunks.append(cleaned)

    model = DocumentModel(
        title=source_path.stem,
        source_warnings=[
            "Extracted via pure-Python OLE2 reader (partial fidelity; install LibreOffice for full legacy .doc/.dot layout)."
        ],
    )
    for chunk in text_chunks:
        model.blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=chunk)]))
    return model


def _add_docx_hyperlink(paragraph: Any, url: str, text: str) -> None:
    part = paragraph.part
    r_id = part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")
    c = OxmlElement("w:color")
    c.set(qn("w:val"), "0563C1")
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rPr.append(c)
    rPr.append(u)
    new_run.append(rPr)
    t = OxmlElement("w:t")
    t.text = text
    new_run.append(t)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


def _apply_docx_rfonts(rPr: Any, font_name: str, *, rtl: bool = False) -> None:
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), font_name)
    rFonts.set(qn("w:hAnsi"), font_name)
    rFonts.set(qn("w:cs"), font_name)
    rFonts.set(qn("w:eastAsia"), font_name)
    if rtl and rPr.find(qn("w:rtl")) is None:
        rPr.append(OxmlElement("w:rtl"))


def _apply_docx_run_style(run: Any, r: DocRun) -> None:
    run.bold = r.bold
    run.italic = r.italic
    run.underline = r.underline
    if r.font_size_pt:
        run.font.size = Pt(r.font_size_pt)
    if r.color_hex and re.fullmatch(r"[0-9A-Fa-f]{6}", r.color_hex):
        run.font.color.rgb = RGBColor.from_string(r.color_hex)
    rtl = is_rtl_text(r.text)
    if r.font_name:
        run.font.name = r.font_name
        _apply_docx_rfonts(run._element.get_or_add_rPr(), r.font_name, rtl=rtl)
    elif rtl:
        run._element.get_or_add_rPr().append(OxmlElement("w:rtl"))


def write_docx(
    model: DocumentModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    as_template: bool = False,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    doc = docx.Document()
    if options.preserve_metadata:
        if model.title:
            doc.core_properties.title = model.title
        if model.author:
            doc.core_properties.author = model.author
        if model.subject:
            doc.core_properties.subject = model.subject
        if model.keywords:
            doc.core_properties.keywords = model.keywords

    # Set Normal style default font (all 4 script slots) from dominant font if present
    font_counts: dict[str, int] = {}
    for blk in model.blocks:
        for r in blk.runs:
            if r.font_name and r.text.strip():
                font_counts[r.font_name] = font_counts.get(r.font_name, 0) + len(r.text)
    if font_counts:
        dominant_font = max(font_counts, key=lambda k: font_counts[k])
        try:
            normal_style = doc.styles["Normal"]
            normal_style.font.name = dominant_font
            _apply_docx_rfonts(normal_style.element.get_or_add_rPr(), dominant_font)
        except Exception:
            pass

    sec = doc.sections[0]
    sec.page_width = Pt(model.page_setup.width_pt)
    sec.page_height = Pt(model.page_setup.height_pt)
    sec.top_margin = Pt(model.page_setup.margin_top_pt)
    sec.right_margin = Pt(model.page_setup.margin_right_pt)
    sec.bottom_margin = Pt(model.page_setup.margin_bottom_pt)
    sec.left_margin = Pt(model.page_setup.margin_left_pt)
    sec.orientation = (
        WD_ORIENT.LANDSCAPE if model.page_setup.orientation == "landscape" else WD_ORIENT.PORTRAIT
    )
    if model.page_setup.header_text:
        sec.header.paragraphs[0].text = model.page_setup.header_text
    if model.page_setup.footer_text:
        sec.footer.paragraphs[0].text = model.page_setup.footer_text

    def _maybe_set_bidi(p: Any, runs: list[DocRun]) -> None:
        joined = "".join(r.text for r in runs)
        if is_rtl_text(joined):
            pPr = p._element.get_or_add_pPr()
            if pPr.find(qn("w:bidi")) is None:
                pPr.append(OxmlElement("w:bidi"))

    for blk in model.blocks:
        if blk.kind == "heading":
            p = doc.add_heading(level=max(1, min(6, blk.level)))
            _maybe_set_bidi(p, blk.runs)
            for r in blk.runs:
                if r.link_url:
                    _add_docx_hyperlink(p, r.link_url, r.text)
                else:
                    run = p.add_run(r.text)
                    _apply_docx_run_style(run, r)
        elif blk.kind == "list_item":
            p = doc.add_paragraph(style="List Number" if blk.ordered else "List Bullet")
            _maybe_set_bidi(p, blk.runs)
            for r in blk.runs:
                if r.link_url:
                    _add_docx_hyperlink(p, r.link_url, r.text)
                else:
                    run = p.add_run(r.text)
                    _apply_docx_run_style(run, r)
        elif blk.kind == "code":
            p = doc.add_paragraph()
            for r in blk.runs:
                run = p.add_run(r.text)
                run.font.name = "Consolas"
                _apply_docx_rfonts(run._element.get_or_add_rPr(), "Consolas")
                run.font.size = Pt(9.5)
        elif blk.kind == "table" and blk.rows:
            cols = max(len(r) for r in blk.rows)
            tbl = doc.add_table(rows=len(blk.rows), cols=cols)
            tbl.style = "Table Grid"
            for r_idx, row_vals in enumerate(blk.rows):
                for c_idx in range(cols):
                    tbl.cell(r_idx, c_idx).text = row_vals[c_idx] if c_idx < len(row_vals) else ""
        elif blk.kind == "image" and blk.image_bytes:
            p = doc.add_paragraph()
            try:
                p.add_run().add_picture(io.BytesIO(blk.image_bytes))
            except Exception:
                pass
        elif blk.kind == "page_break":
            doc.add_page_break()
        else:
            p = doc.add_paragraph()
            _maybe_set_bidi(p, blk.runs)
            for r in blk.runs:
                if r.link_url:
                    _add_docx_hyperlink(p, r.link_url, r.text)
                else:
                    run = p.add_run(r.text)
                    _apply_docx_run_style(run, r)

    if model.comments:
        doc.add_heading("Document Comments", level=2)
        for c in model.comments:
            doc.add_paragraph(c, style="List Bullet")

    if not as_template:
        doc.save(str(target_path))
        return

    tmp_docx = work_dir / f"_tpl_{target_path.stem}.docx"
    doc.save(str(tmp_docx))
    with zipfile.ZipFile(tmp_docx, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(
                    b"wordprocessingml.document.main+xml",
                    b"wordprocessingml.template.main+xml",
                )
            zout.writestr(item, data)


def write_odt(
    model: DocumentModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    as_template: bool = False,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    odoc = OpenDocumentText()

    if options.preserve_metadata:
        if model.title:
            odoc.meta.addElement(odf_dc.Title(text=model.title))
        if model.author:
            odoc.meta.addElement(odf_meta.InitialCreator(text=model.author))
        if model.subject:
            odoc.meta.addElement(odf_dc.Subject(text=model.subject))
        if model.keywords:
            odoc.meta.addElement(odf_meta.Keyword(text=model.keywords))

    bold_style = odf_style.Style(name="BoldText", family="text")
    bold_style.addElement(odf_style.TextProperties(fontweight="bold"))
    odoc.automaticstyles.addElement(bold_style)

    italic_style = odf_style.Style(name="ItalicText", family="text")
    italic_style.addElement(odf_style.TextProperties(fontstyle="italic"))
    odoc.automaticstyles.addElement(italic_style)

    declared_faces: set[str] = set()
    span_style_cache: dict[tuple[str, bool, bool, str], odf_style.Style] = {}

    def _get_odf_span_style(r: DocRun) -> odf_style.Style | None:
        fname = r.font_name or ""
        col = f"#{r.color_hex}" if (r.color_hex and re.fullmatch(r"[0-9A-Fa-f]{6}", r.color_hex)) else ""
        if not fname and not col:
            if r.bold:
                return bold_style
            if r.italic:
                return italic_style
            return None
        if fname and fname not in declared_faces:
            declared_faces.add(fname)
            odoc.fontfacedecls.addElement(odf_style.FontFace(name=fname, fontfamily=fname))
        key = (fname, r.bold, r.italic, col)
        if key not in span_style_cache:
            sname = f"TStyle_{len(span_style_cache) + 1}"
            st = odf_style.Style(name=sname, family="text")
            tp_kwargs: dict[str, Any] = {}
            if fname:
                tp_kwargs.update(
                    {
                        "fontname": fname,
                        "fontnameasian": fname,
                        "fontnamecomplex": fname,
                        "fontfamily": fname,
                        "fontfamilyasian": fname,
                        "fontfamilycomplex": fname,
                    }
                )
            if r.bold:
                tp_kwargs["fontweight"] = "bold"
                tp_kwargs["fontweightcomplex"] = "bold"
                tp_kwargs["fontweightasian"] = "bold"
            if r.italic:
                tp_kwargs["fontstyle"] = "italic"
            if col:
                tp_kwargs["color"] = col
            st.addElement(odf_style.TextProperties(**tp_kwargs))
            odoc.automaticstyles.addElement(st)
            span_style_cache[key] = st
        return span_style_cache[key]

    def _append_odf_runs(parent: Any, runs: list[DocRun]) -> None:
        for r in runs:
            if r.link_url:
                parent.addElement(odf_text.A(href=r.link_url, text=r.text))
            else:
                st = _get_odf_span_style(r)
                if st is not None:
                    parent.addElement(odf_text.Span(stylename=st, text=r.text))
                else:
                    parent.addText(r.text)

    for blk in model.blocks:
        if blk.kind == "heading":
            h = odf_text.H(outlinelevel=max(1, min(6, blk.level)))
            _append_odf_runs(h, blk.runs)
            odoc.text.addElement(h)
        elif blk.kind == "list_item":
            lst = odf_text.List()
            li = odf_text.ListItem()
            p = odf_text.P()
            _append_odf_runs(p, blk.runs)
            li.addElement(p)
            lst.addElement(li)
            odoc.text.addElement(lst)
        elif blk.kind == "table" and blk.rows:
            tbl = odf_table.Table()
            cols = max(len(r) for r in blk.rows)
            for _ in range(cols):
                tbl.addElement(odf_table.TableColumn())
            for row_vals in blk.rows:
                tr = odf_table.TableRow()
                for c_idx in range(cols):
                    tc = odf_table.TableCell()
                    tc.addElement(odf_text.P(text=row_vals[c_idx] if c_idx < len(row_vals) else ""))
                    tr.addElement(tc)
                tbl.addElement(tr)
            odoc.text.addElement(tbl)
        else:
            p = odf_text.P()
            _append_odf_runs(p, blk.runs)
            odoc.text.addElement(p)

    if not as_template:
        odoc.save(str(target_path))
        return

    tmp_odt = work_dir / f"_tpl_{target_path.stem}.odt"
    odoc.save(str(tmp_odt))
    with zipfile.ZipFile(tmp_odt, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "mimetype":
                data = b"application/vnd.oasis.opendocument.text-template"
            zout.writestr(item, data)


def _model_to_html_string(
    model: DocumentModel,
    options: ConversionOptions,
    *,
    xhtml: bool = False,
    py_source: str | None = None,
) -> str:
    if py_source is not None:
        formatter = HtmlFormatter(full=False, linenos=True, cssclass="highlight")
        css = formatter.get_style_defs(".highlight")
        body_html = pygments_highlight(py_source, PythonLexer(), formatter)
    else:
        parts: list[str] = []
        i = 0
        blocks = model.blocks
        while i < len(blocks):
            blk = blocks[i]
            if blk.kind == "heading":
                lvl = max(1, min(6, blk.level))
                inner = _runs_to_html(blk.runs)
                parts.append(f"<h{lvl}>{inner}</h{lvl}>")
                i += 1
            elif blk.kind == "list_item":
                tag = "ol" if blk.ordered else "ul"
                items = []
                while i < len(blocks) and blocks[i].kind == "list_item" and blocks[i].ordered == blk.ordered:
                    items.append(f"<li>{_runs_to_html(blocks[i].runs)}</li>")
                    i += 1
                parts.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            elif blk.kind == "code":
                txt = html.escape("".join(r.text for r in blk.runs))
                parts.append(f"<pre><code>{txt}</code></pre>")
                i += 1
            elif blk.kind == "table" and blk.rows:
                row_html: list[str] = []
                for r_idx, row_vals in enumerate(blk.rows):
                    cell_tag = "th" if r_idx == 0 else "td"
                    cells = "".join(f"<{cell_tag}>{html.escape(c)}</{cell_tag}>" for c in row_vals)
                    row_html.append(f"<tr>{cells}</tr>")
                parts.append("<table>" + "".join(row_html) + "</table>")
                i += 1
            elif blk.kind == "image" and blk.image_bytes:
                import base64

                b64 = base64.b64encode(blk.image_bytes).decode("ascii")
                parts.append(f'<p><img src="data:image/{blk.image_ext};base64,{b64}" alt="image" /></p>')
                i += 1
            elif blk.kind == "page_break":
                parts.append('<hr style="page-break-after:always;" />')
                i += 1
            else:
                parts.append(f"<p>{_runs_to_html(blk.runs)}</p>")
                i += 1
        if model.comments:
            parts.append("<h2>Comments</h2><ul>" + "".join(f"<li>{html.escape(c)}</li>" for c in model.comments) + "</ul>")
        body_html = "\n".join(parts)
        css = (
            "body{font-family:Calibri,Arial,sans-serif;line-height:1.45;color:#1f2937;margin:0;padding:0;}"
            "h1,h2,h3,h4{color:#111827;margin-top:1.1em;margin-bottom:0.4em;}"
            "table{border-collapse:collapse;width:100%;margin:0.8em 0;}"
            "th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;}"
            "th{background:#f1f5f9;}"
            "pre{background:#f8fafc;border:1px solid #e2e8f0;padding:10px;border-radius:4px;overflow:auto;font-family:Consolas,monospace;font-size:9pt;}"
            "code{font-family:Consolas,monospace;background:#f1f5f9;padding:1px 4px;border-radius:3px;}"
        )

    title_str = html.escape(model.title or "Document")
    meta_tags: list[str] = []
    if options.preserve_metadata:
        if model.author:
            meta_tags.append(f'<meta name="author" content="{html.escape(model.author)}" />')
        if model.subject:
            meta_tags.append(f'<meta name="subject" content="{html.escape(model.subject)}" />')
        if model.keywords:
            meta_tags.append(f'<meta name="keywords" content="{html.escape(model.keywords)}" />')
    meta_block = "\n  ".join(meta_tags)

    if xhtml:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">\n'
            "<head>\n"
            '  <meta charset="utf-8" />\n'
            f"  <title>{title_str}</title>\n"
            f"  {meta_block}\n"
            f"  <style>{css}</style>\n"
            "</head>\n<body>\n"
            f"{body_html}\n"
            "</body>\n</html>\n"
        )
    return (
        "<!DOCTYPE html>\n<html>\n<head>\n"
        '  <meta charset="utf-8">\n'
        f"  <title>{title_str}</title>\n"
        f"  {meta_block}\n"
        f"  <style>{css}</style>\n"
        "</head>\n<body>\n"
        f"{body_html}\n"
        "</body>\n</html>\n"
    )


def _runs_to_html(runs: list[DocRun]) -> str:
    out: list[str] = []
    for r in runs:
        txt = html.escape(r.text).replace("\n", "<br />")
        if r.code:
            txt = f"<code>{txt}</code>"
        if r.bold:
            txt = f"<strong>{txt}</strong>"
        if r.italic:
            txt = f"<em>{txt}</em>"
        if r.underline and not r.link_url:
            txt = f"<u>{txt}</u>"
        if r.link_url:
            txt = f'<a href="{html.escape(r.link_url)}">{txt}</a>'
        out.append(txt)
    return "".join(out)


def write_pdf_from_model(
    model: DocumentModel,
    target_path: Path,
    options: ConversionOptions,
    *,
    py_source: str | None = None,
) -> None:
    html_str = _model_to_html_string(model, options, xhtml=False, py_source=py_source)
    ps = model.page_setup
    toc = [
        [max(1, min(6, blk.level)), "".join(r.text for r in blk.runs).strip(), 1]
        for blk in model.blocks
        if blk.kind == "heading" and "".join(r.text for r in blk.runs).strip()
    ]
    meta = {}
    if options.preserve_metadata:
        meta = {
            "title": model.title,
            "author": model.author,
            "subject": model.subject,
            "keywords": model.keywords,
        }
    html_to_pdf(
        html_str,
        target_path,
        page_width_pt=ps.width_pt,
        page_height_pt=ps.height_pt,
        margin_pt=(ps.margin_top_pt, ps.margin_right_pt, ps.margin_bottom_pt, ps.margin_left_pt),
        metadata=meta,
        toc=toc or None,
        header_text=ps.header_text,
        footer_text=ps.footer_text,
    )


def write_md(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []

    def _runs_md(runs: list[DocRun]) -> str:
        res: list[str] = []
        for r in runs:
            t = r.text
            if r.code:
                t = f"`{t}`"
            elif r.bold and r.italic:
                t = f"***{t}***"
            elif r.bold:
                t = f"**{t}**"
            elif r.italic:
                t = f"*{t}*"
            if r.link_url:
                t = f"[{t}]({r.link_url})"
            res.append(t)
        return "".join(res)

    for idx, blk in enumerate(model.blocks):
        if blk.kind == "heading":
            parts.append(f"{'#' * max(1, min(6, blk.level))} {_runs_md(blk.runs)}")
        elif blk.kind == "list_item":
            prefix = "1. " if blk.ordered else "- "
            parts.append(f"{prefix}{_runs_md(blk.runs)}")
        elif blk.kind == "code":
            lang = blk.language or ""
            parts.append(f"```{lang}\n{''.join(r.text for r in blk.runs)}\n```")
        elif blk.kind == "table" and blk.rows:
            cols = max(len(r) for r in blk.rows)
            hdr = [blk.rows[0][c] if c < len(blk.rows[0]) else "" for c in range(cols)]
            lines = [
                "| " + " | ".join(hdr) + " |",
                "| " + " | ".join("---" for _ in range(cols)) + " |",
            ]
            for row in blk.rows[1:]:
                padded = [row[c] if c < len(row) else "" for c in range(cols)]
                lines.append("| " + " | ".join(padded) + " |")
            parts.append("\n".join(lines))
        elif blk.kind == "paragraph":
            parts.append(_runs_md(blk.runs))

    target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")


def write_txt(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    for blk in model.blocks:
        if blk.kind == "table" and blk.rows:
            parts.append("\n".join("\t".join(r) for r in blk.rows))
        elif blk.kind == "list_item":
            parts.append("* " + "".join(r.text for r in blk.runs))
        else:
            txt = "".join(r.text for r in blk.runs).strip()
            if txt:
                parts.append(txt)
    target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")


def _rtf_escape(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\\", "{", "}"):
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\line ")
        elif code < 128:
            out.append(ch)
        elif code <= 0xFFFF:
            signed = code if code < 32768 else code - 65536
            out.append(f"\\u{signed}?")
        else:
            # Encode supplementary planes as UTF-16 surrogate pairs for RTF 1.x
            u16 = ch.encode("utf-16-le")
            for idx in range(0, len(u16), 2):
                unit = int.from_bytes(u16[idx : idx + 2], "little")
                signed = unit if unit < 32768 else unit - 65536
                out.append(f"\\u{signed}?")
    return "".join(out)


def write_rtf(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ps = model.page_setup
    pw_tw = int(round(ps.width_pt * 20))
    ph_tw = int(round(ps.height_pt * 20))

    font_table: list[str] = ["Calibri", "Consolas"]
    font_idx_map: dict[str, int] = {"calibri": 0, "consolas": 1}
    color_table: list[tuple[int, int, int]] = []
    color_idx_map: dict[str, int] = {}

    for blk in model.blocks:
        for r in blk.runs:
            if r.font_name:
                key = r.font_name.lower()
                if key not in font_idx_map:
                    font_idx_map[key] = len(font_table)
                    font_table.append(r.font_name)
            if r.color_hex and re.fullmatch(r"[0-9A-Fa-f]{6}", r.color_hex):
                ckey = r.color_hex.upper()
                if ckey not in color_idx_map:
                    color_idx_map[ckey] = len(color_table) + 1
                    color_table.append((int(ckey[0:2], 16), int(ckey[2:4], 16), int(ckey[4:6], 16)))

    ftbl_entries = "".join(
        f"{{\\f{idx}\\fnil\\fcharset1 {_rtf_escape(fname)};}}" for idx, fname in enumerate(font_table)
    )
    lines = [
        r"{\rtf1\ansi\ansicpg1252\deff0\uc1",
        f"{{\\fonttbl{ftbl_entries}}}",
    ]
    if color_table:
        ctbl = "".join(f"\\red{r}\\green{g}\\blue{b};" for r, g, b in color_table)
        lines.append(f"{{\\colortbl;{ctbl}}}")
    lines.append(f"\\paperw{pw_tw}\\paperh{ph_tw}")

    if options.preserve_metadata and (model.title or model.author or model.subject):
        info_parts = ["{\\info"]
        if model.title:
            info_parts.append(f"{{\\title {_rtf_escape(model.title)}}}")
        if model.author:
            info_parts.append(f"{{\\author {_rtf_escape(model.author)}}}")
        if model.subject:
            info_parts.append(f"{{\\subject {_rtf_escape(model.subject)}}}")
        info_parts.append("}")
        lines.append("".join(info_parts))

    def _runs_rtf(runs: list[DocRun], default_fs: int = 22) -> str:
        segs: list[str] = []
        for r in runs:
            seg = _rtf_escape(r.text)
            ctrl: list[str] = []
            if r.font_name and r.font_name.lower() in font_idx_map:
                ctrl.append(f"\\f{font_idx_map[r.font_name.lower()]}")
            if r.font_size_pt:
                ctrl.append(f"\\fs{int(round(r.font_size_pt * 2))}")
            if r.color_hex and r.color_hex.upper() in color_idx_map:
                ctrl.append(f"\\cf{color_idx_map[r.color_hex.upper()]}")
            if r.bold:
                ctrl.append("\\b")
            if r.italic:
                ctrl.append("\\i")
            if r.underline:
                ctrl.append("\\ul")
            if ctrl:
                seg = f"{{{''.join(ctrl)} {seg}}}"
            if r.link_url:
                seg = f"{{\\field{{\\*\\fldinst HYPERLINK \"{_rtf_escape(r.link_url)}\"}}{{\\fldrslt {seg}}}}}"
            segs.append(seg)
        return "".join(segs)

    for blk in model.blocks:
        if blk.kind == "heading":
            sz = max(24, 40 - blk.level * 4)
            lines.append(f"\\pard\\sa160\\b\\fs{sz} {_runs_rtf(blk.runs, sz)}\\b0\\fs22\\par")
        elif blk.kind == "code":
            lines.append(f"\\pard\\f1\\fs18 {_rtf_escape(''.join(r.text for r in blk.runs))}\\f0\\fs22\\par")
        elif blk.kind == "table" and blk.rows:
            for row in blk.rows:
                lines.append(f"\\pard\\sa80 {_rtf_escape(' | '.join(row))}\\par")
        else:
            lines.append(f"\\pard\\sa120 {_runs_rtf(blk.runs)}\\par")

    lines.append("}")
    target_path.write_text("\n".join(lines), encoding="ascii", errors="replace")


def write_xml(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    root = ET.Element("document")
    if options.preserve_metadata:
        meta = ET.SubElement(root, "metadata")
        for key in ("title", "author", "subject", "keywords"):
            val = getattr(model, key)
            if val:
                el = ET.SubElement(meta, key)
                el.text = val
    body = ET.SubElement(root, "body")
    for blk in model.blocks:
        if blk.kind == "heading":
            el = ET.SubElement(body, "heading", attrib={"level": str(blk.level)})
            el.text = "".join(r.text for r in blk.runs)
        elif blk.kind == "list_item":
            el = ET.SubElement(body, "list_item", attrib={"ordered": str(blk.ordered).lower()})
            el.text = "".join(r.text for r in blk.runs)
        elif blk.kind == "code":
            el = ET.SubElement(body, "code", attrib={"language": blk.language or "text"})
            el.text = "".join(r.text for r in blk.runs)
        elif blk.kind == "table":
            tbl = ET.SubElement(body, "table")
            for row in blk.rows:
                tr = ET.SubElement(tbl, "row")
                for cell in row:
                    td = ET.SubElement(tr, "cell")
                    td.text = cell
        else:
            p = ET.SubElement(body, "paragraph")
            p.text = "".join(r.text for r in blk.runs)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(str(target_path), encoding="utf-8", xml_declaration=True)


def _tex_escape(text: str) -> str:
    repl = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    return "".join(repl.get(ch, ch) for ch in text)


def write_tex(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        r"\documentclass{article}",
        r"\usepackage[utf8]{inputenc}",
        r"\usepackage{hyperref}",
    ]
    if options.preserve_metadata and model.title:
        lines.append(rf"\title{{{_tex_escape(model.title)}}}")
    if options.preserve_metadata and model.author:
        lines.append(rf"\author{{{_tex_escape(model.author)}}}")
    lines.append(r"\begin{document}")
    if model.title:
        lines.append(r"\maketitle")

    def _runs_tex(runs: list[DocRun]) -> str:
        out: list[str] = []
        for r in runs:
            t = _tex_escape(r.text)
            if r.code:
                t = rf"\texttt{{{t}}}"
            if r.bold:
                t = rf"\textbf{{{t}}}"
            if r.italic:
                t = rf"\textit{{{t}}}"
            if r.link_url:
                t = rf"\href{{{r.link_url}}}{{{t}}}"
            out.append(t)
        return "".join(out)

    i = 0
    while i < len(model.blocks):
        blk = model.blocks[i]
        if blk.kind == "heading":
            cmd = {1: "section", 2: "subsection", 3: "subsubsection"}.get(blk.level, "paragraph")
            lines.append(rf"\{cmd}{{{_runs_tex(blk.runs)}}}")
            i += 1
        elif blk.kind == "list_item":
            env = "enumerate" if blk.ordered else "itemize"
            lines.append(rf"\begin{{{env}}}")
            while i < len(model.blocks) and model.blocks[i].kind == "list_item" and model.blocks[i].ordered == blk.ordered:
                lines.append(rf"  \item {_runs_tex(model.blocks[i].runs)}")
                i += 1
            lines.append(rf"\end{{{env}}}")
        elif blk.kind == "code":
            lines.append(r"\begin{verbatim}")
            lines.append("".join(r.text for r in blk.runs))
            lines.append(r"\end{verbatim}")
            i += 1
        elif blk.kind == "table" and blk.rows:
            cols = max(len(r) for r in blk.rows)
            spec = "|" + "l|" * cols
            lines.append(rf"\begin{{tabular}}{{{spec}}}")
            lines.append(r"\hline")
            for row in blk.rows:
                padded = [_tex_escape(row[c] if c < len(row) else "") for c in range(cols)]
                lines.append(" & ".join(padded) + r" \\ \hline")
            lines.append(r"\end{tabular}")
            i += 1
        else:
            lines.append(_runs_tex(blk.runs) + "\n")
            i += 1

    lines.append(r"\end{document}")
    target_path.write_text("\n".join(lines) + "\n", encoding=options.encoding or "utf-8")


def write_rst(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    underlines = {1: "=", 2: "-", 3: "~", 4: "^", 5: '"', 6: "'"}
    parts: list[str] = []

    def _runs_rst(runs: list[DocRun]) -> str:
        out: list[str] = []
        for r in runs:
            t = r.text
            if r.code:
                t = f"``{t}``"
            elif r.bold:
                t = f"**{t}**"
            elif r.italic:
                t = f"*{t}*"
            if r.link_url:
                t = f"`{t} <{r.link_url}>`_"
            out.append(t)
        return "".join(out)

    for blk in model.blocks:
        if blk.kind == "heading":
            txt = "".join(r.text for r in blk.runs).strip()
            ch = underlines.get(blk.level, "~")
            parts.append(f"{txt}\n{ch * max(3, len(txt))}")
        elif blk.kind == "list_item":
            prefix = "1. " if blk.ordered else "- "
            parts.append(prefix + _runs_rst(blk.runs))
        elif blk.kind == "code":
            code_lines = "\n".join(f"   {line}" for line in "".join(r.text for r in blk.runs).splitlines())
            parts.append(f".. code-block:: {blk.language or 'text'}\n\n{code_lines}")
        elif blk.kind == "table" and blk.rows:
            parts.append("\n".join("  ".join(r) for r in blk.rows))
        else:
            parts.append(_runs_rst(blk.runs))

    target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")


def write_adoc(model: DocumentModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    if options.preserve_metadata and model.author:
        parts.append(f":author: {model.author}")

    def _runs_adoc(runs: list[DocRun]) -> str:
        out: list[str] = []
        for r in runs:
            t = r.text
            if r.code:
                t = f"`{t}`"
            elif r.bold:
                t = f"*{t}*"
            elif r.italic:
                t = f"_{t}_"
            if r.link_url:
                t = f"{r.link_url}[{t}]"
            out.append(t)
        return "".join(out)

    for blk in model.blocks:
        if blk.kind == "heading":
            parts.append(f"{'=' * max(1, min(6, blk.level))} {_runs_adoc(blk.runs)}")
        elif blk.kind == "list_item":
            prefix = ". " if blk.ordered else "* "
            parts.append(prefix + _runs_adoc(blk.runs))
        elif blk.kind == "code":
            parts.append(f"[source,{blk.language or 'text'}]\n----\n{''.join(r.text for r in blk.runs)}\n----")
        elif blk.kind == "table" and blk.rows:
            lines = ["|==="]
            for row in blk.rows:
                lines.append("| " + " | ".join(row))
            lines.append("|===")
            parts.append("\n".join(lines))
        else:
            parts.append(_runs_adoc(blk.runs))

    target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")


def convert_via_libreoffice(
    source_path: Path,
    target_path: Path,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    soffice_exe: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Run headless LibreOffice with isolated user profile inside work_dir."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    profile_dir = work_dir / "lo_profile"
    out_dir = work_dir / "lo_out"
    profile_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_uri = profile_dir.resolve().as_uri()

    ext = target_ext.lower().lstrip(".")
    args = [
        str(soffice_exe),
        f"-env:UserInstallation={profile_uri}",
        "--headless",
        "--norestore",
        "--convert-to",
        ext,
        "--outdir",
        str(out_dir),
        str(source_path),
    ]
    run_safe(args, cwd=work_dir, timeout_seconds=options.timeout_seconds, cancel_event=cancel_event, check=True)

    produced = out_dir / f"{source_path.stem}.{ext}"
    if not produced.is_file():
        candidates = list(out_dir.glob(f"*.{ext}"))
        if not candidates:
            raise DocumentEngineError(f"LibreOffice did not produce .{ext} output.")
        produced = candidates[0]
    shutil.copyfile(produced, target_path)
    return [], {"engine": "libreoffice"}


def convert_via_pandoc(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    pandoc_exe: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Run Pandoc safely via run_safe."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        str(pandoc_exe),
        str(source_path),
        "-o",
        str(target_path),
    ]
    run_safe(args, cwd=work_dir, timeout_seconds=options.timeout_seconds, cancel_event=cancel_event, check=True)
    return [], {"engine": "pandoc"}


def convert_document(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    libreoffice_exe: Path | None = None,
    pandoc_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Execute document/markup conversion between source_ext and target_ext."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    src = source_ext.lower().lstrip(".")
    dst = target_ext.lower().lstrip(".")

    if progress_cb:
        progress_cb(10.0, f"Reading .{src} document")

    # WordPerfect / MS Works or LibreOffice-preferred legacy binary formats
    if src in {"wpd", "wps"}:
        if libreoffice_exe is None:
            raise DocumentEngineError(f".{src.upper()} conversion requires LibreOffice (soffice).")
        return convert_via_libreoffice(
            source_path, target_path, dst, options, work_dir, libreoffice_exe, cancel_event=cancel_event
        )

    if src in {"doc", "dot"} and libreoffice_exe is not None:
        return convert_via_libreoffice(
            source_path, target_path, dst, options, work_dir, libreoffice_exe, cancel_event=cancel_event
        )

    # Fast pure-Python macro-stripping OOXML upgrade (docm/dotx/dotm -> docx)
    if src in {"docm", "dotx", "dotm"} and dst == "docx":
        _, missing = inspect_docx_fonts(source_path, custom_font_paths=options.custom_font_paths)
        warnings = enforce_font_policy(missing, options, context_label=source_path.name)
        staged = _prepare_ooxml_word_copy(source_path, work_dir, strip_macros=True)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staged, target_path)
        if src in {"docm", "dotm"}:
            warnings.append("Stripped VBA macro project (vbaProject.bin) while converting to .docx.")
        if progress_cb:
            progress_cb(100.0, "Conversion complete")
        return warnings, {"engine": "python-docx", "macro_stripped": src in {"docm", "dotm"}}

    # Read into rich DocumentModel
    py_raw: str | None = None
    if src in {"docx", "docm", "dotx", "dotm"}:
        model = read_docx(source_path, work_dir, options)
    elif src in {"odt", "ott"}:
        model = read_odt(source_path, work_dir, options)
    elif src == "rtf":
        model = read_rtf(source_path, options)
    elif src in {"html", "htm", "xhtml"}:
        model = read_html(source_path, options)
    elif src in {"md", "markdown"}:
        model = read_md(source_path, options)
    elif src == "txt":
        model = read_txt(source_path, options)
    elif src == "xml":
        model = read_xml(source_path, options)
    elif src in {"tex", "latex"}:
        model = read_tex(source_path, options)
    elif src == "rst":
        model = read_rst(source_path, options)
    elif src in {"adoc", "asciidoc"}:
        model = read_adoc(source_path, options)
    elif src == "py":
        model, py_raw = read_py(source_path, options)
    elif src in {"doc", "dot"}:
        model = read_ole2_doc(source_path)
    elif src in {"pdf", "xps", "oxps"}:
        from core.models import FontMissingAction
        from engines.pdf_ops import _open_pdf_or_xps, _check_pdf_fonts_for_conversion

        with _open_pdf_or_xps(source_path, options.password) as pdf_doc:
            fwarns = _check_pdf_fonts_for_conversion(pdf_doc, options, allow_visual_preserve=True)
            meta = pdf_doc.metadata or {}
            model = DocumentModel(
                title=meta.get("title") or source_path.stem,
                author=meta.get("author") or "",
                subject=meta.get("subject") or "",
                keywords=meta.get("keywords") or "",
                source_warnings=fwarns,
            )
            if pdf_doc.page_count > 0:
                r = pdf_doc[0].rect
                model.page_setup.width_pt = float(r.width)
                model.page_setup.height_pt = float(r.height)
                model.page_setup.orientation = "landscape" if r.width > r.height else "portrait"

            fam_cache: dict[str, str] = {}
            gid_cache: dict[int, dict[int, str]] = {}
            for pno, page in enumerate(pdf_doc):
                if cancel_event and cancel_event.is_set():
                    raise DocumentEngineError("Conversion cancelled.")
                pdict, pwarns = extract_pdf_page_dict_clean(
                    pdf_doc,
                    page,
                    font_family_cache=fam_cache,
                    gid_map_cache=gid_cache,
                    custom_font_paths=options.custom_font_paths,
                )
                for pw in pwarns:
                    if pw not in model.source_warnings:
                        model.source_warnings.append(pw)

                # If unmapped/legacy glyphs detected AND user requested VISUAL_PRESERVE, embed crisp page image
                if pwarns and options.font_missing_action == FontMissingAction.VISUAL_PRESERVE and dst in {"docx", "dotx", "pdf"}:
                    pix = page.get_pixmap(dpi=options.dpi or 150)
                    model.blocks.append(DocBlock(kind="image", image_bytes=pix.tobytes("png"), image_ext="png"))
                    if pno + 1 < pdf_doc.page_count:
                        model.blocks.append(DocBlock(kind="page_break"))
                    continue

                sizes = [
                    sp.get("size", 11.0)
                    for b in pdict.get("blocks", [])
                    if b.get("type") == 0
                    for ln in b.get("lines", [])
                    for sp in ln.get("spans", [])
                    if sp.get("text", "").strip()
                ]
                body_sz = sorted(sizes)[len(sizes) // 2] if sizes else 11.0
                for blk in pdict.get("blocks", []):
                    if blk.get("type") == 0:
                        runs: list[DocRun] = []
                        max_sz = 0.0
                        lines_list = blk.get("lines", [])
                        for ln_idx, ln in enumerate(lines_list):
                            for sp in ln.get("spans", []):
                                st = sp.get("text", "")
                                if not st:
                                    continue
                                if st[0] and unicodedata.category(st[0]) in {"Mn", "Mc"}:
                                    while runs and runs[-1].text.endswith((" ", "\xa0")):
                                        runs[-1].text = runs[-1].text[:-1]
                                        if not runs[-1].text:
                                            runs.pop()
                                    if not st.strip():
                                        continue
                                sz = float(sp.get("size", body_sz))
                                max_sz = max(max_sz, sz)
                                flags = int(sp.get("flags", 0))
                                fam = sp.get("font_family") or sp.get("font") or None
                                col_val = sp.get("color")
                                color_hex = (
                                    f"{int(col_val) & 0xFFFFFF:06x}"
                                    if isinstance(col_val, int) and int(col_val) != 0
                                    else None
                                )
                                runs.append(
                                    DocRun(
                                        text=st,
                                        bold=bool(flags & 16),
                                        italic=bool(flags & 2),
                                        font_name=fam,
                                        font_size_pt=sz,
                                        color_hex=color_hex,
                                    )
                                )
                            if ln_idx + 1 < len(lines_list) and runs and not runs[-1].text.endswith((" ", "\n")):
                                runs.append(DocRun(text=" "))
                        if any(r.text.strip() for r in runs):
                            if max_sz >= body_sz * 1.4:
                                model.blocks.append(DocBlock(kind="heading", level=1, runs=runs))
                            elif max_sz >= body_sz * 1.18:
                                model.blocks.append(DocBlock(kind="heading", level=2, runs=runs))
                            else:
                                model.blocks.append(DocBlock(kind="paragraph", runs=runs))
                for img_info in page.get_images(full=True):
                    try:
                        img_dict = pdf_doc.extract_image(img_info[0])
                        if img_dict and img_dict.get("image"):
                            model.blocks.append(
                                DocBlock(
                                    kind="image",
                                    image_bytes=img_dict["image"],
                                    image_ext=img_dict.get("ext", "png"),
                                )
                            )
                    except Exception:
                        pass
                if pno + 1 < pdf_doc.page_count:
                    model.blocks.append(DocBlock(kind="page_break"))
    else:
        raise DocumentEngineError(f"Unsupported document source format: .{src}")

    if cancel_event and cancel_event.is_set():
        raise DocumentEngineError("Conversion cancelled.")

    if progress_cb:
        progress_cb(60.0, f"Writing .{dst} document")

    if dst == "pdf":
        write_pdf_from_model(model, target_path, options, py_source=py_raw)
    elif dst in {"docx", "dotx"}:
        write_docx(model, target_path, work_dir, options, as_template=(dst == "dotx"))
    elif dst in {"odt", "ott"}:
        write_odt(model, target_path, work_dir, options, as_template=(dst == "ott"))
    elif dst in {"html", "htm"}:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(
            _model_to_html_string(model, options, xhtml=False, py_source=py_raw),
            encoding=options.encoding or "utf-8",
        )
    elif dst == "xhtml":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(
            _model_to_html_string(model, options, xhtml=True, py_source=py_raw),
            encoding=options.encoding or "utf-8",
        )
    elif dst in {"md", "markdown"}:
        write_md(model, target_path, options)
    elif dst == "txt":
        write_txt(model, target_path, options)
    elif dst == "rtf":
        write_rtf(model, target_path, options)
    elif dst == "xml":
        write_xml(model, target_path, options)
    elif dst in {"tex", "latex"}:
        write_tex(model, target_path, options)
    elif dst == "rst":
        write_rst(model, target_path, options)
    elif dst in {"adoc", "asciidoc"}:
        write_adoc(model, target_path, options)
    else:
        raise DocumentEngineError(f"Unsupported document target format: .{dst}")

    if progress_cb:
        progress_cb(100.0, "Document conversion complete")

    return list(model.source_warnings), {
        "engine": "python-docx/odfpy/pymupdf",
        "blocks": len(model.blocks),
        "comments": len(model.comments),
        "tracked_changes": model.tracked_changes_count,
    }
