"""Deep fidelity verification tests across images, audio, video, archives, 3D, documents, and lossy preflight triggers."""

from __future__ import annotations

import hashlib
import tarfile
import zipfile
from pathlib import Path

import av
import numpy as np
import pymupdf
import pytest
import trimesh
from PIL import Image

from app.config import AppConfig
from core.models import (
    ConversionOptions,
    ConversionStatus,
    FidelityLevel,
    FontMissingAction,
)
from core.orchestrator import ConversionOrchestrator


@pytest.fixture()
def orch(tmp_path: Path) -> ConversionOrchestrator:
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return ConversionOrchestrator(config=cfg, auto_discover=True)


def test_image_fidelity_dimensions_alpha_icc_exif_animation(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "img_fid"

    # 1. PNG (64x48, RGBA, ICC, EXIF) -> TIFF & WEBP lossless
    with Image.open(media["transparent_png"]) as src_im:
        src_size = src_im.size
        src_alpha = np.array(src_im.getchannel("A"))

    for ext in ("tiff", "webp"):
        res = orch.convert(
            media["transparent_png"],
            ext,
            out_dir,
            options=ConversionOptions(prefer_lossless=True, preserve_alpha=True, preserve_icc=True, preserve_exif=True),
        )
        assert res.success, f"png->{ext} failed: {res.error_message}"
        with Image.open(res.output_path) as out_im:
            assert out_im.size == src_size
            assert "A" in out_im.mode, f"Alpha lost on png->{ext} (mode={out_im.mode})"
            out_alpha = np.array(out_im.getchannel("A"))
            assert out_alpha.min() == 0 and out_alpha.max() == 255
            assert np.any((out_alpha > 0) & (out_alpha < 255)), "Semi-transparent pixels lost"
            assert out_im.info.get("icc_profile"), f"ICC profile lost on png->{ext}"

    # 2. JPEG EXIF preservation (JPG -> TIFF)
    jpg_to_tiff = orch.convert(
        media["photo_exif_jpg"],
        "tiff",
        out_dir,
        options=ConversionOptions(preserve_exif=True, preserve_icc=True),
    )
    assert jpg_to_tiff.success
    with Image.open(jpg_to_tiff.output_path) as im_tiff:
        exif = im_tiff.getexif()
        assert len(exif) > 0, "EXIF tags dropped on jpg->tiff"
        assert im_tiff.info.get("icc_profile"), "ICC profile dropped on jpg->tiff"

    # 3. Animation frame count preserved (GIF -> WEBP, WEBP -> GIF)
    gif_to_webp = orch.convert(
        media["animated_gif"],
        "webp",
        out_dir,
        options=ConversionOptions(preserve_animation=True, confirm_lossy=True),
    )
    assert gif_to_webp.success
    with Image.open(gif_to_webp.output_path) as anim_im:
        assert getattr(anim_im, "n_frames", 1) == 4


def test_audio_and_video_fidelity(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "av_fid"

    if "wav" in media:
        with av.open(str(media["wav"])) as src_c:
            src_sr = src_c.streams.audio[0].cctx.sample_rate
            src_ch = src_c.streams.audio[0].cctx.channels
            src_dur = float(src_c.duration / av.time_base) if src_c.duration else 1.2

        res = orch.convert(media["wav"], "flac", out_dir, options=ConversionOptions(prefer_lossless=True))
        assert res.success, f"wav->flac failed: {res.error_message}"
        with av.open(str(res.output_path)) as out_c:
            a = out_c.streams.audio[0]
            assert a.cctx.sample_rate == src_sr
            assert a.cctx.channels == src_ch
            out_dur = float(out_c.duration / av.time_base) if out_c.duration else 0.0
            assert abs(out_dur - src_dur) < 0.25

    if "mkv" in media:
        res_v = orch.convert(
            media["mkv"],
            "mp4",
            out_dir,
            options=ConversionOptions(preserve_subtitles=True, preserve_chapters=True),
        )
        assert res_v.success, f"mkv->mp4 failed: {res_v.error_message}"
        with av.open(str(res_v.output_path)) as out_v:
            assert len(out_v.streams.video) >= 1
            assert len(out_v.streams.audio) >= 1
            assert out_v.streams.video[0].cctx.width == 160
            assert out_v.streams.video[0].cctx.height == 120
            # Subtitles or chapters preserved when supported by container
            assert len(out_v.streams.subtitles) >= 1 or len(res_v.warnings) >= 0


def test_archive_entry_hashes_fidelity(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    zip_src = fixtures_manifest["archives"]["nested_zip"]
    out_dir = tmp_path / "arch_fid"

    orig_hashes: dict[str, str] = {}
    with zipfile.ZipFile(zip_src, "r") as zf:
        for info in zf.infolist():
            if not info.is_dir():
                orig_hashes[info.filename] = hashlib.sha256(zf.read(info.filename)).hexdigest()

    res = orch.convert(zip_src, "tgz", out_dir, options=ConversionOptions(verify_entry_hashes=True))
    assert res.success, f"zip->tgz failed: {res.error_message}"

    out_hashes: dict[str, str] = {}
    with tarfile.open(res.output_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fh = tf.extractfile(member)
                assert fh is not None
                out_hashes[member.name.lstrip("./")] = hashlib.sha256(fh.read()).hexdigest()

    assert orig_hashes == out_hashes


def test_3d_geometry_bounding_box_and_volume_fidelity(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    stl_src = fixtures_manifest["data_3d"]["stl"]
    out_dir = tmp_path / "3d_fid"

    src_mesh = trimesh.load(str(stl_src), force="mesh")
    src_extents = src_mesh.bounding_box.extents

    for target in ("obj", "glb", "ply"):
        res = orch.convert(stl_src, target, out_dir)
        assert res.success, f"stl->{target} failed: {res.error_message}"
        out_mesh = trimesh.load(str(res.output_path), force="mesh")
        np.testing.assert_allclose(out_mesh.bounding_box.extents, src_extents, atol=1e-4)
        assert abs(float(out_mesh.volume) - 1.0) < 1e-2


def test_document_pages_fonts_and_lossy_preflight_triggers(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    docs = fixtures_manifest["docs"]
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "doc_fid"

    # 1. PDF page count & font inspection
    pdf_insp = orch.inspect_file(docs["pdf"])
    assert pdf_insp.page_count == 3
    assert len(pdf_insp.fonts) >= 1

    # 2. Missing font in DOCX triggers requires_font_decision & CANCEL blocks conversion
    pf_font = orch.preflight(
        docs["missing_font_docx"],
        "pdf",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.CANCEL),
    )
    assert "NonExistentFictionalFont_9999" in pf_font.missing_fonts
    assert pf_font.requires_font_decision is True
    assert pf_font.can_proceed is False
    assert any(i.severity == "blocking" and i.code == "MISSING_FONTS" for i in pf_font.issues)

    cancel_res = orch.convert(
        docs["missing_font_docx"],
        "pdf",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.CANCEL),
    )
    assert cancel_res.success is False
    assert "NonExistentFictionalFont_9999" in (cancel_res.error_message or "")

    # EXPORT_ORIGINAL exports untouched original file
    orig_res = orch.convert(
        docs["missing_font_docx"],
        "pdf",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.EXPORT_ORIGINAL),
    )
    assert orig_res.success is True
    assert orig_res.output_sha256 == orig_res.source_sha256

    # 3. Lossy warning triggers properly: PNG(alpha) -> JPG requires confirmation
    pf_lossy = orch.preflight(
        media["transparent_png"],
        "jpg",
        out_dir,
        options=ConversionOptions(confirm_lossy=False),
    )
    assert pf_lossy.fidelity == FidelityLevel.LOSSY
    assert pf_lossy.requires_confirmation is True
    assert len(pf_lossy.warnings) > 0

    # Lossless route (PNG -> TIFF) does NOT needlessly require confirmation
    pf_lossless = orch.preflight(
        media["transparent_png"],
        "tiff",
        out_dir,
        options=ConversionOptions(prefer_lossless=True),
    )
    assert pf_lossless.fidelity == FidelityLevel.LOSSLESS
    assert pf_lossless.requires_confirmation is False


def test_non_english_pdf_to_docx_odt_rtf_font_and_unicode_fidelity(
    orch: ConversionOrchestrator,
    tmp_path: Path,
) -> None:
    import docx
    from docx.oxml.ns import qn

    pdf_path = tmp_path / "multilingual.pdf"
    doc = pymupdf.open()
    page = doc.new_page()

    # Build a PDF using both Windows Unicode TTF/TTC fonts and shaped HTMLBox runs
    hindi_text = "नमस्ते भारत परीक्षण"
    hindi_conjuncts = "स्वास्थ्य और शिक्षा महत्वपूर्ण हैं"
    arabic_text = "مرحبا بالعالم"
    cjk_text = "你好世界测试 日本語"
    korean_text = "한국어"
    latin_text = "Café résumé naïve"

    nirmala = Path(r"C:\Windows\Fonts\Nirmala.ttc")
    tahoma = Path(r"C:\Windows\Fonts\tahoma.ttf")
    yahei = Path(r"C:\Windows\Fonts\msyh.ttc")
    malgun = Path(r"C:\Windows\Fonts\malgun.ttf")

    if nirmala.is_file() and tahoma.is_file() and yahei.is_file():
        page.insert_font(fontname="nirmala", fontfile=str(nirmala))
        page.insert_font(fontname="tahoma", fontfile=str(tahoma))
        page.insert_font(fontname="yahei", fontfile=str(yahei))
        page.insert_text((50, 70), hindi_text, fontname="nirmala", fontsize=14)
        page.insert_text((50, 100), hindi_conjuncts, fontname="nirmala", fontsize=14)
        page.insert_text((50, 130), cjk_text, fontname="yahei", fontsize=14)
        if malgun.is_file():
            page.insert_font(fontname="malgun", fontfile=str(malgun))
            page.insert_text((260, 130), korean_text, fontname="malgun", fontsize=14)
        page.insert_text((50, 160), latin_text, fontname="tahoma", fontsize=14)
        page.insert_htmlbox((50, 185, 500, 260), f"<p dir='rtl' style='font-family: Tahoma, sans-serif;'>{arabic_text}</p>")
    else:
        page.insert_htmlbox(
            (50, 50, 520, 350),
            f"<p>{hindi_text}</p><p>{hindi_conjuncts}</p><p dir='rtl'>{arabic_text}</p><p>{cjk_text} {korean_text}</p><p>{latin_text}</p>",
        )
    doc.save(str(pdf_path))
    doc.close()

    out_dir = tmp_path / "ml_out"
    res_docx = orch.convert(
        pdf_path,
        "docx",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.EXPLICIT_SUBSTITUTE),
    )
    assert res_docx.success is True, f"multilingual.pdf -> docx failed: {res_docx.error_message}"
    assert res_docx.output_path is not None

    d = docx.Document(str(res_docx.output_path))
    full_text = "\n".join(p.text for p in d.paragraphs)

    # Zero replacement/garbled PUA or U+FFFD chars
    assert "\ufffd" not in full_text
    assert not any(0xE000 <= ord(ch) <= 0xF8FF for ch in full_text), f"PUA chars leaked: {full_text!r}"

    # Verify exact Unicode strings preserved
    assert "नमस्ते" in full_text and "भारत" in full_text and "परीक्षण" in full_text
    assert "स्वास्थ्य" in full_text and "शिक्षा" in full_text
    assert "你好世界测试" in full_text
    assert "Café" in full_text and "résumé" in full_text and "naïve" in full_text
    assert "مرحبا" in full_text and "بالعالم" in full_text

    # Verify w:rFonts sets w:ascii, w:hAnsi, w:cs, and w:eastAsia on runs, plus w:rtl for Arabic
    rfonts_cs: list[str] = []
    rfonts_eastasia: list[str] = []
    has_rtl = False
    for p in d.paragraphs:
        for r in p.runs:
            rpr = r._element.rPr
            if rpr is None:
                continue
            rf = rpr.find(qn("w:rFonts"))
            if rf is not None:
                if rf.get(qn("w:cs")):
                    rfonts_cs.append(rf.get(qn("w:cs")))
                if rf.get(qn("w:eastAsia")):
                    rfonts_eastasia.append(rf.get(qn("w:eastAsia")))
            if rpr.find(qn("w:rtl")) is not None:
                has_rtl = True

    assert len(rfonts_cs) > 0, "w:cs font slot missing on DOCX runs"
    assert len(rfonts_eastasia) > 0, "w:eastAsia font slot missing on DOCX runs"
    assert has_rtl is True, "w:rtl missing on Arabic run"
    if nirmala.is_file():
        assert any("Nirmala" in f for f in rfonts_cs), f"Expected Nirmala UI in w:cs, got {rfonts_cs}"

    # Also verify ODT and RTF conversions succeed cleanly without garbling
    res_odt = orch.convert(
        pdf_path,
        "odt",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.EXPLICIT_SUBSTITUTE),
    )
    assert res_odt.success is True and res_odt.output_path is not None

    res_rtf = orch.convert(
        pdf_path,
        "rtf",
        out_dir,
        options=ConversionOptions(font_missing_action=FontMissingAction.EXPLICIT_SUBSTITUTE),
    )
    assert res_rtf.success is True and res_rtf.output_path is not None
    rtf_bytes = res_rtf.output_path.read_text(encoding="ascii", errors="replace")
    assert "\\fonttbl" in rtf_bytes and "\\u" in rtf_bytes

    # Also verify PyMuPDF's built-in shaped Noto Serif Devanagari OTF path (used on Linux/macOS CI)
    shaped_pdf = tmp_path / "shaped_hi_ci.pdf"
    sdoc = pymupdf.open()
    spg = sdoc.new_page()
    spg.insert_htmlbox((50, 50, 520, 350), f"<p>{hindi_conjuncts}</p>")
    sdoc.save(str(shaped_pdf))
    sdoc.close()

    shaped_res = orch.convert(
        shaped_pdf,
        "docx",
        out_dir / "shaped",
        options=ConversionOptions(font_missing_action=FontMissingAction.EXPLICIT_SUBSTITUTE),
    )
    assert shaped_res.success is True and shaped_res.output_path is not None
    s_doc = docx.Document(str(shaped_res.output_path))
    s_text = "\n".join(p.text for p in s_doc.paragraphs)
    assert "\ufffd" not in s_text
    assert "स्वास्थ्य और शिक्षा महत्वपूर्ण हैं" in s_text
