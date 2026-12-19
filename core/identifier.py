"""Deep file format identification via magic bytes, container inspection, and metadata probing."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import struct
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import chardet

from core.models import (
    DangerousContentFlag,
    FileInspection,
    FontInfo,
    FormatCategory,
)

if TYPE_CHECKING:
    from core.registry import AdapterRegistry


_ALIAS_MAP: dict[str, str] = {
    "jpeg": "jpg",
    "jpe": "jpg",
    "jfif": "jpg",
    "tif": "tiff",
    "htm": "html",
    "yml": "yaml",
    "markdown": "md",
    "wave": "wav",
    "aif": "aiff",
    "aifc": "aiff",
    "qt": "mov",
    "mpg": "mpeg",
    "sqlite3": "sqlite",
    "db3": "sqlite",
    "ndjson": "jsonl",
    "h5": "hdf5",
    "hdf": "hdf5",
    "nc": "netcdf",
    "latex": "tex",
    "oga": "ogg",
    "ssa": "ass",
    "tar.gz": "tgz",
    "tar.bz2": "tbz2",
    "tar.xz": "txz",
    "tar.zst": "tzst",
}

_FORMAT_METADATA: dict[str, tuple[str, FormatCategory, str]] = {
    "pdf": ("Portable Document Format", FormatCategory.DOCUMENT, "application/pdf"),
    "xps": ("XML Paper Specification", FormatCategory.DOCUMENT, "application/vnd.ms-xpsdocument"),
    "oxps": ("OpenXPS Document", FormatCategory.DOCUMENT, "application/oxps"),
    "ps": ("PostScript", FormatCategory.VECTOR, "application/postscript"),
    "eps": ("Encapsulated PostScript", FormatCategory.VECTOR, "application/postscript"),
    "doc": ("Microsoft Word 97-2003", FormatCategory.DOCUMENT, "application/msword"),
    "docx": ("Microsoft Word (OOXML)", FormatCategory.DOCUMENT, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "docm": ("Microsoft Word Macro-Enabled", FormatCategory.DOCUMENT, "application/vnd.ms-word.document.macroEnabled.12"),
    "odt": ("OpenDocument Text", FormatCategory.DOCUMENT, "application/vnd.oasis.opendocument.text"),
    "rtf": ("Rich Text Format", FormatCategory.DOCUMENT, "application/rtf"),
    "txt": ("Plain Text", FormatCategory.DOCUMENT, "text/plain"),
    "md": ("Markdown", FormatCategory.DOCUMENT, "text/markdown"),
    "html": ("HTML Document", FormatCategory.DOCUMENT, "text/html"),
    "xhtml": ("XHTML Document", FormatCategory.DOCUMENT, "application/xhtml+xml"),
    "xml": ("XML Document", FormatCategory.DATA, "application/xml"),
    "tex": ("LaTeX Source", FormatCategory.DOCUMENT, "application/x-tex"),
    "rst": ("reStructuredText", FormatCategory.DOCUMENT, "text/x-rst"),
    "xls": ("Microsoft Excel 97-2003", FormatCategory.SPREADSHEET, "application/vnd.ms-excel"),
    "xlsx": ("Microsoft Excel (OOXML)", FormatCategory.SPREADSHEET, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "xlsm": ("Microsoft Excel Macro-Enabled", FormatCategory.SPREADSHEET, "application/vnd.ms-excel.sheet.macroEnabled.12"),
    "ods": ("OpenDocument Spreadsheet", FormatCategory.SPREADSHEET, "application/vnd.oasis.opendocument.spreadsheet"),
    "csv": ("Comma-Separated Values", FormatCategory.SPREADSHEET, "text/csv"),
    "tsv": ("Tab-Separated Values", FormatCategory.SPREADSHEET, "text/tab-separated-values"),
    "ppt": ("Microsoft PowerPoint 97-2003", FormatCategory.PRESENTATION, "application/vnd.ms-powerpoint"),
    "pptx": ("Microsoft PowerPoint (OOXML)", FormatCategory.PRESENTATION, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "pptm": ("Microsoft PowerPoint Macro-Enabled", FormatCategory.PRESENTATION, "application/vnd.ms-powerpoint.presentation.macroEnabled.12"),
    "odp": ("OpenDocument Presentation", FormatCategory.PRESENTATION, "application/vnd.oasis.opendocument.presentation"),
    "epub": ("EPUB Ebook", FormatCategory.EBOOK, "application/epub+zip"),
    "fb2": ("FictionBook 2.0", FormatCategory.EBOOK, "application/x-fictionbook+xml"),
    "cbz": ("Comic Book ZIP Archive", FormatCategory.EBOOK, "application/vnd.comicbook+zip"),
    "png": ("Portable Network Graphics", FormatCategory.IMAGE, "image/png"),
    "apng": ("Animated PNG", FormatCategory.IMAGE, "image/apng"),
    "jpg": ("JPEG Image", FormatCategory.IMAGE, "image/jpeg"),
    "gif": ("Graphics Interchange Format", FormatCategory.IMAGE, "image/gif"),
    "bmp": ("Bitmap Image", FormatCategory.IMAGE, "image/bmp"),
    "tiff": ("Tagged Image File Format", FormatCategory.IMAGE, "image/tiff"),
    "webp": ("WebP Image", FormatCategory.IMAGE, "image/webp"),
    "avif": ("AVIF Image", FormatCategory.IMAGE, "image/avif"),
    "heic": ("HEIC Image", FormatCategory.IMAGE, "image/heic"),
    "heif": ("HEIF Image", FormatCategory.IMAGE, "image/heif"),
    "psd": ("Adobe Photoshop Document", FormatCategory.IMAGE, "image/vnd.adobe.photoshop"),
    "ora": ("OpenRaster Image", FormatCategory.IMAGE, "image/openraster"),
    "ico": ("Windows Icon", FormatCategory.IMAGE, "image/x-icon"),
    "cur": ("Windows Cursor", FormatCategory.IMAGE, "image/x-icon"),
    "icns": ("Apple Icon Image", FormatCategory.IMAGE, "image/icns"),
    "tga": ("Truevision TGA", FormatCategory.IMAGE, "image/x-tga"),
    "exr": ("OpenEXR Image", FormatCategory.IMAGE, "image/aces"),
    "hdr": ("Radiance HDR", FormatCategory.IMAGE, "image/vnd.radiance"),
    "dds": ("DirectDraw Surface", FormatCategory.IMAGE, "image/vnd-ms.dds"),
    "qoi": ("Quite OK Image", FormatCategory.IMAGE, "image/qoi"),
    "jp2": ("JPEG 2000", FormatCategory.IMAGE, "image/jp2"),
    "svg": ("Scalable Vector Graphics", FormatCategory.VECTOR, "image/svg+xml"),
    "svgz": ("Compressed SVG", FormatCategory.VECTOR, "image/svg+xml"),
    "dxf": ("AutoCAD DXF", FormatCategory.CAD_3D, "image/vnd.dxf"),
    "wav": ("Waveform Audio", FormatCategory.AUDIO, "audio/wav"),
    "aiff": ("Audio Interchange File Format", FormatCategory.AUDIO, "audio/aiff"),
    "flac": ("Free Lossless Audio Codec", FormatCategory.AUDIO, "audio/flac"),
    "mp3": ("MP3 Audio", FormatCategory.AUDIO, "audio/mpeg"),
    "m4a": ("MPEG-4 Audio", FormatCategory.AUDIO, "audio/mp4"),
    "ogg": ("Ogg Vorbis Audio", FormatCategory.AUDIO, "audio/ogg"),
    "opus": ("Opus Audio", FormatCategory.AUDIO, "audio/opus"),
    "wma": ("Windows Media Audio", FormatCategory.AUDIO, "audio/x-ms-wma"),
    "wv": ("WavPack Audio", FormatCategory.AUDIO, "audio/x-wavpack"),
    "ape": ("Monkey's Audio", FormatCategory.AUDIO, "audio/x-ape"),
    "mid": ("MIDI Sequence", FormatCategory.AUDIO, "audio/midi"),
    "mp4": ("MPEG-4 Video", FormatCategory.VIDEO, "video/mp4"),
    "m4v": ("MPEG-4 Video", FormatCategory.VIDEO, "video/x-m4v"),
    "mkv": ("Matroska Video", FormatCategory.VIDEO, "video/x-matroska"),
    "mka": ("Matroska Audio", FormatCategory.AUDIO, "audio/x-matroska"),
    "webm": ("WebM Video", FormatCategory.VIDEO, "video/webm"),
    "mov": ("QuickTime Movie", FormatCategory.VIDEO, "video/quicktime"),
    "avi": ("Audio Video Interleave", FormatCategory.VIDEO, "video/x-msvideo"),
    "wmv": ("Windows Media Video", FormatCategory.VIDEO, "video/x-ms-wmv"),
    "flv": ("Flash Video", FormatCategory.VIDEO, "video/x-flv"),
    "mpeg": ("MPEG Program Stream", FormatCategory.VIDEO, "video/mpeg"),
    "ts": ("MPEG Transport Stream", FormatCategory.VIDEO, "video/mp2t"),
    "3gp": ("3GPP Multimedia", FormatCategory.VIDEO, "video/3gpp"),
    "ogv": ("Ogg Video", FormatCategory.VIDEO, "video/ogg"),
    "srt": ("SubRip Subtitles", FormatCategory.SUBTITLE, "application/x-subrip"),
    "vtt": ("WebVTT Subtitles", FormatCategory.SUBTITLE, "text/vtt"),
    "ass": ("Advanced SubStation Alpha", FormatCategory.SUBTITLE, "text/x-ass"),
    "lrc": ("Lyric Subtitle", FormatCategory.SUBTITLE, "text/plain"),
    "ttml": ("Timed Text Markup Language", FormatCategory.SUBTITLE, "application/ttml+xml"),
    "zip": ("ZIP Archive", FormatCategory.ARCHIVE, "application/zip"),
    "7z": ("7-Zip Archive", FormatCategory.ARCHIVE, "application/x-7z-compressed"),
    "rar": ("RAR Archive", FormatCategory.ARCHIVE, "application/vnd.rar"),
    "tar": ("TAR Archive", FormatCategory.ARCHIVE, "application/x-tar"),
    "gz": ("GZIP Compressed", FormatCategory.ARCHIVE, "application/gzip"),
    "tgz": ("GZIP TAR Archive", FormatCategory.ARCHIVE, "application/gzip"),
    "bz2": ("BZIP2 Compressed", FormatCategory.ARCHIVE, "application/x-bzip2"),
    "xz": ("XZ Compressed", FormatCategory.ARCHIVE, "application/x-xz"),
    "zst": ("Zstandard Compressed", FormatCategory.ARCHIVE, "application/zstd"),
    "cab": ("Microsoft Cabinet", FormatCategory.ARCHIVE, "application/vnd.ms-cab-compressed"),
    "iso": ("ISO 9660 Disc Image", FormatCategory.ARCHIVE, "application/x-iso9660-image"),
    "jar": ("Java Archive", FormatCategory.ARCHIVE, "application/java-archive"),
    "apk": ("Android Package", FormatCategory.ARCHIVE, "application/vnd.android.package-archive"),
    "json": ("JSON Data", FormatCategory.DATA, "application/json"),
    "jsonl": ("JSON Lines", FormatCategory.DATA, "application/x-ndjson"),
    "yaml": ("YAML Data", FormatCategory.DATA, "application/yaml"),
    "toml": ("TOML Configuration", FormatCategory.DATA, "application/toml"),
    "ini": ("INI Configuration", FormatCategory.DATA, "text/plain"),
    "parquet": ("Apache Parquet", FormatCategory.DATA, "application/vnd.apache.parquet"),
    "feather": ("Apache Feather / Arrow IPC", FormatCategory.DATA, "application/vnd.apache.arrow.file"),
    "avro": ("Apache Avro", FormatCategory.DATA, "application/avro"),
    "hdf5": ("Hierarchical Data Format 5", FormatCategory.DATA, "application/x-hdf5"),
    "netcdf": ("NetCDF Scientific Data", FormatCategory.DATA, "application/x-netcdf"),
    "mat": ("MATLAB MAT-File", FormatCategory.DATA, "application/x-matlab-data"),
    "ipynb": ("Jupyter Notebook", FormatCategory.DATA, "application/x-ipynb+json"),
    "pickle": ("Python Pickle (Untrusted)", FormatCategory.DATA, "application/octet-stream"),
    "sqlite": ("SQLite 3 Database", FormatCategory.DATABASE, "application/vnd.sqlite3"),
    "sql": ("SQL Script", FormatCategory.DATABASE, "application/sql"),
    "vcf": ("vCard Contact", FormatCategory.DATABASE, "text/vcard"),
    "ics": ("iCalendar Event", FormatCategory.DATABASE, "text/calendar"),
    "eml": ("Email Message (RFC 5322)", FormatCategory.DATABASE, "message/rfc822"),
    "mbox": ("Unix Mailbox", FormatCategory.DATABASE, "application/mbox"),
    "ttf": ("TrueType Font", FormatCategory.FONT, "font/ttf"),
    "otf": ("OpenType Font", FormatCategory.FONT, "font/otf"),
    "woff": ("Web Open Font Format", FormatCategory.FONT, "font/woff"),
    "woff2": ("Web Open Font Format 2.0", FormatCategory.FONT, "font/woff2"),
    "stl": ("Stereolithography 3D Mesh", FormatCategory.CAD_3D, "model/stl"),
    "obj": ("Wavefront OBJ Mesh", FormatCategory.CAD_3D, "model/obj"),
    "ply": ("Polygon File Format", FormatCategory.CAD_3D, "application/octet-stream"),
    "glb": ("Binary glTF 2.0", FormatCategory.CAD_3D, "model/gltf-binary"),
    "gltf": ("glTF 2.0 JSON", FormatCategory.CAD_3D, "model/gltf+json"),
    "3mf": ("3D Manufacturing Format", FormatCategory.CAD_3D, "model/3mf"),
    "off": ("Object File Format", FormatCategory.CAD_3D, "text/plain"),
    "geojson": ("GeoJSON", FormatCategory.GIS, "application/geo+json"),
    "kml": ("Keyhole Markup Language", FormatCategory.GIS, "application/vnd.google-earth.kml+xml"),
    "kmz": ("Compressed KML", FormatCategory.GIS, "application/vnd.google-earth.kmz"),
    "gpx": ("GPS Exchange Format", FormatCategory.GIS, "application/gpx+xml"),
}

_TEXT_EXTENSIONS = {
    "txt", "md", "html", "xhtml", "xml", "svg", "csv", "tsv", "json", "jsonl",
    "yaml", "toml", "ini", "cfg", "conf", "properties", "sql", "srt", "vtt",
    "ass", "lrc", "sbv", "ttml", "tex", "rst", "adoc", "rtf", "obj", "off",
    "dxf", "ply", "stl", "gltf", "geojson", "kml", "gpx", "vcf", "ics", "eml",
    "mbox", "fb2", "ipynb", "ps", "eps",
}


def compute_sha256(path: Path, max_bytes: int | None = None) -> str:
    """Compute SHA-256 hex digest without modifying file."""
    h = hashlib.sha256()
    read_total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
            read_total += len(chunk)
            if max_bytes is not None and read_total >= max_bytes:
                break
    return h.hexdigest()


class FileIdentifier:
    """Deep file format detector using magic bytes, container inspection, and adapter hooks."""

    def __init__(self, registry: AdapterRegistry | None = None) -> None:
        self._registry = registry

    def _canonical_ext(self, ext: str) -> str:
        clean = ext.lower().lstrip(".")
        if self._registry is not None:
            resolved = self._registry.resolve_extension(clean)
            if resolved != clean:
                return resolved
        return _ALIAS_MAP.get(clean, clean)

    def inspect(self, path: Path, compute_hash: bool = True) -> FileInspection:
        """Inspect `path` thoroughly without altering it."""
        path = Path(path)
        name_lower = path.name.lower()
        compound_tar = {
            ".tar.gz": "tgz",
            ".tar.bz2": "tbz2",
            ".tar.xz": "txz",
            ".tar.zst": "tzst",
        }
        declared_raw = path.suffix.lower().lstrip(".")
        for suffix, canon in compound_tar.items():
            if name_lower.endswith(suffix):
                declared_raw = suffix.lstrip(".")
                break
        declared_canon = self._canonical_ext(declared_raw) if declared_raw else ""

        if not path.exists() or not path.is_file():
            return FileInspection(
                path=path,
                filename=path.name,
                declared_extension=declared_raw,
                detected_extension="",
                detected_format_name="Missing File",
                is_corrupted=True,
                corruption_details="File does not exist or is not a regular file.",
            )

        size = path.stat().st_size
        sha256 = compute_sha256(path) if compute_hash else ""

        if size == 0:
            return FileInspection(
                path=path,
                filename=path.name,
                declared_extension=declared_raw,
                detected_extension=declared_canon,
                detected_format_name="Empty File (0 bytes)",
                file_size_bytes=0,
                sha256=sha256,
                is_corrupted=True,
                corruption_details="File is 0 bytes.",
                confidence=0.0,
            )

        with path.open("rb") as fh:
            header = fh.read(16384)

        detected_ext, confidence, magic_details = self._detect_from_bytes(path, header, size, declared_canon)
        detected_canon = self._canonical_ext(detected_ext) if detected_ext else declared_canon

        spec = self._registry.get_format(detected_canon) if self._registry else None
        if spec is not None:
            fmt_name = spec.name
            category = spec.category
            mime_type = spec.mime_types[0] if spec.mime_types else "application/octet-stream"
        elif detected_canon in _FORMAT_METADATA:
            fmt_name, category, mime_type = _FORMAT_METADATA[detected_canon]
        else:
            fmt_name = detected_canon.upper() if detected_canon else "Unknown"
            category = FormatCategory.OTHER
            mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

        mismatch = bool(
            declared_canon
            and detected_canon
            and declared_canon != detected_canon
            and confidence >= 0.75
            and not self._is_benign_subformat(declared_canon, detected_canon)
        )
        mismatch_details = (
            f"Declared extension '.{declared_raw}' differs from detected signature '.{detected_canon}'."
            if mismatch
            else ""
        )

        inspection = FileInspection(
            path=path,
            filename=path.name,
            declared_extension=declared_raw,
            detected_extension=detected_canon,
            detected_format_name=fmt_name,
            category=category,
            mime_type=mime_type,
            confidence=confidence,
            extension_mismatch=mismatch,
            mismatch_details=mismatch_details,
            file_size_bytes=size,
            sha256=sha256,
            technical_details=magic_details,
        )

        # Deep domain probes (non-destructive)
        self._probe_security_flags(path, detected_canon, inspection)
        self._probe_domain_details(path, detected_canon, inspection)

        # Allow registered adapter to enrich inspection
        if self._registry is not None:
            for adapter in self._registry.list_adapters():
                try:
                    enriched = adapter.inspect(path, inspection)
                    if enriched is not None:
                        inspection = enriched
                except Exception:
                    pass

        return inspection

    @staticmethod
    def _is_benign_subformat(declared: str, detected: str) -> bool:
        benign_pairs = {
            ("apng", "png"),
            ("png", "apng"),
            ("geojson", "json"),
            ("ipynb", "json"),
            ("gltf", "json"),
            ("cbz", "zip"),
            ("apk", "zip"),
            ("jar", "zip"),
            ("war", "zip"),
            ("ear", "zip"),
            ("3mf", "zip"),
            ("kmz", "zip"),
            ("ora", "zip"),
            ("svgz", "gz"),
            ("gz", "tgz"),
            ("tgz", "gz"),
            ("bz2", "tbz2"),
            ("tbz2", "bz2"),
            ("xz", "txz"),
            ("txz", "xz"),
            ("zst", "tzst"),
            ("tzst", "zst"),
            ("m4v", "mp4"),
            ("m4a", "mp4"),
            ("mka", "mkv"),
            ("xhtml", "html"),
            ("xhtml", "xml"),
            ("svg", "xml"),
            ("fb2", "xml"),
            ("kml", "xml"),
            ("gpx", "xml"),
            ("ttml", "xml"),
            ("csv", "txt"),
            ("tsv", "txt"),
            ("md", "txt"),
            ("ini", "txt"),
            ("sql", "txt"),
            ("srt", "txt"),
            ("vtt", "txt"),
            ("ass", "txt"),
            ("lrc", "txt"),
            ("yaml", "txt"),
            ("toml", "txt"),
            ("rst", "txt"),
            ("tex", "txt"),
            ("vcf", "txt"),
            ("ics", "txt"),
            ("eml", "txt"),
            ("mbox", "txt"),
            ("obj", "txt"),
            ("off", "txt"),
            ("dxf", "txt"),
            ("stl", "txt"),
            ("ply", "txt"),
        }
        return (declared, detected) in benign_pairs

    def _detect_from_bytes(
        self,
        path: Path,
        header: bytes,
        size: int,
        declared: str,
    ) -> tuple[str, float, dict[str, Any]]:
        details: dict[str, Any] = {}

        # 1. Exact binary magic prefixes
        if header.startswith(b"%PDF-"):
            details["magic"] = header[:12].decode("ascii", errors="ignore").strip()
            return "pdf", 0.99, details
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            if b"acTL" in header[:2048]:
                return "apng", 0.98, {"animated_png": True}
            return "png", 0.99, details
        if header.startswith(b"\xff\xd8\xff"):
            return "jpg", 0.99, details
        if header.startswith((b"GIF87a", b"GIF89a")):
            return "gif", 0.99, details
        if header.startswith(b"BM") and size >= 14:
            return "bmp", 0.95, details
        if header.startswith((b"II*\x00", b"MM\x00*")):
            return "tiff", 0.98, details
        if header.startswith(b"8BPS"):
            return "psd", 0.98, details
        if header.startswith(b"\x00\x00\x01\x00"):
            return "ico", 0.92, details
        if header.startswith(b"\x00\x00\x02\x00"):
            return "cur", 0.92, details
        if header.startswith(b"icns"):
            return "icns", 0.98, details
        if header.startswith(b"DDS "):
            return "dds", 0.98, details
        if header.startswith(b"qoif"):
            return "qoi", 0.99, details
        if header.startswith(b"v/1\x01"):
            return "exr", 0.98, details
        if header.startswith((b"#?RADIANCE", b"#?RGBE")):
            return "hdr", 0.98, details
        if header.startswith(b"\xabKTX 11"):
            return "ktx", 0.98, details
        if header.startswith(b"\xabKTX 20"):
            return "ktx2", 0.98, details
        if header.startswith(b"fLaC"):
            return "flac", 0.99, details
        if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
            return "mp3", 0.92, details
        if header.startswith(b"OggS"):
            if b"OpusHead" in header[:256]:
                return "opus", 0.98, details
            if b"\x80theora" in header[:256]:
                return "ogv", 0.96, details
            if b"Speex   " in header[:256]:
                return "spx", 0.96, details
            return "ogg", 0.96, details
        if header.startswith(b"wvpk"):
            return "wv", 0.98, details
        if header.startswith(b"MAC "):
            return "ape", 0.98, details
        if header.startswith(b"TTA1"):
            return "tta", 0.98, details
        if header.startswith(b"DSD "):
            return "dsf", 0.98, details
        if header.startswith(b"MThd"):
            return "mid", 0.98, details
        if header.startswith(b"caff"):
            return "caf", 0.98, details
        if header.startswith(b".snd"):
            return "au", 0.95, details
        if header.startswith(b"FLV\x01"):
            return "flv", 0.98, details
        if header.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
            return ("wma" if declared == "wma" else "wmv"), 0.93, details
        if header.startswith(b"\x00\x00\x01\xba"):
            return "mpeg", 0.93, details
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            if b"webm" in header[:128].lower():
                return "webm", 0.98, details
            return ("mka" if declared == "mka" else "mkv"), 0.96, details
        if header.startswith(b"7z\xbc\xaf\x27\x1c"):
            return "7z", 0.99, details
        if header.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
            return "rar", 0.99, details
        if header.startswith(b"\x1f\x8b"):
            if declared in {"tgz", "svgz"}:
                return declared, 0.95, details
            if path.name.lower().endswith(".tar.gz"):
                return "tgz", 0.96, details
            return "gz", 0.97, details
        if header.startswith(b"BZh"):
            if declared == "tbz2" or path.name.lower().endswith(".tar.bz2"):
                return "tbz2", 0.96, details
            return "bz2", 0.97, details
        if header.startswith(b"\xfd7zXZ\x00"):
            if declared == "txz" or path.name.lower().endswith(".tar.xz"):
                return "txz", 0.96, details
            return "xz", 0.98, details
        if header.startswith(b"\x28\xb5\x2f\xfd"):
            if declared == "tzst" or path.name.lower().endswith(".tar.zst"):
                return "tzst", 0.96, details
            return "zst", 0.98, details
        if header.startswith(b"MSCF"):
            return "cab", 0.98, details
        if header.startswith(b"MSWIM"):
            return "wim", 0.98, details
        if header.startswith(b"!<arch>\n"):
            return ("deb" if declared == "deb" else "ar"), 0.95, details
        if header.startswith(b"SQLite format 3\x00"):
            return "sqlite", 0.99, details
        if header.startswith(b"PAR1"):
            return "parquet", 0.99, details
        if header.startswith(b"ARROW1"):
            return "feather", 0.98, details
        if header.startswith(b"Obj\x01"):
            return "avro", 0.98, details
        if header.startswith(b"\x89HDF\r\n\x1a\n"):
            return "hdf5", 0.99, details
        if header.startswith((b"CDF\x01", b"CDF\x02")):
            return "netcdf", 0.98, details
        if header.startswith(b"MATLAB "):
            return "mat", 0.97, details
        if header.startswith(b"glTF"):
            return "glb", 0.99, details
        if header.startswith(b"wOFF"):
            return "woff", 0.99, details
        if header.startswith(b"wOF2"):
            return "woff2", 0.99, details
        if header.startswith(b"OTTO"):
            return "otf", 0.98, details
        if header.startswith((b"\x00\x01\x00\x00", b"true")):
            if declared in {"ttf", "ttc"} or size > 512:
                if header[4:8] and all(c in b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789/ " for c in header[4:8]):
                    pass
                if declared == "ttf" or b"head" in header[:256] or b"glyf" in header[:256]:
                    return "ttf", 0.96, details
        if header.startswith((b"\x80\x02", b"\x80\x03", b"\x80\x04", b"\x80\x05")):
            return "pickle", 0.93, {"pickle_protocol": header[1]}

        # 2. RIFF / FORM containers
        if len(header) >= 12 and header[:4] == b"RIFF":
            fourcc = header[8:12]
            if fourcc == b"WAVE":
                return "wav", 0.99, details
            if fourcc == b"AVI ":
                return "avi", 0.99, details
            if fourcc == b"WEBP":
                return "webp", 0.99, details
        if len(header) >= 12 and header[:4] == b"FORM":
            fourcc = header[8:12]
            if fourcc in (b"AIFF", b"AIFC"):
                return "aiff", 0.99, details

        # 3. ISO BMFF (ftyp)
        if len(header) >= 12 and header[4:8] == b"ftyp":
            brand = header[8:12].decode("ascii", errors="ignore").lower()
            details["ftyp_brand"] = brand
            if brand in ("avif", "avis"):
                return "avif", 0.98, details
            if brand in ("heic", "heix", "hevc", "hevx", "mif1", "msf1"):
                return "heic", 0.97, details
            if brand == "qt  ":
                return "mov", 0.98, details
            if brand in ("m4a ", "m4b ", "m4p "):
                return "m4a", 0.97, details
            if brand == "m4v ":
                return "m4v", 0.97, details
            if brand.startswith("3gp"):
                return "3gp", 0.97, details
            if brand.startswith("3g2"):
                return "3g2", 0.97, details
            return ("m4a" if declared == "m4a" else ("mov" if declared == "mov" else "mp4")), 0.95, details

        # 4. JPEG 2000 box
        if header.startswith(b"\x00\x00\x00\x0cjP  "):
            return "jp2", 0.98, details

        # 5. ZIP-based container inspection (OOXML, ODF, EPUB, 3MF, ORA, APK, JAR, CBZ, KMZ)
        if header.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            zip_ext = self._inspect_zip_container(path, declared)
            return zip_ext, 0.98, details

        # 6. OLE2 Compound Binary (DOC, XLS, PPT)
        if header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            ole_ext = self._inspect_ole2_container(path, declared)
            return ole_ext, 0.93, details

        # 7. Offset-based signatures (TAR, ISO, MPEG-TS)
        if len(header) >= 263 and header[257:262] == b"ustar":
            return "tar", 0.98, details
        if len(header) >= 377 and header[0] == 0x47 and header[188] == 0x47 and header[376] == 0x47:
            return "ts", 0.95, details

        # 8. PostScript / EPS
        if header.startswith(b"%!PS-Adobe"):
            if b"EPSF" in header[:64]:
                return "eps", 0.97, details
            return "ps", 0.96, details

        # 9. Text & structured markup inspection
        text_ext, text_conf = self._detect_text_format(header, declared)
        if text_ext:
            return text_ext, text_conf, details

        # 10. Binary STL check (80-byte header + uint32 triangle count)
        if size >= 84:
            try:
                tri_count = struct.unpack("<I", header[80:84])[0]
                if 84 + tri_count * 50 == size:
                    return "stl", 0.94, {"binary_stl_triangles": tri_count}
            except struct.error:
                pass

        return declared, 0.4 if declared else 0.0, details

    @staticmethod
    def _inspect_zip_container(path: Path, declared: str) -> str:
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                if "mimetype" in names:
                    try:
                        mt = zf.read("mimetype").decode("utf-8", errors="ignore").strip()
                        if "epub" in mt:
                            return "epub"
                        if "opendocument.text" in mt:
                            return "odt"
                        if "opendocument.spreadsheet" in mt:
                            return "ods"
                        if "opendocument.presentation" in mt:
                            return "odp"
                        if "openraster" in mt:
                            return "ora"
                    except Exception:
                        pass
                if "[Content_Types].xml" in names:
                    if any(n.startswith("word/") for n in names):
                        return "docm" if declared == "docm" else "docx"
                    if any(n.startswith("xl/") for n in names):
                        return "xlsm" if declared == "xlsm" else "xlsx"
                    if any(n.startswith("ppt/") for n in names):
                        return "pptm" if declared == "pptm" else "pptx"
                    if any(n.startswith("3D/") for n in names):
                        return "3mf"
                    if "FixedDocumentSequence.fdseq" in names or any(n.startswith("Documents/") for n in names):
                        return "oxps" if declared == "oxps" else "xps"
                if "AndroidManifest.xml" in names:
                    return "apk"
                if "META-INF/MANIFEST.MF" in names:
                    if declared in {"war", "ear"}:
                        return declared
                    return "jar"
                if "doc.kml" in names or any(n.endswith(".kml") for n in names):
                    return "kmz"
                if declared == "cbz":
                    return "cbz"
        except Exception:
            pass
        return declared if declared in {"cbz", "apk", "jar", "war", "ear"} else "zip"

    @staticmethod
    def _inspect_ole2_container(path: Path, declared: str) -> str:
        try:
            with path.open("rb") as fh:
                chunk = fh.read(262144)
            if b"W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t" in chunk:
                return "doc"
            if b"W\x00o\x00r\x00k\x00b\x00o\x00o\x00k" in chunk or b"B\x00o\x00o\x00k" in chunk:
                return "xls"
            if b"P\x00o\x00w\x00e\x00r\x00P\x00o\x00i\x00n\x00t" in chunk:
                return "ppt"
        except Exception:
            pass
        return declared if declared in {"doc", "xls", "ppt", "msg"} else "doc"

    @staticmethod
    def _detect_text_format(header: bytes, declared: str) -> tuple[str, float]:
        # Reject clearly binary content
        sample = header[:4096]
        if b"\x00" in sample:
            # Might be UTF-16 text
            if not (header.startswith((b"\xff\xfe", b"\xfe\xff"))):
                return "", 0.0

        detected_enc = chardet.detect(sample).get("encoding") or "utf-8"
        try:
            text = sample.decode(detected_enc, errors="replace").lstrip("\ufeff \t\r\n")
        except Exception:
            text = sample.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")

        low = text.lower()
        if low.startswith("{\\rtf"):
            return "rtf", 0.98
        if low.startswith("ply\n") or low.startswith("ply\r\n"):
            return "ply", 0.96
        if low.startswith("off\n") or low.startswith("off\r\n"):
            return "off", 0.90
        if low.startswith("solid ") and ("facet normal" in low or declared == "stl"):
            return "stl", 0.93
        if low.startswith("webvtt"):
            return "vtt", 0.98
        if "[script info]" in low[:512]:
            return "ass", 0.95
        if low.startswith("begin:vcard"):
            return "vcf", 0.98
        if low.startswith("begin:vcalendar"):
            return "ics", 0.98
        if low.startswith("<!doctype html") or low.startswith("<html"):
            return ("xhtml" if declared == "xhtml" else "html"), 0.95
        if "<svg" in low[:512]:
            return "svg", 0.96
        if "<fictionbook" in low[:512]:
            return "fb2", 0.97
        if "<kml" in low[:512]:
            return "kml", 0.96
        if "<gpx" in low[:512]:
            return "gpx", 0.96
        if "<tt " in low[:512] or "<tt>" in low[:512]:
            return "ttml", 0.94
        if low.startswith("<?xml"):
            if declared in {"svg", "xhtml", "fb2", "kml", "gpx", "ttml"}:
                return declared, 0.95
            return "xml", 0.93
        if low.startswith("{") or low.startswith("["):
            try:
                parsed = json.loads(sample.decode("utf-8", errors="ignore"))
                if isinstance(parsed, dict):
                    if "nbformat" in parsed and "cells" in parsed:
                        return "ipynb", 0.97
                    if "asset" in parsed and ("scenes" in parsed or "nodes" in parsed or "meshes" in parsed):
                        return "gltf", 0.96
                    if parsed.get("type") in {"FeatureCollection", "Feature", "GeometryCollection"}:
                        return "geojson", 0.96
                return "json", 0.92
            except Exception:
                if declared in {"json", "jsonl", "geojson", "ipynb", "gltf"}:
                    return declared, 0.85

        if declared in _TEXT_EXTENSIONS:
            return declared, 0.80
        return "", 0.0

    def _probe_security_flags(self, path: Path, ext: str, inspection: FileInspection) -> None:
        # Delegate to security.dangerous_files when available
        try:
            from security.dangerous_files import inspect_dangerous_file  # type: ignore

            report = inspect_dangerous_file(path, raise_on_dangerous=False)
            for finding in getattr(report, "findings", ()):
                sev = getattr(finding.severity, "value", str(finding.severity))
                inspection.dangerous_flags.append(
                    DangerousContentFlag(
                        category=str(finding.category),
                        severity=str(sev),
                        description=str(finding.description),
                        details={
                            "title": getattr(finding, "title", ""),
                            "location": getattr(finding, "location", ""),
                            "recommendation": getattr(finding, "recommendation", ""),
                        },
                    )
                )
            return
        except ImportError:
            pass
        except Exception as exc:
            inspection.warnings.append(f"Security scan warning: {exc}")

        # Lightweight built-in baseline checks when security module isn't loaded
        if ext in {"docm", "xlsm", "pptm", "dotm", "xltm", "potm"}:
            inspection.dangerous_flags.append(
                DangerousContentFlag(
                    category="macro",
                    severity="medium",
                    description=f"Macro-enabled Office format (.{ext}) may contain executable VBA macros.",
                )
            )
        if ext == "pickle":
            inspection.dangerous_flags.append(
                DangerousContentFlag(
                    category="pickle",
                    severity="high",
                    description="Python pickle files can execute arbitrary code if deserialized; read-only inspection only.",
                )
            )

    def _probe_domain_details(self, path: Path, ext: str, inspection: FileInspection) -> None:
        # PDF inspection via PyMuPDF
        if ext == "pdf":
            self._inspect_pdf(path, inspection)
            return

        # Raster image inspection via Pillow
        if ext in {
            "png", "apng", "jpg", "gif", "bmp", "tiff", "webp",
            "avif", "heic", "heif", "ico", "cur", "icns", "tga", "psd", "dds", "qoi", "jp2",
        }:
            self._inspect_image(path, inspection)
            return

        # DOCX font/page inspection
        if ext == "docx":
            self._inspect_docx(path, inspection)
            return

        # Archive count
        if ext in {"zip", "cbz", "jar", "apk", "3mf", "ora", "kmz"}:
            try:
                with zipfile.ZipFile(path, "r") as zf:
                    inspection.archive_entries = len(zf.namelist())
            except Exception as exc:
                inspection.is_corrupted = True
                inspection.corruption_details = f"Invalid ZIP archive: {exc}"

    def _inspect_pdf(self, path: Path, inspection: FileInspection) -> None:
        try:
            import pymupdf

            with pymupdf.open(str(path)) as doc:
                inspection.is_encrypted = bool(doc.needs_pass)
                inspection.page_count = doc.page_count
                if doc.metadata:
                    inspection.metadata.update({k: v for k, v in doc.metadata.items() if v})
                if doc.needs_pass:
                    inspection.encryption_details = "PDF is password-protected."
                    return

                seen_fonts: dict[str, FontInfo] = {}
                installed = self._get_installed_font_names()
                for page_idx in range(min(doc.page_count, 50)):
                    page = doc[page_idx]
                    for f in page.get_fonts(full=True):
                        # (xref, ext, type, basefont, name, encoding, referencer)
                        raw_name = str(f[3] or f[4] or "").strip()
                        if not raw_name:
                            continue
                        subset = "+" in raw_name
                        clean_name = raw_name.split("+", 1)[-1]
                        embedded = bool(f[1] and str(f[1]).lower() != "n/a")
                        is_inst = self._font_matches_installed(clean_name, installed)
                        if clean_name not in seen_fonts:
                            seen_fonts[clean_name] = FontInfo(
                                name=clean_name,
                                embedded=embedded,
                                installed=is_inst,
                                subset=subset,
                            )
                inspection.fonts = list(seen_fonts.values())
                inspection.missing_fonts = [
                    fi.name for fi in inspection.fonts if not fi.embedded and not fi.installed
                ]
                # Check for PDF JavaScript
                for xref in range(1, min(doc.xref_length(), 500)):
                    try:
                        obj_str = doc.xref_object(xref, compressed=False)
                        if "/JS" in obj_str or "/JavaScript" in obj_str or "/Launch" in obj_str:
                            if not any(fl.category == "javascript" for fl in inspection.dangerous_flags):
                                inspection.dangerous_flags.append(
                                    DangerousContentFlag(
                                        category="javascript",
                                        severity="high",
                                        description="PDF contains JavaScript or Launch action.",
                                    )
                                )
                            break
                    except Exception:
                        continue
        except Exception as exc:
            inspection.is_corrupted = True
            inspection.corruption_details = f"Corrupted or unreadable PDF: {exc}"
            inspection.warnings.append(f"PDF deep inspection failed: {exc}")

    def _inspect_image(self, path: Path, inspection: FileInspection) -> None:
        try:
            from PIL import Image

            with Image.open(path) as img:
                inspection.dimensions = img.size
                inspection.color_mode = img.mode
                inspection.has_alpha = img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or ("transparency" in img.info)
                dpi = img.info.get("dpi")
                if isinstance(dpi, tuple) and len(dpi) == 2:
                    inspection.dpi = (float(dpi[0]), float(dpi[1]))
                icc = img.info.get("icc_profile")
                inspection.has_icc_profile = bool(icc)
                exif = img.getexif() if hasattr(img, "getexif") else None
                inspection.has_exif = bool(exif and len(exif) > 0)
                inspection.has_xmp = bool("XML:com.adobe.xmp" in img.info or "xmp" in img.info)
                n_frames = getattr(img, "n_frames", 1)
                inspection.frame_count = n_frames
                inspection.is_animated = bool(n_frames and n_frames > 1)
            with Image.open(path) as verify_img:
                verify_img.verify()
        except Exception as exc:
            inspection.is_corrupted = True
            inspection.corruption_details = f"Corrupted or unreadable image: {exc}"
            inspection.warnings.append(f"Image inspection failed: {exc}")

    def _inspect_docx(self, path: Path, inspection: FileInspection) -> None:
        try:
            import docx

            document = docx.Document(str(path))
            props = document.core_properties
            if props.title:
                inspection.metadata["title"] = props.title
            if props.author:
                inspection.metadata["author"] = props.author
            font_names: set[str] = set()
            for para in document.paragraphs:
                for run in para.runs:
                    if run.font.name:
                        font_names.add(run.font.name)
            installed = self._get_installed_font_names()
            for fn in sorted(font_names):
                is_inst = self._font_matches_installed(fn, installed)
                inspection.fonts.append(FontInfo(name=fn, embedded=False, installed=is_inst))
                if not is_inst:
                    inspection.missing_fonts.append(fn)
        except Exception:
            pass

    @staticmethod
    def _get_installed_font_names() -> set[str]:
        names: set[str] = set()
        font_dirs: list[Path] = []
        if os.name == "nt":
            windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
            font_dirs.append(windir / "Fonts")
            local = os.environ.get("LOCALAPPDATA")
            if local:
                font_dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
        else:
            font_dirs.extend([Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".fonts", Path("/Library/Fonts"), Path.home() / "Library/Fonts"])

        for d in font_dirs:
            if not d.exists():
                continue
            try:
                for p in d.iterdir():
                    if p.suffix.lower() in {".ttf", ".otf", ".ttc"}:
                        names.add(p.stem.lower())
            except OSError:
                continue
        return names

    @staticmethod
    def _font_matches_installed(font_name: str, installed_stems: set[str]) -> bool:
        norm = font_name.lower().replace(" ", "").replace("-", "").replace("_", "")
        common_aliases = {"helvetica", "arial", "times", "timesnewroman", "courier", "couriernew", "symbol", "zapfdingbats", "calibri", "cambria", "consolas", "segoeui"}
        if norm in common_aliases:
            return True
        return any(norm in stem.replace(" ", "").replace("-", "") for stem in installed_stems)
