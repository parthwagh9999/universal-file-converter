"""Results & Reports Panel with direct file actions, verification checks, and JSON/text reports."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.models import ConversionResult, ConversionStatus, FidelityLevel
from ui.themes import ThemeManager
from ui.widgets import AlertBanner, ElidedPathLabel, FidelityBadge, SectionCard, StatusBadge, format_bytes


def _reveal_in_file_manager(path: Path) -> None:
    """Open the containing folder and highlight the file cleanly across OSes."""
    resolved = path.resolve()
    if sys.platform == "win32":
        if resolved.exists():
            subprocess.Popen(
                ["explorer", "/select,", str(resolved)],
                creationflags=0x08000000,
                shell=False,
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(resolved.parent)))
    elif sys.platform == "darwin":
        if resolved.exists():
            subprocess.Popen(["open", "-R", str(resolved)], shell=False)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(resolved.parent)))
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(resolved.parent)))


class ResultsPanel(QWidget):
    """Displays conversion outcomes, verification checks, warnings, and direct export/open actions."""

    back_requested = Signal()
    reset_requested = Signal()

    def __init__(
        self,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme_manager = theme_manager
        self._results: list[ConversionResult] = []
        self._current: ConversionResult | None = None
        self._last_save_dir: Path | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)
        self._layout = QVBoxLayout(container)
        self._layout.setContentsMargins(20, 20, 20, 20)
        self._layout.setSpacing(14)

        # Header
        header = QHBoxLayout()
        self.btn_back = QPushButton("← Back")
        self.btn_back.setToolTip("Return to previous screen (Alt+Left)")
        self.btn_back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.btn_back)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Results & Verification Reports")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Inspect post-conversion verification checks, access untouched originals, open outputs, and export reports."
        )
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)

        self.result_combo = QComboBox()
        self.result_combo.setMinimumWidth(180)
        self.result_combo.setMaximumWidth(280)
        self.result_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.result_combo.setMinimumContentsLength(16)
        self.result_combo.setToolTip("Select a completed or failed conversion result")
        self.result_combo.currentIndexChanged.connect(self._on_result_selected)
        header.addWidget(self.result_combo)

        self.btn_reset = QPushButton("↺ Reset")
        self.btn_reset.setToolTip("Clear loaded files and start a fresh conversion")
        self.btn_reset.clicked.connect(self.reset_requested.emit)
        header.addWidget(self.btn_reset)
        self._layout.addLayout(header)

        self.empty_banner = AlertBanner(
            "info",
            "No conversion results yet",
            "Run a conversion from the Convert or Queue screen to view verification checks and output actions here.",
        )
        self._layout.addWidget(self.empty_banner)

        self.status_banner = AlertBanner()
        self._layout.addWidget(self.status_banner)

        # Summary Card
        self.summary_card = SectionCard("Conversion Outcome")
        badge_row = QHBoxLayout()
        self.status_badge = StatusBadge(ConversionStatus.PENDING, theme_manager)
        self.fidelity_badge = FidelityBadge(FidelityLevel.UNSUPPORTED, theme_manager)
        self.verify_label = QLabel("Verification: —")
        self.verify_label.setStyleSheet("font-weight: 700;")
        badge_row.addWidget(self.status_badge)
        badge_row.addWidget(self.fidelity_badge)
        badge_row.addWidget(self.verify_label)
        badge_row.addStretch(1)
        self.summary_card.body_layout.addLayout(badge_row)

        # Comparison Header Strip
        comp_card = QFrame()
        comp_card.setObjectName("ComparisonCard")
        comp_layout = QHBoxLayout(comp_card)
        comp_layout.setContentsMargins(12, 10, 12, 10)
        comp_layout.setSpacing(12)
        self.lbl_comp_src = QLabel("Source: —")
        self.lbl_comp_src.setStyleSheet("font-weight: 600;")
        comp_arrow = QLabel("→")
        comp_arrow.setStyleSheet("font-size: 16px; font-weight: 700;")
        self.lbl_comp_dst = QLabel("Output: —")
        self.lbl_comp_dst.setStyleSheet("font-weight: 600;")
        self.lbl_comp_delta = QLabel("")
        self.lbl_comp_delta.setObjectName("ExtPill")
        comp_layout.addWidget(self.lbl_comp_src, 1)
        comp_layout.addWidget(comp_arrow)
        comp_layout.addWidget(self.lbl_comp_dst, 1)
        comp_layout.addWidget(self.lbl_comp_delta)
        self.summary_card.body_layout.addWidget(comp_card)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.lbl_source = ElidedPathLabel("—")
        self.lbl_output = ElidedPathLabel("—")
        self.lbl_route = QLabel("—")
        self.lbl_engine = QLabel("—")
        self.lbl_sizes = QLabel("—")
        self.lbl_duration = QLabel("—")
        for lbl in (
            self.lbl_route,
            self.lbl_engine,
            self.lbl_sizes,
            self.lbl_duration,
        ):
            lbl.setWordWrap(True)
            lbl.setMinimumWidth(0)
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        items = [
            ("Original File (untouched):", self.lbl_source, 0, 0),
            ("Converted Output:", self.lbl_output, 0, 2),
            ("Route:", self.lbl_route, 1, 0),
            ("Engine / Adapter:", self.lbl_engine, 1, 2),
            ("File Sizes:", self.lbl_sizes, 2, 0),
            ("Elapsed Time:", self.lbl_duration, 2, 2),
        ]
        for k, v, r, c in items:
            kl = QLabel(k)
            kl.setObjectName("MutedText")
            v.setStyleSheet("font-weight: 600;")
            grid.addWidget(kl, r, c)
            grid.addWidget(v, r, c + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.summary_card.body_layout.addLayout(grid)

        # Direct Action Buttons (all 7 required actions!)
        actions_row1 = QHBoxLayout()
        actions_row1.setSpacing(8)
        self.btn_open_orig_loc = QPushButton("Open Original Location")
        self.btn_open_orig_loc.setToolTip("Open the folder containing the untouched original file")
        self.btn_open_orig_loc.clicked.connect(self._open_original_location)

        self.btn_save_orig = QPushButton("Save/Copy Original (Untouched)")
        self.btn_save_orig.setToolTip("Copy the untouched original file to another location")
        self.btn_save_orig.clicked.connect(self._save_copy_original)

        self.btn_open_converted = QPushButton("Open Converted File")
        self.btn_open_converted.setObjectName("PrimaryButton")
        self.btn_open_converted.setToolTip("Open the converted output file with your default application")
        self.btn_open_converted.clicked.connect(self._open_converted_file)

        self.btn_save_converted = QPushButton("Save/Copy Converted File")
        self.btn_save_converted.setToolTip("Save a copy of the converted output file to a chosen path")
        self.btn_save_converted.clicked.connect(self._save_copy_converted)

        for b in (
            self.btn_open_orig_loc,
            self.btn_save_orig,
            self.btn_open_converted,
            self.btn_save_converted,
        ):
            actions_row1.addWidget(b)
        actions_row1.addStretch(1)
        self.summary_card.body_layout.addLayout(actions_row1)

        actions_row2 = QHBoxLayout()
        actions_row2.setSpacing(8)
        self.btn_view_report = QPushButton("View Human-Readable Report")
        self.btn_view_report.clicked.connect(lambda: self.tabs.setCurrentIndex(1))

        self.btn_export_json = QPushButton("Export JSON Report")
        self.btn_export_json.clicked.connect(self._export_json_report)

        self.btn_view_warnings = QPushButton("View Warnings")
        self.btn_view_warnings.clicked.connect(lambda: self.tabs.setCurrentIndex(2))

        for b in (self.btn_view_report, self.btn_export_json, self.btn_view_warnings):
            actions_row2.addWidget(b)
        actions_row2.addStretch(1)
        self.summary_card.body_layout.addLayout(actions_row2)

        self._layout.addWidget(self.summary_card)

        # Tabs: Verification Checks | Human-Readable Report | Warnings & Errors
        self.tabs = QTabWidget()
        self._layout.addWidget(self.tabs, 1)

        # Tab 0: Verification checks
        ver_widget = QWidget()
        ver_layout = QVBoxLayout(ver_widget)
        ver_layout.setContentsMargins(10, 10, 10, 10)
        self.checks_table = QTableWidget(0, 5)
        self.checks_table.setHorizontalHeaderLabels(
            ["Check", "Result", "Expected", "Actual", "Details"]
        )
        self.checks_table.verticalHeader().setVisible(False)
        self.checks_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.checks_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.checks_table.setAlternatingRowColors(True)
        self.checks_table.setMinimumHeight(200)
        ver_layout.addWidget(self.checks_table)
        self.tabs.addTab(ver_widget, "Verification Checks")

        # Tab 1: Human-Readable Report
        rep_widget = QWidget()
        rep_layout = QVBoxLayout(rep_widget)
        rep_layout.setContentsMargins(10, 10, 10, 10)
        self.human_report_edit = QPlainTextEdit()
        self.human_report_edit.setReadOnly(True)
        self.human_report_edit.setMinimumHeight(220)
        rep_layout.addWidget(self.human_report_edit)
        self.tabs.addTab(rep_widget, "Human-Readable Report")

        # Tab 2: Warnings & Errors
        warn_widget = QWidget()
        warn_layout = QVBoxLayout(warn_widget)
        warn_layout.setContentsMargins(10, 10, 10, 10)
        self.warnings_edit = QPlainTextEdit()
        self.warnings_edit.setReadOnly(True)
        self.warnings_edit.setMinimumHeight(220)
        warn_layout.addWidget(self.warnings_edit)
        self.tabs.addTab(warn_widget, "Warnings && Errors")

        self._set_has_result(False)

    def add_result(self, result: ConversionResult) -> None:
        self._results.insert(0, result)
        label = f"{result.source_path.name} → .{result.target_ext} ({result.status.value})"
        self.result_combo.blockSignals(True)
        self.result_combo.insertItem(0, label, 0)
        for i in range(self.result_combo.count()):
            self.result_combo.setItemData(i, i)
        self.result_combo.setCurrentIndex(0)
        self.result_combo.blockSignals(False)
        self.display_result(result)

    def display_result(self, result: ConversionResult) -> None:
        self._current = result
        self._set_has_result(True)

        self.status_badge.set_status(result.status)
        self.fidelity_badge.set_fidelity(result.fidelity)

        if result.success:
            self.status_banner.set_alert(
                "success",
                f"Conversion Completed: {result.source_path.name} → .{result.target_ext}",
                f"Output saved to {result.output_path}. Original file remains completely untouched.",
            )
        else:
            self.status_banner.set_alert(
                "error",
                f"Conversion {result.status.value.title()}: {result.source_path.name}",
                result.error_message or "See Warnings & Errors tab for diagnostic details.",
            )

        self.lbl_comp_src.setText(
            f"{result.source_path.name} ({format_bytes(result.source_size_bytes)})"
        )
        out_name = result.output_path.name if result.output_path else "None"
        self.lbl_comp_dst.setText(
            f"{out_name} ({format_bytes(result.output_size_bytes)})"
        )
        if result.source_size_bytes > 0 and result.output_size_bytes > 0:
            diff_pct = (
                (result.source_size_bytes - result.output_size_bytes) / result.source_size_bytes
            ) * 100.0
            if diff_pct >= 0:
                self.lbl_comp_delta.setText(f"{diff_pct:.0f}% smaller • {result.duration_seconds:.2f}s")
            else:
                self.lbl_comp_delta.setText(f"{abs(diff_pct):.0f}% larger • {result.duration_seconds:.2f}s")
        else:
            self.lbl_comp_delta.setText(f"{result.duration_seconds:.2f}s")

        self.lbl_source.set_full_text(str(result.source_path))
        self.lbl_output.set_full_text(str(result.output_path) if result.output_path else "—")
        self.lbl_route.setText(
            " → ".join(result.route_steps)
            if result.route_steps
            else f".{result.source_ext} → .{result.target_ext}"
        )
        self.lbl_engine.setText(f"{result.engine_name or '—'} ({result.adapter_name or '—'})")
        self.lbl_sizes.setText(
            f"{format_bytes(result.source_size_bytes)} → {format_bytes(result.output_size_bytes)}"
        )
        self.lbl_duration.setText(f"{result.duration_seconds:.3f} s")

        has_output = bool(result.output_path and result.output_path.exists())
        self.btn_open_converted.setEnabled(has_output)
        self.btn_save_converted.setEnabled(has_output)
        self.btn_open_orig_loc.setEnabled(result.source_path.exists() or result.source_path.parent.exists())
        self.btn_save_orig.setEnabled(result.source_path.exists())

        # Verification checks
        ver = result.verification
        if ver is not None:
            self.verify_label.setText(
                f"Verification: {'PASSED' if ver.passed else 'FAILED'} ({len(ver.checks)} checks)"
            )
            self.checks_table.setRowCount(len(ver.checks))
            for idx, chk in enumerate(ver.checks):
                self.checks_table.setItem(idx, 0, QTableWidgetItem(chk.name))
                self.checks_table.setItem(idx, 1, QTableWidgetItem("PASS" if chk.passed else "FAIL"))
                self.checks_table.setItem(idx, 2, QTableWidgetItem(str(chk.expected or "—")))
                self.checks_table.setItem(idx, 3, QTableWidgetItem(str(chk.actual or "—")))
                self.checks_table.setItem(idx, 4, QTableWidgetItem(chk.message))
        else:
            self.verify_label.setText("Verification: Not run")
            self.checks_table.setRowCount(0)

        # Human-readable report
        self.human_report_edit.setPlainText(result.to_human_report())

        # Warnings & errors
        warn_lines: list[str] = []
        if result.warnings:
            warn_lines.append("Warnings:")
            warn_lines.extend(f"  • {w}" for w in result.warnings)
        if result.verification and result.verification.warnings:
            warn_lines.append("\nVerification Warnings:")
            warn_lines.extend(f"  • {w}" for w in result.verification.warnings)
        if result.error_message:
            warn_lines.append(f"\nError:\n  {result.error_message}")
        if result.error_traceback:
            warn_lines.append(f"\nTraceback:\n{result.error_traceback}")
        self.warnings_edit.setPlainText(
            "\n".join(warn_lines) if warn_lines else "No warnings or errors reported for this job."
        )
        self.btn_view_warnings.setText(
            f"View Warnings ({len(result.warnings)})" if result.warnings else "View Warnings"
        )

    def _set_has_result(self, has: bool) -> None:
        self.empty_banner.setVisible(not has)
        self.status_banner.setVisible(has)
        self.summary_card.setVisible(has)
        self.tabs.setVisible(has)

    def _on_result_selected(self, idx: int) -> None:
        if 0 <= idx < len(self._results):
            self.display_result(self._results[idx])

    def _open_original_location(self) -> None:
        if self._current:
            _reveal_in_file_manager(self._current.source_path)

    def _save_copy_original(self) -> None:
        if not self._current or not self._current.source_path.exists():
            return
        src = self._current.source_path
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Save Copy of Untouched Original",
            str(src.parent / f"copy_{src.name}"),
        )
        if dest:
            shutil.copy2(src, dest)
            QMessageBox.information(self, "Original Copied", f"Untouched original copied to:\n{dest}")

    def _open_converted_file(self) -> None:
        if self._current and self._current.output_path and self._current.output_path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._current.output_path.resolve())))

    def _save_copy_converted(self) -> None:
        if not self._current or not self._current.output_path or not self._current.output_path.exists():
            return
        out = self._current.output_path
        start_dir = self._last_save_dir if (self._last_save_dir and self._last_save_dir.is_dir()) else out.parent
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Save / Copy Converted File",
            str(start_dir / out.name),
        )
        if dest:
            dest_path = Path(dest)
            self._last_save_dir = dest_path.parent
            # Use copyfile (not copy2) + touch current timestamp when saving fresh copies
            shutil.copyfile(out, dest_path)
            try:
                os.utime(dest_path, None)
            except OSError:
                pass
            QMessageBox.information(self, "Converted File Saved", f"Converted file saved to:\n{dest_path}")

    def _export_json_report(self) -> None:
        if not self._current:
            return
        default_name = f"{self._current.source_path.stem}_conversion_report.json"
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Conversion Report (JSON)",
            str(self._current.source_path.parent / default_name),
            "JSON Files (*.json);;All Files (*)",
        )
        if dest:
            Path(dest).write_text(
                json.dumps(self._current.to_dict(), indent=2, default=str),
                encoding="utf-8",
            )
            QMessageBox.information(self, "Report Exported", f"JSON report saved to:\n{dest}")
