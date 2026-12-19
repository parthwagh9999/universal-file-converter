"""Pure-Python & FFmpeg subtitle inspection and conversion engine (11 formats)."""

from __future__ import annotations

import html
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import chardet
import defusedxml.ElementTree as DefusedET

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

SUBTITLE_EXTENSIONS: frozenset[str] = frozenset(
    {"srt", "vtt", "ass", "ssa", "sub", "lrc", "sbv", "ttml", "dfxp", "sami", "stl"}
)


@dataclass
class SubtitleCue:
    """Canonical subtitle cue representation."""

    start_ms: int
    end_ms: int
    text: str
    style: str = "Default"
    actor: str = ""
    layer: int = 0


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Subtitle conversion cancelled by user.")


def _emit(progress_cb: ProgressCallback | None, pct: float, msg: str) -> None:
    if progress_cb is not None:
        progress_cb(pct / 100.0 if pct > 1.0 else pct, msg)


def _decode_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        det = chardet.detect(raw)
        enc = det.get("encoding") or "cp1252"
        return raw.decode(enc, errors="replace")


def _parse_hms_ms(ts: str) -> int:
    """Parse timestamps like HH:MM:SS,mmm / H:MM:SS.mmm / MM:SS.xx / 12.5s / 1500ms."""
    s = ts.strip()
    if s.endswith("ms"):
        return int(round(float(s[:-2])))
    if s.endswith("s"):
        return int(round(float(s[:-1]) * 1000.0))
    s = s.replace(",", ".")
    parts = s.split(":")
    if len(parts) == 3:
        h = int(parts[0])
        m = int(parts[1])
        sec = float(parts[2])
        return int(round((h * 3600 + m * 60 + sec) * 1000.0))
    if len(parts) == 2:
        m = int(parts[0])
        sec = float(parts[1])
        return int(round((m * 60 + sec) * 1000.0))
    return int(round(float(s) * 1000.0))


def _fmt_srt_time(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def _fmt_vtt_time(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"


def _fmt_sbv_time(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h}:{m:02d}:{s:02d}.{milli:03d}"


def _fmt_ass_time(ms: int) -> str:
    ms = max(0, ms)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    cs = min(99, round(milli / 10.0))
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _fmt_stl_time(ms: int, fps: float = 25.0) -> str:
    ms = max(0, ms)
    total_sec = ms // 1000
    rem_ms = ms % 1000
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    ff = min(int(fps) - 1, int((rem_ms / 1000.0) * fps))
    return f"{h:02d}:{m:02d}:{s:02d}:{ff:02d}"


def _parse_stl_time(ts: str, fps: float = 25.0) -> int:
    parts = ts.strip().split(":")
    if len(parts) != 4:
        return _parse_hms_ms(ts)
    h, m, s, ff = (int(p) for p in parts)
    return ((h * 3600 + m * 60 + s) * 1000) + int(round((ff / fps) * 1000.0))


def _strip_ass_tags(text: str) -> str:
    t = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    # Convert basic italic/bold override tags to HTML-like tags, strip others
    t = re.sub(r"\{\\i1\}", "<i>", t)
    t = re.sub(r"\{\\i0\}", "</i>", t)
    t = re.sub(r"\{\\b1\}", "<b>", t)
    t = re.sub(r"\{\\b0\}", "</b>", t)
    t = re.sub(r"\{\\u1\}", "<u>", t)
    t = re.sub(r"\{\\u0\}", "</u>", t)
    t = re.sub(r"\{[^}]*\}", "", t)
    return t


def _html_tags_to_ass(text: str) -> str:
    t = text.replace("\r\n", "\n").replace("\n", "\\N")
    t = re.sub(r"(?i)<i>", r"{\\i1}", t)
    t = re.sub(r"(?i)</i>", r"{\\i0}", t)
    t = re.sub(r"(?i)<b>", r"{\\b1}", t)
    t = re.sub(r"(?i)</b>", r"{\\b0}", t)
    t = re.sub(r"(?i)<u>", r"{\\u1}", t)
    t = re.sub(r"(?i)</u>", r"{\\u0}", t)
    t = re.sub(r"<[^>]+>", "", t)
    return t


def _strip_all_markup(text: str) -> str:
    t = re.sub(r"(?i)<br\s*/?>", "\n", text)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"\{[^}]*\}", "", t)
    return html.unescape(t).strip()


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def _parse_srt(text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
    for blk in blocks:
        lines = [ln.rstrip("\r") for ln in blk.splitlines()]
        if not lines:
            continue
        ts_idx = 0
        if "-->" not in lines[0] and len(lines) > 1 and "-->" in lines[1]:
            ts_idx = 1
        if ts_idx >= len(lines) or "-->" not in lines[ts_idx]:
            continue
        m = re.match(r"^\s*([0-9:.,]+)\s*-->\s*([0-9:.,]+)", lines[ts_idx])
        if not m:
            continue
        start_ms = _parse_hms_ms(m.group(1))
        end_ms = _parse_hms_ms(m.group(2))
        body = "\n".join(lines[ts_idx + 1 :]).strip()
        cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def _parse_vtt(text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    lines = text.replace("\r\n", "\n").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if "-->" in line:
            m = re.match(r"^([0-9:.,]+)\s*-->\s*([0-9:.,]+)", line)
            if m:
                start_ms = _parse_hms_ms(m.group(1))
                end_ms = _parse_hms_ms(m.group(2))
                i += 1
                body_lines: list[str] = []
                while i < len(lines) and lines[i].strip() != "":
                    body_lines.append(lines[i])
                    i += 1
                cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text="\n".join(body_lines).strip()))
                continue
        i += 1
    return cues


def _parse_ass_ssa(text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    in_events = False
    format_fields: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue
        if line.lower().startswith("format:"):
            format_fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
            continue
        if line.lower().startswith("dialogue:"):
            payload = line.split(":", 1)[1].lstrip()
            num_fields = len(format_fields) if format_fields else 10
            parts = payload.split(",", num_fields - 1)
            if len(parts) < 4:
                continue
            field_map = (
                {format_fields[idx]: parts[idx] for idx in range(min(len(format_fields), len(parts)))}
                if format_fields
                else {
                    "layer": parts[0],
                    "start": parts[1],
                    "end": parts[2],
                    "style": parts[3] if len(parts) > 3 else "Default",
                    "name": parts[4] if len(parts) > 4 else "",
                    "text": parts[-1],
                }
            )
            start_ms = _parse_hms_ms(field_map.get("start", "0:00:00.00"))
            end_ms = _parse_hms_ms(field_map.get("end", "0:00:00.00"))
            body = _strip_ass_tags(field_map.get("text", ""))
            layer_val = 0
            try:
                layer_val = int(field_map.get("layer", "0"))
            except ValueError:
                pass
            cues.append(
                SubtitleCue(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=body,
                    style=field_map.get("style", "Default") or "Default",
                    actor=field_map.get("name", ""),
                    layer=layer_val,
                )
            )
    return cues


def _parse_sub(text: str, fps: float = 25.0) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    # Check MicroDVD {start}{end}text
    microdvd_re = re.compile(r"^\{(\d+)\}\{(\d+)\}(.*)$")
    lines = text.replace("\r\n", "\n").splitlines()
    for ln in lines:
        m = microdvd_re.match(ln.strip())
        if m:
            f_start, f_end, body = int(m.group(1)), int(m.group(2)), m.group(3)
            start_ms = int(round((f_start / fps) * 1000.0))
            end_ms = int(round((f_end / fps) * 1000.0))
            body = re.sub(r"\{[^}]*\}", "", body.replace("|", "\n")).strip()
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    if cues:
        return cues

    # SubViewer (.sub)
    i = 0
    ts_re = re.compile(r"^(\d{1,2}:\d{2}:\d{2}\.\d{2})\s*,\s*(\d{1,2}:\d{2}:\d{2}\.\d{2})$")
    while i < len(lines):
        m = ts_re.match(lines[i].strip())
        if m:
            start_ms = _parse_hms_ms(m.group(1))
            end_ms = _parse_hms_ms(m.group(2))
            i += 1
            body_lines: list[str] = []
            while i < len(lines) and lines[i].strip() != "":
                body_lines.append(lines[i].replace("[br]", "\n"))
                i += 1
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text="\n".join(body_lines).strip()))
            continue
        i += 1
    return cues


def _parse_lrc(text: str) -> list[SubtitleCue]:
    entries: list[tuple[int, str]] = []
    tag_re = re.compile(r"\[(\d{1,3}:\d{2}(?:[.:]\d{1,3})?)\]")
    for line in text.splitlines():
        tags = tag_re.findall(line)
        if not tags:
            continue
        lyric = tag_re.sub("", line).strip()
        for t in tags:
            entries.append((_parse_hms_ms(t), lyric))
    entries.sort(key=lambda x: x[0])
    cues: list[SubtitleCue] = []
    for idx, (start_ms, lyric) in enumerate(entries):
        if not lyric:
            continue
        end_ms = entries[idx + 1][0] if idx + 1 < len(entries) else start_ms + 3000
        if end_ms <= start_ms:
            end_ms = start_ms + 2000
        cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=lyric))
    return cues


def _parse_sbv(text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
    ts_re = re.compile(r"^([0-9:.,]+)\s*,\s*([0-9:.,]+)$")
    for blk in blocks:
        lines = [ln.rstrip("\r") for ln in blk.splitlines()]
        if not lines:
            continue
        m = ts_re.match(lines[0].strip())
        if not m:
            continue
        start_ms = _parse_hms_ms(m.group(1))
        end_ms = _parse_hms_ms(m.group(2))
        cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text="\n".join(lines[1:]).strip()))
    return cues


def _parse_ttml(text: str) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    root = DefusedET.fromstring(text.encode("utf-8"))
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag != "p":
            continue
        begin = elem.attrib.get("begin")
        if not begin:
            continue
        start_ms = _parse_hms_ms(begin)
        if "end" in elem.attrib:
            end_ms = _parse_hms_ms(elem.attrib["end"])
        elif "dur" in elem.attrib:
            end_ms = start_ms + _parse_hms_ms(elem.attrib["dur"])
        else:
            end_ms = start_ms + 2000
        parts: list[str] = []
        if elem.text:
            parts.append(elem.text)
        for child in elem:
            ctag = child.tag.split("}")[-1].lower()
            if ctag == "br":
                parts.append("\n")
            if child.text:
                parts.append(child.text)
            if child.tail:
                parts.append(child.tail)
        body = "".join(parts).strip()
        if body:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def _parse_sami(text: str) -> list[SubtitleCue]:
    syncs = list(re.finditer(r"(?is)<sync\s+start\s*=\s*['\"]?(\d+)['\"]?[^>]*>(.*?)(?=<sync\s|</body>|</sami>|$)", text))
    raw_items: list[tuple[int, str]] = []
    for m in syncs:
        start_ms = int(m.group(1))
        body = _strip_all_markup(m.group(2))
        raw_items.append((start_ms, body))

    cues: list[SubtitleCue] = []
    for idx, (start_ms, body) in enumerate(raw_items):
        if not body or body == "\xa0":
            continue
        end_ms = raw_items[idx + 1][0] if idx + 1 < len(raw_items) else start_ms + 3000
        if end_ms <= start_ms:
            end_ms = start_ms + 2000
        cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def _parse_stl(text: str, fps: float = 25.0) -> list[SubtitleCue]:
    cues: list[SubtitleCue] = []
    line_re = re.compile(r"^(\d{2}:\d{2}:\d{2}:\d{2})\s*,\s*(\d{2}:\d{2}:\d{2}:\d{2})\s*,\s*(.*)$")
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith(("//", "$")):
            continue
        m = line_re.match(ln)
        if m:
            start_ms = _parse_stl_time(m.group(1), fps)
            end_ms = _parse_stl_time(m.group(2), fps)
            body = m.group(3).replace("|", "\n").strip()
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def parse_subtitles(path: Path, ext: str, fps: float = 25.0) -> list[SubtitleCue]:
    text = _decode_text(path)
    ext_low = ext.lower().lstrip(".")
    if ext_low == "srt":
        return _parse_srt(text)
    if ext_low == "vtt":
        return _parse_vtt(text)
    if ext_low in ("ass", "ssa"):
        return _parse_ass_ssa(text)
    if ext_low == "sub":
        return _parse_sub(text, fps=fps)
    if ext_low == "lrc":
        return _parse_lrc(text)
    if ext_low == "sbv":
        return _parse_sbv(text)
    if ext_low in ("ttml", "dfxp"):
        return _parse_ttml(text)
    if ext_low in ("sami", "smi"):
        return _parse_sami(text)
    if ext_low == "stl":
        return _parse_stl(text, fps=fps)
    raise ValueError(f"Unsupported subtitle input format: .{ext_low}")


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

def _serialize_srt(cues: list[SubtitleCue]) -> str:
    blocks = []
    for idx, c in enumerate(cues, start=1):
        blocks.append(f"{idx}\n{_fmt_srt_time(c.start_ms)} --> {_fmt_srt_time(c.end_ms)}\n{c.text}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _serialize_vtt(cues: list[SubtitleCue]) -> str:
    blocks = ["WEBVTT"]
    for c in cues:
        blocks.append(f"{_fmt_vtt_time(c.start_ms)} --> {_fmt_vtt_time(c.end_ms)}\n{c.text}")
    return "\n\n".join(blocks) + "\n"


def _serialize_ass(cues: list[SubtitleCue]) -> str:
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for c in cues:
        txt = _html_tags_to_ass(c.text)
        lines.append(
            f"Dialogue: {c.layer},{_fmt_ass_time(c.start_ms)},{_fmt_ass_time(c.end_ms)},{c.style},{c.actor},0,0,0,,{txt}"
        )
    return "\n".join(lines) + "\n"


def _serialize_ssa(cues: list[SubtitleCue]) -> str:
    lines = [
        "[Script Info]",
        "ScriptType: v4.00",
        "",
        "[V4 Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, TertiaryColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, AlphaLevel, Encoding",
        "Style: Default,Arial,24,16777215,65535,0,0,0,0,1,2,2,2,10,10,10,0,1",
        "",
        "[Events]",
        "Format: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for c in cues:
        txt = _html_tags_to_ass(c.text)
        lines.append(
            f"Dialogue: Marked=0,{_fmt_ass_time(c.start_ms)},{_fmt_ass_time(c.end_ms)},{c.style},{c.actor},0000,0000,0000,,{txt}"
        )
    return "\n".join(lines) + "\n"


def _serialize_sub(cues: list[SubtitleCue], fps: float = 25.0) -> str:
    lines = []
    for c in cues:
        f_start = max(0, int(round((c.start_ms / 1000.0) * fps)))
        f_end = max(f_start + 1, int(round((c.end_ms / 1000.0) * fps)))
        body = _strip_all_markup(c.text).replace("\n", "|")
        lines.append(f"{{{f_start}}}{{{f_end}}}{body}")
    return "\n".join(lines) + ("\n" if lines else "")


def _serialize_lrc(cues: list[SubtitleCue]) -> str:
    lines = []
    for c in cues:
        ms = max(0, c.start_ms)
        m, rem = divmod(ms, 60000)
        s, milli = divmod(rem, 1000)
        cs = min(99, round(milli / 10.0))
        body = _strip_all_markup(c.text).replace("\n", " ")
        lines.append(f"[{m:02d}:{s:02d}.{cs:02d}]{body}")
    return "\n".join(lines) + ("\n" if lines else "")


def _serialize_sbv(cues: list[SubtitleCue]) -> str:
    blocks = []
    for c in cues:
        body = _strip_all_markup(c.text)
        blocks.append(f"{_fmt_sbv_time(c.start_ms)},{_fmt_sbv_time(c.end_ms)}\n{body}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _serialize_ttml(cues: list[SubtitleCue], is_dfxp: bool = False) -> str:
    tt_attrib = {
        "xmlns": "http://www.w3.org/ns/ttml",
        "xmlns:tts": "http://www.w3.org/ns/ttml#styling",
        "xml:lang": "en",
    }
    if is_dfxp:
        tt_attrib["xmlns:ttp"] = "http://www.w3.org/ns/ttml#parameter"
        tt_attrib["ttp:profile"] = "dfxp-presentation"
    root = ET.Element("tt", tt_attrib)
    body = ET.SubElement(root, "body")
    div = ET.SubElement(body, "div")
    for c in cues:
        p = ET.SubElement(
            div,
            "p",
            {"begin": _fmt_vtt_time(c.start_ms), "end": _fmt_vtt_time(c.end_ms)},
        )
        lines = _strip_all_markup(c.text).split("\n")
        p.text = lines[0]
        for extra in lines[1:]:
            br = ET.SubElement(p, "br")
            br.tail = extra
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _serialize_sami(cues: list[SubtitleCue]) -> str:
    lines = [
        "<SAMI>",
        "<HEAD>",
        "<TITLE>Converted Subtitles</TITLE>",
        '<STYLE TYPE="text/css"><!-- P { font-family: Arial; font-size: 14pt; color: white; } .ENCC { Name: English; lang: en-US; } --></STYLE>',
        "</HEAD>",
        "<BODY>",
    ]
    for c in cues:
        body = html.escape(_strip_all_markup(c.text)).replace("\n", "<br>")
        lines.append(f'<SYNC Start="{max(0, c.start_ms)}"><P Class="ENCC">{body}</P>')
        lines.append(f'<SYNC Start="{max(0, c.end_ms)}"><P Class="ENCC">&nbsp;</P>')
    lines.extend(["</BODY>", "</SAMI>"])
    return "\n".join(lines) + "\n"


def _serialize_stl(cues: list[SubtitleCue], fps: float = 25.0) -> str:
    lines = [
        "$FontName = Arial",
        "$FontSize = 32",
        "$HorzAlign = Center",
        "$VertAlign = Bottom",
        "",
    ]
    for c in cues:
        body = _strip_all_markup(c.text).replace("\n", "|")
        lines.append(f"{_fmt_stl_time(c.start_ms, fps)} , {_fmt_stl_time(c.end_ms, fps)} , {body}")
    return "\n".join(lines) + "\n"


def serialize_subtitles(cues: list[SubtitleCue], ext: str, fps: float = 25.0) -> str:
    ext_low = ext.lower().lstrip(".")
    if ext_low == "srt":
        return _serialize_srt(cues)
    if ext_low == "vtt":
        return _serialize_vtt(cues)
    if ext_low == "ass":
        return _serialize_ass(cues)
    if ext_low == "ssa":
        return _serialize_ssa(cues)
    if ext_low == "sub":
        return _serialize_sub(cues, fps=fps)
    if ext_low == "lrc":
        return _serialize_lrc(cues)
    if ext_low == "sbv":
        return _serialize_sbv(cues)
    if ext_low == "ttml":
        return _serialize_ttml(cues, is_dfxp=False)
    if ext_low == "dfxp":
        return _serialize_ttml(cues, is_dfxp=True)
    if ext_low in ("sami", "smi"):
        return _serialize_sami(cues)
    if ext_low == "stl":
        return _serialize_stl(cues, fps=fps)
    raise ValueError(f"Unsupported subtitle output format: .{ext_low}")


def inspect_subtitle(
    path: Path,
    ext: str,
    base_inspection: FileInspection | None = None,
) -> FileInspection:
    """Inspect cue count, total duration, and formatting styles in a subtitle file."""
    insp = base_inspection or FileInspection(
        path=path,
        filename=path.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.SUBTITLE,
    )
    if base_inspection is None or insp.category == FormatCategory.OTHER:
        insp.category = FormatCategory.SUBTITLE
    try:
        cues = parse_subtitles(path, ext)
        insp.metadata["cue_count"] = len(cues)
        if cues:
            insp.duration_seconds = max(c.end_ms for c in cues) / 1000.0
            insp.metadata["first_cue_preview"] = cues[0].text[:80]
    except Exception as exc:
        insp.warnings.append(f"Subtitle inspection warning: {exc}")
    return insp


def convert_subtitle(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    ffmpeg_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> ConversionResult:
    """Convert between subtitle formats or extract subtitles from video containers."""
    src_ext = source_ext.lower().lstrip(".")
    dst_ext = target_ext.lower().lstrip(".")
    warnings: list[str] = []
    fps = options.fps or 25.0
    _check_cancel(cancel_event)
    _emit(progress_cb, 15.0, f"Parsing .{src_ext} cues")

    # Video container -> subtitle extraction via FFmpeg to SRT intermediate
    if src_ext not in SUBTITLE_EXTENSIONS and src_ext != "smi":
        if ffmpeg_exe is None:
            raise RuntimeError("FFmpeg is required to extract subtitles from video containers.")
        inter_srt = work_dir / f"{source_path.stem}_sub.srt"
        run_safe(
            [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source_path),
                "-map",
                "0:s:0",
                "-c:s",
                "srt",
                str(inter_srt),
            ],
            timeout_seconds=float(options.timeout_seconds),
            temp_dir=work_dir,
            cancel_event=cancel_event,
            check=True,
        )
        cues = parse_subtitles(inter_srt, "srt", fps=fps)
        engine_used = "ffmpeg+python-subtitles"
    else:
        cues = parse_subtitles(source_path, src_ext, fps=fps)
        engine_used = "python-subtitles"

    _check_cancel(cancel_event)
    _emit(progress_cb, 65.0, f"Serializing {len(cues)} cues to .{dst_ext}")

    out_text = serialize_subtitles(cues, dst_ext, fps=fps)
    enc = options.encoding or "utf-8"
    target_path.write_text(out_text, encoding=enc)

    # Determine fidelity honestly
    fidelity = FidelityLevel.LOSSLESS
    if src_ext in ("ass", "ssa") and dst_ext not in ("ass", "ssa"):
        fidelity = FidelityLevel.HIGH_FIDELITY
        warnings.append(f"ASS/SSA styling/positioning simplified when converting to .{dst_ext}.")
    elif dst_ext in ("lrc", "sub", "stl", "sbv", "sami"):
        if src_ext != dst_ext:
            fidelity = FidelityLevel.HIGH_FIDELITY
            if dst_ext == "lrc":
                warnings.append("LRC stores cue start timestamps only; explicit end durations are inferred.")
            elif dst_ext in ("sub", "stl"):
                warnings.append(f".{dst_ext} timings quantized to {fps:.2f} fps frame boundaries.")

    _emit(progress_cb, 100.0, "Complete")
    return ConversionResult(
        success=True,
        status=ConversionStatus.COMPLETED,
        source_path=source_path,
        output_path=target_path,
        source_ext=src_ext,
        target_ext=dst_ext,
        adapter_name="subtitles",
        engine_name=engine_used,
        fidelity=fidelity,
        warnings=warnings,
        metadata={"cue_count": len(cues)},
    )
