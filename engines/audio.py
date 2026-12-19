"""Audio inspection, lossless-first transcoding, stream copy, and tag/cover-art preservation."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

import av
import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover

from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
)
from security.subprocess_safe import run_safe

ProgressCallback = Callable[[float, str], None]

LOSSLESS_AUDIO_CODECS: frozenset[str] = frozenset(
    {
        "flac",
        "alac",
        "wavpack",
        "tta",
        "ape",
        "mlp",
        "truehd",
        "tak",
        "shorten",
        "wmalossless",
        "pcm_s16le",
        "pcm_s16be",
        "pcm_s24le",
        "pcm_s24be",
        "pcm_s32le",
        "pcm_s32be",
        "pcm_f32le",
        "pcm_f32be",
        "pcm_f64le",
        "pcm_f64be",
        "pcm_u8",
        "pcm_s8",
        "dsd_lsbf",
        "dsd_msbf",
        "dsd_lsbf_planar",
        "dsd_msbf_planar",
    }
)

LOSSLESS_AUDIO_TARGETS: frozenset[str] = frozenset(
    {"wav", "rf64", "w64", "aiff", "flac", "wv", "tta", "mka", "caf", "au", "alac", "oga"}
)

LOSSY_AUDIO_TARGETS: frozenset[str] = frozenset(
    {"mp3", "aac", "ogg", "opus", "wma", "amr", "ac3", "eac3", "dts", "spx"}
)

STREAM_COPY_COMPAT: dict[str, frozenset[str]] = {
    "wav": frozenset({"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8"}),
    "rf64": frozenset({"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"}),
    "w64": frozenset({"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8"}),
    "aiff": frozenset({"pcm_s16be", "pcm_s24be", "pcm_s32be", "pcm_f32be"}),
    "flac": frozenset({"flac"}),
    "mp3": frozenset({"mp3"}),
    "aac": frozenset({"aac"}),
    "m4a": frozenset({"aac", "alac"}),
    "alac": frozenset({"alac"}),
    "ogg": frozenset({"vorbis", "opus", "flac"}),
    "oga": frozenset({"flac", "vorbis", "opus"}),
    "opus": frozenset({"opus"}),
    "wma": frozenset({"wmav1", "wmav2"}),
    "amr": frozenset({"amr_nb", "amr_wb"}),
    "ac3": frozenset({"ac3"}),
    "eac3": frozenset({"eac3"}),
    "dts": frozenset({"dts"}),
    "wv": frozenset({"wavpack"}),
    "tta": frozenset({"tta"}),
    "mka": frozenset(
        {"flac", "opus", "vorbis", "mp3", "aac", "ac3", "eac3", "dts", "alac", "pcm_s16le", "pcm_s24le", "wavpack"}
    ),
    "caf": frozenset({"alac", "pcm_s16be", "pcm_s24be", "pcm_s16le", "pcm_s24le", "aac"}),
    "au": frozenset({"pcm_s16be", "pcm_s24be", "pcm_s32be", "pcm_mulaw", "pcm_alaw"}),
}

COVER_ART_TARGETS: frozenset[str] = frozenset({"mp3", "flac", "m4a", "mka"})


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Audio conversion cancelled by user.")


def _emit(progress_cb: ProgressCallback | None, pct: float, msg: str) -> None:
    if progress_cb is not None:
        progress_cb(pct / 100.0 if pct > 1.0 else pct, msg)


def probe_media_ffprobe(
    path: Path,
    ffprobe_exe: Path | None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Probe audio/video/subtitle container via ffprobe JSON, falling back to PyAV."""
    if ffprobe_exe is not None:
        try:
            res = run_safe(
                [
                    str(ffprobe_exe),
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    "-show_chapters",
                    str(path),
                ],
                timeout_seconds=timeout_seconds,
                check=True,
            )
            data = json.loads(res.stdout_text or "{}")
            if isinstance(data, dict) and (data.get("streams") or data.get("format")):
                return data
        except Exception:
            pass

    # PyAV fallback
    info: dict[str, Any] = {"format": {}, "streams": [], "chapters": []}
    try:
        with av.open(str(path)) as container:
            dur = float(container.duration / av.time_base) if container.duration else None
            info["format"] = {
                "format_name": container.format.name,
                "duration": str(dur) if dur is not None else None,
                "tags": dict(container.metadata),
            }
            for s in container.streams:
                entry: dict[str, Any] = {
                    "index": s.index,
                    "codec_type": s.type,
                    "codec_name": s.codec_context.name if s.codec_context else "",
                    "tags": dict(s.metadata),
                }
                if s.type == "audio" and s.codec_context:
                    entry["sample_rate"] = str(s.codec_context.sample_rate or 0)
                    entry["channels"] = getattr(s.codec_context, "channels", None) or (
                        s.codec_context.layout.nb_channels if getattr(s.codec_context, "layout", None) else None
                    )
                    entry["sample_fmt"] = str(getattr(s.codec_context, "format", "") or "")
                elif s.type == "video" and s.codec_context:
                    entry["width"] = s.codec_context.width
                    entry["height"] = s.codec_context.height
                    entry["pix_fmt"] = str(getattr(s.codec_context, "pix_fmt", "") or "")
                    if s.average_rate:
                        entry["r_frame_rate"] = str(s.average_rate)
                info["streams"].append(entry)
    except Exception:
        pass
    return info


def _bit_depth_from_sample_fmt(sample_fmt: str | None, bits_per_raw: Any = None) -> int | None:
    if bits_per_raw:
        try:
            v = int(bits_per_raw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    if not sample_fmt:
        return None
    s = sample_fmt.lower()
    if "u8" in s or s == "s8":
        return 8
    if "16" in s:
        return 16
    if "24" in s:
        return 24
    if "32" in s or "flt" in s:
        return 32
    if "64" in s or "dbl" in s:
        return 64
    return None


def _extract_cover_art(source_path: Path) -> tuple[bytes, str] | None:
    """Extract embedded cover art (bytes, mime) using mutagen if present."""
    try:
        audio = mutagen.File(str(source_path))
        if audio is None:
            return None
        if isinstance(audio, FLAC) and audio.pictures:
            pic = audio.pictures[0]
            return bytes(pic.data), pic.mime or "image/jpeg"
        if hasattr(audio, "tags") and audio.tags is not None:
            tags = audio.tags
            if isinstance(tags, ID3):
                for apic in tags.getall("APIC"):
                    return bytes(apic.data), apic.mime or "image/jpeg"
            if isinstance(audio, MP4) and "covr" in tags and tags["covr"]:
                cov = tags["covr"][0]
                mime = "image/png" if getattr(cov, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                return bytes(cov), mime
            # Ogg Vorbis/Opus METADATA_BLOCK_PICTURE
            if "metadata_block_picture" in tags:
                import base64

                raw = base64.b64decode(tags["metadata_block_picture"][0])
                pic = Picture(raw)
                return bytes(pic.data), pic.mime or "image/jpeg"
    except Exception:
        return None
    return None


def _embed_cover_art(target_path: Path, cover: tuple[bytes, str]) -> bool:
    """Embed cover art into MP3/FLAC/M4A/OGG/OPUS via mutagen."""
    data, mime = cover
    ext = target_path.suffix.lower().lstrip(".")
    try:
        if ext == "flac":
            f = FLAC(str(target_path))
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.data = data
            f.clear_pictures()
            f.add_picture(pic)
            f.save()
            return True
        if ext == "mp3":
            try:
                id3 = ID3(str(target_path))
            except Exception:
                id3 = ID3()
            id3.delall("APIC")
            id3.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
            id3.save(str(target_path))
            return True
        if ext in ("m4a", "alac"):
            mp4 = MP4(str(target_path))
            fmt = MP4Cover.FORMAT_PNG if "png" in mime.lower() else MP4Cover.FORMAT_JPEG
            mp4["covr"] = [MP4Cover(data, imageformat=fmt)]
            mp4.save()
            return True
    except Exception:
        return False
    return False


def inspect_audio(
    path: Path,
    ext: str,
    base_inspection: FileInspection | None = None,
    *,
    ffprobe_exe: Path | None = None,
) -> FileInspection:
    """Inspect audio container streams, sample rate, bit depth, channels, tags, and cover art."""
    insp = base_inspection or FileInspection(
        path=path,
        filename=path.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.AUDIO,
    )
    if base_inspection is None or insp.category == FormatCategory.OTHER:
        insp.category = FormatCategory.AUDIO

    probe = probe_media_ffprobe(path, ffprobe_exe)
    fmt = probe.get("format") or {}
    streams = probe.get("streams") or []
    chapters = probe.get("chapters") or []

    if fmt.get("duration"):
        try:
            insp.duration_seconds = float(fmt["duration"])
        except (TypeError, ValueError):
            pass

    if isinstance(fmt.get("tags"), dict):
        insp.metadata.update({str(k): v for k, v in fmt["tags"].items()})

    insp.streams = streams
    insp.chapters = chapters

    for s in streams:
        if s.get("codec_type") == "audio":
            if s.get("sample_rate"):
                try:
                    insp.sample_rate = int(s["sample_rate"])
                except (TypeError, ValueError):
                    pass
            if s.get("channels"):
                try:
                    insp.audio_channels = int(s["channels"])
                except (TypeError, ValueError):
                    pass
            bd = _bit_depth_from_sample_fmt(s.get("sample_fmt"), s.get("bits_per_raw_sample") or s.get("bits_per_sample"))
            if bd is not None:
                insp.bit_depth = bd
            insp.technical_details["audio_codec"] = s.get("codec_name", "")
            insp.technical_details["sample_fmt"] = s.get("sample_fmt", "")
            break

    # Enrich tags & cover art via mutagen
    try:
        mf = mutagen.File(str(path))
        if mf is not None:
            if insp.duration_seconds is None and getattr(mf, "info", None) and getattr(mf.info, "length", None):
                insp.duration_seconds = float(mf.info.length)
            if getattr(mf, "tags", None):
                for k, v in dict(mf.tags).items():
                    if str(k).lower().startswith("apic") or k == "covr" or k == "metadata_block_picture":
                        insp.metadata["has_cover_art"] = True
                    else:
                        insp.metadata.setdefault(str(k), str(v[0] if isinstance(v, list) and len(v) == 1 else v))
    except Exception:
        pass

    if _extract_cover_art(path) is not None:
        insp.metadata["has_cover_art"] = True

    return insp


def _pcm_codec_for_depth(bit_depth: int | None, endian: str = "le") -> str:
    if bit_depth == 8:
        return "pcm_u8" if endian == "le" else "pcm_s8"
    if bit_depth == 24:
        return f"pcm_s24{endian}"
    if bit_depth == 32:
        return f"pcm_s32{endian}"
    return f"pcm_s16{endian}"


def convert_audio(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    ffmpeg_exe: Path | None,
    ffprobe_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> ConversionResult:
    """Convert audio file (or extract audio from video) preserving tags, cover art, and lossless fidelity."""
    if ffmpeg_exe is None:
        raise RuntimeError("FFmpeg is required for audio conversion.")

    src_ext = source_ext.lower().lstrip(".")
    dst_ext = target_ext.lower().lstrip(".")
    warnings: list[str] = []
    _check_cancel(cancel_event)
    _emit(progress_cb, 10.0, f"Probing .{src_ext} audio streams")

    probe = probe_media_ffprobe(source_path, ffprobe_exe)
    streams = probe.get("streams") or []
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio_stream is None:
        raise ValueError(f"Source file '{source_path.name}' contains no audio stream.")

    src_codec = str(audio_stream.get("codec_name", "")).lower()
    src_sr = int(audio_stream["sample_rate"]) if audio_stream.get("sample_rate") else None
    src_ch = int(audio_stream["channels"]) if audio_stream.get("channels") else None
    src_bd = _bit_depth_from_sample_fmt(
        audio_stream.get("sample_fmt"),
        audio_stream.get("bits_per_raw_sample") or audio_stream.get("bits_per_sample"),
    )
    src_is_lossless = src_codec in LOSSLESS_AUDIO_CODECS
    has_video_stream = any(s.get("codec_type") == "video" for s in streams)
    cover_art = _extract_cover_art(source_path)

    args: list[str] = [str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_path)]
    args.extend(["-map", "0:a:0"])

    preserve_pic_stream = (
        options.preserve_metadata
        and has_video_stream
        and dst_ext in COVER_ART_TARGETS
        and src_ext not in ("mp4", "mkv", "mov", "avi", "webm", "flv", "ts", "mxf", "ogv", "3gp", "3g2", "wmv", "asf")
    )
    if preserve_pic_stream:
        args.extend(["-map", "0:v:0?", "-c:v", "copy", "-disposition:v:0", "attached_pic"])
    else:
        args.append("-vn")

    if options.preserve_metadata:
        args.extend(["-map_metadata", "0"])

    # Determine whether stream copy is possible & compatible
    can_stream_copy = (
        options.stream_copy_if_compatible
        and options.audio_codec is None
        and options.sample_rate is None
        and options.channels is None
        and options.bitrate is None
        and src_codec in STREAM_COPY_COMPAT.get(dst_ext, frozenset())
    )

    fidelity = FidelityLevel.LOSSLESS
    chosen_codec = "copy"

    if can_stream_copy:
        args.extend(["-c:a", "copy"])
        if dst_ext == "rf64":
            args.extend(["-f", "wav", "-rf64", "always"])
        elif dst_ext == "m4a" or dst_ext == "alac":
            args.extend(["-f", "mp4"])
        elif dst_ext == "mka":
            args.extend(["-f", "matroska"])
        elif dst_ext == "wma":
            args.extend(["-f", "asf"])
        elif dst_ext == "aiff":
            args.extend(["-f", "aiff"])
        elif dst_ext == "au":
            args.extend(["-f", "au"])
        elif dst_ext == "aac":
            args.extend(["-f", "adts"])
    else:
        # Explicit sample rate / channels
        target_sr = options.sample_rate
        target_ch = options.channels

        if dst_ext == "wav":
            chosen_codec = options.audio_codec or _pcm_codec_for_depth(src_bd, "le")
            args.extend(["-c:a", chosen_codec, "-f", "wav"])
        elif dst_ext == "rf64":
            chosen_codec = options.audio_codec or _pcm_codec_for_depth(src_bd or 24, "le")
            args.extend(["-c:a", chosen_codec, "-f", "wav", "-rf64", "always"])
        elif dst_ext == "w64":
            chosen_codec = options.audio_codec or _pcm_codec_for_depth(src_bd or 24, "le")
            args.extend(["-c:a", chosen_codec, "-f", "w64"])
        elif dst_ext == "aiff":
            chosen_codec = options.audio_codec or _pcm_codec_for_depth(src_bd, "be")
            args.extend(["-c:a", chosen_codec, "-f", "aiff"])
        elif dst_ext == "au":
            chosen_codec = options.audio_codec or _pcm_codec_for_depth(src_bd, "be")
            args.extend(["-c:a", chosen_codec, "-f", "au"])
        elif dst_ext == "voc":
            chosen_codec = "pcm_u8"
            args.extend(["-c:a", chosen_codec, "-f", "voc"])
            if src_bd and src_bd > 8:
                fidelity = FidelityLevel.LOSSY
                warnings.append("Creative Voice (.voc) quantized to 8-bit PCM.")
        elif dst_ext == "flac":
            chosen_codec = "flac"
            args.extend(["-c:a", "flac", "-f", "flac"])
            if src_bd == 32:
                args.extend(["-sample_fmt", "s32"])
        elif dst_ext == "wv":
            chosen_codec = "wavpack"
            args.extend(["-c:a", "wavpack", "-f", "wv"])
        elif dst_ext == "tta":
            chosen_codec = "tta"
            args.extend(["-c:a", "tta", "-f", "tta"])
        elif dst_ext == "mka":
            chosen_codec = options.audio_codec or "flac"
            args.extend(["-c:a", chosen_codec, "-f", "matroska"])
        elif dst_ext == "caf":
            chosen_codec = options.audio_codec or ("alac" if options.prefer_lossless else _pcm_codec_for_depth(src_bd, "be"))
            args.extend(["-c:a", chosen_codec, "-f", "caf"])
        elif dst_ext == "alac":
            chosen_codec = "alac"
            args.extend(["-c:a", "alac", "-f", "mp4"])
        elif dst_ext == "oga":
            chosen_codec = options.audio_codec or "flac"
            args.extend(["-c:a", chosen_codec, "-f", "oga"])
        elif dst_ext == "m4a":
            use_alac = (
                options.audio_codec == "alac"
                or (
                    options.audio_codec is None
                    and options.prefer_lossless
                    and src_is_lossless
                    and options.objective != ConversionObjective.WEB_READY
                )
            )
            if use_alac:
                chosen_codec = "alac"
                args.extend(["-c:a", "alac", "-f", "mp4"])
            else:
                chosen_codec = "aac"
                args.extend(["-c:a", "aac", "-b:a", options.bitrate or "256k", "-f", "mp4"])
                fidelity = FidelityLevel.LOSSY
                warnings.append("M4A encoded with lossy AAC codec.")
        elif dst_ext == "mp3":
            chosen_codec = "libmp3lame"
            if options.bitrate:
                args.extend(["-c:a", "libmp3lame", "-b:a", options.bitrate])
            else:
                args.extend(["-c:a", "libmp3lame", "-q:a", "0"])
            args.extend(["-f", "mp3"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("MP3 uses lossy perceptual compression.")
        elif dst_ext == "aac":
            chosen_codec = "aac"
            args.extend(["-c:a", "aac", "-b:a", options.bitrate or "256k", "-f", "adts"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("AAC uses lossy perceptual compression.")
        elif dst_ext == "ogg":
            chosen_codec = options.audio_codec or "libvorbis"
            args.extend(["-c:a", chosen_codec])
            if options.bitrate:
                args.extend(["-b:a", options.bitrate])
            else:
                args.extend(["-q:a", "8"])
            args.extend(["-f", "ogg"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("Ogg Vorbis uses lossy perceptual compression.")
        elif dst_ext == "opus":
            chosen_codec = "libopus"
            args.extend(["-c:a", "libopus", "-b:a", options.bitrate or "192k", "-f", "opus"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("Opus uses lossy perceptual compression.")
        elif dst_ext == "spx":
            chosen_codec = "libspeex"
            args.extend(["-c:a", "libspeex", "-f", "ogg"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("Speex uses lossy speech compression.")
        elif dst_ext == "wma":
            chosen_codec = "wmav2"
            args.extend(["-c:a", "wmav2", "-b:a", options.bitrate or "192k", "-f", "asf"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("WMA uses lossy perceptual compression.")
        elif dst_ext == "amr":
            chosen_codec = "libopencore_amrnb"
            target_sr = target_sr or 8000
            target_ch = 1
            args.extend(["-c:a", "libopencore_amrnb", "-b:a", options.bitrate or "12.2k", "-f", "amr"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("AMR-NB requires 8 kHz mono and uses lossy narrowband speech compression.")
        elif dst_ext == "ac3":
            chosen_codec = "ac3"
            args.extend(["-c:a", "ac3", "-b:a", options.bitrate or "448k", "-f", "ac3"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("AC-3 uses lossy perceptual compression.")
        elif dst_ext == "eac3":
            chosen_codec = "eac3"
            args.extend(["-c:a", "eac3", "-b:a", options.bitrate or "640k", "-f", "eac3"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("E-AC-3 uses lossy perceptual compression.")
        elif dst_ext == "dts":
            chosen_codec = "dca"
            args.extend(["-c:a", "dca", "-strict", "-2", "-b:a", options.bitrate or "1536k", "-f", "dts"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("DTS uses lossy perceptual compression.")
        else:
            raise ValueError(f"Unsupported audio target extension: .{dst_ext}")

        if target_sr:
            args.extend(["-ar", str(target_sr)])
            if src_sr and target_sr != src_sr:
                warnings.append(f"Audio resampled from {src_sr} Hz to {target_sr} Hz.")
        if target_ch:
            args.extend(["-ac", str(target_ch)])
            if src_ch and target_ch != src_ch:
                warnings.append(f"Audio channels changed from {src_ch} to {target_ch}.")

    args.append(str(target_path))
    _emit(progress_cb, 45.0, f"Running FFmpeg ({chosen_codec})")
    _check_cancel(cancel_event)

    run_safe(
        args,
        timeout_seconds=float(options.timeout_seconds),
        temp_dir=work_dir,
        cancel_event=cancel_event,
        check=True,
    )

    # Fallback cover art transfer via mutagen if FFmpeg didn't embed it cleanly
    if options.preserve_metadata and cover_art is not None and dst_ext in ("mp3", "flac", "m4a", "alac"):
        if _extract_cover_art(target_path) is None:
            _embed_cover_art(target_path, cover_art)

    if not src_is_lossless and dst_ext in LOSSLESS_AUDIO_TARGETS and fidelity == FidelityLevel.LOSSLESS:
        # Decoded lossy stream preserved bit-for-bit relative to decoded PCM, note original source was lossy
        warnings.append(
            f"Source codec '{src_codec}' is lossy; decoded PCM stored losslessly in .{dst_ext} without further loss."
        )

    _emit(progress_cb, 100.0, "Complete")
    return ConversionResult(
        success=True,
        status=ConversionStatus.COMPLETED,
        source_path=source_path,
        output_path=target_path,
        source_ext=src_ext,
        target_ext=dst_ext,
        adapter_name="audio",
        engine_name="ffmpeg",
        fidelity=fidelity,
        warnings=warnings,
    )
