"""Adversarial and unit test suite for the security & local-privacy layer."""

from __future__ import annotations

import gzip
import hashlib
import io
import logging
import os
import pickle
import struct
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from security import (
    LOCAL_PRIVACY_POLICY,
    ArchiveDepthLimitError,
    ArchiveFileCountLimitError,
    ArchiveLimits,
    ArchiveSymlinkError,
    DangerousPDFActionError,
    DangerousSVGError,
    FileSizeLimitError,
    InsufficientDiskSpaceError,
    MacroDetectedError,
    PathTraversalError,
    PrivacyLogFilter,
    RiskLevel,
    SubprocessCancelledError,
    SubprocessMemoryLimitError,
    SubprocessSecurityError,
    SubprocessTimeoutError,
    SymlinkSecurityError,
    TempIsolationError,
    TempIsolationManager,
    UnsafeFilenameError,
    UntrustedSerializationError,
    XXEDetectedError,
    ZipBombError,
    ZipSlipError,
    build_clean_env,
    check_disk_space,
    inspect_archive,
    inspect_dangerous_bytes,
    inspect_dangerous_file,
    is_symlink_or_junction,
    is_windows_reserved_name,
    parse_xml_safely,
    redact_path_for_log,
    resolve_executable,
    run_safe,
    safe_extract_archive,
    sanitize_filename,
    sanitize_log_text,
    secure_wipe_directory,
    secure_wipe_file,
    validate_input_file,
    validate_output_path,
    validate_relative_subpath,
    validate_subprocess_args,
)

# ---------------------------------------------------------------------------
# 1. Local-first privacy & log sanitization
# ---------------------------------------------------------------------------


def test_local_privacy_policy_defaults() -> None:
    assert LOCAL_PRIVACY_POLICY.telemetry_enabled is False
    assert LOCAL_PRIVACY_POLICY.network_calls_allowed is False
    assert LOCAL_PRIVACY_POLICY.log_document_contents is False
    assert LOCAL_PRIVACY_POLICY.redact_user_paths is True


def test_log_sanitization_redacts_paths_secrets_and_crlf() -> None:
    raw_win = r"C:\Users\alice\Documents\secret_contract.pdf"
    raw_posix = "/home/bob/private/tax_return.xlsx"
    raw_unc = r"\\fileserver\finance\payroll.csv"

    assert "<USER_HOME>" in redact_path_for_log(raw_win)
    assert "alice" not in redact_path_for_log(raw_win)
    assert "<USER_HOME>" in redact_path_for_log(raw_posix)
    assert "bob" not in redact_path_for_log(raw_posix)
    assert "<UNC_SHARE>" in redact_path_for_log(raw_unc)

    injected = "line1\r\nFAKE LOG ENTRY\x1b[31m Bearer supersecrettoken123 password=hunter2"
    cleaned = sanitize_log_text(injected, max_length=200)
    assert "\r" not in cleaned
    assert "\n" not in cleaned
    assert "\x1b" not in cleaned
    assert "supersecrettoken123" not in cleaned
    assert "hunter2" not in cleaned
    assert "<REDACTED>" in cleaned

    long_doc = "A" * 1000
    truncated = sanitize_log_text(long_doc, max_length=50)
    assert truncated.endswith("...[truncated]")
    assert len(truncated) < 80


def test_privacy_log_filter_sanitizes_record() -> None:
    flt = PrivacyLogFilter(max_length=120)
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Converting %s\nforged_line",
        args=(r"C:\Users\victim\docs\confidential.docx",),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "\n" not in rec.msg
    assert "victim" not in str(rec.args[0])


# ---------------------------------------------------------------------------
# 2. Path validation, reserved names, symlinks/junctions, size & disk space
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_rel",
    [
        "../secret.txt",
        r"..\..\Windows\win.ini",
        "subdir/../../escape.txt",
        "/etc/passwd",
        r"\Windows\System32\cmd.exe",
        "C:relative_drive.txt",
        r"C:\abs\path.txt",
        r"\\server\share\file.txt",
        "good\x00bad.txt",
        "line\nbreak.txt",
        "CON",
        "con.txt",
        "NUL.pdf",
        "LPT1.log",
        "COM9 ",
        "..",
        ".",
    ],
)
def test_validate_relative_subpath_rejects_traversal_and_reserved(
    tmp_path: Path, bad_rel: str
) -> None:
    with pytest.raises((PathTraversalError, UnsafeFilenameError, Exception)):
        validate_relative_subpath(tmp_path, bad_rel)


def test_windows_reserved_names_and_sanitization() -> None:
    assert is_windows_reserved_name("CON")
    assert is_windows_reserved_name("con.txt")
    assert is_windows_reserved_name("nul.tar.gz")
    assert is_windows_reserved_name("COM3.")
    assert is_windows_reserved_name("LPT9 ")
    assert not is_windows_reserved_name("console.txt")

    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("../../evil<name>:?.pdf") == "evil_name___.pdf"
    assert sanitize_filename("file\x00name.docx") == "filename.docx"
    long_name = "x" * 250 + ".parquet"
    sanitized = sanitize_filename(long_name, max_length=100)
    assert len(sanitized) <= 100
    assert sanitized.endswith(".parquet")


def test_validate_input_file_size_guard_and_traversal(tmp_path: Path) -> None:
    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"0123456789" * 10)  # 100 bytes

    # Default has no artificial paywall limit
    validated = validate_input_file(sample)
    assert validated == sample.resolve()

    # Configurable max_size_bytes works
    with pytest.raises(FileSizeLimitError) as exc_info:
        validate_input_file(sample, max_size_bytes=50)
    assert exc_info.value.actual_bytes == 100
    assert exc_info.value.max_bytes == 50

    # Raw traversal rejected
    with pytest.raises(PathTraversalError):
        validate_input_file(str(tmp_path / ".." / tmp_path.name / "sample.bin"))


def test_validate_output_path_checks_reserved_and_base(tmp_path: Path) -> None:
    with pytest.raises(UnsafeFilenameError):
        validate_output_path(tmp_path / "NUL.txt")
    with pytest.raises(PathTraversalError):
        validate_output_path("../escape.pdf", allowed_base_dir=tmp_path)
    ok = validate_output_path("subdir/out.pdf", allowed_base_dir=tmp_path)
    assert ok == (tmp_path / "subdir" / "out.pdf").resolve()


def test_symlink_or_junction_blocked(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("sensitive", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    link_path = workspace / "link_to_outside"

    created = False
    try:
        os.symlink(outside, link_path, target_is_directory=True)
        created = True
    except OSError:
        if sys.platform == "win32":
            # NTFS directory junction works without admin privileges on Windows
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(outside)],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
            created = res.returncode == 0

    if not created:
        pytest.skip("Neither symlink nor NTFS junction could be created in this environment.")

    assert is_symlink_or_junction(link_path) is True
    with pytest.raises(SymlinkSecurityError):
        validate_relative_subpath(workspace, "link_to_outside/secret.txt", allow_symlinks=False)
    with pytest.raises(SymlinkSecurityError):
        validate_input_file(
            link_path / "secret.txt", allowed_base_dir=workspace, allow_symlinks=False
        )


def test_disk_space_precheck(tmp_path: Path) -> None:
    res = check_disk_space(tmp_path, 1024, safety_margin_bytes=0)
    assert res.sufficient is True
    with pytest.raises(InsufficientDiskSpaceError):
        check_disk_space(tmp_path, 10**18)  # 1 exabyte


# ---------------------------------------------------------------------------
# 3. Safe subprocess execution
# ---------------------------------------------------------------------------


def test_subprocess_rejects_shell_string_null_and_batch() -> None:
    with pytest.raises(SubprocessSecurityError):
        validate_subprocess_args("python --version")  # type: ignore[arg-type]
    with pytest.raises(SubprocessSecurityError):
        validate_subprocess_args(["python", "--version"], shell=True)
    with pytest.raises(SubprocessSecurityError):
        validate_subprocess_args(["python", "-c", "print(1)\x00evil"])
    if sys.platform == "win32":
        with pytest.raises(SubprocessSecurityError):
            validate_subprocess_args(["evil.bat", "arg1"])


def test_subprocess_shell_injection_args_passed_literally() -> None:
    injected_arg = "hello; echo INJECTED && whoami | $(id)"
    res = run_safe(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", injected_arg],
        timeout_seconds=10.0,
    )
    assert res.returncode == 0
    assert res.stdout_text.strip() == injected_arg


def test_subprocess_clean_env_strips_secrets_and_loader_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "supersecret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_123456")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("PYTHONPATH", "/tmp/evil_site")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")

    env = build_clean_env()
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert "HTTP_PROXY" not in env
    assert "PYTHONPATH" not in env
    assert "LD_PRELOAD" not in env

    with pytest.raises(SubprocessSecurityError):
        build_clean_env(extra_env={"LD_PRELOAD": "/tmp/evil.so"})

    res = run_safe(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ.get('GITHUB_TOKEN', 'NONE'))",
        ],
        timeout_seconds=10.0,
    )
    assert res.stdout_text.strip() == "NONE"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only CREATE_NO_WINDOW check")
def test_subprocess_uses_create_no_window_on_windows() -> None:
    with mock.patch("security.subprocess_safe.subprocess.Popen", wraps=subprocess.Popen) as spy:
        res = run_safe([sys.executable, "-c", "print('ok')"], timeout_seconds=10.0)
        assert res.returncode == 0
        assert spy.called
        kwargs = spy.call_args.kwargs
        assert kwargs["shell"] is False
        assert (kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW) != 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Scoop shim resolution test")
def test_windows_scoop_shim_resolution(tmp_path: Path) -> None:
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    real_dir = tmp_path / "apps" / "tool" / "current"
    real_dir.mkdir(parents=True)
    real_exe = real_dir / "real_tool.exe"
    real_exe.write_bytes(b"MZ")

    shim_exe = shim_dir / "tool.exe"
    shim_exe.write_bytes(b"MZ")
    shim_file = shim_dir / "tool.shim"
    shim_file.write_text(f'path = "{real_exe}"\n', encoding="utf-8")

    assert resolve_executable(str(shim_exe)) == str(real_exe)

    # Disallowed script target in .shim must raise SubprocessSecurityError
    evil_bat = real_dir / "evil.bat"
    evil_bat.write_text("@echo off\n", encoding="utf-8")
    shim_file.write_text(f'path = "{evil_bat}"\n', encoding="utf-8")
    with pytest.raises(SubprocessSecurityError):
        resolve_executable(str(shim_exe))

    # Null byte in .shim target must raise SubprocessSecurityError
    shim_file.write_text('path = "C:\\bad\x00path.exe"\n', encoding="utf-8")
    with pytest.raises(SubprocessSecurityError):
        resolve_executable(str(shim_exe))

    # Real Scoop 7z shim on this machine (if present) unwraps to direct 7z.exe
    scoop_7z = Path.home() / "scoop" / "shims" / "7z.exe"
    if scoop_7z.is_file() and scoop_7z.with_suffix(".shim").is_file():
        resolved_7z = resolve_executable(str(scoop_7z))
        assert "shims" not in Path(resolved_7z).parts
        assert Path(resolved_7z).is_file()


def test_subprocess_timeout_and_cancel_kill_process() -> None:
    with pytest.raises(SubprocessTimeoutError) as exc_info:
        run_safe(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout_seconds=0.25,
        )
    assert exc_info.value.result.timed_out is True

    cancel = threading.Event()

    def _trigger_cancel() -> None:
        time.sleep(0.2)
        cancel.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    with pytest.raises(SubprocessCancelledError) as cancel_exc:
        run_safe(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout_seconds=10.0,
            cancel_event=cancel,
        )
    t.join(timeout=2.0)
    assert cancel_exc.value.result.cancelled is True


def test_subprocess_memory_limit_terminates_process() -> None:
    with pytest.raises(SubprocessMemoryLimitError) as mem_exc:
        run_safe(
            [
                sys.executable,
                "-c",
                "import time; buf = bytearray(80 * 1024 * 1024); time.sleep(5)",
            ],
            timeout_seconds=10.0,
            max_memory_bytes=20 * 1024 * 1024,
        )
    assert mem_exc.value.result.memory_exceeded is True


# ---------------------------------------------------------------------------
# 4. Archive safety (zip-slip, symlinks, zip bombs, nested depth)
# ---------------------------------------------------------------------------


def test_zip_slip_rejected_before_extraction(tmp_path: Path) -> None:
    malicious_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(malicious_zip, "w") as zf:
        zf.writestr("../../pwned.txt", "evil")

    out_dir = tmp_path / "out"
    with pytest.raises(ZipSlipError):
        safe_extract_archive(malicious_zip, out_dir)
    assert not (tmp_path / "pwned.txt").exists()


def test_tar_slip_and_symlink_escape_rejected(tmp_path: Path) -> None:
    slip_tar = tmp_path / "slip.tar"
    with tarfile.open(slip_tar, "w") as tf:
        info = tarfile.TarInfo("../outside.txt")
        payload = b"evil"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    with pytest.raises(ZipSlipError):
        safe_extract_archive(slip_tar, tmp_path / "out1")

    sym_tar = tmp_path / "sym.tar"
    with tarfile.open(sym_tar, "w") as tf:
        sym = tarfile.TarInfo("escape_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    with pytest.raises(ArchiveSymlinkError):
        safe_extract_archive(sym_tar, tmp_path / "out2")


def test_zip_symlink_entry_rejected(tmp_path: Path) -> None:
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("evil_link")
        zi.create_system = 3  # Unix
        zi.external_attr = 0o120777 << 16  # S_IFLNK
        zf.writestr(zi, "/etc/passwd")

    with pytest.raises(ArchiveSymlinkError):
        safe_extract_archive(sym_zip, tmp_path / "out")


def test_zip_bomb_high_ratio_and_forged_header_rejected(tmp_path: Path) -> None:
    # 1) Standard high-ratio zip bomb (2 MiB zeros -> ~2 KiB compressed, ratio ~1000:1)
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))

    limits = ArchiveLimits(max_compression_ratio=50.0, min_size_for_ratio_bytes=16 * 1024)
    report = inspect_archive(bomb_zip, limits=limits)
    assert report.is_safe is False
    with pytest.raises(ZipBombError):
        safe_extract_archive(bomb_zip, tmp_path / "out_bomb", limits=limits)

    # 2) Forged compress_size header (claims 1.5 MiB compressed so entry ratio looks < 2:1,
    # while archive on disk is ~2 KiB -> caught by overall ratio / live stream check)
    raw_cs = bytearray(bomb_zip.read_bytes())
    struct.pack_into("<I", raw_cs, 18, 1_500_000)
    cd_idx = raw_cs.index(b"PK\x01\x02")
    struct.pack_into("<I", raw_cs, cd_idx + 20, 1_500_000)
    forged_cs_zip = tmp_path / "forged_compress_size.zip"
    forged_cs_zip.write_bytes(bytes(raw_cs))

    out_forged_cs = tmp_path / "out_forged_cs"
    with pytest.raises(ZipBombError):
        safe_extract_archive(forged_cs_zip, out_forged_cs, limits=limits)
    assert not (out_forged_cs / "zeros.bin").exists()

    # 3) Tampered file_size header causing CRC mismatch -> raises ArchiveSecurityError & cleans partial
    raw = bytearray(bomb_zip.read_bytes())
    struct.pack_into("<I", raw, 22, 16)
    cd_idx = raw.index(b"PK\x01\x02")
    struct.pack_into("<I", raw, cd_idx + 24, 16)
    forged_zip = tmp_path / "forged_bomb.zip"
    forged_zip.write_bytes(bytes(raw))

    strict_limits = ArchiveLimits(
        max_total_bytes=512 * 1024,
        max_single_file_bytes=512 * 1024,
        max_compression_ratio=50.0,
    )
    out_forged = tmp_path / "out_forged"
    from security import ArchiveSecurityError

    with pytest.raises(ArchiveSecurityError):
        safe_extract_archive(forged_zip, out_forged, limits=strict_limits)
    assert not (out_forged / "zeros.bin").exists()


def test_gzip_bomb_and_file_count_limit(tmp_path: Path) -> None:
    gz_bomb = tmp_path / "bomb.txt.gz"
    with gzip.open(gz_bomb, "wb") as gf:
        gf.write(b"\x00" * (1024 * 1024))

    with pytest.raises(ZipBombError):
        safe_extract_archive(
            gz_bomb,
            tmp_path / "out_gz",
            limits=ArchiveLimits(max_compression_ratio=50.0),
        )

    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(15):
            zf.writestr(f"f_{i}.txt", "ok")

    with pytest.raises(ArchiveFileCountLimitError):
        safe_extract_archive(many_zip, tmp_path / "out_many", limits=ArchiveLimits(max_files=10))


def test_nested_archive_depth_limit(tmp_path: Path) -> None:
    # Build depth-3 nested zip: outer -> mid.zip -> inner.zip -> leaf.txt
    buf_inner = io.BytesIO()
    with zipfile.ZipFile(buf_inner, "w") as zf:
        zf.writestr("leaf.txt", "deep")

    buf_mid = io.BytesIO()
    with zipfile.ZipFile(buf_mid, "w") as zf:
        zf.writestr("inner.zip", buf_inner.getvalue())

    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("mid.zip", buf_mid.getvalue())

    with pytest.raises(ArchiveDepthLimitError):
        safe_extract_archive(
            outer,
            tmp_path / "out_nested",
            limits=ArchiveLimits(max_nesting_depth=1),
            extract_nested=True,
        )

    # Allowed when max_nesting_depth=2
    extracted = safe_extract_archive(
        outer,
        tmp_path / "out_nested_ok",
        limits=ArchiveLimits(max_nesting_depth=2),
        extract_nested=True,
    )
    assert any(p.name == "leaf.txt" for p in extracted)


# ---------------------------------------------------------------------------
# 5. Temp isolation, original-file immutability, retention & zero-trace wipe
# ---------------------------------------------------------------------------


def test_temp_isolation_preserves_original_file_immutability(tmp_path: Path) -> None:
    orig_dir = tmp_path / "originals"
    orig_dir.mkdir()
    orig_file = orig_dir / "document.txt"
    orig_content = b"Immutable original bytes 1234567890"
    orig_file.write_bytes(orig_content)
    orig_hash = hashlib.sha256(orig_content).hexdigest()
    orig_stat_before = orig_file.stat()

    mgr = TempIsolationManager(tmp_path / "jobs", retention_seconds=0.0)
    dest_file = tmp_path / "converted" / "document_out.txt"

    with mgr.create_job_workspace(job_id="job-1") as ws:
        staged = ws.stage_input(orig_file)
        assert staged != orig_file
        assert staged.parent == ws.input_dir
        assert staged.read_bytes() == orig_content

        # Refuses overwriting original input file
        out_staged = ws.get_output_path("document_out.txt")
        out_staged.write_bytes(b"converted content")
        with pytest.raises(TempIsolationError):
            ws.export_output(out_staged, orig_file, overwrite=True)

        exported = ws.export_output(out_staged, dest_file)
        assert exported.read_bytes() == b"converted content"
        assert ws.verify_originals_untouched() is True
        ws_root = ws.root_dir

    # Workspace auto-cleaned when retention_seconds == 0
    assert not ws_root.exists()
    # Original remains completely untouched
    assert orig_file.read_bytes() == orig_content
    assert hashlib.sha256(orig_file.read_bytes()).hexdigest() == orig_hash
    assert orig_file.stat().st_mtime_ns == orig_stat_before.st_mtime_ns


def test_retention_and_secure_wipe(tmp_path: Path) -> None:
    mgr = TempIsolationManager(tmp_path / "retained_jobs", retention_seconds=60.0)
    with mgr.create_job_workspace(job_id="retained") as ws:
        (ws.work_dir / "temp.bin").write_bytes(b"secret temp data" * 100)
        ws_root = ws.root_dir

    # Still retained right after exit
    assert ws_root.exists()
    assert mgr.cleanup_expired(now=time.time()) == 0
    assert ws_root.exists()

    # Expired when future time is passed
    assert mgr.cleanup_expired(now=time.time() + 120.0) == 1
    assert not ws_root.exists()

    # Zero-trace wipe on read-only file and directory (never follows symlinks)
    wipe_dir = tmp_path / "wipe_target"
    wipe_dir.mkdir()
    ro_file = wipe_dir / "sensitive.key"
    ro_file.write_bytes(b"TOP_SECRET_MATERIAL")
    os.chmod(ro_file, 0o444)

    secure_wipe_file(ro_file, passes=2)
    assert not ro_file.exists()

    (wipe_dir / "nested").mkdir()
    (wipe_dir / "nested" / "a.txt").write_bytes(b"abc")
    secure_wipe_directory(wipe_dir, passes=1)
    assert not wipe_dir.exists()


# ---------------------------------------------------------------------------
# 6. Dangerous files: pickle RCE, macros, PDF JS/Launch, XXE & SVG scripts
# ---------------------------------------------------------------------------


def test_pickle_rce_detected_without_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = tmp_path / "PWNED_CANARY.txt"

    class ExploitPayload:
        def __reduce__(self):  # type: ignore[no-untyped-def]
            # Would execute os.system / create canary if pickle.loads were ever called
            return (os.system, (f"echo pwned > {canary}",))

    evil_pickle_bytes = pickle.dumps(ExploitPayload(), protocol=4)
    evil_file = tmp_path / "model.pkl"
    evil_file.write_bytes(evil_pickle_bytes)

    def _forbid_pickle_load(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pickle.load/loads MUST NEVER BE CALLED!")

    monkeypatch.setattr(pickle, "load", _forbid_pickle_load)
    monkeypatch.setattr(pickle, "loads", _forbid_pickle_load)

    report = inspect_dangerous_file(evil_file)
    assert report.is_dangerous is True
    assert report.risk_level == RiskLevel.CRITICAL
    assert report.blocked_by_default is True
    assert any(f.category == "untrusted_serialization" for f in report.findings)
    assert not canary.exists()

    with pytest.raises(UntrustedSerializationError):
        inspect_dangerous_file(evil_file, raise_on_dangerous=True)
    assert not canary.exists()


def test_yaml_unsafe_tag_and_marshal_detection() -> None:
    yaml_evil = b"cmd: !!python/object/apply:os.system ['calc.exe']\n"
    rep = inspect_dangerous_bytes(yaml_evil, filename="config.yaml")
    assert rep.risk_level == RiskLevel.CRITICAL
    assert any(f.category == "untrusted_serialization" for f in rep.findings)

    rep_pyc = inspect_dangerous_bytes(b"\x00\x00\r\n" + b"\x00" * 16, filename="evil.pyc")
    assert rep_pyc.risk_level == RiskLevel.HIGH


def test_macro_detection_ooxml_odf_and_ole2(tmp_path: Path) -> None:
    # Disguised .docx containing vbaProject.bin
    disguised_docx = tmp_path / "disguised.docx"
    with zipfile.ZipFile(disguised_docx, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types><Override PartName='/word/vbaProject.bin'/></Types>")
        zf.writestr("word/document.xml", "<w:document/>")
        zf.writestr("word/vbaProject.bin", b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1fakevba")

    with pytest.raises(MacroDetectedError):
        inspect_dangerous_file(disguised_docx, raise_on_dangerous=True)

    # ODF macro script
    odf_macro = tmp_path / "macro.odt"
    with zipfile.ZipFile(odf_macro, "w") as zf:
        zf.writestr("content.xml", "<office:document-content/>")
        zf.writestr("Basic/Standard/Module1.xba", "<script:module>MsgBox 1</script:module>")

    rep_odf = inspect_dangerous_file(odf_macro)
    assert rep_odf.risk_level == RiskLevel.HIGH
    assert any(f.category == "macro" for f in rep_odf.findings)

    # Minimal OLE2 compound file with a directory entry named "VBA"
    ole_header = bytearray(512 * 3)
    ole_header[0:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    struct.pack_into("<H", ole_header, 0x1E, 9)  # sector size 512
    struct.pack_into("<I", ole_header, 0x30, 1)  # first dir sector = 1
    struct.pack_into("<109I", ole_header, 0x4C, *([0xFFFFFFFE] + [0xFFFFFFFF] * 108))
    # FAT sector 0 -> sector index 0 at offset 512
    struct.pack_into("<I", ole_header, 512 + 4, 0xFFFFFFFE)
    # Dir sector 1 at offset 1024: entry 0 = "VBA" in UTF-16LE
    vba_utf16 = "VBA\x00".encode("utf-16-le")
    dir_off = 1024
    ole_header[dir_off : dir_off + len(vba_utf16)] = vba_utf16
    struct.pack_into("<H", ole_header, dir_off + 64, len(vba_utf16))
    ole_header[dir_off + 66] = 1  # storage

    rep_ole = inspect_dangerous_bytes(bytes(ole_header), filename="legacy.doc")
    assert rep_ole.risk_level == RiskLevel.HIGH
    assert any(f.category == "macro" for f in rep_ole.findings)


def test_pdf_javascript_launch_and_hex_obfuscation_detection() -> None:
    pdf_js = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog /OpenAction << /S /JavaScript /JS (app.alert(1)) >> >>\nendobj\n%%EOF"
    with pytest.raises(DangerousPDFActionError):
        inspect_dangerous_bytes(pdf_js, filename="evil.pdf", raise_on_dangerous=True)

    # Hex-obfuscated /J#61vaScript and /L#61unch
    pdf_obf = b"%PDF-1.7\n1 0 obj\n<< /S /J#61vaScript /Next << /S /L#61unch /F (cmd.exe) >> >>\nendobj\n%%EOF"
    rep = inspect_dangerous_bytes(pdf_obf, filename="obf.pdf")
    assert rep.risk_level == RiskLevel.CRITICAL
    titles = {f.title for f in rep.findings}
    assert "PDF JavaScript Action Detected" in titles
    assert "PDF Launch Action Detected" in titles


def test_xxe_and_billion_laughs_rejected() -> None:
    xxe_payload = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>\n'
        b"<root>&xxe;</root>"
    )
    with pytest.raises(XXEDetectedError):
        parse_xml_safely(xxe_payload)
    with pytest.raises(XXEDetectedError):
        inspect_dangerous_bytes(xxe_payload, filename="evil.xml", raise_on_dangerous=True)

    billion_laughs = (
        b'<?xml version="1.0"?>'
        b"<!DOCTYPE lolz ["
        b'<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b"]><lolz>&lol2;</lolz>"
    )
    with pytest.raises(XXEDetectedError):
        parse_xml_safely(billion_laughs)


def test_svg_script_event_handler_and_javascript_uri_rejected() -> None:
    svg_script = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    with pytest.raises(DangerousSVGError):
        inspect_dangerous_bytes(svg_script, filename="bad.svg", raise_on_dangerous=True)

    svg_events = (
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="fetch(\'http://evil\')">'
        b'<a href="javascript:alert(1)"><rect width="10" height="10"/></a>'
        b"</svg>"
    )
    rep = inspect_dangerous_bytes(svg_events, filename="events.svg")
    assert rep.risk_level == RiskLevel.CRITICAL
    assert any("Event Handler" in f.title for f in rep.findings)
    assert any("Executable URI" in f.title for f in rep.findings)


def test_benign_files_report_safe(tmp_path: Path) -> None:
    benign_svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><circle cx="5" cy="5" r="4"/></svg>'
    assert inspect_dangerous_bytes(benign_svg, filename="clean.svg").risk_level == RiskLevel.SAFE
    root = parse_xml_safely(benign_svg)
    assert root.tag.endswith("svg")

    benign_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n%%EOF"
    assert inspect_dangerous_bytes(benign_pdf, filename="clean.pdf").risk_level == RiskLevel.SAFE

    benign_docx = tmp_path / "clean.docx"
    with zipfile.ZipFile(benign_docx, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document><w:body><w:p/></w:body></w:document>")
    assert inspect_dangerous_file(benign_docx).risk_level == RiskLevel.SAFE
