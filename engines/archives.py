"""Archive & package conversion engine with strict safety and hash verification.

Supports:
- Native Python containers/streams: ZIP, JAR, WAR, EAR, APK, TAR, GZ, TGZ,
  BZ2, TBZ2, XZ, TXZ, ZST, TZST, LZMA, CPIO (SVR4 newc), AR (GNU/BSD)
- 7-Zip CLI formats (when `7z` is available): 7Z, WIM, CAB (read), ISO (read),
  DEB (read), RAR (read-only; proprietary RAR creation is not supported)
- Fallback pure-Python 7Z via `py7zr` when `7z` binary is absent.

Security & Integrity:
- Enforces `security.archive_safe` (zip-slip, symlink, zip-bomb, nesting depth).
- Pre-inspects 7z/RAR/ISO/CAB/DEB/WIM/CPIO/AR headers before extraction.
- Never modifies original source files; stages inside isolated `work_dir`.
- Verifies SHA-256 hashes of every entry after repackaging.
"""

from __future__ import annotations

import bz2
import datetime as dt
import gzip
import hashlib
import io
import lzma
import os
import shutil
import stat
import struct
import tarfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from backports import zstd

from security.archive_safe import (
    ArchiveFileCountLimitError,
    ArchiveLimits,
    ArchiveSecurityError,
    ArchiveSymlinkError,
    ZipBombError,
    ZipSlipError,
    inspect_archive,
    safe_extract_archive,
)
from security.subprocess_safe import (
    ExecutableNotFoundError,
    SubprocessSecurityError,
    resolve_executable,
    run_safe,
)
from security.validation import (
    PathTraversalError,
    SecurityError,
    SymlinkSecurityError,
    check_disk_space,
    redact_path_for_log,
    sanitize_filename,
    validate_input_file,
    validate_output_path,
    validate_relative_subpath,
)

try:
    import py7zr  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    py7zr = None  # type: ignore[assignment]


ProgressCB = Callable[[float, str], None]

READ_WRITE_ARCHIVE_EXTS: frozenset[str] = frozenset(
    {
        "zip",
        "7z",
        "tar",
        "gz",
        "tgz",
        "bz2",
        "tbz2",
        "xz",
        "txz",
        "zst",
        "tzst",
        "lzma",
        "cpio",
        "ar",
        "apk",
        "jar",
        "war",
        "ear",
        "wim",
    }
)

READ_ONLY_ARCHIVE_EXTS: frozenset[str] = frozenset({"rar", "iso", "cab", "deb"})
ALL_ARCHIVE_EXTS: frozenset[str] = READ_WRITE_ARCHIVE_EXTS | READ_ONLY_ARCHIVE_EXTS

_ZIP_FAMILY: frozenset[str] = frozenset({"zip", "apk", "jar", "war", "ear"})
_TAR_FAMILY: frozenset[str] = frozenset({"tar", "tgz", "tbz2", "txz", "tzst"})
_STREAM_FAMILY: frozenset[str] = frozenset({"gz", "bz2", "xz", "zst", "lzma"})
_SEVENZIP_READ_ONLY_FAMILY: frozenset[str] = frozenset({"rar", "iso", "cab", "deb"})


@dataclass
class ArchiveEntryMeta:
    """Metadata for a single archive entry."""

    rel_path: str
    size: int
    compressed_size: int | None = None
    mtime: float | None = None
    mode: int = 0o644
    is_dir: bool = False
    is_encrypted: bool = False
    sha256: str | None = None


@dataclass
class ArchiveInspectionInfo:
    """Detailed inspection result for an archive or compressed package."""

    format_ext: str
    entry_count: int
    file_count: int
    dir_count: int
    total_uncompressed_bytes: int
    total_compressed_bytes: int
    is_encrypted: bool = False
    has_signatures: bool = False
    entries: list[ArchiveEntryMeta] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    engine: str = "python-stdlib"


@dataclass
class ArchiveConversionSummary:
    """Result summary returned by `convert_archive`."""

    source_ext: str
    target_ext: str
    entry_count: int
    verified_entries: int
    entry_hashes: dict[str, str]
    warnings: list[str]
    engine_used: str
    store_only: bool
    tar_wrapped: bool = False


def find_7z_executable(explicit_path: Path | None = None) -> Path | None:
    """Locate 7-Zip CLI executable safely."""
    candidates: list[Path] = []
    if explicit_path is not None:
        candidates.append(explicit_path)
    for name in ("7z", "7za", "7zz", "7z.exe"):
        try:
            resolved = resolve_executable(name)
            candidates.append(Path(resolved))
        except ExecutableNotFoundError:
            pass
    win_candidates = (
        Path(r"C:\Program Files\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
        Path(os.path.expanduser(r"~\scoop\shims\7z.exe")),
        Path(os.path.expanduser(r"~\scoop\apps\7zip\current\7z.exe")),
    )
    candidates.extend(win_candidates)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Archive conversion cancelled by user.")


def _normalize_ext(path: Path, ext_override: str | None = None) -> str:
    if ext_override:
        return ext_override.lower().lstrip(".")
    name = path.name.lower()
    if name.endswith(".tar.gz"):
        return "tgz"
    if name.endswith((".tar.bz2", ".tar.bz")):
        return "tbz2"
    if name.endswith(".tar.xz"):
        return "txz"
    if name.endswith(".tar.zst"):
        return "tzst"
    return path.suffix.lower().lstrip(".")


def _parse_7z_slt_output(stdout_text: str) -> tuple[list[dict[str, str]], bool]:
    """Parse `7z l -slt` blocks into entry dicts and detect archive-level encryption."""
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    in_entries = False
    is_encrypted = False

    for raw_line in stdout_text.splitlines():
        line = raw_line.rstrip("\r\n")
        if line.startswith("----------"):
            in_entries = True
            if current:
                entries.append(current)
                current = {}
            continue
        if not line.strip():
            if in_entries and current:
                entries.append(current)
                current = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip()
            if not in_entries:
                if key == "Encrypted" and val == "+":
                    is_encrypted = True
                continue
            current[key] = val
            if key == "Encrypted" and val == "+":
                is_encrypted = True

    if in_entries and current:
        entries.append(current)
    return entries, is_encrypted


def _validate_7z_entries_safe(
    raw_entries: list[dict[str, str]],
    archive_size: int,
    limits: ArchiveLimits,
) -> list[ArchiveEntryMeta]:
    """Validate 7z listing entries against zip-slip, symlinks, and zip-bomb limits."""
    if len(raw_entries) > limits.max_files:
        raise ArchiveFileCountLimitError(
            f"Archive entry count ({len(raw_entries)}) exceeds max_files ({limits.max_files})."
        )

    dummy_base = Path(os.path.abspath(".__archive_7z_check__"))
    parsed: list[ArchiveEntryMeta] = []
    total_uncompressed = 0

    for item in raw_entries:
        raw_name = item.get("Path", "")
        if not raw_name:
            continue
        rel_clean = raw_name.replace("\\", "/").strip("/")
        if not rel_clean:
            continue

        # Enforce zip-slip & reserved-name checks
        try:
            validate_relative_subpath(
                dummy_base,
                rel_clean,
                allow_symlinks=limits.allow_symlinks,
                check_reserved_names=True,
            )
        except SymlinkSecurityError as exc:
            raise ArchiveSymlinkError(str(exc)) from exc
        except (PathTraversalError, SecurityError) as exc:
            raise ZipSlipError(str(exc)) from exc

        attrs = item.get("Attributes", "")
        folder_flag = item.get("Folder", "") == "+"
        is_dir = folder_flag or ("D" in attrs and not item.get("Size"))
        sym_target = item.get("Symbolic Link", "") or item.get("Hard Link", "")
        mode_str = item.get("Mode", "")
        if (sym_target or mode_str.startswith("l")) and not limits.allow_symlinks:
            raise ArchiveSymlinkError(
                f"Disallowed symlink/hardlink in archive: {sanitize_filename(rel_clean)}"
            )

        size_val = int(item.get("Size") or 0)
        packed_val = int(item.get("Packed Size") or 0) if item.get("Packed Size") else None
        enc = item.get("Encrypted", "") == "+"

        if not is_dir:
            if size_val > limits.max_single_file_bytes:
                raise ZipBombError(
                    f"Archive entry '{sanitize_filename(rel_clean)}' exceeds single-file limit "
                    f"({size_val} > {limits.max_single_file_bytes} bytes)."
                )
            total_uncompressed += size_val
            if total_uncompressed > limits.max_total_bytes:
                raise ZipBombError(
                    f"Total uncompressed size ({total_uncompressed}) exceeds limit ({limits.max_total_bytes})."
                )
            denom = packed_val if (packed_val and packed_val > 0) else max(archive_size, 1)
            if (
                size_val >= limits.min_size_for_ratio_bytes
                and (size_val / denom) > limits.max_compression_ratio
            ):
                raise ZipBombError(
                    f"Archive entry '{sanitize_filename(rel_clean)}' compression ratio exceeds limit."
                )

        mtime_val: float | None = None
        modified_str = item.get("Modified", "")
        if modified_str:
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    mtime_val = dt.datetime.strptime(modified_str[:26], fmt).timestamp()
                    break
                except ValueError:
                    continue

        mode_int = 0o755 if is_dir else 0o644
        if "Mode" in item and len(item["Mode"]) >= 10:
            # e.g. -rw-r--r--
            m_txt = item["Mode"][1:10]
            bits = 0
            for idx, ch in enumerate("rwxrwxrwx"):
                if idx < len(m_txt) and m_txt[idx] == ch:
                    bits |= 1 << (8 - idx)
            if bits:
                mode_int = bits

        parsed.append(
            ArchiveEntryMeta(
                rel_path=rel_clean,
                size=size_val,
                compressed_size=packed_val,
                mtime=mtime_val,
                mode=mode_int,
                is_dir=is_dir,
                is_encrypted=enc,
            )
        )

    if (
        archive_size > 0
        and total_uncompressed >= limits.min_size_for_ratio_bytes
        and (total_uncompressed / archive_size) > limits.max_compression_ratio
    ):
        raise ZipBombError(
            f"Overall archive ratio {(total_uncompressed / archive_size):.1f}:1 "
            f"exceeds limit {limits.max_compression_ratio:.1f}:1."
        )

    return parsed


# ---------------------------------------------------------------------------
# Pure-Python CPIO (SVR4 newc "070701") and GNU AR ("!<arch>\n") codecs
# ---------------------------------------------------------------------------

def _cpio_pad4(n: int) -> int:
    return (4 - (n % 4)) % 4


def _read_cpio_newc(path: Path, limits: ArchiveLimits) -> list[tuple[ArchiveEntryMeta, bytes]]:
    data = path.read_bytes()
    pos = 0
    total_bytes = 0
    entries: list[tuple[ArchiveEntryMeta, bytes]] = []
    dummy_base = Path(os.path.abspath(".__cpio_check__"))

    while pos + 110 <= len(data):
        magic = data[pos : pos + 6]
        if magic not in (b"070701", b"070702"):
            raise ArchiveSecurityError("Unsupported or corrupted CPIO header (expected SVR4 newc 070701).")
        hdr = data[pos : pos + 110].decode("ascii")
        mode = int(hdr[14:22], 16)
        mtime = float(int(hdr[46:54], 16))
        filesize = int(hdr[54:62], 16)
        namesize = int(hdr[94:102], 16)
        pos += 110
        if pos + namesize > len(data):
            raise ArchiveSecurityError("Truncated CPIO filename header.")
        raw_name = data[pos : pos + namesize].rstrip(b"\x00").decode("utf-8", errors="replace")
        pos += namesize + _cpio_pad4(110 + namesize)
        if raw_name == "TRAILER!!!":
            break
        if filesize > limits.max_single_file_bytes:
            raise ZipBombError(f"CPIO entry '{sanitize_filename(raw_name)}' exceeds single-file limit.")
        total_bytes += filesize
        if total_bytes > limits.max_total_bytes:
            raise ZipBombError("CPIO total extracted bytes exceeds limit.")
        if len(entries) >= limits.max_files:
            raise ArchiveFileCountLimitError("CPIO entry count exceeds max_files.")

        if pos + filesize > len(data):
            raise ArchiveSecurityError("Truncated CPIO file payload.")
        payload = data[pos : pos + filesize]
        pos += filesize + _cpio_pad4(filesize)

        clean = raw_name.replace("\\", "/").lstrip("./")
        if not clean:
            continue
        if stat.S_ISLNK(mode) and not limits.allow_symlinks:
            raise ArchiveSymlinkError(f"Disallowed symlink in CPIO: {sanitize_filename(clean)}")
        try:
            validate_relative_subpath(dummy_base, clean, allow_symlinks=limits.allow_symlinks)
        except SecurityError as exc:
            raise ZipSlipError(str(exc)) from exc

        is_dir = stat.S_ISDIR(mode)
        entries.append(
            (
                ArchiveEntryMeta(
                    rel_path=clean,
                    size=filesize,
                    mtime=mtime,
                    mode=stat.S_IMODE(mode) or (0o755 if is_dir else 0o644),
                    is_dir=is_dir,
                ),
                payload,
            )
        )
    return entries


def _write_cpio_newc(
    target_path: Path,
    staging_root: Path,
    preserve_timestamps: bool = True,
) -> None:
    ino = 1
    out = bytearray()
    items: list[Path] = []
    for root, dirs, files in os.walk(staging_root, followlinks=False):
        root_p = Path(root)
        for d in sorted(dirs):
            items.append(root_p / d)
        for f in sorted(files):
            items.append(root_p / f)

    for item in items:
        rel = item.relative_to(staging_root).as_posix()
        st = item.stat()
        is_dir = item.is_dir()
        mode_bits = stat.S_IFDIR | (stat.S_IMODE(st.st_mode) or 0o755) if is_dir else stat.S_IFREG | (stat.S_IMODE(st.st_mode) or 0o644)
        mtime = int(st.st_mtime) if preserve_timestamps else 0
        payload = b"" if is_dir else item.read_bytes()
        name_bytes = rel.encode("utf-8") + b"\x00"
        header = (
            f"070701"
            f"{ino:08x}"
            f"{mode_bits:08x}"
            f"{0:08x}{0:08x}"
            f"{1:08x}"
            f"{mtime:08x}"
            f"{len(payload):08x}"
            f"{0:08x}{0:08x}{0:08x}{0:08x}"
            f"{len(name_bytes):08x}"
            f"{0:08x}"
        ).encode("ascii")
        out.extend(header)
        out.extend(name_bytes)
        out.extend(b"\x00" * _cpio_pad4(110 + len(name_bytes)))
        out.extend(payload)
        out.extend(b"\x00" * _cpio_pad4(len(payload)))
        ino += 1

    trailer_name = b"TRAILER!!!\x00"
    trailer_hdr = (
        f"070701{0:08x}{0:08x}{0:08x}{0:08x}{1:08x}{0:08x}{0:08x}"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{len(trailer_name):08x}{0:08x}"
    ).encode("ascii")
    out.extend(trailer_hdr)
    out.extend(trailer_name)
    out.extend(b"\x00" * _cpio_pad4(110 + len(trailer_name)))
    # Pad to 512-byte block boundary for compatibility with classic cpio tools
    rem = len(out) % 512
    if rem:
        out.extend(b"\x00" * (512 - rem))
    target_path.write_bytes(bytes(out))


def _read_ar(path: Path, limits: ArchiveLimits) -> list[tuple[ArchiveEntryMeta, bytes]]:
    data = path.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        raise ArchiveSecurityError("Invalid AR archive magic header.")
    pos = 8
    total_bytes = 0
    longnames: bytes = b""
    entries: list[tuple[ArchiveEntryMeta, bytes]] = []
    dummy_base = Path(os.path.abspath(".__ar_check__"))

    while pos + 60 <= len(data):
        hdr = data[pos : pos + 60]
        if hdr[58:60] != b"`\n":
            raise ArchiveSecurityError("Corrupted AR member header.")
        pos += 60
        raw_name = hdr[0:16].decode("utf-8", errors="replace").rstrip(" ")
        mtime_str = hdr[16:28].decode("ascii", errors="replace").strip()
        mode_str = hdr[40:48].decode("ascii", errors="replace").strip()
        size_str = hdr[48:58].decode("ascii", errors="replace").strip()
        size = int(size_str) if size_str else 0

        if pos + size > len(data):
            raise ArchiveSecurityError("Truncated AR member payload.")
        payload = data[pos : pos + size]
        pos += size + (size % 2)

        if raw_name in ("/", "/SYM64/"):
            continue
        if raw_name == "//":
            longnames = payload
            continue

        if raw_name.startswith("/") and raw_name[1:].isdigit():
            offset = int(raw_name[1:])
            end = longnames.find(b"\n", offset)
            if end == -1:
                end = len(longnames)
            name = longnames[offset:end].decode("utf-8", errors="replace").rstrip("/\r")
        elif raw_name.startswith("#1/") and raw_name[3:].isdigit():
            nlen = int(raw_name[3:])
            name = payload[:nlen].rstrip(b"\x00").decode("utf-8", errors="replace")
            payload = payload[nlen:]
            size = len(payload)
        else:
            name = raw_name.rstrip("/")

        if not name:
            continue
        if size > limits.max_single_file_bytes:
            raise ZipBombError(f"AR entry '{sanitize_filename(name)}' exceeds single-file limit.")
        total_bytes += size
        if total_bytes > limits.max_total_bytes:
            raise ZipBombError("AR total extracted size exceeds limit.")
        if len(entries) >= limits.max_files:
            raise ArchiveFileCountLimitError("AR entry count exceeds max_files.")

        clean = name.replace("\\", "/").strip("/")
        try:
            validate_relative_subpath(dummy_base, clean, allow_symlinks=limits.allow_symlinks)
        except SecurityError as exc:
            raise ZipSlipError(str(exc)) from exc

        mtime = float(int(mtime_str)) if mtime_str.isdigit() else None
        mode = int(mode_str, 8) if mode_str else 0o644
        entries.append(
            (
                ArchiveEntryMeta(rel_path=clean, size=size, mtime=mtime, mode=mode, is_dir=False),
                payload,
            )
        )
    return entries


def _write_ar(
    target_path: Path,
    files: list[tuple[str, Path]],
    preserve_timestamps: bool = True,
) -> None:
    """Write a GNU-style `ar` archive (`//` longname table if needed)."""
    out = bytearray(b"!<arch>\n")
    longname_table = bytearray()
    prepared: list[tuple[str, bytes, float, int]] = []

    for entry_name, file_path in files:
        st = file_path.stat()
        payload = file_path.read_bytes()
        mtime = st.st_mtime if preserve_timestamps else 0.0
        mode = stat.S_IMODE(st.st_mode) or 0o644
        encoded = entry_name.encode("utf-8")
        if len(encoded) <= 15 and "/" not in entry_name:
            hdr_name = f"{entry_name}/".ljust(16)
        else:
            offset = len(longname_table)
            longname_table.extend(encoded + b"/\n")
            hdr_name = f"/{offset}".ljust(16)
        prepared.append((hdr_name, payload, mtime, mode))

    if longname_table:
        ln_bytes = bytes(longname_table)
        hdr = (
            f"{'//'.ljust(16)}"
            f"{'0'.ljust(12)}"
            f"{'0'.ljust(6)}"
            f"{'0'.ljust(6)}"
            f"{'0'.ljust(8)}"
            f"{str(len(ln_bytes)).ljust(10)}"
            f"`\n"
        ).encode("ascii")
        out.extend(hdr)
        out.extend(ln_bytes)
        if len(ln_bytes) % 2:
            out.extend(b"\n")

    for hdr_name, payload, mtime, mode in prepared:
        hdr_bytes = hdr_name.encode("utf-8")[:16].ljust(16, b" ")
        meta = (
            f"{str(int(mtime)).ljust(12)[:12]}"
            f"{'0'.ljust(6)}"
            f"{'0'.ljust(6)}"
            f"{oct(mode)[2:].ljust(8)[:8]}"
            f"{str(len(payload)).ljust(10)[:10]}"
            f"`\n"
        ).encode("ascii")
        out.extend(hdr_bytes)
        out.extend(meta)
        out.extend(payload)
        if len(payload) % 2:
            out.extend(b"\n")

    target_path.write_bytes(bytes(out))


# ---------------------------------------------------------------------------
# Zstandard & LZMA safe streaming helpers
# ---------------------------------------------------------------------------

def _safe_stream_decompress(
    src_path: Path,
    dest_file: Path,
    fmt: str,
    limits: ArchiveLimits,
) -> Path:
    """Stream-decompress a single-stream file (.zst/.lzma/.gz/.bz2/.xz) with live bomb checks."""
    archive_size = src_path.stat().st_size
    if fmt == "zst":
        opener = lambda p: zstd.open(p, "rb")
    elif fmt == "lzma":
        opener = lambda p: lzma.open(p, "rb")
    elif fmt == "gz":
        opener = lambda p: gzip.open(p, "rb")
    elif fmt == "bz2":
        opener = lambda p: bz2.open(p, "rb")
    elif fmt == "xz":
        opener = lambda p: lzma.open(p, "rb")
    else:
        raise ArchiveSecurityError(f"Unsupported single-stream format: {fmt}")

    dest_file.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        with opener(src_path) as src, open(dest_file, "wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > limits.max_single_file_bytes or written > limits.max_total_bytes:
                    raise ZipBombError(
                        f"Decompressed {fmt} stream exceeds configured size limit."
                    )
                if (
                    written >= limits.min_size_for_ratio_bytes
                    and archive_size > 0
                    and (written / archive_size) > limits.max_compression_ratio
                ):
                    raise ZipBombError(
                        f"{fmt} stream compression ratio exceeds {limits.max_compression_ratio:.1f}:1."
                    )
                dst.write(chunk)
    except Exception:
        if dest_file.exists():
            try:
                dest_file.unlink()
            except OSError:
                pass
        raise
    return dest_file


def _looks_like_tar(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(512)
        return len(head) >= 262 and head[257:262] == b"ustar"
    except OSError:
        return False


def _extract_tar_stream_safe(
    tar_path: Path,
    dest_dir: Path,
    limits: ArchiveLimits,
) -> dict[str, ArchiveEntryMeta]:
    """Safely extract a raw TAR file (or compressed TAR) and return per-entry metadata."""
    report = inspect_archive(tar_path, limits=limits, inspect_nested=False, raise_on_violation=True)
    check_disk_space(dest_dir, report.total_uncompressed_bytes, safety_margin_bytes=limits.disk_safety_margin_bytes)
    safe_extract_archive(tar_path, dest_dir, limits=limits, extract_nested=False)

    meta_map: dict[str, ArchiveEntryMeta] = {}
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf:
            clean = member.name.rstrip("/\\").lstrip("./")
            if not clean or member.isdir() or member.issym() or member.islnk():
                continue
            full = dest_dir / Path(*[p for p in clean.replace("\\", "/").split("/") if p])
            if full.is_file():
                if member.mtime:
                    try:
                        os.utime(full, (member.mtime, member.mtime))
                    except OSError:
                        pass
                meta_map[clean.replace("\\", "/")] = ArchiveEntryMeta(
                    rel_path=clean.replace("\\", "/"),
                    size=member.size,
                    mtime=float(member.mtime) if member.mtime else None,
                    mode=stat.S_IMODE(member.mode) or 0o644,
                    is_dir=False,
                )
    return meta_map


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------

def inspect_archive_details(
    source_path: str | Path,
    *,
    limits: ArchiveLimits | None = None,
    ext_override: str | None = None,
    sevenzip_path: Path | None = None,
    password: str | None = None,
) -> ArchiveInspectionInfo:
    """Safely inspect an archive or compressed package without executing or escaping."""
    cfg = limits or ArchiveLimits()
    validated = validate_input_file(source_path, allow_symlinks=False)
    ext = _normalize_ext(validated, ext_override)
    file_size = validated.stat().st_size
    warnings: list[str] = []

    if ext in _ZIP_FAMILY:
        report = inspect_archive(validated, limits=cfg, inspect_nested=False, raise_on_violation=True)
        entries: list[ArchiveEntryMeta] = []
        is_enc = False
        has_sig = False
        with zipfile.ZipFile(validated, "r") as zf:
            for info in zf.infolist():
                rel = info.filename.replace("\\", "/").strip("/")
                if not rel:
                    continue
                enc = bool(info.flag_bits & 0x1)
                if enc:
                    is_enc = True
                if rel.upper().startswith("META-INF/") and rel.upper().endswith((".SF", ".RSA", ".DSA", ".EC")):
                    has_sig = True
                unix_mode = (info.external_attr >> 16) & 0o777
                try:
                    mtime = dt.datetime(*info.date_time).timestamp()
                except Exception:
                    mtime = None
                entries.append(
                    ArchiveEntryMeta(
                        rel_path=rel,
                        size=info.file_size,
                        compressed_size=info.compress_size,
                        mtime=mtime,
                        mode=unix_mode or (0o755 if info.is_dir() else 0o644),
                        is_dir=info.is_dir(),
                        is_encrypted=enc,
                    )
                )
        if has_sig:
            warnings.append("Package contains META-INF digital signatures; repackaging invalidates signatures.")
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=len(entries),
            file_count=sum(1 for e in entries if not e.is_dir),
            dir_count=sum(1 for e in entries if e.is_dir),
            total_uncompressed_bytes=report.total_uncompressed_bytes,
            total_compressed_bytes=file_size,
            is_encrypted=is_enc,
            has_signatures=has_sig,
            entries=entries,
            warnings=warnings,
            engine="python-stdlib",
        )

    if ext in {"tar", "tgz", "tbz2", "txz"}:
        report = inspect_archive(validated, limits=cfg, inspect_nested=False, raise_on_violation=True)
        entries = []
        with tarfile.open(validated, "r:*") as tf:
            for m in tf:
                rel = m.name.replace("\\", "/").strip("/")
                if not rel or rel == ".":
                    continue
                entries.append(
                    ArchiveEntryMeta(
                        rel_path=rel,
                        size=m.size,
                        mtime=float(m.mtime) if m.mtime else None,
                        mode=stat.S_IMODE(m.mode) or (0o755 if m.isdir() else 0o644),
                        is_dir=m.isdir(),
                    )
                )
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=len(entries),
            file_count=sum(1 for e in entries if not e.is_dir),
            dir_count=sum(1 for e in entries if e.is_dir),
            total_uncompressed_bytes=report.total_uncompressed_bytes,
            total_compressed_bytes=file_size,
            entries=entries,
            warnings=warnings,
            engine="python-stdlib",
        )

    if ext == "tzst":
        # Inspect via streaming zstd decompression to BytesIO/temp not exceeding limits
        total = 0
        buf = io.BytesIO()
        with zstd.open(validated, "rb") as src:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cfg.max_total_bytes:
                    raise ZipBombError("Decompressed TZST exceeds max_total_bytes.")
                if total >= cfg.min_size_for_ratio_bytes and file_size > 0 and (total / file_size) > cfg.max_compression_ratio:
                    raise ZipBombError("TZST compression ratio exceeds limit.")
                buf.write(chunk)
        buf.seek(0)
        entries = []
        dummy_base = Path(os.path.abspath(".__tzst_check__"))
        with tarfile.open(fileobj=buf, mode="r:") as tf:
            for m in tf:
                if m.issym() or m.islnk() or m.isdev():
                    if not cfg.allow_symlinks:
                        raise ArchiveSymlinkError(f"Disallowed link/device in TZST: {sanitize_filename(m.name)}")
                rel = m.name.replace("\\", "/").strip("/")
                if not rel or rel == ".":
                    continue
                try:
                    validate_relative_subpath(dummy_base, rel, allow_symlinks=cfg.allow_symlinks)
                except SecurityError as exc:
                    raise ZipSlipError(str(exc)) from exc
                entries.append(
                    ArchiveEntryMeta(
                        rel_path=rel,
                        size=m.size,
                        mtime=float(m.mtime) if m.mtime else None,
                        mode=stat.S_IMODE(m.mode) or (0o755 if m.isdir() else 0o644),
                        is_dir=m.isdir(),
                    )
                )
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=len(entries),
            file_count=sum(1 for e in entries if not e.is_dir),
            dir_count=sum(1 for e in entries if e.is_dir),
            total_uncompressed_bytes=total,
            total_compressed_bytes=file_size,
            entries=entries,
            warnings=warnings,
            engine="backports.zstd+tarfile",
        )

    if ext in {"gz", "bz2", "xz"}:
        report = inspect_archive(validated, limits=cfg, inspect_nested=False, raise_on_violation=True)
        entry_name = sanitize_filename(validated.stem or f"{validated.name}.out")
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=1,
            file_count=1,
            dir_count=0,
            total_uncompressed_bytes=report.total_uncompressed_bytes,
            total_compressed_bytes=file_size,
            entries=[ArchiveEntryMeta(rel_path=entry_name, size=report.total_uncompressed_bytes, compressed_size=file_size)],
            warnings=warnings,
            engine="python-stdlib",
        )

    if ext in {"zst", "lzma"}:
        opener = (lambda p: zstd.open(p, "rb")) if ext == "zst" else (lambda p: lzma.open(p, "rb"))
        total = 0
        with opener(validated) as src:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cfg.max_single_file_bytes or total > cfg.max_total_bytes:
                    raise ZipBombError(f"Decompressed {ext} exceeds size limit.")
                if total >= cfg.min_size_for_ratio_bytes and file_size > 0 and (total / file_size) > cfg.max_compression_ratio:
                    raise ZipBombError(f"{ext} compression ratio exceeds limit.")
        entry_name = sanitize_filename(validated.stem or f"{validated.name}.out")
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=1,
            file_count=1,
            dir_count=0,
            total_uncompressed_bytes=total,
            total_compressed_bytes=file_size,
            entries=[ArchiveEntryMeta(rel_path=entry_name, size=total, compressed_size=file_size)],
            warnings=warnings,
            engine="backports.zstd" if ext == "zst" else "python-stdlib",
        )

    if ext == "cpio":
        parsed = _read_cpio_newc(validated, cfg)
        entries = [meta for meta, _ in parsed]
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=len(entries),
            file_count=sum(1 for e in entries if not e.is_dir),
            dir_count=sum(1 for e in entries if e.is_dir),
            total_uncompressed_bytes=sum(e.size for e in entries if not e.is_dir),
            total_compressed_bytes=file_size,
            entries=entries,
            warnings=warnings,
            engine="python-stdlib",
        )

    if ext == "ar":
        parsed = _read_ar(validated, cfg)
        entries = [meta for meta, _ in parsed]
        return ArchiveInspectionInfo(
            format_ext=ext,
            entry_count=len(entries),
            file_count=len(entries),
            dir_count=0,
            total_uncompressed_bytes=sum(e.size for e in entries),
            total_compressed_bytes=file_size,
            entries=entries,
            warnings=warnings,
            engine="python-stdlib",
        )

    # 7z-managed formats: 7z, wim, rar, iso, cab, deb
    sevenzip = find_7z_executable(sevenzip_path)
    if sevenzip is not None:
        args = [str(sevenzip), "l", "-slt", "-y"]
        if password:
            args.append(f"-p{password}")
        else:
            args.append("-p")
        args.append(str(validated))
        res = run_safe(args, timeout_seconds=60.0, check=False)
        if res.returncode == 0:
            raw_entries, is_enc = _parse_7z_slt_output(res.stdout_text)
            entries = _validate_7z_entries_safe(raw_entries, file_size, cfg)
            if ext == "rar":
                warnings.append("RAR is a proprietary format: read/extract supported via 7z, writing RAR is unsupported.")
            elif ext in _SEVENZIP_READ_ONLY_FAMILY:
                warnings.append(f".{ext.upper()} is read/extract-only via 7z; repackaging outputs to a writable archive format.")
            return ArchiveInspectionInfo(
                format_ext=ext,
                entry_count=len(entries),
                file_count=sum(1 for e in entries if not e.is_dir),
                dir_count=sum(1 for e in entries if e.is_dir),
                total_uncompressed_bytes=sum(e.size for e in entries if not e.is_dir),
                total_compressed_bytes=file_size,
                is_encrypted=is_enc or any(e.is_encrypted for e in entries),
                entries=entries,
                warnings=warnings,
                engine="7z",
            )
        if "Wrong password" in res.stderr_text or "Encrypted" in res.stderr_text:
            return ArchiveInspectionInfo(
                format_ext=ext,
                entry_count=0,
                file_count=0,
                dir_count=0,
                total_uncompressed_bytes=0,
                total_compressed_bytes=file_size,
                is_encrypted=True,
                warnings=["Archive is encrypted and requires a password."],
                engine="7z",
            )
        raise ArchiveSecurityError(f"7z failed inspecting archive: {res.stderr_text.strip()[:240]}")

    if ext == "7z" and py7zr is not None:
        with py7zr.SevenZipFile(validated, mode="r", password=password) as szf:
            infos = szf.list()
            if len(infos) > cfg.max_files:
                raise ArchiveFileCountLimitError("7z entry count exceeds max_files.")
            dummy_base = Path(os.path.abspath(".__py7zr_check__"))
            entries = []
            total_uncomp = 0
            for info in infos:
                clean = info.filename.replace("\\", "/").strip("/")
                if not clean:
                    continue
                if getattr(info, "is_symlink", False) and not cfg.allow_symlinks:
                    raise ArchiveSymlinkError(f"Disallowed symlink in 7z: {sanitize_filename(clean)}")
                try:
                    validate_relative_subpath(dummy_base, clean, allow_symlinks=cfg.allow_symlinks)
                except SecurityError as exc:
                    raise ZipSlipError(str(exc)) from exc
                if not info.is_directory:
                    if info.uncompressed > cfg.max_single_file_bytes:
                        raise ZipBombError("7z entry exceeds single-file limit.")
                    total_uncomp += info.uncompressed
                    if total_uncomp > cfg.max_total_bytes:
                        raise ZipBombError("7z total uncompressed bytes exceeds limit.")
                entries.append(
                    ArchiveEntryMeta(
                        rel_path=clean,
                        size=info.uncompressed,
                        compressed_size=info.compressed,
                        is_dir=info.is_directory,
                    )
                )
            return ArchiveInspectionInfo(
                format_ext="7z",
                entry_count=len(entries),
                file_count=sum(1 for e in entries if not e.is_dir),
                dir_count=sum(1 for e in entries if e.is_dir),
                total_uncompressed_bytes=total_uncomp,
                total_compressed_bytes=file_size,
                entries=entries,
                warnings=warnings,
                engine="py7zr",
            )

    raise ArchiveSecurityError(f"No engine available to inspect .{ext} archive (install 7-Zip).")


# ---------------------------------------------------------------------------
# Extraction & Repackaging Helpers
# ---------------------------------------------------------------------------

def _extract_to_staging(
    source_path: Path,
    source_ext: str,
    staging_dir: Path,
    *,
    limits: ArchiveLimits,
    sevenzip_path: Path | None = None,
    password: str | None = None,
    warnings: list[str],
) -> tuple[dict[str, ArchiveEntryMeta], str]:
    """Safely extract `source_path` into `staging_dir` and compute entry hashes."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    meta_map: dict[str, ArchiveEntryMeta] = {}

    if source_ext in _ZIP_FAMILY:
        report = inspect_archive(source_path, limits=limits, inspect_nested=False, raise_on_violation=True)
        check_disk_space(staging_dir, report.total_uncompressed_bytes, safety_margin_bytes=limits.disk_safety_margin_bytes)
        if password:
            # zipfile handles traditional ZipCrypto passwords; verify safely entry-by-entry
            with zipfile.ZipFile(source_path, "r") as zf:
                for info in zf.infolist():
                    clean = info.filename.rstrip("/\\")
                    if not clean:
                        continue
                    target = validate_relative_subpath(staging_dir, clean, allow_symlinks=limits.allow_symlinks)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r", pwd=password.encode("utf-8")) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        else:
            safe_extract_archive(source_path, staging_dir, limits=limits, extract_nested=False)

        with zipfile.ZipFile(source_path, "r") as zf:
            for info in zf.infolist():
                rel = info.filename.replace("\\", "/").strip("/")
                if not rel or info.is_dir():
                    continue
                if rel.upper().startswith("META-INF/") and rel.upper().endswith((".SF", ".RSA", ".DSA", ".EC")):
                    if "META-INF signatures" not in " ".join(warnings):
                        warnings.append("Source package had META-INF signatures; repackaging produces an unsigned archive.")
                full = staging_dir / Path(*rel.split("/"))
                if full.is_file():
                    try:
                        mtime = dt.datetime(*info.date_time).timestamp()
                        os.utime(full, (mtime, mtime))
                    except Exception:
                        mtime = None
                    mode = ((info.external_attr >> 16) & 0o777) or 0o644
                    meta_map[rel] = ArchiveEntryMeta(
                        rel_path=rel,
                        size=full.stat().st_size,
                        compressed_size=info.compress_size,
                        mtime=mtime,
                        mode=mode,
                        sha256=_sha256_file(full),
                    )
        return meta_map, "python-stdlib"

    if source_ext in {"tar", "tgz", "tbz2", "txz"}:
        meta_map = _extract_tar_stream_safe(source_path, staging_dir, limits)
        for rel, meta in meta_map.items():
            full = staging_dir / Path(*rel.split("/"))
            if full.is_file():
                meta.sha256 = _sha256_file(full)
        return meta_map, "python-stdlib"

    if source_ext == "tzst":
        raw_tar = staging_dir.parent / f"_{source_path.stem}.tar"
        _safe_stream_decompress(source_path, raw_tar, "zst", limits)
        try:
            meta_map = _extract_tar_stream_safe(raw_tar, staging_dir, limits)
            for rel, meta in meta_map.items():
                full = staging_dir / Path(*rel.split("/"))
                if full.is_file():
                    meta.sha256 = _sha256_file(full)
        finally:
            if raw_tar.exists():
                raw_tar.unlink()
        return meta_map, "backports.zstd+tarfile"

    if source_ext in _STREAM_FAMILY:
        raw_out = staging_dir.parent / f"_stream_{sanitize_filename(source_path.stem or 'payload')}"
        _safe_stream_decompress(source_path, raw_out, source_ext, limits)
        try:
            if _looks_like_tar(raw_out):
                meta_map = _extract_tar_stream_safe(raw_out, staging_dir, limits)
                for rel, meta in meta_map.items():
                    full = staging_dir / Path(*rel.split("/"))
                    if full.is_file():
                        meta.sha256 = _sha256_file(full)
            else:
                entry_name = sanitize_filename(source_path.stem or "decompressed_file")
                dest_file = validate_relative_subpath(staging_dir, entry_name, allow_symlinks=limits.allow_symlinks)
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(raw_out), str(dest_file))
                meta_map[entry_name] = ArchiveEntryMeta(
                    rel_path=entry_name,
                    size=dest_file.stat().st_size,
                    mtime=source_path.stat().st_mtime,
                    mode=0o644,
                    sha256=_sha256_file(dest_file),
                )
        finally:
            if raw_out.exists():
                raw_out.unlink()
        return meta_map, "backports.zstd" if source_ext == "zst" else "python-stdlib"

    if source_ext == "cpio":
        parsed = _read_cpio_newc(source_path, limits)
        check_disk_space(staging_dir, sum(m.size for m, _ in parsed if not m.is_dir), safety_margin_bytes=limits.disk_safety_margin_bytes)
        for meta, payload in parsed:
            dest = validate_relative_subpath(staging_dir, meta.rel_path, allow_symlinks=limits.allow_symlinks)
            if meta.is_dir:
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            if meta.mtime is not None:
                try:
                    os.utime(dest, (meta.mtime, meta.mtime))
                except OSError:
                    pass
            meta.sha256 = _sha256_file(dest)
            meta_map[meta.rel_path] = meta
        return meta_map, "python-stdlib"

    if source_ext == "ar":
        parsed = _read_ar(source_path, limits)
        check_disk_space(staging_dir, sum(m.size for m, _ in parsed), safety_margin_bytes=limits.disk_safety_margin_bytes)
        for meta, payload in parsed:
            dest = validate_relative_subpath(staging_dir, meta.rel_path, allow_symlinks=limits.allow_symlinks)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            if meta.mtime is not None:
                try:
                    os.utime(dest, (meta.mtime, meta.mtime))
                except OSError:
                    pass
            meta.sha256 = _sha256_file(dest)
            meta_map[meta.rel_path] = meta
        return meta_map, "python-stdlib"

    # 7z-managed formats: 7z, wim, rar, iso, cab, deb
    inspect_info = inspect_archive_details(
        source_path, limits=limits, ext_override=source_ext, sevenzip_path=sevenzip_path, password=password
    )
    check_disk_space(staging_dir, inspect_info.total_uncompressed_bytes, safety_margin_bytes=limits.disk_safety_margin_bytes)
    warnings.extend(inspect_info.warnings)

    sevenzip = find_7z_executable(sevenzip_path)
    if sevenzip is not None:
        args = [str(sevenzip), "x", "-y", f"-o{staging_dir}"]
        if password:
            args.append(f"-p{password}")
        else:
            args.append("-p")
        args.append(str(source_path))
        res = run_safe(args, timeout_seconds=300.0, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"7z extraction failed (code {res.returncode}): {res.stderr_text.strip()[:300]}")

        entry_lookup = {e.rel_path: e for e in inspect_info.entries}
        for root, _, files in os.walk(staging_dir, followlinks=False):
            for fname in files:
                full = Path(root) / fname
                rel = full.relative_to(staging_dir).as_posix()
                validate_relative_subpath(staging_dir, rel, allow_symlinks=False)
                meta = entry_lookup.get(rel, ArchiveEntryMeta(rel_path=rel, size=full.stat().st_size))
                meta.size = full.stat().st_size
                meta.sha256 = _sha256_file(full)
                meta_map[rel] = meta
        return meta_map, "7z"

    if source_ext == "7z" and py7zr is not None:
        with py7zr.SevenZipFile(source_path, mode="r", password=password) as szf:
            szf.extractall(path=staging_dir)
        for root, _, files in os.walk(staging_dir, followlinks=False):
            for fname in files:
                full = Path(root) / fname
                rel = full.relative_to(staging_dir).as_posix()
                validate_relative_subpath(staging_dir, rel, allow_symlinks=False)
                meta_map[rel] = ArchiveEntryMeta(
                    rel_path=rel,
                    size=full.stat().st_size,
                    mtime=full.stat().st_mtime,
                    sha256=_sha256_file(full),
                )
        return meta_map, "py7zr"

    raise RuntimeError(f"Cannot extract .{source_ext}: 7-Zip executable not found.")


def _package_from_staging(
    staging_dir: Path,
    target_path: Path,
    target_ext: str,
    meta_map: dict[str, ArchiveEntryMeta],
    *,
    store_only: bool = False,
    compression_level: int | None = None,
    preserve_timestamps: bool = True,
    sevenzip_path: Path | None = None,
    warnings: list[str],
) -> tuple[str, bool, dict[str, str]]:
    """Package `staging_dir` into `target_path`.

    Returns `(engine_used, tar_wrapped, expected_hashes_for_target)`.
    """
    tar_wrapped = False
    expected_hashes = {
        rel: meta.sha256
        for rel, meta in meta_map.items()
        if meta.sha256 is not None
    }

    all_files: list[tuple[str, Path]] = []
    all_dirs: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(staging_dir, followlinks=False):
        rp = Path(root)
        for d in sorted(dirs):
            dp = rp / d
            all_dirs.append((dp.relative_to(staging_dir).as_posix(), dp))
        for f in sorted(files):
            fp = rp / f
            rel = fp.relative_to(staging_dir).as_posix()
            all_files.append((rel, fp))
            if rel not in expected_hashes:
                expected_hashes[rel] = _sha256_file(fp)

    if target_ext in _ZIP_FAMILY:
        comp = zipfile.ZIP_STORED if (store_only or compression_level == 0) else zipfile.ZIP_DEFLATED
        compresslevel = None if comp == zipfile.ZIP_STORED else (compression_level if compression_level is not None else 6)
        kwargs: dict[str, Any] = {"compression": comp}
        if compresslevel is not None:
            kwargs["compresslevel"] = max(1, min(9, compresslevel))

        with zipfile.ZipFile(target_path, "w", **kwargs) as zf:
            for rel, dp in all_dirs:
                meta = meta_map.get(rel)
                zi = zipfile.ZipInfo(rel.rstrip("/") + "/")
                if preserve_timestamps:
                    ts = meta.mtime if (meta and meta.mtime) else dp.stat().st_mtime
                    zi.date_time = dt.datetime.fromtimestamp(ts).timetuple()[:6]
                mode = meta.mode if meta else 0o755
                zi.external_attr = ((stat.S_IFDIR | mode) << 16) | 0x10
                zf.writestr(zi, b"")
            for rel, fp in all_files:
                meta = meta_map.get(rel)
                zi = zipfile.ZipInfo(rel)
                if preserve_timestamps:
                    ts = meta.mtime if (meta and meta.mtime) else fp.stat().st_mtime
                    # ZIP DOS timestamps start at 1980-01-01
                    dt_obj = dt.datetime.fromtimestamp(max(ts, 315532800.0))
                    zi.date_time = dt_obj.timetuple()[:6]
                mode = meta.mode if meta else (stat.S_IMODE(fp.stat().st_mode) or 0o644)
                zi.external_attr = (stat.S_IFREG | mode) << 16
                zf.writestr(zi, fp.read_bytes(), compress_type=comp, compresslevel=kwargs.get("compresslevel"))

        if target_ext in {"apk", "jar", "war", "ear"}:
            warnings.append(f"Created unsigned .{target_ext.upper()} package (ZIP container); sign separately if required for deployment.")
        return "python-stdlib", False, expected_hashes

    if target_ext in {"tar", "tgz", "tbz2", "txz"}:
        mode_map = {"tar": "w", "tgz": "w:gz", "tbz2": "w:bz2", "txz": "w:xz"}
        tar_mode = mode_map[target_ext]
        with tarfile.open(target_path, tar_mode) as tf:
            for rel, dp in all_dirs:
                ti = tf.gettarinfo(str(dp), arcname=rel)
                meta = meta_map.get(rel)
                if meta:
                    ti.mode = meta.mode
                    if preserve_timestamps and meta.mtime:
                        ti.mtime = int(meta.mtime)
                if not preserve_timestamps:
                    ti.mtime = 0
                tf.addfile(ti)
            for rel, fp in all_files:
                ti = tf.gettarinfo(str(fp), arcname=rel)
                meta = meta_map.get(rel)
                if meta:
                    ti.mode = meta.mode
                    if preserve_timestamps and meta.mtime:
                        ti.mtime = int(meta.mtime)
                if not preserve_timestamps:
                    ti.mtime = 0
                with open(fp, "rb") as fh:
                    tf.addfile(ti, fh)
        return "python-stdlib", False, expected_hashes

    if target_ext == "tzst":
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:") as tf:
            for rel, dp in all_dirs:
                ti = tf.gettarinfo(str(dp), arcname=rel)
                meta = meta_map.get(rel)
                if meta:
                    ti.mode = meta.mode
                    if preserve_timestamps and meta.mtime:
                        ti.mtime = int(meta.mtime)
                if not preserve_timestamps:
                    ti.mtime = 0
                tf.addfile(ti)
            for rel, fp in all_files:
                ti = tf.gettarinfo(str(fp), arcname=rel)
                meta = meta_map.get(rel)
                if meta:
                    ti.mode = meta.mode
                    if preserve_timestamps and meta.mtime:
                        ti.mtime = int(meta.mtime)
                if not preserve_timestamps:
                    ti.mtime = 0
                with open(fp, "rb") as fh:
                    tf.addfile(ti, fh)
        level = 0 if store_only else (compression_level if compression_level is not None else 3)
        with zstd.open(target_path, "wb", level=level) as zf:
            zf.write(buf.getvalue())
        return "backports.zstd+tarfile", False, expected_hashes

    if target_ext in _STREAM_FAMILY:
        if len(all_files) == 1 and not all_dirs:
            _, single_fp = all_files[0]
            payload = single_fp.read_bytes()
        else:
            tar_wrapped = True
            warnings.append(
                f".{target_ext.upper()} is a single-stream format; wrapped {len(all_files)} files in a TAR stream inside .{target_ext}."
            )
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:") as tf:
                for rel, dp in all_dirs:
                    ti = tf.gettarinfo(str(dp), arcname=rel)
                    tf.addfile(ti)
                for rel, fp in all_files:
                    ti = tf.gettarinfo(str(fp), arcname=rel)
                    with open(fp, "rb") as fh:
                        tf.addfile(ti, fh)
            payload = buf.getvalue()

        if target_ext == "gz":
            level = 0 if store_only else (compression_level if compression_level is not None else 6)
            with gzip.open(target_path, "wb", compresslevel=max(0, min(9, level))) as f:
                f.write(payload)
            return "python-stdlib", tar_wrapped, expected_hashes
        if target_ext == "bz2":
            level = 1 if store_only else (compression_level if compression_level is not None else 9)
            with bz2.open(target_path, "wb", compresslevel=max(1, min(9, level))) as f:
                f.write(payload)
            return "python-stdlib", tar_wrapped, expected_hashes
        if target_ext == "xz":
            preset = 0 if store_only else (compression_level if compression_level is not None else 6)
            with lzma.open(target_path, "wb", format=lzma.FORMAT_XZ, preset=max(0, min(9, preset))) as f:
                f.write(payload)
            return "python-stdlib", tar_wrapped, expected_hashes
        if target_ext == "lzma":
            preset = 0 if store_only else (compression_level if compression_level is not None else 6)
            with lzma.open(target_path, "wb", format=lzma.FORMAT_ALONE, preset=max(0, min(9, preset))) as f:
                f.write(payload)
            return "python-stdlib", tar_wrapped, expected_hashes
        if target_ext == "zst":
            level = 0 if store_only else (compression_level if compression_level is not None else 3)
            with zstd.open(target_path, "wb", level=level) as f:
                f.write(payload)
            return "backports.zstd", tar_wrapped, expected_hashes

    if target_ext == "cpio":
        _write_cpio_newc(target_path, staging_dir, preserve_timestamps=preserve_timestamps)
        return "python-stdlib", False, expected_hashes

    if target_ext == "ar":
        flat_files: list[tuple[str, Path]] = []
        seen_names: set[str] = set()
        flat_hashes: dict[str, str] = {}
        had_subdirs = any("/" in rel for rel, _ in all_files)
        if had_subdirs:
            warnings.append("AR format does not support directories; entry paths were flattened.")
        for rel, fp in all_files:
            base = Path(rel).name
            candidate = base
            idx = 1
            while candidate in seen_names:
                candidate = f"{Path(base).stem}_{idx}{Path(base).suffix}"
                idx += 1
            seen_names.add(candidate)
            flat_files.append((candidate, fp))
            flat_hashes[candidate] = expected_hashes[rel]
        _write_ar(target_path, flat_files, preserve_timestamps=preserve_timestamps)
        return "python-stdlib", False, flat_hashes

    if target_ext in {"7z", "wim"}:
        sevenzip = find_7z_executable(sevenzip_path)
        if sevenzip is not None:
            args = [str(sevenzip), "a", "-y", f"-t{target_ext}"]
            if target_ext == "7z":
                mx = 0 if store_only else (compression_level if compression_level is not None else 5)
                args.append(f"-mx={max(0, min(9, mx))}")
            args.extend([str(target_path), "."])
            res = run_safe(args, cwd=staging_dir, timeout_seconds=300.0, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"7z packaging failed (code {res.returncode}): {res.stderr_text.strip()[:300]}")
            return "7z", False, expected_hashes

        if target_ext == "7z" and py7zr is not None:
            filters = [{"id": py7zr.FILTER_COPY}] if store_only else None
            with py7zr.SevenZipFile(target_path, mode="w", filters=filters) as szf:
                for rel, fp in all_files:
                    szf.write(fp, arcname=rel)
            return "py7zr", False, expected_hashes

        raise RuntimeError(f"Cannot write .{target_ext}: 7-Zip executable not found.")

    raise ValueError(f"Unsupported write target archive format: .{target_ext}")


def convert_archive(
    source_path: str | Path,
    target_path: str | Path,
    *,
    work_dir: str | Path,
    source_ext_override: str | None = None,
    target_ext_override: str | None = None,
    limits: ArchiveLimits | None = None,
    store_only: bool = False,
    compression_level: int | None = None,
    verify_entry_hashes: bool = True,
    preserve_timestamps: bool = True,
    password: str | None = None,
    sevenzip_path: Path | None = None,
    progress_cb: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> ArchiveConversionSummary:
    """Safely convert an archive/package into another archive format and verify every entry hash."""
    cfg = limits or ArchiveLimits()
    src = validate_input_file(source_path, allow_symlinks=False)
    dst = validate_output_path(target_path, allow_symlinks=False)
    src_ext = _normalize_ext(src, source_ext_override)
    dst_ext = _normalize_ext(dst, target_ext_override)

    if dst_ext in READ_ONLY_ARCHIVE_EXTS:
        raise ValueError(
            f"Target format '.{dst_ext}' is read/extract-only (proprietary or unsupported writer)."
        )
    if dst_ext not in READ_WRITE_ARCHIVE_EXTS:
        raise ValueError(f"Unsupported target archive format: .{dst_ext}")

    work_root = Path(os.path.abspath(os.fspath(work_dir)))
    work_root.mkdir(parents=True, exist_ok=True)
    staging_dir = work_root / "staging"
    verify_dir = work_root / "verify"
    temp_out = work_root / f"out_{sanitize_filename(dst.stem)}.{dst_ext}"

    warnings: list[str] = []

    if progress_cb:
        progress_cb(0.1, f"Inspecting and safely extracting .{src_ext}")
    _check_cancelled(cancel_event)

    meta_map, extract_engine = _extract_to_staging(
        src,
        src_ext,
        staging_dir,
        limits=cfg,
        sevenzip_path=sevenzip_path,
        password=password,
        warnings=warnings,
    )

    _check_cancelled(cancel_event)
    if progress_cb:
        progress_cb(0.5, f"Repackaging {len(meta_map)} entries into .{dst_ext}")

    pack_engine, tar_wrapped, expected_hashes = _package_from_staging(
        staging_dir,
        temp_out,
        dst_ext,
        meta_map,
        store_only=store_only,
        compression_level=compression_level,
        preserve_timestamps=preserve_timestamps,
        sevenzip_path=sevenzip_path,
        warnings=warnings,
    )

    _check_cancelled(cancel_event)
    verified_count = 0
    if verify_entry_hashes:
        if progress_cb:
            progress_cb(0.8, "Verifying SHA-256 hash of every packaged entry")
        verify_warnings: list[str] = []
        verified_meta, _ = _extract_to_staging(
            temp_out,
            dst_ext,
            verify_dir,
            limits=cfg,
            sevenzip_path=sevenzip_path,
            warnings=verify_warnings,
        )
        # Single-stream non-tar-wrapped 1-file archive names its extracted file after target stem
        if dst_ext in _STREAM_FAMILY and not tar_wrapped and len(expected_hashes) == 1:
            expected_hash = next(iter(expected_hashes.values()))
            if len(verified_meta) != 1:
                raise RuntimeError(
                    f"Archive verification failed: expected 1 entry in .{dst_ext}, found {len(verified_meta)}"
                )
            actual_hash = next(iter(verified_meta.values())).sha256
            if actual_hash != expected_hash:
                raise RuntimeError(
                    f"Entry hash mismatch after repackaging into .{dst_ext}: {actual_hash} != {expected_hash}"
                )
            verified_count = 1
        else:
            if set(verified_meta.keys()) != set(expected_hashes.keys()):
                missing = sorted(set(expected_hashes.keys()) - set(verified_meta.keys()))
                extra = sorted(set(verified_meta.keys()) - set(expected_hashes.keys()))
                raise RuntimeError(
                    f"Archive entry mismatch after repackaging into .{dst_ext}: missing={missing[:5]}, extra={extra[:5]}"
                )
            for rel, exp_hash in expected_hashes.items():
                actual_hash = verified_meta[rel].sha256
                if actual_hash != exp_hash:
                    raise RuntimeError(
                        f"SHA-256 mismatch for archive entry '{rel}': expected {exp_hash}, got {actual_hash}"
                    )
                verified_count += 1

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_out), str(dst))

    if progress_cb:
        progress_cb(1.0, "Archive conversion complete")

    engine_used = pack_engine if pack_engine == extract_engine else f"{extract_engine} -> {pack_engine}"
    return ArchiveConversionSummary(
        source_ext=src_ext,
        target_ext=dst_ext,
        entry_count=len(expected_hashes),
        verified_entries=verified_count,
        entry_hashes=expected_hashes,
        warnings=warnings,
        engine_used=engine_used,
        store_only=store_only,
        tar_wrapped=tar_wrapped,
    )
