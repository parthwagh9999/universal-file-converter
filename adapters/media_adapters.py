"""Media conversion adapters for Raster/RAW Images, Vectors, Audio, Video, and Subtitles."""

from __future__ import annotations

import importlib.util
import sys
import threading
from functools import lru_cache
from pathlib import Path

from adapters.base import BaseAdapter, ProgressCallback
from core.engine_manager import EngineManager
from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    EngineStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
    FormatSpec,
)
from engines.audio import (
    LOSSLESS_AUDIO_TARGETS,
    LOSSY_AUDIO_TARGETS,
    convert_audio,
    inspect_audio,
)
from engines.images import (
    ALPHA_CAPABLE_EXTENSIONS,
    ANIMATED_CAPABLE_EXTENSIONS,
    CAMERA_RAW_EXTENSIONS,
    EXIF_CAPABLE_EXTENSIONS,
    FFMPEG_IMAGE_READ_EXTS,
    FFMPEG_IMAGE_WRITE_EXTS,
    ICC_CAPABLE_EXTENSIONS,
    LOSSY_ONLY_TARGETS,
    convert_image,
    inspect_image,
)
from engines.subtitles import SUBTITLE_EXTENSIONS, convert_subtitle, inspect_subtitle
from engines.vectors import convert_vector, inspect_vector
from engines.video import convert_video, inspect_video


@lru_cache(maxsize=1)
def _fallback_engine_manager() -> EngineManager:
    return EngineManager()


def _cached_engine_manager() -> EngineManager:
    shared_fn = getattr(EngineManager, "shared", None)
    if callable(shared_fn):
        return shared_fn()
    return _fallback_engine_manager()


def _get_engine_exe(name: str) -> Path | None:
    return _cached_engine_manager().get_executable(name)


def _has_module(import_name: str) -> bool:
    return importlib.util.find_spec(import_name) is not None


def _target_ext_for_inspect(
    path: Path,
    base_inspection: FileInspection | None,
    supported_exts: frozenset[str],
) -> str | None:
    if base_inspection is not None:
        ext = (base_inspection.detected_extension or base_inspection.declared_extension or "").lower().lstrip(".")
    else:
        ext = path.suffix.lower().lstrip(".")
    return ext if ext in supported_exts else None


_RASTER_ALL_EXTS: frozenset[str] = frozenset()  # populated below
_VECTOR_ALL_EXTS: frozenset[str] = frozenset({"svg", "svgz", "eps", "ps", "emf", "wmf"})
_AUDIO_ALL_EXTS: frozenset[str] = frozenset()  # populated below
_VIDEO_ALL_EXTS: frozenset[str] = frozenset()  # populated below
_SUBTITLE_ALL_EXTS: frozenset[str] = frozenset(set(SUBTITLE_EXTENSIONS) | {"smi"})


# ---------------------------------------------------------------------------
# 1. Raster Images & Camera RAW Adapter
# ---------------------------------------------------------------------------

_RASTER_READ_WRITE: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool]] = [
    # (ext, display_name, mimes, aliases, lossless_capable)
    ("png", "Portable Network Graphics", ("image/png",), (), True),
    ("apng", "Animated PNG", ("image/apng",), (), True),
    ("jpg", "JPEG Image", ("image/jpeg",), ("jpeg", "jpe", "jfif"), False),
    ("webp", "WebP Image", ("image/webp",), (), True),
    ("avif", "AV1 Image File", ("image/avif",), ("avifs",), True),
    ("heic", "HEIF/HEIC Image", ("image/heic",), ("hif",), True),
    ("heif", "High Efficiency Image Format", ("image/heif",), (), True),
    ("jxl", "JPEG XL Image", ("image/jxl",), (), True),
    ("gif", "Graphics Interchange Format", ("image/gif",), (), False),
    ("bmp", "Windows Bitmap", ("image/bmp",), (), True),
    ("dib", "Device Independent Bitmap", ("image/bmp",), (), True),
    ("tiff", "Tagged Image File Format", ("image/tiff",), ("tif",), True),
    ("tga", "Truevision TGA", ("image/x-tga",), ("icb", "vda", "vst"), True),
    ("qoi", "Quite OK Image", ("image/qoi",), (), True),
    ("sgi", "Silicon Graphics Image", ("image/sgi",), ("rgb", "rgba", "bw"), True),
    ("jp2", "JPEG 2000 Part 1", ("image/jp2",), (), True),
    ("j2k", "JPEG 2000 Codestream", ("image/j2k",), ("j2c", "jpc"), True),
    ("jpf", "JPEG 2000 Extended", ("image/jpx",), (), True),
    ("jpx", "JPEG 2000 Part 2", ("image/jpx",), (), True),
    ("ppm", "Portable Pixmap", ("image/x-portable-pixmap",), (), True),
    ("pgm", "Portable Graymap", ("image/x-portable-graymap",), (), True),
    ("pbm", "Portable Bitmap", ("image/x-portable-bitmap",), (), True),
    ("pnm", "Portable Anymap", ("image/x-portable-anymap",), (), True),
    ("pam", "Portable Arbitrary Map", ("image/x-portable-arbitrarymap",), (), True),
    ("ico", "Windows Icon", ("image/x-icon",), (), True),
    ("cur", "Windows Cursor", ("image/x-win-bitmap",), (), True),
    ("icns", "Apple Icon Image", ("image/icns",), (), True),
    ("pcx", "PC Paintbrush Image", ("image/x-pcx",), (), True),
    ("dds", "DirectDraw Surface", ("image/vnd.ms-dds",), (), True),
    ("exr", "OpenEXR HDR Image", ("image/aces",), (), True),
    ("hdr", "Radiance RGBE HDR", ("image/vnd.radiance",), (), True),
    ("dpx", "Digital Picture Exchange", ("image/dpx",), (), True),
    ("fits", "Flexible Image Transport System", ("image/fits",), ("fit",), True),
    ("ras", "Sun Raster Image", ("image/x-sun-raster",), ("sun",), True),
    ("xbm", "X11 Bitmap", ("image/x-xbitmap",), (), True),
    ("xpm", "X11 Pixmap", ("image/x-xpixmap",), (), False),
    ("xwd", "X11 Window Dump", ("image/x-xwindowdump",), (), True),
    ("wbmp", "Wireless Bitmap", ("image/vnd.wap.wbmp",), (), True),
    ("pfm", "Portable FloatMap", ("image/x-portable-floatmap",), (), True),
    ("phm", "Portable HalfFloatMap", ("image/x-portable-floatmap",), (), True),
    ("im", "Pillow IM Format", ("image/x-im",), (), True),
    ("msp", "Microsoft Paint Bitmap", ("image/x-msp",), (), True),
    ("blp", "Blizzard Texture BLP", ("image/x-blp",), (), False),
    ("ora", "OpenRaster Layered Image", ("image/openraster",), (), True),
]

_RASTER_READ_ONLY: list[tuple[str, str, tuple[str, ...], bool]] = [
    ("psd", "Adobe Photoshop PSD", ("image/vnd.adobe.photoshop",), True),
    ("psb", "Adobe Large Document PSB", ("image/vnd.adobe.psb",), True),
    ("pcd", "Kodak Photo CD", ("image/x-photo-cd",), False),
    ("xcf", "GIMP XCF Layered Image", ("image/x-xcf",), True),
]

_CAMERA_RAW_SPECS: list[tuple[str, str]] = [
    ("dng", "Adobe Digital Negative (DNG)"),
    ("cr2", "Canon RAW 2 (CR2)"),
    ("cr3", "Canon RAW 3 (CR3)"),
    ("nef", "Nikon Electronic Format (NEF)"),
    ("nrw", "Nikon RAW (NRW)"),
    ("arw", "Sony Alpha RAW (ARW)"),
    ("sr2", "Sony RAW 2 (SR2)"),
    ("srf", "Sony RAW Format (SRF)"),
    ("orf", "Olympus RAW Format (ORF)"),
    ("rw2", "Panasonic RAW (RW2)"),
    ("raf", "Fujifilm RAW (RAF)"),
    ("pef", "Pentax Electronic Format (PEF)"),
    ("srw", "Samsung RAW (SRW)"),
    ("mrw", "Minolta RAW (MRW)"),
    ("3fr", "Hasselblad 3FR RAW"),
    ("erf", "Epson RAW Format (ERF)"),
    ("kdc", "Kodak Digital Camera RAW"),
    ("dcr", "Kodak Digital Camera RAW (DCR)"),
    ("mos", "Leaf MOS RAW"),
    ("x3f", "Sigma X3F RAW"),
    ("rwl", "Leica RAW (RWL)"),
    ("iiq", "Phase One IIQ RAW"),
    ("mef", "Mamiya Electronic Format (MEF)"),
    ("fff", "Hasselblad FFF RAW"),
]


class RasterImageAdapter(BaseAdapter):
    """Adapter for 70+ raster, layered, animated, HDR, and camera RAW image formats."""

    name = "raster_images"
    display_name = "Raster Images & Camera RAW"
    description = "Pillow, pillow-heif, pillow-avif, pillow-jxl, rawpy (LibRaw), psd-tools, OpenRaster & FFmpeg"
    supported_categories = (FormatCategory.IMAGE,)

    def get_formats(self) -> list[FormatSpec]:
        specs: list[FormatSpec] = []
        for ext, desc, mimes, aliases, lossless in _RASTER_READ_WRITE:
            specs.append(
                FormatSpec(
                    extension=ext,
                    name=desc,
                    category=FormatCategory.IMAGE,
                    mime_types=mimes,
                    aliases=aliases,
                    can_read=True,
                    can_write=True,
                    supports_alpha=ext in ALPHA_CAPABLE_EXTENSIONS,
                    supports_animation=ext in ANIMATED_CAPABLE_EXTENSIONS,
                    supports_icc=ext in ICC_CAPABLE_EXTENSIONS,
                    supports_exif=ext in EXIF_CAPABLE_EXTENSIONS,
                    supports_layers=ext in ("ora", "tiff"),
                    supports_multipage=ext in ("tiff", "ico", "icns"),
                    lossless_capable=lossless,
                )
            )
        for ext, desc, mimes, layers in _RASTER_READ_ONLY:
            specs.append(
                FormatSpec(
                    extension=ext,
                    name=desc,
                    category=FormatCategory.IMAGE,
                    mime_types=mimes,
                    can_read=True,
                    can_write=False,
                    supports_alpha=ext != "pcd",
                    supports_layers=layers,
                    supports_icc=ext in ("psd", "psb"),
                    lossless_capable=True,
                )
            )
        for ext, desc in _CAMERA_RAW_SPECS:
            specs.append(
                FormatSpec(
                    extension=ext,
                    name=desc,
                    category=FormatCategory.IMAGE,
                    mime_types=(f"image/x-{ext}",),
                    can_read=True,
                    can_write=False,
                    supports_alpha=False,
                    supports_icc=True,
                    supports_exif=True,
                    lossless_capable=True,
                    capabilities=("camera_raw", "16bit"),
                )
            )
        return specs

    def _required_engine_for(self, src: str, dst: str) -> str | None:
        if src == "xcf":
            return "imagemagick"
        if src in CAMERA_RAW_EXTENSIONS:
            return "rawpy"
        if src == "psb" or dst == "ora" and src == "psd":
            return "psd-tools"
        if src in ("heic", "heif") or dst in ("heic", "heif"):
            return "pillow-heif"
        if src == "avif" or dst == "avif":
            return "pillow-avif-plugin"
        if (src in FFMPEG_IMAGE_READ_EXTS and src not in ("fits", "ras")) or dst in FFMPEG_IMAGE_WRITE_EXTS:
            return "ffmpeg"
        return "pillow"

    def _route_fidelity(self, src: str, dst: str) -> tuple[FidelityLevel, tuple[str, ...], tuple[str, ...]]:
        if dst in LOSSY_ONLY_TARGETS or dst in ("xpm", "blp"):
            return (FidelityLevel.LOSSY, ("dimensions", "dpi"), ("exact_pixel_values",))
        if src in ALPHA_CAPABLE_EXTENSIONS and dst not in ALPHA_CAPABLE_EXTENSIONS:
            return (FidelityLevel.LOSSY, ("dimensions", "rgb_pixels"), ("alpha_transparency",))
        if dst == "avif":
            return (FidelityLevel.HIGH_FIDELITY, ("dimensions", "alpha", "icc", "exif"), ())
        if src in ("psd", "psb", "ora") and dst not in ("ora", "tiff"):
            return (FidelityLevel.HIGH_FIDELITY, ("dimensions", "alpha", "composite"), ("layers",))
        if src in CAMERA_RAW_EXTENSIONS:
            return (FidelityLevel.HIGH_FIDELITY, ("dimensions", "color"), ("raw_sensor_mosaic",))
        return (FidelityLevel.LOSSLESS, ("dimensions", "pixels"), ())

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        write_exts = [item[0] for item in _RASTER_READ_WRITE]
        read_exts = write_exts + [item[0] for item in _RASTER_READ_ONLY] + [item[0] for item in _CAMERA_RAW_SPECS]

        for src in read_exts:
            for dst in write_exts:
                if src == dst:
                    continue
                req_eng = self._required_engine_for(src, dst)
                fid, preserves, drops = self._route_fidelity(src, dst)
                eng_label = req_eng or "pillow"
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=eng_label,
                        fidelity=fid,
                        cost=1.0 if fid == FidelityLevel.LOSSLESS else (1.5 if fid == FidelityLevel.HIGH_FIDELITY else 2.2),
                        priority=110 if dst in ("png", "tiff", "webp", "ora") else 100,
                        required_engine=req_eng,
                        supports_objectives=(
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.SMALLEST_LOSSLESS,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.PRINT_READY,
                        ),
                        preserves=preserves,
                        drops=drops,
                    )
                )

            # Raster / RAW -> PDF (multi-page preserving via PyMuPDF)
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext="pdf",
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.5,
                    priority=95,
                    required_engine="pymupdf",
                    supports_objectives=(
                        ConversionObjective.PRESERVE_VISUAL,
                        ConversionObjective.PRINT_READY,
                    ),
                    preserves=("dimensions", "pages", "pixels"),
                )
            )
        return routes

    def is_route_available(
        self,
        route: ConversionRoute,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> bool:
        if (route.source_ext == "jxl" or route.target_ext == "jxl") and not _has_module("pillow_jxl"):
            return False
        return super().is_route_available(route, engine_statuses)

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        raster_exts = frozenset(
            [item[0] for item in _RASTER_READ_WRITE]
            + [a for item in _RASTER_READ_WRITE for a in item[3]]
            + [item[0] for item in _RASTER_READ_ONLY]
            + [item[0] for item in _CAMERA_RAW_SPECS]
        )
        ext = _target_ext_for_inspect(path, base_inspection, raster_exts)
        if ext is None:
            return None
        return inspect_image(path, ext, base_inspection)

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        return convert_image(
            source_path=source_path,
            target_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            options=options,
            work_dir=work_dir,
            ffmpeg_exe=_get_engine_exe("ffmpeg"),
            magick_exe=_get_engine_exe("imagemagick"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )


# ---------------------------------------------------------------------------
# 2. Vector Graphics Adapter
# ---------------------------------------------------------------------------

class VectorGraphicsAdapter(BaseAdapter):
    """Adapter for vector graphics (SVG, SVGZ, EPS, PS, EMF, WMF) and DXF/PDF vector routes."""

    name = "vectors"
    display_name = "Vector Graphics"
    description = "PyMuPDF, svglib+ReportLab, ezdxf, defusedxml, Pillow GDI (EMF/WMF), Ghostscript & Inkscape"
    supported_categories = (FormatCategory.VECTOR,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension="svg",
                name="Scalable Vector Graphics",
                category=FormatCategory.VECTOR,
                mime_types=("image/svg+xml",),
                can_read=True,
                can_write=True,
                supports_alpha=True,
                lossless_capable=True,
                capabilities=("vector", "xml"),
            ),
            FormatSpec(
                extension="svgz",
                name="Compressed SVG",
                category=FormatCategory.VECTOR,
                mime_types=("image/svg+xml",),
                can_read=True,
                can_write=True,
                supports_alpha=True,
                lossless_capable=True,
                capabilities=("vector", "compressed"),
            ),
            FormatSpec(
                extension="eps",
                name="Encapsulated PostScript",
                category=FormatCategory.VECTOR,
                mime_types=("application/postscript", "image/x-eps"),
                can_read=True,
                can_write=True,
                lossless_capable=True,
                capabilities=("vector", "print"),
            ),
            FormatSpec(
                extension="ps",
                name="PostScript Document",
                category=FormatCategory.VECTOR,
                mime_types=("application/postscript",),
                can_read=True,
                can_write=True,
                supports_multipage=True,
                lossless_capable=True,
                capabilities=("vector", "print"),
            ),
            FormatSpec(
                extension="emf",
                name="Windows Enhanced Metafile",
                category=FormatCategory.VECTOR,
                mime_types=("image/emf", "application/emf"),
                can_read=True,
                can_write=False,
                supports_alpha=True,
                lossless_capable=True,
                capabilities=("vector",),
            ),
            FormatSpec(
                extension="wmf",
                name="Windows Metafile",
                category=FormatCategory.VECTOR,
                mime_types=("image/wmf", "application/x-msmetafile"),
                can_read=True,
                can_write=False,
                supports_alpha=True,
                lossless_capable=True,
                capabilities=("vector",),
            ),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        raster_targets = ("png", "tiff", "webp", "jpg", "bmp", "qoi")

        # SVG <-> SVGZ (lossless)
        for src, dst in (("svg", "svgz"), ("svgz", "svg")):
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="python-stdlib",
                    fidelity=FidelityLevel.LOSSLESS,
                    cost=0.5,
                    priority=120,
                    required_engine="defusedxml",
                    preserves=("vectors", "xml", "attributes"),
                )
            )

        # SVG / SVGZ -> PDF, EPS, PS (vector preserving) & Raster (lossy warning)
        for src in ("svg", "svgz"):
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext="pdf",
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.0,
                    priority=120,
                    required_engine="pymupdf",
                    preserves=("vectors", "paths", "colors"),
                )
            )
            for dst in ("eps", "ps"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="svglib+reportlab",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=110,
                        required_engine="svglib",
                        preserves=("vectors", "paths"),
                    )
                )
            for dst in raster_targets:
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="pymupdf",
                        fidelity=FidelityLevel.LOSSY,
                        cost=2.0,
                        priority=90,
                        required_engine="pymupdf",
                        warnings=("Vector graphics will be rasterized to pixels.",),
                        drops=("vector_scalability",),
                    )
                )

        # PDF -> SVG / SVGZ (vector preserving via PyMuPDF)
        for dst in ("svg", "svgz"):
            routes.append(
                ConversionRoute(
                    source_ext="pdf",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.1,
                    priority=115,
                    required_engine="pymupdf",
                    preserves=("vectors", "text", "paths"),
                )
            )

        # DXF -> SVG / SVGZ / PDF / EPS / PS / Raster (dxf FormatSpec owned by data-3d-eng)
        for dst in ("svg", "svgz", "pdf", "eps", "ps"):
            routes.append(
                ConversionRoute(
                    source_ext="dxf",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="ezdxf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.1,
                    priority=115,
                    required_engine="ezdxf",
                    preserves=("vectors", "geometry"),
                )
            )
        for dst in raster_targets:
            routes.append(
                ConversionRoute(
                    source_ext="dxf",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="ezdxf+pymupdf",
                    fidelity=FidelityLevel.LOSSY,
                    cost=2.0,
                    priority=90,
                    required_engine="ezdxf",
                    warnings=("CAD vector drawing will be rasterized to pixels.",),
                    drops=("vector_scalability",),
                )
            )

        # EMF / WMF -> vector (via Inkscape) & raster/PDF (via Pillow GDI on Windows)
        for src in ("emf", "wmf"):
            for dst in ("svg", "svgz", "eps", "ps"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="inkscape",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=110,
                        required_engine="inkscape",
                        preserves=("vectors",),
                    )
                )
            for dst in ("pdf", *raster_targets):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="pillow-gdi",
                        fidelity=FidelityLevel.LOSSY,
                        cost=2.0,
                        priority=95,
                        required_engine="pillow",
                        warnings=(f".{src.upper()} rasterized via Windows GDI unless Inkscape is installed.",),
                        drops=("vector_scalability",),
                    )
                )

        # EPS / PS -> PDF / SVG / SVGZ / Raster (requires Ghostscript -dSAFER)
        for src in ("eps", "ps"):
            for dst in ("pdf", "svg", "svgz"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ghostscript",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=110,
                        required_engine="ghostscript",
                        preserves=("vectors", "paths"),
                    )
                )
            for dst in raster_targets:
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ghostscript+pymupdf",
                        fidelity=FidelityLevel.LOSSY,
                        cost=2.1,
                        priority=90,
                        required_engine="ghostscript",
                        warnings=("PostScript vector graphics will be rasterized.",),
                        drops=("vector_scalability",),
                    )
                )

        return routes

    def is_route_available(
        self,
        route: ConversionRoute,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> bool:
        if route.source_ext in ("emf", "wmf") and route.required_engine == "pillow" and sys.platform != "win32":
            # Non-Windows has no Pillow GDI WMF decoder
            if engine_statuses and not (engine_statuses.get("inkscape") and engine_statuses["inkscape"].available):
                return False
        return super().is_route_available(route, engine_statuses)

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        ext = _target_ext_for_inspect(path, base_inspection, _VECTOR_ALL_EXTS)
        if ext is None:
            return None
        return inspect_vector(path, ext, base_inspection)

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        return convert_vector(
            source_path=source_path,
            target_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            options=options,
            work_dir=work_dir,
            ffmpeg_exe=_get_engine_exe("ffmpeg"),
            ghostscript_exe=_get_engine_exe("ghostscript"),
            inkscape_exe=_get_engine_exe("inkscape"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )


# ---------------------------------------------------------------------------
# 3. Audio Adapter
# ---------------------------------------------------------------------------

_AUDIO_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool, bool]] = [
    # (ext, name, mimes, aliases, can_write, lossless_capable)
    ("wav", "Waveform Audio (RIFF WAV)", ("audio/wav", "audio/x-wav"), ("wave",), True, True),
    ("rf64", "RF64 Broadcast Wave 64-bit", ("audio/rf64",), (), True, True),
    ("w64", "Sony Wave64 Audio", ("audio/w64",), (), True, True),
    ("aiff", "Audio Interchange File Format", ("audio/aiff", "audio/x-aiff"), ("aif", "aifc"), True, True),
    ("flac", "Free Lossless Audio Codec", ("audio/flac",), (), True, True),
    ("wv", "WavPack Lossless Audio", ("audio/x-wavpack",), (), True, True),
    ("tta", "True Audio (TTA)", ("audio/x-tta",), (), True, True),
    ("mka", "Matroska Audio Container", ("audio/x-matroska",), (), True, True),
    ("caf", "Apple Core Audio Format", ("audio/x-caf",), (), True, True),
    ("au", "Sun/NeXT AU Audio", ("audio/basic",), ("snd",), True, True),
    ("voc", "Creative Voice Audio", ("audio/x-voc",), (), True, False),
    ("alac", "Apple Lossless Audio (ALAC)", ("audio/alac",), (), True, True),
    ("oga", "Ogg Audio (FLAC/Opus)", ("audio/ogg",), (), True, True),
    ("mp3", "MPEG Layer 3 Audio", ("audio/mpeg",), (), True, False),
    ("m4a", "MPEG-4 Audio Container", ("audio/mp4", "audio/x-m4a"), (), True, True),
    ("aac", "Advanced Audio Coding (ADTS)", ("audio/aac",), (), True, False),
    ("ogg", "Ogg Vorbis Audio", ("audio/ogg",), (), True, False),
    ("opus", "Ogg Opus Audio", ("audio/opus",), (), True, False),
    ("wma", "Windows Media Audio", ("audio/x-ms-wma",), (), True, False),
    ("amr", "Adaptive Multi-Rate Audio", ("audio/amr",), (), True, False),
    ("ac3", "Dolby Digital AC-3", ("audio/ac3",), (), True, False),
    ("eac3", "Dolby Digital Plus E-AC-3", ("audio/eac3",), (), True, False),
    ("dts", "DTS Coherent Acoustics", ("audio/vnd.dts",), (), True, False),
    ("spx", "Ogg Speex Speech", ("audio/x-speex",), (), True, False),
    ("ape", "Monkey's Audio", ("audio/x-ape",), (), False, True),
    ("dsf", "DSD Stream File", ("audio/x-dsf",), (), False, True),
    ("mpc", "Musepack Audio", ("audio/x-musepack",), (), False, False),
]

_VIDEO_FOR_AUDIO_EXTRACT: tuple[str, ...] = (
    "mp4", "m4v", "mkv", "mov", "avi", "wmv", "asf", "webm", "flv", "f4v",
    "mpg", "vob", "ts", "mts", "m2ts", "mxf", "3gp", "3g2", "ogv", "nut",
)


class AudioAdapter(BaseAdapter):
    """Adapter for lossless and lossy audio formats + video audio extraction."""

    name = "audio"
    display_name = "Audio & Lossless Codecs"
    description = "FFmpeg/FFprobe + PyAV + mutagen (lossless PCM/FLAC/ALAC/WavPack, stream copy, tags & cover art)"
    supported_categories = (FormatCategory.AUDIO,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=desc,
                category=FormatCategory.AUDIO,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=can_write,
                supports_streams=True,
                supports_metadata=True,
                lossless_capable=lossless,
                is_container=ext in ("wav", "rf64", "w64", "aiff", "mka", "caf", "m4a", "ogg", "oga"),
            )
            for ext, desc, mimes, aliases, can_write, lossless in _AUDIO_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        all_audio = [s[0] for s in _AUDIO_SPECS]
        write_audio = [s[0] for s in _AUDIO_SPECS if s[4]]

        for src in all_audio:
            src_is_lossy = src in LOSSY_AUDIO_TARGETS or src in ("voc", "mpc")
            for dst in write_audio:
                if src == dst:
                    continue
                if dst in LOSSLESS_AUDIO_TARGETS or dst == "m4a":
                    fid = FidelityLevel.HIGH_FIDELITY if src_is_lossy else FidelityLevel.LOSSLESS
                else:
                    fid = FidelityLevel.LOSSY
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ffmpeg",
                        fidelity=fid,
                        cost=0.9 if fid == FidelityLevel.LOSSLESS else (1.4 if fid == FidelityLevel.HIGH_FIDELITY else 2.0),
                        priority=115 if dst in ("flac", "wav", "mka") else 100,
                        required_engine="ffmpeg",
                        supports_objectives=(
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.SMALLEST_LOSSLESS,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("sample_rate", "channels", "metadata"),
                        drops=() if fid != FidelityLevel.LOSSY else ("lossless_waveform",),
                    )
                )

        # Video -> Audio extraction routes
        for v_ext in _VIDEO_FOR_AUDIO_EXTRACT:
            for dst in write_audio:
                fid = FidelityLevel.HIGH_FIDELITY if dst in LOSSLESS_AUDIO_TARGETS else FidelityLevel.LOSSY
                routes.append(
                    ConversionRoute(
                        source_ext=v_ext,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ffmpeg",
                        fidelity=fid,
                        cost=1.5,
                        priority=95,
                        required_engine="ffmpeg",
                        supports_objectives=(ConversionObjective.EXTRACT_CONTENT,),
                        preserves=("audio_track", "metadata"),
                        drops=("video_track",),
                        warnings=("Extracts audio stream only; video track is omitted.",),
                    )
                )
        return routes

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        audio_exts = frozenset(
            [s[0] for s in _AUDIO_SPECS] + [a for s in _AUDIO_SPECS for a in s[3]]
        )
        ext = _target_ext_for_inspect(path, base_inspection, audio_exts)
        if ext is None:
            return None
        return inspect_audio(path, ext, base_inspection, ffprobe_exe=_get_engine_exe("ffprobe"))

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        return convert_audio(
            source_path=source_path,
            target_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            options=options,
            work_dir=work_dir,
            ffmpeg_exe=_get_engine_exe("ffmpeg"),
            ffprobe_exe=_get_engine_exe("ffprobe"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )


# ---------------------------------------------------------------------------
# 4. Video Container & Elementary Stream Adapter
# ---------------------------------------------------------------------------

_VIDEO_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool, bool]] = [
    # (ext, name, mimes, aliases, can_write, lossless_capable)
    ("mp4", "MPEG-4 Part 14 Video", ("video/mp4",), (), True, True),
    ("m4v", "MPEG-4 Video Container", ("video/x-m4v",), (), True, True),
    ("mkv", "Matroska Video", ("video/x-matroska",), (), True, True),
    ("mov", "QuickTime Movie", ("video/quicktime",), ("qt",), True, True),
    ("avi", "Audio Video Interleave", ("video/x-msvideo",), (), True, True),
    ("wmv", "Windows Media Video", ("video/x-ms-wmv",), (), True, False),
    ("asf", "Advanced Systems Format", ("video/x-ms-asf",), (), True, False),
    ("webm", "WebM Video", ("video/webm",), (), True, True),
    ("flv", "Flash Video (FLV)", ("video/x-flv",), (), True, False),
    ("f4v", "Flash MP4 Video (F4V)", ("video/x-f4v",), (), True, False),
    ("mpg", "MPEG-1/2 Program Stream", ("video/mpeg",), ("mpeg",), True, False),
    ("vob", "DVD Video Object", ("video/dvd",), (), True, False),
    ("ts", "MPEG Transport Stream", ("video/mp2t",), (), True, False),
    ("mts", "AVCHD Transport Stream", ("video/mp2t",), (), True, False),
    ("m2ts", "Blu-ray BDAV Transport Stream", ("video/mp2t",), (), True, False),
    ("mxf", "Material eXchange Format", ("application/mxf",), (), True, False),
    ("3gp", "3GPP Mobile Video", ("video/3gpp",), (), True, False),
    ("3g2", "3GPP2 Mobile Video", ("video/3gpp2",), (), True, False),
    ("ogv", "Ogg Theora Video", ("video/ogg",), (), True, False),
    ("dv", "Digital Video (DV)", ("video/x-dv",), (), True, False),
    ("nut", "NUT Open Container", ("video/x-nut",), (), True, True),
    ("rm", "RealMedia Video", ("application/vnd.rn-realmedia",), (), True, False),
    ("rmvb", "RealMedia Variable Bitrate", ("application/vnd.rn-realmedia-vbr",), (), False, False),
    ("fli", "Autodesk Animator FLIC", ("video/x-fli",), ("flc",), False, True),
    ("h264", "Raw H.264 Annex-B Bitstream", ("video/h264",), (), True, True),
    ("h265", "Raw HEVC/H.265 Annex-B Bitstream", ("video/hevc",), ("hevc",), True, True),
    ("ivf", "On2 IVF Bitstream", ("video/x-ivf",), (), True, True),
    ("m2v", "Raw MPEG-2 Video Bitstream", ("video/mpv",), (), True, False),
]


class VideoAdapter(BaseAdapter):
    """Adapter for video containers, elementary bitstreams, and animated image export."""

    name = "video"
    display_name = "Video Containers & Bitstreams"
    description = "FFmpeg/FFprobe + PyAV (stream copy, lossless FFV1/UtVideo/x264-qp0, chapters, subtitles & HDR)"
    supported_categories = (FormatCategory.VIDEO,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=desc,
                category=FormatCategory.VIDEO,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=can_write,
                supports_streams=True,
                supports_subtitles=ext in ("mkv", "mp4", "m4v", "mov", "webm"),
                supports_metadata=True,
                lossless_capable=lossless,
                is_container=ext not in ("h264", "h265", "ivf", "m2v"),
            )
            for ext, desc, mimes, aliases, can_write, lossless in _VIDEO_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        all_video = [s[0] for s in _VIDEO_SPECS]
        write_video = [s[0] for s in _VIDEO_SPECS if s[4]]

        for src in all_video:
            for dst in write_video:
                if src == dst:
                    continue
                if dst in ("mkv", "nut", "avi", "mp4", "mov", "m4v"):
                    fid = FidelityLevel.HIGH_FIDELITY
                elif dst in ("h264", "h265", "ivf", "m2v"):
                    fid = FidelityLevel.HIGH_FIDELITY
                else:
                    fid = FidelityLevel.LOSSY
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ffmpeg",
                        fidelity=fid,
                        cost=1.0 if dst in ("mkv", "mp4", "mov") else 1.8,
                        priority=115 if dst in ("mkv", "mp4") else 100,
                        required_engine="ffmpeg",
                        supports_objectives=(
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.SMALLEST_LOSSLESS,
                            ConversionObjective.WEB_READY,
                        ),
                        preserves=("video", "metadata"),
                    )
                )

            # Video -> animated GIF / WEBP / APNG
            for anim_ext in ("gif", "webp", "apng"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=anim_ext,
                        adapter_name=self.name,
                        engine_name="ffmpeg",
                        fidelity=FidelityLevel.LOSSY if anim_ext == "gif" else FidelityLevel.HIGH_FIDELITY,
                        cost=2.2,
                        priority=85,
                        required_engine="ffmpeg",
                        drops=("audio_track",),
                        warnings=(f"Exports video frames to animated .{anim_ext}; audio is omitted.",),
                    )
                )
        return routes

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        video_exts = frozenset(
            [s[0] for s in _VIDEO_SPECS] + [a for s in _VIDEO_SPECS for a in s[3]]
        )
        ext = _target_ext_for_inspect(path, base_inspection, video_exts)
        if ext is None:
            return None
        return inspect_video(path, ext, base_inspection, ffprobe_exe=_get_engine_exe("ffprobe"))

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        return convert_video(
            source_path=source_path,
            target_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            options=options,
            work_dir=work_dir,
            ffmpeg_exe=_get_engine_exe("ffmpeg"),
            ffprobe_exe=_get_engine_exe("ffprobe"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )


# ---------------------------------------------------------------------------
# 5. Subtitles Adapter
# ---------------------------------------------------------------------------

_SUBTITLE_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = [
    ("srt", "SubRip Subtitle", ("application/x-subrip", "text/plain"), ()),
    ("vtt", "WebVTT Subtitle", ("text/vtt",), ()),
    ("ass", "Advanced SubStation Alpha", ("text/x-ass",), ()),
    ("ssa", "SubStation Alpha", ("text/x-ssa",), ()),
    ("sub", "MicroDVD / SubViewer Subtitle", ("text/x-microdvd",), ()),
    ("lrc", "Synchronized Lyrics (LRC)", ("text/plain",), ()),
    ("sbv", "YouTube SubViewer (SBV)", ("text/plain",), ()),
    ("ttml", "Timed Text Markup Language", ("application/ttml+xml",), ()),
    ("dfxp", "Distribution Format Exchange Profile", ("application/ttaf+xml",), ()),
    ("sami", "Synchronized Accessible Media Interchange", ("application/smil",), ("smi",)),
    ("stl", "Spruce STL Subtitle", ("text/plain",), ()),
]


class SubtitleAdapter(BaseAdapter):
    """Adapter for 11 subtitle formats and video subtitle track extraction."""

    name = "subtitles"
    display_name = "Subtitles & Timed Text"
    description = "Pure-Python subtitle parsers/serializers (chardet + defusedxml) + FFmpeg extraction"
    supported_categories = (FormatCategory.SUBTITLE,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=desc,
                category=FormatCategory.SUBTITLE,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=True,
                supports_metadata=True,
                lossless_capable=ext in ("srt", "vtt", "ass", "ssa", "ttml", "dfxp"),
            )
            for ext, desc, mimes, aliases in _SUBTITLE_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        sub_exts = sorted(SUBTITLE_EXTENSIONS)
        for src in sub_exts:
            for dst in sub_exts:
                if src == dst:
                    continue
                if src in ("ass", "ssa") and dst not in ("ass", "ssa"):
                    fid = FidelityLevel.HIGH_FIDELITY
                elif dst in ("lrc", "sub", "stl"):
                    fid = FidelityLevel.HIGH_FIDELITY
                else:
                    fid = FidelityLevel.LOSSLESS
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="python-stdlib",
                        fidelity=fid,
                        cost=0.8 if fid == FidelityLevel.LOSSLESS else 1.2,
                        priority=110,
                        required_engine="chardet",
                        supports_objectives=(
                            ConversionObjective.PRESERVE_EDITABLE,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("cues", "timestamps", "text"),
                    )
                )

        # Video container -> subtitle extraction routes
        for v_ext in ("mkv", "mp4", "mov", "m4v", "webm", "ts", "m2ts"):
            for dst in sub_exts:
                routes.append(
                    ConversionRoute(
                        source_ext=v_ext,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ffmpeg",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.4,
                        priority=95,
                        required_engine="ffmpeg",
                        supports_objectives=(ConversionObjective.EXTRACT_CONTENT,),
                        preserves=("subtitle_cues", "timestamps"),
                        drops=("video_track", "audio_track"),
                    )
                )
        return routes

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        ext = _target_ext_for_inspect(path, base_inspection, _SUBTITLE_ALL_EXTS)
        if ext is None:
            return None
        return inspect_subtitle(path, ext, base_inspection)

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        return convert_subtitle(
            source_path=source_path,
            target_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            options=options,
            work_dir=work_dir,
            ffmpeg_exe=_get_engine_exe("ffmpeg"),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
