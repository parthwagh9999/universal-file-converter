"""Safe archive inspection and extraction with zip-slip, symlink, and zip-bomb defense.

Supports ZIP, TAR (.tar, .tar.gz/.tgz, .tar.bz2/.tbz2, .tar.xz/.txz), and
single-stream compressed files (.gz, .bz2, .xz) natively in pure Python with
streaming byte counters to defeat forged-header zip bombs.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import stat
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from security.validation import (
    PathTraversalError,
    SecurityError,
    SymlinkSecurityError,
    check_disk_space,
    redact_path_for_log,
    sanitize_filename,
    validate_input_file,
    validate_relative_subpath,
)


class ArchiveSecurityError(SecurityError):
    """Base exception for archive security violations."""


class ZipSlipError(ArchiveSecurityError):
    """Raised when an archive member attempts path traversal outside target dir."""


class ArchiveSymlinkError(ArchiveSecurityError):
    """Raised when an archive contains a disallowed symlink, hardlink, or device."""


class ZipBombError(ArchiveSecurityError):
    """Raised when compression ratio, extracted size, or entry count indicates a zip bomb."""


class ArchiveDepthLimitError(ArchiveSecurityError):
    """Raised when nested archive depth exceeds configured limits."""


class ArchiveFileCountLimitError(ZipBombError):
    """Raised when archive member count exceeds max_files."""


_NESTED_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".zip",
        ".tar",
        ".tgz",
        ".tbz",
        ".tbz2",
        ".txz",
        ".gz",
        ".bz2",
        ".xz",
        ".lzma",
        ".7z",
        ".rar",
        ".cbz",
        ".cbr",
        ".cbt",
        ".jar",
        ".war",
        ".ear",
        ".apk",
    }
)


@dataclass(frozen=True)
class ArchiveLimits:
    """Configurable safety bounds for archive inspection and extraction."""

    max_total_bytes: int = 512 * 1024 * 1024  # 512 MiB
    max_single_file_bytes: int = 256 * 1024 * 1024  # 256 MiB
    max_files: int = 10_000
    max_compression_ratio: float = 100.0
    min_size_for_ratio_bytes: int = 16 * 1024  # 16 KiB threshold avoids tiny-file false positives
    max_nesting_depth: int = 3
    allow_symlinks: bool = False
    disk_safety_margin_bytes: int = 10 * 1024 * 1024


@dataclass
class ArchiveInspectionReport:
    """Summary of pre-extraction security inspection."""

    archive_path: Path
    archive_format: str
    entry_count: int = 0
    total_compressed_bytes: int = 0
    total_uncompressed_bytes: int = 0
    max_observed_ratio: float = 0.0
    max_nesting_depth: int = 0
    issues: list[str] = field(default_factory=list)

    @property
    def is_safe(self) -> bool:
        return len(self.issues) == 0


@dataclass
class _ExtractionState:
    total_bytes: int = 0
    total_files: int = 0


def _is_nested_archive_name(name: str) -> bool:
    lower = name.lower()
    for ext in _NESTED_ARCHIVE_EXTENSIONS:
        if lower.endswith(ext):
            return True
    return False


def _detect_archive_format(path: Path) -> str:
    """Detect archive container format using magic bytes and filename suffixes."""
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError as exc:
        raise ArchiveSecurityError(
            f"Cannot read archive header: {redact_path_for_log(path)}"
        ) from exc

    lower = path.name.lower()
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    if lower.endswith((".tar.gz", ".tgz")):
        return "tar"
    if lower.endswith((".tar.bz2", ".tbz", ".tbz2")):
        return "tar"
    if lower.endswith((".tar.xz", ".txz")):
        return "tar"
    if lower.endswith(".tar"):
        return "tar"
    if head.startswith(b"\x1f\x8b\x08"):
        return "gzip"
    if head.startswith(b"BZh"):
        return "bz2"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    raise ArchiveSecurityError(
        f"Unsupported or unrecognized archive format: {redact_path_for_log(path)}"
    )


def _compute_ratio(uncompressed: int, compressed: int) -> float:
    if uncompressed <= 0:
        return 0.0
    if compressed <= 0:
        return float(uncompressed)
    return uncompressed / compressed


def _validate_member_dest(
    dest_dir: Path,
    member_name: str,
    *,
    allow_symlinks: bool = False,
) -> Path:
    try:
        return validate_relative_subpath(
            dest_dir,
            member_name,
            allow_symlinks=allow_symlinks,
            check_reserved_names=True,
        )
    except SymlinkSecurityError as exc:
        raise ArchiveSymlinkError(str(exc)) from exc
    except (PathTraversalError, SecurityError) as exc:
        raise ZipSlipError(str(exc)) from exc


def _zip_entry_is_symlink(info: zipfile.ZipInfo) -> bool:
    unix_mode = info.external_attr >> 16
    return stat.S_ISLNK(unix_mode)


def _check_ratio_and_size(
    entry_name: str,
    uncompressed: int,
    compressed: int,
    limits: ArchiveLimits,
) -> float:
    if uncompressed > limits.max_single_file_bytes:
        raise ZipBombError(
            f"Archive entry '{sanitize_filename(entry_name)}' exceeds single-file limit "
            f"({uncompressed} > {limits.max_single_file_bytes} bytes)."
        )
    ratio = _compute_ratio(uncompressed, compressed)
    if (
        uncompressed >= limits.min_size_for_ratio_bytes
        and ratio > limits.max_compression_ratio
    ):
        raise ZipBombError(
            f"Archive entry '{sanitize_filename(entry_name)}' compression ratio "
            f"{ratio:.1f}:1 exceeds limit {limits.max_compression_ratio:.1f}:1."
        )
    return ratio


def _inspect_zip_stream(
    stream: BinaryIO,
    archive_label: str,
    archive_byte_size: int,
    limits: ArchiveLimits,
    report: ArchiveInspectionReport,
    depth: int,
    *,
    inspect_nested: bool,
    raise_on_violation: bool,
) -> None:
    def _record_or_raise(exc: ArchiveSecurityError) -> None:
        if raise_on_violation:
            raise exc
        report.issues.append(str(exc))

    try:
        zf = zipfile.ZipFile(stream, "r")
    except zipfile.BadZipFile as exc:
        _record_or_raise(ArchiveSecurityError(f"Corrupted ZIP archive '{archive_label}': {exc}"))
        return

    with zf:
        infos = zf.infolist()
        if report.entry_count + len(infos) > limits.max_files:
            _record_or_raise(
                ArchiveFileCountLimitError(
                    f"Archive entry count exceeds max_files ({limits.max_files})."
                )
            )
            if not raise_on_violation:
                return

        dummy_base = Path(os.path.abspath(".__archive_inspect_root__"))
        for info in infos:
            report.entry_count += 1
            if report.entry_count > limits.max_files:
                _record_or_raise(
                    ArchiveFileCountLimitError(
                        f"Archive entry count exceeds max_files ({limits.max_files})."
                    )
                )
                break

            if _zip_entry_is_symlink(info) and not limits.allow_symlinks:
                _record_or_raise(
                    ArchiveSymlinkError(
                        f"Disallowed symlink entry in ZIP: {sanitize_filename(info.filename)}"
                    )
                )

            # Directories still get path-checked for traversal, skip size checks.
            member_clean = info.filename.rstrip("/\\")
            if member_clean:
                try:
                    _validate_member_dest(
                        dummy_base, member_clean, allow_symlinks=limits.allow_symlinks
                    )
                except ArchiveSecurityError as exc:
                    _record_or_raise(exc)

            if info.is_dir():
                continue

            report.total_compressed_bytes += max(info.compress_size, 0)
            report.total_uncompressed_bytes += max(info.file_size, 0)

            try:
                ratio = _check_ratio_and_size(
                    info.filename, info.file_size, info.compress_size, limits
                )
                report.max_observed_ratio = max(report.max_observed_ratio, ratio)
            except ArchiveSecurityError as exc:
                _record_or_raise(exc)

            if report.total_uncompressed_bytes > limits.max_total_bytes:
                _record_or_raise(
                    ZipBombError(
                        f"Total uncompressed bytes ({report.total_uncompressed_bytes}) "
                        f"exceeds limit ({limits.max_total_bytes})."
                    )
                )

            if _is_nested_archive_name(info.filename):
                next_depth = depth + 1
                report.max_nesting_depth = max(report.max_nesting_depth, next_depth)
                if next_depth > limits.max_nesting_depth:
                    _record_or_raise(
                        ArchiveDepthLimitError(
                            f"Nested archive depth {next_depth} exceeds limit "
                            f"{limits.max_nesting_depth}: {sanitize_filename(info.filename)}"
                        )
                    )
                elif (
                    inspect_nested
                    and info.file_size <= min(limits.max_single_file_bytes, 32 * 1024 * 1024)
                    and info.filename.lower().endswith(".zip")
                ):
                    try:
                        with zf.open(info, "r") as nested_fp:
                            raw = nested_fp.read(limits.max_single_file_bytes + 1)
                        if len(raw) <= limits.max_single_file_bytes:
                            _inspect_zip_stream(
                                io.BytesIO(raw),
                                info.filename,
                                len(raw),
                                limits,
                                report,
                                next_depth,
                                inspect_nested=True,
                                raise_on_violation=raise_on_violation,
                            )
                    except ArchiveSecurityError:
                        raise
                    except (zipfile.BadZipFile, OSError, EOFError) as exc:
                        report.issues.append(
                            f"Could not inspect nested archive '{sanitize_filename(info.filename)}': {exc}"
                        )

        if archive_byte_size > 0 and report.total_uncompressed_bytes >= limits.min_size_for_ratio_bytes:
            overall_ratio = _compute_ratio(report.total_uncompressed_bytes, archive_byte_size)
            report.max_observed_ratio = max(report.max_observed_ratio, overall_ratio)
            if overall_ratio > limits.max_compression_ratio:
                _record_or_raise(
                    ZipBombError(
                        f"Overall archive compression ratio {overall_ratio:.1f}:1 "
                        f"exceeds limit {limits.max_compression_ratio:.1f}:1."
                    )
                )


def inspect_archive(
    archive_path: str | Path,
    *,
    limits: ArchiveLimits | None = None,
    inspect_nested: bool = True,
    raise_on_violation: bool = False,
) -> ArchiveInspectionReport:
    """Inspect an archive for zip-slip, symlinks, zip bombs, and nesting depth."""
    cfg = limits or ArchiveLimits()
    validated = validate_input_file(archive_path, allow_symlinks=False)
    fmt = _detect_archive_format(validated)
    archive_size = validated.stat().st_size

    report = ArchiveInspectionReport(archive_path=validated, archive_format=fmt)

    def _record_or_raise(exc: ArchiveSecurityError) -> None:
        if raise_on_violation:
            raise exc
        report.issues.append(str(exc))

    if fmt == "zip":
        with open(validated, "rb") as f:
            _inspect_zip_stream(
                f,
                validated.name,
                archive_size,
                cfg,
                report,
                depth=0,
                inspect_nested=inspect_nested,
                raise_on_violation=raise_on_violation,
            )
        return report

    if fmt == "tar":
        dummy_base = Path(os.path.abspath(".__archive_inspect_root__"))
        try:
            with tarfile.open(validated, "r:*") as tf:
                for member in tf:
                    report.entry_count += 1
                    if report.entry_count > cfg.max_files:
                        _record_or_raise(
                            ArchiveFileCountLimitError(
                                f"TAR entry count exceeds max_files ({cfg.max_files})."
                            )
                        )
                        break

                    if member.issym() or member.islnk():
                        if not cfg.allow_symlinks:
                            _record_or_raise(
                                ArchiveSymlinkError(
                                    f"Disallowed link entry in TAR: {sanitize_filename(member.name)}"
                                )
                            )
                    elif member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                        _record_or_raise(
                            ArchiveSymlinkError(
                                f"Disallowed device/FIFO entry in TAR: {sanitize_filename(member.name)}"
                            )
                        )

                    clean_name = member.name.rstrip("/\\")
                    if clean_name and clean_name != ".":
                        try:
                            _validate_member_dest(
                                dummy_base, clean_name, allow_symlinks=cfg.allow_symlinks
                            )
                        except ArchiveSecurityError as exc:
                            _record_or_raise(exc)

                    if member.isdir():
                        continue

                    report.total_uncompressed_bytes += max(member.size, 0)
                    if member.size > cfg.max_single_file_bytes:
                        _record_or_raise(
                            ZipBombError(
                                f"TAR entry '{sanitize_filename(member.name)}' exceeds single-file limit."
                            )
                        )
                    if report.total_uncompressed_bytes > cfg.max_total_bytes:
                        _record_or_raise(
                            ZipBombError(
                                f"Total TAR uncompressed bytes ({report.total_uncompressed_bytes}) "
                                f"exceeds limit ({cfg.max_total_bytes})."
                            )
                        )
                    if _is_nested_archive_name(member.name):
                        report.max_nesting_depth = max(report.max_nesting_depth, 1)
                        if 1 > cfg.max_nesting_depth:
                            _record_or_raise(
                                ArchiveDepthLimitError(
                                    f"Nested archive depth 1 exceeds limit {cfg.max_nesting_depth}."
                                )
                            )
        except tarfile.TarError as exc:
            _record_or_raise(ArchiveSecurityError(f"Corrupted TAR archive: {exc}"))

        report.total_compressed_bytes = archive_size
        if archive_size > 0 and report.total_uncompressed_bytes >= cfg.min_size_for_ratio_bytes:
            ratio = _compute_ratio(report.total_uncompressed_bytes, archive_size)
            report.max_observed_ratio = ratio
            if ratio > cfg.max_compression_ratio:
                _record_or_raise(
                    ZipBombError(
                        f"TAR compression ratio {ratio:.1f}:1 exceeds limit {cfg.max_compression_ratio:.1f}:1."
                    )
                )
        return report

    # Single-stream compressed files (.gz, .bz2, .xz): stream-count bytes up to limit.
    report.entry_count = 1
    report.total_compressed_bytes = archive_size
    opener = {"gzip": gzip.open, "bz2": bz2.open, "xz": lzma.open}[fmt]
    total_read = 0
    try:
        with opener(validated, "rb") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > cfg.max_single_file_bytes or total_read > cfg.max_total_bytes:
                    _record_or_raise(
                        ZipBombError(
                            f"Decompressed {fmt} stream exceeds configured size limit."
                        )
                    )
                    break
                if (
                    total_read >= cfg.min_size_for_ratio_bytes
                    and _compute_ratio(total_read, archive_size) > cfg.max_compression_ratio
                ):
                    _record_or_raise(
                        ZipBombError(
                            f"{fmt} stream compression ratio exceeds {cfg.max_compression_ratio:.1f}:1."
                        )
                    )
                    break
    except (OSError, EOFError, lzma.LZMAError) as exc:
        _record_or_raise(ArchiveSecurityError(f"Corrupted {fmt} stream: {exc}"))

    report.total_uncompressed_bytes = total_read
    report.max_observed_ratio = _compute_ratio(total_read, archive_size)
    return report


def _stream_copy_bounded(
    src: BinaryIO,
    dest_file: Path,
    *,
    compressed_size: int,
    limits: ArchiveLimits,
    state: _ExtractionState,
    archive_file_size: int,
) -> int:
    """Copy a stream to dest_file while enforcing live zip-bomb byte and ratio limits."""
    entry_written = 0
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(dest_file, "wb") as out:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                n = len(chunk)
                entry_written += n
                state.total_bytes += n

                if entry_written > limits.max_single_file_bytes:
                    raise ZipBombError(
                        f"Extracted entry exceeded max_single_file_bytes ({limits.max_single_file_bytes})."
                    )
                if state.total_bytes > limits.max_total_bytes:
                    raise ZipBombError(
                        f"Total extracted bytes exceeded max_total_bytes ({limits.max_total_bytes})."
                    )

                denom = compressed_size if compressed_size > 0 else archive_file_size
                if (
                    entry_written >= limits.min_size_for_ratio_bytes
                    and _compute_ratio(entry_written, denom) > limits.max_compression_ratio
                ):
                    raise ZipBombError(
                        f"Live compression ratio exceeded {limits.max_compression_ratio:.1f}:1."
                    )
                if (
                    state.total_bytes >= limits.min_size_for_ratio_bytes
                    and archive_file_size > 0
                    and _compute_ratio(state.total_bytes, archive_file_size)
                    > limits.max_compression_ratio
                ):
                    raise ZipBombError(
                        f"Live total archive ratio exceeded {limits.max_compression_ratio:.1f}:1."
                    )

                out.write(chunk)
    except ArchiveSecurityError:
        if dest_file.exists():
            try:
                os.unlink(dest_file)
            except OSError:
                pass
        raise
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError, lzma.LZMAError) as exc:
        if dest_file.exists():
            try:
                os.unlink(dest_file)
            except OSError:
                pass
        raise ArchiveSecurityError(f"Corrupted or tampered archive stream: {exc}") from exc
    except Exception:
        if dest_file.exists():
            try:
                os.unlink(dest_file)
            except OSError:
                pass
        raise
    return entry_written


def safe_extract_archive(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    limits: ArchiveLimits | None = None,
    extract_nested: bool = False,
    _depth: int = 0,
    _state: _ExtractionState | None = None,
) -> list[Path]:
    """Safely extract an archive into dest_dir with full security enforcement.

    Performs pre-extraction validation AND live streaming byte/ratio checks so
    forged headers cannot bypass zip-bomb protections.
    """
    cfg = limits or ArchiveLimits()
    state = _state or _ExtractionState()

    if _depth > cfg.max_nesting_depth:
        raise ArchiveDepthLimitError(
            f"Nested archive depth {_depth} exceeds limit {cfg.max_nesting_depth}."
        )

    validated_archive = validate_input_file(archive_path, allow_symlinks=False)
    dest_root = Path(os.path.abspath(os.fspath(dest_dir)))
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_resolved = Path(os.path.realpath(dest_root))

    # Pre-inspection catches declared bombs, traversal, symlinks, and file counts before writing.
    report = inspect_archive(
        validated_archive,
        limits=cfg,
        inspect_nested=extract_nested,
        raise_on_violation=True,
    )

    check_disk_space(
        dest_resolved,
        report.total_uncompressed_bytes,
        safety_margin_bytes=cfg.disk_safety_margin_bytes,
    )

    archive_size = validated_archive.stat().st_size
    extracted_paths: list[Path] = []
    fmt = report.archive_format

    if fmt == "zip":
        with zipfile.ZipFile(validated_archive, "r") as zf:
            for info in zf.infolist():
                if _zip_entry_is_symlink(info) and not cfg.allow_symlinks:
                    raise ArchiveSymlinkError(
                        f"Disallowed symlink in ZIP: {sanitize_filename(info.filename)}"
                    )
                clean_member = info.filename.rstrip("/\\")
                if not clean_member:
                    continue
                target = _validate_member_dest(
                    dest_resolved, clean_member, allow_symlinks=cfg.allow_symlinks
                )
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                state.total_files += 1
                if state.total_files > cfg.max_files:
                    raise ArchiveFileCountLimitError(
                        f"Total extracted files exceeded max_files ({cfg.max_files})."
                    )

                with zf.open(info, "r") as src:
                    _stream_copy_bounded(
                        src,
                        target,
                        compressed_size=info.compress_size,
                        limits=cfg,
                        state=state,
                        archive_file_size=archive_size,
                    )
                extracted_paths.append(target)

                if extract_nested and _is_nested_archive_name(target.name):
                    next_depth = _depth + 1
                    if next_depth > cfg.max_nesting_depth:
                        raise ArchiveDepthLimitError(
                            f"Nested archive depth {next_depth} exceeds limit {cfg.max_nesting_depth}."
                        )
                    if target.suffix.lower() in {".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz"}:
                        nested_dir = target.parent / f"{target.stem}_extracted"
                        extracted_paths.extend(
                            safe_extract_archive(
                                target,
                                nested_dir,
                                limits=cfg,
                                extract_nested=True,
                                _depth=next_depth,
                                _state=state,
                            )
                        )
        return extracted_paths

    if fmt == "tar":
        with tarfile.open(validated_archive, "r:*") as tf:
            for member in tf:
                if member.issym() or member.islnk():
                    if not cfg.allow_symlinks:
                        raise ArchiveSymlinkError(
                            f"Disallowed link in TAR: {sanitize_filename(member.name)}"
                        )
                    continue
                if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                    raise ArchiveSymlinkError(
                        f"Disallowed special file in TAR: {sanitize_filename(member.name)}"
                    )

                clean_member = member.name.rstrip("/\\")
                if not clean_member or clean_member == ".":
                    continue
                target = _validate_member_dest(
                    dest_resolved, clean_member, allow_symlinks=cfg.allow_symlinks
                )
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                state.total_files += 1
                if state.total_files > cfg.max_files:
                    raise ArchiveFileCountLimitError(
                        f"Total extracted files exceeded max_files ({cfg.max_files})."
                    )

                src = tf.extractfile(member)
                if src is None:
                    continue
                with src:
                    _stream_copy_bounded(
                        src,
                        target,
                        compressed_size=0,
                        limits=cfg,
                        state=state,
                        archive_file_size=archive_size,
                    )
                extracted_paths.append(target)

                if extract_nested and _is_nested_archive_name(target.name):
                    next_depth = _depth + 1
                    if next_depth > cfg.max_nesting_depth:
                        raise ArchiveDepthLimitError(
                            f"Nested archive depth {next_depth} exceeds limit {cfg.max_nesting_depth}."
                        )
                    if target.suffix.lower() in {".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz"}:
                        nested_dir = target.parent / f"{target.stem}_extracted"
                        extracted_paths.extend(
                            safe_extract_archive(
                                target,
                                nested_dir,
                                limits=cfg,
                                extract_nested=True,
                                _depth=next_depth,
                                _state=state,
                            )
                        )
        return extracted_paths

    # Single-stream (.gz, .bz2, .xz)
    opener = {"gzip": gzip.open, "bz2": bz2.open, "xz": lzma.open}[fmt]
    out_stem = validated_archive.stem or "decompressed_output"
    target = _validate_member_dest(
        dest_resolved, sanitize_filename(out_stem), allow_symlinks=cfg.allow_symlinks
    )
    state.total_files += 1
    if state.total_files > cfg.max_files:
        raise ArchiveFileCountLimitError(
            f"Total extracted files exceeded max_files ({cfg.max_files})."
        )
    with opener(validated_archive, "rb") as src:
        _stream_copy_bounded(
            src,
            target,
            compressed_size=archive_size,
            limits=cfg,
            state=state,
            archive_file_size=archive_size,
        )
    extracted_paths.append(target)
    return extracted_paths
