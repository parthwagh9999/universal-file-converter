"""Presentation inspection & conversion engine.

Pure-Python offline support for:
PPTX, PPTM, PPSX, PPSM, POTX, POTM, ODP, OTP,
plus pure-Python OLE2 fallback for PPT/PPS/POT and optional LibreOffice integration.
Exports to PDF, PPTX, PPSX, POTX, ODP, OTP, HTML, XHTML, MD, TXT, DOCX, PNG, JPG.
"""

from __future__ import annotations

import base64
import html
import io
import re
import shutil
import struct
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pptx
import pymupdf
from odf import dc as odf_dc
from odf import draw as odf_draw
from odf import meta as odf_meta
from odf import presentation as odf_pres
from odf import style as odf_style
from odf import table as odf_table
from odf import text as odf_text
from odf.opendocument import OpenDocumentPresentation
from pptx.util import Pt

from core.models import (
    ConversionOptions,
    DangerousContentFlag,
    FileInspection,
    FormatCategory,
)
from engines.documents import (
    DocBlock,
    DocRun,
    DocumentModel,
    convert_via_libreoffice,
    write_docx,
)
from engines.pdf_ops import (
    enforce_font_policy,
    inspect_odf_fonts,
    inspect_pptx_fonts,
    render_pdf_like_to_image_or_svg,
)
from security.archive_safe import inspect_archive
from security.dangerous_files import inspect_dangerous_file, parse_xml_safely
from security.validation import validate_input_file, validate_output_path

ProgressCallback = Callable[[float, str], None]

_OLE2_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"


class PresentationEngineError(RuntimeError):
    """Raised when presentation parsing or conversion fails."""


@dataclass
class SlideElement:
    kind: str  # "title", "text", "table", "image"
    paragraphs: list[list[DocRun]] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    image_bytes: bytes | None = None
    image_ext: str = "png"
    x_pt: float = 40.0
    y_pt: float = 40.0
    w_pt: float = 640.0
    h_pt: float = 360.0


@dataclass
class SlideData:
    index: int
    title: str = ""
    elements: list[SlideElement] = field(default_factory=list)
    notes: str = ""


@dataclass
class PresentationModel:
    width_pt: float = 720.0  # 10 in (4:3) or 960 pt (16:9)
    height_pt: float = 540.0
    title: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""
    slides: list[SlideData] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _prepare_ooxml_pptx_copy(source_path: Path, work_dir: Path, strip_macros: bool = True) -> Path:
    inspect_archive(source_path, raise_on_violation=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    staged = work_dir / f"_norm_{source_path.stem}.pptx"
    with zipfile.ZipFile(source_path, "r") as zin, zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if strip_macros and item.filename.lower().endswith("vbaproject.bin"):
                continue
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                for old, new in (
                    (b"presentationml.slideshow.main+xml", b"presentationml.presentation.main+xml"),
                    (b"presentationml.template.main+xml", b"presentationml.presentation.main+xml"),
                    (b"presentationml.presentation.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                    (b"presentationml.slideshow.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                    (b"presentationml.template.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                    (b"ms-powerpoint.presentation.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                    (b"ms-powerpoint.slideshow.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                    (b"ms-powerpoint.template.macroEnabled.main+xml", b"presentationml.presentation.main+xml"),
                ):
                    data = data.replace(old, new)
            zout.writestr(item, data)
    return staged


def inspect_presentation_file(
    path: Path,
    base_inspection: FileInspection | None = None,
    *,
    custom_font_paths: tuple[Path, ...] = (),
) -> FileInspection:
    """Inspect presentation metadata, slide count, dimensions, fonts, and macros."""
    validated = validate_input_file(path, allow_symlinks=False)
    ext = validated.suffix.lower().lstrip(".")
    danger_report = inspect_dangerous_file(validated, raise_on_dangerous=False)

    info = base_inspection or FileInspection(
        path=validated,
        filename=validated.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.PRESENTATION,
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

    if ext in {"pptx", "pptm", "ppsx", "ppsm", "potx", "potm"}:
        fonts, missing = inspect_pptx_fonts(validated, custom_font_paths=custom_font_paths)
        info.fonts = fonts
        info.missing_fonts = missing
        try:
            with zipfile.ZipFile(validated, "r") as zf:
                names = set(zf.namelist())
                slide_files = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
                info.page_count = len(slide_files)
                if "docProps/core.xml" in names:
                    root = parse_xml_safely(zf.read("docProps/core.xml"))
                    for el in root.iter():
                        lt = _local_tag(el.tag)
                        if lt in {"title", "creator", "subject", "keywords"} and el.text:
                            info.metadata[lt if lt != "creator" else "author"] = el.text.strip()
        except Exception as exc:
            info.warnings.append(f"Partial PPTX inspection: {exc}")
        if missing:
            info.warnings.append(f"Missing unembedded fonts: {', '.join(missing)}")
    elif ext in {"odp", "otp"}:
        fonts, missing = inspect_odf_fonts(validated, custom_font_paths=custom_font_paths)
        info.fonts = fonts
        info.missing_fonts = missing
        try:
            with zipfile.ZipFile(validated, "r") as zf:
                if "content.xml" in zf.namelist():
                    croot = parse_xml_safely(zf.read("content.xml"))
                    info.page_count = sum(1 for e in croot.iter() if _local_tag(e.tag) == "page")
                if "meta.xml" in zf.namelist():
                    mroot = parse_xml_safely(zf.read("meta.xml"))
                    for el in mroot.iter():
                        lt = _local_tag(el.tag)
                        if lt in {"title", "creator", "subject"} and el.text:
                            info.metadata[lt if lt != "creator" else "author"] = el.text.strip()
        except Exception as exc:
            info.warnings.append(f"Partial ODP inspection: {exc}")
        if missing:
            info.warnings.append(f"Missing unembedded fonts: {', '.join(missing)}")

    return info


def read_pptx(source_path: Path, work_dir: Path, options: ConversionOptions) -> PresentationModel:
    _, missing = inspect_pptx_fonts(source_path, custom_font_paths=options.custom_font_paths)
    font_warnings = enforce_font_policy(
        missing, options, allow_visual_preserve=False, context_label=source_path.name
    )

    staged = _prepare_ooxml_pptx_copy(source_path, work_dir)
    prs = pptx.Presentation(str(staged))

    model = PresentationModel(
        width_pt=float(prs.slide_width.pt) if prs.slide_width else 720.0,
        height_pt=float(prs.slide_height.pt) if prs.slide_height else 540.0,
        title=prs.core_properties.title or "",
        author=prs.core_properties.author or "",
        subject=prs.core_properties.subject or "",
        keywords=prs.core_properties.keywords or "",
        warnings=font_warnings,
    )

    for s_idx, slide in enumerate(prs.slides, start=1):
        sdata = SlideData(index=s_idx)
        title_shape = None
        try:
            title_shape = slide.shapes.title
        except Exception:
            title_shape = None

        for shape in slide.shapes:
            x_pt = float(shape.left.pt) if shape.left is not None else 40.0
            y_pt = float(shape.top.pt) if shape.top is not None else 40.0
            w_pt = float(shape.width.pt) if shape.width is not None else 600.0
            h_pt = float(shape.height.pt) if shape.height is not None else 100.0

            if shape.has_text_frame:
                paras: list[list[DocRun]] = []
                for p in shape.text_frame.paragraphs:
                    runs: list[DocRun] = []
                    for r in p.runs:
                        if not r.text:
                            continue
                        link_url = None
                        try:
                            if r.hyperlink and r.hyperlink.address:
                                link_url = r.hyperlink.address
                        except Exception:
                            pass
                        fname = r.font.name if r.font else None
                        fsize = float(r.font.size.pt) if (r.font and r.font.size) else None
                        runs.append(
                            DocRun(
                                text=r.text,
                                bold=bool(r.font.bold) if r.font else False,
                                italic=bool(r.font.italic) if r.font else False,
                                underline=bool(r.font.underline) if r.font else False,
                                font_name=fname,
                                font_size_pt=fsize,
                                link_url=link_url,
                            )
                        )
                    if not runs and p.text:
                        runs = [DocRun(text=p.text)]
                    if runs:
                        paras.append(runs)
                if paras:
                    is_title = title_shape is not None and shape == title_shape
                    if is_title and not sdata.title:
                        sdata.title = " ".join("".join(r.text for r in pr) for pr in paras).strip()
                    sdata.elements.append(
                        SlideElement(
                            kind="title" if is_title else "text",
                            paragraphs=paras,
                            x_pt=x_pt,
                            y_pt=y_pt,
                            w_pt=w_pt,
                            h_pt=h_pt,
                        )
                    )
            elif shape.has_table:
                rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
                if rows:
                    sdata.elements.append(
                        SlideElement(kind="table", rows=rows, x_pt=x_pt, y_pt=y_pt, w_pt=w_pt, h_pt=h_pt)
                    )
            elif getattr(shape, "shape_type", None) == pptx.enum.shapes.MSO_SHAPE_TYPE.PICTURE:
                try:
                    img = shape.image
                    sdata.elements.append(
                        SlideElement(
                            kind="image",
                            image_bytes=img.blob,
                            image_ext=(img.ext or "png").lower(),
                            x_pt=x_pt,
                            y_pt=y_pt,
                            w_pt=w_pt,
                            h_pt=h_pt,
                        )
                    )
                except Exception:
                    pass

        if slide.has_notes_slide:
            try:
                notes_tf = slide.notes_slide.notes_text_frame
                if notes_tf and notes_tf.text.strip():
                    sdata.notes = notes_tf.text.strip()
            except Exception:
                pass

        model.slides.append(sdata)
    return model


def read_odp(source_path: Path, options: ConversionOptions) -> PresentationModel:
    _, missing = inspect_odf_fonts(source_path, custom_font_paths=options.custom_font_paths)
    font_warnings = enforce_font_policy(
        missing, options, allow_visual_preserve=False, context_label=source_path.name
    )

    inspect_archive(source_path, raise_on_violation=True)
    model = PresentationModel(warnings=font_warnings)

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

        if "content.xml" in znames:
            croot = parse_xml_safely(zf.read("content.xml"))
            idx = 0
            for el in croot.iter():
                if _local_tag(el.tag) != "page":
                    continue
                idx += 1
                sdata = SlideData(index=idx)
                for child in el:
                    lt = _local_tag(child.tag)
                    if lt == "frame":
                        p_class = child.attrib.get("{urn:oasis:names:tc:opendocument:xmlns:presentation:1.0}class", "")
                        paras: list[list[DocRun]] = []
                        for p in child.iter():
                            if _local_tag(p.tag) in {"p", "h"}:
                                txt = "".join(p.itertext()).strip()
                                if txt:
                                    paras.append([DocRun(text=txt)])
                        if paras:
                            is_title = p_class == "title"
                            if is_title and not sdata.title:
                                sdata.title = " ".join(r.text for r in paras[0]).strip()
                            sdata.elements.append(
                                SlideElement(kind="title" if is_title else "text", paragraphs=paras)
                            )
                        for tbl in child.iter():
                            if _local_tag(tbl.tag) == "table":
                                rows = [
                                    [
                                        "".join(tc.itertext()).strip()
                                        for tc in tr
                                        if _local_tag(tc.tag) == "table-cell"
                                    ]
                                    for tr in tbl
                                    if _local_tag(tr.tag) == "table-row"
                                ]
                                if rows:
                                    sdata.elements.append(SlideElement(kind="table", rows=rows))
                    elif lt == "notes":
                        ntxt = "".join(child.itertext()).strip()
                        if ntxt:
                            sdata.notes = ntxt
                model.slides.append(sdata)
    return model


def read_ole2_ppt(source_path: Path) -> PresentationModel:
    """Pure-Python OLE2 PowerPoint fallback text extractor (when LibreOffice is absent)."""
    data = source_path.read_bytes()
    if not data.startswith(_OLE2_MAGIC):
        raise PresentationEngineError("File is not a valid OLE2 PowerPoint binary (.ppt/.pps/.pot).")

    # Scan for PowerPoint TextCharsAtom (0x0FA0) and TextBytesAtom (0x0FA8) records
    texts: list[str] = []
    pos = 0
    while pos + 8 <= len(data):
        ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", data, pos)
        if rec_type == 0x0FA0 and 2 <= rec_len <= 65536 and pos + 8 + rec_len <= len(data):
            raw = data[pos + 8 : pos + 8 + rec_len]
            s = raw.decode("utf-16-le", errors="ignore").replace("\r", "\n").strip()
            if s:
                texts.append(s)
            pos += 8 + rec_len
            continue
        if rec_type == 0x0FA8 and 2 <= rec_len <= 65536 and pos + 8 + rec_len <= len(data):
            raw = data[pos + 8 : pos + 8 + rec_len]
            s = raw.decode("cp1252", errors="ignore").replace("\r", "\n").strip()
            if s:
                texts.append(s)
            pos += 8 + rec_len
            continue
        pos += 1

    if not texts:
        for m in re.finditer(rb"(?:[\x20-\x7e]{10,})|(?:(?:[\x20-\x7e]\x00){8,})", data):
            chunk = m.group(0)
            s = (chunk.decode("utf-16-le", errors="ignore") if b"\x00" in chunk else chunk.decode("cp1252", errors="ignore")).strip()
            if len(s) >= 6 and not s.startswith(("Root Entry", "PowerPoint")):
                texts.append(s)

    slide = SlideData(
        index=1,
        title=texts[0] if texts else source_path.stem,
        elements=[SlideElement(kind="text", paragraphs=[[DocRun(text=t)] for t in texts])] if texts else [],
    )
    return PresentationModel(
        title=source_path.stem,
        slides=[slide],
        warnings=[
            "Extracted via pure-Python OLE2 reader (partial fidelity; install LibreOffice for full legacy .ppt/.pps/.pot visual conversion)."
        ],
    )


def write_pptx(
    model: PresentationModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    variant: str = "pptx",
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    prs = pptx.Presentation()
    prs.slide_width = Pt(model.width_pt)
    prs.slide_height = Pt(model.height_pt)

    if options.preserve_metadata:
        prs.core_properties.title = model.title or ""
        prs.core_properties.author = model.author or ""
        prs.core_properties.subject = model.subject or ""
        prs.core_properties.keywords = model.keywords or ""

    blank_layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[-1]

    for sdata in model.slides:
        slide = prs.slides.add_slide(blank_layout)
        cursor_y = 36.0
        for el in sdata.elements:
            if el.kind in {"title", "text"}:
                x = el.x_pt
                y = max(20.0, el.y_pt if el.y_pt else cursor_y)
                w = min(model.width_pt - 40.0, max(200.0, el.w_pt))
                h = max(48.0, el.h_pt)
                tb = slide.shapes.add_textbox(Pt(x), Pt(y), Pt(w), Pt(h))
                tf = tb.text_frame
                tf.word_wrap = True
                for p_idx, para_runs in enumerate(el.paragraphs):
                    p = tf.paragraphs[0] if p_idx == 0 else tf.add_paragraph()
                    for dr in para_runs:
                        r = p.add_run()
                        r.text = dr.text
                        r.font.bold = dr.bold or (el.kind == "title")
                        r.font.italic = dr.italic
                        if dr.font_name:
                            r.font.name = dr.font_name
                        if dr.font_size_pt:
                            r.font.size = Pt(dr.font_size_pt)
                        elif el.kind == "title":
                            r.font.size = Pt(24)
                        if dr.link_url:
                            r.hyperlink.address = dr.link_url
                cursor_y = min(model.height_pt - 60.0, y + h + 12.0)
            elif el.kind == "table" and el.rows:
                cols = max(len(r) for r in el.rows)
                tbl_shape = slide.shapes.add_table(
                    len(el.rows), cols, Pt(el.x_pt), Pt(cursor_y), Pt(min(model.width_pt - 80.0, el.w_pt)), Pt(max(80.0, len(el.rows) * 24.0))
                )
                for r_idx, row_vals in enumerate(el.rows):
                    for c_idx in range(cols):
                        tbl_shape.table.cell(r_idx, c_idx).text = row_vals[c_idx] if c_idx < len(row_vals) else ""
                cursor_y += len(el.rows) * 24.0 + 16.0
            elif el.kind == "image" and el.image_bytes:
                try:
                    slide.shapes.add_picture(
                        io.BytesIO(el.image_bytes),
                        Pt(el.x_pt),
                        Pt(el.y_pt),
                        width=Pt(min(model.width_pt - 60.0, max(100.0, el.w_pt))),
                    )
                except Exception:
                    pass

        if sdata.notes:
            try:
                slide.notes_slide.notes_text_frame.text = sdata.notes
            except Exception:
                pass

    if variant == "pptx":
        prs.save(str(target_path))
        return

    tmp_pptx = work_dir / f"_var_{target_path.stem}.pptx"
    prs.save(str(tmp_pptx))
    target_ct = (
        b"presentationml.slideshow.main+xml" if variant == "ppsx" else b"presentationml.template.main+xml"
    )
    with zipfile.ZipFile(tmp_pptx, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(b"presentationml.presentation.main+xml", target_ct)
            zout.writestr(item, data)


def write_odp(
    model: PresentationModel,
    target_path: Path,
    work_dir: Path,
    options: ConversionOptions,
    *,
    as_template: bool = False,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    odoc = OpenDocumentPresentation()

    if options.preserve_metadata:
        if model.title:
            odoc.meta.addElement(odf_dc.Title(text=model.title))
        if model.author:
            odoc.meta.addElement(odf_meta.InitialCreator(text=model.author))
        if model.subject:
            odoc.meta.addElement(odf_dc.Subject(text=model.subject))

    dp_style = odf_style.Style(name="dp1", family="drawing-page")
    odoc.automaticstyles.addElement(dp_style)
    pl_style = odf_style.PageLayout(name="PM1")
    pl_style.addElement(
        odf_style.PageLayoutProperties(
            pagewidth=f"{model.width_pt / 72.0:.2f}in",
            pageheight=f"{model.height_pt / 72.0:.2f}in",
        )
    )
    odoc.automaticstyles.addElement(pl_style)
    mp = odf_style.MasterPage(name="Default", pagelayoutname=pl_style)
    odoc.masterstyles.addElement(mp)

    for sdata in model.slides:
        page = odf_draw.Page(name=f"Slide{sdata.index}", stylename=dp_style, masterpagename=mp)
        for el in sdata.elements:
            if el.kind in {"title", "text"}:
                frame = odf_draw.Frame(
                    width=f"{max(2.0, el.w_pt / 72.0):.2f}in",
                    height=f"{max(0.8, el.h_pt / 72.0):.2f}in",
                    x=f"{el.x_pt / 72.0:.2f}in",
                    y=f"{el.y_pt / 72.0:.2f}in",
                )
                tb = odf_draw.TextBox()
                for para in el.paragraphs:
                    p = odf_text.P(text="".join(r.text for r in para))
                    tb.addElement(p)
                frame.addElement(tb)
                page.addElement(frame)
            elif el.kind == "table" and el.rows:
                frame = odf_draw.Frame(width="8in", height="3in", x="0.8in", y="2in")
                tbl = odf_table.Table()
                cols = max(len(r) for r in el.rows)
                for _ in range(cols):
                    tbl.addElement(odf_table.TableColumn())
                for row_vals in el.rows:
                    tr = odf_table.TableRow()
                    for c_idx in range(cols):
                        tc = odf_table.TableCell()
                        tc.addElement(odf_text.P(text=row_vals[c_idx] if c_idx < len(row_vals) else ""))
                        tr.addElement(tc)
                    tbl.addElement(tr)
                frame.addElement(tbl)
                page.addElement(frame)
        if sdata.notes:
            notes = odf_pres.Notes()
            nf = odf_draw.Frame(width="6in", height="3in", x="0.5in", y="0.5in")
            ntb = odf_draw.TextBox()
            ntb.addElement(odf_text.P(text=sdata.notes))
            nf.addElement(ntb)
            notes.addElement(nf)
            page.addElement(notes)
        odoc.presentation.addElement(page)

    if not as_template:
        odoc.save(str(target_path))
        return

    tmp_odp = work_dir / f"_tpl_{target_path.stem}.odp"
    odoc.save(str(tmp_odp))
    with zipfile.ZipFile(tmp_odp, "r") as zin, zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "mimetype":
                data = b"application/vnd.oasis.opendocument.presentation-template"
            zout.writestr(item, data)


def write_pdf_from_presentation(
    model: PresentationModel,
    target_path: Path,
    options: ConversionOptions,
) -> None:
    """Render each slide 1-to-1 at exact slide dimensions into PDF via PyMuPDF."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    toc: list[list[Any]] = []

    for sdata in model.slides:
        page = doc.new_page(width=model.width_pt, height=model.height_pt)
        toc_title = sdata.title or f"Slide {sdata.index}"
        toc.append([1, toc_title, sdata.index])

        # Render image elements first, then text/tables on top
        for el in sdata.elements:
            if el.kind == "image" and el.image_bytes:
                rect = pymupdf.Rect(
                    el.x_pt,
                    el.y_pt,
                    el.x_pt + max(20.0, el.w_pt),
                    el.y_pt + max(20.0, el.h_pt),
                )
                try:
                    page.insert_image(rect, stream=el.image_bytes, keep_proportion=True)
                except Exception:
                    pass

        for el in sdata.elements:
            if el.kind in {"title", "text"}:
                rect = pymupdf.Rect(
                    max(8.0, el.x_pt),
                    max(8.0, el.y_pt),
                    min(model.width_pt - 8.0, el.x_pt + max(120.0, el.w_pt)),
                    min(model.height_pt - 8.0, el.y_pt + max(40.0, el.h_pt)),
                )
                html_lines: list[str] = []
                for para in el.paragraphs:
                    spans: list[str] = []
                    for r in para:
                        txt = html.escape(r.text)
                        style_bits: list[str] = []
                        if r.font_size_pt:
                            style_bits.append(f"font-size:{r.font_size_pt:.1f}pt;")
                        elif el.kind == "title":
                            style_bits.append("font-size:22pt;font-weight:700;")
                        else:
                            style_bits.append("font-size:13pt;")
                        if r.bold:
                            style_bits.append("font-weight:700;")
                        if r.italic:
                            style_bits.append("font-style:italic;")
                        if r.link_url:
                            txt = f'<a href="{html.escape(r.link_url)}">{txt}</a>'
                        spans.append(f'<span style="{"".join(style_bits)}">{txt}</span>')
                    html_lines.append(f"<p style='margin:2pt 0 4pt 0;'>{''.join(spans)}</p>")
                page.insert_htmlbox(
                    rect,
                    "".join(html_lines),
                    css="body{font-family:Calibri,Arial,sans-serif;color:#111827;}",
                )
            elif el.kind == "table" and el.rows:
                rect = pymupdf.Rect(
                    max(8.0, el.x_pt),
                    max(8.0, el.y_pt),
                    min(model.width_pt - 8.0, el.x_pt + max(200.0, el.w_pt)),
                    min(model.height_pt - 8.0, el.y_pt + max(80.0, el.h_pt)),
                )
                rows_html = []
                for r_idx, row in enumerate(el.rows):
                    tag = "th" if r_idx == 0 else "td"
                    rows_html.append(
                        "<tr>" + "".join(f"<{tag}>{html.escape(c)}</{tag}>" for c in row) + "</tr>"
                    )
                page.insert_htmlbox(
                    rect,
                    f"<table>{''.join(rows_html)}</table>",
                    css="table{border-collapse:collapse;width:100%;font-family:Calibri,Arial,sans-serif;font-size:10pt;}th,td{border:1px solid #94a3b8;padding:4px;}th{background:#f1f5f9;}",
                )

    if len(doc) == 0:
        doc.new_page(width=model.width_pt, height=model.height_pt)

    if options.preserve_metadata:
        doc.set_metadata(
            {
                k: v
                for k, v in {
                    "title": model.title,
                    "author": model.author,
                    "subject": model.subject,
                    "keywords": model.keywords,
                }.items()
                if v
            }
        )
    if toc:
        try:
            doc.set_toc(toc)
        except Exception:
            pass
    doc.save(str(target_path), garbage=2, deflate=True)
    doc.close()


def _presentation_to_document_model(model: PresentationModel) -> DocumentModel:
    doc = DocumentModel(
        title=model.title,
        author=model.author,
        subject=model.subject,
        keywords=model.keywords,
        source_warnings=list(model.warnings),
    )
    for sdata in model.slides:
        heading_txt = sdata.title or f"Slide {sdata.index}"
        doc.blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=heading_txt)]))
        for el in sdata.elements:
            if el.kind == "title":
                continue
            if el.kind == "text":
                for para in el.paragraphs:
                    doc.blocks.append(DocBlock(kind="paragraph", runs=para))
            elif el.kind == "table" and el.rows:
                doc.blocks.append(DocBlock(kind="table", rows=el.rows))
            elif el.kind == "image" and el.image_bytes:
                doc.blocks.append(DocBlock(kind="image", image_bytes=el.image_bytes, image_ext=el.image_ext))
        if sdata.notes:
            doc.blocks.append(
                DocBlock(kind="paragraph", runs=[DocRun(text="Speaker Notes: ", bold=True), DocRun(text=sdata.notes)])
            )
    return doc


def _presentation_to_html(model: PresentationModel, xhtml: bool = False) -> str:
    slide_cards: list[str] = []
    for sdata in model.slides:
        inner: list[str] = [f"<div class='slide-num'>Slide {sdata.index}</div>"]
        for el in sdata.elements:
            if el.kind == "title":
                txt = " ".join("".join(r.text for r in p) for p in el.paragraphs)
                inner.append(f"<h2>{html.escape(txt)}</h2>")
            elif el.kind == "text":
                for p in el.paragraphs:
                    inner.append(f"<p>{html.escape(''.join(r.text for r in p))}</p>")
            elif el.kind == "table" and el.rows:
                rows_h = "".join(
                    "<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>"
                    for row in el.rows
                )
                inner.append(f"<table>{rows_h}</table>")
            elif el.kind == "image" and el.image_bytes:
                b64 = base64.b64encode(el.image_bytes).decode("ascii")
                inner.append(f'<img src="data:image/{el.image_ext};base64,{b64}" alt="slide image" />')
        if sdata.notes:
            inner.append(f"<aside class='notes'><strong>Notes:</strong> {html.escape(sdata.notes)}</aside>")
        slide_cards.append("<section class='slide'>\n" + "\n".join(inner) + "\n</section>")

    css = (
        "body{font-family:Calibri,Arial,sans-serif;background:#f1f5f9;margin:0;padding:24px;}"
        ".slide{background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:28px;margin:0 auto 24px auto;max-width:900px;box-shadow:0 2px 6px rgba(0,0,0,0.06);}"
        ".slide-num{font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;}"
        "table{border-collapse:collapse;width:100%;margin:10px 0;}td,th{border:1px solid #cbd5e1;padding:6px;}"
        ".notes{margin-top:16px;padding:10px;background:#f8fafc;border-left:3px solid #64748b;font-size:0.9em;}"
        "img{max-width:100%;height:auto;}"
    )
    title = html.escape(model.title or "Presentation")
    body = "\n".join(slide_cards)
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


def convert_presentation(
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
) -> tuple[list[str], list[Path], dict[str, Any]]:
    """Convert between presentation formats and export formats."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    src = source_ext.lower().lstrip(".")
    dst = target_ext.lower().lstrip(".")

    if progress_cb:
        progress_cb(15.0, f"Reading .{src} presentation")

    if src in {"ppt", "pps", "pot"} and libreoffice_exe is not None:
        warns, meta = convert_via_libreoffice(
            source_path, target_path, dst, options, work_dir, libreoffice_exe, cancel_event=cancel_event
        )
        return warns, [], meta

    # Fast OOXML macro-stripping upgrade
    if src in {"pptm", "ppsx", "ppsm", "potx", "potm"} and dst == "pptx":
        _, missing = inspect_pptx_fonts(source_path, custom_font_paths=options.custom_font_paths)
        warns = enforce_font_policy(missing, options, context_label=source_path.name)
        staged = _prepare_ooxml_pptx_copy(source_path, work_dir, strip_macros=True)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(staged, target_path)
        if src in {"pptm", "ppsm", "potm"}:
            warns.append("Stripped VBA macro project (vbaProject.bin) while converting to .pptx.")
        if progress_cb:
            progress_cb(100.0, "Conversion complete")
        return warns, [], {"engine": "python-pptx", "macro_stripped": src in {"pptm", "ppsm", "potm"}}

    if src in {"pptx", "pptm", "ppsx", "ppsm", "potx", "potm"}:
        model = read_pptx(source_path, work_dir, options)
    elif src in {"odp", "otp"}:
        model = read_odp(source_path, options)
    elif src in {"ppt", "pps", "pot"}:
        model = read_ole2_ppt(source_path)
    else:
        raise PresentationEngineError(f"Unsupported presentation source: .{src}")

    if cancel_event and cancel_event.is_set():
        raise PresentationEngineError("Conversion cancelled.")

    if progress_cb:
        progress_cb(60.0, f"Writing .{dst} output")

    additional_outputs: list[Path] = []
    warnings = list(model.warnings)

    if dst == "pdf":
        write_pdf_from_presentation(model, target_path, options)
    elif dst in {"pptx", "ppsx", "potx"}:
        write_pptx(model, target_path, work_dir, options, variant=dst)
    elif dst in {"odp", "otp"}:
        write_odp(model, target_path, work_dir, options, as_template=(dst == "otp"))
    elif dst in {"html", "htm"}:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(_presentation_to_html(model, xhtml=False), encoding=options.encoding or "utf-8")
    elif dst == "xhtml":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(_presentation_to_html(model, xhtml=True), encoding=options.encoding or "utf-8")
    elif dst in {"md", "markdown"}:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        parts: list[str] = []
        for sdata in model.slides:
            parts.append(f"## Slide {sdata.index}: {sdata.title or 'Untitled'}")
            for el in sdata.elements:
                if el.kind == "title":
                    continue
                if el.kind == "text":
                    for p in el.paragraphs:
                        parts.append("- " + "".join(r.text for r in p))
                elif el.kind == "table" and el.rows:
                    cols = max(len(r) for r in el.rows)
                    hdr = [el.rows[0][c] if c < len(el.rows[0]) else "" for c in range(cols)]
                    parts.append(
                        "| " + " | ".join(hdr) + " |\n| " + " | ".join("---" for _ in range(cols)) + " |\n"
                        + "\n".join(
                            "| " + " | ".join(row[c] if c < len(row) else "" for c in range(cols)) + " |"
                            for row in el.rows[1:]
                        )
                    )
            if sdata.notes:
                parts.append(f"> Notes: {sdata.notes}")
        target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")
    elif dst == "txt":
        target_path.parent.mkdir(parents=True, exist_ok=True)
        parts = []
        for sdata in model.slides:
            lines = [f"--- Slide {sdata.index}: {sdata.title or 'Untitled'} ---"]
            for el in sdata.elements:
                if el.kind == "text":
                    lines.extend("".join(r.text for r in p) for p in el.paragraphs)
                elif el.kind == "table":
                    lines.extend("\t".join(r) for r in el.rows)
            if sdata.notes:
                lines.append(f"[Notes] {sdata.notes}")
            parts.append("\n".join(lines))
        target_path.write_text("\n\n".join(parts) + "\n", encoding=options.encoding or "utf-8")
    elif dst == "docx":
        doc_model = _presentation_to_document_model(model)
        write_docx(doc_model, target_path, work_dir, options)
    elif dst in {"png", "jpg", "jpeg"}:
        tmp_pdf = work_dir / f"_slides_{source_path.stem}.pdf"
        write_pdf_from_presentation(model, tmp_pdf, options)
        r_warns, additional_outputs, _ = render_pdf_like_to_image_or_svg(
            tmp_pdf, target_path, dst, options, work_dir, cancel_event=cancel_event
        )
        warnings.extend(r_warns)
    else:
        raise PresentationEngineError(f"Unsupported presentation target: .{dst}")

    if progress_cb:
        progress_cb(100.0, "Presentation conversion complete")

    return warnings, additional_outputs, {"engine": "python-pptx/odfpy", "slides": len(model.slides)}
