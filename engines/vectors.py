"""Vector graphics conversion and inspection engine (SVG, SVGZ, EPS, PS, DXF, EMF, WMF, PDF)."""

from __future__ import annotations

import gzip
import io
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable

import defusedxml.ElementTree as DefusedET
import pymupdf
from PIL import Image

from core.models import (
    ConversionOptions,
    ConversionResult,
    ConversionStatus,
    DangerousContentFlag,
    FidelityLevel,
    FileInspection,
    FormatCategory,
)
from engines.images import convert_image
from security.subprocess_safe import run_safe

ProgressCallback = Callable[[float, str], None]

try:
    from svglib.svglib import svg2rlg
    from reportlab.graphics import renderPDF, renderPS

    _HAS_SVGLIB = True
except Exception:
    _HAS_SVGLIB = False

try:
    import ezdxf
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import Configuration
    from ezdxf.addons.drawing.layout import Page, Units
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    from ezdxf.addons.drawing.svg import SVGBackend

    _HAS_EZDXF = True
except Exception:
    _HAS_EZDXF = False


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Vector conversion cancelled by user.")


def _emit(progress_cb: ProgressCallback | None, pct: float, msg: str) -> None:
    if progress_cb is not None:
        progress_cb(pct / 100.0 if pct > 1.0 else pct, msg)


def _read_svg_bytes(path: Path, ext: str) -> bytes:
    raw = path.read_bytes()
    if ext == "svgz" or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    return raw


def _parse_svg_length(val: str | None) -> float | None:
    if not val:
        return None
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(px|pt|mm|cm|in)?\s*$", val)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "px"
    scale = {"px": 1.0, "pt": 96.0 / 72.0, "in": 96.0, "cm": 96.0 / 2.54, "mm": 96.0 / 25.4}
    return num * scale.get(unit, 1.0)


def inspect_vector(
    path: Path,
    ext: str,
    base_inspection: FileInspection | None = None,
) -> FileInspection:
    """Inspect SVG, SVGZ, EPS, PS, EMF, WMF safely."""
    insp = base_inspection or FileInspection(
        path=path,
        filename=path.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.VECTOR,
    )
    if base_inspection is None or insp.category == FormatCategory.OTHER:
        insp.category = FormatCategory.VECTOR
    ext_low = ext.lower().lstrip(".")

    try:
        if ext_low in ("svg", "svgz"):
            svg_bytes = _read_svg_bytes(path, ext_low)
            root = DefusedET.fromstring(svg_bytes)
            w = _parse_svg_length(root.attrib.get("width"))
            h = _parse_svg_length(root.attrib.get("height"))
            vb = root.attrib.get("viewBox")
            if (w is None or h is None) and vb:
                parts = re.split(r"[\s,]+", vb.strip())
                if len(parts) == 4:
                    try:
                        w = w or float(parts[2])
                        h = h or float(parts[3])
                    except ValueError:
                        pass
            if w and h:
                insp.dimensions = (int(round(w)), int(round(h)))
            insp.has_alpha = True
            insp.metadata["viewBox"] = vb or ""
            insp.metadata["element_count"] = sum(1 for _ in root.iter())

            # Active script check
            has_script = any(
                (elem.tag.lower().endswith("script"))
                or any(k.lower().startswith("on") for k in elem.attrib)
                for elem in root.iter()
            )
            if has_script:
                insp.dangerous_flags.append(
                    DangerousContentFlag(
                        category="svg_script",
                        severity="medium",
                        description="SVG contains <script> element or inline event handler.",
                    )
                )
            return insp

        if ext_low in ("eps", "ps"):
            head = path.read_bytes()[:8192].decode("latin-1", errors="replace")
            for line in head.splitlines():
                if line.startswith("%%BoundingBox:"):
                    parts = line.split(":", 1)[1].strip().split()
                    if len(parts) == 4 and all(p.lstrip("-").isdigit() for p in parts):
                        x0, y0, x1, y1 = (int(p) for p in parts)
                        insp.dimensions = (max(1, x1 - x0), max(1, y1 - y0))
                        insp.metadata["bounding_box"] = [x0, y0, x1, y1]
                elif line.startswith("%%Title:"):
                    insp.metadata["title"] = line.split(":", 1)[1].strip()
                elif line.startswith("%%Creator:"):
                    insp.metadata["creator"] = line.split(":", 1)[1].strip()
            return insp

        if ext_low in ("emf", "wmf") and sys.platform == "win32":
            with Image.open(path) as im:
                insp.dimensions = im.size
                insp.has_alpha = True
            return insp
    except Exception as exc:
        insp.warnings.append(f"Vector inspection warning: {exc}")

    return insp


def _render_dxf_to_svg(source_path: Path) -> bytes:
    if not _HAS_EZDXF:
        raise RuntimeError("ezdxf is required to convert DXF files.")
    doc = ezdxf.readfile(str(source_path))
    msp = doc.modelspace()
    ctx = RenderContext(doc)
    backend = SVGBackend()
    cfg = Configuration()
    Frontend(ctx, backend, config=cfg).draw_layout(msp, finalize=True)
    svg_str = backend.get_string(Page(0, 0, Units.mm))
    return svg_str.encode("utf-8")


def _render_dxf_to_pdf(source_path: Path) -> bytes:
    if not _HAS_EZDXF:
        raise RuntimeError("ezdxf is required to convert DXF files.")
    doc = ezdxf.readfile(str(source_path))
    msp = doc.modelspace()
    ctx = RenderContext(doc)
    backend = PyMuPdfBackend()
    cfg = Configuration()
    Frontend(ctx, backend, config=cfg).draw_layout(msp, finalize=True)
    return backend.get_pdf_bytes(Page(0, 0, Units.mm))


def _svg_bytes_to_pdf_bytes(svg_bytes: bytes) -> bytes:
    # Prefer PyMuPDF native SVG->PDF vector conversion
    doc = pymupdf.open(stream=svg_bytes, filetype="svg")
    try:
        return doc.convert_to_pdf()
    finally:
        doc.close()


def _svg_bytes_to_ps_bytes(svg_bytes: bytes) -> tuple[bytes, bool]:
    """Convert SVG bytes to EPS/PS vector bytes if svglib+reportlab succeeds.

    Returns (bytes, is_vector).
    """
    if _HAS_SVGLIB:
        # Validate XML safely via defusedxml before passing to svglib
        DefusedET.fromstring(svg_bytes)
        drawing = svg2rlg(io.BytesIO(svg_bytes))
        if drawing is not None:
            ps_bytes = renderPS.drawToString(drawing)
            if isinstance(ps_bytes, str):
                ps_bytes = ps_bytes.encode("latin-1", errors="replace")
            return ps_bytes, True
    return b"", False


def convert_vector(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    ffmpeg_exe: Path | None = None,
    ghostscript_exe: Path | None = None,
    inkscape_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> ConversionResult:
    """Convert vector graphics preserving vector paths whenever target is vector."""
    src_ext = source_ext.lower().lstrip(".")
    dst_ext = target_ext.lower().lstrip(".")
    warnings: list[str] = []
    _check_cancel(cancel_event)
    _emit(progress_cb, 10.0, f"Processing .{src_ext} vector")

    # 1. SVG <-> SVGZ (lossless gzip wrapper)
    if src_ext in ("svg", "svgz") and dst_ext in ("svg", "svgz"):
        svg_bytes = _read_svg_bytes(source_path, src_ext)
        # Validate XML safety
        DefusedET.fromstring(svg_bytes)
        if dst_ext == "svgz":
            target_path.write_bytes(gzip.compress(svg_bytes, compresslevel=9))
        else:
            target_path.write_bytes(svg_bytes)
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="vectors",
            engine_name="python-stdlib+defusedxml",
            fidelity=FidelityLevel.LOSSLESS,
            warnings=warnings,
        )

    # 2. DXF -> SVG / SVGZ / PDF / EPS / PS / Raster
    if src_ext == "dxf":
        _emit(progress_cb, 30.0, "Rendering DXF entities")
        if dst_ext in ("svg", "svgz"):
            svg_bytes = _render_dxf_to_svg(source_path)
            if dst_ext == "svgz":
                target_path.write_bytes(gzip.compress(svg_bytes, compresslevel=9))
            else:
                target_path.write_bytes(svg_bytes)
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="ezdxf",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )

        if dst_ext == "pdf":
            pdf_bytes = _render_dxf_to_pdf(source_path)
            target_path.write_bytes(pdf_bytes)
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="ezdxf+pymupdf",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )

        if dst_ext in ("eps", "ps"):
            svg_bytes = _render_dxf_to_svg(source_path)
            ps_bytes, is_vec = _svg_bytes_to_ps_bytes(svg_bytes)
            if is_vec:
                target_path.write_bytes(ps_bytes)
                _emit(progress_cb, 100.0, "Complete")
                return ConversionResult(
                    success=True,
                    status=ConversionStatus.COMPLETED,
                    source_path=source_path,
                    output_path=target_path,
                    source_ext=src_ext,
                    target_ext=dst_ext,
                    adapter_name="vectors",
                    engine_name="ezdxf+svglib+reportlab",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    warnings=warnings,
                )

        # DXF -> raster via PyMuPDF PDF render
        pdf_bytes = _render_dxf_to_pdf(source_path)
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            dpi = options.dpi or 150
            pix = doc[0].get_pixmap(dpi=dpi, alpha=(dst_ext in ("png", "webp", "tiff")))
            inter_png = work_dir / f"{source_path.stem}_dxf.png"
            pix.save(str(inter_png))
        finally:
            doc.close()
        warnings.append(f"CAD DXF vector drawing rasterized at {options.dpi or 150} DPI for .{dst_ext}.")
        res = convert_image(
            inter_png,
            target_path,
            "png",
            dst_ext,
            options,
            work_dir,
            ffmpeg_exe=ffmpeg_exe,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        res.source_path = source_path
        res.source_ext = src_ext
        res.adapter_name = "vectors"
        res.engine_name = "ezdxf+pymupdf"
        res.fidelity = FidelityLevel.LOSSY
        res.warnings = warnings + res.warnings
        return res

    # 3. SVG / SVGZ -> PDF / EPS / PS / Raster
    if src_ext in ("svg", "svgz"):
        svg_bytes = _read_svg_bytes(source_path, src_ext)
        DefusedET.fromstring(svg_bytes)
        _check_cancel(cancel_event)

        if dst_ext == "pdf":
            _emit(progress_cb, 45.0, "Converting SVG to vector PDF")
            pdf_bytes = _svg_bytes_to_pdf_bytes(svg_bytes)
            target_path.write_bytes(pdf_bytes)
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="pymupdf",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )

        if dst_ext in ("eps", "ps"):
            _emit(progress_cb, 45.0, f"Converting SVG to vector .{dst_ext}")
            if inkscape_exe is not None:
                in_svg = work_dir / f"{source_path.stem}.svg"
                in_svg.write_bytes(svg_bytes)
                run_safe(
                    [str(inkscape_exe), str(in_svg), "--export-type", dst_ext, "--export-filename", str(target_path)],
                    timeout_seconds=float(options.timeout_seconds),
                    temp_dir=work_dir,
                    cancel_event=cancel_event,
                    check=True,
                )
                _emit(progress_cb, 100.0, "Complete")
                return ConversionResult(
                    success=True,
                    status=ConversionStatus.COMPLETED,
                    source_path=source_path,
                    output_path=target_path,
                    source_ext=src_ext,
                    target_ext=dst_ext,
                    adapter_name="vectors",
                    engine_name="inkscape",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    warnings=warnings,
                )
            ps_bytes, is_vec = _svg_bytes_to_ps_bytes(svg_bytes)
            if is_vec:
                target_path.write_bytes(ps_bytes)
                _emit(progress_cb, 100.0, "Complete")
                return ConversionResult(
                    success=True,
                    status=ConversionStatus.COMPLETED,
                    source_path=source_path,
                    output_path=target_path,
                    source_ext=src_ext,
                    target_ext=dst_ext,
                    adapter_name="vectors",
                    engine_name="svglib+reportlab",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    warnings=warnings,
                )
            # Raster EPS fallback with explicit warning
            doc = pymupdf.open(stream=svg_bytes, filetype="svg")
            try:
                pix = doc[0].get_pixmap(dpi=options.dpi or 150, alpha=False)
                im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                im.save(target_path, format="EPS")
            finally:
                doc.close()
            warnings.append(
                f"SVG could not be rendered as pure vector PostScript; rasterized to EPS at {options.dpi or 150} DPI."
            )
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="pymupdf+pillow",
                fidelity=FidelityLevel.LOSSY,
                warnings=warnings,
            )

        # SVG -> Raster
        dpi = options.dpi or 150
        _emit(progress_cb, 40.0, f"Rasterizing SVG at {dpi} DPI")
        doc = pymupdf.open(stream=svg_bytes, filetype="svg")
        try:
            page = doc[0]
            pix = page.get_pixmap(dpi=dpi, alpha=options.preserve_alpha)
            inter_png = work_dir / f"{source_path.stem}_svg.png"
            pix.save(str(inter_png))
        finally:
            doc.close()

        warnings.append(f"Vector graphics (.{src_ext}) rasterized to pixels at {dpi} DPI.")
        res = convert_image(
            inter_png,
            target_path,
            "png",
            dst_ext,
            options,
            work_dir,
            ffmpeg_exe=ffmpeg_exe,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        res.source_path = source_path
        res.source_ext = src_ext
        res.adapter_name = "vectors"
        res.engine_name = f"pymupdf+{res.engine_name}"
        res.fidelity = FidelityLevel.LOSSY
        res.warnings = warnings + res.warnings
        return res

    # 4. PDF -> SVG / SVGZ (vector-preserving via PyMuPDF)
    if src_ext == "pdf" and dst_ext in ("svg", "svgz"):
        _emit(progress_cb, 35.0, "Extracting vector SVG from PDF")
        doc = pymupdf.open(str(source_path))
        try:
            if doc.needs_pass:
                if not options.password or not doc.authenticate(options.password):
                    raise PermissionError("PDF is password-protected.")
            if len(doc) == 0:
                raise ValueError("PDF contains 0 pages.")
            page_idx = 0
            if options.page_range:
                m = re.match(r"^\s*(\d+)", options.page_range)
                if m:
                    page_idx = max(0, min(len(doc) - 1, int(m.group(1)) - 1))
            if len(doc) > 1:
                warnings.append(
                    f"PDF has {len(doc)} pages; exported page {page_idx + 1} to single .{dst_ext}."
                )
            svg_text = doc[page_idx].get_svg_image(text_as_path=False)
        finally:
            doc.close()
        svg_bytes = svg_text.encode("utf-8")
        if dst_ext == "svgz":
            target_path.write_bytes(gzip.compress(svg_bytes, compresslevel=9))
        else:
            target_path.write_bytes(svg_bytes)
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="vectors",
            engine_name="pymupdf",
            fidelity=FidelityLevel.HIGH_FIDELITY,
            warnings=warnings,
        )

    # 5. EMF / WMF
    if src_ext in ("emf", "wmf"):
        if inkscape_exe is not None and dst_ext in ("svg", "svgz", "pdf", "eps", "ps"):
            out_file = work_dir / f"{source_path.stem}.svg" if dst_ext == "svgz" else target_path
            exp_type = "svg" if dst_ext == "svgz" else dst_ext
            run_safe(
                [str(inkscape_exe), str(source_path), "--export-type", exp_type, "--export-filename", str(out_file)],
                timeout_seconds=float(options.timeout_seconds),
                temp_dir=work_dir,
                cancel_event=cancel_event,
                check=True,
            )
            if dst_ext == "svgz":
                target_path.write_bytes(gzip.compress(out_file.read_bytes(), compresslevel=9))
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="inkscape",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )

        if sys.platform != "win32":
            raise RuntimeError(f"Inkscape is required on non-Windows platforms to decode .{src_ext}.")

        # Windows GDI via Pillow WmfImagePlugin
        with Image.open(source_path) as im:
            dpi = options.dpi or 150
            try:
                im.load(dpi=dpi)
            except TypeError:
                im.load()
            inter_png = work_dir / f"{source_path.stem}_wmf.png"
            im.convert("RGBA").save(inter_png, format="PNG")

        warnings.append(
            f".{src_ext.upper()} rasterized via Windows GDI at {options.dpi or 150} DPI (install Inkscape for vector preservation)."
        )
        if dst_ext == "pdf":
            im_pdf = Image.open(inter_png).convert("RGB")
            im_pdf.save(target_path, format="PDF", resolution=float(options.dpi or 150))
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="pillow-gdi",
                fidelity=FidelityLevel.LOSSY,
                warnings=warnings,
            )

        res = convert_image(
            inter_png,
            target_path,
            "png",
            dst_ext,
            options,
            work_dir,
            ffmpeg_exe=ffmpeg_exe,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        res.source_path = source_path
        res.source_ext = src_ext
        res.adapter_name = "vectors"
        res.engine_name = "pillow-gdi"
        res.fidelity = FidelityLevel.LOSSY
        res.warnings = warnings + res.warnings
        return res

    # 6. EPS / PS -> PDF / SVG / SVGZ / Raster (via Ghostscript -dSAFER)
    if src_ext in ("eps", "ps"):
        if ghostscript_exe is None:
            raise RuntimeError(f"Ghostscript is required to decode .{src_ext} PostScript files.")
        pdf_temp = work_dir / f"{source_path.stem}_gs.pdf"
        run_safe(
            [
                str(ghostscript_exe),
                "-dSAFER",
                "-dBATCH",
                "-dNOPAUSE",
                "-dEPSCrop",
                "-sDEVICE=pdfwrite",
                f"-sOutputFile={pdf_temp}",
                str(source_path),
            ],
            timeout_seconds=float(options.timeout_seconds),
            temp_dir=work_dir,
            cancel_event=cancel_event,
            check=True,
        )
        if dst_ext == "pdf":
            target_path.write_bytes(pdf_temp.read_bytes())
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="vectors",
                engine_name="ghostscript",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )
        if dst_ext in ("svg", "svgz"):
            res = convert_vector(
                pdf_temp,
                target_path,
                "pdf",
                dst_ext,
                options,
                work_dir,
                ffmpeg_exe=ffmpeg_exe,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            res.source_path = source_path
            res.source_ext = src_ext
            res.engine_name = "ghostscript+pymupdf"
            return res

        # EPS/PS -> Raster via PyMuPDF on GS PDF
        doc = pymupdf.open(str(pdf_temp))
        try:
            pix = doc[0].get_pixmap(dpi=options.dpi or 150, alpha=(dst_ext in ("png", "webp", "tiff")))
            inter_png = work_dir / f"{source_path.stem}_eps.png"
            pix.save(str(inter_png))
        finally:
            doc.close()
        warnings.append(f"PostScript (.{src_ext}) rasterized at {options.dpi or 150} DPI.")
        res = convert_image(
            inter_png,
            target_path,
            "png",
            dst_ext,
            options,
            work_dir,
            ffmpeg_exe=ffmpeg_exe,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        res.source_path = source_path
        res.source_ext = src_ext
        res.adapter_name = "vectors"
        res.engine_name = "ghostscript+pymupdf"
        res.fidelity = FidelityLevel.LOSSY
        res.warnings = warnings + res.warnings
        return res

    raise ValueError(f"Unsupported vector conversion route: .{src_ext} -> .{dst_ext}")
