"""Real conversion and independent output-inspection tests for images, vectors, audio, video, and subtitles."""

from __future__ import annotations

from pathlib import Path

import av
import pytest
from PIL import Image

from app.config import AppConfig
from core.models import ConversionOptions, ConversionStatus
from core.orchestrator import ConversionOrchestrator


@pytest.fixture()
def orch(tmp_path: Path) -> ConversionOrchestrator:
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return ConversionOrchestrator(config=cfg, auto_discover=True)


def _assert_converted(orch: ConversionOrchestrator, src: Path, target_ext: str, out_dir: Path, opts: ConversionOptions | None = None) -> Path:
    res = orch.convert(src, target_ext, out_dir, options=opts or ConversionOptions())
    assert res.success is True, f"{src.name} -> .{target_ext} failed: {res.error_message}"
    assert res.status == ConversionStatus.COMPLETED
    assert res.output_path is not None and res.output_path.is_file()
    assert res.output_path.stat().st_size > 0
    return res.output_path


def test_raster_image_conversions_and_inspection(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "img_out"

    # Transparent PNG -> WEBP, TIFF, AVIF, BMP, JPG (with confirm_lossy=True)
    for target in ("webp", "tiff", "avif", "bmp"):
        out = _assert_converted(orch, media["transparent_png"], target, out_dir)
        with Image.open(out) as im:
            assert im.size == (64, 48), f"Unexpected size for {target}: {im.size}"

    jpg_out = _assert_converted(
        orch,
        media["transparent_png"],
        "jpg",
        out_dir,
        opts=ConversionOptions(confirm_lossy=True),
    )
    with Image.open(jpg_out) as im:
        assert im.size == (64, 48)
        assert im.mode == "RGB"

    # Animated GIF -> WEBP (animated)
    anim_webp = _assert_converted(orch, media["animated_gif"], "webp", out_dir)
    with Image.open(anim_webp) as im:
        assert getattr(im, "n_frames", 1) == 4

    # Multipage TIFF -> PDF
    tiff_pdf = _assert_converted(orch, media["multipage_tiff"], "pdf", out_dir)
    import pymupdf

    with pymupdf.open(str(tiff_pdf)) as pdf:
        assert pdf.page_count == 3


def test_vector_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "vec_out"

    # SVG -> PDF (vector-preserving or high-fidelity) & PNG
    pdf_out = _assert_converted(orch, media["svg"], "pdf", out_dir)
    import pymupdf

    with pymupdf.open(str(pdf_out)) as pdf:
        assert pdf.page_count >= 1

    png_out = _assert_converted(
        orch,
        media["svg"],
        "png",
        out_dir,
        opts=ConversionOptions(confirm_lossy=True),
    )
    with Image.open(png_out) as im:
        assert im.width > 0 and im.height > 0


def test_audio_and_subtitle_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "av_out"

    # Subtitles: SRT <-> VTT <-> ASS
    vtt_out = _assert_converted(orch, media["srt"], "vtt", out_dir)
    vtt_text = vtt_out.read_text(encoding="utf-8")
    assert "WEBVTT" in vtt_text and "First subtitle cue" in vtt_text

    ass_out = _assert_converted(orch, media["srt"], "ass", out_dir)
    assert "First subtitle cue" in ass_out.read_text(encoding="utf-8")

    srt_from_vtt = _assert_converted(orch, media["vtt"], "srt", out_dir)
    assert "Second subtitle cue" in srt_from_vtt.read_text(encoding="utf-8")

    # Audio: WAV -> FLAC, MP3, OGG, M4A (if ffmpeg available)
    if "wav" in media:
        flac_out = _assert_converted(orch, media["wav"], "flac", out_dir)
        with av.open(str(flac_out)) as container:
            assert len(container.streams.audio) == 1
            a_stream = container.streams.audio[0]
            assert a_stream.cctx.sample_rate == 48000
            assert a_stream.cctx.channels == 2

        mp3_out = _assert_converted(
            orch,
            media["wav"],
            "mp3",
            out_dir,
            opts=ConversionOptions(confirm_lossy=True),
        )
        with av.open(str(mp3_out)) as container:
            assert len(container.streams.audio) == 1

    if "flac" in media:
        wav_out = _assert_converted(orch, media["flac"], "wav", out_dir)
        with av.open(str(wav_out)) as container:
            assert container.streams.audio[0].cctx.sample_rate == 44100


def test_video_conversions_and_stream_inspection(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    media = fixtures_manifest["media"]
    out_dir = tmp_path / "vid_out"

    if "mkv" in media:
        mp4_out = _assert_converted(orch, media["mkv"], "mp4", out_dir)
        with av.open(str(mp4_out)) as container:
            assert len(container.streams.video) >= 1
            assert len(container.streams.audio) >= 1
            v = container.streams.video[0]
            assert v.cctx.width == 160 and v.cctx.height == 120

        # Extract audio track from video -> FLAC
        flac_from_mkv = _assert_converted(
            orch,
            media["mkv"],
            "flac",
            out_dir,
            opts=ConversionOptions(confirm_lossy=True),
        )
        with av.open(str(flac_from_mkv)) as container:
            assert len(container.streams.audio) >= 1
