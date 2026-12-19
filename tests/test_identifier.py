"""Tests for FileIdentifier: magic bytes, MIME, containers, mismatch, corruption, metadata."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.identifier import FileIdentifier
from core.models import FormatCategory


def test_magic_bytes_and_mime_for_core_formats(
    identifier: FileIdentifier,
    fixtures_manifest: dict[str, dict[str, Path]],
) -> None:
    docs = fixtures_manifest["docs"]
    media = fixtures_manifest["media"]
    fonts = fixtures_manifest["fonts"]
    archives = fixtures_manifest["archives"]
    data_3d = fixtures_manifest["data_3d"]

    cases: list[tuple[Path, str, FormatCategory, str]] = [
        (docs["pdf"], "pdf", FormatCategory.DOCUMENT, "application/pdf"),
        (docs["docx"], "docx", FormatCategory.DOCUMENT, "wordprocessingml"),
        (docs["xlsx"], "xlsx", FormatCategory.SPREADSHEET, "spreadsheetml"),
        (docs["pptx"], "pptx", FormatCategory.PRESENTATION, "presentationml"),
        (docs["odt"], "odt", FormatCategory.DOCUMENT, "opendocument.text"),
        (docs["epub"], "epub", FormatCategory.EBOOK, "epub"),
        (media["transparent_png"], "png", FormatCategory.IMAGE, "image/png"),
        (media["photo_exif_jpg"], "jpg", FormatCategory.IMAGE, "image/jpeg"),
        (media["animated_gif"], "gif", FormatCategory.IMAGE, "image/gif"),
        (media["animated_webp"], "webp", FormatCategory.IMAGE, "image/webp"),
        (media["multipage_tiff"], "tiff", FormatCategory.IMAGE, "image/tiff"),
        (media["svg"], "svg", FormatCategory.VECTOR, "image/svg+xml"),
        (fonts["ttf"], "ttf", FormatCategory.FONT, "font/ttf"),
        (fonts["woff2"], "woff2", FormatCategory.FONT, "font/woff2"),
        (fonts["otf"], "otf", FormatCategory.FONT, "font/otf"),
        (archives["nested_zip"], "zip", FormatCategory.ARCHIVE, "application/zip"),
        (archives["tar_gz"], "tgz", FormatCategory.ARCHIVE, "gzip"),
        (data_3d["glb"], "glb", FormatCategory.CAD_3D, "gltf"),
        (data_3d["parquet"], "parquet", FormatCategory.DATA, "parquet"),
        (data_3d["sqlite"], "sqlite", FormatCategory.DATABASE, "sqlite"),
        (data_3d["geojson"], "geojson", FormatCategory.GIS, "geo+json"),
    ]
    if "wav" in media:
        cases.append((media["wav"], "wav", FormatCategory.AUDIO, "audio/"))
    if "flac" in media:
        cases.append((media["flac"], "flac", FormatCategory.AUDIO, "audio/"))
    if "mkv" in media:
        cases.append((media["mkv"], "mkv", FormatCategory.VIDEO, "matroska"))
    if "mp4" in media:
        cases.append((media["mp4"], "mp4", FormatCategory.VIDEO, "video/mp4"))
    if "7z" in archives:
        cases.append((archives["7z"], "7z", FormatCategory.ARCHIVE, "7z"))

    for path, expected_ext, expected_cat, mime_substr in cases:
        insp = identifier.inspect(path)
        assert insp.detected_extension == expected_ext, f"{path.name}: got {insp.detected_extension}"
        assert insp.category == expected_cat, f"{path.name}: got {insp.category}"
        assert mime_substr in insp.mime_type.lower(), f"{path.name}: mime={insp.mime_type}"
        assert insp.confidence >= 0.85
        assert not insp.extension_mismatch, f"Unexpected mismatch for {path.name}: {insp.mismatch_details}"
        assert not insp.is_corrupted, f"Unexpected corruption for {path.name}: {insp.corruption_details}"
        assert len(insp.sha256) == 64


def test_extension_mismatch_detection(
    identifier: FileIdentifier,
    fixtures_manifest: dict[str, dict[str, Path]],
) -> None:
    mal = fixtures_manifest["malformed"]

    png_as_jpg = identifier.inspect(mal["png_as_jpg"])
    assert png_as_jpg.declared_extension == "jpg"
    assert png_as_jpg.detected_extension == "png"
    assert png_as_jpg.extension_mismatch is True
    assert "png" in png_as_jpg.mismatch_details.lower()

    pdf_as_txt = identifier.inspect(mal["pdf_as_txt"])
    assert pdf_as_txt.declared_extension == "txt"
    assert pdf_as_txt.detected_extension == "pdf"
    assert pdf_as_txt.extension_mismatch is True

    jpg_as_png = identifier.inspect(mal["jpg_as_png"])
    assert jpg_as_png.declared_extension == "png"
    assert jpg_as_png.detected_extension == "jpg"
    assert jpg_as_png.extension_mismatch is True


def test_corrupted_empty_and_missing_files(
    identifier: FileIdentifier,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    mal = fixtures_manifest["malformed"]

    missing = identifier.inspect(tmp_path / "does_not_exist.pdf")
    assert missing.is_corrupted is True

    empty = identifier.inspect(mal["empty_bin"])
    assert empty.is_corrupted is True
    assert empty.file_size_bytes == 0

    corrupt_zip = identifier.inspect(mal["corrupted_zip"])
    assert corrupt_zip.is_corrupted is True

    corrupt_pdf = identifier.inspect(mal["corrupted_pdf"])
    assert corrupt_pdf.is_corrupted is True or len(corrupt_pdf.warnings) > 0

    corrupt_png = identifier.inspect(mal["corrupted_png"])
    assert corrupt_png.is_corrupted is True or len(corrupt_png.warnings) > 0

    garbage = identifier.inspect(mal["random_dat"])
    assert garbage.confidence < 0.5


def test_deep_inspection_metadata_images_docs_and_security(
    identifier: FileIdentifier,
    fixtures_manifest: dict[str, dict[str, Path]],
) -> None:
    media = fixtures_manifest["media"]
    docs = fixtures_manifest["docs"]
    mal = fixtures_manifest["malformed"]

    png = identifier.inspect(media["transparent_png"])
    assert png.dimensions == (64, 48)
    assert png.has_alpha is True
    assert png.has_icc_profile is True
    assert png.has_exif is True

    gif = identifier.inspect(media["animated_gif"])
    assert gif.is_animated is True
    assert gif.frame_count == 4

    webp = identifier.inspect(media["animated_webp"])
    assert webp.is_animated is True
    assert webp.frame_count == 4

    tiff = identifier.inspect(media["multipage_tiff"])
    assert tiff.frame_count == 3

    pdf = identifier.inspect(docs["pdf"])
    assert pdf.page_count == 3
    assert pdf.metadata.get("title") == "Universal Converter Test Document"
    assert len(pdf.fonts) >= 1

    missing_font_docx = identifier.inspect(docs["missing_font_docx"])
    assert "NonExistentFictionalFont_9999" in missing_font_docx.missing_fonts

    svg_danger = identifier.inspect(mal["dangerous_svg"])
    assert svg_danger.has_dangerous_content is True

    pkl_danger = identifier.inspect(mal["sample_pkl"])
    assert pkl_danger.has_dangerous_content is True
