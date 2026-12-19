"""Queue & Batch Panel with live progress bars, pause/resume/cancel/retry, and naming template preview."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.jobs import JobManager
from core.models import CollisionPolicy, ConversionJob, ConversionOptions, ConversionResult, ConversionStatus
from core.naming import render_output_stem
from ui.themes import ThemeManager
from ui.widgets import SectionCard, StatCard, StatusBadge


class QueuePanel(QWidget):
    """Live conversion queue monitor and batch control center."""

    _job_event_signal = Signal(str, str, object)  # job_id, event_type, ConversionJob
    result_selected = Signal(ConversionResult)
    queue_changed = Signal()

    def __init__(
        self,
        job_manager: JobManager,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._job_manager = job_manager
        self._theme_manager = theme_manager
        self._row_by_job: dict[str, int] = {}

        self._job_event_signal.connect(self._handle_job_event)
        self._job_manager.add_listener(self._on_job_manager_event)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(14)

        # Header + batch toolbar row
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Conversion Queue && Batch Monitor".replace("&&", "&"))
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Manage concurrent batch jobs, pause or cancel queued items, retry failures, and preview output filenames."
        )
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)
        root.addLayout(header)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.btn_pause_all = QPushButton("Pause Queue")
        self.btn_pause_all.clicked.connect(self._pause_queue)
        self.btn_resume_all = QPushButton("Resume Queue")
        self.btn_resume_all.setObjectName("PrimaryButton")
        self.btn_resume_all.clicked.connect(self._resume_queue)
        self.btn_retry_failed = QPushButton("Retry Failed")
        self.btn_retry_failed.clicked.connect(self._retry_all_failed)
        self.btn_cancel_all = QPushButton("Cancel All")
        self.btn_cancel_all.setObjectName("DangerButton")
        self.btn_cancel_all.clicked.connect(self._cancel_all)
        self.btn_clear_done = QPushButton("Clear Finished")
        self.btn_clear_done.clicked.connect(self._clear_finished)

        for b in (
            self.btn_pause_all,
            self.btn_resume_all,
            self.btn_retry_failed,
            self.btn_cancel_all,
            self.btn_clear_done,
        ):
            toolbar.addWidget(b)
        toolbar.addStretch(1)
        root.addLayout(toolbar)

        # Summary Stat Cards
        stats_row = QHBoxLayout()
        stats_row.setSpacing(10)
        self.stat_pending = StatCard("Pending", "0")
        self.stat_running = StatCard("Running", "0")
        self.stat_paused = StatCard("Paused", "0")
        self.stat_completed = StatCard("Completed", "0")
        self.stat_failed = StatCard("Failed / Cancelled", "0")
        for s in (
            self.stat_pending,
            self.stat_running,
            self.stat_paused,
            self.stat_completed,
            self.stat_failed,
        ):
            stats_row.addWidget(s)
        root.addLayout(stats_row)

        # Naming Template & Collision Preview Bar
        tpl_card = SectionCard("Output Naming Template & Collision Preview")
        tpl_row = QHBoxLayout()
        tpl_row.setSpacing(10)

        self.template_edit = QLineEdit("{stem}")
        self.template_edit.setToolTip(
            "Supported tokens: {stem}, {orig_ext}, {ext}, {date}, {time}, {counter}, {fidelity}, {objective}"
        )
        self.template_edit.textChanged.connect(self._update_naming_preview)

        self.collision_combo = QComboBox()
        for pol in CollisionPolicy:
            self.collision_combo.addItem(pol.value.capitalize(), pol.value)
        self.collision_combo.currentIndexChanged.connect(self._update_naming_preview)

        self.preview_label = QLabel("Preview: document.pdf")
        self.preview_label.setObjectName("SecondaryText")
        self.preview_label.setMinimumWidth(220)

        tpl_row.addWidget(QLabel("Template:"))
        tpl_row.addWidget(self.template_edit, 1)
        tpl_row.addWidget(QLabel("Collision:"))
        tpl_row.addWidget(self.collision_combo)
        tpl_row.addWidget(self.preview_label)
        tpl_card.body_layout.addLayout(tpl_row)
        root.addWidget(tpl_card)

        # Jobs Table
        self.jobs_table = QTableWidget(0, 7)
        self.jobs_table = QTableWidget(0, 7)
        self.jobs_table.setHorizontalHeaderLabels(
            ["Source File", "Target", "Status", "Progress", "Message", "Output Preview", "Actions"]
        )
        self.jobs_table.verticalHeader().setVisible(False)
        self.jobs_table.verticalHeader().setDefaultSectionSize(34)
        self.jobs_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.jobs_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.jobs_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.jobs_table.setColumnWidth(2, 105)
        self.jobs_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.jobs_table.setColumnWidth(3, 105)
        self.jobs_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.jobs_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.jobs_table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.jobs_table.setColumnWidth(6, 155)
        self.jobs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.jobs_table.setAlternatingRowColors(True)
        root.addWidget(self.jobs_table, 1)

        self.refresh_all()

    def _on_job_manager_event(self, job_id: str, event_type: str, job: ConversionJob) -> None:
        # Marshal onto Qt GUI thread safely
        self._job_event_signal.emit(job_id, event_type, job)

    def _handle_job_event(self, job_id: str, _event_type: str, job: ConversionJob) -> None:
        if job_id not in self._row_by_job:
            self.refresh_all()
        else:
            self._update_row(self._row_by_job[job_id], job)
            self._update_stats()
        self.queue_changed.emit()

    def set_naming_preview_defaults(self, template: str, policy: CollisionPolicy) -> None:
        self.template_edit.setText(template or "{stem}")
        idx = self.collision_combo.findData(policy.value)
        if idx >= 0:
            self.collision_combo.setCurrentIndex(idx)
        self._update_naming_preview()

    def _update_naming_preview(self) -> None:
        jobs = self._job_manager.list_jobs()
        sample_src = jobs[0].source_path if jobs else Path("sample_document.docx")
        sample_ext = jobs[0].target_ext if jobs else "pdf"
        pol_raw = self.collision_combo.currentData() or CollisionPolicy.RENAME.value
        pol = CollisionPolicy(str(pol_raw))
        opts = ConversionOptions(
            naming_template=self.template_edit.text().strip() or "{stem}",
            collision_policy=pol,
        )
        stem = render_output_stem(sample_src, sample_ext, opts)
        self.preview_label.setText(f"Preview: {stem}.{sample_ext} ({pol.value})")

    def refresh_all(self) -> None:
        jobs = self._job_manager.list_jobs()
        self._row_by_job.clear()
        self.jobs_table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            self._row_by_job[job.job_id] = row
            self._populate_row(row, job)
        self._update_stats()
        self._update_naming_preview()

    def _populate_row(self, row: int, job: ConversionJob) -> None:
        self.jobs_table.setItem(row, 0, QTableWidgetItem(job.source_path.name))
        self.jobs_table.setItem(row, 1, QTableWidgetItem(f".{job.target_ext}"))

        status_badge = StatusBadge(job.status, self._theme_manager, parent=self.jobs_table)
        self.jobs_table.setCellWidget(row, 2, status_badge)

        pbar = QProgressBar(self.jobs_table)
        pbar.setRange(0, 100)
        pbar.setValue(int(max(0.0, min(1.0, job.progress)) * 100))
        self.jobs_table.setCellWidget(row, 3, pbar)

        self.jobs_table.setItem(row, 4, QTableWidgetItem(job.status_message))

        stem = render_output_stem(job.source_path, job.target_ext, job.options)
        out_name = job.result.output_path.name if (job.result and job.result.output_path) else f"{stem}.{job.target_ext}"
        self.jobs_table.setItem(row, 5, QTableWidgetItem(out_name))

        actions = QWidget(self.jobs_table)
        act_layout = QHBoxLayout(actions)
        act_layout.setContentsMargins(2, 2, 2, 2)
        act_layout.setSpacing(4)

        btn_pause = QPushButton("Pause", parent=actions)
        btn_pause.setObjectName("RowActionButton")
        btn_pause.setVisible(job.status == ConversionStatus.PENDING)
        btn_pause.clicked.connect(lambda _c=False, jid=job.job_id: self._pause_job(jid))

        btn_resume = QPushButton("Resume", parent=actions)
        btn_resume.setObjectName("RowActionButton")
        btn_resume.setVisible(job.status == ConversionStatus.PAUSED)
        btn_resume.clicked.connect(lambda _c=False, jid=job.job_id: self._resume_job(jid))

        btn_cancel = QPushButton("Cancel", parent=actions)
        btn_cancel.setObjectName("RowActionButton")
        btn_cancel.setVisible(
            job.status in {ConversionStatus.PENDING, ConversionStatus.RUNNING, ConversionStatus.PAUSED}
        )
        btn_cancel.clicked.connect(lambda _c=False, jid=job.job_id: self._cancel_job(jid))

        btn_retry = QPushButton("Retry", parent=actions)
        btn_retry.setObjectName("RowActionButton")
        btn_retry.setVisible(
            job.status in {ConversionStatus.FAILED, ConversionStatus.CANCELLED}
        )
        btn_retry.clicked.connect(lambda _c=False, jid=job.job_id: self._retry_job(jid))

        btn_result = QPushButton("Report", parent=actions)
        btn_result.setObjectName("RowActionButton")
        btn_result.setVisible(job.result is not None)
        btn_result.clicked.connect(lambda _c=False, jid=job.job_id: self._view_job_result(jid))

        for b in (btn_pause, btn_resume, btn_cancel, btn_retry, btn_result):
            act_layout.addWidget(b)
        self.jobs_table.setCellWidget(row, 6, actions)

    def _update_row(self, row: int, job: ConversionJob) -> None:
        if row < 0 or row >= self.jobs_table.rowCount():
            return
        badge = self.jobs_table.cellWidget(row, 2)
        if isinstance(badge, StatusBadge):
            badge.set_status(job.status)
        pbar = self.jobs_table.cellWidget(row, 3)
        if isinstance(pbar, QProgressBar):
            pbar.setValue(int(max(0.0, min(1.0, job.progress)) * 100))
        msg_item = self.jobs_table.item(row, 4)
        if msg_item is not None:
            msg_item.setText(job.status_message)
        if job.result and job.result.output_path:
            out_item = self.jobs_table.item(row, 5)
            if out_item is not None:
                out_item.setText(job.result.output_path.name)
        # Rebuild row action buttons on state transition
        self._populate_row(row, job)

    def _update_stats(self) -> None:
        jobs = self._job_manager.list_jobs()
        self.stat_pending.set_value(str(sum(1 for j in jobs if j.status == ConversionStatus.PENDING)))
        self.stat_running.set_value(str(sum(1 for j in jobs if j.status == ConversionStatus.RUNNING)))
        self.stat_paused.set_value(str(sum(1 for j in jobs if j.status == ConversionStatus.PAUSED)))
        self.stat_completed.set_value(str(sum(1 for j in jobs if j.status == ConversionStatus.COMPLETED)))
        self.stat_failed.set_value(
            str(sum(1 for j in jobs if j.status in {ConversionStatus.FAILED, ConversionStatus.CANCELLED}))
        )

    def _pause_queue(self) -> None:
        self._job_manager.pause_queue()
        self.refresh_all()

    def _resume_queue(self) -> None:
        self._job_manager.resume_queue()
        self.refresh_all()

    def _pause_job(self, job_id: str) -> None:
        self._job_manager.pause_job(job_id)
        self.refresh_all()

    def _resume_job(self, job_id: str) -> None:
        self._job_manager.resume_job(job_id)
        self.refresh_all()

    def _cancel_job(self, job_id: str) -> None:
        self._job_manager.cancel_job(job_id)
        self.refresh_all()

    def _retry_job(self, job_id: str) -> None:
        self._job_manager.retry_job(job_id)
        self.refresh_all()

    def _retry_all_failed(self) -> None:
        for job in self._job_manager.list_jobs():
            if job.status in {ConversionStatus.FAILED, ConversionStatus.CANCELLED}:
                self._job_manager.retry_job(job.job_id)
        self.refresh_all()

    def _cancel_all(self) -> None:
        self._job_manager.cancel_all()
        self.refresh_all()

    def _clear_finished(self) -> None:
        self._job_manager.clear_finished()
        self.refresh_all()
        self.queue_changed.emit()

    def _view_job_result(self, job_id: str) -> None:
        job = self._job_manager.get_job(job_id)
        if job and job.result is not None:
            self.result_selected.emit(job.result)
