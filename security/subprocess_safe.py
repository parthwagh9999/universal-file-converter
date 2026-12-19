"""Safe subprocess execution wrapper.

Enforces:
- List/sequence arguments only (never string commands, never shell=True)
- Null-byte rejection and Windows batch-file (.bat/.cmd) execution guard
- Sanitized minimal environment without inherited secrets or loader injection vars
- Hidden console window on Windows (CREATE_NO_WINDOW + SW_HIDE)
- Configurable timeout, cancellation hook, bounded output capture, and memory guard
- Full process-tree termination on timeout, cancellation, or memory breach
"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from security.validation import SecurityError, redact_path_for_log


class SubprocessSecurityError(SecurityError):
    """Raised when subprocess invocation violates security constraints."""


class ExecutableNotFoundError(SubprocessSecurityError):
    """Raised when the requested executable cannot be located safely."""


class SubprocessTimeoutError(SubprocessSecurityError):
    """Raised when a subprocess exceeds its configured timeout."""

    def __init__(self, message: str, *, result: SubprocessResult) -> None:
        super().__init__(message)
        self.result = result


class SubprocessCancelledError(SubprocessSecurityError):
    """Raised when a subprocess is cancelled via cancel_event/cancel_check."""

    def __init__(self, message: str, *, result: SubprocessResult) -> None:
        super().__init__(message)
        self.result = result


class SubprocessMemoryLimitError(SubprocessSecurityError):
    """Raised when a subprocess exceeds its configured memory limit."""

    def __init__(self, message: str, *, result: SubprocessResult) -> None:
        super().__init__(message)
        self.result = result


class SubprocessExecutionError(SubprocessSecurityError):
    """Raised when a subprocess exits with non-zero status and check=True."""

    def __init__(self, message: str, *, result: SubprocessResult) -> None:
        super().__init__(message)
        self.result = result


_DISALLOWED_WINDOWS_EXTENSIONS = frozenset({".bat", ".cmd", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".ps1"})

_DISALLOWED_ENV_KEYS = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "JAVA_TOOL_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
        "BASH_ENV",
        "ENV",
        "IFS",
    }
)

_SAFE_ENV_ALLOWLIST_WINDOWS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
)

_SAFE_ENV_ALLOWLIST_POSIX = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "FONTCONFIG_PATH",
    "XDG_DATA_DIRS",
)


@dataclass(frozen=True)
class SubprocessResult:
    """Structured result of a safe subprocess execution."""

    returncode: int
    stdout: bytes
    stderr: bytes
    duration_seconds: float
    executable: str
    timed_out: bool = False
    cancelled: bool = False
    memory_exceeded: bool = False
    truncated_output: bool = False

    @property
    def stdout_text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def stderr_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


def validate_subprocess_args(
    args: Sequence[str | os.PathLike[str]],
    *,
    shell: bool = False,
    allow_batch_scripts: bool = False,
) -> list[str]:
    """Validate and normalize subprocess argument list.

    Rejects string commands, shell=True, empty arg lists, null bytes, and
    Windows batch/script wrappers unless explicitly allowed.
    """
    if shell:
        raise SubprocessSecurityError("shell=True is strictly forbidden.")
    if isinstance(args, (str, bytes, bytearray)):
        raise SubprocessSecurityError(
            "Subprocess arguments must be a sequence/list of strings, never a raw command string."
        )
    if not isinstance(args, Sequence) or len(args) == 0:
        raise SubprocessSecurityError("Subprocess argument sequence must not be empty.")

    normalized: list[str] = []
    for idx, item in enumerate(args):
        if isinstance(item, (bytes, bytearray)):
            raise SubprocessSecurityError(
                f"Subprocess argument at index {idx} must be str/PathLike, not bytes."
            )
        try:
            text = os.fspath(item)
        except TypeError as exc:
            raise SubprocessSecurityError(
                f"Subprocess argument at index {idx} is not str/PathLike."
            ) from exc
        if not isinstance(text, str):
            raise SubprocessSecurityError(
                f"Subprocess argument at index {idx} must resolve to str."
            )
        if "\x00" in text:
            raise SubprocessSecurityError(
                f"Subprocess argument at index {idx} contains a null byte."
            )
        if idx == 0 and not text.strip():
            raise SubprocessSecurityError("Executable name must not be empty.")
        normalized.append(text)

    exe = normalized[0]
    if sys.platform == "win32" and not allow_batch_scripts:
        suffix = Path(exe).suffix.lower()
        if suffix in _DISALLOWED_WINDOWS_EXTENSIONS:
            raise SubprocessSecurityError(
                f"Direct execution of script/batch file '{Path(exe).name}' is disallowed "
                "to prevent Windows cmd.exe argument injection."
            )

    return normalized


def _resolve_windows_shim(resolved_path: str) -> str:
    """Resolve a Windows Scoop .shim wrapper to its underlying direct executable.

    Scoop shims (e.g., ``7z.exe`` paired with ``7z.shim``) spawn a child process
    that allocates/flashes a console window even when launched with CREATE_NO_WINDOW.
    If a sibling ``.shim`` file specifies a valid absolute ``path = ...`` without
    extra wrapper ``args``, return that direct executable path safely.
    """
    exe_path = Path(resolved_path)
    shim_path = exe_path.with_suffix(".shim")
    if not shim_path.is_file():
        return resolved_path

    try:
        raw = shim_path.read_bytes()[:8192].decode("utf-8-sig", errors="replace")
    except OSError:
        return resolved_path

    target_str: str | None = None
    has_extra_args = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, val = stripped.partition("=")
        if not sep:
            continue
        k = key.strip().lower()
        v = val.strip()
        if k == "args" and v:
            has_extra_args = True
        elif k == "path":
            if len(v) >= 2 and v[0] == v[-1] and v[0] in {'"', "'"}:
                v = v[1:-1]
            target_str = v.strip()

    if not target_str or has_extra_args:
        return resolved_path
    if "\x00" in target_str:
        raise SubprocessSecurityError("Shim target path contains null byte.")

    target = Path(target_str)
    if not target.is_absolute():
        return resolved_path
    if target.suffix.lower() in _DISALLOWED_WINDOWS_EXTENSIONS:
        raise SubprocessSecurityError(
            f"Shim target '{target.name}' is a disallowed script/batch type."
        )
    if not target.is_file():
        return resolved_path
    return str(target)


def resolve_executable(executable: str, *, search_path: str | None = None) -> str:
    """Resolve executable path safely without falling back to shell resolution."""
    if "\x00" in executable:
        raise SubprocessSecurityError("Executable path contains null byte.")

    has_sep = ("/" in executable) or ("\\" in executable)
    if has_sep:
        p = Path(executable)
        if not p.is_file():
            raise ExecutableNotFoundError(
                f"Executable not found: {redact_path_for_log(executable)}"
            )
        resolved = str(p.resolve())
    else:
        found = shutil.which(executable, path=search_path)
        if not found:
            raise ExecutableNotFoundError(
                f"Executable not found on PATH: {executable}"
            )
        resolved = found

    if sys.platform == "win32":
        suffix = Path(resolved).suffix.lower()
        if suffix in _DISALLOWED_WINDOWS_EXTENSIONS:
            raise SubprocessSecurityError(
                f"Resolved executable '{Path(resolved).name}' is a disallowed script/batch type."
            )
        resolved = _resolve_windows_shim(resolved)
    return resolved


def build_clean_env(
    *,
    temp_dir: str | Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal, sanitized environment dictionary for child processes."""
    allowlist = (
        _SAFE_ENV_ALLOWLIST_WINDOWS if sys.platform == "win32" else _SAFE_ENV_ALLOWLIST_POSIX
    )
    clean: dict[str, str] = {}
    for key in allowlist:
        val = os.environ.get(key)
        if val is not None and "\x00" not in val:
            clean[key] = val

    if temp_dir is not None:
        temp_str = os.fspath(temp_dir)
        if "\x00" in temp_str:
            raise SubprocessSecurityError("temp_dir contains null byte.")
        if sys.platform == "win32":
            clean["TEMP"] = temp_str
            clean["TMP"] = temp_str
        else:
            clean["TMPDIR"] = temp_str

    if extra_env:
        for key, val in extra_env.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise SubprocessSecurityError("extra_env keys and values must be strings.")
            if "\x00" in key or "\x00" in val:
                raise SubprocessSecurityError("extra_env contains null byte.")
            if key.upper() in _DISALLOWED_ENV_KEYS:
                raise SubprocessSecurityError(
                    f"Environment variable '{key}' is disallowed for security reasons."
                )
            clean[key] = val

    return clean


def _get_process_tree_rss_bytes(pid: int) -> int | None:
    """Best-effort measurement of process (and children) RSS memory in bytes."""
    try:
        import psutil  # type: ignore

        proc = psutil.Process(pid)
        total = proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                total += child.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return total
    except (ImportError, OSError):
        pass
    except psutil.Error:  # type: ignore[name-defined]
        return None

    if sys.platform == "win32":
        return _win32_process_rss_bytes(pid)
    return _posix_proc_rss_bytes(pid)


def _win32_process_rss_bytes(pid: int) -> int | None:
    """Query WorkingSetSize via Win32 API without external dependencies."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
    )
    if not handle:
        return None
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return None
    finally:
        kernel32.CloseHandle(handle)


def _posix_proc_rss_bytes(pid: int) -> int | None:
    """Read RSS from /proc/<pid>/statm on Linux if available."""
    statm = Path(f"/proc/{pid}/statm")
    try:
        if statm.is_file():
            parts = statm.read_text(encoding="ascii").split()
            if len(parts) >= 2:
                pages = int(parts[1])
                return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a process and all its descendants cleanly."""
    if proc.poll() is not None:
        return

    try:
        import psutil  # type: ignore

        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        try:
            parent.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        psutil.wait_procs([*children, parent], timeout=2.0)
        if proc.poll() is not None:
            return
    except (ImportError, OSError):
        pass
    except psutil.Error:  # type: ignore[name-defined]
        pass

    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            pass

    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _drain_stream(
    stream: object,
    buf: bytearray,
    max_bytes: int,
    truncated_flag: list[bool],
) -> None:
    """Read stream chunks up to max_bytes while draining excess to avoid pipe deadlock."""
    read_fn = getattr(stream, "read", None)
    if read_fn is None:
        return
    try:
        while True:
            chunk = read_fn(65536)
            if not chunk:
                break
            remaining = max_bytes - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
            if len(chunk) > max(remaining, 0):
                truncated_flag[0] = True
    except OSError:
        pass
    finally:
        close_fn = getattr(stream, "close", None)
        if close_fn is not None:
            try:
                close_fn()
            except OSError:
                pass


def run_safe(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: str | Path | None = None,
    timeout_seconds: float | None = 120.0,
    max_memory_bytes: int | None = None,
    max_output_bytes: int = 16 * 1024 * 1024,
    temp_dir: str | Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    stdin_data: bytes | None = None,
    cancel_event: threading.Event | None = None,
    cancel_check: Callable[[], bool] | None = None,
    shell: bool = False,
    check: bool = False,
    raise_on_limit: bool = True,
    resolve_exe: bool = True,
) -> SubprocessResult:
    """Execute a subprocess safely with isolation, hidden console, and resource limits.

    Raises SubprocessSecurityError (or specific subclasses) for invalid args, shell=True,
    missing executable, or (when raise_on_limit=True) timeout/cancel/memory breaches.
    """
    normalized = validate_subprocess_args(args, shell=shell)
    env = build_clean_env(temp_dir=temp_dir, extra_env=extra_env)

    if resolve_exe:
        normalized[0] = resolve_executable(normalized[0], search_path=env.get("PATH"))

    cwd_str: str | None = None
    if cwd is not None:
        cwd_str = os.fspath(cwd)
        if "\x00" in cwd_str:
            raise SubprocessSecurityError("cwd contains null byte.")
        if not Path(cwd_str).is_dir():
            raise SubprocessSecurityError(
                f"Working directory does not exist: {redact_path_for_log(cwd_str)}"
            )

    popen_kwargs: dict[str, object] = {
        "args": normalized,
        "shell": False,
        "env": env,
        "cwd": cwd_str,
        "stdin": subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }

    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        popen_kwargs["startupinfo"] = startupinfo
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    started = time.monotonic()
    try:
        proc = subprocess.Popen(**popen_kwargs)  # type: ignore[arg-type]
    except OSError as exc:
        raise SubprocessSecurityError(
            f"Failed to launch executable '{Path(normalized[0]).name}': {exc}"
        ) from exc

    if stdin_data is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except OSError:
            pass

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    truncated = [False]
    t_out = threading.Thread(
        target=_drain_stream,
        args=(proc.stdout, stdout_buf, max_output_bytes, truncated),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream,
        args=(proc.stderr, stderr_buf, max_output_bytes, truncated),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    cancelled = False
    memory_exceeded = False

    while proc.poll() is None:
        elapsed = time.monotonic() - started
        if timeout_seconds is not None and elapsed >= timeout_seconds:
            timed_out = True
            _terminate_process_tree(proc)
            break

        if (cancel_event is not None and cancel_event.is_set()) or (
            cancel_check is not None and cancel_check()
        ):
            cancelled = True
            _terminate_process_tree(proc)
            break

        if max_memory_bytes is not None and max_memory_bytes > 0:
            rss = _get_process_tree_rss_bytes(proc.pid)
            if rss is not None and rss > max_memory_bytes:
                memory_exceeded = True
                _terminate_process_tree(proc)
                break

        time.sleep(0.03)

    returncode = proc.wait()
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    duration = time.monotonic() - started

    result = SubprocessResult(
        returncode=returncode,
        stdout=bytes(stdout_buf),
        stderr=bytes(stderr_buf),
        duration_seconds=duration,
        executable=Path(normalized[0]).name,
        timed_out=timed_out,
        cancelled=cancelled,
        memory_exceeded=memory_exceeded,
        truncated_output=truncated[0],
    )

    if raise_on_limit:
        if timed_out:
            raise SubprocessTimeoutError(
                f"Process '{result.executable}' timed out after {timeout_seconds}s.",
                result=result,
            )
        if cancelled:
            raise SubprocessCancelledError(
                f"Process '{result.executable}' was cancelled.",
                result=result,
            )
        if memory_exceeded:
            raise SubprocessMemoryLimitError(
                f"Process '{result.executable}' exceeded memory limit ({max_memory_bytes} bytes).",
                result=result,
            )

    if check and returncode != 0:
        raise SubprocessExecutionError(
            f"Process '{result.executable}' exited with code {returncode}.",
            result=result,
        )

    return result
