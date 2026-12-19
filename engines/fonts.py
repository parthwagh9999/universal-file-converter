"""Font conversion and inspection engine.

Supports:
- SFNT & Web fonts: TTF, OTF, WOFF, WOFF2, EOT (via `fontTools`, `brotli`, `zopfli`)
- PostScript Type 1: PFA <-> PFB and Type 1 -> OTF/TTF/WOFF/WOFF2/EOT/AFM/PFM
- Bitmap fonts: BDF <-> PCF and BDF/PCF <-> TTF/OTF/WOFF/WOFF2/EOT
- Font metrics: AFM <-> PFM and extraction from SFNT / Type 1 fonts

Preserves glyph coverage, `cmap`, outlines, variation axes (`fvar`), and metadata (`name`),
and inspects/warns on `OS/2 fsType` embedding and licensing flags.
"""

from __future__ import annotations

import io
import os
import shutil
import struct
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fontTools import afmLib, t1Lib
from fontTools.agl import UV2AGL
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.qu2cuPen import Qu2CuPen
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

from security.validation import sanitize_filename, validate_input_file, validate_output_path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]

try:
    import zopfli  # noqa: F401
    _HAS_ZOPFLI = True
except ImportError:  # pragma: no cover
    _HAS_ZOPFLI = False


ProgressCB = Callable[[float, str], None]

SFNT_EXTS: frozenset[str] = frozenset({"ttf", "otf", "woff", "woff2", "eot"})
TYPE1_EXTS: frozenset[str] = frozenset({"pfa", "pfb"})
BITMAP_EXTS: frozenset[str] = frozenset({"bdf", "pcf"})
METRICS_EXTS: frozenset[str] = frozenset({"afm", "pfm"})
ALL_FONT_EXTS: frozenset[str] = SFNT_EXTS | TYPE1_EXTS | BITMAP_EXTS | METRICS_EXTS


@dataclass
class FontInspectionInfo:
    """Detailed font metadata, coverage, variation axes, and fsType licensing report."""

    ext: str
    family_name: str = ""
    subfamily_name: str = ""
    full_name: str = ""
    version: str = ""
    outline_format: str = ""
    glyph_count: int = 0
    cmap_codepoint_count: int = 0
    units_per_em: int | None = None
    variation_axes: list[dict[str, Any]] = field(default_factory=list)
    fs_type: int | None = None
    fs_type_flags: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class FontConversionSummary:
    """Result summary returned by `convert_font`."""

    source_ext: str
    target_ext: str
    engine_used: str
    glyph_count: int = 0
    cmap_count: int = 0
    variation_axes: list[str] = field(default_factory=list)
    fs_type: int | None = None
    warnings: list[str] = field(default_factory=list)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Font conversion cancelled by user.")


def decode_fs_type(fs_type: int | None) -> tuple[list[str], list[str]]:
    """Decode OpenType OS/2 `fsType` bitmask into human labels and license warnings."""
    if fs_type is None:
        return [], []
    flags: list[str] = []
    warnings: list[str] = []
    if fs_type == 0:
        flags.append("Installable embedding (0x0000)")
        return flags, warnings
    if fs_type & 0x0002:
        flags.append("Restricted License embedding (0x0002)")
        warnings.append(
            "Font OS/2 fsType=0x0002 (Restricted License): embedding/redistribution may require explicit license permission."
        )
    if fs_type & 0x0004:
        flags.append("Preview & Print embedding (0x0004)")
        warnings.append("Font OS/2 fsType=0x0004 (Preview & Print): read-only embedding allowed.")
    if fs_type & 0x0008:
        flags.append("Editable embedding (0x0008)")
    if fs_type & 0x0100:
        flags.append("No subsetting (0x0100)")
        warnings.append("Font OS/2 fsType sets No Subsetting (0x0100).")
    if fs_type & 0x0200:
        flags.append("Bitmap embedding only (0x0200)")
        warnings.append("Font OS/2 fsType sets Bitmap Embedding Only (0x0200).")
    return flags, warnings


# ---------------------------------------------------------------------------
# EOT (Embedded OpenType) container reader & writer (uncompressed SFNT)
# ---------------------------------------------------------------------------

def _eot_read_utf16_field(data: bytes, offset: int) -> tuple[str, int]:
    if offset + 2 > len(data):
        raise ValueError("Truncated EOT string length.")
    byte_len = struct.unpack_from("<H", data, offset)[0]
    offset += 2
    if offset + byte_len > len(data):
        raise ValueError("Truncated EOT string payload.")
    val = data[offset : offset + byte_len].decode("utf-16-le", errors="replace")
    return val, offset + byte_len


def _unwrap_eot_to_sfnt(data: bytes) -> bytes:
    """Extract raw TTF/OTF SFNT bytes from an uncompressed EOT container."""
    if len(data) < 82:
        raise ValueError("File is too small to be a valid EOT font.")
    eot_size, font_data_size, version, flags = struct.unpack_from("<4I", data, 0)
    magic = struct.unpack_from("<H", data, 34)[0]
    if magic != 0x504C:
        raise ValueError(f"Invalid EOT magic number 0x{magic:04X} (expected 0x504C).")
    if flags & 0x00000001:
        raise ValueError("EOT uses MicroType Express (MTX) compression, which is not supported.")
    if flags & 0x00000004:
        raise ValueError("EOT uses XOR obfuscation/encryption, which is not supported.")

    pos = 80
    # Padding1 (2 bytes)
    pos += 2
    for _ in range(4):  # FamilyName, StyleName, VersionName, FullName
        _, pos = _eot_read_utf16_field(data, pos)
    if version >= 0x00020001:
        pos += 2  # Padding2
        _, pos = _eot_read_utf16_field(data, pos)  # RootString
    if version >= 0x00020002:
        pos += 4 + 4 + 2 + 4  # RootStringCheckSum, EUDCCodePage, Signature, EUDCFlags
        eudc_size = struct.unpack_from("<I", data, pos)[0]
        pos += 4 + eudc_size

    if pos + font_data_size > len(data):
        # Fallback: locate SFNT signature near tail if padding differed
        if font_data_size <= len(data):
            candidate = data[-font_data_size:]
            if candidate[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
                return candidate
        raise ValueError("Truncated EOT font data payload.")
    return data[pos : pos + font_data_size]


def _get_name_str(name_tbl: Any, nid: int, default: str = "") -> str:
    if name_tbl is None:
        return default
    rec = name_tbl.getName(nid, 3, 1) or name_tbl.getName(nid, 0, 3) or name_tbl.getName(nid, 1, 0)
    if rec is None:
        for candidate in getattr(name_tbl, "names", ()):
            if candidate.nameID == nid:
                rec = candidate
                break
    if rec is not None:
        try:
            return rec.toUnicode()
        except Exception:
            pass
    return default


def _wrap_sfnt_to_eot(sfnt_bytes: bytes, tt: TTFont) -> bytes:
    """Wrap raw TTF/OTF SFNT bytes into an uncompressed EOT v2.1 container."""
    name_tbl = tt["name"] if "name" in tt else None
    def _get_name(nid: int, default: str) -> bytes:
        raw = _get_name_str(name_tbl, nid, default).encode("utf-16-le")
        return struct.pack("<H", len(raw)) + raw

    family_blk = _get_name(1, "Font")
    style_blk = _get_name(2, "Regular")
    version_blk = _get_name(5, "Version 1.0")
    full_blk = _get_name(4, "Font Regular")

    os2 = tt["OS/2"] if "OS/2" in tt else None
    head = tt["head"] if "head" in tt else None
    panose = bytes(
        [
            getattr(os2.panose, k, 0)
            for k in (
                "bFamilyType", "bSerifStyle", "bWeight", "bProportion", "bContrast",
                "bStrokeVariation", "bArmStyle", "bLetterForm", "bMidline", "bXHeight",
            )
        ]
    ) if (os2 and hasattr(os2, "panose")) else b"\x00" * 10
    italic = 1 if (os2 and (os2.fsSelection & 0x01)) else 0
    weight = int(getattr(os2, "usWeightClass", 400)) if os2 else 400
    fs_type = int(getattr(os2, "fsType", 0)) if os2 else 0
    ur = (
        getattr(os2, "ulUnicodeRange1", 0) if os2 else 0,
        getattr(os2, "ulUnicodeRange2", 0) if os2 else 0,
        getattr(os2, "ulUnicodeRange3", 0) if os2 else 0,
        getattr(os2, "ulUnicodeRange4", 0) if os2 else 0,
    )
    cpr = (
        getattr(os2, "ulCodePageRange1", 0) if os2 else 0,
        getattr(os2, "ulCodePageRange2", 0) if os2 else 0,
    )
    csum_adj = int(getattr(head, "checkSumAdjustment", 0)) if head else 0

    var_block = (
        b"\x00\x00"
        + family_blk
        + style_blk
        + version_blk
        + full_blk
        + b"\x00\x00"
        + struct.pack("<H", 0)  # empty RootString
    )
    total_size = 82 + len(var_block) - 2 + len(sfnt_bytes)
    header = struct.pack(
        "<4I10sBBIHH4I2II4I",
        total_size,
        len(sfnt_bytes),
        0x00020001,
        0,  # flags: uncompressed
        panose,
        1,  # DEFAULT_CHARSET
        italic,
        weight,
        fs_type,
        0x504C,
        *ur,
        *cpr,
        csum_adj,
        0, 0, 0, 0,
    )
    return header + var_block + sfnt_bytes


# ---------------------------------------------------------------------------
# Bitmap fonts: BDF (ASCII) <-> PCF (X11 Portable Compiled Format)
# ---------------------------------------------------------------------------

@dataclass
class BitmapGlyph:
    name: str
    encoding: int
    dwidth_x: int
    dwidth_y: int
    bbx_w: int
    bbx_h: int
    bbx_xoff: int
    bbx_yoff: int
    rows: list[list[int]]  # height rows, each width ints (0/1)


@dataclass
class BitmapFontData:
    family: str
    pixel_size: int
    ascent: int
    descent: int
    glyphs: list[BitmapGlyph]


def _parse_bdf(text: str) -> BitmapFontData:
    family = "BitmapFont"
    pixel_size = 16
    ascent = 12
    descent = 4
    glyphs: list[BitmapGlyph] = []

    cur_name = ""
    cur_enc = -1
    cur_dwx, cur_dwy = 8, 0
    cur_bbx = (8, 16, 0, 0)
    in_bitmap = False
    hex_rows: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if in_bitmap:
            if line == "ENDCHAR":
                in_bitmap = False
                w, h, xo, yo = cur_bbx
                rows: list[list[int]] = []
                for hrow in hex_rows[:h]:
                    val = int(hrow, 16) if hrow else 0
                    total_bits = len(hrow) * 4
                    row_bits: list[int] = []
                    for col in range(w):
                        shift = total_bits - 1 - col
                        row_bits.append((val >> shift) & 1 if shift >= 0 else 0)
                    rows.append(row_bits)
                while len(rows) < h:
                    rows.append([0] * w)
                glyphs.append(
                    BitmapGlyph(
                        name=cur_name,
                        encoding=cur_enc,
                        dwidth_x=cur_dwx,
                        dwidth_y=cur_dwy,
                        bbx_w=w,
                        bbx_h=h,
                        bbx_xoff=xo,
                        bbx_yoff=yo,
                        rows=rows,
                    )
                )
                hex_rows = []
            else:
                hex_rows.append(line)
            continue

        parts = line.split()
        kw = parts[0]
        if kw == "FAMILY_NAME" and len(parts) > 1:
            family = line.split(None, 1)[1].strip('"')
        elif kw == "PIXEL_SIZE" and len(parts) > 1:
            pixel_size = int(parts[1])
        elif kw == "FONT_ASCENT" and len(parts) > 1:
            ascent = int(parts[1])
        elif kw == "FONT_DESCENT" and len(parts) > 1:
            descent = int(parts[1])
        elif kw == "STARTCHAR" and len(parts) > 1:
            cur_name = parts[1]
            cur_enc = -1
            cur_dwx, cur_dwy = pixel_size // 2 or 8, 0
            cur_bbx = (0, 0, 0, 0)
        elif kw == "ENCODING" and len(parts) > 1:
            cur_enc = int(parts[1])
        elif kw == "DWIDTH" and len(parts) >= 3:
            cur_dwx, cur_dwy = int(parts[1]), int(parts[2])
        elif kw == "BBX" and len(parts) >= 5:
            cur_bbx = (int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]))
        elif kw == "BITMAP":
            in_bitmap = True
            hex_rows = []

    return BitmapFontData(
        family=family,
        pixel_size=pixel_size,
        ascent=ascent,
        descent=descent,
        glyphs=glyphs,
    )


def _write_bdf(bf: BitmapFontData) -> str:
    max_w = max((g.bbx_w for g in bf.glyphs), default=bf.pixel_size)
    max_h = max((g.bbx_h for g in bf.glyphs), default=bf.pixel_size)
    lines = [
        "STARTFONT 2.1",
        f"FONT -{bf.family}-medium-r-normal--{bf.pixel_size}-{bf.pixel_size * 10}-75-75-c-80-iso10646-1",
        f"SIZE {bf.pixel_size} 75 75",
        f"FONTBOUNDINGBOX {max_w} {max_h} 0 -{bf.descent}",
        "STARTPROPERTIES 3",
        f'FAMILY_NAME "{bf.family}"',
        f"FONT_ASCENT {bf.ascent}",
        f"FONT_DESCENT {bf.descent}",
        "ENDPROPERTIES",
        f"CHARS {len(bf.glyphs)}",
    ]
    for g in bf.glyphs:
        lines.extend(
            [
                f"STARTCHAR {g.name}",
                f"ENCODING {g.encoding}",
                f"SWIDTH {int(g.dwidth_x * 1000 / max(bf.pixel_size, 1))} 0",
                f"DWIDTH {g.dwidth_x} {g.dwidth_y}",
                f"BBX {g.bbx_w} {g.bbx_h} {g.bbx_xoff} {g.bbx_yoff}",
                "BITMAP",
            ]
        )
        nbytes = (g.bbx_w + 7) // 8
        for row in g.rows:
            val = 0
            for idx, bit in enumerate(row[: g.bbx_w]):
                if bit:
                    val |= 1 << (nbytes * 8 - 1 - idx)
            lines.append(f"{val:0{max(2, nbytes * 2)}X}" if nbytes > 0 else "")
        lines.append("ENDCHAR")
    lines.append("ENDFONT")
    return "\n".join(lines) + "\n"


_PCF_PROPERTIES = 1 << 0
_PCF_ACCELERATORS = 1 << 1
_PCF_METRICS = 1 << 2
_PCF_BITMAPS = 1 << 3
_PCF_BDF_ENCODINGS = 1 << 5
_PCF_GLYPH_NAMES = 1 << 7
_PCF_BDF_ACCELERATORS = 1 << 8
_PCF_COMPRESSED_METRICS = 0x00000100


def _pad4(buf: bytearray) -> None:
    rem = len(buf) % 4
    if rem:
        buf.extend(b"\x00" * (4 - rem))


def _write_pcf(bf: BitmapFontData) -> bytes:
    """Write a valid little-endian X11 PCF bitmap font."""
    # Build individual sections in little-endian format (fmt=0)
    # 1. Properties
    props_list = [
        ("FAMILY_NAME", True, bf.family),
        ("PIXEL_SIZE", False, bf.pixel_size),
        ("FONT_ASCENT", False, bf.ascent),
        ("FONT_DESCENT", False, bf.descent),
    ]
    str_pool = bytearray()
    prop_recs = bytearray()
    for name, is_str, val in props_list:
        name_off = len(str_pool)
        str_pool.extend(name.encode("latin1", errors="replace") + b"\x00")
        if is_str:
            val_off = len(str_pool)
            str_pool.extend(str(val).encode("latin1", errors="replace") + b"\x00")
            prop_recs.extend(struct.pack("<IBI", name_off, 1, val_off))
        else:
            prop_recs.extend(struct.pack("<IBi", name_off, 0, int(val)))
    props_sec = bytearray(struct.pack("<II", 0, len(props_list)))
    props_sec.extend(prop_recs)
    _pad4(props_sec)
    props_sec.extend(struct.pack("<I", len(str_pool)))
    props_sec.extend(str_pool)
    _pad4(props_sec)

    # 2. Metrics (uncompressed: 6 int16 per glyph)
    metrics_sec = bytearray(struct.pack("<II", 0, len(bf.glyphs)))
    for g in bf.glyphs:
        left = g.bbx_xoff
        right = g.bbx_xoff + g.bbx_w
        asc = g.bbx_h + g.bbx_yoff
        desc = -g.bbx_yoff
        metrics_sec.extend(struct.pack("<6h", left, right, g.dwidth_x, asc, desc, 0))
    _pad4(metrics_sec)

    # 3. Bitmaps (fmt=0: byteOrder=LSB, scanUnit=1, pad=4 bytes)
    bmp_offsets: list[int] = []
    bmp_data = bytearray()
    for g in bf.glyphs:
        bmp_offsets.append(len(bmp_data))
        stride_bytes = ((g.bbx_w + 31) // 32) * 4 if g.bbx_w > 0 else 4
        for row in g.rows:
            row_bytes = bytearray(stride_bytes)
            for col, bit in enumerate(row[: g.bbx_w]):
                if bit:
                    bidx = col // 8
                    # LSB bit-order within byte for PCF fmt=0
                    row_bytes[bidx] |= 1 << (col % 8)
            bmp_data.extend(row_bytes)
    bitmaps_sec = bytearray(struct.pack("<II", 0, len(bf.glyphs)))
    for off in bmp_offsets:
        bitmaps_sec.extend(struct.pack("<I", off))
    bitmaps_sec.extend(struct.pack("<4I", len(bmp_data), 0, 0, 0))
    bitmaps_sec.extend(bmp_data)
    _pad4(bitmaps_sec)

    # 4. BDF Encodings
    encs = [g.encoding for g in bf.glyphs if g.encoding >= 0]
    min_c = min(encs) if encs else 0
    max_c = min(max(encs), 0xFFFF) if encs else 0
    enc_map = {g.encoding: i for i, g in enumerate(bf.glyphs) if 0 <= g.encoding <= 0xFFFF}
    enc_sec = bytearray(struct.pack("<I5H", 0, min_c & 0xFFFF, max_c & 0xFFFF, 0, 0, 0))
    for code in range(min_c, max_c + 1):
        enc_sec.extend(struct.pack("<H", enc_map.get(code, 0xFFFF)))
    _pad4(enc_sec)

    # 5. Glyph names
    gname_pool = bytearray()
    gname_offs = bytearray()
    for g in bf.glyphs:
        gname_offs.extend(struct.pack("<I", len(gname_pool)))
        gname_pool.extend(g.name.encode("latin1", errors="replace") + b"\x00")
    gnames_sec = bytearray(struct.pack("<II", 0, len(bf.glyphs)))
    gnames_sec.extend(gname_offs)
    gnames_sec.extend(struct.pack("<I", len(gname_pool)))
    gnames_sec.extend(gname_pool)
    _pad4(gnames_sec)

    sections = [
        (_PCF_PROPERTIES, 0, bytes(props_sec)),
        (_PCF_METRICS, 0, bytes(metrics_sec)),
        (_PCF_BITMAPS, 0, bytes(bitmaps_sec)),
        (_PCF_BDF_ENCODINGS, 0, bytes(enc_sec)),
        (_PCF_GLYPH_NAMES, 0, bytes(gnames_sec)),
    ]

    header_size = 8 + len(sections) * 16
    offset = header_size
    toc = bytearray(struct.pack("<4sII", b"\x01fcp", 0, len(sections)))
    # Note: PCF header is b"\x01fcp" (little endian 0x70636601) + table_count
    toc = bytearray(struct.pack("<4sI", b"\x01fcp", len(sections)))
    for sec_type, fmt, payload in sections:
        toc.extend(struct.pack("<4I", sec_type, fmt, len(payload), offset))
        offset += len(payload)

    return bytes(toc) + b"".join(p for _, _, p in sections)


def _parse_pcf(data: bytes) -> BitmapFontData:
    if len(data) < 8 or data[:4] != b"\x01fcp":
        raise ValueError("Invalid PCF header magic.")
    count = struct.unpack_from("<I", data, 4)[0]
    toc: dict[int, tuple[int, int, int]] = {}
    pos = 8
    for _ in range(count):
        if pos + 16 > len(data):
            break
        stype, fmt, size, offset = struct.unpack_from("<4I", data, pos)
        toc[stype] = (fmt, size, offset)
        pos += 16

    family = "BitmapFont"
    pixel_size = 16
    ascent = 12
    descent = 4

    if _PCF_PROPERTIES in toc:
        fmt, _, off = toc[_PCF_PROPERTIES]
        bo = ">" if (fmt & 0x04) else "<"
        nprops = struct.unpack_from(f"{bo}I", data, off + 4)[0]
        p_start = off + 8
        str_off = p_start + nprops * 9
        if str_off % 4:
            str_off += 4 - (str_off % 4)
        str_base = str_off + 4
        for i in range(nprops):
            noff, is_str, val = struct.unpack_from(f"{bo}IBi", data, p_start + i * 9)
            end = data.find(b"\x00", str_base + noff)
            pname = data[str_base + noff : end].decode("latin1", errors="replace")
            if is_str:
                vend = data.find(b"\x00", str_base + val)
                pval = data[str_base + val : vend].decode("latin1", errors="replace")
                if pname == "FAMILY_NAME":
                    family = pval
            else:
                if pname == "PIXEL_SIZE":
                    pixel_size = val
                elif pname == "FONT_ASCENT":
                    ascent = val
                elif pname == "FONT_DESCENT":
                    descent = val

    # Metrics
    metrics: list[tuple[int, int, int, int, int]] = []
    if _PCF_METRICS in toc:
        fmt, _, off = toc[_PCF_METRICS]
        bo = ">" if (fmt & 0x04) else "<"
        compressed = bool(fmt & _PCF_COMPRESSED_METRICS)
        if compressed:
            mcount = struct.unpack_from(f"{bo}H", data, off + 4)[0]
            mpos = off + 6
            for _ in range(mcount):
                lb, rb, mw, asc, desc = struct.unpack_from("5B", data, mpos)
                metrics.append((lb - 0x80, rb - 0x80, mw - 0x80, asc - 0x80, desc - 0x80))
                mpos += 5
        else:
            mcount = struct.unpack_from(f"{bo}I", data, off + 4)[0]
            mpos = off + 8
            for _ in range(mcount):
                lb, rb, mw, asc, desc, _attr = struct.unpack_from(f"{bo}6h", data, mpos)
                metrics.append((lb, rb, mw, asc, desc))
                mpos += 12

    # Glyph names
    names: list[str] = []
    if _PCF_GLYPH_NAMES in toc:
        fmt, _, off = toc[_PCF_GLYPH_NAMES]
        bo = ">" if (fmt & 0x04) else "<"
        gcount = struct.unpack_from(f"{bo}I", data, off + 4)[0]
        offs = struct.unpack_from(f"{bo}{gcount}I", data, off + 8)
        sbase = off + 8 + gcount * 4 + 4
        for go in offs:
            end = data.find(b"\x00", sbase + go)
            names.append(data[sbase + go : end].decode("latin1", errors="replace"))

    # Encodings
    idx_to_code: dict[int, int] = {}
    if _PCF_BDF_ENCODINGS in toc:
        fmt, _, off = toc[_PCF_BDF_ENCODINGS]
        bo = ">" if (fmt & 0x04) else "<"
        min_c, max_c, min_r, max_r, _def = struct.unpack_from(f"{bo}5H", data, off + 4)
        epos = off + 14
        cols = max_c - min_c + 1
        rows_cnt = max_r - min_r + 1
        for r in range(rows_cnt):
            for c in range(cols):
                gidx = struct.unpack_from(f"{bo}H", data, epos)[0]
                epos += 2
                if gidx != 0xFFFF and gidx not in idx_to_code:
                    code = ((min_r + r) << 8) | (min_c + c) if rows_cnt > 1 else (min_c + c)
                    idx_to_code[gidx] = code

    # Bitmaps
    glyphs: list[BitmapGlyph] = []
    if _PCF_BITMAPS in toc:
        fmt, _, off = toc[_PCF_BITMAPS]
        bo = ">" if (fmt & 0x04) else "<"
        bit_msb = bool(fmt & 0x08)
        pad_bytes = 1 << (fmt & 0x03)
        bcount = struct.unpack_from(f"{bo}I", data, off + 4)[0]
        boffs = struct.unpack_from(f"{bo}{bcount}I", data, off + 8)
        bdata_base = off + 8 + bcount * 4 + 16
        for idx in range(bcount):
            lb, rb, mw, asc, desc = metrics[idx] if idx < len(metrics) else (0, 8, 8, ascent, descent)
            w = max(0, rb - lb)
            h = max(0, asc + desc)
            stride = ((w + pad_bytes * 8 - 1) // (pad_bytes * 8)) * pad_bytes if w > 0 else pad_bytes
            start = bdata_base + boffs[idx]
            rows: list[list[int]] = []
            for r in range(h):
                rstart = start + r * stride
                rbytes = data[rstart : rstart + stride]
                row_bits: list[int] = []
                for col in range(w):
                    byte_val = rbytes[col // 8] if col // 8 < len(rbytes) else 0
                    bit = (byte_val >> (7 - (col % 8))) & 1 if bit_msb else (byte_val >> (col % 8)) & 1
                    row_bits.append(bit)
                rows.append(row_bits)
            code = idx_to_code.get(idx, -1)
            gname = names[idx] if idx < len(names) else (UV2AGL.get(code) or f"glyph_{idx}")
            glyphs.append(
                BitmapGlyph(
                    name=gname,
                    encoding=code,
                    dwidth_x=mw,
                    dwidth_y=0,
                    bbx_w=w,
                    bbx_h=h,
                    bbx_xoff=lb,
                    bbx_yoff=-desc,
                    rows=rows,
                )
            )
    return BitmapFontData(
        family=family,
        pixel_size=pixel_size,
        ascent=ascent,
        descent=descent,
        glyphs=glyphs,
    )


def _bitmap_to_ttfont(bf: BitmapFontData, is_ttf: bool) -> TTFont:
    """Convert bitmap glyphs into pixel-box vector glyphs in a TTF/OTF `TTFont`."""
    upem = 1000
    scale = max(1, upem // max(bf.pixel_size, 8))
    glyph_order = [".notdef"]
    cmap: dict[int, str] = {}
    metrics: dict[str, tuple[int, int]] = {".notdef": (upem // 2, 0)}

    if is_ttf:
        glyf_map: dict[str, Any] = {".notdef": TTGlyphPen(None).glyph()}
    else:
        charstrings: dict[str, Any] = {}
        empty_t2 = T2CharStringPen(upem // 2, None)
        charstrings[".notdef"] = empty_t2.getCharString()

    seen_names: set[str] = {".notdef"}
    for g in bf.glyphs:
        gname = g.name if g.name not in seen_names else f"g_{len(glyph_order)}"
        seen_names.add(gname)
        glyph_order.append(gname)
        if g.encoding >= 0:
            cmap[g.encoding] = gname
        adv = max(0, g.dwidth_x * scale)
        lsb = g.bbx_xoff * scale
        metrics[gname] = (adv, lsb)

        pen = TTGlyphPen(None) if is_ttf else T2CharStringPen(adv, None)
        # Emit horizontal pixel-run rectangles
        for r_idx, row in enumerate(g.rows):
            y_top = (g.bbx_yoff + g.bbx_h - r_idx) * scale
            y_bot = y_top - scale
            c = 0
            while c < len(row):
                if row[c]:
                    start_c = c
                    while c < len(row) and row[c]:
                        c += 1
                    x0 = (g.bbx_xoff + start_c) * scale
                    x1 = (g.bbx_xoff + c) * scale
                    pen.moveTo((x0, y_bot))
                    pen.lineTo((x0, y_top))
                    pen.lineTo((x1, y_top))
                    pen.lineTo((x1, y_bot))
                    pen.closePath()
                else:
                    c += 1
        if is_ttf:
            glyf_map[gname] = pen.glyph()
        else:
            charstrings[gname] = pen.getCharString()

    fb = FontBuilder(upem, isTTF=is_ttf)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap(cmap)
    if is_ttf:
        fb.setupGlyf(glyf_map)
    else:
        fb.setupCFF(bf.family, {"FullName": f"{bf.family} Regular"}, charstrings, {})
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=bf.ascent * scale, descent=-bf.descent * scale)
    fb.setupNameTable({"familyName": bf.family, "styleName": "Regular"})
    fb.setupOS2(fsType=0)
    fb.setupPost()
    return fb.font


def _sfnt_to_bitmap(sfnt_path: Path, tt: TTFont, pixel_size: int = 16) -> BitmapFontData:
    """Rasterize SFNT glyphs to a bitmap font (`BDF`/`PCF`) via Pillow ImageFont."""
    if Image is None or ImageFont is None or ImageDraw is None:
        raise RuntimeError("Pillow is required to rasterize SFNT fonts to BDF/PCF.")

    cmap = tt.getBestCmap() or {}
    name_tbl = tt["name"] if "name" in tt else None
    family = _get_name_str(name_tbl, 1, "BitmapFont").replace("-", "_")

    # Pillow truetype needs TTF/OTF bytes
    buf = io.BytesIO()
    orig_flavor = tt.flavor
    tt.flavor = None
    tt.save(buf)
    tt.flavor = orig_flavor
    buf.seek(0)
    pil_font = ImageFont.truetype(buf, size=pixel_size)

    ascent, descent = pil_font.getmetrics()
    glyphs: list[BitmapGlyph] = []
    # Limit huge CJK fonts reasonably unless needed, prioritize ASCII + existing cmap up to 2048 glyphs
    codes = sorted(cmap.keys())[:2048]
    for code in codes:
        gname = cmap[code]
        ch = chr(code)
        bbox = pil_font.getbbox(ch)
        if bbox is None:
            w, h, xo, yo = 0, 0, 0, 0
            rows: list[list[int]] = []
        else:
            x0, y0, x1, y1 = bbox
            w = max(0, x1 - x0)
            h = max(0, y1 - y0)
            xo = x0
            yo = ascent - y1
            img = Image.new("1", (max(1, w), max(1, h)), 0)
            draw = ImageDraw.Draw(img)
            draw.text((-x0, -y0), ch, font=pil_font, fill=1)
            rows = [[1 if img.getpixel((cx, ry)) else 0 for cx in range(w)] for ry in range(h)]
        adv = int(round(pil_font.getlength(ch)))
        glyphs.append(
            BitmapGlyph(
                name=str(gname),
                encoding=code,
                dwidth_x=adv,
                dwidth_y=0,
                bbx_w=w,
                bbx_h=h,
                bbx_xoff=xo,
                bbx_yoff=yo,
                rows=rows,
            )
        )
    return BitmapFontData(
        family=family,
        pixel_size=pixel_size,
        ascent=ascent,
        descent=descent,
        glyphs=glyphs,
    )


# ---------------------------------------------------------------------------
# AFM / PFM Metrics Helpers
# ---------------------------------------------------------------------------

def _ttfont_to_afm_text(tt: TTFont) -> str:
    upem = tt["head"].unitsPerEm
    scale = 1000.0 / upem
    name_tbl = tt["name"] if "name" in tt else None

    font_name = _get_name_str(name_tbl, 6, "Font")
    full_name = _get_name_str(name_tbl, 4, font_name)
    family_name = _get_name_str(name_tbl, 1, font_name)
    hhea = tt["hhea"]
    head = tt["head"]
    bbox = (
        int(round(head.xMin * scale)),
        int(round(head.yMin * scale)),
        int(round(head.xMax * scale)),
        int(round(head.yMax * scale)),
    )
    cmap = tt.getBestCmap() or {}
    rev_cmap: dict[str, int] = {}
    for code, gname in cmap.items():
        if gname not in rev_cmap:
            rev_cmap[gname] = code

    gs = tt.getGlyphSet()
    hmtx = tt["hmtx"]
    lines = [
        "StartFontMetrics 2.0",
        f"FontName {font_name}",
        f"FullName {full_name}",
        f"FamilyName {family_name}",
        f"Ascender {int(round(hhea.ascent * scale))}",
        f"Descender {int(round(hhea.descent * scale))}",
        f"FontBBox {bbox[0]} {bbox[1]} {bbox[2]} {bbox[3]}",
        f"StartCharMetrics {len(tt.getGlyphOrder())}",
    ]
    for gname in tt.getGlyphOrder():
        width = int(round(hmtx[gname][0] * scale))
        code = rev_cmap.get(gname, -1)
        bp = BoundsPen(gs)
        try:
            gs[gname].draw(bp)
            gb = bp.bounds or (0, 0, 0, 0)
        except Exception:
            gb = (0, 0, 0, 0)
        b_scaled = tuple(int(round(v * scale)) for v in gb)
        lines.append(
            f"C {code} ; WX {width} ; N {gname} ; B {b_scaled[0]} {b_scaled[1]} {b_scaled[2]} {b_scaled[3]} ;"
        )
    lines.append("EndCharMetrics")

    if "kern" in tt:
        kern_pairs: list[tuple[str, str, int]] = []
        for sub in tt["kern"].kernTables:
            if hasattr(sub, "kernTable"):
                for (g1, g2), val in sub.kernTable.items():
                    kern_pairs.append((g1, g2, int(round(val * scale))))
        if kern_pairs:
            lines.append("StartKernData")
            lines.append(f"StartKernPairs {len(kern_pairs)}")
            for g1, g2, val in kern_pairs:
                lines.append(f"KPX {g1} {g2} {val}")
            lines.append("EndKernPairs")
            lines.append("EndKernData")

    lines.append("EndFontMetrics")
    return "\n".join(lines) + "\n"


def _afm_to_pfm_bytes(afm: afmLib.AFM) -> bytes:
    """Serialize an `afmLib.AFM` object into a Windows PFM binary file."""
    family = str(getattr(afm, "FamilyName", None) or getattr(afm, "FontName", "Font"))
    ps_name = str(getattr(afm, "FontName", family))
    asc = int(getattr(afm, "Ascender", 800))
    desc = abs(int(getattr(afm, "Descender", -200)))
    bbox = getattr(afm, "FontBBox", (0, -200, 1000, 800))

    char_codes = sorted(c for c in range(256) if afm.has_char(chr(c)) or any(v[0] == c for v in afm._chars.values()))
    first_char = min(char_codes) if char_codes else 32
    last_char = max(char_codes) if char_codes else 127
    if last_char < first_char:
        last_char = first_char

    code_to_width: dict[int, int] = {}
    for gname, (code, wx, _bbox) in afm._chars.items():
        if 0 <= code <= 255:
            code_to_width[code] = int(round(wx))
    widths = [code_to_width.get(c, 500) for c in range(first_char, last_char + 1)]
    avg_w = int(sum(widths) / max(len(widths), 1))
    max_w = max(widths, default=1000)

    # 117-byte PFM header + extent table (uint16 per char) + driverInfo/device/face strings
    ext_table = b"".join(struct.pack("<H", max(0, min(65535, w))) for w in widths)
    hdr_len = 117
    # PFMHEADER dfWidthBytes etc.
    # Let's place dfDevice ("PostScript\0") and dfFace (family + "\0") and driverInfo (ps_name + "\0")
    dev_bytes = b"PostScript\x00"
    face_bytes = family.encode("latin1", errors="replace") + b"\x00"
    ps_bytes = ps_name.encode("latin1", errors="replace") + b"\x00"

    ext_off = hdr_len
    dev_off = ext_off + len(ext_table)
    face_off = dev_off + len(dev_bytes)
    ps_off = face_off + len(face_bytes)
    total_size = ps_off + len(ps_bytes)

    hdr = bytearray(117)
    struct.pack_into("<HI", hdr, 0, 0x0100, total_size)  # dfVersion, dfSize
    struct.pack_into("<60s", hdr, 6, family.encode("latin1", errors="replace")[:59])
    struct.pack_into("<H", hdr, 66, 1)  # dfType
    struct.pack_into("<H", hdr, 68, 10)  # dfPoints
    struct.pack_into("<HH", hdr, 70, 300, 300)  # VertRes, HorizRes
    struct.pack_into("<H", hdr, 74, max(0, asc))  # dfAscent
    struct.pack_into("<HH", hdr, 84, max(1, asc + desc), 0)  # dfPixHeight, dfPitchAndFamily
    struct.pack_into("<HH", hdr, 88, avg_w, max_w)
    struct.pack_into("<BBBB", hdr, 95, first_char, last_char, 32, 0)
    struct.pack_into("<III", hdr, 101, dev_off, face_off, 0)
    struct.pack_into("<I", hdr, 113, ps_off)
    return bytes(hdr) + ext_table + dev_bytes + face_bytes + ps_bytes


def _pfm_bytes_to_afm_text(data: bytes) -> str:
    if len(data) < 117:
        raise ValueError("File is too small to be a valid PFM metrics file.")
    ver, size = struct.unpack_from("<HI", data, 0)
    if ver not in (0x0100, 0x0200):
        raise ValueError(f"Unsupported PFM version 0x{ver:04X}.")
    asc = struct.unpack_from("<H", data, 74)[0]
    first_c, last_c = data[95], data[96]
    face_off = struct.unpack_from("<I", data, 105)[0]
    ps_off = struct.unpack_from("<I", data, 113)[0]

    def _cstr(off: int) -> str:
        if off <= 0 or off >= len(data):
            return "Font"
        end = data.find(b"\x00", off)
        return data[off : (end if end != -1 else len(data))].decode("latin1", errors="replace") or "Font"

    family = _cstr(face_off)
    ps_name = _cstr(ps_off)
    count = max(0, last_c - first_c + 1)
    lines = [
        "StartFontMetrics 2.0",
        f"FontName {ps_name}",
        f"FullName {family}",
        f"FamilyName {family}",
        f"Ascender {asc}",
        f"StartCharMetrics {count}",
    ]
    for i in range(count):
        code = first_c + i
        off = 117 + i * 2
        wx = struct.unpack_from("<H", data, off)[0] if off + 2 <= len(data) else 500
        gname = UV2AGL.get(code) or f"char_{code}"
        lines.append(f"C {code} ; WX {wx} ; N {gname} ; B 0 0 {wx} {asc} ;")
    lines.extend(["EndCharMetrics", "EndFontMetrics"])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# SFNT Outline & Type 1 Conversions
# ---------------------------------------------------------------------------

def _convert_sfnt_outlines(tt: TTFont, target_is_ttf: bool, warnings: list[str]) -> TTFont:
    """Convert between quadratic `glyf` (TTF) and cubic `CFF ` (OTF) preserving cmap/metrics/name."""
    has_glyf = "glyf" in tt
    has_cff = "CFF " in tt or "CFF2" in tt
    if target_is_ttf and has_glyf:
        return tt
    if not target_is_ttf and has_cff:
        return tt

    if "fvar" in tt:
        warnings.append(
            "Source font has variation axes (fvar); converting between TTF and OTF outlines keeps the default instance only."
        )

    upem = tt["head"].unitsPerEm
    glyph_order = tt.getGlyphOrder()
    cmap = tt.getBestCmap() or {}
    gs = tt.getGlyphSet()
    hmtx = tt["hmtx"]
    hhea = tt["hhea"]

    name_tbl = tt["name"] if "name" in tt else None
    fb = FontBuilder(upem, isTTF=target_is_ttf)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap(cmap)

    if target_is_ttf:
        glyf_dict: dict[str, Any] = {}
        for gname in glyph_order:
            tpen = TTGlyphPen(None)
            cpen = Cu2QuPen(tpen, max_err=1.0, reverse_direction=True)
            gs[gname].draw(cpen)
            glyf_dict[gname] = tpen.glyph()
        fb.setupGlyf(glyf_dict)
    else:
        charstrings: dict[str, Any] = {}
        for gname in glyph_order:
            t2 = T2CharStringPen(hmtx[gname][0], None)
            qpen = Qu2CuPen(t2, max_err=1.0, all_cubic=True)
            gs[gname].draw(qpen)
            charstrings[gname] = t2.getCharString()
        ps_name = _get_name_str(name_tbl, 6, "ConvertedFont").replace(" ", "")
        fb.setupCFF(ps_name, {"FullName": _get_name_str(name_tbl, 4, ps_name)}, charstrings, {})

    fb.setupHorizontalMetrics({g: hmtx[g] for g in glyph_order})
    fb.setupHorizontalHeader(ascent=hhea.ascent, descent=hhea.descent)
    fb.setupNameTable({"familyName": _get_name_str(name_tbl, 1, "ConvertedFont"), "styleName": _get_name_str(name_tbl, 2, "Regular")})
    fs_type = int(tt["OS/2"].fsType) if "OS/2" in tt else 0
    fb.setupOS2(fsType=fs_type)
    fb.setupPost()
    return fb.font


def _type1_to_ttfont(t1: t1Lib.T1Font, target_is_ttf: bool) -> TTFont:
    """Convert a PostScript Type 1 font (PFA/PFB) into an OTF/TTF `TTFont`."""
    t1.parse()
    gs = t1.getGlyphSet()
    glyph_order = [".notdef"] + [g for g in gs.keys() if g != ".notdef"]
    # Build cmap via AGL reverse lookup
    from fontTools.agl import AGL2UV
    cmap: dict[int, str] = {}
    for gname in glyph_order:
        if gname in AGL2UV:
            cmap[AGL2UV[gname]] = gname

    upem = 1000
    fb = FontBuilder(upem, isTTF=target_is_ttf)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap(cmap)
    metrics: dict[str, tuple[int, int]] = {}

    if target_is_ttf:
        glyf_dict: dict[str, Any] = {}
        for gname in glyph_order:
            tpen = TTGlyphPen(None)
            if gname in gs:
                cpen = Cu2QuPen(tpen, max_err=1.0, reverse_direction=True)
                gs[gname].draw(cpen)
                w = int(getattr(gs[gname], "width", 500) or 500)
            else:
                w = 500
            glyf_dict[gname] = tpen.glyph()
            metrics[gname] = (w, 0)
        fb.setupGlyf(glyf_dict)
    else:
        charstrings: dict[str, Any] = {}
        for gname in glyph_order:
            w = int(getattr(gs[gname], "width", 500) or 500) if gname in gs else 500
            t2 = T2CharStringPen(w, None)
            if gname in gs:
                gs[gname].draw(t2)
            charstrings[gname] = t2.getCharString()
            metrics[gname] = (w, 0)
        font_name = str(t1.font.get("FontName", "Type1Font"))
        fb.setupCFF(font_name, {"FullName": font_name}, charstrings, {})

    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    font_name = str(t1.font.get("FontName", "Type1Font"))
    fb.setupNameTable({"familyName": font_name, "styleName": "Regular"})
    fb.setupOS2(fsType=0)
    fb.setupPost()
    return fb.font


# ---------------------------------------------------------------------------
# Public Inspection & Conversion API
# ---------------------------------------------------------------------------

def _load_sfnt(src: Path, ext: str) -> TTFont:
    if ext == "eot":
        sfnt_bytes = _unwrap_eot_to_sfnt(src.read_bytes())
        return TTFont(io.BytesIO(sfnt_bytes))
    return TTFont(str(src))


def inspect_font(
    source_path: str | Path,
    *,
    ext_override: str | None = None,
) -> FontInspectionInfo:
    """Inspect a font file for glyph coverage, variation axes, metadata, and fsType license bits."""
    src = validate_input_file(source_path, allow_symlinks=False)
    ext = (ext_override or src.suffix).lower().lstrip(".")

    if ext in SFNT_EXTS:
        tt = _load_sfnt(src, ext)
        name_tbl = tt["name"] if "name" in tt else None
        def _n(nid: int) -> str:
            return _get_name_str(name_tbl, nid, "")

        fs_type = int(tt["OS/2"].fsType) if "OS/2" in tt else None
        flags, warnings = decode_fs_type(fs_type)
        axes: list[dict[str, Any]] = []
        if "fvar" in tt:
            for axis in tt["fvar"].axes:
                axes.append(
                    {
                        "tag": axis.axisTag,
                        "min": axis.minValue,
                        "default": axis.defaultValue,
                        "max": axis.maxValue,
                    }
                )
        outline = "TrueType (glyf)" if "glyf" in tt else ("CFF/OpenType" if ("CFF " in tt or "CFF2" in tt) else "Other")
        cmap = tt.getBestCmap() or {}
        return FontInspectionInfo(
            ext=ext,
            family_name=_n(1),
            subfamily_name=_n(2),
            full_name=_n(4),
            version=_n(5),
            outline_format=outline,
            glyph_count=len(tt.getGlyphOrder()),
            cmap_codepoint_count=len(cmap),
            units_per_em=int(tt["head"].unitsPerEm) if "head" in tt else None,
            variation_axes=axes,
            fs_type=fs_type,
            fs_type_flags=flags,
            metadata={k: v for k, v in {
                "copyright": _n(0),
                "license": _n(13),
                "designer": _n(9),
                "manufacturer": _n(8),
            }.items() if v},
            warnings=warnings,
        )

    if ext in TYPE1_EXTS:
        t1 = t1Lib.T1Font(str(src))
        t1.parse()
        gs = t1.getGlyphSet()
        fname = str(t1.font.get("FontName", ""))
        return FontInspectionInfo(
            ext=ext,
            family_name=fname,
            full_name=fname,
            outline_format="PostScript Type 1",
            glyph_count=len(gs),
        )

    if ext in BITMAP_EXTS:
        bf = _parse_bdf(src.read_text(encoding="latin1", errors="replace")) if ext == "bdf" else _parse_pcf(src.read_bytes())
        return FontInspectionInfo(
            ext=ext,
            family_name=bf.family,
            full_name=bf.family,
            outline_format=f"Bitmap ({bf.pixel_size}px)",
            glyph_count=len(bf.glyphs),
            cmap_codepoint_count=sum(1 for g in bf.glyphs if g.encoding >= 0),
        )

    if ext == "afm":
        afm = afmLib.AFM(str(src))
        return FontInspectionInfo(
            ext="afm",
            family_name=str(getattr(afm, "FamilyName", "")),
            full_name=str(getattr(afm, "FullName", "")),
            outline_format="Adobe Font Metrics",
            glyph_count=len(afm.chars()),
        )

    if ext == "pfm":
        afm_txt = _pfm_bytes_to_afm_text(src.read_bytes())
        afm = afmLib.AFM()
        for ln in afm_txt.splitlines():
            afm.parseattr(ln) if not ln.startswith("C ") else None
        return FontInspectionInfo(
            ext="pfm",
            family_name=str(getattr(afm, "FamilyName", "")),
            full_name=str(getattr(afm, "FullName", "")),
            outline_format="Printer Font Metrics",
        )

    raise ValueError(f"Unsupported font format: .{ext}")


def convert_font(
    source_path: str | Path,
    target_path: str | Path,
    *,
    work_dir: str | Path,
    source_ext_override: str | None = None,
    target_ext_override: str | None = None,
    use_zopfli: bool = False,
    pixel_size: int = 16,
    progress_cb: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> FontConversionSummary:
    """Convert between font formats while checking fsType licensing and preserving outlines/cmap/axes."""
    src = validate_input_file(source_path, allow_symlinks=False)
    dst = validate_output_path(target_path, allow_symlinks=False)
    src_ext = (source_ext_override or src.suffix).lower().lstrip(".")
    dst_ext = (target_ext_override or dst.suffix).lower().lstrip(".")

    work_root = Path(os.path.abspath(os.fspath(work_dir)))
    work_root.mkdir(parents=True, exist_ok=True)
    temp_out = work_root / f"out_{sanitize_filename(dst.stem)}.{dst_ext}"

    warnings: list[str] = []
    fs_type: int | None = None
    axes_tags: list[str] = []
    glyph_count = 0
    cmap_count = 0
    engine_used = "fontTools"

    if progress_cb:
        progress_cb(0.2, f"Loading .{src_ext} font")
    _check_cancelled(cancel_event)

    # 1. Type 1 <-> Type 1
    if src_ext in TYPE1_EXTS and dst_ext in TYPE1_EXTS:
        t1 = t1Lib.T1Font(str(src))
        t1.parse()
        t1.saveAs(str(temp_out), dst_ext.upper())
        glyph_count = len(t1.getGlyphSet())

    # 2. Bitmap <-> Bitmap
    elif src_ext in BITMAP_EXTS and dst_ext in BITMAP_EXTS:
        bf = _parse_bdf(src.read_text(encoding="latin1", errors="replace")) if src_ext == "bdf" else _parse_pcf(src.read_bytes())
        glyph_count = len(bf.glyphs)
        cmap_count = sum(1 for g in bf.glyphs if g.encoding >= 0)
        if dst_ext == "bdf":
            temp_out.write_text(_write_bdf(bf), encoding="latin1")
        else:
            temp_out.write_bytes(_write_pcf(bf))
        engine_used = "python-stdlib(bitmap)"

    # 3. Metrics <-> Metrics
    elif src_ext in METRICS_EXTS and dst_ext in METRICS_EXTS:
        if src_ext == "afm" and dst_ext == "pfm":
            afm = afmLib.AFM(str(src))
            temp_out.write_bytes(_afm_to_pfm_bytes(afm))
            glyph_count = len(afm.chars())
        elif src_ext == "pfm" and dst_ext == "afm":
            temp_out.write_text(_pfm_bytes_to_afm_text(src.read_bytes()), encoding="latin1")
        else:
            shutil.copy2(src, temp_out)
        engine_used = "fontTools.afmLib"

    # 4. Any SFNT / Type1 / Bitmap -> Metrics (AFM/PFM)
    elif dst_ext in METRICS_EXTS and (src_ext in SFNT_EXTS or src_ext in TYPE1_EXTS):
        tt = _load_sfnt(src, src_ext) if src_ext in SFNT_EXTS else _type1_to_ttfont(t1Lib.T1Font(str(src)), target_is_ttf=False)
        afm_text = _ttfont_to_afm_text(tt)
        glyph_count = len(tt.getGlyphOrder())
        cmap_count = len(tt.getBestCmap() or {})
        if dst_ext == "afm":
            temp_out.write_text(afm_text, encoding="latin1")
        else:
            afm_tmp = work_root / "_tmp.afm"
            afm_tmp.write_text(afm_text, encoding="latin1")
            afm = afmLib.AFM(str(afm_tmp))
            temp_out.write_bytes(_afm_to_pfm_bytes(afm))

    # 5. SFNT -> Bitmap (BDF/PCF)
    elif src_ext in SFNT_EXTS and dst_ext in BITMAP_EXTS:
        tt = _load_sfnt(src, src_ext)
        fs_type = int(tt["OS/2"].fsType) if "OS/2" in tt else None
        _, fs_warns = decode_fs_type(fs_type)
        warnings.extend(fs_warns)
        bf = _sfnt_to_bitmap(src, tt, pixel_size=pixel_size)
        glyph_count = len(bf.glyphs)
        cmap_count = sum(1 for g in bf.glyphs if g.encoding >= 0)
        warnings.append(f"Rasterized scalable outlines to {pixel_size}px bitmap ({dst_ext.upper()}).")
        if dst_ext == "bdf":
            temp_out.write_text(_write_bdf(bf), encoding="latin1")
        else:
            temp_out.write_bytes(_write_pcf(bf))
        engine_used = "fontTools+Pillow"

    # 6. SFNT / Type1 / Bitmap -> SFNT (TTF / OTF / WOFF / WOFF2 / EOT)
    elif dst_ext in SFNT_EXTS:
        if src_ext in SFNT_EXTS:
            tt = _load_sfnt(src, src_ext)
        elif src_ext in TYPE1_EXTS:
            tt = _type1_to_ttfont(t1Lib.T1Font(str(src)), target_is_ttf=(dst_ext == "ttf"))
        elif src_ext in BITMAP_EXTS:
            bf = _parse_bdf(src.read_text(encoding="latin1", errors="replace")) if src_ext == "bdf" else _parse_pcf(src.read_bytes())
            tt = _bitmap_to_ttfont(bf, is_ttf=(dst_ext != "otf"))
            warnings.append("Converted bitmap glyphs to pixel-grid vector outlines.")
        else:
            raise ValueError(f"Cannot convert .{src_ext} to .{dst_ext}.")

        _check_cancelled(cancel_event)
        if progress_cb:
            progress_cb(0.6, f"Packaging .{dst_ext} font")

        fs_type = int(tt["OS/2"].fsType) if "OS/2" in tt else None
        _, fs_warns = decode_fs_type(fs_type)
        warnings.extend(fs_warns)
        if "fvar" in tt:
            axes_tags = [a.axisTag for a in tt["fvar"].axes]

        if dst_ext == "ttf" and "glyf" not in tt:
            tt = _convert_sfnt_outlines(tt, target_is_ttf=True, warnings=warnings)
        elif dst_ext == "otf" and "CFF " not in tt and "CFF2" not in tt:
            tt = _convert_sfnt_outlines(tt, target_is_ttf=False, warnings=warnings)

        glyph_count = len(tt.getGlyphOrder())
        cmap_count = len(tt.getBestCmap() or {})

        if dst_ext == "woff":
            tt.flavor = "woff"
            if use_zopfli and _HAS_ZOPFLI:
                from fontTools.ttLib import sfnt
                sfnt.USE_ZOPFLI = True
                engine_used = "fontTools+zopfli"
            tt.save(str(temp_out))
        elif dst_ext == "woff2":
            tt.flavor = "woff2"
            tt.save(str(temp_out))
            engine_used = "fontTools+brotli"
        elif dst_ext == "eot":
            tt.flavor = None
            buf = io.BytesIO()
            tt.save(buf)
            temp_out.write_bytes(_wrap_sfnt_to_eot(buf.getvalue(), tt))
        else:
            tt.flavor = None
            tt.save(str(temp_out))
    else:
        raise ValueError(f"Unsupported font conversion route: .{src_ext} -> .{dst_ext}")

    _check_cancelled(cancel_event)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_out), str(dst))
    if progress_cb:
        progress_cb(1.0, "Font conversion complete")

    return FontConversionSummary(
        source_ext=src_ext,
        target_ext=dst_ext,
        engine_used=engine_used,
        glyph_count=glyph_count,
        cmap_count=cmap_count,
        variation_axes=axes_tags,
        fs_type=fs_type,
        warnings=warnings,
    )
