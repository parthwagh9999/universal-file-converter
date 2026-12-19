"""Raster image, camera RAW, layered (ORA/PSD/PSB), and animated image conversion engine."""

from __future__ import annotations

import io
import os
import re
import struct
import threading
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable

import defusedxml.ElementTree as DefusedET
from PIL import Image, ImageCms, ImageOps, ImageSequence, PngImagePlugin, TiffImagePlugin

from core.models import (
    ConversionOptions,
    ConversionResult,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
)
from security.subprocess_safe import run_safe

ProgressCallback = Callable[[float, str], None]

# Ensure optional Pillow plugins are registered once at import time
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    _HAS_HEIF = True
except Exception:
    _HAS_HEIF = False

try:
    import pillow_avif  # noqa: F401

    _HAS_AVIF = True
except Exception:
    _HAS_AVIF = False

try:
    import pillow_jxl  # noqa: F401

    _HAS_JXL = True
except Exception:
    _HAS_JXL = False

try:
    import rawpy

    _HAS_RAWPY = True
except Exception:
    _HAS_RAWPY = False

try:
    from psd_tools import PSDImage

    _HAS_PSD_TOOLS = True
except Exception:
    _HAS_PSD_TOOLS = False

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment]


CAMERA_RAW_EXTENSIONS: frozenset[str] = frozenset(
    {
        "dng",
        "cr2",
        "cr3",
        "nef",
        "nrw",
        "arw",
        "sr2",
        "srf",
        "orf",
        "rw2",
        "raf",
        "pef",
        "srw",
        "mrw",
        "3fr",
        "erf",
        "kdc",
        "dcr",
        "mos",
        "x3f",
        "rwl",
        "iiq",
        "mef",
        "fff",
    }
)

ALPHA_CAPABLE_EXTENSIONS: frozenset[str] = frozenset(
    {
        "png",
        "apng",
        "webp",
        "avif",
        "heic",
        "heif",
        "jxl",
        "tiff",
        "gif",
        "tga",
        "qoi",
        "sgi",
        "jp2",
        "jpf",
        "jpx",
        "pam",
        "ico",
        "cur",
        "icns",
        "dds",
        "exr",
        "dpx",
        "xpm",
        "blp",
        "ora",
        "psd",
        "psb",
        "xcf",
    }
)

ANIMATED_CAPABLE_EXTENSIONS: frozenset[str] = frozenset(
    {"apng", "gif", "webp", "tiff", "avif"}
)

ICC_CAPABLE_EXTENSIONS: frozenset[str] = frozenset(
    {"png", "apng", "jpg", "webp", "avif", "heic", "heif", "jxl", "tiff", "jp2", "jpf", "jpx"}
)

EXIF_CAPABLE_EXTENSIONS: frozenset[str] = frozenset(
    {"jpg", "png", "webp", "avif", "heic", "heif", "jxl", "tiff"}
)

LOSSY_ONLY_TARGETS: frozenset[str] = frozenset({"jpg", "gif", "wbmp", "xbm", "msp", "pbm"})

FFMPEG_IMAGE_READ_EXTS: frozenset[str] = frozenset(
    {"exr", "hdr", "dpx", "pam", "wbmp", "xwd", "fits", "ras", "pfm", "phm"}
)
FFMPEG_IMAGE_WRITE_EXTS: frozenset[str] = frozenset(
    {"exr", "hdr", "dpx", "pam", "wbmp", "xwd", "fits", "ras", "pfm", "phm"}
)

PIL_FORMAT_BY_EXT: dict[str, str] = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "jpe": "JPEG",
    "jfif": "JPEG",
    "png": "PNG",
    "apng": "PNG",
    "gif": "GIF",
    "bmp": "BMP",
    "dib": "DIB",
    "tiff": "TIFF",
    "tif": "TIFF",
    "webp": "WEBP",
    "avif": "AVIF",
    "avifs": "AVIF",
    "heic": "HEIF",
    "heif": "HEIF",
    "hif": "HEIF",
    "jxl": "JXL",
    "jp2": "JPEG2000",
    "j2k": "JPEG2000",
    "j2c": "JPEG2000",
    "jpc": "JPEG2000",
    "jpf": "JPEG2000",
    "jpx": "JPEG2000",
    "tga": "TGA",
    "icb": "TGA",
    "vda": "TGA",
    "vst": "TGA",
    "qoi": "QOI",
    "sgi": "SGI",
    "rgb": "SGI",
    "rgba": "SGI",
    "bw": "SGI",
    "ppm": "PPM",
    "pgm": "PPM",
    "pbm": "PPM",
    "pnm": "PPM",
    "ico": "ICO",
    "cur": "CUR",
    "icns": "ICNS",
    "pcx": "PCX",
    "dds": "DDS",
    "xbm": "XBM",
    "xpm": "XPM",
    "im": "IM",
    "msp": "MSP",
    "blp": "BLP",
    "ras": "SUN",
    "sun": "SUN",
    "fits": "FITS",
    "fit": "FITS",
    "psd": "PSD",
    "pcd": "PCD",
}


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Image conversion cancelled by user.")


def _emit(progress_cb: ProgressCallback | None, pct: float, msg: str) -> None:
    if progress_cb is not None:
        progress_cb(pct / 100.0 if pct > 1.0 else pct, msg)


def _icc_profile_name(icc_bytes: bytes | None) -> str | None:
    if not icc_bytes:
        return None
    try:
        prof = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
        desc = ImageCms.getProfileDescription(prof)
        return desc.strip() if desc else "Embedded ICC"
    except Exception:
        return "Embedded ICC"


def _has_real_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA", "RGBa"):
        return True
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def _extract_bit_depth(img: Image.Image) -> int:
    mode = img.mode
    if mode == "1":
        return 1
    if mode in ("I;16", "I;16L", "I;16B", "I;16N"):
        return 16
    if mode in ("I", "F"):
        return 32
    return 8


def _parse_background_rgb(bg: str | None) -> tuple[int, int, int]:
    if not bg:
        return (0, 0, 0)
    cleaned = bg.strip().lstrip("#")
    if len(cleaned) == 6:
        try:
            return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
        except ValueError:
            pass
    if len(cleaned) == 3:
        try:
            return tuple(int(c * 2, 16) for c in cleaned)  # type: ignore[return-value]
        except ValueError:
            pass
    return (0, 0, 0)


def _flatten_alpha(img: Image.Image, target_mode: str, background_color: str | None) -> Image.Image:
    rgba = img.convert("RGBA")
    bg_rgb = _parse_background_rgb(background_color)
    canvas = Image.new("RGB", rgba.size, bg_rgb)
    canvas.paste(rgba, mask=rgba.getchannel("A"))
    if target_mode == "RGB":
        return canvas
    return canvas.convert(target_mode)


def _decode_ora(source_path: Path) -> tuple[Image.Image, list[dict[str, Any]], dict[str, Any]]:
    """Decode an OpenRaster (.ora) archive into a composite RGBA image + layer list."""
    layers: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    with zipfile.ZipFile(source_path, "r") as zf:
        names = set(zf.namelist())
        if "stack.xml" not in names:
            raise ValueError("Invalid OpenRaster (.ora) archive: missing stack.xml")
        stack_root = DefusedET.fromstring(zf.read("stack.xml"))
        canvas_w = int(stack_root.attrib.get("w", "0") or 0)
        canvas_h = int(stack_root.attrib.get("h", "0") or 0)
        xres = stack_root.attrib.get("xres")
        yres = stack_root.attrib.get("yres")
        if xres and yres:
            meta["dpi"] = (float(xres), float(yres))

        # Collect layers bottom-to-top (in stack.xml, top-most is listed first)
        layer_elems = list(stack_root.findall(".//layer"))
        for idx, elem in enumerate(reversed(layer_elems)):
            src = elem.attrib.get("src", "")
            if not src or src not in names:
                continue
            with zf.open(src) as lf:
                lim = Image.open(lf)
                lim.load()
                lim = lim.convert("RGBA")
            layers.append(
                {
                    "name": elem.attrib.get("name", f"Layer {idx + 1}"),
                    "x": int(float(elem.attrib.get("x", "0") or 0)),
                    "y": int(float(elem.attrib.get("y", "0") or 0)),
                    "opacity": float(elem.attrib.get("opacity", "1.0") or 1.0),
                    "visible": elem.attrib.get("visibility", "visible") != "hidden",
                    "image": lim,
                }
            )

        if "mergedimage.png" in names:
            with zf.open("mergedimage.png") as mf:
                merged = Image.open(mf)
                merged.load()
                merged = merged.convert("RGBA")
        else:
            if canvas_w <= 0 or canvas_h <= 0:
                if not layers:
                    raise ValueError("ORA file contains neither mergedimage.png nor layers.")
                canvas_w = max(l["x"] + l["image"].width for l in layers)
                canvas_h = max(l["y"] + l["image"].height for l in layers)
            merged = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
            for layer in layers:
                if not layer["visible"]:
                    continue
                lim = layer["image"]
                if layer["opacity"] < 1.0:
                    alpha = lim.getchannel("A").point(lambda v, op=layer["opacity"]: int(v * op))
                    lim = lim.copy()
                    lim.putalpha(alpha)
                merged.alpha_composite(lim, dest=(layer["x"], layer["y"]))

    return merged, layers, meta


def _write_ora(
    target_path: Path,
    merged: Image.Image,
    layers: list[dict[str, Any]] | None = None,
    dpi: tuple[float, float] | None = None,
) -> None:
    """Write an OpenRaster (.ora) archive with valid mimetype, stack.xml, mergedimage, and layers."""
    merged_rgba = merged.convert("RGBA")
    w, h = merged_rgba.size
    if not layers:
        layers = [
            {
                "name": "Background",
                "x": 0,
                "y": 0,
                "opacity": 1.0,
                "visible": True,
                "image": merged_rgba,
            }
        ]

    img_attrib: dict[str, str] = {"w": str(w), "h": str(h), "version": "0.0.6"}
    if dpi and dpi[0] > 0 and dpi[1] > 0:
        img_attrib["xres"] = str(int(round(dpi[0])))
        img_attrib["yres"] = str(int(round(dpi[1])))

    root = ET.Element("image", img_attrib)
    stack = ET.SubElement(root, "stack")

    with zipfile.ZipFile(target_path, "w") as zf:
        # OpenRaster spec: mimetype must be first and stored uncompressed
        zf.writestr("mimetype", b"image/openraster", compress_type=zipfile.ZIP_STORED)

        # stack.xml lists top layer first
        for idx, layer in enumerate(reversed(layers)):
            data_name = f"data/layer_{idx:03d}.png"
            layer_img: Image.Image = layer["image"].convert("RGBA")
            buf = io.BytesIO()
            layer_img.save(buf, format="PNG")
            zf.writestr(data_name, buf.getvalue(), compress_type=zipfile.ZIP_DEFLATED)

            ET.SubElement(
                stack,
                "layer",
                {
                    "name": str(layer.get("name", f"Layer {idx}")),
                    "src": data_name,
                    "x": str(int(layer.get("x", 0))),
                    "y": str(int(layer.get("y", 0))),
                    "opacity": f"{float(layer.get('opacity', 1.0)):.4f}",
                    "visibility": "visible" if layer.get("visible", True) else "hidden",
                },
            )

        xml_bytes = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
        zf.writestr("stack.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)

        merged_buf = io.BytesIO()
        merged_rgba.save(merged_buf, format="PNG")
        zf.writestr("mergedimage.png", merged_buf.getvalue(), compress_type=zipfile.ZIP_DEFLATED)

        thumb = merged_rgba.copy()
        thumb.thumbnail((256, 256), Image.Resampling.LANCZOS)
        thumb_buf = io.BytesIO()
        thumb.save(thumb_buf, format="PNG")
        zf.writestr("Thumbnails/thumbnail.png", thumb_buf.getvalue(), compress_type=zipfile.ZIP_DEFLATED)


def _write_cur(target_path: Path, img: Image.Image, hotspot: tuple[int, int] = (0, 0)) -> None:
    """Write a Windows .cur cursor file by converting ICO header (type=1 -> type=2) with hotspot."""
    rgba = img.convert("RGBA")
    if rgba.width > 256 or rgba.height > 256:
        rgba = rgba.copy()
        rgba.thumbnail((256, 256), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgba.save(buf, format="ICO", sizes=[(rgba.width, rgba.height)])
    ico = bytearray(buf.getvalue())
    if len(ico) < 22:
        raise ValueError("Failed to generate ICO payload for CUR conversion.")
    # ICONDIR: reserved(2)=0, type(2)=2 (CUR), count(2)
    struct.pack_into("<H", ico, 2, 2)
    # First ICONDIRENTRY at offset 6: bytes 10..11 = hotspot_x, 12..13 = hotspot_y
    hx = max(0, min(hotspot[0], rgba.width - 1))
    hy = max(0, min(hotspot[1], rgba.height - 1))
    struct.pack_into("<HH", ico, 10, hx, hy)
    target_path.write_bytes(bytes(ico))


def _write_xpm(target_path: Path, img: Image.Image) -> None:
    """Write an ASCII XPM3 image file."""
    rgba = img.convert("RGBA")
    # Limit palette nicely for valid compact XPM3
    pal_img = rgba.convert("P", palette=Image.Palette.ADAPTIVE, colors=90)
    w, h = pal_img.size
    palette = pal_img.getpalette() or []
    pixels = list(pal_img.getdata())
    used = sorted(set(pixels))
    chars = " .+@#$%&*=-;:>,<1234567890abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ!~^/()_?[]{}|"
    cpp = 1 if len(used) <= len(chars) else 2

    def _sym(i: int) -> str:
        if cpp == 1:
            return chars[i]
        return chars[i // len(chars)] + chars[i % len(chars)]

    alpha_pixels = list(rgba.getdata())
    has_trans = any(px[3] < 128 for px in alpha_pixels)

    lines = [
        "/* XPM */",
        f'static char *{re.sub(r"[^A-Za-z0-9_]", "_", target_path.stem) or "image"}_xpm[] = {{',
        f'"{w} {h} {len(used) + (1 if has_trans else 0)} {cpp}",',
    ]
    sym_map: dict[int, str] = {}
    offset = 0
    if has_trans:
        trans_sym = _sym(0)
        lines.append(f'"{trans_sym}\tc None",')
        offset = 1
    for idx, pval in enumerate(used):
        s = _sym(idx + offset)
        sym_map[pval] = s
        r = palette[pval * 3] if pval * 3 + 2 < len(palette) else 0
        g = palette[pval * 3 + 1] if pval * 3 + 2 < len(palette) else 0
        b = palette[pval * 3 + 2] if pval * 3 + 2 < len(palette) else 0
        lines.append(f'"{s}\tc #{r:02X}{g:02X}{b:02X}",')

    for y in range(h):
        row_syms = []
        for x in range(w):
            pos = y * w + x
            if has_trans and alpha_pixels[pos][3] < 128:
                row_syms.append(trans_sym)
            else:
                row_syms.append(sym_map[pixels[pos]])
        comma = "," if y < h - 1 else ""
        lines.append(f'"{"".join(row_syms)}"{comma}')
    lines.append("};")
    target_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _extract_psd_layers(source_path: Path) -> tuple[Image.Image, list[dict[str, Any]], dict[str, Any]]:
    if not _HAS_PSD_TOOLS:
        raise RuntimeError("psd-tools is required to inspect/extract layered PSD/PSB files.")
    psd = PSDImage.open(source_path)
    merged = psd.composite()
    if merged is None:
        merged = Image.new("RGBA", (psd.width, psd.height), (0, 0, 0, 0))
    else:
        merged = merged.convert("RGBA")

    layers: list[dict[str, Any]] = []
    for idx, layer in enumerate(psd.descendants()):
        if layer.is_group():
            continue
        try:
            lim = layer.topil()
        except Exception:
            lim = None
        if lim is None:
            continue
        layers.append(
            {
                "name": getattr(layer, "name", f"Layer {idx + 1}") or f"Layer {idx + 1}",
                "x": int(getattr(layer, "left", 0)),
                "y": int(getattr(layer, "top", 0)),
                "opacity": float(getattr(layer, "opacity", 255)) / 255.0,
                "visible": bool(getattr(layer, "visible", True)),
                "image": lim.convert("RGBA"),
            }
        )
    meta: dict[str, Any] = {
        "color_mode": str(getattr(psd, "color_mode", "")),
        "depth": getattr(psd, "depth", None),
        "layer_count": len(layers),
    }
    return merged, layers, meta


def _decode_raw_image(source_path: Path, prefer_16bit: bool = False) -> tuple[Image.Image, dict[str, Any]]:
    if not _HAS_RAWPY:
        raise RuntimeError("rawpy is not installed; cannot decode camera RAW file.")
    with rawpy.imread(str(source_path)) as raw:
        bps = 16 if prefer_16bit else 8
        rgb = raw.postprocess(
            use_camera_wb=True,
            no_auto_bright=False,
            output_bps=bps,
        )
        sizes = getattr(raw, "sizes", None)
        meta: dict[str, Any] = {
            "raw_type": str(getattr(raw, "raw_type", "")),
            "num_colors": getattr(raw, "num_colors", None),
            "color_desc": getattr(raw, "color_desc", b"").decode("ascii", errors="replace")
            if isinstance(getattr(raw, "color_desc", None), (bytes, bytearray))
            else str(getattr(raw, "color_desc", "")),
        }
        if sizes is not None:
            meta["raw_width"] = getattr(sizes, "raw_width", None)
            meta["raw_height"] = getattr(sizes, "raw_height", None)

    if bps == 16 and np is not None:
        # Store 16-bit RGB cleanly or scale to 8-bit if Pillow target needs 8-bit
        if rgb.ndim == 3 and rgb.shape[2] == 3:
            # Convert 16-bit array to 8-bit if target doesn't support 16-bit RGB natively in PIL
            arr8 = (rgb >> 8).astype(np.uint8)
            img = Image.fromarray(arr8, mode="RGB")
            img.info["raw_16bit_array"] = rgb
            return img, meta
    return Image.fromarray(rgb, mode="RGB"), meta


def _run_ffmpeg_image(
    ffmpeg_exe: Path,
    src_path: Path,
    dst_path: Path,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    cancel_event: threading.Event | None,
) -> None:
    args: list[str] = [str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]

    vf_filters: list[str] = []
    if options.resize:
        vf_filters.append(f"scale={options.resize[0]}:{options.resize[1]}")
    if target_ext == "wbmp":
        vf_filters.append("format=monob")
    elif target_ext == "hdr":
        vf_filters.append("format=rgb24")
    if vf_filters:
        args.extend(["-vf", ",".join(vf_filters)])

    if target_ext == "ras":
        args.extend(["-c:v", "sunrast", "-f", "image2"])
    elif target_ext == "fits":
        args.extend(["-c:v", "fits", "-f", "fits"])
    elif target_ext == "exr":
        args.extend(["-c:v", "exr", "-f", "image2"])
    elif target_ext == "hdr":
        args.extend(["-c:v", "hdr", "-f", "image2"])
    elif target_ext == "dpx":
        args.extend(["-c:v", "dpx", "-f", "image2"])
    elif target_ext == "pam":
        args.extend(["-c:v", "pam", "-f", "image2"])
    elif target_ext == "xwd":
        args.extend(["-c:v", "xwd", "-f", "image2"])
    elif target_ext == "pfm":
        args.extend(["-c:v", "pfm", "-f", "image2"])
    elif target_ext == "phm":
        args.extend(["-c:v", "phm", "-f", "image2"])

    args.extend(["-frames:v", "1", str(dst_path)])
    run_safe(
        args,
        timeout_seconds=float(options.timeout_seconds),
        temp_dir=work_dir,
        cancel_event=cancel_event,
        check=True,
    )


def inspect_image(
    path: Path,
    ext: str,
    base_inspection: FileInspection | None = None,
) -> FileInspection:
    """Deeply inspect raster, RAW, layered, or animated image metadata."""
    insp = base_inspection or FileInspection(
        path=path,
        filename=path.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.IMAGE,
    )
    if base_inspection is None or insp.category == FormatCategory.OTHER:
        insp.category = FormatCategory.IMAGE
    ext_low = ext.lower().lstrip(".")

    try:
        if ext_low == "ora":
            merged, layers, meta = _decode_ora(path)
            insp.dimensions = merged.size
            insp.color_mode = merged.mode
            insp.bit_depth = 8
            insp.has_alpha = True
            insp.layer_count = len(layers)
            if "dpi" in meta:
                insp.dpi = meta["dpi"]
            insp.metadata["layers"] = [l["name"] for l in layers]
            return insp

        if ext_low in ("psd", "psb") and _HAS_PSD_TOOLS:
            psd = PSDImage.open(path)
            insp.dimensions = (psd.width, psd.height)
            insp.color_mode = str(getattr(psd, "color_mode", "RGBA"))
            insp.bit_depth = int(getattr(psd, "depth", 8) or 8)
            insp.has_alpha = getattr(psd, "channels", 4) >= 4
            insp.layer_count = sum(1 for l in psd.descendants() if not l.is_group())
            insp.metadata["layers"] = [
                getattr(l, "name", "") for l in psd.descendants() if not l.is_group()
            ]
            return insp

        if ext_low in CAMERA_RAW_EXTENSIONS and _HAS_RAWPY:
            with rawpy.imread(str(path)) as raw:
                sizes = raw.sizes
                insp.dimensions = (int(sizes.width), int(sizes.height))
                insp.color_mode = "RGB"
                insp.bit_depth = 16
                insp.has_alpha = False
                insp.metadata["raw_type"] = str(getattr(raw, "raw_type", ""))
                insp.metadata["num_colors"] = getattr(raw, "num_colors", 3)
            return insp

        if ext_low in FFMPEG_IMAGE_READ_EXTS and ext_low not in PIL_FORMAT_BY_EXT:
            # Avoid opening EXR/HDR with Pillow directly if Pillow lacks them
            insp.technical_details["decoder"] = "ffmpeg"
            return insp

        with Image.open(path) as im:
            im.load()
            insp.dimensions = im.size
            insp.color_mode = im.mode
            insp.bit_depth = _extract_bit_depth(im)
            insp.has_alpha = _has_real_alpha(im)

            dpi = im.info.get("dpi")
            if isinstance(dpi, (tuple, list)) and len(dpi) >= 2:
                insp.dpi = (float(dpi[0]), float(dpi[1]))

            icc = im.info.get("icc_profile")
            if icc:
                insp.has_icc_profile = True
                insp.icc_profile_name = _icc_profile_name(icc)

            exif_bytes = im.info.get("exif")
            if exif_bytes or (hasattr(im, "getexif") and len(im.getexif()) > 0):
                insp.has_exif = True
                try:
                    exif_obj = im.getexif()
                    insp.metadata["exif_tag_count"] = len(exif_obj)
                except Exception:
                    pass

            if "xmp" in im.info or "XML:com.adobe.xmp" in im.info:
                insp.has_xmp = True

            n_frames = getattr(im, "n_frames", 1)
            insp.frame_count = int(n_frames)
            insp.is_animated = bool(getattr(im, "is_animated", False) or n_frames > 1)
            if ext_low in ("tiff", "tif") and n_frames > 1:
                insp.layer_count = int(n_frames)

    except Exception as exc:
        insp.warnings.append(f"Partial image inspection warning: {exc}")

    return insp


def convert_image(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    ffmpeg_exe: Path | None = None,
    magick_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> ConversionResult:
    """Convert a raster, RAW, layered, or animated image preserving maximum fidelity."""
    src_ext = source_ext.lower().lstrip(".")
    dst_ext = target_ext.lower().lstrip(".")
    warnings: list[str] = []
    _check_cancel(cancel_event)
    _emit(progress_cb, 5.0, f"Loading .{src_ext} image")

    # 1. Special ImageMagick route (e.g. XCF)
    if src_ext == "xcf":
        if magick_exe is None:
            raise RuntimeError("ImageMagick ('magick') is required to decode GIMP .xcf files.")
        inter_png = work_dir / f"{source_path.stem}_xcf.png"
        run_safe(
            [str(magick_exe), f"{source_path}[0]", str(inter_png)],
            timeout_seconds=float(options.timeout_seconds),
            temp_dir=work_dir,
            cancel_event=cancel_event,
            check=True,
        )
        src_for_pil = inter_png
        effective_src_ext = "png"
    else:
        src_for_pil = source_path
        effective_src_ext = src_ext

    # 2. FFmpeg-only source formats -> decode to lossless intermediate PNG in work_dir
    if effective_src_ext in FFMPEG_IMAGE_READ_EXTS and effective_src_ext not in ("fits", "ras"):
        if ffmpeg_exe is None:
            raise RuntimeError(f"FFmpeg is required to decode .{effective_src_ext} images.")
        # Direct FFmpeg -> FFmpeg image route if target is also FFmpeg-only
        if dst_ext in FFMPEG_IMAGE_WRITE_EXTS and not options.preserve_metadata:
            _emit(progress_cb, 40.0, f"Converting via FFmpeg (.{effective_src_ext} -> .{dst_ext})")
            _run_ffmpeg_image(
                ffmpeg_exe, source_path, target_path, dst_ext, options, work_dir, cancel_event
            )
            _emit(progress_cb, 100.0, "Complete")
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=src_ext,
                target_ext=dst_ext,
                adapter_name="raster_images",
                engine_name="ffmpeg",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                warnings=warnings,
            )
        inter_png = work_dir / f"{source_path.stem}_ff.png"
        _run_ffmpeg_image(
            ffmpeg_exe, source_path, inter_png, "png", options, work_dir, cancel_event
        )
        src_for_pil = inter_png
        effective_src_ext = "png"

    _check_cancel(cancel_event)

    # 3. Decode source into Pillow Image (+ optional layers / raw 16-bit)
    layers: list[dict[str, Any]] | None = None
    frames: list[Image.Image] = []
    frame_durations: list[int] = []
    loop_count = 0
    icc_bytes: bytes | None = None
    exif_bytes: bytes | None = None
    xmp_bytes: bytes | None = None
    dpi: tuple[float, float] | None = None
    engine_used = "pillow"

    if effective_src_ext == "ora":
        base_img, layers, ora_meta = _decode_ora(src_for_pil)
        dpi = ora_meta.get("dpi")
        engine_used = "pillow+openraster"
    elif effective_src_ext in ("psd", "psb"):
        if _HAS_PSD_TOOLS:
            base_img, layers, _ = _extract_psd_layers(src_for_pil)
            engine_used = "psd-tools"
        elif effective_src_ext == "psd":
            base_img = Image.open(src_for_pil)
            base_img.load()
        else:
            raise RuntimeError("psd-tools is required to decode .psb files.")
    elif effective_src_ext in CAMERA_RAW_EXTENSIONS:
        prefer_16 = dst_ext in ("tiff", "png", "exr", "pfm", "jxl")
        base_img, _ = _decode_raw_image(src_for_pil, prefer_16bit=prefer_16)
        engine_used = "rawpy"
    else:
        with Image.open(src_for_pil) as im:
            im.load()
            # Apply EXIF orientation cleanly if present so pixels stay upright,
            # while stripping orientation tag conflict
            try:
                oriented = ImageOps.exif_transpose(im)
            except Exception:
                oriented = im.copy()

            icc_bytes = im.info.get("icc_profile")
            exif_bytes = im.info.get("exif")
            if not exif_bytes and hasattr(im, "getexif"):
                try:
                    ex_obj = im.getexif()
                    if ex_obj and len(ex_obj) > 0:
                        exif_bytes = ex_obj.tobytes()
                except Exception:
                    pass
            xmp_raw = im.info.get("xmp") or im.info.get("XML:com.adobe.xmp")
            if isinstance(xmp_raw, str):
                xmp_bytes = xmp_raw.encode("utf-8")
            elif isinstance(xmp_raw, (bytes, bytearray)):
                xmp_bytes = bytes(xmp_raw)

            dpi_val = im.info.get("dpi")
            if isinstance(dpi_val, (tuple, list)) and len(dpi_val) >= 2:
                dpi = (float(dpi_val[0]), float(dpi_val[1]))

            n_frames = getattr(im, "n_frames", 1)
            if n_frames > 1 and (
                (options.preserve_animation and dst_ext in ANIMATED_CAPABLE_EXTENSIONS)
                or dst_ext == "pdf"
            ):
                for frame in ImageSequence.Iterator(im):
                    _check_cancel(cancel_event)
                    fr = frame.copy()
                    if fr.mode == "P":
                        fr = fr.convert("RGBA" if "transparency" in fr.info else "RGB")
                    frames.append(fr)
                    frame_durations.append(int(frame.info.get("duration", im.info.get("duration", 100))))
                loop_count = int(im.info.get("loop", 0))
                base_img = frames[0]
            else:
                if n_frames > 1 and effective_src_ext in ("tiff", "tif") and dst_ext == "ora":
                    # Preserve multi-page TIFF pages as ORA layers
                    layers = []
                    for idx, frame in enumerate(ImageSequence.Iterator(im)):
                        layers.append(
                            {
                                "name": f"Page {idx + 1}",
                                "x": 0,
                                "y": 0,
                                "opacity": 1.0,
                                "visible": True,
                                "image": frame.copy().convert("RGBA"),
                            }
                        )
                elif n_frames > 1 and dst_ext not in ANIMATED_CAPABLE_EXTENSIONS:
                    warnings.append(
                        f"Animated source ({n_frames} frames) flattened to first frame because .{dst_ext} is single-frame."
                    )
                base_img = oriented

    if options.dpi:
        dpi = (float(options.dpi), float(options.dpi))

    if options.resize:
        new_size = options.resize
        if frames:
            frames = [fr.resize(new_size, Image.Resampling.LANCZOS) for fr in frames]
            base_img = frames[0]
        else:
            base_img = base_img.resize(new_size, Image.Resampling.LANCZOS)
        if layers:
            for layer in layers:
                layer["image"] = layer["image"].resize(new_size, Image.Resampling.LANCZOS)
        warnings.append(f"Image resized to {new_size[0]}x{new_size[1]} as requested.")

    _emit(progress_cb, 50.0, f"Encoding .{dst_ext}")
    _check_cancel(cancel_event)

    # 4. Special target formats
    if dst_ext == "ora":
        _write_ora(target_path, base_img, layers=layers, dpi=dpi)
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="raster_images",
            engine_name=engine_used,
            fidelity=FidelityLevel.LOSSLESS,
            warnings=warnings,
        )

    if dst_ext == "pdf":
        import pymupdf

        pages = frames if frames else [base_img]
        pdf_doc = pymupdf.open()
        dpi_x = dpi[0] if dpi and dpi[0] > 0 else 72.0
        dpi_y = dpi[1] if dpi and dpi[1] > 0 else 72.0
        try:
            for page_im in pages:
                _check_cancel(cancel_event)
                buf = io.BytesIO()
                save_im = page_im if page_im.mode in ("RGB", "RGBA", "L", "LA") else page_im.convert("RGBA")
                save_im.save(buf, format="PNG")
                w_pt = save_im.width * 72.0 / dpi_x
                h_pt = save_im.height * 72.0 / dpi_y
                page = pdf_doc.new_page(width=w_pt, height=h_pt)
                page.insert_image(page.rect, stream=buf.getvalue())
            pdf_doc.save(str(target_path), deflate=True)
        finally:
            pdf_doc.close()
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="raster_images",
            engine_name=f"{engine_used}+pymupdf",
            fidelity=FidelityLevel.HIGH_FIDELITY,
            warnings=warnings,
        )

    if dst_ext == "cur":
        _write_cur(target_path, base_img)
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="raster_images",
            engine_name=engine_used,
            fidelity=FidelityLevel.LOSSLESS,
            warnings=warnings,
        )

    if dst_ext == "xpm":
        _write_xpm(target_path, base_img)
        warnings.append("XPM3 uses indexed palette colors (up to 90 colors).")
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="raster_images",
            engine_name=engine_used,
            fidelity=FidelityLevel.LOSSY,
            warnings=warnings,
        )

    if dst_ext in FFMPEG_IMAGE_WRITE_EXTS:
        if ffmpeg_exe is None:
            raise RuntimeError(f"FFmpeg is required to encode .{dst_ext} images.")
        inter_in = work_dir / f"{source_path.stem}_to_ff.png"
        base_img.save(inter_in, format="PNG")
        _run_ffmpeg_image(
            ffmpeg_exe, inter_in, target_path, dst_ext, options, work_dir, cancel_event
        )
        _emit(progress_cb, 100.0, "Complete")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=src_ext,
            target_ext=dst_ext,
            adapter_name="raster_images",
            engine_name=f"{engine_used}+ffmpeg",
            fidelity=FidelityLevel.LOSSLESS if dst_ext in ("pam", "exr", "dpx", "fits", "ras", "pfm", "phm", "xwd") else FidelityLevel.LOSSY,
            warnings=warnings,
        )

    # 5. Pillow target formats
    pil_fmt = PIL_FORMAT_BY_EXT.get(dst_ext)
    if pil_fmt is None:
        raise ValueError(f"Unsupported raster target extension: .{dst_ext}")

    # Mode compatibility & alpha handling
    has_alpha = _has_real_alpha(base_img)
    supports_alpha = dst_ext in ALPHA_CAPABLE_EXTENSIONS
    if has_alpha and (not supports_alpha or not options.preserve_alpha):
        warnings.append(
            f"Alpha channel flattened onto {'background ' + options.background_color if options.background_color else 'black'} because .{dst_ext} does not support transparency."
        )
        base_img = _flatten_alpha(base_img, "RGB", options.background_color)
        if frames:
            frames = [_flatten_alpha(fr, "RGB", options.background_color) for fr in frames]

    def _prepare_mode(img: Image.Image) -> Image.Image:
        if dst_ext in ("xbm", "msp", "pbm"):
            return img.convert("1")
        if dst_ext == "pgm":
            return img.convert("L")
        if dst_ext == "blp":
            return img.convert("P", palette=Image.Palette.ADAPTIVE, colors=256)
        if dst_ext in ("jpg", "bmp", "dib", "pcx", "ppm", "pnm"):
            if img.mode not in ("RGB", "L"):
                return img.convert("RGB")
            return img
        if dst_ext == "gif":
            return img.convert("RGBA" if _has_real_alpha(img) else "RGB")
        if dst_ext in ("ico", "icns"):
            return img.convert("RGBA")
        if img.mode == "CMYK" and dst_ext not in ("tiff", "jpg"):
            return img.convert("RGB")
        if img.mode == "P" and dst_ext not in ("png", "apng", "gif", "tiff"):
            return img.convert("RGBA" if "transparency" in img.info else "RGB")
        return img

    out_img = _prepare_mode(base_img)
    save_kwargs: dict[str, Any] = {}

    if dpi and dst_ext in ("png", "apng", "jpg", "tiff", "webp", "bmp"):
        save_kwargs["dpi"] = dpi

    if options.preserve_icc and icc_bytes and dst_ext in ICC_CAPABLE_EXTENSIONS:
        save_kwargs["icc_profile"] = icc_bytes

    if options.preserve_exif and exif_bytes and dst_ext in EXIF_CAPABLE_EXTENSIONS:
        if dst_ext == "tiff":
            try:
                ex_parsed = Image.Exif()
                ex_parsed.load(exif_bytes)
                ifd = TiffImagePlugin.ImageFileDirectory_v2()
                for tag_id, tag_val in ex_parsed.items():
                    if tag_id not in (34665, 34853, 40965, 274):
                        ifd[tag_id] = tag_val
                if len(ifd) > 0:
                    save_kwargs["tiffinfo"] = ifd
            except Exception:
                pass
        else:
            save_kwargs["exif"] = exif_bytes

    if options.preserve_metadata and xmp_bytes and dst_ext in ("png", "apng"):
        pnginfo = PngImagePlugin.PngInfo()
        pnginfo.add_text("XML:com.adobe.xmp", xmp_bytes.decode("utf-8", errors="replace"))
        save_kwargs["pnginfo"] = pnginfo

    # Codec-specific lossless-first configuration
    fidelity = FidelityLevel.LOSSLESS
    if dst_ext == "jpg":
        q = options.quality if options.quality is not None else 95
        save_kwargs["quality"] = max(1, min(100, q))
        save_kwargs["subsampling"] = 0 if q >= 92 else 2
        save_kwargs["optimize"] = True
        fidelity = FidelityLevel.LOSSY
        warnings.append(f"JPEG is lossy (saved at quality={save_kwargs['quality']}).")
    elif dst_ext == "gif":
        fidelity = FidelityLevel.LOSSY
        warnings.append("GIF quantizes colors to a 256-color palette per frame.")
    elif dst_ext in ("xbm", "msp", "pbm"):
        fidelity = FidelityLevel.LOSSY if base_img.mode != "1" else FidelityLevel.LOSSLESS
        if base_img.mode != "1":
            warnings.append(f".{dst_ext} is 1-bit monochrome; color information was dithered/thresholded.")
    elif dst_ext == "pgm":
        fidelity = FidelityLevel.LOSSY if base_img.mode not in ("L", "1") else FidelityLevel.LOSSLESS
        if base_img.mode not in ("L", "1"):
            warnings.append("PGM is grayscale; color channels converted to luminance.")
    elif dst_ext == "blp":
        fidelity = FidelityLevel.LOSSY
        warnings.append("BLP uses paletted compression.")
    elif dst_ext == "webp":
        if options.quality is not None and not options.prefer_lossless:
            save_kwargs["quality"] = max(1, min(100, options.quality))
            save_kwargs["lossless"] = False
            fidelity = FidelityLevel.LOSSY
        else:
            save_kwargs["lossless"] = True
            save_kwargs["method"] = 6
    elif dst_ext == "jxl":
        if options.quality is not None and not options.prefer_lossless:
            save_kwargs["quality"] = max(1, min(100, options.quality))
            save_kwargs["lossless"] = False
            fidelity = FidelityLevel.LOSSY
        else:
            save_kwargs["lossless"] = True
    elif dst_ext in ("heic", "heif"):
        if options.quality is not None and not options.prefer_lossless:
            save_kwargs["quality"] = max(1, min(100, options.quality))
            fidelity = FidelityLevel.LOSSY
        else:
            save_kwargs["quality"] = -1  # pillow-heif lossless
    elif dst_ext == "avif":
        q = options.quality if options.quality is not None else 100
        save_kwargs["quality"] = max(1, min(100, q))
        fidelity = FidelityLevel.HIGH_FIDELITY if q >= 95 else FidelityLevel.LOSSY
    elif dst_ext in ("jp2", "j2k", "jpf", "jpx"):
        if options.quality is not None and not options.prefer_lossless:
            save_kwargs["irreversible"] = True
            save_kwargs["quality_mode"] = "rates"
            save_kwargs["quality_layers"] = [max(1, 101 - options.quality)]
            fidelity = FidelityLevel.LOSSY
        else:
            save_kwargs["irreversible"] = False
    elif dst_ext == "tiff":
        save_kwargs["compression"] = options.compression or "tiff_deflate"
    elif dst_ext == "ico":
        max_dim = min(out_img.width, out_img.height, 256)
        sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256) if s <= max_dim]
        if not sizes:
            sizes = [(min(out_img.width, 256), min(out_img.height, 256))]
        save_kwargs["sizes"] = sizes

    # Save multi-frame animation or multi-layer TIFF
    if frames and len(frames) > 1 and dst_ext in ANIMATED_CAPABLE_EXTENSIONS:
        prep_frames = [_prepare_mode(fr) for fr in frames]
        save_kwargs["save_all"] = True
        save_kwargs["append_images"] = prep_frames[1:]
        if dst_ext in ("apng", "gif", "webp"):
            save_kwargs["duration"] = frame_durations
            save_kwargs["loop"] = loop_count
        if dst_ext == "apng":
            save_kwargs["default_image"] = False
        prep_frames[0].save(target_path, format=pil_fmt, **save_kwargs)
    elif layers and len(layers) > 1 and dst_ext == "tiff" and options.preserve_layers:
        layer_imgs = [_prepare_mode(l["image"]) for l in layers]
        save_kwargs["save_all"] = True
        save_kwargs["append_images"] = layer_imgs[1:]
        layer_imgs[0].save(target_path, format="TIFF", **save_kwargs)
    else:
        if dst_ext == "apng":
            save_kwargs["save_all"] = True
        out_img.save(target_path, format=pil_fmt, **save_kwargs)

    if has_alpha and not supports_alpha:
        fidelity = FidelityLevel.LOSSY

    _emit(progress_cb, 100.0, "Complete")
    return ConversionResult(
        success=True,
        status=ConversionStatus.COMPLETED,
        source_path=source_path,
        output_path=target_path,
        source_ext=src_ext,
        target_ext=dst_ext,
        adapter_name="raster_images",
        engine_name=engine_used,
        fidelity=fidelity,
        warnings=warnings,
    )
