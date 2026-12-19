"""PDF, XPS, OXPS, PS, EPS operations and fidelity-first font inspection engine.

Uses PyMuPDF (`pymupdf`), `pikepdf`, `fontTools`, and optional Ghostscript (`gs`)
via `security.subprocess_safe.run_safe`. Never silently substitutes missing fonts
or silently rasterizes vector text.
"""

from __future__ import annotations

import html
import io
import os
import re
import sys
import threading
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.etree import ElementTree as ET

import pikepdf
import pymupdf
from fontTools.ttLib import TTCollection, TTFont
from PIL import Image

from core.models import (
    ConversionOptions,
    DangerousContentFlag,
    FidelityLevel,
    FileInspection,
    FontInfo,
    FontMissingAction,
    FormatCategory,
)
from security.archive_safe import inspect_archive
from security.dangerous_files import inspect_dangerous_file, parse_xml_safely
from security.subprocess_safe import run_safe
from security.validation import validate_input_file, validate_output_path

ProgressCallback = Callable[[float, str], None]

# Standard PDF Base-14 fonts (always built into PDF viewers & PyMuPDF/ReportLab)
PDF_BASE14_FONTS: frozenset[str] = frozenset(
    {
        "courier",
        "courier-bold",
        "courier-oblique",
        "courier-boldoblique",
        "helvetica",
        "helvetica-bold",
        "helvetica-oblique",
        "helvetica-boldoblique",
        "times-roman",
        "times-bold",
        "times-italic",
        "times-bolditalic",
        "symbol",
        "zapfdingbats",
    }
)

_SUBSET_PREFIX_RE = re.compile(r"^[A-Z]{6}\+(.+)$")
_STYLE_SUFFIX_RE = re.compile(
    r"[-,\s]*(bold\s*italic|bold\s*oblique|bold|italic|oblique|regular|medium|light|semibold|black|mt|psmt)$",
    re.IGNORECASE,
)
_LEGACY_INDIC_FONT_RE = re.compile(
    r"(?:krutidev|kruti\s*dev|devlys|chanakya|walkman|shivaji|kiran|dv-?tt|aps-?dv|shree-?dev|agra)",
    re.IGNORECASE,
)


def is_rtl_text(text: str) -> bool:
    """Return True if text contains Arabic, Hebrew, Syriac, or Thaana RTL characters."""
    for ch in text:
        cp = ord(ch)
        if (
            0x0590 <= cp <= 0x05FF
            or 0x0600 <= cp <= 0x06FF
            or 0x0700 <= cp <= 0x077F
            or 0x08A0 <= cp <= 0x08FF
            or 0xFB50 <= cp <= 0xFDFF
            or 0xFE70 <= cp <= 0xFEFF
        ):
            return True
    return False


def normalize_pdf_text(text: str) -> str:
    """Normalize extracted PDF text without mangling Indic conjuncts, ZWJ/ZWNJ, or CJK.

    - Converts NBSP (U+00A0) word separators to regular ASCII space.
    - Strips stray spaces immediately preceding Unicode combining marks (Mn/Mc),
      such as PyMuPDF's synthetic space before reordered Devanagari pre-base ि (U+093F).
    - Expands Latin presentation ligatures (U+FB00..U+FB06) and Arabic Presentation
      Forms (U+FB50..U+FDFF, U+FE70..U+FEFF) back to canonical Unicode letters.
    - Applies Unicode NFC (never NFKD/global NFKC) so Devanagari/Indic vowel signs,
      virama/halant conjuncts, nukta, and ZWJ/ZWNJ remain completely intact.
    """
    if not text:
        return ""
    text = text.replace("\xa0", " ")
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if 0xFB00 <= cp <= 0xFB06 or 0xFB50 <= cp <= 0xFDFF or 0xFE70 <= cp <= 0xFEFF:
            out.append(unicodedata.normalize("NFKC", ch))
        elif unicodedata.category(ch) in {"Mn", "Mc"}:
            while out and out[-1] == " ":
                out.pop()
            out.append(ch)
        else:
            out.append(ch)
    return unicodedata.normalize("NFC", "".join(out))


@lru_cache(maxsize=64)
def _system_font_family_from_file(font_path: Path) -> str | None:
    try:
        ext = font_path.suffix.lower()
        if ext in {".ttc", ".otc"}:
            ttc = TTCollection(str(font_path), lazy=True)
            tt = ttc.fonts[0]
            try:
                return _extract_family_name_from_tt(tt)
            finally:
                ttc.close()
        with TTFont(str(font_path), lazy=True, fontNumber=0) as tt:
            return _extract_family_name_from_tt(tt)
    except Exception:
        return None


def _extract_family_name_from_tt(tt: TTFont) -> str | None:
    name_table = tt.get("name")
    if name_table is None:
        return None
    # Prefer Typographic Family (16) then Font Family (1), English/Unicode platform first
    for target_id in (16, 1):
        for rec in name_table.names:
            if rec.nameID == target_id:
                try:
                    val = rec.toUnicode().strip()
                    if val:
                        return val
                except Exception:
                    continue
    return None


_ADOBE_UNI_SEQ_RE = re.compile(r"^uni((?:[0-9A-Fa-f]{4})+)$")
_ADOBE_U_CODE_RE = re.compile(r"^u([0-9A-Fa-f]{4,6})$")


def _decode_adobe_glyph_name(gname: str) -> str | None:
    """Decode Adobe glyph names (uni093F.05, uni09480902, u1F600) into Unicode text."""
    if not gname or gname == ".notdef":
        return None
    base = gname.split(".", 1)[0]
    m_uni = _ADOBE_UNI_SEQ_RE.match(base)
    if m_uni:
        hex_seq = m_uni.group(1)
        chars: list[str] = []
        for idx in range(0, len(hex_seq), 4):
            cp = int(hex_seq[idx : idx + 4], 16)
            if 0xD800 <= cp <= 0xDFFF or cp == 0:
                return None
            chars.append(chr(cp))
        return "".join(chars)
    m_u = _ADOBE_U_CODE_RE.match(base)
    if m_u:
        cp = int(m_u.group(1), 16)
        if 0 < cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
            return chr(cp)
    return None


def _build_gid_to_unicode_from_bytes(font_bytes: bytes) -> dict[int, str]:
    """Build GID -> Unicode string map using cmap, Adobe glyph names, and multi-pass GSUB expansion."""
    mapping: dict[int, str] = {}
    try:
        with TTFont(io.BytesIO(font_bytes), lazy=False) as tt:
            gorder = tt.getGlyphOrder()
            gid_by_name = {gname: idx for idx, gname in enumerate(gorder)}
            cmap = tt.getBestCmap() or {}
            g_to_str: dict[str, str] = {}
            for cp, gname in cmap.items():
                if gname not in g_to_str:
                    g_to_str[gname] = chr(cp)

            # Decode Adobe uniXXXX / uniXXXXYYYY / uXXXXX glyph names (ignoring .variant suffix)
            for gname in gorder:
                if gname not in g_to_str:
                    decoded = _decode_adobe_glyph_name(gname)
                    if decoded:
                        g_to_str[gname] = decoded

            gsub = tt.get("GSUB")
            if gsub and gsub.table and gsub.table.LookupList:
                for _ in range(5):
                    changed = False
                    for lkp in gsub.table.LookupList.Lookup:
                        for st in lkp.SubTable:
                            sub = st.ExtSubTable if hasattr(st, "ExtSubTable") else st
                            if hasattr(sub, "mapping") and isinstance(sub.mapping, dict):
                                for in_g, out_g in sub.mapping.items():
                                    if isinstance(out_g, str) and out_g not in g_to_str and in_g in g_to_str:
                                        g_to_str[out_g] = g_to_str[in_g]
                                        changed = True
                                    elif isinstance(out_g, (list, tuple)) and in_g not in g_to_str:
                                        if out_g and all(isinstance(c, str) and c in g_to_str for c in out_g):
                                            g_to_str[in_g] = "".join(g_to_str[c] for c in out_g)
                                            changed = True
                            if hasattr(sub, "ligatures") and isinstance(sub.ligatures, dict):
                                for first_g, lig_list in sub.ligatures.items():
                                    if first_g not in g_to_str:
                                        continue
                                    for lig in lig_list:
                                        if lig.LigGlyph in g_to_str:
                                            continue
                                        comps = [first_g] + list(lig.Component)
                                        if all(c in g_to_str for c in comps):
                                            g_to_str[lig.LigGlyph] = "".join(g_to_str[c] for c in comps)
                                            changed = True
                    if not changed:
                        break

            for gname, ustr in g_to_str.items():
                gid = gid_by_name.get(gname)
                if gid is not None:
                    mapping[gid] = ustr
    except Exception:
        pass
    return mapping


def _lookup_font_xref(raw_font_name: str, font_xrefs: dict[str, int]) -> int:
    if not raw_font_name:
        return 0
    return (
        font_xrefs.get(raw_font_name)
        or font_xrefs.get(normalize_font_name(raw_font_name))
        or font_xrefs.get(font_family_key(raw_font_name))
        or 0
    )


def resolve_pdf_font_family(
    pdf_doc: pymupdf.Document,
    raw_font_name: str,
    font_xrefs: dict[str, int],
    family_cache: dict[str, str],
    custom_font_paths: Iterable[Path] = (),
) -> str:
    """Resolve a PDF span font name (e.g. ABCDEF+NirmalaUI-Bold) to a clean family name."""
    if not raw_font_name:
        return ""
    if raw_font_name in family_cache:
        return family_cache[raw_font_name]

    norm = normalize_pdf_font_base(raw_font_name)
    resolved: str | None = None

    xref = _lookup_font_xref(raw_font_name, font_xrefs)
    if xref and xref > 0:
        try:
            _, fext, _, fbytes = pdf_doc.extract_font(xref)
            if fbytes and fext in {"ttf", "otf", "cff"}:
                with TTFont(io.BytesIO(fbytes), lazy=True) as tt:
                    resolved = _extract_family_name_from_tt(tt)
        except Exception:
            resolved = None

    if not resolved:
        sys_idx = discover_system_fonts(custom_font_paths)
        fpath = resolve_font_file(norm, sys_idx)
        if fpath is not None:
            resolved = _system_font_family_from_file(fpath)

    if not resolved:
        # Clean PostScript style suffixes cleanly (keep readable family)
        base = norm
        for _ in range(3):
            stripped = _STYLE_SUFFIX_RE.sub("", base).strip(" -_,")
            if stripped == base or not stripped:
                break
            base = stripped
        # Insert space on CamelCase joins like NirmalaUI -> Nirmala UI if no spaces
        if " " not in base and any(c.islower() for c in base) and any(c.isupper() for c in base[1:]):
            base = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base)
        resolved = base or norm

    family_cache[raw_font_name] = resolved
    return resolved


def normalize_pdf_font_base(name: str) -> str:
    return normalize_font_name(name)


def extract_pdf_page_dict_clean(
    pdf_doc: pymupdf.Document,
    page: pymupdf.Page,
    *,
    font_family_cache: dict[str, str] | None = None,
    gid_map_cache: dict[int, dict[int, str]] | None = None,
    custom_font_paths: Iterable[Path] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Extract page text dict with clean Unicode text, resolved font families, and glyph warnings.

    Disables PyMuPDF's TEXT_USE_CID_FOR_UNKNOWN_UNICODE so unmapped glyphs are surfaced as U+FFFD
    instead of silently turning into bogus characters, then attempts GSUB/cmap GID recovery.
    """
    fam_cache = font_family_cache if font_family_cache is not None else {}
    gid_cache = gid_map_cache if gid_map_cache is not None else {}
    warnings: list[str] = []

    font_xrefs: dict[str, int] = {}
    legacy_indic_fonts: set[str] = set()
    for f_entry in pdf_doc.get_page_fonts(page.number, full=True):
        xref = int(f_entry[0] or 0)
        basefont = f_entry[3] or f_entry[4] or ""
        if basefont:
            font_xrefs[basefont] = xref
            font_xrefs[normalize_font_name(basefont)] = xref
            fkey = font_family_key(basefont)
            if fkey:
                font_xrefs.setdefault(fkey, xref)
            if _LEGACY_INDIC_FONT_RE.search(basefont):
                legacy_indic_fonts.add(normalize_font_name(basefont))

    if legacy_indic_fonts:
        warnings.append(
            "Detected legacy non-Unicode Indic font encoding ("
            + ", ".join(sorted(legacy_indic_fonts))
            + "); characters may not map to standard Unicode without original font remapping."
        )

    clean_flags = (
        pymupdf.TEXTFLAGS_DICT
        & ~pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
        & ~pymupdf.TEXT_PRESERVE_LIGATURES
    )
    page_dict = page.get_text("dict", flags=clean_flags)

    # Check if any span has U+FFFD or PUA characters needing GID recovery or warning
    has_fffd = False
    pua_count = 0
    for blk in page_dict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            for sp in ln.get("spans", []):
                txt = sp.get("text", "")
                if "\ufffd" in txt:
                    has_fffd = True
                for ch in txt:
                    if 0xE000 <= ord(ch) <= 0xF8FF:
                        pua_count += 1

    recovered_queue: list[str | None] = []
    if has_fffd:
        trace_fffd: list[tuple[str, int, tuple[float, float] | None]] = []
        for tspan in page.get_texttrace():
            tfont = tspan.get("font", "") or ""
            for ch_entry in tspan.get("chars", []):
                if ch_entry and ch_entry[0] == 0xFFFD:
                    gid_val = int(ch_entry[1])
                    origin = ch_entry[2] if len(ch_entry) > 2 else None
                    trace_fffd.append((tfont, gid_val, origin))

        for raw_font, gid_val, _origin in trace_fffd:
            rec_str: str | None = None
            xref = _lookup_font_xref(raw_font, font_xrefs)
            if xref > 0 and xref not in gid_cache:
                try:
                    _, fext, _, fbytes = pdf_doc.extract_font(xref)
                    gid_cache[xref] = (
                        _build_gid_to_unicode_from_bytes(fbytes)
                        if fbytes and fext in {"ttf", "otf"}
                        else {}
                    )
                except Exception:
                    gid_cache[xref] = {}
            if xref > 0:
                rec_str = gid_cache.get(xref, {}).get(gid_val)
            recovered_queue.append(rec_str)

    unmapped_count = 0
    rec_cursor = 0
    for blk in page_dict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            for sp in ln.get("spans", []):
                raw_font = sp.get("font", "")
                sp["font_family"] = resolve_pdf_font_family(
                    pdf_doc, raw_font, font_xrefs, fam_cache, custom_font_paths=custom_font_paths
                )
                txt = sp.get("text", "")
                if "\ufffd" in txt:
                    rebuilt: list[str] = []
                    for ch in txt:
                        if ch == "\ufffd":
                            rec = recovered_queue[rec_cursor] if rec_cursor < len(recovered_queue) else None
                            rec_cursor += 1
                            if rec:
                                rebuilt.append(rec)
                            else:
                                rebuilt.append(ch)
                                unmapped_count += 1
                        else:
                            rebuilt.append(ch)
                    txt = "".join(rebuilt)

                sp["text"] = normalize_pdf_text(txt)

    if unmapped_count > 0 or pua_count > 0:
        warnings.append(
            f"Page {page.number + 1} contains unmapped/PUA PDF glyphs "
            f"(unmapped={unmapped_count}, pua={pua_count}) lacking complete /ToUnicode tables; "
            "consider FontMissingAction.VISUAL_PRESERVE if characters appear incomplete."
        )

    return page_dict, warnings


class PdfEngineError(RuntimeError):
    """Raised when a PDF/XPS/PS operation fails."""


class MissingFontsError(PdfEngineError):
    """Raised when required document fonts are missing and FontMissingAction is CANCEL/LOCATE_FONT."""

    def __init__(self, missing_fonts: list[str], message: str | None = None) -> None:
        self.missing_fonts = list(missing_fonts)
        msg = message or (
            "Required document fonts are not embedded and not installed on this system: "
            + ", ".join(missing_fonts)
            + ". Provide custom_font_paths, explicit font_substitutions, or choose VISUAL_PRESERVE / EXPORT_ORIGINAL."
        )
        super().__init__(msg)


def normalize_font_name(name: str) -> str:
    """Strip PDF subset tags (ABCDEF+) and normalize whitespace/casing for comparison."""
    cleaned = (name or "").strip().strip("'\"")
    m = _SUBSET_PREFIX_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    return cleaned


def font_family_key(name: str) -> str:
    """Normalize font name to a comparable lowercase family key."""
    base = normalize_font_name(name)
    # Remove trailing PostScript style suffixes repeatedly if needed
    for _ in range(3):
        stripped = _STYLE_SUFFIX_RE.sub("", base).strip(" -_,")
        if stripped == base or not stripped:
            break
        base = stripped
    return re.sub(r"[\s_\-]+", "", base).lower()


def _system_font_directories() -> list[Path]:
    dirs: list[Path] = []
    if sys.platform == "win32":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        dirs.append(Path(windir) / "Fonts")
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    elif sys.platform == "darwin":
        dirs.extend(
            [
                Path("/System/Library/Fonts"),
                Path("/Library/Fonts"),
                Path.home() / "Library" / "Fonts",
            ]
        )
    else:
        dirs.extend(
            [
                Path("/usr/share/fonts"),
                Path("/usr/local/share/fonts"),
                Path.home() / ".local" / "share" / "fonts",
                Path.home() / ".fonts",
            ]
        )
    return [d for d in dirs if d.is_dir()]


def _extract_names_from_ttfont(tt: TTFont) -> set[str]:
    names: set[str] = set()
    name_table = tt.get("name")
    if name_table is None:
        return names
    for rec in name_table.names:
        # nameID 1=Family, 4=Full Name, 6=PostScript Name, 16=Typographic Family
        if rec.nameID in (1, 4, 6, 16):
            try:
                val = rec.toUnicode().strip()
                if val:
                    names.add(val)
            except Exception:
                continue
    return names


def _index_font_file(path: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    ext = path.suffix.lower()
    try:
        if ext in {".ttc", ".otc"}:
            ttc = TTCollection(str(path), lazy=True)
            for font in ttc.fonts:
                for n in _extract_names_from_ttfont(font):
                    index.setdefault(font_family_key(n), path)
                    index.setdefault(n.lower(), path)
            ttc.close()
        elif ext in {".ttf", ".otf"}:
            with TTFont(str(path), lazy=True, fontNumber=0) as tt:
                for n in _extract_names_from_ttfont(tt):
                    index.setdefault(font_family_key(n), path)
                    index.setdefault(n.lower(), path)
    except Exception:
        # Fallback to stem if font header is unusual
        stem_key = font_family_key(path.stem)
        if stem_key:
            index.setdefault(stem_key, path)
    return index


@lru_cache(maxsize=1)
def _cached_system_font_index() -> dict[str, Path]:
    """Build a cached map of normalized font names -> font file paths on this machine."""
    index: dict[str, Path] = {}

    # Fast Windows registry lookup for standard system fonts first
    if sys.platform == "win32":
        try:
            import winreg

            fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
            reg_paths = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
            ]
            for hive, subkey in reg_paths:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        count = winreg.QueryInfoKey(key)[1]
                        for i in range(count):
                            val_name, val_data, _ = winreg.EnumValue(key, i)
                            if not isinstance(val_data, str):
                                continue
                            fpath = Path(val_data) if Path(val_data).is_absolute() else fonts_dir / val_data
                            if not fpath.is_file():
                                continue
                            clean_label = re.sub(r"\s*\([^)]*\)\s*$", "", val_name).strip()
                            for part in re.split(r"\s*&\s*", clean_label):
                                part = part.strip()
                                if part:
                                    index.setdefault(font_family_key(part), fpath)
                                    index.setdefault(part.lower(), fpath)
                except OSError:
                    continue
        except ImportError:
            pass

    # Scan font directories with fontTools for full accuracy (Linux/macOS + user fonts + fallback)
    for directory in _system_font_directories():
        for root, _, files in os.walk(directory):
            for fname in files:
                if Path(fname).suffix.lower() in {".ttf", ".otf", ".ttc", ".otc"}:
                    fpath = Path(root) / fname
                    stem_key = font_family_key(fpath.stem)
                    if stem_key and stem_key in index and sys.platform == "win32":
                        continue
                    for k, v in _index_font_file(fpath).items():
                        index.setdefault(k, v)
    return index


def discover_system_fonts(custom_font_paths: Iterable[Path] = ()) -> dict[str, Path]:
    """Return mapping of normalized font keys/names -> local font file paths."""
    merged = dict(_cached_system_font_index())
    for raw_path in custom_font_paths:
        p = Path(raw_path)
        if p.is_file() and p.suffix.lower() in {".ttf", ".otf", ".ttc", ".otc"}:
            merged.update(_index_font_file(p))
        elif p.is_dir():
            for child in p.rglob("*"):
                if child.is_file() and child.suffix.lower() in {".ttf", ".otf", ".ttc", ".otc"}:
                    merged.update(_index_font_file(child))
    return merged


def is_font_installed(font_name: str, font_index: dict[str, Path]) -> bool:
    """Return True if `font_name` is available locally (exact or normalized family match)."""
    norm = normalize_font_name(font_name)
    if not norm:
        return True
    if norm.lower() in font_index:
        return True
    key = font_family_key(norm)
    return bool(key and key in font_index)


def resolve_font_file(font_name: str, font_index: dict[str, Path]) -> Path | None:
    norm = normalize_font_name(font_name)
    if not norm:
        return None
    if norm.lower() in font_index:
        return font_index[norm.lower()]
    key = font_family_key(norm)
    return font_index.get(key)


def _detect_font_style(name: str) -> str:
    lower = name.lower()
    bold = "bold" in lower or "black" in lower or "heavy" in lower
    italic = "italic" in lower or "oblique" in lower
    if bold and italic:
        return "Bold Italic"
    if bold:
        return "Bold"
    if italic:
        return "Italic"
    return "Regular"


def check_fonts_against_system(
    referenced_fonts: Iterable[tuple[str, bool]],
    custom_font_paths: Iterable[Path] = (),
    treat_base14_as_builtin: bool = False,
) -> tuple[list[FontInfo], list[str]]:
    """Compare `(font_name, is_embedded)` entries against installed system fonts.

    Returns `(font_infos, missing_font_names)`.
    """
    font_index = discover_system_fonts(custom_font_paths)
    seen: dict[str, FontInfo] = {}
    missing: list[str] = []

    for raw_name, is_embedded in referenced_fonts:
        cleaned = (raw_name or "").strip()
        if not cleaned or cleaned.startswith("+"):
            continue
        is_subset = bool(_SUBSET_PREFIX_RE.match(cleaned))
        display_name = normalize_font_name(cleaned)
        installed = is_font_installed(display_name, font_index)
        if treat_base14_as_builtin and display_name.lower() in PDF_BASE14_FONTS:
            installed = True

        key = display_name.lower()
        existing = seen.get(key)
        if existing is not None:
            existing.embedded = existing.embedded or is_embedded
            existing.installed = existing.installed or installed
            existing.subset = existing.subset or is_subset
        else:
            seen[key] = FontInfo(
                name=display_name,
                embedded=is_embedded,
                installed=installed,
                subset=is_subset,
                style=_detect_font_style(display_name),
            )

    for info in seen.values():
        if not info.embedded and not info.installed:
            missing.append(info.name)

    return list(seen.values()), sorted(missing)


def enforce_font_policy(
    missing_fonts: list[str],
    options: ConversionOptions,
    *,
    allow_visual_preserve: bool = False,
    context_label: str = "document",
) -> list[str]:
    """Enforce `options.font_missing_action` without silent font substitution.

    Returns warnings list to attach to ConversionResult, or raises MissingFontsError.
    """
    if not missing_fonts:
        return []

    action = options.font_missing_action
    subs = {k.lower(): v for k, v in (options.font_substitutions or {}).items()}
    custom_idx = discover_system_fonts(options.custom_font_paths)

    unresolved: list[str] = []
    warnings: list[str] = []

    for font_name in missing_fonts:
        if is_font_installed(font_name, custom_idx):
            warnings.append(f"Resolved missing font '{font_name}' via custom_font_paths.")
            continue
        if action == FontMissingAction.EXPLICIT_SUBSTITUTE and font_name.lower() in subs:
            target_font = subs[font_name.lower()]
            warnings.append(f"Explicitly substituting missing font '{font_name}' -> '{target_font}'.")
            continue
        unresolved.append(font_name)

    if not unresolved:
        return warnings

    if action == FontMissingAction.VISUAL_PRESERVE and allow_visual_preserve:
        warnings.append(
            f"Missing fonts ({', '.join(unresolved)}) in {context_label}; preserving visual layout."
        )
        return warnings

    if action == FontMissingAction.EXPORT_ORIGINAL:
        warnings.append(
            f"Missing fonts ({', '.join(unresolved)}) in {context_label}; exporting original text/structure without font embedding."
        )
        return warnings

    if action == FontMissingAction.EXPLICIT_SUBSTITUTE:
        raise MissingFontsError(
            unresolved,
            "Explicit font substitution requested, but no substitution was provided for: "
            + ", ".join(unresolved),
        )

    raise MissingFontsError(unresolved)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def inspect_docx_fonts(path: Path, custom_font_paths: Iterable[Path] = ()) -> tuple[list[FontInfo], list[str]]:
    """Inspect fonts actually referenced in a DOCX/DOCM/DOTX/DOTM package."""
    try:
        inspect_archive(path, raise_on_violation=True)
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            embedded_names = {
                Path(n).stem.lower()
                for n in names
                if n.lower().startswith("word/fonts/")
            }
            theme_fonts: dict[str, str] = {}
            if "word/theme/theme1.xml" in names:
                root = parse_xml_safely(zf.read("word/theme/theme1.xml"))
                for elem in root.iter():
                    tag = _local_tag(elem.tag)
                    if tag == "majorFont":
                        for child in elem:
                            if _local_tag(child.tag) == "latin" and child.attrib.get("typeface"):
                                theme_fonts["major"] = child.attrib["typeface"]
                    elif tag == "minorFont":
                        for child in elem:
                            if _local_tag(child.tag) == "latin" and child.attrib.get("typeface"):
                                theme_fonts["minor"] = child.attrib["typeface"]

            referenced: set[str] = set()
            used_style_ids: set[str] = {"Normal"}
            body_parts = [
                n
                for n in names
                if n.startswith("word/")
                and n.endswith(".xml")
                and (
                    n == "word/document.xml"
                    or n.startswith(("word/header", "word/footer", "word/footnotes", "word/endnotes"))
                )
            ]

            def _collect_rfonts(node: ET.Element) -> None:
                for el in node.iter():
                    if _local_tag(el.tag) == "rFonts":
                        for attr, val in el.attrib.items():
                            lattr = _local_tag(attr)
                            if lattr in {"ascii", "hAnsi", "cs", "eastAsia"} and val:
                                referenced.add(val)
                            elif lattr in {"asciiTheme", "hAnsiTheme"} and val:
                                if "major" in val and "major" in theme_fonts:
                                    referenced.add(theme_fonts["major"])
                                elif "minor" in val and "minor" in theme_fonts:
                                    referenced.add(theme_fonts["minor"])

            for part in body_parts:
                root = parse_xml_safely(zf.read(part))
                _collect_rfonts(root)
                for el in root.iter():
                    if _local_tag(el.tag) in {"pStyle", "rStyle"}:
                        for attr, val in el.attrib.items():
                            if _local_tag(attr) == "val" and val:
                                used_style_ids.add(val)

            if "word/styles.xml" in names:
                sroot = parse_xml_safely(zf.read("word/styles.xml"))
                for el in sroot:
                    lt = _local_tag(el.tag)
                    if lt == "docDefaults":
                        _collect_rfonts(el)
                    elif lt == "style":
                        sid = ""
                        is_default = False
                        for attr, val in el.attrib.items():
                            la = _local_tag(attr)
                            if la == "styleId":
                                sid = val
                            elif la == "default" and val in {"1", "true"}:
                                is_default = True
                        if is_default or sid in used_style_ids:
                            _collect_rfonts(el)

            # Check fontTable.xml for explicit embed declarations
            embedded_declared: set[str] = set()
            if "word/fontTable.xml" in names and embedded_names:
                ft_root = parse_xml_safely(zf.read("word/fontTable.xml"))
                for elem in ft_root.iter():
                    if _local_tag(elem.tag) == "font":
                        fname = None
                        for attr, val in elem.attrib.items():
                            if _local_tag(attr) == "name":
                                fname = val
                        if fname:
                            for child in elem:
                                if _local_tag(child.tag).startswith("embed"):
                                    embedded_declared.add(fname.lower())
    except Exception:
        return [], []

    entries = [(fn, fn.lower() in embedded_declared) for fn in sorted(referenced)]
    return check_fonts_against_system(entries, custom_font_paths=custom_font_paths)


def inspect_pptx_fonts(path: Path, custom_font_paths: Iterable[Path] = ()) -> tuple[list[FontInfo], list[str]]:
    """Inspect fonts actually referenced in slides/masters of a PPTX/PPTM/PPSX/POTX package."""
    try:
        inspect_archive(path, raise_on_violation=True)
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            theme_major = ""
            theme_minor = ""
            for tname in sorted(n for n in names if n.startswith("ppt/theme/") and n.endswith(".xml")):
                troot = parse_xml_safely(zf.read(tname))
                for elem in troot.iter():
                    tag = _local_tag(elem.tag)
                    if tag == "majorFont":
                        for child in elem:
                            if _local_tag(child.tag) == "latin" and child.attrib.get("typeface"):
                                theme_major = child.attrib["typeface"]
                    elif tag == "minorFont":
                        for child in elem:
                            if _local_tag(child.tag) == "latin" and child.attrib.get("typeface"):
                                theme_minor = child.attrib["typeface"]

            embedded_fonts: set[str] = set()
            if "ppt/presentation.xml" in names:
                proot = parse_xml_safely(zf.read("ppt/presentation.xml"))
                for elem in proot.iter():
                    if _local_tag(elem.tag) == "embeddedFont":
                        for child in elem:
                            if _local_tag(child.tag) == "font" and child.attrib.get("typeface"):
                                embedded_fonts.add(child.attrib["typeface"].lower())

            referenced: set[str] = set()
            slide_parts = [
                n
                for n in names
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            ]
            for sp in slide_parts:
                sroot = parse_xml_safely(zf.read(sp))
                for elem in sroot.iter():
                    tag = _local_tag(elem.tag)
                    if tag in {"latin", "ea", "cs"}:
                        tf = elem.attrib.get("typeface", "").strip()
                        if not tf:
                            continue
                        if tf == "+mj-lt" and theme_major:
                            referenced.add(theme_major)
                        elif tf == "+mn-lt" and theme_minor:
                            referenced.add(theme_minor)
                        elif not tf.startswith("+"):
                            referenced.add(tf)
    except Exception:
        return [], []

    entries = [(fn, fn.lower() in embedded_fonts) for fn in sorted(referenced)]
    return check_fonts_against_system(entries, custom_font_paths=custom_font_paths)


def inspect_odf_fonts(path: Path, custom_font_paths: Iterable[Path] = ()) -> tuple[list[FontInfo], list[str]]:
    """Inspect fonts referenced in ODT/OTT/ODS/OTS/ODP/OTP packages."""
    try:
        inspect_archive(path, raise_on_violation=True)
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            embedded_files = {Path(n).stem.lower() for n in names if n.lower().startswith("fonts/")}
            referenced: set[str] = set()
            face_map: dict[str, str] = {}
            for xml_name in ("styles.xml", "content.xml"):
                if xml_name not in names:
                    continue
                root = parse_xml_safely(zf.read(xml_name))
                for elem in root.iter():
                    tag = _local_tag(elem.tag)
                    if tag == "font-face":
                        sname = None
                        sfamily = None
                        for attr, val in elem.attrib.items():
                            la = _local_tag(attr)
                            if la == "name":
                                sname = val
                            elif la == "font-family":
                                sfamily = val.strip("'\"")
                        if sname and sfamily:
                            face_map[sname] = sfamily
                    for attr, val in elem.attrib.items():
                        la = _local_tag(attr)
                        if la == "font-name" and val:
                            referenced.add(face_map.get(val, val))
                        elif la == "font-family" and val and tag != "font-face":
                            referenced.add(val.strip("'\""))
            if not referenced and face_map:
                referenced.update(face_map.values())
    except Exception:
        return [], []

    entries = [
        (fn, font_family_key(fn) in {font_family_key(e) for e in embedded_files})
        for fn in sorted(referenced)
    ]
    return check_fonts_against_system(entries, custom_font_paths=custom_font_paths)


def _parse_page_range(page_range: str | None, total_pages: int) -> list[int]:
    """Parse 1-based page range string like '1-3,5' into sorted 0-based page indices."""
    if total_pages <= 0:
        return []
    if not page_range or not page_range.strip():
        return list(range(total_pages))

    indices: set[int] = set()
    for part in page_range.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            start = max(1, int(left.strip())) if left.strip() else 1
            end = min(total_pages, int(right.strip())) if right.strip() else total_pages
            for p in range(start, end + 1):
                indices.add(p - 1)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                indices.add(p - 1)

    if not indices:
        raise PdfEngineError(f"Page range '{page_range}' selected no pages (total: {total_pages}).")
    return sorted(indices)


def inspect_pdf_like(
    path: Path,
    base_inspection: FileInspection | None = None,
    *,
    password: str | None = None,
    custom_font_paths: Iterable[Path] = (),
) -> FileInspection:
    """Deep-inspect a PDF, XPS, or OXPS file using PyMuPDF + dangerous-file scanner."""
    validated = validate_input_file(path, allow_symlinks=False)
    ext = validated.suffix.lower().lstrip(".")
    danger_report = inspect_dangerous_file(validated, raise_on_dangerous=False)

    flags = [
        DangerousContentFlag(
            category=f.category,
            severity=f.severity.value,
            description=f.description,
            details={"title": f.title, "location": f.location},
        )
        for f in danger_report.findings
    ]

    info = base_inspection or FileInspection(
        path=validated,
        filename=validated.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.DOCUMENT,
        mime_type="application/pdf" if ext == "pdf" else "application/vnd.ms-xpsdocument",
        confidence=1.0,
        file_size_bytes=validated.stat().st_size,
    )
    info.dangerous_flags = flags

    try:
        doc = pymupdf.open(str(validated))
    except Exception as exc:
        info.is_corrupted = True
        info.corruption_details = str(exc)
        return info

    with doc:
        if doc.needs_pass:
            info.is_encrypted = True
            info.encryption_details = "Document requires a password."
            if password:
                if not doc.authenticate(password):
                    info.warnings.append("Provided password failed to unlock document.")
                    return info
            else:
                return info

        info.page_count = doc.page_count
        if doc.page_count > 0:
            rect = doc[0].rect
            info.dimensions = (int(round(rect.width)), int(round(rect.height)))
            info.technical_details["page_width_pt"] = round(rect.width, 2)
            info.technical_details["page_height_pt"] = round(rect.height, 2)
            info.technical_details["orientation"] = "landscape" if rect.width > rect.height else "portrait"

        meta = {k: v for k, v in (doc.metadata or {}).items() if v}
        info.metadata.update(meta)

        toc = doc.get_toc()
        info.technical_details["bookmarks_count"] = len(toc)

        # Font inspection across pages
        raw_fonts: list[tuple[str, bool]] = []
        annot_count = 0
        link_count = 0
        for pno in range(doc.page_count):
            for f_entry in doc.get_page_fonts(pno, full=True):
                # (xref, ext, type, basefont, name, encoding, referencer)
                xref = f_entry[0]
                font_ext = f_entry[1]
                basefont = f_entry[3] or f_entry[4] or ""
                is_embedded = bool(xref and xref > 0 and font_ext and font_ext != "n/a")
                if basefont:
                    raw_fonts.append((basefont, is_embedded))
            page = doc[pno]
            link_count += len(page.get_links())
            annot_count += sum(1 for _ in page.annots() or [])

        font_infos, missing = check_fonts_against_system(
            raw_fonts,
            custom_font_paths=custom_font_paths,
            treat_base14_as_builtin=True,
        )
        info.fonts = font_infos
        info.missing_fonts = missing
        info.technical_details["links_count"] = link_count
        info.technical_details["annotations_count"] = annot_count
        if missing:
            info.warnings.append(f"Missing unembedded fonts: {', '.join(missing)}")

    return info


def apply_pdf_metadata(
    pdf_path: Path,
    metadata: dict[str, Any] | None = None,
    toc: list[list[Any]] | None = None,
) -> None:
    """Safely update PDF metadata/bookmarks in place on a newly generated target PDF."""
    if not metadata and not toc:
        return
    raw_bytes = pdf_path.read_bytes()
    with pymupdf.open("pdf", raw_bytes) as doc:
        if metadata:
            clean_meta = {
                k: str(v)
                for k, v in metadata.items()
                if k in {"title", "author", "subject", "keywords", "creator", "producer"} and v
            }
            if clean_meta:
                doc.set_metadata(clean_meta)
        if toc:
            try:
                doc.set_toc(toc)
            except Exception:
                pass
        doc.save(str(pdf_path), garbage=2, deflate=True)


def html_to_pdf(
    html_content: str,
    target_path: Path,
    *,
    page_width_pt: float = 595.0,
    page_height_pt: float = 842.0,
    margin_pt: tuple[float, float, float, float] = (54.0, 54.0, 54.0, 54.0),
    metadata: dict[str, Any] | None = None,
    toc: list[list[Any]] | None = None,
    archive_base: Path | None = None,
    header_text: str = "",
    footer_text: str = "",
) -> None:
    """Render HTML+CSS to PDF using PyMuPDF Story with page size, margins, headers/footers, and metadata."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    top_m, right_m, bottom_m, left_m = margin_pt
    mediabox = pymupdf.Rect(0, 0, page_width_pt, page_height_pt)
    where = pymupdf.Rect(
        left_m,
        top_m,
        max(left_m + 50, page_width_pt - right_m),
        max(top_m + 50, page_height_pt - bottom_m),
    )

    archive = pymupdf.Archive(str(archive_base)) if archive_base and archive_base.exists() else None
    if archive is None and any(ord(ch) > 127 for ch in html_content):
        # Inject local system Unicode font fallbacks so non-English scripts render properly
        sys_idx = discover_system_fonts()
        fallback_candidates = [
            ("UFC-Latin", "Arial"),
            ("UFC-Segoe", "Segoe UI"),
            ("UFC-Indic", "Nirmala UI"),
            ("UFC-CJK", "Microsoft YaHei"),
            ("UFC-Korean", "Malgun Gothic"),
            ("UFC-Arabic", "Tahoma"),
        ]
        face_css: list[str] = []
        face_names: list[str] = []
        arch_dirs: set[Path] = set()
        for css_fam, sys_name in fallback_candidates:
            fpath = resolve_font_file(sys_name, sys_idx)
            if fpath is not None and fpath.is_file():
                arch_dirs.add(fpath.parent)
                face_css.append(f"@font-face {{ font-family: '{css_fam}'; src: url('{fpath.name}'); }}")
                face_names.append(f"'{css_fam}'")
        if arch_dirs and face_css:
            archive = pymupdf.Archive()
            for d in sorted(arch_dirs):
                archive.add(str(d))
            injected_style = (
                "<style>"
                + "".join(face_css)
                + f"body,p,h1,h2,h3,h4,td,th,li,span{{font-family:{','.join(face_names)},sans-serif;}}"
                + "</style>"
            )
            if "</head>" in html_content:
                html_content = html_content.replace("</head>", f"{injected_style}</head>", 1)
            else:
                html_content = injected_style + html_content

    story = pymupdf.Story(html=html_content, archive=archive)

    needs_post = bool(header_text or footer_text or metadata or toc)
    raw_dest = target_path.with_suffix(".raw_story_tmp.pdf") if needs_post else target_path
    writer = pymupdf.DocumentWriter(str(raw_dest))

    page_num = 0
    more = True
    while more:
        page_num += 1
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev, None)
        writer.end_page()
    writer.close()

    if needs_post:
        try:
            raw_bytes = raw_dest.read_bytes()
            with pymupdf.open("pdf", raw_bytes) as doc:
                if header_text or footer_text:
                    total = doc.page_count
                    for idx, page in enumerate(doc, start=1):
                        if header_text:
                            page.insert_text(
                                pymupdf.Point(left_m, max(18.0, top_m * 0.5)),
                                header_text.replace("{page}", str(idx)).replace("{pages}", str(total)),
                                fontsize=8.5,
                                color=(0.35, 0.35, 0.35),
                            )
                        if footer_text:
                            page.insert_text(
                                pymupdf.Point(left_m, page_height_pt - max(18.0, bottom_m * 0.45)),
                                footer_text.replace("{page}", str(idx)).replace("{pages}", str(total)),
                                fontsize=8.5,
                                color=(0.35, 0.35, 0.35),
                            )
                if metadata:
                    clean_meta = {
                        k: str(v)
                        for k, v in metadata.items()
                        if k in {"title", "author", "subject", "keywords", "creator", "producer"} and v
                    }
                    if clean_meta:
                        doc.set_metadata(clean_meta)
                if toc:
                    try:
                        doc.set_toc(toc)
                    except Exception:
                        pass
                doc.save(str(target_path), garbage=2, deflate=True)
        finally:
            if raw_dest.exists():
                try:
                    raw_dest.unlink()
                except OSError:
                    pass


def _open_pdf_or_xps(source_path: Path, password: str | None = None) -> pymupdf.Document:
    validated = validate_input_file(source_path, allow_symlinks=False)
    doc = pymupdf.open(str(validated))
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            doc.close()
            raise PdfEngineError("Source document is encrypted; valid password required.")
    return doc


def _check_pdf_fonts_for_conversion(
    doc: pymupdf.Document,
    options: ConversionOptions,
    *,
    allow_visual_preserve: bool,
) -> list[str]:
    raw_fonts: list[tuple[str, bool]] = []
    for pno in range(doc.page_count):
        for f_entry in doc.get_page_fonts(pno, full=True):
            xref = f_entry[0]
            font_ext = f_entry[1]
            basefont = f_entry[3] or f_entry[4] or ""
            is_embedded = bool(xref and xref > 0 and font_ext and font_ext != "n/a")
            if basefont:
                raw_fonts.append((basefont, is_embedded))
    _, missing = check_fonts_against_system(
        raw_fonts,
        custom_font_paths=options.custom_font_paths,
        treat_base14_as_builtin=True,
    )
    return enforce_font_policy(
        missing,
        options,
        allow_visual_preserve=allow_visual_preserve,
        context_label=doc.name or "PDF",
    )


def convert_pdf_to_pdf(
    source_path: Path,
    target_path: Path,
    options: ConversionOptions,
    work_dir: Path,
    *,
    ghostscript_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Optimize, extract page ranges, decrypt, or produce PDF/A from a PDF."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    if progress_cb:
        progress_cb(15.0, "Inspecting PDF structure and fonts")

    with _open_pdf_or_xps(source_path, options.password) as doc:
        warnings.extend(_check_pdf_fonts_for_conversion(doc, options, allow_visual_preserve=True))
        pages = _parse_page_range(options.page_range, doc.page_count)

    if cancel_event and cancel_event.is_set():
        raise PdfEngineError("Conversion cancelled.")

    if options.pdfa and ghostscript_exe is not None:
        if progress_cb:
            progress_cb(50.0, "Converting to PDF/A via Ghostscript")
        args = [
            str(ghostscript_exe),
            "-dPDFA=2",
            "-dBATCH",
            "-dNOPAUSE",
            "-dNOOUTERSAVE",
            "-sProcessColorModel=DeviceRGB",
            "-sDEVICE=pdfwrite",
            "-dPDFACompatibilityPolicy=1",
            f"-sOutputFile={target_path}",
            str(source_path),
        ]
        run_safe(args, cwd=work_dir, timeout_seconds=options.timeout_seconds, cancel_event=cancel_event, check=True)
        return warnings, {"engine": "ghostscript", "pdfa": True}

    if options.pdfa and ghostscript_exe is None:
        warnings.append("Ghostscript not installed; writing standard lossless PDF with pikepdf instead of PDF/A-2.")

    if progress_cb:
        progress_cb(60.0, "Writing lossless PDF via pikepdf")

    open_kwargs: dict[str, Any] = {}
    if options.password:
        open_kwargs["password"] = options.password

    with pikepdf.open(source_path, **open_kwargs) as pdf:
        if options.page_range:
            out_pdf = pikepdf.Pdf.new()
            for idx in pages:
                out_pdf.pages.append(pdf.pages[idx])
            if options.preserve_metadata:
                with out_pdf.open_metadata() as dst_meta:
                    with pdf.open_metadata() as src_meta:
                        for k in src_meta:
                            dst_meta[k] = src_meta[k]
                out_pdf.docinfo.update(pdf.docinfo)
            out_pdf.save(target_path, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)
        else:
            if not options.preserve_metadata:
                for k in list(pdf.docinfo.keys()):
                    del pdf.docinfo[k]
            pdf.save(target_path, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate)

    if progress_cb:
        progress_cb(100.0, "PDF complete")
    return warnings, {"engine": "pikepdf", "pages": len(pages)}


def convert_xps_to_pdf(
    source_path: Path,
    target_path: Path,
    options: ConversionOptions,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Convert XPS / OXPS to PDF natively via PyMuPDF."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if progress_cb:
        progress_cb(20.0, "Opening XPS/OXPS document")

    with _open_pdf_or_xps(source_path, options.password) as doc:
        warnings = _check_pdf_fonts_for_conversion(doc, options, allow_visual_preserve=True)
        if cancel_event and cancel_event.is_set():
            raise PdfEngineError("Conversion cancelled.")
        if progress_cb:
            progress_cb(65.0, "Converting XPS/OXPS pages to PDF")
        pdf_bytes = doc.convert_to_pdf()
        with pymupdf.open("pdf", pdf_bytes) as pdf_doc:
            if options.page_range:
                pages = _parse_page_range(options.page_range, pdf_doc.page_count)
                out_doc = pymupdf.open()
                for idx in pages:
                    out_doc.insert_pdf(pdf_doc, from_page=idx, to_page=idx)
                if options.preserve_metadata and doc.metadata:
                    out_doc.set_metadata({k: v for k, v in doc.metadata.items() if v})
                out_doc.save(str(target_path), garbage=2, deflate=True)
                out_doc.close()
                page_count = len(pages)
            else:
                if options.preserve_metadata and doc.metadata:
                    pdf_doc.set_metadata({k: v for k, v in doc.metadata.items() if v})
                pdf_doc.save(str(target_path), garbage=2, deflate=True)
                page_count = pdf_doc.page_count

    if progress_cb:
        progress_cb(100.0, "XPS/OXPS to PDF complete")
    return warnings, {"engine": "pymupdf", "pages": page_count}


def extract_pdf_like_text(
    source_path: Path,
    target_path: Path,
    target_ext: str,
    options: ConversionOptions,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Convert PDF / XPS / OXPS to TXT, MD, HTML, XHTML, or XML using PyMuPDF."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ext = target_ext.lower().lstrip(".")

    with _open_pdf_or_xps(source_path, options.password) as doc:
        warnings = _check_pdf_fonts_for_conversion(doc, options, allow_visual_preserve=True)
        pages = _parse_page_range(options.page_range, doc.page_count)
        meta = doc.metadata or {}
        title = meta.get("title") or source_path.stem
        toc = doc.get_toc()

        if ext == "txt":
            chunks: list[str] = []
            fam_cache: dict[str, str] = {}
            gid_cache: dict[int, dict[int, str]] = {}
            for i, pno in enumerate(pages):
                if cancel_event and cancel_event.is_set():
                    raise PdfEngineError("Conversion cancelled.")
                if progress_cb:
                    progress_cb(15.0 + 75.0 * (i + 1) / max(1, len(pages)), f"Extracting page {pno + 1}")
                pdict, pwarns = extract_pdf_page_dict_clean(
                    doc,
                    doc[pno],
                    font_family_cache=fam_cache,
                    gid_map_cache=gid_cache,
                    custom_font_paths=options.custom_font_paths,
                )
                for pw in pwarns:
                    if pw not in warnings:
                        warnings.append(pw)
                page_lines: list[str] = []
                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for ln in blk.get("lines", []):
                        line_str = normalize_pdf_text("".join(sp.get("text", "") for sp in ln.get("spans", [])))
                        if line_str.strip():
                            page_lines.append(line_str.rstrip())
                if page_lines:
                    chunks.append("\n".join(page_lines))
            output_text = "\n\n".join(chunks) + "\n"
            target_path.write_text(output_text, encoding=options.encoding or "utf-8")

        elif ext == "md":
            md_parts: list[str] = []
            fam_cache = {}
            gid_cache = {}
            if options.preserve_metadata and meta.get("title"):
                md_parts.append(f"# {meta['title']}\n")
            for i, pno in enumerate(pages):
                if cancel_event and cancel_event.is_set():
                    raise PdfEngineError("Conversion cancelled.")
                if progress_cb:
                    progress_cb(15.0 + 75.0 * (i + 1) / max(1, len(pages)), f"Converting page {pno + 1} to Markdown")
                page = doc[pno]
                links = page.get_links()
                page_dict, pwarns = extract_pdf_page_dict_clean(
                    doc,
                    page,
                    font_family_cache=fam_cache,
                    gid_map_cache=gid_cache,
                    custom_font_paths=options.custom_font_paths,
                )
                for pw in pwarns:
                    if pw not in warnings:
                        warnings.append(pw)
                # Estimate body font size from spans
                span_sizes = [
                    span.get("size", 11.0)
                    for blk in page_dict.get("blocks", [])
                    if blk.get("type") == 0
                    for line in blk.get("lines", [])
                    for span in line.get("spans", [])
                    if span.get("text", "").strip()
                ]
                body_size = sorted(span_sizes)[len(span_sizes) // 2] if span_sizes else 11.0

                for blk in page_dict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    para_lines: list[str] = []
                    max_size = 0.0
                    all_bold = True
                    for line in blk.get("lines", []):
                        line_txt_parts: list[str] = []
                        for span in line.get("spans", []):
                            stxt = span.get("text", "")
                            if not stxt:
                                continue
                            ssize = float(span.get("size", body_size))
                            max_size = max(max_size, ssize)
                            flags = int(span.get("flags", 0))
                            is_bold = bool(flags & 16)
                            is_italic = bool(flags & 2)
                            if stxt.strip() and not is_bold:
                                all_bold = False
                            piece = stxt
                            if stxt.strip():
                                if is_bold and is_italic:
                                    piece = f"***{stxt.strip()}***"
                                elif is_bold:
                                    piece = f"**{stxt.strip()}**"
                                elif is_italic:
                                    piece = f"*{stxt.strip()}*"
                                if stxt.startswith(" "):
                                    piece = " " + piece
                                if stxt.endswith(" "):
                                    piece = piece + " "
                            line_txt_parts.append(piece)
                        joined = "".join(line_txt_parts).strip()
                        if joined:
                            para_lines.append(joined)
                    if not para_lines:
                        continue
                    block_text = " ".join(para_lines)
                    if max_size >= body_size * 1.45:
                        clean_h = block_text.replace("**", "").replace("*", "")
                        md_parts.append(f"## {clean_h}")
                    elif max_size >= body_size * 1.2 or (all_bold and len(block_text) < 90):
                        clean_h = block_text.replace("**", "").replace("*", "")
                        md_parts.append(f"### {clean_h}")
                    else:
                        md_parts.append(block_text)

                # Append page external links if any
                ext_uris = [lnk.get("uri") for lnk in links if lnk.get("uri")]
                if ext_uris:
                    md_parts.append("\n".join(f"- [{u}]({u})" for u in dict.fromkeys(ext_uris)))

            if toc and len(md_parts) <= 1:
                md_parts.append("\n".join(f"{'  ' * (lvl - 1)}- {t}" for lvl, t, *_ in toc))

            target_path.write_text("\n\n".join(md_parts) + "\n", encoding=options.encoding or "utf-8")

        elif ext in {"html", "xhtml"}:
            page_divs: list[str] = []
            for i, pno in enumerate(pages):
                if cancel_event and cancel_event.is_set():
                    raise PdfEngineError("Conversion cancelled.")
                if progress_cb:
                    progress_cb(15.0 + 75.0 * (i + 1) / max(1, len(pages)), f"Exporting page {pno + 1} to {ext.upper()}")
                raw_html = doc[pno].get_text("xhtml" if ext == "xhtml" else "html")
                page_divs.append(f'<section class="pdf-page" data-page="{pno + 1}">\n{raw_html}\n</section>')

            meta_tags = [f'<meta name="title" content="{html.escape(str(title))}" />']
            if options.preserve_metadata:
                for mk in ("author", "subject", "keywords", "creator"):
                    if meta.get(mk):
                        meta_tags.append(f'<meta name="{mk}" content="{html.escape(str(meta[mk]))}" />')

            if ext == "xhtml":
                content = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE html>\n'
                    '<html xmlns="http://www.w3.org/1999/xhtml">\n'
                    "<head>\n"
                    '  <meta charset="utf-8" />\n'
                    f"  <title>{html.escape(str(title))}</title>\n"
                    + "\n".join(f"  {m}" for m in meta_tags)
                    + "\n  <style>body{font-family:sans-serif;margin:2rem auto;max-width:900px;line-height:1.5}.pdf-page{margin-bottom:2rem;padding-bottom:1.5rem;border-bottom:1px solid #ddd}</style>\n"
                    "</head>\n<body>\n"
                    + "\n".join(page_divs)
                    + "\n</body>\n</html>\n"
                )
            else:
                content = (
                    "<!DOCTYPE html>\n<html>\n<head>\n"
                    '  <meta charset="utf-8">\n'
                    f"  <title>{html.escape(str(title))}</title>\n"
                    + "\n".join(f"  {m}" for m in meta_tags)
                    + "\n  <style>body{font-family:sans-serif;margin:2rem auto;max-width:900px;line-height:1.5}.pdf-page{margin-bottom:2rem;padding-bottom:1.5rem;border-bottom:1px solid #ddd}</style>\n"
                    "</head>\n<body>\n"
                    + "\n".join(page_divs)
                    + "\n</body>\n</html>\n"
                )
            target_path.write_text(content, encoding=options.encoding or "utf-8")

        elif ext == "xml":
            root = ET.Element("document", attrib={"source": source_path.name, "pages": str(len(pages))})
            if options.preserve_metadata and meta:
                meta_el = ET.SubElement(root, "metadata")
                for k, v in meta.items():
                    if v:
                        item = ET.SubElement(meta_el, "entry", attrib={"key": str(k)})
                        item.text = str(v)
            for i, pno in enumerate(pages):
                if cancel_event and cancel_event.is_set():
                    raise PdfEngineError("Conversion cancelled.")
                if progress_cb:
                    progress_cb(15.0 + 75.0 * (i + 1) / max(1, len(pages)), f"Extracting XML page {pno + 1}")
                page_xml_str = doc[pno].get_text("xml")
                try:
                    page_el = ET.fromstring(page_xml_str)
                    root.append(page_el)
                except ET.ParseError:
                    fallback = ET.SubElement(root, "page", attrib={"number": str(pno + 1)})
                    fallback.text = doc[pno].get_text("text")
            tree = ET.ElementTree(root)
            ET.indent(tree, space="  ")
            tree.write(str(target_path), encoding="utf-8", xml_declaration=True)
        else:
            raise PdfEngineError(f"Unsupported PDF text extraction target: .{ext}")

        return warnings, {"engine": "pymupdf", "pages": len(pages)}


def render_pdf_like_to_image_or_svg(
    source_path: Path,
    target_path: Path,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], list[Path], dict[str, Any]]:
    """Render PDF / XPS / OXPS pages to SVG (vector) or PNG/JPG/WEBP/TIFF/BMP (raster)."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ext = target_ext.lower().lstrip(".")
    dpi = options.dpi or 150
    additional_outputs: list[Path] = []

    with _open_pdf_or_xps(source_path, options.password) as doc:
        warnings = _check_pdf_fonts_for_conversion(doc, options, allow_visual_preserve=True)
        pages = _parse_page_range(options.page_range, doc.page_count)

        if ext == "svg":
            svg_text = doc[pages[0]].get_svg_image(text_as_path=False)
            target_path.write_text(svg_text, encoding="utf-8")
            for idx, pno in enumerate(pages[1:], start=2):
                if cancel_event and cancel_event.is_set():
                    raise PdfEngineError("Conversion cancelled.")
                extra_out = target_path.with_name(f"{target_path.stem}_page{pno + 1}.svg")
                extra_out.write_text(doc[pno].get_svg_image(text_as_path=False), encoding="utf-8")
                additional_outputs.append(extra_out)
            if len(pages) > 1:
                warnings.append(f"Multi-page document exported as {len(pages)} SVG files.")
            if progress_cb:
                progress_cb(100.0, "SVG export complete")
            return warnings, additional_outputs, {"engine": "pymupdf", "pages": len(pages), "vector": True}

        warnings.append(
            f"Rasterizing vector document pages to {ext.upper()} at {dpi} DPI; selectable text and vectors are flattened."
        )
        alpha = options.preserve_alpha and ext in {"png", "webp", "tiff"}
        pil_images: list[Image.Image] = []
        for i, pno in enumerate(pages):
            if cancel_event and cancel_event.is_set():
                raise PdfEngineError("Conversion cancelled.")
            if progress_cb:
                progress_cb(10.0 + 80.0 * (i + 1) / max(1, len(pages)), f"Rendering page {pno + 1}")
            pix = doc[pno].get_pixmap(dpi=dpi, alpha=alpha)
            mode = "RGBA" if pix.alpha else "RGB"
            img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
            if options.resize:
                img = img.resize(options.resize, Image.Resampling.LANCZOS)
            pil_images.append(img)

        quality = options.quality if options.quality is not None else 92
        if ext == "tiff" and len(pil_images) > 1:
            pil_images[0].save(
                str(target_path),
                format="TIFF",
                save_all=True,
                append_images=pil_images[1:],
                compression="tiff_deflate",
                dpi=(dpi, dpi),
            )
        else:
            save_kwargs: dict[str, Any] = {"dpi": (dpi, dpi)}
            if ext in {"jpg", "jpeg"}:
                pil_fmt = "JPEG"
                save_kwargs["quality"] = quality
                img0 = pil_images[0].convert("RGB")
            elif ext == "webp":
                pil_fmt = "WEBP"
                save_kwargs["quality"] = quality
                img0 = pil_images[0]
            elif ext == "bmp":
                pil_fmt = "BMP"
                img0 = pil_images[0].convert("RGB")
            elif ext == "tiff":
                pil_fmt = "TIFF"
                save_kwargs["compression"] = "tiff_deflate"
                img0 = pil_images[0]
            else:
                pil_fmt = "PNG"
                img0 = pil_images[0]
            img0.save(str(target_path), format=pil_fmt, **save_kwargs)

            for pno, img in zip(pages[1:], pil_images[1:]):
                extra_out = target_path.with_name(f"{target_path.stem}_page{pno + 1}.{ext}")
                img_to_save = img.convert("RGB") if ext in {"jpg", "jpeg", "bmp"} else img
                img_to_save.save(str(extra_out), format=pil_fmt, **save_kwargs)
                additional_outputs.append(extra_out)

    if progress_cb:
        progress_cb(100.0, f"{ext.upper()} rendering complete")
    return warnings, additional_outputs, {"engine": "pymupdf", "pages": len(pages), "dpi": dpi}


def convert_ps_eps_via_ghostscript(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    ghostscript_exe: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Convert between PS, EPS, and PDF using Ghostscript safely."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    dst = target_ext.lower().lstrip(".")

    device_map = {
        "pdf": "pdfwrite",
        "ps": "ps2write",
        "eps": "eps2write",
    }
    device = device_map.get(dst)
    if not device:
        raise PdfEngineError(f"Unsupported Ghostscript target: .{dst}")

    if progress_cb:
        progress_cb(25.0, f"Running Ghostscript ({device})")

    args = [
        str(ghostscript_exe),
        "-dBATCH",
        "-dNOPAUSE",
        "-dSAFER",
        f"-sDEVICE={device}",
        f"-sOutputFile={target_path}",
        str(source_path),
    ]
    run_safe(args, cwd=work_dir, timeout_seconds=options.timeout_seconds, cancel_event=cancel_event, check=True)
    if progress_cb:
        progress_cb(100.0, "Ghostscript conversion complete")
    return [], {"engine": "ghostscript", "device": device}
