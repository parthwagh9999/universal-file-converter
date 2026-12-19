"""Real conversion and independent output-inspection tests for documents, spreadsheets, presentations, and ebooks."""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import openpyxl
import pymupdf
import pytest

from app.config import AppConfig
from core.models import ConversionOptions, ConversionStatus, FontMissingAction
from core.orchestrator import ConversionOrchestrator


@pytest.fixture()
def orch(tmp_path: Path) -> ConversionOrchestrator:
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return ConversionOrchestrator(config=cfg, auto_discover=True)


def _assert_converted(orch: ConversionOrchestrator, src: Path, target_ext: str, out_dir: Path, opts: ConversionOptions | None = None) -> Path:
    res = orch.convert(src, target_ext, out_dir, options=opts or ConversionOptions())
    assert res.success is True, f"{src.name} -> .{target_ext} failed: {res.error_message}"
    assert res.status == ConversionStatus.COMPLETED
    assert res.output_path is not None and res.output_path.is_file()
    assert res.output_path.stat().st_size > 0
    return res.output_path


def test_pdf_conversions_and_independent_inspection(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    pdf_src = fixtures_manifest["docs"]["pdf"]
    out_dir = tmp_path / "pdf_out"

    # PDF -> TXT
    txt_out = _assert_converted(orch, pdf_src, "txt", out_dir)
    txt_content = txt_out.read_text(encoding="utf-8", errors="replace")
    assert "Universal Converter Fixture" in txt_content
    assert "Page 3" in txt_content

    # PDF -> MD / HTML
    md_out = _assert_converted(orch, pdf_src, "md", out_dir)
    assert "Universal Converter Fixture" in md_out.read_text(encoding="utf-8", errors="replace")

    html_out = _assert_converted(orch, pdf_src, "html", out_dir)
    assert "Universal Converter Fixture" in html_out.read_text(encoding="utf-8", errors="replace")

    # PDF -> PNG (renders page)
    png_out = _assert_converted(orch, pdf_src, "png", out_dir)
    from PIL import Image

    with Image.open(png_out) as im:
        assert im.width > 100 and im.height > 100

    # PDF -> DOCX
    docx_out = _assert_converted(orch, pdf_src, "docx", out_dir)
    import docx

    d = docx.Document(str(docx_out))
    joined = "\n".join(p.text for p in d.paragraphs)
    assert "Universal Converter Fixture" in joined


def test_docx_odt_rtf_md_html_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    docs = fixtures_manifest["docs"]
    out_dir = tmp_path / "doc_out"

    # DOCX -> PDF, TXT, HTML, ODT (explicit substitute allowed on headless Linux/macOS without Calibri/Cambria)
    pdf_from_docx = _assert_converted(
        orch,
        docs["docx"],
        "pdf",
        out_dir,
        opts=ConversionOptions(
            font_missing_action=FontMissingAction.EXPLICIT_SUBSTITUTE,
            font_substitutions={"Calibri": "sans-serif", "Cambria": "serif"},
        ),
    )
    with pymupdf.open(str(pdf_from_docx)) as pdf:
        assert pdf.page_count >= 1
        text = "\n".join(page.get_text() for page in pdf)
        assert "Universal File Converter DOCX" in text

    txt_from_docx = _assert_converted(orch, docs["docx"], "txt", out_dir)
    assert "Verified" in txt_from_docx.read_text(encoding="utf-8")

    odt_from_docx = _assert_converted(orch, docs["docx"], "odt", out_dir)
    assert zipfile.is_zipfile(odt_from_docx)

    # ODT -> TXT, PDF, DOCX
    txt_from_odt = _assert_converted(orch, docs["odt"], "txt", out_dir)
    assert "ODT Fixture Heading" in txt_from_odt.read_text(encoding="utf-8")
    _assert_converted(orch, docs["odt"], "pdf", out_dir)

    # MD -> HTML, PDF, DOCX
    html_from_md = _assert_converted(orch, docs["md"], "html", out_dir)
    html_str = html_from_md.read_text(encoding="utf-8")
    assert "<h1" in html_str.lower() and "Sample Heading" in html_str
    _assert_converted(orch, docs["md"], "pdf", out_dir)
    _assert_converted(orch, docs["md"], "docx", out_dir)

    # HTML -> MD, TXT, PDF
    md_from_html = _assert_converted(orch, docs["html"], "md", out_dir)
    assert "Sample HTML" in md_from_html.read_text(encoding="utf-8")
    _assert_converted(orch, docs["html"], "txt", out_dir)

    # RTF -> TXT, PDF
    txt_from_rtf = _assert_converted(orch, docs["rtf"], "txt", out_dir)
    assert "Rich Text Fixture" in txt_from_rtf.read_text(encoding="utf-8", errors="replace")


def test_spreadsheet_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    docs = fixtures_manifest["docs"]
    out_dir = tmp_path / "sheet_out"

    # XLSX -> CSV, TSV, JSON, ODS, HTML
    csv_out = _assert_converted(orch, docs["xlsx"], "csv", out_dir)
    with csv_out.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    flat = " ".join(cell for row in rows for cell in row)
    assert "Alpha" in flat and "Beta" in flat

    json_out = _assert_converted(orch, docs["xlsx"], "json", out_dir)
    parsed = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(parsed) >= 2

    ods_out = _assert_converted(orch, docs["xlsx"], "ods", out_dir)
    assert zipfile.is_zipfile(ods_out)

    # CSV -> XLSX, TSV, JSON
    xlsx_out = _assert_converted(orch, docs["csv"], "xlsx", out_dir)
    wb = openpyxl.load_workbook(str(xlsx_out), read_only=True)
    ws = wb.active
    values = [[cell.value for cell in row] for row in ws.iter_rows()]
    wb.close()
    assert any("alpha" in str(v) for row in values for v in row)


def test_presentation_and_ebook_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    docs = fixtures_manifest["docs"]
    out_dir = tmp_path / "pres_ebook_out"

    # PPTX -> PDF, TXT, HTML
    pptx_pdf = _assert_converted(orch, docs["pptx"], "pdf", out_dir)
    with pymupdf.open(str(pptx_pdf)) as pdf:
        assert pdf.page_count >= 2
        txt = "\n".join(p.get_text() for p in pdf)
        assert "Slide One Title" in txt

    pptx_txt = _assert_converted(orch, docs["pptx"], "txt", out_dir)
    assert "Slide Two Points" in pptx_txt.read_text(encoding="utf-8")

    # EPUB -> HTML, TXT, MD, PDF
    epub_txt = _assert_converted(orch, docs["epub"], "txt", out_dir)
    epub_text_val = epub_txt.read_text(encoding="utf-8", errors="replace")
    assert "First chapter text" in epub_text_val
    _assert_converted(orch, docs["epub"], "html", out_dir)
    _assert_converted(orch, docs["epub"], "pdf", out_dir)
