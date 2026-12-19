"""Adapters for Documents, Markup, Spreadsheets, Presentations, Ebooks, Comics, and PDF/XPS."""

from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Any

import pymupdf

from adapters.base import BaseAdapter, ProgressCallback
from core.engine_manager import EngineManager
from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
    FormatSpec,
    VerificationCheck,
    VerificationReport,
)
from engines.documents import (
    convert_document,
    convert_via_libreoffice,
    convert_via_pandoc,
    inspect_document_file,
)
from engines.ebooks import convert_ebook_or_comic, inspect_ebook_file
from engines.pdf_ops import (
    convert_pdf_to_pdf,
    convert_ps_eps_via_ghostscript,
    convert_xps_to_pdf,
    extract_pdf_like_text,
    inspect_pdf_like,
    render_pdf_like_to_image_or_svg,
)
from engines.presentations import convert_presentation, inspect_presentation_file
from engines.spreadsheets import convert_spreadsheet, inspect_spreadsheet_file

_ENGINE_MGR: EngineManager | None = None


def _matches_ext(adapter: BaseAdapter, path: Path, base_inspection: FileInspection | None, extra: set[str] | None = None) -> bool:
    ext = (
        base_inspection.detected_extension
        if base_inspection and base_inspection.detected_extension
        else path.suffix
    ).lower().lstrip(".")
    owned = {f.extension for f in adapter.get_formats()}
    for f in adapter.get_formats():
        owned.update(f.aliases)
    if extra:
        owned.update(extra)
    return ext in owned


def _get_executable(engine_name: str) -> Path | None:
    shared_fn = getattr(EngineManager, "shared", None)
    if callable(shared_fn):
        mgr = shared_fn()
    else:
        global _ENGINE_MGR
        if _ENGINE_MGR is None:
            _ENGINE_MGR = EngineManager()
        mgr = _ENGINE_MGR
    return mgr.get_executable(engine_name)


def _failure_result(
    source_path: Path,
    target_path: Path,
    route: ConversionRoute,
    started: float,
    exc: Exception,
) -> ConversionResult:
    return ConversionResult(
        success=False,
        status=ConversionStatus.FAILED,
        source_path=source_path,
        output_path=None,
        source_ext=route.source_ext,
        target_ext=route.target_ext,
        adapter_name=route.adapter_name,
        engine_name=route.engine_name,
        fidelity=route.fidelity,
        route_steps=[f"{route.source_ext} -> {route.target_ext} ({route.engine_name})"],
        duration_seconds=round(time.monotonic() - started, 4),
        source_size_bytes=source_path.stat().st_size if source_path.is_file() else 0,
        error_message=str(exc),
        error_traceback=traceback.format_exc(),
    )


def _success_result(
    source_path: Path,
    target_path: Path,
    route: ConversionRoute,
    started: float,
    warnings: list[str],
    metadata: dict[str, Any],
    additional_outputs: list[Path] | None = None,
) -> ConversionResult:
    return ConversionResult(
        success=True,
        status=ConversionStatus.COMPLETED,
        source_path=source_path,
        output_path=target_path,
        additional_outputs=additional_outputs or [],
        source_ext=route.source_ext,
        target_ext=route.target_ext,
        adapter_name=route.adapter_name,
        engine_name=route.engine_name,
        fidelity=route.fidelity,
        route_steps=[f"{route.source_ext} -> {route.target_ext} ({route.engine_name})"],
        duration_seconds=round(time.monotonic() - started, 4),
        source_size_bytes=source_path.stat().st_size if source_path.is_file() else 0,
        output_size_bytes=target_path.stat().st_size if target_path.is_file() else 0,
        warnings=warnings,
        metadata=metadata,
    )


class PdfOpsAdapter(BaseAdapter):
    """Adapter for PDF, XPS, OXPS, and Ghostscript PS/EPS bridges."""

    name = "pdf_ops"
    display_name = "PDF & Fixed-Layout Engine"
    description = "PDF, XPS, and OXPS inspection, lossless optimization, extraction, and vector/raster rendering."
    supported_categories = (FormatCategory.DOCUMENT,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension="pdf",
                name="Portable Document Format (PDF)",
                category=FormatCategory.DOCUMENT,
                mime_types=("application/pdf",),
                description="Fixed-layout vector document supporting embedded fonts, bookmarks, hyperlinks, and encryption.",
                supports_multipage=True,
                supports_fonts=True,
                supports_encryption=True,
                lossless_capable=True,
                capabilities=("page_range", "password", "pdfa", "embed_fonts", "dpi"),
            ),
            FormatSpec(
                extension="xps",
                name="XML Paper Specification (XPS)",
                category=FormatCategory.DOCUMENT,
                mime_types=("application/vnd.ms-xpsdocument",),
                description="Microsoft fixed-layout XML document specification.",
                can_write=False,
                supports_multipage=True,
                supports_fonts=True,
                capabilities=("page_range", "dpi"),
            ),
            FormatSpec(
                extension="oxps",
                name="OpenXPS Document",
                category=FormatCategory.DOCUMENT,
                mime_types=("application/oxps",),
                description="ECMA-388 Open XML Paper Specification fixed-layout document.",
                can_write=False,
                supports_multipage=True,
                supports_fonts=True,
                capabilities=("page_range", "dpi"),
            ),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = [
            ConversionRoute(
                source_ext="pdf",
                target_ext="pdf",
                adapter_name=self.name,
                engine_name="pikepdf",
                fidelity=FidelityLevel.LOSSLESS,
                cost=0.5,
                priority=150,
                notes="Lossless PDF optimization, page-range extraction, metadata preservation, or PDF/A via Ghostscript.",
                required_engine="pikepdf",
                supports_objectives=(
                    ConversionObjective.PRESERVE_VISUAL,
                    ConversionObjective.SMALLEST_LOSSLESS,
                    ConversionObjective.PRINT_READY,
                ),
                preserves=("layout", "fonts", "vectors", "bookmarks", "hyperlinks", "metadata"),
            ),
        ]

        for src in ("xps", "oxps"):
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext="pdf",
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.0,
                    priority=130,
                    notes=f"Convert {src.upper()} fixed-layout pages to PDF via PyMuPDF.",
                    required_engine="pymupdf",
                    supports_objectives=(
                        ConversionObjective.PRESERVE_VISUAL,
                        ConversionObjective.PRINT_READY,
                        ConversionObjective.WEB_READY,
                    ),
                    preserves=("layout", "page_dimensions", "text", "vectors", "metadata"),
                )
            )

        for src in ("pdf", "xps", "oxps"):
            for dst, fid, notes in (
                ("txt", FidelityLevel.LOSSY, "Extract plain text preserving reading order."),
                ("md", FidelityLevel.HIGH_FIDELITY, "Extract structured Markdown with inferred headings and links."),
                ("html", FidelityLevel.HIGH_FIDELITY, "Export semantic HTML preserving text, styling, and layout."),
                ("xhtml", FidelityLevel.HIGH_FIDELITY, "Export well-formed XHTML preserving text and styling."),
                ("xml", FidelityLevel.HIGH_FIDELITY, "Export structured XML page/block representation."),
            ):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="pymupdf",
                        fidelity=fid,
                        cost=1.2 if fid == FidelityLevel.HIGH_FIDELITY else 1.8,
                        priority=120,
                        notes=notes,
                        warnings=(("Fixed-page positioning and embedded fonts are not preserved in plain text/Markdown.",) if fid == FidelityLevel.LOSSY else ()),
                        required_engine="pymupdf",
                        supports_objectives=(
                            ConversionObjective.EXTRACT_CONTENT,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.PRESERVE_EDITABLE,
                        ),
                        preserves=("text", "metadata"),
                    )
                )

            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext="svg",
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.1,
                    priority=125,
                    notes="Export vector SVG per page preserving paths and text.",
                    required_engine="pymupdf",
                    supports_objectives=(ConversionObjective.PRESERVE_VISUAL, ConversionObjective.PRESERVE_EDITABLE),
                    preserves=("vectors", "page_dimensions", "text"),
                )
            )

            for img_ext in ("png", "jpg", "tiff", "webp", "bmp"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=img_ext,
                        adapter_name=self.name,
                        engine_name="pymupdf",
                        fidelity=FidelityLevel.LOSSY,
                        cost=2.2,
                        priority=90,
                        notes=f"Rasterize {src.upper()} pages to {img_ext.upper()} at configured DPI.",
                        warnings=("Rasterizes vector text and graphics into pixels; text is no longer selectable.",),
                        required_engine="pymupdf",
                        supports_objectives=(ConversionObjective.PRESERVE_VISUAL,),
                        preserves=("visual_appearance", "page_dimensions"),
                        drops=("editable_text", "vector_paths", "selectable_text", "hyperlinks"),
                    )
                )

            for doc_dst in ("docx", "odt", "rtf"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=doc_dst,
                        adapter_name=self.name,
                        engine_name="pymupdf+python-docx",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.6,
                        priority=110,
                        notes=f"Reconstruct editable .{doc_dst} from {src.upper()} text blocks, headings, images, and metadata.",
                        required_engine="pymupdf",
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE,),
                        preserves=("text", "headings", "images", "metadata", "page_dimensions"),
                    )
                )

        # Ghostscript PS/EPS <-> PDF (FormatSpec for ps/eps owned by media-eng)
        for src, dst in (("ps", "pdf"), ("eps", "pdf"), ("pdf", "ps"), ("pdf", "eps")):
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="ghostscript",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.4,
                    priority=120,
                    notes=f"Vector-preserving {src.upper()} to {dst.upper()} via Ghostscript.",
                    required_engine="ghostscript",
                    supports_objectives=(ConversionObjective.PRESERVE_VISUAL, ConversionObjective.PRINT_READY),
                    preserves=("vectors", "fonts", "page_dimensions"),
                )
            )

        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if not _matches_ext(self, path, base_inspection):
            return base_inspection
        return inspect_pdf_like(path, base_inspection)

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
        started = time.monotonic()
        work_dir.mkdir(parents=True, exist_ok=True)
        src = route.source_ext
        dst = route.target_ext
        try:
            if src == "pdf" and dst == "pdf":
                warns, meta = convert_pdf_to_pdf(
                    source_path,
                    target_path,
                    options,
                    work_dir,
                    ghostscript_exe=_get_executable("ghostscript"),
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                )
                return _success_result(source_path, target_path, route, started, warns, meta)

            if src in {"xps", "oxps"} and dst == "pdf":
                warns, meta = convert_xps_to_pdf(
                    source_path, target_path, options, progress_cb=progress_cb, cancel_event=cancel_event
                )
                return _success_result(source_path, target_path, route, started, warns, meta)

            if src in {"ps", "eps"} or dst in {"ps", "eps"}:
                gs_exe = _get_executable("ghostscript")
                if gs_exe is None:
                    raise RuntimeError("Ghostscript executable is not available.")
                warns, meta = convert_ps_eps_via_ghostscript(
                    source_path, target_path, src, dst, options, work_dir, gs_exe, progress_cb=progress_cb, cancel_event=cancel_event
                )
                return _success_result(source_path, target_path, route, started, warns, meta)

            if dst in {"txt", "md", "html", "xhtml", "xml"}:
                warns, meta = extract_pdf_like_text(
                    source_path, target_path, dst, options, progress_cb=progress_cb, cancel_event=cancel_event
                )
                return _success_result(source_path, target_path, route, started, warns, meta)

            if dst in {"svg", "png", "jpg", "tiff", "webp", "bmp"}:
                warns, extra, meta = render_pdf_like_to_image_or_svg(
                    source_path, target_path, dst, options, work_dir, progress_cb=progress_cb, cancel_event=cancel_event
                )
                return _success_result(source_path, target_path, route, started, warns, meta, additional_outputs=extra)

            if dst in {"docx", "odt", "rtf"}:
                warns, meta = convert_document(
                    source_path, target_path, src, dst, options, work_dir, progress_cb=progress_cb, cancel_event=cancel_event
                )
                return _success_result(source_path, target_path, route, started, warns, meta)

            raise RuntimeError(f"Unsupported PdfOps route: {src} -> {dst}")
        except Exception as exc:
            return _failure_result(source_path, target_path, route, started, exc)

    def verify(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
    ) -> VerificationReport | None:
        if not target_path.is_file() or target_path.stat().st_size == 0:
            return VerificationReport(passed=False, output_exists=target_path.is_file(), errors=["Output file missing or empty."])
        checks: list[VerificationCheck] = []
        if route.target_ext == "pdf":
            try:
                with pymupdf.open(str(target_path)) as doc:
                    checks.append(
                        VerificationCheck(
                            name="pdf_readable_pages",
                            passed=doc.page_count > 0,
                            expected=">= 1 page",
                            actual=doc.page_count,
                            message=f"Output PDF has {doc.page_count} page(s).",
                        )
                    )
            except Exception as exc:
                checks.append(VerificationCheck(name="pdf_readable_pages", passed=False, message=str(exc)))
        passed = all(c.passed for c in checks) if checks else True
        return VerificationReport(
            passed=passed,
            output_exists=True,
            output_size_bytes=target_path.stat().st_size,
            checks=checks,
        )


class DocumentsAdapter(BaseAdapter):
    """Adapter for Word, OpenDocument Text, RTF, Plain Text, Markup, and Source Code."""

    name = "documents"
    display_name = "Documents & Markup Engine"
    description = "Word, ODT, RTF, Markdown, HTML/XHTML, XML, LaTeX, RST, AsciiDoc, and Python code conversions."
    supported_categories = (FormatCategory.DOCUMENT,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec("docx", "Microsoft Word Document (DOCX)", FormatCategory.DOCUMENT, ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",), supports_multipage=True, supports_fonts=True, lossless_capable=True, is_container=True),
            FormatSpec("docm", "Microsoft Word Macro-Enabled Document (DOCM)", FormatCategory.DOCUMENT, ("application/vnd.ms-word.document.macroEnabled.12",), can_write=False, supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("dotx", "Microsoft Word Template (DOTX)", FormatCategory.DOCUMENT, ("application/vnd.openxmlformats-officedocument.wordprocessingml.template",), supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("dotm", "Microsoft Word Macro-Enabled Template (DOTM)", FormatCategory.DOCUMENT, ("application/vnd.ms-word.template.macroEnabled.12",), can_write=False, supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("doc", "Legacy Microsoft Word Binary (DOC)", FormatCategory.DOCUMENT, ("application/msword",), can_write=False, supports_multipage=True, supports_fonts=True),
            FormatSpec("dot", "Legacy Microsoft Word Template (DOT)", FormatCategory.DOCUMENT, ("application/msword",), can_write=False, supports_multipage=True, supports_fonts=True),
            FormatSpec("odt", "OpenDocument Text (ODT)", FormatCategory.DOCUMENT, ("application/vnd.oasis.opendocument.text",), supports_multipage=True, supports_fonts=True, lossless_capable=True, is_container=True),
            FormatSpec("ott", "OpenDocument Text Template (OTT)", FormatCategory.DOCUMENT, ("application/vnd.oasis.opendocument.text-template",), supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("rtf", "Rich Text Format (RTF)", FormatCategory.DOCUMENT, ("application/rtf", "text/rtf"), supports_multipage=True, supports_fonts=True),
            FormatSpec("txt", "Plain Text (TXT)", FormatCategory.DOCUMENT, ("text/plain",), supports_metadata=False),
            FormatSpec("md", "Markdown (MD)", FormatCategory.DOCUMENT, ("text/markdown",), aliases=("markdown",), supports_metadata=False),
            FormatSpec("html", "HyperText Markup Language (HTML)", FormatCategory.DOCUMENT, ("text/html",), aliases=("htm",)),
            FormatSpec("xhtml", "Extensible HTML (XHTML)", FormatCategory.DOCUMENT, ("application/xhtml+xml",)),
            FormatSpec("xml", "Extensible Markup Language (XML)", FormatCategory.DOCUMENT, ("application/xml", "text/xml")),
            FormatSpec("tex", "LaTeX Document (TEX)", FormatCategory.DOCUMENT, ("application/x-tex", "text/x-tex"), aliases=("latex",)),
            FormatSpec("rst", "reStructuredText (RST)", FormatCategory.DOCUMENT, ("text/x-rst",)),
            FormatSpec("adoc", "AsciiDoc Document (ADOC)", FormatCategory.DOCUMENT, ("text/asciidoc",), aliases=("asciidoc",)),
            FormatSpec("py", "Python Source Document (PY)", FormatCategory.DOCUMENT, ("text/x-python",), can_write=False),
            FormatSpec("wpd", "WordPerfect Document (WPD)", FormatCategory.DOCUMENT, ("application/vnd.wordperfect",), can_write=False, supports_multipage=True),
            FormatSpec("wps", "Microsoft Works Document (WPS)", FormatCategory.DOCUMENT, ("application/vnd.ms-works",), can_write=False, supports_multipage=True),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        pure_sources = ("docx", "docm", "dotx", "dotm", "odt", "ott", "rtf", "txt", "md", "html", "xhtml", "xml", "tex", "rst", "adoc")
        pure_targets = ("pdf", "docx", "dotx", "odt", "ott", "rtf", "html", "xhtml", "md", "txt", "xml", "tex", "rst", "adoc")

        req_map = {
            "docx": "python-docx",
            "docm": "python-docx",
            "dotx": "python-docx",
            "dotm": "python-docx",
            "odt": "odfpy",
            "ott": "odfpy",
            "rtf": "striprtf",
            "md": "markdown",
            "html": "beautifulsoup4",
            "xhtml": "beautifulsoup4",
            "xml": "lxml",
            "txt": "python-stdlib",
            "tex": "python-stdlib",
            "rst": "python-stdlib",
            "adoc": "python-stdlib",
        }

        for src in pure_sources:
            for dst in pure_targets:
                if src == dst:
                    continue
                if src in {"docm", "dotx", "dotm"} and dst == "docx":
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 140
                elif dst == "txt":
                    fid = FidelityLevel.LOSSY
                    prio = 95
                elif src == "txt" and dst in {"md", "html", "xhtml", "pdf", "docx", "odt", "rtf", "tex", "rst", "adoc"}:
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 115
                elif {src, dst} <= {"html", "xhtml"}:
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 135
                elif dst == "pdf":
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 125
                else:
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 110

                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req_map.get(src, "python-stdlib"),
                        fidelity=fid,
                        cost=1.0 if fid == FidelityLevel.HIGH_FIDELITY else 1.8,
                        priority=prio,
                        notes=f"Convert .{src} to .{dst} offline via pure-Python document engine.",
                        warnings=(("Formatting and layout are stripped in plain text output.",) if dst == "txt" else ()),
                        required_engine=req_map.get(src),
                        supports_objectives=(
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.PRESERVE_EDITABLE,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("text", "headings", "tables", "links", "metadata") if dst != "txt" else ("text",),
                    )
                )

        # Python source code rendering
        for dst in ("html", "xhtml", "pdf", "md", "txt", "rtf", "docx"):
            routes.append(
                ConversionRoute(
                    source_ext="py",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="pygments",
                    fidelity=FidelityLevel.HIGH_FIDELITY if dst != "txt" else FidelityLevel.LOSSLESS,
                    cost=1.0,
                    priority=120,
                    notes=f"Syntax-highlighted Python source export to .{dst}.",
                    required_engine="pymupdf" if dst == "pdf" else "python-stdlib",
                    supports_objectives=(ConversionObjective.WEB_READY, ConversionObjective.PRINT_READY, ConversionObjective.EXTRACT_CONTENT),
                    preserves=("source_code", "syntax_highlighting") if dst in {"html", "xhtml", "pdf"} else ("source_code",),
                )
            )

        # Legacy DOC / DOT: LibreOffice preferred (HIGH_FIDELITY), pure-Python OLE2 fallback (PARTIAL)
        for src in ("doc", "dot"):
            for dst in ("docx", "odt", "pdf", "rtf", "html", "txt", "md"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="libreoffice",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.0,
                        priority=140,
                        notes=f"Full legacy .{src} conversion via LibreOffice.",
                        required_engine="libreoffice",
                        supports_objectives=(ConversionObjective.PRESERVE_VISUAL, ConversionObjective.PRESERVE_EDITABLE),
                        preserves=("text", "layout", "tables", "styles", "metadata"),
                    )
                )
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ole2_pure_python",
                        fidelity=FidelityLevel.PARTIAL,
                        cost=2.5,
                        priority=60,
                        notes=f"Pure-Python OLE2 text extraction fallback for .{src} when LibreOffice is absent.",
                        warnings=("Legacy binary formatting/tables may be lost without LibreOffice.",),
                        required_engine="python-stdlib",
                        supports_objectives=(ConversionObjective.EXTRACT_CONTENT,),
                        preserves=("text",),
                        drops=("complex_layout", "embedded_objects"),
                    )
                )

        # WPD / WPS via LibreOffice
        for src in ("wpd", "wps"):
            for dst in ("docx", "odt", "pdf", "rtf", "html", "txt"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="libreoffice",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=120,
                        notes=f"Convert legacy .{src} document via LibreOffice.",
                        required_engine="libreoffice",
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.PRESERVE_VISUAL),
                        preserves=("text", "layout", "metadata"),
                    )
                )

        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if not _matches_ext(self, path, base_inspection):
            return base_inspection
        return inspect_document_file(path, base_inspection)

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
        started = time.monotonic()
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            lo_exe = _get_executable("libreoffice") if route.engine_name == "libreoffice" else None
            pandoc_exe = _get_executable("pandoc") if route.engine_name == "pandoc" else None
            if route.engine_name == "libreoffice" and lo_exe is None:
                raise RuntimeError("LibreOffice executable not available.")
            if route.engine_name == "pandoc" and pandoc_exe is None:
                raise RuntimeError("Pandoc executable not available.")

            if route.engine_name == "libreoffice" and lo_exe is not None:
                warns, meta = convert_via_libreoffice(
                    source_path, target_path, route.target_ext, options, work_dir, lo_exe, cancel_event=cancel_event
                )
            elif route.engine_name == "pandoc" and pandoc_exe is not None:
                warns, meta = convert_via_pandoc(
                    source_path, target_path, route.source_ext, route.target_ext, options, work_dir, pandoc_exe, cancel_event=cancel_event
                )
            else:
                warns, meta = convert_document(
                    source_path,
                    target_path,
                    route.source_ext,
                    route.target_ext,
                    options,
                    work_dir,
                    libreoffice_exe=lo_exe,
                    pandoc_exe=pandoc_exe,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                )
            return _success_result(source_path, target_path, route, started, warns, meta)
        except Exception as exc:
            return _failure_result(source_path, target_path, route, started, exc)


class SpreadsheetsAdapter(BaseAdapter):
    """Adapter for Excel, OpenDocument Spreadsheets, CSV/TSV, DIF, SYLK, DBF, PRN."""

    name = "spreadsheets"
    display_name = "Spreadsheets & Tabular Engine"
    description = "Excel, ODS/FODS, CSV/TSV, DIF, SYLK, dBase DBF, and fixed-width PRN conversions."
    supported_categories = (FormatCategory.SPREADSHEET,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec("xlsx", "Microsoft Excel Workbook (XLSX)", FormatCategory.SPREADSHEET, ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("xlsm", "Microsoft Excel Macro-Enabled Workbook (XLSM)", FormatCategory.SPREADSHEET, ("application/vnd.ms-excel.sheet.macroEnabled.12",), can_write=False, supports_multipage=True, is_container=True),
            FormatSpec("xltx", "Microsoft Excel Template (XLTX)", FormatCategory.SPREADSHEET, ("application/vnd.openxmlformats-officedocument.spreadsheetml.template",), supports_multipage=True, is_container=True),
            FormatSpec("xltm", "Microsoft Excel Macro-Enabled Template (XLTM)", FormatCategory.SPREADSHEET, ("application/vnd.ms-excel.template.macroEnabled.12",), can_write=False, supports_multipage=True, is_container=True),
            FormatSpec("xls", "Legacy Microsoft Excel Workbook (XLS)", FormatCategory.SPREADSHEET, ("application/vnd.ms-excel",), supports_multipage=True),
            FormatSpec("xlt", "Legacy Microsoft Excel Template (XLT)", FormatCategory.SPREADSHEET, ("application/vnd.ms-excel",), supports_multipage=True),
            FormatSpec("xlsb", "Microsoft Excel Binary Workbook (XLSB)", FormatCategory.SPREADSHEET, ("application/vnd.ms-excel.sheet.binary.macroEnabled.12",), can_write=False, supports_multipage=True),
            FormatSpec("ods", "OpenDocument Spreadsheet (ODS)", FormatCategory.SPREADSHEET, ("application/vnd.oasis.opendocument.spreadsheet",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("ots", "OpenDocument Spreadsheet Template (OTS)", FormatCategory.SPREADSHEET, ("application/vnd.oasis.opendocument.spreadsheet-template",), supports_multipage=True, is_container=True),
            FormatSpec("fods", "Flat XML OpenDocument Spreadsheet (FODS)", FormatCategory.SPREADSHEET, ("application/vnd.oasis.opendocument.spreadsheet-flat-xml",), supports_multipage=True),
            FormatSpec("csv", "Comma-Separated Values (CSV)", FormatCategory.SPREADSHEET, ("text/csv",), supports_metadata=False, lossless_capable=True),
            FormatSpec("tsv", "Tab-Separated Values (TSV)", FormatCategory.SPREADSHEET, ("text/tab-separated-values",), supports_metadata=False, lossless_capable=True),
            FormatSpec("dif", "Data Interchange Format (DIF)", FormatCategory.SPREADSHEET, ("application/x-dif",), supports_metadata=False),
            FormatSpec("sylk", "Symbolic Link Spreadsheet (SYLK)", FormatCategory.SPREADSHEET, ("text/spreadsheet",), aliases=("slk",), supports_metadata=False),
            FormatSpec("dbf", "dBase Database Table (DBF)", FormatCategory.SPREADSHEET, ("application/x-dbf",), supports_metadata=False),
            FormatSpec("prn", "Formatted Space-Padded Text (PRN)", FormatCategory.SPREADSHEET, ("text/plain",), supports_metadata=False),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        pure_sources = ("xlsx", "xlsm", "xltx", "xltm", "xls", "xlt", "ods", "ots", "fods", "csv", "tsv", "dif", "sylk", "dbf", "prn")
        pure_targets = ("xlsx", "xltx", "xls", "xlt", "ods", "ots", "fods", "csv", "tsv", "dif", "sylk", "dbf", "prn", "html", "xhtml", "md", "txt", "xml", "pdf")

        req_map = {
            "xlsx": "openpyxl",
            "xlsm": "openpyxl",
            "xltx": "openpyxl",
            "xltm": "openpyxl",
            "xls": "xlrd",
            "xlt": "xlrd",
            "ods": "odfpy",
            "ots": "odfpy",
            "fods": "lxml",
            "csv": "python-stdlib",
            "tsv": "python-stdlib",
            "dif": "python-stdlib",
            "sylk": "python-stdlib",
            "dbf": "python-stdlib",
            "prn": "python-stdlib",
        }

        multi_sheet_src = {"xlsx", "xlsm", "xltx", "xltm", "xls", "xlt", "ods", "ots", "fods"}
        flat_dst = {"csv", "tsv", "dif", "sylk", "dbf", "prn"}

        for src in pure_sources:
            for dst in pure_targets:
                if src == dst:
                    continue
                if {src, dst} <= {"csv", "tsv"}:
                    fid = FidelityLevel.LOSSLESS
                    prio = 150
                elif src in {"xlsm", "xltx", "xltm"} and dst == "xlsx":
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 145
                elif src in multi_sheet_src and dst in flat_dst:
                    fid = FidelityLevel.LOSSY
                    prio = 100
                elif dst in {"txt", "prn"}:
                    fid = FidelityLevel.LOSSY
                    prio = 90
                else:
                    fid = FidelityLevel.HIGH_FIDELITY
                    prio = 115

                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req_map[src],
                        fidelity=fid,
                        cost=0.8 if fid == FidelityLevel.LOSSLESS else (1.1 if fid == FidelityLevel.HIGH_FIDELITY else 1.7),
                        priority=prio,
                        notes=f"Convert .{src} to .{dst} preserving cell values and structure.",
                        warnings=(("Multi-sheet workbooks export only the first/selected sheet to flat tabular formats.",) if (src in multi_sheet_src and dst in flat_dst) else ()),
                        required_engine=req_map[src],
                        supports_objectives=(
                            ConversionObjective.PRESERVE_EDITABLE,
                            ConversionObjective.EXTRACT_CONTENT,
                            ConversionObjective.STANDARDIZE_BATCH,
                            ConversionObjective.WEB_READY,
                        ),
                        preserves=("cell_values", "headers", "sheets") if dst not in flat_dst else ("cell_values", "headers"),
                    )
                )

        for dst in ("xlsx", "ods", "csv", "tsv", "html", "pdf"):
            routes.append(
                ConversionRoute(
                    source_ext="xlsb",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="libreoffice",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    cost=1.2,
                    priority=120,
                    notes=f"Convert Excel Binary Workbook (.xlsb) to .{dst} via LibreOffice.",
                    required_engine="libreoffice",
                    supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.EXTRACT_CONTENT),
                    preserves=("sheets", "cell_values", "formulas"),
                )
            )

        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if not _matches_ext(self, path, base_inspection):
            return base_inspection
        return inspect_spreadsheet_file(path, base_inspection)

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
        started = time.monotonic()
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            lo_exe = _get_executable("libreoffice") if route.engine_name == "libreoffice" else None
            if route.engine_name == "libreoffice" and lo_exe is None:
                raise RuntimeError("LibreOffice executable not available.")
            warns, meta = convert_spreadsheet(
                source_path,
                target_path,
                route.source_ext,
                route.target_ext,
                options,
                work_dir,
                libreoffice_exe=lo_exe,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return _success_result(source_path, target_path, route, started, warns, meta)
        except Exception as exc:
            return _failure_result(source_path, target_path, route, started, exc)


class PresentationsAdapter(BaseAdapter):
    """Adapter for PowerPoint and OpenDocument Presentation formats."""

    name = "presentations"
    display_name = "Presentations Engine"
    description = "PowerPoint (PPTX/PPTM/PPSX/POTX/PPT/PPS/POT) and OpenDocument Presentation (ODP/OTP) conversions."
    supported_categories = (FormatCategory.PRESENTATION,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec("pptx", "Microsoft PowerPoint Presentation (PPTX)", FormatCategory.PRESENTATION, ("application/vnd.openxmlformats-officedocument.presentationml.presentation",), supports_multipage=True, supports_fonts=True, lossless_capable=True, is_container=True),
            FormatSpec("pptm", "PowerPoint Macro-Enabled Presentation (PPTM)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint.presentation.macroEnabled.12",), can_write=False, supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("ppsx", "PowerPoint Slide Show (PPSX)", FormatCategory.PRESENTATION, ("application/vnd.openxmlformats-officedocument.presentationml.slideshow",), supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("ppsm", "PowerPoint Macro-Enabled Slide Show (PPSM)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint.slideshow.macroEnabled.12",), can_write=False, supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("potx", "PowerPoint Template (POTX)", FormatCategory.PRESENTATION, ("application/vnd.openxmlformats-officedocument.presentationml.template",), supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("potm", "PowerPoint Macro-Enabled Template (POTM)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint.template.macroEnabled.12",), can_write=False, supports_multipage=True, supports_fonts=True, is_container=True),
            FormatSpec("ppt", "Legacy Microsoft PowerPoint (PPT)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint",), can_write=False, supports_multipage=True, supports_fonts=True),
            FormatSpec("pps", "Legacy PowerPoint Slide Show (PPS)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint",), can_write=False, supports_multipage=True, supports_fonts=True),
            FormatSpec("pot", "Legacy PowerPoint Template (POT)", FormatCategory.PRESENTATION, ("application/vnd.ms-powerpoint",), can_write=False, supports_multipage=True, supports_fonts=True),
            FormatSpec("odp", "OpenDocument Presentation (ODP)", FormatCategory.PRESENTATION, ("application/vnd.oasis.opendocument.presentation",), supports_multipage=True, supports_fonts=True, lossless_capable=True, is_container=True),
            FormatSpec("otp", "OpenDocument Presentation Template (OTP)", FormatCategory.PRESENTATION, ("application/vnd.oasis.opendocument.presentation-template",), supports_multipage=True, supports_fonts=True, is_container=True),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        pure_sources = ("pptx", "pptm", "ppsx", "ppsm", "potx", "potm", "odp", "otp")
        pure_targets = ("pdf", "pptx", "ppsx", "potx", "odp", "otp", "html", "xhtml", "md", "txt", "docx", "png", "jpg")

        for src in pure_sources:
            req = "odfpy" if src in {"odp", "otp"} else "python-pptx"
            for dst in pure_targets:
                if src == dst:
                    continue
                if dst in {"png", "jpg"}:
                    fid = FidelityLevel.LOSSY
                    warns = ("Rasterizes slides to images; text and vector graphics are flattened.",)
                    prio = 85
                elif dst == "txt":
                    fid = FidelityLevel.LOSSY
                    warns = ("Plain text export drops slide layout and images.",)
                    prio = 90
                elif src in {"pptm", "ppsx", "ppsm", "potx", "potm"} and dst == "pptx":
                    fid = FidelityLevel.HIGH_FIDELITY
                    warns = ()
                    prio = 145
                else:
                    fid = FidelityLevel.HIGH_FIDELITY
                    warns = ()
                    prio = 120

                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=fid,
                        cost=1.1 if fid == FidelityLevel.HIGH_FIDELITY else 2.0,
                        priority=prio,
                        notes=f"Convert .{src} presentation to .{dst}.",
                        warnings=warns,
                        required_engine=req,
                        supports_objectives=(
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.PRESERVE_EDITABLE,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("slides", "text", "tables", "speaker_notes", "metadata") if dst != "txt" else ("text",),
                    )
                )

        for src in ("ppt", "pps", "pot"):
            for dst in ("pptx", "odp", "pdf", "html", "txt", "md"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="libreoffice",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.0,
                        priority=140,
                        notes=f"Convert legacy .{src} presentation via LibreOffice.",
                        required_engine="libreoffice",
                        supports_objectives=(ConversionObjective.PRESERVE_VISUAL, ConversionObjective.PRESERVE_EDITABLE),
                        preserves=("slides", "layout", "images", "text", "metadata"),
                    )
                )
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="ole2_pure_python",
                        fidelity=FidelityLevel.PARTIAL,
                        cost=2.6,
                        priority=55,
                        notes=f"Pure-Python OLE2 text record fallback for .{src} when LibreOffice is absent.",
                        warnings=("Legacy binary slide layout/images are not reconstructed without LibreOffice.",),
                        required_engine="python-stdlib",
                        supports_objectives=(ConversionObjective.EXTRACT_CONTENT,),
                        preserves=("text",),
                        drops=("slide_layout", "embedded_images"),
                    )
                )

        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if not _matches_ext(self, path, base_inspection):
            return base_inspection
        return inspect_presentation_file(path, base_inspection)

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
        started = time.monotonic()
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            lo_exe = _get_executable("libreoffice") if route.engine_name == "libreoffice" else None
            if route.engine_name == "libreoffice" and lo_exe is None:
                raise RuntimeError("LibreOffice executable not available.")
            warns, extra, meta = convert_presentation(
                source_path,
                target_path,
                route.source_ext,
                route.target_ext,
                options,
                work_dir,
                libreoffice_exe=lo_exe,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return _success_result(source_path, target_path, route, started, warns, meta, additional_outputs=extra)
        except Exception as exc:
            return _failure_result(source_path, target_path, route, started, exc)


class EbooksAdapter(BaseAdapter):
    """Adapter for Ebooks (EPUB, FB2, FB3, MOBI, AZW, AZW3, CHM) and Comics (CBZ, CBR, CBT, CBC)."""

    name = "ebooks"
    display_name = "Ebooks & Comics Engine"
    description = "EPUB/EPUB3, FictionBook FB2/FB3, Comic CBZ/CBR/CBT/CBC, and Calibre MOBI/AZW/AZW3/CHM."
    supported_categories = (FormatCategory.EBOOK,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec("epub", "Electronic Publication (EPUB/EPUB3)", FormatCategory.EBOOK, ("application/epub+zip",), aliases=("epub3",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("fb2", "FictionBook 2.0 (FB2)", FormatCategory.EBOOK, ("application/x-fictionbook+xml",), supports_multipage=True, lossless_capable=True),
            FormatSpec("fb3", "FictionBook 3.0 (FB3)", FormatCategory.EBOOK, ("application/x-fb3+zip",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("cbz", "Comic Book ZIP Archive (CBZ)", FormatCategory.EBOOK, ("application/vnd.comicbook+zip",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("cbt", "Comic Book TAR Archive (CBT)", FormatCategory.EBOOK, ("application/x-cbt",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("cbc", "Comic Book Collection (CBC)", FormatCategory.EBOOK, ("application/x-cbc",), supports_multipage=True, lossless_capable=True, is_container=True),
            FormatSpec("cbr", "Comic Book RAR Archive (CBR)", FormatCategory.EBOOK, ("application/vnd.comicbook-rar",), can_write=False, supports_multipage=True, is_container=True),
            FormatSpec("mobi", "Mobipocket Ebook (MOBI)", FormatCategory.EBOOK, ("application/x-mobipocket-ebook",), supports_multipage=True),
            FormatSpec("azw", "Amazon Kindle Ebook (AZW)", FormatCategory.EBOOK, ("application/vnd.amazon.ebook",), can_write=False, supports_multipage=True),
            FormatSpec("azw3", "Amazon Kindle KF8 Ebook (AZW3)", FormatCategory.EBOOK, ("application/vnd.amazon.mobi8-ebook",), supports_multipage=True),
            FormatSpec("chm", "Microsoft Compiled HTML Help (CHM)", FormatCategory.EBOOK, ("application/vnd.ms-htmlhelp",), can_write=False, supports_multipage=True),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []

        # Reflowable pure-Python ebooks
        ebook_srcs = ("epub", "fb2", "fb3")
        ebook_dsts = ("epub", "fb2", "fb3", "pdf", "html", "xhtml", "md", "txt", "docx", "odt", "rtf")
        for src in ebook_srcs:
            req = "ebooklib" if src == "epub" else "lxml"
            for dst in ebook_dsts:
                if src == dst:
                    continue
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY if dst != "txt" else FidelityLevel.LOSSY,
                        cost=1.1,
                        priority=120,
                        notes=f"Convert .{src} ebook to .{dst}.",
                        required_engine=req,
                        supports_objectives=(
                            ConversionObjective.PRESERVE_EDITABLE,
                            ConversionObjective.PRESERVE_VISUAL,
                            ConversionObjective.WEB_READY,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("chapters", "text", "metadata") if dst != "txt" else ("text",),
                    )
                )

        # Document -> Ebook routes
        for doc_src in ("html", "md", "txt", "docx", "odt", "pdf"):
            for eb_dst in ("epub", "fb2", "fb3"):
                routes.append(
                    ConversionRoute(
                        source_ext=doc_src,
                        target_ext=eb_dst,
                        adapter_name=self.name,
                        engine_name="ebooklib" if eb_dst == "epub" else "lxml",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=115,
                        notes=f"Package .{doc_src} document into .{eb_dst} ebook.",
                        required_engine="ebooklib" if eb_dst == "epub" else "python-stdlib",
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.WEB_READY),
                        preserves=("chapters", "text", "metadata"),
                    )
                )

        # Comic archives (CBZ/CBT/CBC + CBR via 7z + PDF -> CBZ/CBT/CBC)
        for src in ("cbz", "cbt", "cbc"):
            for dst in ("cbz", "cbt", "cbc", "pdf", "epub", "html"):
                if src == dst:
                    continue
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="archive_safe+pymupdf",
                        fidelity=FidelityLevel.LOSSLESS if dst in {"cbz", "cbt", "cbc"} else FidelityLevel.HIGH_FIDELITY,
                        cost=0.9 if dst in {"cbz", "cbt", "cbc"} else 1.2,
                        priority=130,
                        notes=f"Safe comic archive conversion .{src} -> .{dst}.",
                        required_engine="pymupdf",
                        supports_objectives=(ConversionObjective.PRESERVE_VISUAL, ConversionObjective.SMALLEST_LOSSLESS),
                        preserves=("page_images", "page_order"),
                    )
                )

        for dst in ("cbz", "cbt", "cbc", "pdf", "epub", "html"):
            routes.append(
                ConversionRoute(
                    source_ext="cbr",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="7z",
                    fidelity=FidelityLevel.LOSSLESS if dst in {"cbz", "cbt", "cbc"} else FidelityLevel.HIGH_FIDELITY,
                    cost=1.1,
                    priority=125,
                    notes=f"Extract RAR comic archive (.cbr) via 7-Zip and package to .{dst}.",
                    required_engine="7z",
                    supports_objectives=(ConversionObjective.PRESERVE_VISUAL,),
                    preserves=("page_images", "page_order"),
                )
            )

        for comic_dst in ("cbz", "cbt", "cbc"):
            routes.append(
                ConversionRoute(
                    source_ext="pdf",
                    target_ext=comic_dst,
                    adapter_name=self.name,
                    engine_name="pymupdf",
                    fidelity=FidelityLevel.LOSSY,
                    cost=2.0,
                    priority=85,
                    notes=f"Render PDF pages as comic images inside .{comic_dst}.",
                    warnings=("PDF pages are rasterized into comic page images.",),
                    required_engine="pymupdf",
                    supports_objectives=(ConversionObjective.PRESERVE_VISUAL,),
                    preserves=("visual_appearance", "page_order"),
                    drops=("selectable_text", "vector_paths"),
                )
            )

        # Calibre-powered proprietary ebooks
        for src in ("mobi", "azw", "azw3", "chm"):
            for dst in ("epub", "pdf", "html", "txt", "fb2", "docx"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="calibre",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.2,
                        priority=120,
                        notes=f"Convert .{src} via Calibre ebook-convert.",
                        required_engine="calibre",
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.PRESERVE_VISUAL),
                        preserves=("chapters", "text", "metadata"),
                    )
                )

        for src in ("epub", "html", "txt", "pdf", "fb2"):
            for dst in ("mobi", "azw3"):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="calibre",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        cost=1.3,
                        priority=115,
                        notes=f"Package .{src} to .{dst} via Calibre ebook-convert.",
                        required_engine="calibre",
                        supports_objectives=(ConversionObjective.PRESERVE_VISUAL,),
                        preserves=("chapters", "text", "metadata"),
                    )
                )

        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if not _matches_ext(self, path, base_inspection):
            return base_inspection
        return inspect_ebook_file(path, base_inspection)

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
        started = time.monotonic()
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            calibre_exe = _get_executable("calibre") if route.engine_name == "calibre" else None
            seven_zip_exe = _get_executable("7z") if route.source_ext == "cbr" else None
            warns, meta = convert_ebook_or_comic(
                source_path,
                target_path,
                route.source_ext,
                route.target_ext,
                options,
                work_dir,
                calibre_exe=calibre_exe,
                seven_zip_exe=seven_zip_exe,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return _success_result(source_path, target_path, route, started, warns, meta)
        except Exception as exc:
            return _failure_result(source_path, target_path, route, started, exc)
