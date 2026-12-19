"""Video container inspection, stream-copy remuxing, lossless transcoding, and animated export."""

from __future__ import annotations

import threading
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
)
from engines.audio import probe_media_ffprobe
from security.subprocess_safe import run_safe

ProgressCallback = Callable[[float, str], None]

VIDEO_CONTAINER_COMPAT: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "mp4": (
        frozenset({"h264", "hevc", "av1", "mpeg4", "mpeg2video", "vp9"}),
        frozenset({"aac", "alac", "mp3", "ac3", "eac3", "opus", "flac"}),
    ),
    "m4v": (
        frozenset({"h264", "hevc", "mpeg4"}),
        frozenset({"aac", "alac", "ac3", "eac3", "mp3"}),
    ),
    "mov": (
        frozenset({"h264", "hevc", "prores", "dnxhd", "mjpeg", "qtrle", "mpeg4", "utvideo"}),
        frozenset({"aac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s16be", "pcm_s24be", "mp3", "ac3"}),
    ),
    "mkv": (
        frozenset({"h264", "hevc", "vp8", "vp9", "av1", "ffv1", "huffyuv", "utvideo", "mpeg2video", "mpeg4", "theora", "prores", "mjpeg"}),
        frozenset({"flac", "opus", "vorbis", "aac", "mp3", "ac3", "eac3", "dts", "alac", "pcm_s16le", "pcm_s24le", "wavpack", "truehd"}),
    ),
    "nut": (
        frozenset({"ffv1", "huffyuv", "utvideo", "h264", "hevc", "mpeg4", "rawvideo"}),
        frozenset({"flac", "pcm_s16le", "pcm_s24le", "opus", "vorbis", "mp3", "aac"}),
    ),
    "avi": (
        frozenset({"utvideo", "huffyuv", "ffvhuff", "mjpeg", "mpeg4", "msmpeg4v3", "h264"}),
        frozenset({"pcm_s16le", "pcm_s24le", "mp3", "ac3"}),
    ),
    "webm": (
        frozenset({"vp8", "vp9", "av1"}),
        frozenset({"opus", "vorbis"}),
    ),
    "ts": (
        frozenset({"h264", "hevc", "mpeg2video", "mpeg1video"}),
        frozenset({"aac", "mp3", "mp2", "ac3", "eac3"}),
    ),
    "mts": (
        frozenset({"h264", "hevc", "mpeg2video"}),
        frozenset({"aac", "ac3", "mp2"}),
    ),
    "m2ts": (
        frozenset({"h264", "hevc", "mpeg2video"}),
        frozenset({"aac", "ac3", "mp2", "dts", "truehd"}),
    ),
    "flv": (
        frozenset({"flv1", "h264", "vp6f"}),
        frozenset({"mp3", "aac"}),
    ),
    "f4v": (
        frozenset({"h264"}),
        frozenset({"aac", "mp3"}),
    ),
    "wmv": (
        frozenset({"wmv1", "wmv2", "wmv3", "vc1", "msmpeg4v3"}),
        frozenset({"wmav1", "wmav2", "wmapro", "mp3"}),
    ),
    "asf": (
        frozenset({"wmv1", "wmv2", "wmv3", "vc1", "msmpeg4v3"}),
        frozenset({"wmav1", "wmav2", "wmapro", "mp3"}),
    ),
    "3gp": (
        frozenset({"h264", "h263", "mpeg4"}),
        frozenset({"aac", "amr_nb", "amr_wb"}),
    ),
    "3g2": (
        frozenset({"h264", "h263", "mpeg4"}),
        frozenset({"aac", "amr_nb", "amr_wb"}),
    ),
    "ogv": (
        frozenset({"theora", "vp8"}),
        frozenset({"vorbis", "opus", "flac"}),
    ),
    "mpg": (
        frozenset({"mpeg1video", "mpeg2video"}),
        frozenset({"mp2", "mp3", "ac3"}),
    ),
    "vob": (
        frozenset({"mpeg2video"}),
        frozenset({"ac3", "mp2"}),
    ),
    "h264": (frozenset({"h264"}), frozenset()),
    "h265": (frozenset({"hevc"}), frozenset()),
    "ivf": (frozenset({"vp8", "vp9", "av1"}), frozenset()),
    "m2v": (frozenset({"mpeg2video"}), frozenset()),
}

LOSSLESS_VIDEO_CODECS: frozenset[str] = frozenset(
    {"ffv1", "huffyuv", "ffvhuff", "utvideo", "magicyuv", "lagarith", "rawvideo", "qtrle"}
)

ELEMENTARY_VIDEO_EXTS: frozenset[str] = frozenset({"h264", "h265", "ivf", "m2v"})


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Video conversion cancelled by user.")


def _emit(progress_cb: ProgressCallback | None, pct: float, msg: str) -> None:
    if progress_cb is not None:
        progress_cb(pct / 100.0 if pct > 1.0 else pct, msg)


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str == "0/0":
        return None
    try:
        return float(Fraction(rate_str))
    except Exception:
        return None


def inspect_video(
    path: Path,
    ext: str,
    base_inspection: FileInspection | None = None,
    *,
    ffprobe_exe: Path | None = None,
) -> FileInspection:
    """Inspect all video/audio/subtitle streams, HDR, rotation, color space, and chapters."""
    insp = base_inspection or FileInspection(
        path=path,
        filename=path.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.VIDEO,
    )
    if base_inspection is None or insp.category == FormatCategory.OTHER:
        insp.category = FormatCategory.VIDEO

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

    sub_list: list[dict[str, Any]] = []
    for s in streams:
        ctype = s.get("codec_type")
        if ctype == "video" and insp.dimensions is None:
            w = s.get("width")
            h = s.get("height")
            if w and h:
                insp.dimensions = (int(w), int(h))
            insp.color_mode = s.get("pix_fmt")
            if s.get("bits_per_raw_sample"):
                try:
                    insp.bit_depth = int(s["bits_per_raw_sample"])
                except (TypeError, ValueError):
                    pass
            fps = _parse_fps(s.get("r_frame_rate") or s.get("avg_frame_rate"))
            if fps:
                insp.technical_details["fps"] = round(fps, 4)
            insp.technical_details["video_codec"] = s.get("codec_name", "")
            for key in ("color_space", "color_transfer", "color_primaries", "color_range"):
                if s.get(key):
                    insp.technical_details[key] = s[key]
            if s.get("color_transfer") in ("smpte2084", "arib-std-b67"):
                insp.technical_details["hdr"] = True
            # Check rotation
            tags = s.get("tags") or {}
            if "rotate" in tags:
                insp.technical_details["rotation"] = tags["rotate"]
            for sd in s.get("side_data_list") or []:
                if "rotation" in sd:
                    insp.technical_details["rotation"] = sd["rotation"]
        elif ctype == "audio" and insp.sample_rate is None:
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
            insp.technical_details["audio_codec"] = s.get("codec_name", "")
        elif ctype == "subtitle":
            sub_list.append(
                {
                    "index": s.get("index"),
                    "codec": s.get("codec_name", ""),
                    "language": (s.get("tags") or {}).get("language", ""),
                    "title": (s.get("tags") or {}).get("title", ""),
                }
            )

    insp.subtitles = sub_list
    return insp


def _ffmpeg_muxer_for_ext(ext: str) -> str:
    return {
        "mp4": "mp4",
        "m4v": "mp4",
        "mov": "mov",
        "mkv": "matroska",
        "avi": "avi",
        "wmv": "asf",
        "asf": "asf",
        "webm": "webm",
        "flv": "flv",
        "f4v": "f4v",
        "mpg": "mpeg",
        "vob": "vob",
        "ts": "mpegts",
        "mts": "mpegts",
        "m2ts": "mpegts",
        "mxf": "mxf",
        "3gp": "3gp",
        "3g2": "3g2",
        "ogv": "ogv",
        "dv": "dv",
        "nut": "nut",
        "rm": "rm",
        "h264": "h264",
        "h265": "hevc",
        "ivf": "ivf",
        "m2v": "mpeg2video",
    }[ext]


def _subtitle_codec_for_container(target_ext: str) -> str | None:
    if target_ext == "mkv":
        return "copy"
    if target_ext in ("mp4", "m4v", "mov", "3gp", "3g2"):
        return "mov_text"
    if target_ext == "webm":
        return "webvtt"
    return None


def _map_subtitles_args(
    s_streams: list[dict[str, Any]],
    target_ext: str,
    preserve_subtitles: bool,
) -> list[str]:
    if not s_streams or not preserve_subtitles:
        return []
    mkv_native = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle"})
    text_subs = frozenset({"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"})

    args: list[str] = []
    if target_ext == "mkv":
        # MKV accepts srt/ass/ssa/pgs/dvd directly via copy, but mov_text/text must become srt
        can_copy_all = all(str(s.get("codec_name", "")).lower() in mkv_native for s in s_streams)
        if can_copy_all:
            return ["-map", "0:s?", "-c:s", "copy"]
        for idx, sub_s in enumerate(s_streams):
            cname = str(sub_s.get("codec_name", "")).lower()
            if cname in mkv_native:
                args.extend(["-map", f"0:{sub_s['index']}", f"-c:s:{idx}", "copy"])
            elif cname in text_subs:
                args.extend(["-map", f"0:{sub_s['index']}", f"-c:s:{idx}", "srt"])
        return args

    sub_codec = _subtitle_codec_for_container(target_ext)
    if not sub_codec:
        return []
    compat_streams = [s for s in s_streams if str(s.get("codec_name", "")).lower() in text_subs]
    if not compat_streams:
        return []
    for sub_s in compat_streams:
        args.extend(["-map", f"0:{sub_s['index']}"])
    args.extend(["-c:s", sub_codec])
    return args


def convert_video(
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
    """Convert video containers, demux/remux elementary streams, or export animated GIF/WEBP/APNG."""
    if ffmpeg_exe is None:
        raise RuntimeError("FFmpeg is required for video conversion.")

    src_ext = source_ext.lower().lstrip(".")
    dst_ext = target_ext.lower().lstrip(".")
    warnings: list[str] = []
    _check_cancel(cancel_event)
    _emit(progress_cb, 10.0, f"Inspecting .{src_ext} video streams")

    probe = probe_media_ffprobe(source_path, ffprobe_exe)
    streams = probe.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    s_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

    if v_stream is None:
        raise ValueError(f"Source file '{source_path.name}' contains no video stream.")

    src_vcodec = str(v_stream.get("codec_name", "")).lower()
    src_acodec = str(a_stream.get("codec_name", "")).lower() if a_stream else None

    # Special route: Video -> Animated Image (gif, webp, apng)
    if dst_ext in ("gif", "webp", "apng"):
        _emit(progress_cb, 40.0, f"Exporting video to animated .{dst_ext}")
        args = [str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_path)]
        fps_val = options.fps or 15.0
        scale_expr = f",scale={options.resize[0]}:{options.resize[1]}:flags=lanczos" if options.resize else ""
        if dst_ext == "gif":
            vf = f"fps={fps_val}{scale_expr},split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"
            args.extend(["-vf", vf, "-loop", "0", str(target_path)])
            fid = FidelityLevel.LOSSY
            warnings.append("Video exported to 256-color animated GIF; audio dropped.")
        elif dst_ext == "webp":
            vf = f"fps={fps_val}{scale_expr}"
            args.extend(["-vf", vf, "-c:v", "libwebp_anim", "-loop", "0"])
            if options.prefer_lossless and options.quality is None:
                args.extend(["-lossless", "1"])
                fid = FidelityLevel.HIGH_FIDELITY
            else:
                args.extend(["-quality", str(options.quality or 85)])
                fid = FidelityLevel.LOSSY
            args.append(str(target_path))
            warnings.append("Video exported to animated WebP; audio dropped.")
        else:  # apng
            vf = f"fps={fps_val}{scale_expr}"
            args.extend(["-vf", vf, "-f", "apng", "-plays", "0", str(target_path)])
            fid = FidelityLevel.HIGH_FIDELITY
            warnings.append("Video exported to APNG; audio dropped.")
        run_safe(
            args,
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
            adapter_name="video",
            engine_name="ffmpeg",
            fidelity=fid,
            warnings=warnings,
        )

    args = [str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_path)]
    muxer = _ffmpeg_muxer_for_ext(dst_ext)

    # Check if stream copy (-c copy) is valid
    v_compat, a_compat = VIDEO_CONTAINER_COMPAT.get(dst_ext, (frozenset(), frozenset()))
    no_video_filters = (
        options.resize is None
        and options.fps is None
        and options.video_codec is None
        and options.crf is None
        and options.bitrate is None
    )
    no_audio_changes = (
        options.audio_codec is None
        and options.sample_rate is None
        and options.channels is None
    )
    can_copy_video = options.stream_copy_if_compatible and no_video_filters and (src_vcodec in v_compat)
    can_copy_audio = (
        a_stream is None
        or (dst_ext in ELEMENTARY_VIDEO_EXTS)
        or (options.stream_copy_if_compatible and no_audio_changes and src_acodec in a_compat)
    )

    fidelity = FidelityLevel.LOSSLESS

    if can_copy_video and can_copy_audio and dst_ext not in ("dv", "mxf", "rm"):
        args.extend(["-map", "0:v:0", "-c:v", "copy"])
        if dst_ext == "h264" and src_ext not in ("h264",):
            args.extend(["-bsf:v", "h264_mp4toannexb"])
        elif dst_ext == "h265" and src_ext not in ("h265", "hevc"):
            args.extend(["-bsf:v", "hevc_mp4toannexb"])

        if a_stream is not None and dst_ext not in ELEMENTARY_VIDEO_EXTS:
            args.extend(["-map", "0:a:0?", "-c:a", "copy"])
        elif a_stream is not None and dst_ext in ELEMENTARY_VIDEO_EXTS:
            args.append("-an")
            warnings.append(f"Elementary video stream .{dst_ext} contains video only; audio track omitted.")

        args.extend(_map_subtitles_args(s_streams, dst_ext, options.preserve_subtitles))
        if options.preserve_metadata:
            args.extend(["-map_metadata", "0"])
        if options.preserve_chapters and dst_ext not in ELEMENTARY_VIDEO_EXTS:
            args.extend(["-map_chapters", "0"])
        args.extend(["-f", muxer, str(target_path)])
        engine_desc = "ffmpeg (stream copy)"
    else:
        # Transcode path
        args.extend(["-map", "0:v:0"])
        vf_parts: list[str] = []
        if options.resize:
            vf_parts.append(f"scale={options.resize[0]}:{options.resize[1]}")
        if options.fps:
            vf_parts.append(f"fps={options.fps}")

        prefer_lossless = options.prefer_lossless and options.objective != ConversionObjective.WEB_READY and options.crf is None and options.bitrate is None

        if dst_ext in ("mkv", "nut"):
            vcodec = options.video_codec or ("ffv1" if prefer_lossless else "libx264")
            acodec = options.audio_codec or ("flac" if prefer_lossless else "opus")
            args.extend(["-c:v", vcodec])
            if vcodec == "libx264":
                args.extend(["-crf", str(options.crf or 18), "-pix_fmt", "yuv420p"])
                fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", acodec])
                if acodec != "flac" and acodec not in LOSSLESS_VIDEO_CODECS:
                    fidelity = FidelityLevel.LOSSY
        elif dst_ext == "avi":
            vcodec = options.video_codec or ("utvideo" if prefer_lossless else "mpeg4")
            acodec = options.audio_codec or ("pcm_s16le" if prefer_lossless else "libmp3lame")
            args.extend(["-c:v", vcodec])
            if vcodec == "mpeg4":
                args.extend(["-q:v", "3"])
                fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", acodec])
        elif dst_ext in ("mp4", "m4v", "mov", "f4v"):
            if options.video_codec:
                vcodec = options.video_codec
                args.extend(["-c:v", vcodec])
                fidelity = FidelityLevel.LOSSY
            elif prefer_lossless and dst_ext != "f4v":
                args.extend(["-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p"])
            else:
                args.extend(["-c:v", "libx264", "-crf", str(options.crf or 18), "-pix_fmt", "yuv420p"])
                fidelity = FidelityLevel.LOSSY
                warnings.append(f"Video encoded with H.264 (CRF {options.crf or 18}).")

            if a_stream is not None:
                if dst_ext == "mov" and prefer_lossless:
                    args.extend(["-map", "0:a:0?", "-c:a", "alac"])
                elif dst_ext in ("mp4", "m4v") and prefer_lossless:
                    args.extend(["-map", "0:a:0?", "-c:a", "flac", "-strict", "-2"])
                else:
                    args.extend(["-map", "0:a:0?", "-c:a", options.audio_codec or "aac", "-b:a", options.bitrate or "192k"])
                    fidelity = FidelityLevel.LOSSY
        elif dst_ext == "webm":
            if prefer_lossless:
                args.extend(["-c:v", "libvpx-vp9", "-lossless", "1"])
            else:
                args.extend(["-c:v", "libvpx-vp9", "-crf", str(options.crf or 28), "-b:v", "0"])
                fidelity = FidelityLevel.LOSSY
                warnings.append("WebM encoded with VP9.")
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "libopus", "-b:a", "192k"])
                if not prefer_lossless:
                    fidelity = FidelityLevel.LOSSY
                else:
                    # Opus audio is lossy even with lossless VP9 video
                    fidelity = FidelityLevel.LOSSY
                    warnings.append("WebM audio encoded with Opus (lossy).")
        elif dst_ext in ("wmv", "asf"):
            args.extend(["-c:v", "wmv2", "-q:v", "3"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "wmav2", "-b:a", "192k"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext == "flv":
            args.extend(["-c:v", "flv", "-q:v", "3"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "libmp3lame", "-ar", "44100"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext in ("mpg", "vob"):
            args.extend(["-c:v", "mpeg2video", "-q:v", "2"])
            if a_stream is not None:
                ac = "ac3" if dst_ext == "vob" else "mp2"
                args.extend(["-map", "0:a:0?", "-c:a", ac, "-b:a", "256k"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext in ("ts", "mts", "m2ts"):
            args.extend(["-c:v", "libx264", "-crf", str(options.crf or 18), "-pix_fmt", "yuv420p"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "192k"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext == "mxf":
            vf_parts = ["scale=720:576", "fps=25", "format=yuv422p"]
            args.extend(["-c:v", "mpeg2video", "-q:v", "2"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("MXF formatted to broadcast 720x576@25fps MPEG-2 + 48kHz PCM.")
        elif dst_ext == "dv":
            vf_parts = ["scale=720:576", "fps=25", "format=yuv420p"]
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"])
            fidelity = FidelityLevel.LOSSY
            warnings.append("DV formatted to PAL 720x576@25fps + 48kHz stereo PCM.")
        elif dst_ext in ("3gp", "3g2"):
            args.extend(["-c:v", "libx264", "-crf", str(options.crf or 23), "-pix_fmt", "yuv420p"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "aac", "-ar", "44100", "-b:a", "128k"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext == "ogv":
            args.extend(["-c:v", "libtheora", "-q:v", "7"])
            if a_stream is not None:
                args.extend(["-map", "0:a:0?", "-c:a", "libvorbis", "-q:a", "6"])
            fidelity = FidelityLevel.LOSSY
        elif dst_ext == "rm":
            args.extend(["-c:v", "rv20", "-an"])
            fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                warnings.append("RealMedia (.rm) export encoded video with RV20 and omitted audio.")
        elif dst_ext == "h264":
            args.extend(["-c:v", "libx264", "-qp" if prefer_lossless else "-crf", "0" if prefer_lossless else str(options.crf or 18), "-pix_fmt", "yuv420p", "-an"])
            if not prefer_lossless:
                fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                warnings.append("Raw .h264 elementary stream omits audio.")
        elif dst_ext == "h265":
            args.extend(["-c:v", "libx265", "-x265-params", "lossless=1" if prefer_lossless else f"crf={options.crf or 20}", "-pix_fmt", "yuv420p", "-an"])
            if not prefer_lossless:
                fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                warnings.append("Raw .h265 elementary stream omits audio.")
        elif dst_ext == "ivf":
            args.extend(["-c:v", "libvpx-vp9", "-lossless" if prefer_lossless else "-crf", "1" if prefer_lossless else str(options.crf or 28), "-an"])
            if not prefer_lossless:
                fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                warnings.append("Raw .ivf elementary stream omits audio.")
        elif dst_ext == "m2v":
            args.extend(["-c:v", "mpeg2video", "-q:v", "2", "-an"])
            fidelity = FidelityLevel.LOSSY
            if a_stream is not None:
                warnings.append("Raw .m2v elementary stream omits audio.")
        else:
            raise ValueError(f"Unsupported video target extension: .{dst_ext}")

        if vf_parts:
            args.extend(["-vf", ",".join(vf_parts)])
        if options.sample_rate and a_stream is not None and dst_ext not in ("dv", "mxf", "rm") and dst_ext not in ELEMENTARY_VIDEO_EXTS:
            args.extend(["-ar", str(options.sample_rate)])
        if options.channels and a_stream is not None and dst_ext not in ("dv", "mxf", "rm") and dst_ext not in ELEMENTARY_VIDEO_EXTS:
            args.extend(["-ac", str(options.channels)])

        args.extend(_map_subtitles_args(s_streams, dst_ext, options.preserve_subtitles))
        if options.preserve_metadata:
            args.extend(["-map_metadata", "0"])
        if options.preserve_chapters and dst_ext not in ELEMENTARY_VIDEO_EXTS:
            args.extend(["-map_chapters", "0"])
        args.extend(["-f", muxer, str(target_path)])
        engine_desc = "ffmpeg"

    _emit(progress_cb, 45.0, f"Running {engine_desc}")
    _check_cancel(cancel_event)

    run_safe(
        args,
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
        adapter_name="video",
        engine_name=engine_desc,
        fidelity=fidelity,
        warnings=warnings,
    )
