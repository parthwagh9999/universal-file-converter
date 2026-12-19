"""Concurrent conversion job queue with pause, resume, cancel, retry, and resource limits."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from core.models import (
    ConversionJob,
    ConversionOptions,
    ConversionResult,
    ConversionStatus,
)
from core.orchestrator import ConversionOrchestrator

JobListener = Callable[[str, str, ConversionJob], None]


class JobManager:
    """Thread-pool job queue orchestrating batch and single conversions."""

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        max_workers: int | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        workers = max_workers or orchestrator.preferences.get().effective_workers()
        self._max_workers = max(1, int(workers))
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="ufc-worker")
        self._lock = threading.RLock()
        self._jobs: dict[str, ConversionJob] = {}
        self._futures: dict[str, Future[None]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._listeners: list[JobListener] = []
        self._queue_paused = threading.Event()
        self._queue_paused.set()  # set = running (not paused); clear = paused
        self._shutdown = False

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def set_max_workers(self, workers: int) -> None:
        workers = max(1, int(workers))
        with self._lock:
            if workers == self._max_workers:
                return
            self._max_workers = workers
            old_exec = self._executor
            self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ufc-worker")
            old_exec.shutdown(wait=False)

    def add_listener(self, listener: JobListener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: JobListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _notify(self, event_type: str, job: ConversionJob) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(job.job_id, event_type, job)
            except Exception:
                pass

    def submit(
        self,
        source_path: Path,
        target_ext: str,
        output_dir: Path,
        options: ConversionOptions | None = None,
        batch_id: str | None = None,
    ) -> ConversionJob:
        if self._shutdown:
            raise RuntimeError("JobManager has been shut down.")

        job_id = uuid.uuid4().hex[:12]
        job = ConversionJob(
            job_id=job_id,
            source_path=Path(source_path),
            target_ext=target_ext.lower().lstrip("."),
            output_dir=Path(output_dir),
            options=options or ConversionOptions(),
            status=ConversionStatus.PENDING,
            batch_id=batch_id,
        )
        cancel_ev = threading.Event()
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            future = self._executor.submit(self._run_job, job_id)
            self._futures[job_id] = future

        self._notify("queued", job)
        return job

    def submit_batch(
        self,
        items: Iterable[tuple[Path, str, Path, ConversionOptions | None]],
    ) -> list[ConversionJob]:
        batch_id = uuid.uuid4().hex[:8]
        return [
            self.submit(src, ext, out_dir, opts, batch_id=batch_id)
            for src, ext, out_dir, opts in items
        ]

    def _run_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancel_events.get(job_id)
        if job is None or cancel_ev is None:
            return

        # Wait if queue is paused
        while not self._queue_paused.is_set():
            if cancel_ev.is_set() or self._shutdown:
                with self._lock:
                    job.status = ConversionStatus.CANCELLED
                    job.status_message = "Cancelled while paused"
                    job.finished_at = datetime.now(timezone.utc)
                self._notify("cancelled", job)
                return
            if job.status != ConversionStatus.PAUSED:
                with self._lock:
                    job.status = ConversionStatus.PAUSED
                    job.status_message = "Paused"
                self._notify("paused", job)
            self._queue_paused.wait(timeout=0.2)

        # Also check individual job pause
        while job.status == ConversionStatus.PAUSED:
            if cancel_ev.is_set() or self._shutdown:
                with self._lock:
                    job.status = ConversionStatus.CANCELLED
                    job.status_message = "Cancelled"
                    job.finished_at = datetime.now(timezone.utc)
                self._notify("cancelled", job)
                return
            threading.Event().wait(0.1)

        if cancel_ev.is_set() or self._shutdown:
            with self._lock:
                job.status = ConversionStatus.CANCELLED
                job.status_message = "Cancelled"
                job.finished_at = datetime.now(timezone.utc)
            self._notify("cancelled", job)
            return

        with self._lock:
            job.status = ConversionStatus.RUNNING
            job.started_at = datetime.now(timezone.utc)
            job.status_message = "Starting..."
        self._notify("started", job)

        def _on_progress(pct: float, msg: str) -> None:
            with self._lock:
                job.progress = pct
                job.status_message = msg
            self._notify("progress", job)

        result: ConversionResult = self._orchestrator.convert(
            source_path=job.source_path,
            target_ext=job.target_ext,
            output_dir=job.output_dir,
            options=job.options,
            progress_cb=_on_progress,
            cancel_event=cancel_ev,
            job_id=job.job_id,
        )

        with self._lock:
            job.result = result
            job.status = result.status
            job.progress = 1.0 if result.status == ConversionStatus.COMPLETED else job.progress
            job.status_message = (
                "Completed"
                if result.status == ConversionStatus.COMPLETED
                else (result.error_message or result.status.value.capitalize())
            )
            job.finished_at = datetime.now(timezone.utc)

        self._notify("finished", job)

    def pause_queue(self) -> None:
        self._queue_paused.clear()

    def resume_queue(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                if job.status == ConversionStatus.PAUSED:
                    job.status = ConversionStatus.PENDING
                    job.status_message = "Queued"
        self._queue_paused.set()

    def pause_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status == ConversionStatus.PENDING:
                job.status = ConversionStatus.PAUSED
                job.status_message = "Paused"
                self._notify("paused", job)
                return True
        return False

    def resume_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status == ConversionStatus.PAUSED:
                job.status = ConversionStatus.PENDING
                job.status_message = "Queued"
                self._notify("resumed", job)
                return True
        return False

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            ev = self._cancel_events.get(job_id)
            fut = self._futures.get(job_id)
            if job is None:
                return False
            if ev is not None:
                ev.set()
            if fut is not None and fut.cancel():
                job.status = ConversionStatus.CANCELLED
                job.status_message = "Cancelled"
                job.finished_at = datetime.now(timezone.utc)
                self._notify("cancelled", job)
            return True

    def cancel_all(self) -> None:
        with self._lock:
            ids = list(self._jobs.keys())
        for jid in ids:
            self.cancel_job(jid)

    def retry_job(self, job_id: str) -> ConversionJob | None:
        with self._lock:
            old = self._jobs.get(job_id)
            if old is None:
                return None
            return self.submit(
                source_path=old.source_path,
                target_ext=old.target_ext,
                output_dir=old.output_dir,
                options=old.options,
                batch_id=old.batch_id,
            )

    def get_job(self, job_id: str) -> ConversionJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[ConversionJob]:
        with self._lock:
            return list(self._jobs.values())

    def clear_finished(self) -> int:
        terminal = {
            ConversionStatus.COMPLETED,
            ConversionStatus.FAILED,
            ConversionStatus.CANCELLED,
            ConversionStatus.SKIPPED,
        }
        removed = 0
        with self._lock:
            for jid in list(self._jobs.keys()):
                if self._jobs[jid].status in terminal:
                    del self._jobs[jid]
                    self._futures.pop(jid, None)
                    self._cancel_events.pop(jid, None)
                    removed += 1
        return removed

    def wait_all(self, timeout: float | None = None) -> None:
        with self._lock:
            futures = list(self._futures.values())
        for fut in futures:
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass

    def shutdown(self, wait: bool = True) -> None:
        self._shutdown = True
        self._queue_paused.set()
        self.cancel_all()
        self._executor.shutdown(wait=wait)
