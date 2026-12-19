"""Conversion History Panel with search, status filtering, retention pruning, clear-all, and JSON export."""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.models import HistoryRecord
from core.orchestrator import ConversionOrchestrator
from ui.themes import ThemeManager
from ui.widgets import SectionCard, format_bytes


class HistoryPanel(QWidget):
    """Local SQLite conversion history browser with retention and export controls."""

    reload_source_requested = Signal(Path)

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._theme_manager = theme_manager
        self._records: list[HistoryRecord] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(14)

        # Header
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Conversion History")
        title.setObjectName("PageTitle")
        subtitle = QLabel("Stored locally in SQLite (WAL mode). Zero cloud sync or telemetry.")
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)

        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.refresh_history)
        self.btn_export = QPushButton("Export All (JSON)")
        self.btn_export.clicked.connect(self._export_all_json)
        self.btn_clear = QPushButton("Clear All History")
        self.btn_clear.setObjectName("DangerButton")
        self.btn_clear.clicked.connect(self._clear_all)

        for b in (self.btn_refresh, self.btn_export, self.btn_clear):
            header.addWidget(b)
        root.addLayout(header)

        # Filter + Retention row
        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search by filename, path, or extension...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.refresh_history)

        self.status_combo = QComboBox()
        self.status_combo.addItems(["all", "completed", "failed", "cancelled", "skipped"])
        self.status_combo.currentIndexChanged.connect(self.refresh_history)

        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(0, 3650)
        self.retention_spin.setValue(self._orchestrator.preferences.get().history_retention_days)
        self.retention_spin.setSuffix(" days")
        self.retention_spin.setToolTip("0 disables automatic age pruning")
        self.btn_prune = QPushButton("Prune Older")
        self.btn_prune.clicked.connect(self._prune_old)

        bar.addWidget(self.search_edit, 2)
        bar.addWidget(QLabel("Status:"))
        bar.addWidget(self.status_combo)
        bar.addWidget(QLabel("Retention:"))
        bar.addWidget(self.retention_spin)
        bar.addWidget(self.btn_prune)
        root.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(splitter, 1)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["Timestamp (UTC)", "Source File", "Route", "Status", "Fidelity", "Engine", "Duration", "Sizes"]
        )
        self.table.verticalHeader().setVisible(False)
        for col_i in (0, 2, 3, 4, 5, 6, 7):
            self.table.horizontalHeader().setSectionResizeMode(col_i, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        splitter.addWidget(self.table)

        detail_card = SectionCard("Selected Record Report")
        self.btn_reload_src = QPushButton("Load Original File")
        self.btn_reload_src.setEnabled(False)
        self.btn_reload_src.clicked.connect(self._reload_selected_source)
        if detail_card.header_actions is not None:
            detail_card.header_actions.addWidget(self.btn_reload_src)

        self.detail_text = QPlainTextEdit()
        self.detail_text.setReadOnly(True)
        detail_card.body_layout.addWidget(self.detail_text)
        splitter.addWidget(detail_card)
        splitter.setSizes([380, 220])

        self.refresh_history()

    def refresh_history(self) -> None:
        status_filter = self.status_combo.currentText()
        search = self.search_edit.text().strip() or None
        self._records = self._orchestrator.history.list_records(
            limit=300,
            status_filter=status_filter,
            search=search,
        )
        self.table.setRowCount(len(self._records))
        for row, rec in enumerate(self._records):
            self.table.setItem(row, 0, QTableWidgetItem(rec.created_at[:19].replace("T", " ")))
            self.table.setItem(row, 1, QTableWidgetItem(Path(rec.source_path).name))
            self.table.setItem(row, 2, QTableWidgetItem(f".{rec.source_ext} → .{rec.target_ext}"))
            self.table.setItem(row, 3, QTableWidgetItem(rec.status.capitalize()))
            self.table.setItem(row, 4, QTableWidgetItem(rec.fidelity.replace("_", " ").title()))
            self.table.setItem(row, 5, QTableWidgetItem(rec.engine_name or "—"))
            self.table.setItem(row, 6, QTableWidgetItem(f"{rec.duration_seconds:.2f}s"))
            self.table.setItem(
                row,
                7,
                QTableWidgetItem(f"{format_bytes(rec.source_size_bytes)} → {format_bytes(rec.output_size_bytes)}"),
            )
        if self._records:
            self.table.selectRow(0)
        else:
            self.detail_text.setPlainText("No history records match the current filter.")
            self.btn_reload_src.setEnabled(False)

    def _on_selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            self.btn_reload_src.setEnabled(False)
            return
        idx = rows[0].row()
        if idx < 0 or idx >= len(self._records):
            return
        rec = self._records[idx]
        src = Path(rec.source_path)
        self.btn_reload_src.setEnabled(src.is_file())
        try:
            pretty_report = json.dumps(json.loads(rec.report_json or "{}"), indent=2)
        except Exception:
            pretty_report = rec.report_json or ""
        self.detail_text.setPlainText(
            f"Source: {rec.source_path}\nOutput: {rec.output_path or 'None'}\n"
            f"Warnings: {rec.warnings}\nError: {rec.error_message or 'None'}\n\n"
            f"Report JSON:\n{pretty_report}"
        )

    def _reload_selected_source(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        rec = self._records[rows[0].row()]
        p = Path(rec.source_path)
        if p.is_file():
            self.reload_source_requested.emit(p)

    def _prune_old(self) -> None:
        days = self.retention_spin.value()
        self._orchestrator.preferences.update(history_retention_days=days)
        if days <= 0:
            QMessageBox.information(self, "Retention Saved", "Automatic pruning disabled (0 days).")
            return
        removed = self._orchestrator.history.prune_older_than(days)
        self.refresh_history()
        QMessageBox.information(self, "History Pruned", f"Removed {removed} record(s) older than {days} days.")

    def _clear_all(self) -> None:
        ans = QMessageBox.question(
            self,
            "Clear All Conversion History",
            "Delete all locally stored conversion history records? Your converted files will NOT be touched.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            removed = self._orchestrator.history.clear_all()
            self.refresh_history()
            QMessageBox.information(self, "History Cleared", f"Cleared {removed} history record(s).")

    def _export_all_json(self) -> None:
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Full Conversion History",
            str(Path.home() / "conversion_history.json"),
            "JSON Files (*.json);;All Files (*)",
        )
        if dest:
            self._orchestrator.history.export_json(Path(dest))
            QMessageBox.information(self, "Exported", f"History exported to:\n{dest}")
