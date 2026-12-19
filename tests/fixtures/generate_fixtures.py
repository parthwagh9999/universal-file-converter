"""Generate a comprehensive suite of legally redistributable synthetic test fixtures.

Every fixture is created programmatically using open-source Python libraries and
FFmpeg so that the repository contains zero external copyrighted sample assets.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

FIXTURES_ROOT = Path(__file__).resolve().parent


def _find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    candidates = [
        Path(r"C:\Tools\ffmpeg-8.1.2-essentials_build\ffmpeg-8.1.2-essentials_build\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _run_ffmpeg(args: list[str]) -> bool:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return False
    creationflags = 0x08000000 if sys.platform == "win32" else 0
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=creationflags,
        shell=False,
    )
    return proc.returncode == 0


def generate_fonts(fonts_dir: Path) -> dict[str, Path]:
    """Generate synthetic TTF and WOFF2 fonts via fontTools."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.t2CharStringPen import T2CharStringPen
    from fontTools.ttLib import TTFont
    from fontTools.ttLib.tables._g_l_y_f import Glyph

    fonts_dir.mkdir(parents=True, exist_ok=True)
    ttf_path = fonts_dir / "synthetic.ttf"
    woff2_path = fonts_dir / "synthetic.woff2"
    otf_path = fonts_dir / "synthetic.otf"

    glyph_order = [".notdef", "space", "A", "B", "C", "a", "b", "c", "zero", "one"]
    cmap = {
        0x20: "space",
        0x41: "A",
        0x42: "B",
        0x43: "C",
        0x61: "a",
        0x62: "b",
        0x63: "c",
        0x30: "zero",
        0x31: "one",
    }

    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap(cmap)

    glyf_dict: dict[str, Glyph] = {}
    metrics: dict[str, tuple[int, int]] = {}
    for gname in glyph_order:
        if gname == "space":
            glyf_dict[gname] = Glyph()
            metrics[gname] = (300, 0)
        else:
            from fontTools.pens.ttGlyphPen import TTGlyphPen

            pen = TTGlyphPen(None)
            pen.moveTo((60, 0))
            pen.lineTo((540, 0))
            pen.lineTo((540, 700))
            pen.lineTo((60, 700))
            pen.closePath()
            glyf_dict[gname] = pen.glyph()
            metrics[gname] = (600, 60)

    fb.setupGlyf(glyf_dict)
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable(
        {
            "familyName": "SyntheticTestSans",
            "styleName": "Regular",
            "uniqueFontIdentifier": "SyntheticTestSans-Regular-1.0",
            "fullName": "SyntheticTestSans Regular",
            "version": "Version 1.000",
            "psName": "SyntheticTestSans-Regular",
        }
    )
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, fsType=0)
    fb.setupPost()
    fb.save(str(ttf_path))

    # WOFF2 from TTF
    font = TTFont(str(ttf_path))
    font.flavor = "woff2"
    font.save(str(woff2_path))

    # CFF OTF
    fb_otf = FontBuilder(1000, isTTF=False)
    fb_otf.setupGlyphOrder(glyph_order)
    fb_otf.setupCharacterMap(cmap)
    charstrings = {}
    for gname in glyph_order:
        pen = T2CharStringPen(600 if gname != "space" else 300, None)
        if gname != "space":
            pen.moveTo((60, 0))
            pen.lineTo((540, 0))
            pen.lineTo((540, 700))
            pen.lineTo((60, 700))
            pen.closePath()
        charstrings[gname] = pen.getCharString()
    fb_otf.setupCFF(
        psName="SyntheticTestSans-Regular",
        fontInfo={"FullName": "SyntheticTestSans Regular"},
        charStringsDict=charstrings,
        privateDict={"defaultWidthX": 600, "nominalWidthX": 600},
    )
    fb_otf.setupHorizontalMetrics(metrics)
    fb_otf.setupHorizontalHeader(ascent=800, descent=-200)
    fb_otf.setupNameTable({"familyName": "SyntheticTestSans", "styleName": "Regular"})
    fb_otf.setupOS2(sTypoAscender=800, sTypoDescender=-200, fsType=0)
    fb_otf.setupPost()
    fb_otf.save(str(otf_path))

    return {"ttf": ttf_path, "woff2": woff2_path, "otf": otf_path}


def generate_docs(docs_dir: Path, ttf_path: Path | None = None) -> dict[str, Path]:
    """Generate PDF, DOCX, XLSX, PPTX, ODT, EPUB, HTML, MD, CSV, TSV, TXT, RTF, XML."""
    docs_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. PDF with embedded font, metadata, bookmarks, hyperlinks, 3 pages
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont as RLTTFont
    from reportlab.pdfgen import canvas

    pdf_path = docs_dir / "sample.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    c.setTitle("Universal Converter Test Document")
    c.setAuthor("QA Verifier")
    c.setSubject("Fidelity & Regression Fixture")
    c.setKeywords("pdf,fidelity,fonts,metadata")

    embedded_font_name = "Helvetica"
    if ttf_path and ttf_path.is_file():
        try:
            pdfmetrics.registerFont(RLTTFont("SyntheticTestSans", str(ttf_path)))
            embedded_font_name = "SyntheticTestSans"
        except Exception:
            embedded_font_name = "Helvetica"

    for page_idx in range(1, 4):
        c.bookmarkPage(f"page_{page_idx}")
        c.addOutlineEntry(f"Section {page_idx}", f"page_{page_idx}", level=0)
        c.setFont("Helvetica-Bold", 16)
        c.drawString(72, 720, f"Universal Converter Fixture - Page {page_idx}")
        c.setFont("Helvetica", 11)
        c.drawString(72, 690, f"Page {page_idx} deterministic content check: ABCabc01.")
        if embedded_font_name != "Helvetica":
            c.setFont(embedded_font_name, 12)
            c.drawString(72, 660, "ABC abc 01")
        c.setFont("Helvetica", 10)
        c.linkURL("https://example.org/spec", (72, 620, 260, 636), relative=0)
        c.drawString(72, 624, "Reference link: https://example.org/spec")
        c.rect(72, 540, 120, 50, stroke=1, fill=0)
        c.showPage()
    c.save()
    out["pdf"] = pdf_path

    # 2. DOCX with headings, table, metadata
    import docx

    docx_path = docs_dir / "sample.docx"
    d = docx.Document()
    d.core_properties.title = "Sample DOCX Fixture"
    d.core_properties.author = "QA Verifier"
    d.add_heading("Universal File Converter DOCX", level=1)
    p = d.add_paragraph("Paragraph with ")
    run_b = p.add_run("bold")
    run_b.bold = True
    p.add_run(" and ")
    run_i = p.add_run("italic")
    run_i.italic = True
    p.add_run(" text.")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Key"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Status"
    table.cell(1, 1).text = "Verified"
    d.save(str(docx_path))
    out["docx"] = docx_path

    # Missing-font DOCX for preflight font-missing check
    missing_font_docx = docs_dir / "missing_font.docx"
    dm = docx.Document()
    dm.core_properties.title = "Missing Font Fixture"
    pm = dm.add_paragraph()
    rm = pm.add_run("Text requiring unavailable font.")
    rm.font.name = "NonExistentFictionalFont_9999"
    dm.save(str(missing_font_docx))
    out["missing_font_docx"] = missing_font_docx

    # 3. XLSX with 2 sheets, numbers, strings, formula
    import openpyxl

    xlsx_path = docs_dir / "sample.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Summary"
    ws1.append(["Item", "Count", "Price"])
    ws1.append(["Alpha", 3, 12.5])
    ws1.append(["Beta", 7, 4.0])
    ws1.append(["Total", "=SUM(B2:B3)", "=SUM(C2:C3)"])
    ws2 = wb.create_sheet("Metrics")
    ws2.append(["Metric", "Score"])
    ws2.append(["Accuracy", 99.5])
    wb.save(str(xlsx_path))
    out["xlsx"] = xlsx_path

    # 4. PPTX with 2 slides & notes
    from pptx import Presentation

    pptx_path = docs_dir / "sample.pptx"
    prs = Presentation()
    prs.core_properties.title = "Sample Presentation"
    prs.core_properties.author = "QA Verifier"
    s1 = prs.slides.add_slide(prs.slide_layouts[0])
    s1.shapes.title.text = "Slide One Title"
    s1.placeholders[1].text = "Subtitle content for conversion."
    s1.notes_slide.notes_text_frame.text = "Speaker note on slide one."
    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "Slide Two Points"
    s2.placeholders[1].text = "Point A\nPoint B"
    prs.save(str(pptx_path))
    out["pptx"] = pptx_path

    # 5. ODT via odfpy
    from odf.opendocument import OpenDocumentText
    from odf.text import H, P

    odt_path = docs_dir / "sample.odt"
    odt_doc = OpenDocumentText()
    odt_doc.text.addElement(H(outlinelevel=1, text="ODT Fixture Heading"))
    odt_doc.text.addElement(P(text="ODT body paragraph with deterministic text."))
    odt_doc.save(str(odt_path))
    out["odt"] = odt_path

    # 6. EPUB via ebooklib
    from ebooklib import epub

    epub_path = docs_dir / "sample.epub"
    book = epub.EpubBook()
    book.set_identifier("ufc-test-epub-001")
    book.set_title("Synthetic Test Ebook")
    book.set_language("en")
    book.add_author("QA Verifier")
    ch1 = epub.EpubHtml(title="Chapter 1", file_name="chap_01.xhtml", lang="en")
    ch1.content = "<html><body><h1>Chapter 1</h1><p>First chapter text.</p></body></html>"
    ch2 = epub.EpubHtml(title="Chapter 2", file_name="chap_02.xhtml", lang="en")
    ch2.content = "<html><body><h1>Chapter 2</h1><p>Second chapter text.</p></body></html>"
    book.add_item(ch1)
    book.add_item(ch2)
    book.toc = (epub.Link("chap_01.xhtml", "Chapter 1", "c1"), epub.Link("chap_02.xhtml", "Chapter 2", "c2"))
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", ch1, ch2]
    epub.write_epub(str(epub_path), book)
    out["epub"] = epub_path

    # 7. Plain text, Markdown, HTML, CSV, TSV, RTF, XML
    md_path = docs_dir / "sample.md"
    md_path.write_text("# Sample Heading\n\nSome **bold** and *italic* text.\n\n- Item 1\n- Item 2\n", encoding="utf-8")
    out["md"] = md_path

    html_path = docs_dir / "sample.html"
    html_path.write_text(
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Sample HTML</title></head>"
        "<body><h1>Sample HTML</h1><p>Clean paragraph.</p></body></html>",
        encoding="utf-8",
    )
    out["html"] = html_path

    txt_path = docs_dir / "sample.txt"
    txt_path.write_text("Line 1: Hello Converter\nLine 2: UTF-8 check αβγ\n", encoding="utf-8")
    out["txt"] = txt_path

    csv_path = docs_dir / "sample.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "name", "value"])
        w.writerow([1, "alpha", 10.5])
        w.writerow([2, "beta", 20.25])
    out["csv"] = csv_path

    tsv_path = docs_dir / "sample.tsv"
    with tsv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["id", "name", "value"])
        w.writerow([1, "alpha", 10.5])
        w.writerow([2, "beta", 20.25])
    out["tsv"] = tsv_path

    rtf_path = docs_dir / "sample.rtf"
    rtf_path.write_text(
        r"{\rtf1\ansi\deff0 {\fonttbl {\f0 Courier;}}\f0\fs24 Rich Text Fixture.\par Second line.\par}",
        encoding="ascii",
    )
    out["rtf"] = rtf_path

    xml_path = docs_dir / "sample.xml"
    xml_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<catalog><item id="1"><name>Widget</name><price>9.99</price></item></catalog>\n',
        encoding="utf-8",
    )
    out["xml"] = xml_path

    return out


def generate_images_and_vectors(media_dir: Path) -> dict[str, Path]:
    """Generate RGBA PNG, animated GIF, animated WebP, multipage TIFF, EXIF JPEG, SVG."""
    import piexif
    from PIL import Image, ImageCms, ImageDraw, PngImagePlugin

    media_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    srgb_profile = ImageCms.createProfile("sRGB")
    icc_bytes = ImageCms.ImageCmsProfile(srgb_profile).tobytes()

    exif_dict = {
        "0th": {
            piexif.ImageIFD.Make: b"SyntheticCam",
            piexif.ImageIFD.Model: b"Model-QA1",
            piexif.ImageIFD.Software: b"UFC-FixtureGen",
            piexif.ImageIFD.Orientation: 1,
        },
        "Exif": {
            piexif.ExifIFD.DateTimeOriginal: b"2026:12:18 12:00:00",
        },
    }
    exif_bytes = piexif.dump(exif_dict)

    # 1. Transparent RGBA PNG with ICC, DPI, tEXt & EXIF
    png_img = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    draw = ImageDraw.Draw(png_img)
    draw.rectangle([4, 4, 30, 40], fill=(220, 40, 40, 255))
    draw.rectangle([24, 10, 58, 44], fill=(40, 120, 240, 128))
    png_meta = PngImagePlugin.PngInfo()
    png_meta.add_text("Author", "QA Verifier")
    png_meta.add_text("Description", "Transparent RGBA PNG with ICC")
    png_path = media_dir / "transparent.png"
    png_img.save(
        png_path,
        format="PNG",
        icc_profile=icc_bytes,
        dpi=(150, 150),
        pnginfo=png_meta,
        exif=exif_bytes,
    )
    out["transparent_png"] = png_path

    # 2. Animated GIF (4 frames)
    frames_gif: list[Image.Image] = []
    for i in range(4):
        fr = Image.new("RGBA", (48, 48), (20, 20, 40, 255))
        d = ImageDraw.Draw(fr)
        d.ellipse([4 + i * 6, 8, 24 + i * 6, 28], fill=(255, 180 - i * 30, 40, 255))
        frames_gif.append(fr)
    gif_path = media_dir / "animated.gif"
    frames_gif[0].save(
        gif_path,
        format="GIF",
        save_all=True,
        append_images=frames_gif[1:],
        duration=[100, 150, 200, 250],
        loop=0,
    )
    out["animated_gif"] = gif_path

    # 3. Animated RGBA WebP with ICC (4 frames)
    webp_path = media_dir / "animated.webp"
    frames_gif[0].save(
        webp_path,
        format="WEBP",
        save_all=True,
        append_images=frames_gif[1:],
        duration=[120, 120, 120, 120],
        loop=0,
        lossless=True,
        icc_profile=icc_bytes,
    )
    out["animated_webp"] = webp_path

    # 4. Multipage TIFF with ICC & EXIF (3 pages)
    tiff_pages = []
    for i, color in enumerate([(200, 50, 50), (50, 200, 50), (50, 50, 200)]):
        pg = Image.new("RGB", (48, 48), color)
        tiff_pages.append(pg)
    tiff_path = media_dir / "multipage.tiff"
    tiff_pages[0].save(
        tiff_path,
        format="TIFF",
        save_all=True,
        append_images=tiff_pages[1:],
        icc_profile=icc_bytes,
        exif=exif_bytes,
        dpi=(300, 300),
    )
    out["multipage_tiff"] = tiff_path

    # 5. JPEG with EXIF & ICC
    jpg_img = Image.new("RGB", (64, 48), (30, 90, 150))
    ImageDraw.Draw(jpg_img).rectangle([10, 10, 54, 38], fill=(240, 200, 60))
    jpg_path = media_dir / "photo_exif.jpg"
    jpg_img.save(jpg_path, format="JPEG", quality=95, icc_profile=icc_bytes, exif=exif_bytes, dpi=(72, 72))
    out["photo_exif_jpg"] = jpg_path

    # 6. Clean vector SVG
    svg_path = media_dir / "sample.svg"
    svg_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80">\n'
        '  <rect x="4" y="4" width="112" height="72" fill="#2b579a" stroke="#ffffff" stroke-width="2"/>\n'
        '  <circle cx="40" cy="40" r="20" fill="#f2c811"/>\n'
        '  <text x="70" y="45" font-family="sans-serif" font-size="14" fill="#ffffff">UFC</text>\n'
        '</svg>\n',
        encoding="utf-8",
    )
    out["svg"] = svg_path

    return out


def generate_audio_video_subtitles(media_dir: Path) -> dict[str, Path]:
    """Generate multi-stream WAV, FLAC, SRT, VTT, ASS, MKV, and MP4 via FFmpeg."""
    media_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # Subtitles first (pure text)
    srt_path = media_dir / "sample_subs.srt"
    srt_path.write_text(
        "1\n00:00:00,100 --> 00:00:00,700\nFirst subtitle cue\n\n"
        "2\n00:00:00,800 --> 00:00:01,400\nSecond subtitle cue\n",
        encoding="utf-8",
    )
    out["srt"] = srt_path

    vtt_path = media_dir / "sample_subs.vtt"
    vtt_path.write_text(
        "WEBVTT\n\n00:00:00.100 --> 00:00:00.700\nFirst subtitle cue\n\n"
        "00:00:00.800 --> 00:00:01.400\nSecond subtitle cue\n",
        encoding="utf-8",
    )
    out["vtt"] = vtt_path

    ass_path = media_dir / "sample_subs.ass"
    ass_path.write_text(
        "[Script Info]\nTitle: Synthetic Subtitles\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.10,0:00:00.70,Default,,0,0,0,,First subtitle cue\n"
        "Dialogue: 0,0:00:00.80,0:00:01.40,Default,,0,0,0,,Second subtitle cue\n",
        encoding="utf-8",
    )
    out["ass"] = ass_path

    # WAV 48kHz stereo 1.2s
    wav_path = media_dir / "stereo_48k.wav"
    if _run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.2",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1.2",
            "-filter_complex", "[0:a][1:a]amerge=inputs=2[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(wav_path),
        ]
    ):
        out["wav"] = wav_path

    # FLAC 44.1kHz stereo with tags
    flac_path = media_dir / "tagged.flac"
    if _run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=44100:duration=1.2",
            "-ac", "2",
            "-metadata", "title=Synthetic Tone",
            "-metadata", "artist=QA Verifier",
            "-metadata", "album=Test Suite",
            "-c:a", "flac", str(flac_path),
        ]
    ):
        out["flac"] = flac_path

    # Chapters metadata file
    chapters_path = media_dir / "_chapters.ffmeta"
    chapters_path.write_text(
        ";FFMETADATA1\n"
        "title=Multistream Fixture\n\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=750\ntitle=Intro\n\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=750\nEND=1500\ntitle=Part Two\n",
        encoding="utf-8",
    )

    # MKV with video + audio + subtitle + chapters
    mkv_path = media_dir / "multistream.mkv"
    if _run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=size=160x120:rate=24:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.5",
            "-i", str(srt_path),
            "-i", str(chapters_path),
            "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map_metadata", "3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-ac", "2",
            "-c:s", "srt",
            str(mkv_path),
        ]
    ):
        out["mkv"] = mkv_path

    # MP4 with video + audio + mov_text subtitle + chapters
    mp4_path = media_dir / "multistream.mp4"
    if _run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=size=160x120:rate=24:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.5",
            "-i", str(srt_path),
            "-i", str(chapters_path),
            "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map_metadata", "3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-ac", "2",
            "-c:s", "mov_text",
            str(mp4_path),
        ]
    ):
        out["mp4"] = mp4_path

    if chapters_path.exists():
        chapters_path.unlink()

    return out


def generate_archives(archives_dir: Path) -> dict[str, Path]:
    """Generate nested ZIP, TAR.GZ, TAR.BZ2, TAR.XZ, and 7Z archives."""
    archives_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    payload_files = {
        "readme.txt": b"Universal File Converter Archive Payload\n",
        "sub/data.json": b'{"ok": true, "items": [1, 2, 3]}\n',
        "sub/binary.bin": bytes(range(256)),
    }

    # Inner tar.gz for nested archive testing
    inner_tgz = archives_dir / "_inner.tar.gz"
    with tarfile.open(inner_tgz, "w:gz") as tf:
        info = tarfile.TarInfo("deep/nested.txt")
        data = b"Deeply nested archive content\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    # Nested ZIP
    nested_zip = archives_dir / "nested.zip"
    with zipfile.ZipFile(nested_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in payload_files.items():
            zf.writestr(rel, content)
        zf.write(inner_tgz, arcname="sub/inner.tar.gz")
    out["nested_zip"] = nested_zip

    # Flat TAR variants
    for ext, mode in [("tar", "w"), ("tar.gz", "w:gz"), ("tar.bz2", "w:bz2"), ("tar.xz", "w:xz")]:
        p = archives_dir / f"sample.{ext}"
        with tarfile.open(p, mode) as tf:
            for rel, content in payload_files.items():
                info = tarfile.TarInfo(rel)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        out[ext.replace(".", "_")] = p

    # 7Z via py7zr
    try:
        import py7zr

        p7z = archives_dir / "sample.7z"
        with py7zr.SevenZipFile(p7z, "w") as sz:
            for rel, content in payload_files.items():
                sz.writestr(content, rel)
        out["7z"] = p7z
    except Exception:
        pass

    if inner_tgz.exists():
        inner_tgz.unlink()

    return out


def generate_data_and_3d(data_dir: Path) -> dict[str, Path]:
    """Generate STL, OBJ, GLB, DXF, GeoJSON, JSON, YAML, Parquet, SQLite, VCF, ICS, EML."""
    data_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. 3D meshes (unit cube: volume=1.0, extents=[1, 1, 1])
    import trimesh

    box = trimesh.creation.box(extents=(1.0, 1.0, 1.0))
    for ext in ("stl", "obj", "glb", "ply", "off"):
        p = data_dir / f"cube.{ext}"
        box.export(str(p))
        out[ext] = p

    # 2. CAD DXF
    import ezdxf

    dxf_path = data_dir / "drawing.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("WALLS", color=1)
    doc.layers.add("DIMENSIONS", color=3)
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "WALLS"})
    msp.add_line((10, 0), (10, 5), dxfattribs={"layer": "WALLS"})
    msp.add_circle((5, 2.5), radius=1.5, dxfattribs={"layer": "DIMENSIONS"})
    msp.add_text("ROOM A", dxfattribs={"layer": "DIMENSIONS", "height": 0.5})
    doc.saveas(str(dxf_path))
    out["dxf"] = dxf_path

    # 3. GeoJSON
    geojson_path = data_dir / "points.geojson"
    geojson_obj = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": "Origin", "kind": "landmark"},
                "geometry": {"type": "Point", "coordinates": [12.34, 56.78]},
            },
            {
                "type": "Feature",
                "properties": {"name": "Zone A"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]],
                },
            },
        ],
    }
    geojson_path.write_text(json.dumps(geojson_obj, indent=2), encoding="utf-8")
    out["geojson"] = geojson_path

    # 4. JSON & YAML & TOML & INI
    records = [
        {"id": 1, "name": "Alice", "score": 95.5, "active": True},
        {"id": 2, "name": "Bob", "score": 88.0, "active": False},
        {"id": 3, "name": "Carol", "score": 91.25, "active": True},
    ]
    json_path = data_dir / "records.json"
    json_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    out["json"] = json_path

    import yaml

    yaml_path = data_dir / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump({"service": "converter", "version": 1, "items": records}, sort_keys=False),
        encoding="utf-8",
    )
    out["yaml"] = yaml_path

    toml_path = data_dir / "settings.toml"
    toml_path.write_text('[app]\nname = "converter"\nthreads = 4\nlossless = true\n', encoding="utf-8")
    out["toml"] = toml_path

    # 5. Parquet
    import pandas as pd

    df = pd.DataFrame(records)
    parquet_path = data_dir / "table.parquet"
    df.to_parquet(parquet_path, index=False)
    out["parquet"] = parquet_path

    # 6. SQLite database
    sqlite_path = data_dir / "sample.sqlite"
    if sqlite_path.exists():
        sqlite_path.unlink()
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, score REAL)")
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT)")
        conn.executemany(
            "INSERT INTO users (id, name, score) VALUES (?, ?, ?)",
            [(1, "Alice", 95.5), (2, "Bob", 88.0)],
        )
        conn.executemany(
            "INSERT INTO events (id, user_id, kind) VALUES (?, ?, ?)",
            [(1, 1, "convert"), (2, 2, "inspect")],
        )
        conn.commit()
    finally:
        conn.close()
    out["sqlite"] = sqlite_path

    # 7. VCF, ICS, EML
    vcf_path = data_dir / "contact.vcf"
    vcf_path.write_text(
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ada Lovelace\r\nN:Lovelace;Ada;;;\r\nEMAIL:ada@example.org\r\nEND:VCARD\r\n",
        encoding="utf-8",
    )
    out["vcf"] = vcf_path

    ics_path = data_dir / "event.ics"
    ics_path.write_text(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//UFC//Test//EN\r\n"
        "BEGIN:VEVENT\r\nUID:ufc-event-1@example.org\r\nDTSTAMP:20261218T120000Z\r\n"
        "DTSTART:20261218T140000Z\r\nDTEND:20261218T150000Z\r\nSUMMARY:QA Review\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        encoding="utf-8",
    )
    out["ics"] = ics_path

    eml_path = data_dir / "message.eml"
    eml_path.write_text(
        "From: sender@example.org\r\nTo: receiver@example.org\r\nSubject: Synthetic Test Email\r\n"
        "Date: Fri, 18 Dec 2026 12:00:00 +0000\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        "Hello from synthetic EML fixture.\r\n",
        encoding="utf-8",
    )
    out["eml"] = eml_path

    return out


def generate_malformed_and_mismatched(
    malformed_dir: Path,
    media_out: dict[str, Path],
    docs_out: dict[str, Path],
) -> dict[str, Path]:
    """Generate extension-mismatched, corrupted, empty, and dangerous-content fixtures."""
    malformed_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # Valid PNG bytes saved with .jpg extension
    png_as_jpg = malformed_dir / "png_named_as.jpg"
    shutil.copyfile(media_out["transparent_png"], png_as_jpg)
    out["png_as_jpg"] = png_as_jpg

    # Valid PDF bytes saved with .txt extension
    pdf_as_txt = malformed_dir / "pdf_named_as.txt"
    shutil.copyfile(docs_out["pdf"], pdf_as_txt)
    out["pdf_as_txt"] = pdf_as_txt

    # Valid JPEG bytes saved with .png extension
    jpg_as_png = malformed_dir / "jpeg_named_as.png"
    shutil.copyfile(media_out["photo_exif_jpg"], jpg_as_png)
    out["jpg_as_png"] = jpg_as_png

    # Corrupted truncated PDF
    corrupted_pdf = malformed_dir / "corrupted.pdf"
    corrupted_pdf.write_bytes(b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog /Broken ")
    out["corrupted_pdf"] = corrupted_pdf

    # Corrupted truncated PNG
    corrupted_png = malformed_dir / "corrupted.png"
    corrupted_png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10")
    out["corrupted_png"] = corrupted_png

    # Corrupted truncated ZIP
    corrupted_zip = malformed_dir / "corrupted.zip"
    corrupted_zip.write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00corrupt_payload")
    out["corrupted_zip"] = corrupted_zip

    # Empty 0-byte file
    empty_bin = malformed_dir / "empty.bin"
    empty_bin.write_bytes(b"")
    out["empty_bin"] = empty_bin

    # Random non-magic bytes
    random_dat = malformed_dir / "random_garbage.dat"
    random_dat.write_bytes(bytes((i * 37 + 13) % 256 for i in range(128)))
    out["random_dat"] = random_dat

    # Dangerous SVG with <script>
    dangerous_svg = malformed_dir / "dangerous.svg"
    dangerous_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50" height="50">'
        '<script>alert("xss")</script><rect width="50" height="50" fill="red"/></svg>',
        encoding="utf-8",
    )
    out["dangerous_svg"] = dangerous_svg

    # Untrusted pickle file (valid protocol 4 bytes for {"a": 1}, never unpickled)
    import pickle

    sample_pkl = malformed_dir / "sample.pkl"
    sample_pkl.write_bytes(pickle.dumps({"safe_dict": [1, 2, 3]}, protocol=4))
    out["sample_pkl"] = sample_pkl

    return out


def ensure_all_fixtures(root: Path | None = None, force: bool = False) -> dict[str, dict[str, Path]]:
    """Idempotently generate all fixture groups under `root` (defaults to `tests/fixtures`)."""
    base = root or FIXTURES_ROOT
    manifest_path = base / "manifest.json"
    if manifest_path.is_file() and not force:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            all_exist = all(Path(p).is_file() for group in data.values() for p in group.values())
            if all_exist:
                return {g: {k: Path(v) for k, v in items.items()} for g, items in data.items()}
        except Exception:
            pass

    fonts = generate_fonts(base / "fonts")
    docs = generate_docs(base / "docs", ttf_path=fonts.get("ttf"))
    media = generate_images_and_vectors(base / "media")
    av_subs = generate_audio_video_subtitles(base / "media")
    media.update(av_subs)
    archives = generate_archives(base / "archives")
    data_3d = generate_data_and_3d(base / "data_3d")
    malformed = generate_malformed_and_mismatched(base / "malformed", media, docs)

    manifest = {
        "fonts": fonts,
        "docs": docs,
        "media": media,
        "archives": archives,
        "data_3d": data_3d,
        "malformed": malformed,
    }
    serializable = {g: {k: str(v) for k, v in items.items()} for g, items in manifest.items()}
    manifest_path.write_text(json.dumps(serializable, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    generated = ensure_all_fixtures(force=True)
    for group, items in generated.items():
        print(f"[{group}] {len(items)} fixtures:")
        for name, path in items.items():
            sha = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
            print(f"  - {name}: {path.name} ({path.stat().st_size} B, sha256={sha})")
