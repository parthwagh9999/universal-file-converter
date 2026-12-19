"""End-to-end workflow, batch queue, collision, naming, watch-folder, history, and report tests."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from adapters.base import BaseAdapter, ProgressCallback
from app.config import AppConfig
from core.history import HistoryStore
from core.identifier import compute_sha256
from core.jobs import JobManager
from core.models import (
    CollisionPolicy,
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    ConversionStatus,
    FidelityLevel,
    FormatCategory,
    FormatSpec,
)
from core.naming import render_output_stem, resolve_output_path
from core.orchestrator import ConversionOrchestrator
from core.preferences import VALID_THEMES, PreferencesManager
from core.presets import PresetManager
from core.watch import WatchFolderManager, WatchFolderRule


class _SlowCopyAdapter(BaseAdapter):
    """Deterministic adapter for testing queue pause/cancel/retry/batch mechanics."""

    name = "test.slow_copy"
    display_name = "Test Slow Copy"

    def __init__(self, delay_sec: float = 0.05, fail_first: bool = False) -> None:
        self.delay_sec = delay_sec
        self.fail_first = fail_first
        self._attempts = 0

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(extension="txt", name="Text", category=FormatCategory.DOCUMENT),
            FormatSpec(extension="md", name="Markdown", category=FormatCategory.DOCUMENT),
        ]

    def get_routes(self) -> list[ConversionRoute]:
        return [
            ConversionRoute(
                source_ext="txt",
                target_ext="md",
                adapter_name=self.name,
                engine_name="test-engine",
                fidelity=FidelityLevel.LOSSLESS,
            )
        ]

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        self._attempts += 1
        if self.fail_first and self._attempts == 1:
            return ConversionResult(
                success=False,
                status=ConversionStatus.FAILED,
                source_path=source_path,
                error_message="Simulated transient failure",
            )
        if progress_cb:
            progress_cb(0.5, "Working")
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        if cancel_event and cancel_event.is_set():
            return ConversionResult(
                success=False,
                status=ConversionStatus.CANCELLED,
                source_path=source_path,
                error_message="Cancelled",
            )
        content = source_path.read_text(encoding="utf-8")
        target_path.write_text(content, encoding="utf-8")
        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            adapter_name=self.name,
            engine_name=route.engine_name,
            fidelity=route.fidelity,
        )


def _isolated_orchestrator(tmp_path: Path, auto_discover: bool = False) -> ConversionOrchestrator:
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return ConversionOrchestrator(config=cfg, auto_discover=auto_discover)


def test_naming_templates_and_collision_policies(tmp_path: Path) -> None:
    src = tmp_path / "report:draft?.txt"
    # Create valid source file
    src = tmp_path / "report_draft.txt"
    src.write_text("hello", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    opts = ConversionOptions(naming_template="{stem}_{orig_ext}_to_{ext}_{fidelity}")
    stem = render_output_stem(src, "md", opts, fidelity=FidelityLevel.HIGH_FIDELITY)
    assert stem == "report_draft_txt_to_md_high_fidelity"

    # Existing destination tests all 4 CollisionPolicy values
    existing = out_dir / "report_draft.md"
    existing.write_text("old", encoding="utf-8")

    # RENAME
    p_rename, skip = resolve_output_path(src, out_dir, "md", ConversionOptions(collision_policy=CollisionPolicy.RENAME))
    assert skip is None
    assert p_rename == (out_dir / "report_draft (1).md").resolve()

    # OVERWRITE
    p_over, skip = resolve_output_path(src, out_dir, "md", ConversionOptions(collision_policy=CollisionPolicy.OVERWRITE))
    assert skip is None
    assert p_over == existing.resolve()

    # SKIP
    p_skip, skip_reason = resolve_output_path(src, out_dir, "md", ConversionOptions(collision_policy=CollisionPolicy.SKIP))
    assert p_skip is None
    assert skip_reason is not None and "Skipped" in skip_reason

    # FAIL
    with pytest.raises(FileExistsError):
        resolve_output_path(src, out_dir, "md", ConversionOptions(collision_policy=CollisionPolicy.FAIL))

    # Even under OVERWRITE, source file itself must NEVER be overwritten!
    p_same, _ = resolve_output_path(src, tmp_path, "txt", ConversionOptions(collision_policy=CollisionPolicy.OVERWRITE))
    assert p_same != src.resolve()
    assert "(1)" in p_same.name


def test_orchestrator_immutability_preflight_and_reports(tmp_path: Path) -> None:
    orch = _isolated_orchestrator(tmp_path, auto_discover=False)
    orch.registry.register_adapter(_SlowCopyAdapter(delay_sec=0.0))

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src = src_dir / "notes.txt"
    src.write_text("Immutable source text\nLine 2\n", encoding="utf-8")
    before_sha = compute_sha256(src)
    before_mtime = src.stat().st_mtime_ns

    out_dir = tmp_path / "out"
    preflight = orch.preflight(src, "md", out_dir)
    assert preflight.can_proceed is True
    assert preflight.requires_confirmation is False
    pf_text = preflight.to_text()
    assert "notes.txt" in pf_text
    assert preflight.to_dict()["target_ext"] == "md"

    result = orch.convert(src, "md", out_dir, job_id="job-immut")
    assert result.success is True
    assert result.status == ConversionStatus.COMPLETED
    assert result.output_path is not None and result.output_path.is_file()
    assert result.verification is not None and result.verification.passed is True

    # Source file untouched
    assert compute_sha256(src) == before_sha
    assert src.stat().st_mtime_ns == before_mtime

    # Human & JSON reports
    human = result.to_human_report()
    assert "COMPLETED" in human
    assert result.output_sha256 in human
    payload = json.loads(json.dumps(result.to_dict()))
    assert payload["success"] is True
    assert payload["source_sha256"] == before_sha


def test_batch_queue_pause_cancel_retry_and_history_persistence(tmp_path: Path) -> None:
    orch = _isolated_orchestrator(tmp_path, auto_discover=False)
    adapter = _SlowCopyAdapter(delay_sec=0.05, fail_first=True)
    orch.registry.register_adapter(adapter)

    src_dir = tmp_path / "batch_in"
    src_dir.mkdir()
    files = []
    for idx in range(4):
        p = src_dir / f"doc_{idx}.txt"
        p.write_text(f"Content {idx}", encoding="utf-8")
        files.append(p)

    out_dir = tmp_path / "batch_out"
    jm = JobManager(orch, max_workers=2)
    events: list[tuple[str, str]] = []
    jm.add_listener(lambda jid, ev, job: events.append((jid, ev)))

    try:
        # 1. Pause queue, submit job, cancel one while paused, then resume
        jm.pause_queue()
        paused_job = jm.submit(files[0], "md", out_dir)
        cancelled_job = jm.submit(files[1], "md", out_dir)
        time.sleep(0.15)
        jm.cancel_job(cancelled_job.job_id)
        jm.resume_queue()
        jm.wait_all(timeout=10)

        assert jm.get_job(cancelled_job.job_id).status == ConversionStatus.CANCELLED
        # First actual run failed due to fail_first=True; retry succeeds!
        first_res = jm.get_job(paused_job.job_id)
        if first_res.status == ConversionStatus.FAILED:
            retried = jm.retry_job(paused_job.job_id)
            assert retried is not None
            jm.wait_all(timeout=10)
            assert retried.status == ConversionStatus.COMPLETED

        # 2. Submit batch of remaining files
        batch = jm.submit_batch([(f, "md", out_dir, None) for f in files[2:]])
        jm.wait_all(timeout=10)
        assert all(j.status == ConversionStatus.COMPLETED for j in batch)
        assert len(events) > 0

        # 3. History persistence across new HistoryStore instance
        reopened = HistoryStore(orch.config.db_path)
        records = reopened.list_records(limit=50)
        assert len(records) >= 3
        completed_recs = reopened.list_records(status_filter="completed")
        assert len(completed_recs) >= 2
        searched = reopened.list_records(search="doc_2")
        assert len(searched) >= 1
        assert json.loads(searched[0].report_json)["target_ext"] == "md"

        cleared = reopened.clear_all()
        assert cleared >= 3
        assert reopened.list_records() == []
    finally:
        jm.shutdown(wait=True)


def test_watch_folder_disabled_by_default_and_loop_safe(tmp_path: Path) -> None:
    watch_cfg = tmp_path / "config" / "watch.json"
    watch_in = tmp_path / "watched"
    watch_out = watch_in / "converted"
    watch_in.mkdir(parents=True)
    watch_out.mkdir(parents=True)

    submitted: list[tuple[Path, str, Path]] = []

    def _submit(src: Path, target_ext: str, out_dir: Path, opts: ConversionOptions) -> None:
        submitted.append((src, target_ext, out_dir))

    mgr = WatchFolderManager(watch_cfg, submit_callback=_submit)
    assert mgr.is_enabled is False

    mgr.add_rule(
        WatchFolderRule(
            rule_id="rule-1",
            watch_dir=str(watch_in),
            output_dir=str(watch_out),
            target_ext="png",
            source_extensions=["jpg"],
            recursive=True,
            enabled=True,
        )
    )

    # Create valid source, partial temp file, and output-dir file
    valid_jpg = watch_in / "photo.jpg"
    valid_jpg.write_bytes(b"fakejpg")
    (watch_in / "download.part").write_bytes(b"partial")
    (watch_out / "already_converted.jpg").write_bytes(b"loop")

    count1 = mgr.scan_once()
    assert count1 == 1
    assert len(submitted) == 1
    assert submitted[0][0] == valid_jpg

    # Scanning again without changes submits 0 (idempotent)
    count2 = mgr.scan_once()
    assert count2 == 0

    # Reloading from disk preserves rules and disabled state
    mgr2 = WatchFolderManager(watch_cfg)
    assert mgr2.is_enabled is False
    assert len(mgr2.list_rules()) == 1


def test_preferences_and_presets_persistence(tmp_path: Path) -> None:
    prefs_path = tmp_path / "prefs.json"
    pm = PreferencesManager(prefs_path)
    assert pm.get().watch_folders_enabled is False
    assert pm.get().lossless_first is True

    pm.update(theme="Night", performance_profile="Max", max_workers=3)
    pm2 = PreferencesManager(prefs_path)
    loaded = pm2.get()
    assert loaded.theme == "Night"
    assert loaded.performance_profile == "Max"
    assert loaded.effective_workers() == 3

    # Invalid theme falls back safely
    pm2.update(theme="NonExistentTheme")
    assert pm2.get().theme in VALID_THEMES

    presets = PresetManager(tmp_path / "presets.json")
    assert len(presets.list_presets()) >= 5


def test_recent_timestamps_by_default_and_optional_preserve(tmp_path: Path) -> None:
    import os
    from datetime import datetime, timezone

    from core.preferences import UserPreferences

    assert ConversionOptions().preserve_timestamps is False
    assert UserPreferences().preserve_timestamps is False

    orch = _isolated_orchestrator(tmp_path, auto_discover=False)
    orch.registry.register_adapter(_SlowCopyAdapter(delay_sec=0.0))

    src = tmp_path / "old_dated.txt"
    src.write_text("Old source content\n", encoding="utf-8")
    old_epoch = datetime(2015, 6, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(src, (old_epoch, old_epoch))

    out_dir = tmp_path / "out_ts"
    now_before = time.time() - 5.0

    # 1. Default conversion uses current timestamps (not 2015)
    res_default = orch.convert(src, "md", out_dir)
    assert res_default.success is True and res_default.output_path is not None
    st_def = res_default.output_path.stat()
    assert st_def.st_mtime >= now_before
    assert st_def.st_ctime >= now_before

    # 2. Same-format copy with default options also gets fresh timestamps
    res_same = orch.convert(src, "txt", out_dir)
    assert res_same.success is True and res_same.output_path is not None
    st_same = res_same.output_path.stat()
    assert st_same.st_mtime >= now_before
    assert st_same.st_ctime >= now_before

    # 3. Opting into preserve_timestamps=True keeps original 2015 mtime
    res_pres = orch.convert(
        src,
        "md",
        out_dir / "preserved",
        options=ConversionOptions(preserve_timestamps=True),
    )
    assert res_pres.success is True and res_pres.output_path is not None
    assert abs(res_pres.output_path.stat().st_mtime - old_epoch) < 2.0


def test_engine_manager_shared_caches_probes_and_resolves_scoop_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.engine_manager as em_mod
    from core.engine_manager import EngineManager, _resolve_windows_shim

    EngineManager.clear_cache()
    probe_calls: list[str] = []
    orig_probe = em_mod._probe_executable_version

    def _counting_probe(exe: Path, version_args: list[str]) -> str | None:
        probe_calls.append(str(exe))
        return orig_probe(exe, version_args)

    monkeypatch.setattr(em_mod, "_probe_executable_version", _counting_probe)

    try:
        m1 = EngineManager.shared()
        count_after_first = len(probe_calls)
        assert count_after_first >= 1

        # Subsequent shared() / EngineManager() calls must NOT re-spawn probes
        m2 = EngineManager.shared()
        m3 = EngineManager()
        assert m1 is m2
        assert len(probe_calls) == count_after_first
        assert m3.get_all_statuses().keys() == m1.get_all_statuses().keys()
    finally:
        EngineManager.clear_cache()

    import sys

    # Scoop .shim resolution returns real underlying .exe (Windows-only behavior)
    shim_dir = tmp_path / "shims"
    real_dir = tmp_path / "apps" / "tool" / "current"
    shim_dir.mkdir(parents=True)
    real_dir.mkdir(parents=True)
    shim_exe = shim_dir / "mytool.exe"
    real_exe = real_dir / "mytool.exe"
    shim_exe.write_bytes(b"MZshim")
    real_exe.write_bytes(b"MZreal")
    (shim_dir / "mytool.shim").write_text(f'path = "{real_exe}"\nargs = \n', encoding="utf-8")

    if sys.platform == "win32":
        assert _resolve_windows_shim(shim_exe) == real_exe.resolve()
    else:
        assert _resolve_windows_shim(shim_exe) == shim_exe

    # On this system, 7z should resolve directly to the real 7z.exe, not scoop\shims\7z.exe
    sevenz = EngineManager.shared().get_executable("7z")
    if sevenz is not None:
        assert "scoop\\shims" not in str(sevenz).lower()


def test_app_main_freeze_support_and_single_instance_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect
    import uuid
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication
    import app.main as app_main

    src_text = inspect.getsource(app_main)
    assert "multiprocessing.freeze_support()" in src_text

    name1 = app_main.single_instance_server_name()
    name2 = app_main.single_instance_server_name()
    assert name1 == name2 and len(name1) > 8

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert app_main._single_instance_enabled() is False

    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    monkeypatch.delenv("UFC_ALLOW_MULTIPLE", raising=False)
    assert app_main._single_instance_enabled() is True
    monkeypatch.setenv("UFC_ALLOW_MULTIPLE", "1")
    assert app_main._single_instance_enabled() is False
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    # Verify QLocalServer + try_activate_existing_instance
    _ = QApplication.instance() or QApplication([])
    sock_name = f"ufc-test-{uuid.uuid4().hex[:8]}"
    assert app_main.try_activate_existing_instance(sock_name) is False

    server = QLocalServer()
    assert server.listen(sock_name)
    try:
        assert app_main.try_activate_existing_instance(sock_name) is True
    finally:
        server.close()
