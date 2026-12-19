"""Input path, filename, size, disk-space, symlink/junction, and log-privacy validation.

All checks are local-only with zero telemetry and zero network calls.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path


class SecurityError(Exception):
    """Base exception for all security and privacy validation failures."""


class PathValidationError(SecurityError):
    """Raised when a filesystem path fails security validation."""


class PathTraversalError(PathValidationError):
    """Raised when path traversal (e.g., '..', root escape, drive escape) is detected."""


class SymlinkSecurityError(PathValidationError):
    """Raised when a disallowed symlink or Windows junction/reparse point is encountered."""


class UnsafeFilenameError(PathValidationError):
    """Raised when a filename contains null bytes, control chars, or reserved names."""


class FileSizeLimitError(SecurityError):
    """Raised when an input file exceeds a configured maximum size guard."""

    def __init__(self, message: str, *, actual_bytes: int, max_bytes: int) -> None:
        super().__init__(message)
        self.actual_bytes = actual_bytes
        self.max_bytes = max_bytes


class InsufficientDiskSpaceError(SecurityError):
    """Raised when target storage lacks required free space."""

    def __init__(
        self,
        message: str,
        *,
        available_bytes: int,
        required_bytes: int,
    ) -> None:
        super().__init__(message)
        self.available_bytes = available_bytes
        self.required_bytes = required_bytes


WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_WINDOWS_UNSAFE_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_USER_PATH_PATTERNS = (
    re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\\s\"']+"),
    re.compile(r"/home/[^/\s\"']+"),
    re.compile(r"/Users/[^/\s\"']+"),
)
_UNC_PATH_RE = re.compile(r"\\\\[^\\\s\"']+\\[^\\\s\"']+")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api_key|apikey|authorization)\s*([:=])\s*([^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")


@dataclass(frozen=True)
class LocalPrivacyPolicy:
    """Explicit local-first privacy guarantees enforced by the security layer."""

    telemetry_enabled: bool = False
    network_calls_allowed: bool = False
    log_document_contents: bool = False
    redact_user_paths: bool = True


LOCAL_PRIVACY_POLICY = LocalPrivacyPolicy()


@dataclass(frozen=True)
class ValidationConfig:
    """Configurable validation limits (None means no artificial limit)."""

    max_file_size_bytes: int | None = None
    allow_symlinks: bool = False
    disk_safety_margin_bytes: int = 10 * 1024 * 1024  # 10 MiB buffer
    max_filename_length: int = 200


@dataclass(frozen=True)
class DiskSpaceCheckResult:
    """Result of a disk-space pre-check."""

    checked_directory: Path
    available_bytes: int
    required_bytes: int
    sufficient: bool


def redact_path_for_log(path: str | os.PathLike[str]) -> str:
    """Redact user home directories, UNC shares, and control characters for safe logging."""
    raw = os.fspath(path)
    text = _ANSI_ESCAPE_RE.sub("", raw)
    text = text.replace("\x00", "\\x00").replace("\r", " ").replace("\n", " ")

    try:
        home_str = str(Path.home())
        if home_str and home_str in text:
            text = text.replace(home_str, "<USER_HOME>")
    except OSError:
        pass

    for pattern in _USER_PATH_PATTERNS:
        text = pattern.sub("<USER_HOME>", text)
    text = _UNC_PATH_RE.sub("<UNC_SHARE>", text)
    return text


def sanitize_log_text(text: str, max_length: int = 500) -> str:
    """Sanitize arbitrary log text against log injection, path leakage, and secret leakage."""
    if not isinstance(text, str):
        text = str(text)

    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = "".join(
        " " if ch in ("\r", "\n", "\t") else ("" if ord(ch) < 32 or ord(ch) == 127 else ch)
        for ch in cleaned
    )

    try:
        home_str = str(Path.home())
        if home_str and home_str in cleaned:
            cleaned = cleaned.replace(home_str, "<USER_HOME>")
    except OSError:
        pass

    for pattern in _USER_PATH_PATTERNS:
        cleaned = pattern.sub("<USER_HOME>", cleaned)
    cleaned = _UNC_PATH_RE.sub("<UNC_SHARE>", cleaned)
    cleaned = _BEARER_RE.sub("Bearer <REDACTED>", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2<REDACTED>", cleaned)

    if max_length > 0 and len(cleaned) > max_length:
        cleaned = cleaned[:max_length] + "...[truncated]"
    return cleaned


class PrivacyLogFilter(logging.Filter):
    """Logging filter that redacts paths, secrets, and control characters from log records."""

    def __init__(self, max_length: int = 500) -> None:
        super().__init__()
        self.max_length = max_length

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_log_text(record.msg, max_length=self.max_length)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (
                        sanitize_log_text(str(v), max_length=self.max_length)
                        if isinstance(v, (str, os.PathLike))
                        else v
                    )
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    sanitize_log_text(str(a), max_length=self.max_length)
                    if isinstance(a, (str, os.PathLike))
                    else a
                    for a in record.args
                )
        return True


def has_null_or_control_chars(value: str) -> bool:
    """Return True if string contains null bytes or ASCII control characters."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def is_windows_reserved_name(filename: str) -> bool:
    """Return True if filename matches a Windows reserved DOS device name."""
    if not filename:
        return False
    # Windows strips trailing spaces and dots when resolving device names.
    stripped = filename.rstrip(" .")
    if not stripped:
        return False
    stem = stripped.split(".", 1)[0].upper()
    return stem in WINDOWS_RESERVED_NAMES


def is_symlink_or_junction(path: str | Path) -> bool:
    """Return True if path is a symbolic link or Windows NTFS junction/reparse point."""
    p = Path(path)
    if os.path.islink(p):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(p):
                return True
        except OSError:
            pass
    try:
        st = os.lstat(p)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & reparse_flag:
            return True
    except OSError:
        return False
    return False


def _assert_no_raw_traversal(raw_path: str) -> None:
    if not raw_path or not raw_path.strip():
        raise PathValidationError("Path must not be empty.")
    if "\x00" in raw_path or has_null_or_control_chars(raw_path):
        raise UnsafeFilenameError("Path contains null bytes or control characters.")
    # Reject explicit '..' traversal components across both '/' and '\' separators.
    parts = re.split(r"[\\/]+", raw_path)
    if ".." in parts:
        raise PathTraversalError(
            f"Path traversal component '..' is not allowed: {redact_path_for_log(raw_path)}"
        )


def _check_symlinks_within_base(target: Path, base_dir: Path) -> None:
    """Verify no component from base_dir down to target is a symlink or junction."""
    if is_symlink_or_junction(base_dir):
        raise SymlinkSecurityError(
            f"Base directory is a symlink or junction: {redact_path_for_log(base_dir)}"
        )
    try:
        rel = target.relative_to(base_dir)
    except ValueError:
        rel = None

    if rel is not None:
        current = base_dir
        for part in rel.parts:
            current = current / part
            if (current.exists() or os.path.islink(current)) and is_symlink_or_junction(current):
                raise SymlinkSecurityError(
                    f"Symlink or junction disallowed in path: {redact_path_for_log(current)}"
                )
    elif target.exists() or os.path.islink(target):
        if is_symlink_or_junction(target):
            raise SymlinkSecurityError(
                f"Symlink or junction disallowed: {redact_path_for_log(target)}"
            )


def sanitize_filename(
    filename: str,
    *,
    replacement: str = "_",
    max_length: int = 200,
    fallback: str = "unnamed_file",
) -> str:
    """Sanitize a filename for safe cross-platform filesystem storage.

    Removes path separators, null bytes, control chars, unsafe Windows characters,
    handles Windows reserved names (CON, PRN, NUL, COM1..9, LPT1..9), and preserves
    the extension when truncating to max_length.
    """
    if not filename:
        return fallback

    # Remove directory components if any were smuggled in.
    cleaned = filename.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = cleaned.replace("\x00", "")
    cleaned = _WINDOWS_UNSAFE_CHARS_RE.sub(replacement, cleaned)
    # Windows disallows trailing spaces and periods.
    cleaned = cleaned.strip().rstrip(". ")

    if not cleaned or cleaned in (".", ".."):
        return fallback

    if is_windows_reserved_name(cleaned):
        cleaned = f"_{cleaned}"

    if max_length > 0 and len(cleaned) > max_length:
        p = Path(cleaned)
        suffix = p.suffix
        if suffix and len(suffix) < max_length - 1:
            stem_max = max_length - len(suffix)
            cleaned = f"{p.stem[:stem_max].rstrip('. ')}{suffix}"
        else:
            cleaned = cleaned[:max_length].rstrip(". ")
        if not cleaned or is_windows_reserved_name(cleaned):
            cleaned = f"_{cleaned}" if cleaned else fallback

    return cleaned


def validate_relative_subpath(
    base_dir: str | Path,
    member_path: str,
    *,
    allow_symlinks: bool = False,
    check_reserved_names: bool = True,
) -> Path:
    """Validate that a relative path stays strictly inside base_dir without traversal."""
    if not isinstance(member_path, str) or not member_path:
        raise PathValidationError("Relative path must be a non-empty string.")
    if "\x00" in member_path or has_null_or_control_chars(member_path):
        raise UnsafeFilenameError("Relative path contains null bytes or control characters.")
    if member_path.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(member_path):
        raise PathTraversalError(
            f"Absolute or drive-prefixed path is disallowed: {redact_path_for_log(member_path)}"
        )

    raw_parts = [p for p in re.split(r"[\\/]+", member_path) if p != ""]
    if not raw_parts:
        raise PathValidationError("Relative path resolves to empty components.")

    for part in raw_parts:
        if part in (".", ".."):
            raise PathTraversalError(
                f"Relative path contains disallowed traversal segment '{part}'."
            )
        if check_reserved_names and is_windows_reserved_name(part):
            raise UnsafeFilenameError(
                f"Path component uses reserved Windows device name: {part}"
            )
        if _WINDOWS_UNSAFE_CHARS_RE.search(part):
            raise UnsafeFilenameError(
                f"Path component contains unsafe characters: {sanitize_log_text(part, 80)}"
            )

    base_resolved = Path(os.path.realpath(base_dir))
    candidate = base_resolved.joinpath(*raw_parts)

    if not allow_symlinks:
        _check_symlinks_within_base(candidate, base_resolved)

    candidate_resolved = Path(os.path.realpath(candidate))
    if not candidate_resolved.is_relative_to(base_resolved) or candidate_resolved == base_resolved:
        raise PathTraversalError(
            f"Path escapes base directory: {redact_path_for_log(member_path)}"
        )

    return candidate


def validate_input_file(
    path: str | Path,
    *,
    allowed_base_dir: str | Path | None = None,
    max_size_bytes: int | None = None,
    allow_symlinks: bool = False,
) -> Path:
    """Validate an existing input file for safe read-only processing."""
    raw = os.fspath(path)
    _assert_no_raw_traversal(raw)

    candidate = Path(raw)
    if allowed_base_dir is not None:
        base_resolved = Path(os.path.realpath(allowed_base_dir))
        if not allow_symlinks:
            _check_symlinks_within_base(candidate.absolute(), base_resolved)
        resolved = Path(os.path.realpath(candidate))
        if not resolved.is_relative_to(base_resolved):
            raise PathTraversalError(
                f"Input path escapes allowed directory: {redact_path_for_log(raw)}"
            )
    else:
        if not allow_symlinks and is_symlink_or_junction(candidate):
            raise SymlinkSecurityError(
                f"Input file must not be a symlink or junction: {redact_path_for_log(raw)}"
            )
        resolved = Path(os.path.realpath(candidate))

    if not resolved.exists():
        raise PathValidationError(
            f"Input file does not exist: {redact_path_for_log(raw)}"
        )

    try:
        st = os.stat(resolved)
    except OSError as exc:
        raise PathValidationError(
            f"Cannot stat input file: {redact_path_for_log(raw)}"
        ) from exc

    if not stat.S_ISREG(st.st_mode):
        raise PathValidationError(
            f"Input path is not a regular file: {redact_path_for_log(raw)}"
        )

    if not os.access(resolved, os.R_OK):
        raise PathValidationError(
            f"Input file is not readable: {redact_path_for_log(raw)}"
        )

    if max_size_bytes is not None and max_size_bytes > 0 and st.st_size > max_size_bytes:
        raise FileSizeLimitError(
            f"File size ({st.st_size} bytes) exceeds configured limit ({max_size_bytes} bytes).",
            actual_bytes=st.st_size,
            max_bytes=max_size_bytes,
        )

    return resolved


def validate_output_path(
    path: str | Path,
    *,
    allowed_base_dir: str | Path | None = None,
    allow_symlinks: bool = False,
    check_reserved_names: bool = True,
) -> Path:
    """Validate a destination path for safe file output."""
    raw = os.fspath(path)
    _assert_no_raw_traversal(raw)

    candidate = Path(raw)
    name = candidate.name
    if not name or name in (".", ".."):
        raise UnsafeFilenameError("Output path must include a valid filename.")
    if check_reserved_names and is_windows_reserved_name(name):
        raise UnsafeFilenameError(f"Output filename uses reserved Windows name: {name}")
    # Check unsafe chars on filename only (not drive colon in C:\...).
    if _WINDOWS_UNSAFE_CHARS_RE.search(name):
        raise UnsafeFilenameError(
            f"Output filename contains unsafe characters: {sanitize_log_text(name, 80)}"
        )

    if allowed_base_dir is not None:
        base_resolved = Path(os.path.realpath(allowed_base_dir))
        abs_candidate = (
            candidate if candidate.is_absolute() else base_resolved / candidate
        )
        if not allow_symlinks:
            _check_symlinks_within_base(abs_candidate, base_resolved)
        resolved = Path(os.path.realpath(abs_candidate))
        if not resolved.is_relative_to(base_resolved) or resolved == base_resolved:
            raise PathTraversalError(
                f"Output path escapes allowed directory: {redact_path_for_log(raw)}"
            )
        return resolved

    if (
        not allow_symlinks
        and (candidate.exists() or os.path.islink(candidate))
        and is_symlink_or_junction(candidate)
    ):
        raise SymlinkSecurityError(
            f"Output target must not be a symlink or junction: {redact_path_for_log(raw)}"
        )
    return Path(os.path.abspath(candidate))


def check_disk_space(
    target_path: str | Path,
    required_bytes: int,
    *,
    safety_margin_bytes: int = 10 * 1024 * 1024,
) -> DiskSpaceCheckResult:
    """Check that target storage has sufficient free space for required_bytes + margin."""
    if required_bytes < 0:
        raise ValueError("required_bytes must be non-negative")
    if safety_margin_bytes < 0:
        raise ValueError("safety_margin_bytes must be non-negative")

    probe = Path(os.path.abspath(os.fspath(target_path)))
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent

    usage = shutil.disk_usage(probe)
    total_needed = required_bytes + safety_margin_bytes
    sufficient = usage.free >= total_needed
    if not sufficient:
        raise InsufficientDiskSpaceError(
            f"Insufficient disk space at {redact_path_for_log(probe)}: "
            f"{usage.free} bytes free, {total_needed} bytes required.",
            available_bytes=usage.free,
            required_bytes=total_needed,
        )

    return DiskSpaceCheckResult(
        checked_directory=probe,
        available_bytes=usage.free,
        required_bytes=total_needed,
        sufficient=True,
    )
