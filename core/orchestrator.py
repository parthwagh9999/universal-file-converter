"""End-to-end conversion orchestrator and unified platform service container."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from adapters.base import ProgressCallback
from app.config import AppConfig
from core.engine_manager import EngineManager
from core.graph import ConversionGraph
from core.history import HistoryStore
from core.identifier import FileIdentifier, compute_sha256
from core.models import (
    ConversionOptions,
    ConversionPlan,
    ConversionResult,
    ConversionStatus,
    EngineStatus,
    FidelityLevel,
    FileInspection,
    FontMissingAction,
    PreflightReport,
)
from core.naming import resolve_output_path
from core.planner import ConversionPlanner, TargetRecommendation
from core.preferences import PreferencesManager
from core.preflight import PreflightChecker
from core.presets import PresetManager
from core.registry import AdapterRegistry
from core.verifier import OutputVerifier
from core.watch import WatchFolderManager

logger = logging.getLogger("ufc.orchestrator")


@contextmanager
def _isolated_work_dir(temp_root: Path) -> Iterator[Path]:
    """Allocate a per-job isolated temp directory via security.temp_isolation."""
    try:
        from security.temp_isolation import TempIsolationManager  # type: ignore

        mgr = TempIsolationManager(base_temp_dir=temp_root)
        with mgr.create_job_workspace() as ws:
            yield Path(ws.work_dir)
        return
    except ImportError:
        pass

    temp_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="ufc_job_", dir=str(temp_root)))
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _touch_current_timestamps(path: Path) -> None:
    """Ensure a newly produced file has fresh current creation and modification timestamps."""
    if not path.exists():
        return
    try:
        os.utime(path, None)
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            class _FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            kernel32 = ctypes.windll.kernel32
            ft = _FILETIME()
            kernel32.GetSystemTimeAsFileTime(ctypes.byref(ft))
            # FILE_WRITE_ATTRIBUTES = 0x0100, FILE_SHARE_READ|WRITE|DELETE = 7, OPEN_EXISTING = 3
            handle = kernel32.CreateFileW(
                str(path),
                0x0100,
                0x00000007,
                None,
                3,
                0x02000000,
                None,
            )
            if handle not in (0, -1, ctypes.c_void_p(-1).value):
                try:
                    kernel32.SetFileTime(handle, ctypes.byref(ft), ctypes.byref(ft), ctypes.byref(ft))
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass


class ConversionOrchestrator:
    """Coordinates discovery, inspection, planning, preflight, execution, and verification."""

    def __init__(
        self,
        config: AppConfig | None = None,
        auto_discover: bool = True,
    ) -> None:
        self.config = config or AppConfig()
        self.config.ensure_dirs()

        self.engine_manager = EngineManager.shared()
        self.registry = AdapterRegistry()
        if auto_discover:
            self.registry.discover_adapters("adapters")

        self.graph = ConversionGraph(self.registry)
        self.planner = ConversionPlanner(self.registry, self.graph)
        self.identifier = FileIdentifier(self.registry)
        self.preflight_checker = PreflightChecker(self.registry, self.planner, self.identifier)
        self.verifier = OutputVerifier(self.registry, self.identifier)
        self.history = HistoryStore(self.config.db_path)
        self.preferences = PreferencesManager(self.config.preferences_path)
        self.presets = PresetManager(self.config.presets_path)
        self.watch_manager = WatchFolderManager(self.config.watch_folders_path)

        # Enforce configured retention on startup
        retention = self.preferences.get().history_retention_days
        if retention > 0:
            try:
                self.history.prune_older_than(retention)
            except Exception:
                pass

    def get_engine_statuses(self, refresh: bool = False) -> dict[str, EngineStatus]:
        if refresh:
            return self.engine_manager.refresh()
        return self.engine_manager.get_all_statuses()

    def inspect_file(self, path: Path) -> FileInspection:
        return self.identifier.inspect(Path(path))

    def recommend_targets(
        self,
        source_ext: str,
        objective,
        limit: int = 8,
    ) -> list[TargetRecommendation]:
        return self.planner.recommend_targets(
            source_ext=source_ext,
            objective=objective,
            engine_statuses=self.get_engine_statuses(),
            limit=limit,
        )

    def plan(
        self,
        source_ext: str,
        target_ext: str,
        options: ConversionOptions | None = None,
    ) -> ConversionPlan:
        opts = options or ConversionOptions()
        return self.planner.plan(
            source_ext=source_ext,
            target_ext=target_ext,
            options=opts,
            engine_statuses=self.get_engine_statuses(),
        )

    def preflight(
        self,
        source_path: Path,
        target_ext: str,
        output_dir: Path,
        options: ConversionOptions | None = None,
        inspection: FileInspection | None = None,
    ) -> PreflightReport:
        opts = options or ConversionOptions()
        return self.preflight_checker.analyze(
            source_path=Path(source_path),
            target_ext=target_ext,
            output_dir=Path(output_dir),
            options=opts,
            engine_statuses=self.get_engine_statuses(),
            inspection=inspection,
        )

    def convert(
        self,
        source_path: Path,
        target_ext: str,
        output_dir: Path,
        options: ConversionOptions | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        job_id: str = "direct",
        record_history: bool = True,
    ) -> ConversionResult:
        """Execute a complete, isolated, verified conversion pipeline."""
        start_time = time.perf_counter()
        src = Path(source_path)
        out_dir = Path(output_dir)
        opts = options or ConversionOptions()
        target_canon = self.registry.resolve_extension(target_ext)

        def _emit(pct: float, msg: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(max(0.0, min(1.0, pct)), msg)
                except Exception:
                    pass

        if cancel_event is not None and cancel_event.is_set():
            return self._finalize_result(
                ConversionResult(
                    success=False,
                    status=ConversionStatus.CANCELLED,
                    source_path=src,
                    target_ext=target_canon,
                    error_message="Conversion cancelled before start.",
                ),
                job_id=job_id,
                record_history=record_history,
            )

        _emit(0.05, "Inspecting source file...")
        inspection = self.identifier.inspect(src)
        src_ext = inspection.detected_extension or inspection.declared_extension or src.suffix.lower().lstrip(".")
        src_size = inspection.file_size_bytes
        src_sha = inspection.sha256

        _emit(0.12, "Running preflight analysis...")
        preflight = self.preflight(src, target_canon, out_dir, opts, inspection=inspection)

        # Handle explicit EXPORT_ORIGINAL font decision
        if opts.font_missing_action == FontMissingAction.EXPORT_ORIGINAL:
            dest, skip_reason = resolve_output_path(
                src, out_dir, src.suffix.lower().lstrip(".") or src_ext, opts, FidelityLevel.LOSSLESS
            )
            if dest is None:
                return self._finalize_result(
                    ConversionResult(
                        success=True,
                        status=ConversionStatus.SKIPPED,
                        source_path=src,
                        source_ext=src_ext,
                        target_ext=target_canon,
                        fidelity=FidelityLevel.LOSSLESS,
                        source_size_bytes=src_size,
                        source_sha256=src_sha,
                        inspection=inspection,
                        preflight=preflight,
                        warnings=[skip_reason or "Skipped existing destination."],
                    ),
                    job_id=job_id,
                    record_history=record_history,
                )
            if opts.preserve_timestamps:
                shutil.copy2(src, dest)
            else:
                shutil.copyfile(src, dest)
                _touch_current_timestamps(dest)
            return self._finalize_result(
                ConversionResult(
                    success=True,
                    status=ConversionStatus.COMPLETED,
                    source_path=src,
                    output_path=dest,
                    source_ext=src_ext,
                    target_ext=src.suffix.lower().lstrip("."),
                    adapter_name="core.copy",
                    engine_name="python-stdlib",
                    fidelity=FidelityLevel.LOSSLESS,
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    output_size_bytes=dest.stat().st_size,
                    source_sha256=src_sha,
                    output_sha256=compute_sha256(dest),
                    inspection=inspection,
                    preflight=preflight,
                    warnings=["Exported untouched original file per font-missing policy."],
                ),
                job_id=job_id,
                record_history=record_history,
            )

        if not preflight.can_proceed or preflight.plan is None:
            err_msgs = [i.message for i in preflight.issues if i.severity in ("error", "blocking")]
            return self._finalize_result(
                ConversionResult(
                    success=False,
                    status=ConversionStatus.FAILED,
                    source_path=src,
                    source_ext=src_ext,
                    target_ext=target_canon,
                    fidelity=preflight.fidelity,
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    source_sha256=src_sha,
                    inspection=inspection,
                    preflight=preflight,
                    warnings=list(preflight.warnings),
                    error_message="; ".join(err_msgs) or "Preflight blocked conversion.",
                ),
                job_id=job_id,
                record_history=record_history,
            )

        plan = preflight.plan
        try:
            dest_path, skip_reason = resolve_output_path(
                src, out_dir, target_canon, opts, fidelity=plan.overall_fidelity
            )
        except FileExistsError as exc:
            return self._finalize_result(
                ConversionResult(
                    success=False,
                    status=ConversionStatus.FAILED,
                    source_path=src,
                    source_ext=src_ext,
                    target_ext=target_canon,
                    fidelity=plan.overall_fidelity,
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    source_sha256=src_sha,
                    inspection=inspection,
                    preflight=preflight,
                    error_message=str(exc),
                ),
                job_id=job_id,
                record_history=record_history,
            )

        if dest_path is None:
            return self._finalize_result(
                ConversionResult(
                    success=True,
                    status=ConversionStatus.SKIPPED,
                    source_path=src,
                    source_ext=src_ext,
                    target_ext=target_canon,
                    fidelity=plan.overall_fidelity,
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    source_sha256=src_sha,
                    inspection=inspection,
                    preflight=preflight,
                    warnings=[skip_reason or "Destination exists; skipped."],
                ),
                job_id=job_id,
                record_history=record_history,
            )

        # Same-format identity copy when no transformation needed
        if not plan.steps and src_ext == target_canon:
            if opts.preserve_timestamps:
                shutil.copy2(src, dest_path)
            else:
                shutil.copyfile(src, dest_path)
                _touch_current_timestamps(dest_path)
            verification = self.verifier.verify(src, dest_path, target_canon, opts, plan, inspection)
            return self._finalize_result(
                ConversionResult(
                    success=verification.passed,
                    status=ConversionStatus.COMPLETED if verification.passed else ConversionStatus.FAILED,
                    source_path=src,
                    output_path=dest_path,
                    source_ext=src_ext,
                    target_ext=target_canon,
                    adapter_name="core.copy",
                    engine_name="python-stdlib",
                    fidelity=FidelityLevel.LOSSLESS,
                    route_steps=[src_ext],
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    output_size_bytes=dest_path.stat().st_size,
                    source_sha256=src_sha,
                    output_sha256=compute_sha256(dest_path),
                    inspection=inspection,
                    preflight=preflight,
                    verification=verification,
                ),
                job_id=job_id,
                record_history=record_history,
            )

        # Execute inside isolated per-job working directory
        all_warnings = list(preflight.warnings)
        additional_outputs: list[Path] = []
        last_adapter = ""
        last_engine = ""

        try:
            with _isolated_work_dir(self.config.temp_root) as work_dir:
                current_input = src
                num_steps = len(plan.steps)

                for idx, step in enumerate(plan.steps):
                    if cancel_event is not None and cancel_event.is_set():
                        return self._finalize_result(
                            ConversionResult(
                                success=False,
                                status=ConversionStatus.CANCELLED,
                                source_path=src,
                                source_ext=src_ext,
                                target_ext=target_canon,
                                fidelity=plan.overall_fidelity,
                                route_steps=plan.step_extensions,
                                duration_seconds=time.perf_counter() - start_time,
                                source_size_bytes=src_size,
                                source_sha256=src_sha,
                                inspection=inspection,
                                preflight=preflight,
                                warnings=all_warnings,
                                error_message="Conversion cancelled by user.",
                            ),
                            job_id=job_id,
                            record_history=record_history,
                        )

                    adapter = self.registry.get_adapter(step.adapter_name)
                    if adapter is None:
                        raise RuntimeError(f"Adapter '{step.adapter_name}' not found.")

                    is_final = idx == num_steps - 1
                    step_out = (
                        work_dir / f"final_output.{target_canon}"
                        if is_final
                        else work_dir / f"step_{idx}.{step.target_ext}"
                    )
                    step_work = work_dir / f"work_{idx}"
                    step_work.mkdir(parents=True, exist_ok=True)

                    base_pct = 0.15 + (0.70 * (idx / num_steps))
                    span_pct = 0.70 / num_steps

                    def _step_progress(p: float, msg: str, b=base_pct, s=span_pct) -> None:
                        _emit(b + max(0.0, min(1.0, p)) * s, msg)

                    _emit(base_pct, f"Converting .{step.source_ext} -> .{step.target_ext} via {step.engine_name}...")
                    step_res = adapter.convert(
                        source_path=current_input,
                        target_path=step_out,
                        route=step,
                        options=opts,
                        work_dir=step_work,
                        progress_cb=_step_progress,
                        cancel_event=cancel_event,
                    )

                    last_adapter = step.adapter_name
                    last_engine = step_res.engine_name or step.engine_name
                    for w in step_res.warnings:
                        if w not in all_warnings:
                            all_warnings.append(w)

                    if cancel_event is not None and cancel_event.is_set():
                        return self._finalize_result(
                            ConversionResult(
                                success=False,
                                status=ConversionStatus.CANCELLED,
                                source_path=src,
                                source_ext=src_ext,
                                target_ext=target_canon,
                                adapter_name=last_adapter,
                                engine_name=last_engine,
                                fidelity=plan.overall_fidelity,
                                route_steps=plan.step_extensions,
                                duration_seconds=time.perf_counter() - start_time,
                                source_size_bytes=src_size,
                                source_sha256=src_sha,
                                inspection=inspection,
                                preflight=preflight,
                                warnings=all_warnings,
                                error_message="Conversion cancelled.",
                            ),
                            job_id=job_id,
                            record_history=record_history,
                        )

                    if not step_res.success:
                        return self._finalize_result(
                            ConversionResult(
                                success=False,
                                status=ConversionStatus.FAILED,
                                source_path=src,
                                source_ext=src_ext,
                                target_ext=target_canon,
                                adapter_name=last_adapter,
                                engine_name=last_engine,
                                fidelity=plan.overall_fidelity,
                                route_steps=plan.step_extensions,
                                duration_seconds=time.perf_counter() - start_time,
                                source_size_bytes=src_size,
                                source_sha256=src_sha,
                                inspection=inspection,
                                preflight=preflight,
                                warnings=all_warnings,
                                error_message=step_res.error_message or f"Step {step.source_ext}->{step.target_ext} failed.",
                                error_traceback=step_res.error_traceback,
                            ),
                            job_id=job_id,
                            record_history=record_history,
                        )

                    actual_step_out = step_res.output_path or step_out
                    if not actual_step_out.exists():
                        raise FileNotFoundError(
                            f"Adapter '{step.adapter_name}' reported success but produced no file at {actual_step_out}"
                        )
                    current_input = actual_step_out

                    if is_final:
                        shutil.move(str(actual_step_out), str(dest_path))
                        for extra in step_res.additional_outputs:
                            if extra.exists():
                                extra_dest = dest_path.parent / extra.name
                                if extra_dest != dest_path:
                                    shutil.move(str(extra), str(extra_dest))
                                    additional_outputs.append(extra_dest)

                if dest_path.exists():
                    if opts.preserve_timestamps:
                        try:
                            st = src.stat()
                            os.utime(dest_path, ns=(st.st_atime_ns, st.st_mtime_ns))
                        except OSError:
                            pass
                    else:
                        _touch_current_timestamps(dest_path)
                        for extra_out in additional_outputs:
                            _touch_current_timestamps(extra_out)

                _emit(0.90, "Verifying converted output...")
                verification = self.verifier.verify(
                    source_path=src,
                    output_path=dest_path,
                    target_ext=target_canon,
                    options=opts,
                    plan=plan,
                    source_inspection=inspection,
                )
                for w in verification.warnings:
                    if w not in all_warnings:
                        all_warnings.append(w)

                out_size = dest_path.stat().st_size if dest_path.exists() else 0
                out_sha = (
                    verification.output_inspection.sha256
                    if verification.output_inspection and verification.output_inspection.sha256
                    else (compute_sha256(dest_path) if dest_path.exists() else "")
                )

                _emit(1.0, "Completed" if verification.passed else "Verification failed")
                return self._finalize_result(
                    ConversionResult(
                        success=verification.passed,
                        status=ConversionStatus.COMPLETED if verification.passed else ConversionStatus.FAILED,
                        source_path=src,
                        output_path=dest_path,
                        additional_outputs=additional_outputs,
                        source_ext=src_ext,
                        target_ext=target_canon,
                        adapter_name=last_adapter,
                        engine_name=last_engine,
                        fidelity=plan.overall_fidelity,
                        route_steps=plan.step_extensions,
                        duration_seconds=time.perf_counter() - start_time,
                        source_size_bytes=src_size,
                        output_size_bytes=out_size,
                        source_sha256=src_sha,
                        output_sha256=out_sha,
                        inspection=inspection,
                        preflight=preflight,
                        verification=verification,
                        warnings=all_warnings,
                        error_message=None if verification.passed else "; ".join(verification.errors),
                    ),
                    job_id=job_id,
                    record_history=record_history,
                )
        except Exception as exc:
            logger.exception("Conversion failed for %s -> .%s", src.name, target_canon)
            return self._finalize_result(
                ConversionResult(
                    success=False,
                    status=ConversionStatus.FAILED,
                    source_path=src,
                    source_ext=src_ext,
                    target_ext=target_canon,
                    adapter_name=last_adapter,
                    engine_name=last_engine,
                    fidelity=plan.overall_fidelity,
                    route_steps=plan.step_extensions,
                    duration_seconds=time.perf_counter() - start_time,
                    source_size_bytes=src_size,
                    source_sha256=src_sha,
                    inspection=inspection,
                    preflight=preflight,
                    warnings=all_warnings,
                    error_message=str(exc),
                    error_traceback=traceback.format_exc(),
                ),
                job_id=job_id,
                record_history=record_history,
            )

    def _finalize_result(
        self,
        result: ConversionResult,
        job_id: str,
        record_history: bool,
    ) -> ConversionResult:
        if record_history:
            try:
                self.history.record(job_id=job_id, result=result)
            except Exception as exc:
                logger.warning("Failed recording history: %s", exc)
        return result

    def export_diagnostic_bundle(self, destination_zip: Path) -> Path:
        """Export a privacy-safe local diagnostic ZIP (engines, coverage, config, logs)."""
        dest = Path(destination_zip)
        dest.parent.mkdir(parents=True, exist_ok=True)
        statuses = self.get_engine_statuses()
        coverage = self.registry.get_coverage_report(statuses)
        prefs = self.preferences.get()

        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "engines.json",
                json.dumps({k: v.to_dict() for k, v in statuses.items()}, indent=2, default=str),
            )
            zf.writestr("coverage.json", json.dumps(coverage, indent=2, default=str))
            zf.writestr(
                "preferences.json",
                json.dumps(
                    {
                        "theme": prefs.theme,
                        "performance_profile": prefs.performance_profile,
                        "effective_workers": prefs.effective_workers(),
                        "lossless_first": prefs.lossless_first,
                        "history_retention_days": prefs.history_retention_days,
                        "watch_folders_enabled": prefs.watch_folders_enabled,
                    },
                    indent=2,
                ),
            )
            log_file = self.config.logs_dir / "converter.log"
            if log_file.is_file():
                try:
                    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
                    zf.writestr("converter_tail.log", "\n".join(lines))
                except OSError:
                    pass
        return dest
