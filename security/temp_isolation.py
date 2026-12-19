"""Isolated per-job temporary workspaces, original-file immutability, and secure wipe.

Guarantees original input files are never modified in place, supports configurable
retention policies for job workspaces, and provides zero-trace file/directory wiping.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from security.validation import (
    SecurityError,
    check_disk_space,
    is_symlink_or_junction,
    redact_path_for_log,
    sanitize_filename,
    validate_input_file,
    validate_output_path,
    validate_relative_subpath,
)


class TempIsolationError(SecurityError):
    """Raised on workspace isolation, immutability, or cleanup errors."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _make_writable(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWUSR | stat.S_IRUSR)
    except OSError:
        pass


def _make_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass


def secure_wipe_file(path: str | Path, *, passes: int = 1) -> None:
    """Overwrite a regular file's bytes before unlinking (zero-trace wipe helper).

    Never follows symlinks or junctions (if target is a symlink, unlinks the link
    only without touching the target file). Clears read-only flags before wiping.
    """
    if passes < 1:
        raise ValueError("passes must be >= 1")

    p = Path(path)
    if not p.exists() and not os.path.islink(p):
        return

    if is_symlink_or_junction(p):
        os.unlink(p)
        return

    if not p.is_file():
        raise TempIsolationError(
            f"secure_wipe_file only operates on regular files: {redact_path_for_log(p)}"
        )

    _make_writable(p)
    size = p.stat().st_size
    chunk_size = 65536

    if size > 0:
        with open(p, "r+b", buffering=0) as f:
            for pass_idx in range(passes):
                f.seek(0)
                remaining = size
                is_final_pass = pass_idx == passes - 1
                while remaining > 0:
                    n = min(chunk_size, remaining)
                    block = b"\x00" * n if is_final_pass else os.urandom(n)
                    f.write(block)
                    remaining -= n
                f.flush()
                os.fsync(f.fileno())
            f.truncate(0)
            f.flush()
            os.fsync(f.fileno())

    # Rename to a random name in same directory before unlinking to obscure filename.
    scrubbed_name = p.parent / f".wipe_{secrets.token_hex(8)}"
    try:
        os.replace(p, scrubbed_name)
        os.unlink(scrubbed_name)
    except OSError:
        os.unlink(p)


def secure_wipe_directory(directory: str | Path, *, passes: int = 1) -> None:
    """Recursively wipe all files and remove a directory without following symlinks."""
    root = Path(directory)
    if not root.exists() and not os.path.islink(root):
        return

    if is_symlink_or_junction(root):
        os.unlink(root)
        return

    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if is_symlink_or_junction(fp):
                os.unlink(fp)
            else:
                secure_wipe_file(fp, passes=passes)
        for dname in dirnames:
            sub = dp / dname
            if is_symlink_or_junction(sub):
                os.unlink(sub)
            else:
                _make_writable(sub)
                os.rmdir(sub)

    _make_writable(root)
    os.rmdir(root)


def _rmtree_force(directory: Path) -> None:
    """Remove directory tree cleanly, clearing read-only attributes on staged files."""
    if not directory.exists() and not os.path.islink(directory):
        return

    def _on_exc(func: object, path_str: str, _exc: BaseException) -> None:
        _make_writable(Path(path_str))
        if callable(func):
            func(path_str)

    shutil.rmtree(directory, onexc=_on_exc)


@dataclass
class _StagedOriginalRecord:
    original_path: Path
    sha256_before: str
    size_before: int


@dataclass
class JobWorkspace:
    """Isolated working directories for a single conversion job."""

    job_id: str
    root_dir: Path
    input_dir: Path
    work_dir: Path
    output_dir: Path
    created_at: float
    retention_seconds: float = 0.0
    secure_wipe: bool = False
    wipe_passes: int = 1
    keep_on_error: bool = False
    _staged_records: dict[Path, _StagedOriginalRecord] = field(default_factory=dict)
    _cleaned: bool = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        if exc_type is not None and self.keep_on_error:
            return
        if self.retention_seconds <= 0:
            self.cleanup(secure_wipe=self.secure_wipe, passes=self.wipe_passes)

    def stage_input(
        self,
        original_path: str | Path,
        *,
        target_name: str | None = None,
        max_size_bytes: int | None = None,
        allow_symlinks: bool = False,
        readonly_copy: bool = True,
    ) -> Path:
        """Copy an original input file into the isolated workspace without modifying it."""
        validated = validate_input_file(
            original_path,
            max_size_bytes=max_size_bytes,
            allow_symlinks=allow_symlinks,
        )

        safe_name = sanitize_filename(target_name or validated.name)
        dest = self.input_dir / safe_name
        if dest.exists():
            stem = Path(safe_name).stem
            suffix = Path(safe_name).suffix
            dest = self.input_dir / f"{stem}_{secrets.token_hex(4)}{suffix}"

        size_before = validated.stat().st_size
        hasher = hashlib.sha256()
        with open(validated, "rb") as src, open(dest, "wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                dst.write(chunk)

        if readonly_copy:
            _make_readonly(dest)

        self._staged_records[dest] = _StagedOriginalRecord(
            original_path=validated,
            sha256_before=hasher.hexdigest(),
            size_before=size_before,
        )
        return dest

    def verify_originals_untouched(self, *, raise_on_mismatch: bool = True) -> bool:
        """Verify every staged original file still has its exact pre-job size and SHA-256."""
        for record in self._staged_records.values():
            if not record.original_path.exists():
                if raise_on_mismatch:
                    raise TempIsolationError(
                        f"Original file vanished during job: {redact_path_for_log(record.original_path)}"
                    )
                return False
            current_size = record.original_path.stat().st_size
            current_hash = _sha256_file(record.original_path)
            if current_size != record.size_before or current_hash != record.sha256_before:
                if raise_on_mismatch:
                    raise TempIsolationError(
                        "Original file was modified during conversion job: "
                        f"{redact_path_for_log(record.original_path)}"
                    )
                return False
        return True

    def create_work_subdir(self, name: str) -> Path:
        """Create a validated, isolated subdirectory inside work_dir."""
        target = validate_relative_subpath(self.work_dir, name, allow_symlinks=False)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def get_output_path(self, filename: str) -> Path:
        """Return a safe destination path inside output_dir."""
        safe_name = sanitize_filename(filename)
        return validate_relative_subpath(self.output_dir, safe_name, allow_symlinks=False)

    def export_output(
        self,
        staged_output: str | Path,
        destination: str | Path,
        *,
        overwrite: bool = False,
        disk_safety_margin_bytes: int = 10 * 1024 * 1024,
    ) -> Path:
        """Atomically export a produced file from the workspace to final destination."""
        staged_resolved = Path(os.path.realpath(staged_output))
        root_resolved = Path(os.path.realpath(self.root_dir))
        if not staged_resolved.is_relative_to(root_resolved):
            raise TempIsolationError(
                "Staged output must reside inside the isolated job workspace."
            )
        if not staged_resolved.is_file():
            raise TempIsolationError(
                f"Staged output file does not exist: {redact_path_for_log(staged_resolved)}"
            )

        dest_validated = validate_output_path(destination, allow_symlinks=False)
        # Never overwrite any original staged input file!
        for rec in self._staged_records.values():
            if Path(os.path.realpath(dest_validated)) == Path(os.path.realpath(rec.original_path)):
                raise TempIsolationError(
                    "Refusing to overwrite original input file with converted output."
                )

        if dest_validated.exists() and not overwrite:
            raise FileExistsError(
                f"Destination file already exists: {redact_path_for_log(dest_validated)}"
            )

        file_size = staged_resolved.stat().st_size
        check_disk_space(
            dest_validated.parent,
            file_size,
            safety_margin_bytes=disk_safety_margin_bytes,
        )
        dest_validated.parent.mkdir(parents=True, exist_ok=True)

        temp_dest = dest_validated.parent / f".tmp_{secrets.token_hex(6)}_{dest_validated.name}"
        try:
            shutil.copyfile(staged_resolved, temp_dest)
            os.replace(temp_dest, dest_validated)
        except Exception:
            if temp_dest.exists():
                try:
                    os.unlink(temp_dest)
                except OSError:
                    pass
            raise

        return dest_validated

    def cleanup(self, *, secure_wipe: bool | None = None, passes: int = 1) -> None:
        """Clean up the workspace directory."""
        if self._cleaned:
            return
        use_wipe = self.secure_wipe if secure_wipe is None else secure_wipe
        if use_wipe:
            secure_wipe_directory(self.root_dir, passes=passes)
        else:
            _rmtree_force(self.root_dir)
        self._cleaned = True


class TempIsolationManager:
    """Manages isolated per-job temporary directories and retention cleanup."""

    def __init__(
        self,
        base_temp_dir: str | Path | None = None,
        *,
        retention_seconds: float = 0.0,
        secure_wipe: bool = False,
        wipe_passes: int = 1,
        keep_on_error: bool = False,
    ) -> None:
        if retention_seconds < 0:
            raise ValueError("retention_seconds must be >= 0")
        if base_temp_dir is None:
            base = Path(tempfile.gettempdir()) / "universal_file_converter_jobs"
        else:
            base = Path(os.path.abspath(os.fspath(base_temp_dir)))

        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass

        self.base_temp_dir = base
        self.retention_seconds = retention_seconds
        self.secure_wipe = secure_wipe
        self.wipe_passes = wipe_passes
        self.keep_on_error = keep_on_error

    def create_job_workspace(
        self,
        job_id: str | None = None,
        *,
        retention_seconds: float | None = None,
        secure_wipe: bool | None = None,
    ) -> JobWorkspace:
        """Allocate a fresh, isolated directory tree for a conversion job."""
        safe_id = sanitize_filename(job_id or f"job_{secrets.token_hex(8)}")
        unique_dir_name = f"{safe_id}_{secrets.token_hex(4)}"
        root_dir = validate_relative_subpath(
            self.base_temp_dir, unique_dir_name, allow_symlinks=False
        )
        input_dir = root_dir / "input"
        work_dir = root_dir / "work"
        output_dir = root_dir / "output"

        for d in (root_dir, input_dir, work_dir, output_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass

        return JobWorkspace(
            job_id=safe_id,
            root_dir=root_dir,
            input_dir=input_dir,
            work_dir=work_dir,
            output_dir=output_dir,
            created_at=time.time(),
            retention_seconds=(
                self.retention_seconds if retention_seconds is None else retention_seconds
            ),
            secure_wipe=self.secure_wipe if secure_wipe is None else secure_wipe,
            wipe_passes=self.wipe_passes,
            keep_on_error=self.keep_on_error,
        )

    def cleanup_expired(self, *, now: float | None = None) -> int:
        """Remove job workspaces older than retention_seconds. Returns count removed."""
        if not self.base_temp_dir.exists():
            return 0
        current = time.time() if now is None else now
        removed = 0
        for entry in self.base_temp_dir.iterdir():
            if is_symlink_or_junction(entry):
                os.unlink(entry)
                removed += 1
                continue
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if (current - mtime) >= self.retention_seconds:
                if self.secure_wipe:
                    secure_wipe_directory(entry, passes=self.wipe_passes)
                else:
                    _rmtree_force(entry)
                removed += 1
        return removed

    def cleanup_all(self) -> int:
        """Immediately remove all workspaces under base_temp_dir."""
        if not self.base_temp_dir.exists():
            return 0
        removed = 0
        for entry in self.base_temp_dir.iterdir():
            if is_symlink_or_junction(entry):
                os.unlink(entry)
                removed += 1
            elif entry.is_dir():
                if self.secure_wipe:
                    secure_wipe_directory(entry, passes=self.wipe_passes)
                else:
                    _rmtree_force(entry)
                removed += 1
        return removed
