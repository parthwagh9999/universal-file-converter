"""Settings Panel: themes, performance profiles, defaults, watch-folder manager, and diagnostics."""

from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.jobs import JobManager
from core.models import CollisionPolicy, ConversionObjective
from core.orchestrator import ConversionOrchestrator
from core.preferences import VALID_PERFORMANCE_PROFILES
from core.watch import WatchFolderRule
from ui.themes import BUILTIN_THEMES, ThemeManager
from ui.widgets import SectionCard


class AddWatchRuleDialog(QDialog):
    """Modal dialog for creating a new watch-folder automation rule."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Watch-Folder Rule")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(8)

        watch_row = QHBoxLayout()
        self.watch_edit = QLineEdit()
        btn_watch = QPushButton("Browse...")
        btn_watch.clicked.connect(lambda: self._pick_dir(self.watch_edit))
        watch_row.addWidget(self.watch_edit, 1)
        watch_row.addWidget(btn_watch)

        out_row = QHBoxLayout()
        self.out_edit = QLineEdit()
        btn_out = QPushButton("Browse...")
        btn_out.clicked.connect(lambda: self._pick_dir(self.out_edit))
        out_row.addWidget(self.out_edit, 1)
        out_row.addWidget(btn_out)

        self.target_ext_edit = QLineEdit("pdf")
        self.source_exts_edit = QLineEdit()
        self.source_exts_edit.setPlaceholderText("Optional comma-separated (e.g. docx, png) or blank for any")
        self.recursive_chk = QCheckBox("Watch subfolders recursively")
        self.enabled_chk = QCheckBox("Enable rule immediately")
        self.enabled_chk.setChecked(True)

        self.objective_combo = QComboBox()
        for obj in ConversionObjective:
            self.objective_combo.addItem(obj.label, obj.value)

        self.naming_edit = QLineEdit("{stem}")
        self.collision_combo = QComboBox()
        for pol in CollisionPolicy:
            self.collision_combo.addItem(pol.value.capitalize(), pol.value)

        form.addRow("Watch Folder:", watch_row)
        form.addRow("Output Folder:", out_row)
        form.addRow("Target Extension:", self.target_ext_edit)
        form.addRow("Source Extensions:", self.source_exts_edit)
        form.addRow("Objective:", self.objective_combo)
        form.addRow("Naming Template:", self.naming_edit)
        form.addRow("Collision Policy:", self.collision_combo)
        form.addRow(self.recursive_chk)
        form.addRow(self.enabled_chk)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._validate_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _pick_dir(self, target: QLineEdit) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Directory")
        if d:
            target.setText(d)

    def _validate_accept(self) -> None:
        if not self.watch_edit.text().strip() or not self.out_edit.text().strip():
            QMessageBox.warning(self, "Missing Path", "Please specify both Watch Folder and Output Folder.")
            return
        if not self.target_ext_edit.text().strip():
            QMessageBox.warning(self, "Missing Target", "Please enter a target extension.")
            return
        self.accept()

    def build_rule(self) -> WatchFolderRule:
        exts = [
            e.strip().lower().lstrip(".")
            for e in self.source_exts_edit.text().split(",")
            if e.strip()
        ]
        return WatchFolderRule(
            rule_id=uuid.uuid4().hex[:8],
            watch_dir=self.watch_edit.text().strip(),
            output_dir=self.out_edit.text().strip(),
            target_ext=self.target_ext_edit.text().strip().lower().lstrip("."),
            source_extensions=exts,
            recursive=self.recursive_chk.isChecked(),
            enabled=self.enabled_chk.isChecked(),
            objective=self.objective_combo.currentData(),
            naming_template=self.naming_edit.text().strip() or "{stem}",
            collision_policy=self.collision_combo.currentData(),
        )


class SettingsPanel(QWidget):
    """Application preferences, theme switcher, performance tuning, watch folders, and diagnostics."""

    preferences_saved = Signal()

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        job_manager: JobManager,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._job_manager = job_manager
        self._theme_manager = theme_manager

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        # Header
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Settings & Automation")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Customize themes, worker parallelism, lossless-first defaults, watch folders, and diagnostics."
        )
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)

        self.btn_reset = QPushButton("Reset to Defaults")
        self.btn_reset.clicked.connect(self._reset_defaults)
        self.btn_save = QPushButton("Save Settings")
        self.btn_save.setObjectName("PrimaryButton")
        self.btn_save.clicked.connect(self.save_settings)
        header.addWidget(self.btn_reset)
        header.addWidget(self.btn_save)
        layout.addLayout(header)

        # 1. Appearance / Themes
        theme_card = SectionCard(
            "Appearance & Themes",
            "Choose from 6 complete built-in themes. Changes preview immediately and persist across restarts.",
        )
        theme_form = QFormLayout()
        self.theme_combo = QComboBox()
        self.theme_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.theme_combo.setMinimumContentsLength(22)
        for name in self._theme_manager.theme_names:
            spec = BUILTIN_THEMES[name]
            self.theme_combo.addItem(f"{spec.display_name} — {spec.description}", name)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_selected)
        theme_form.addRow("Active Theme:", self.theme_combo)

        # Quick theme swatch buttons
        swatch_row = QHBoxLayout()
        swatch_row.setSpacing(8)
        for name in self._theme_manager.theme_names:
            spec = BUILTIN_THEMES[name]
            btn = QPushButton(name)
            btn.setObjectName("ChipButton")
            btn.setToolTip(spec.description)
            btn.clicked.connect(lambda _c=False, n=name: self.select_theme(n))
            swatch_row.addWidget(btn)
        swatch_row.addStretch(1)
        theme_form.addRow("Quick Switch:", swatch_row)
        theme_card.body_layout.addLayout(theme_form)
        layout.addWidget(theme_card)

        # 2. Performance & Concurrency
        perf_card = SectionCard("Performance & Parallelism")
        perf_form = QFormLayout()
        self.profile_combo = QComboBox()
        self.profile_combo.addItems(list(VALID_PERFORMANCE_PROFILES))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(0, 64)
        self.workers_spin.setSpecialValueText("Auto (from profile)")
        self.max_size_spin = QSpinBox()
        self.max_size_spin.setRange(0, 100000)
        self.max_size_spin.setSpecialValueText("Unlimited (0 MB)")
        self.max_size_spin.setSuffix(" MB")
        perf_form.addRow("Performance Profile:", self.profile_combo)
        perf_form.addRow("Parallel Worker Limit:", self.workers_spin)
        perf_form.addRow("Max Input Size Guard:", self.max_size_spin)
        perf_card.body_layout.addLayout(perf_form)
        layout.addWidget(perf_card)

        # 3. Conversion & Naming Defaults
        def_card = SectionCard("Conversion, Lossless & Naming Defaults")
        def_form = QFormLayout()
        self.chk_lossless_first = QCheckBox("Lossless-first route selection by default")
        self.chk_confirm_lossy = QCheckBox("Show preflight confirmation dialog for lossy/partial routes")
        self.chk_preserve_ts = QCheckBox("Keep original file's old date/time (unchecked = use current date/time)")
        self.default_obj_combo = QComboBox()
        self.default_obj_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.default_obj_combo.setMinimumContentsLength(18)
        for obj in ConversionObjective:
            self.default_obj_combo.addItem(obj.label, obj.value)
        self.default_tpl_edit = QLineEdit()
        self.default_col_combo = QComboBox()
        for pol in CollisionPolicy:
            self.default_col_combo.addItem(pol.value.capitalize(), pol.value)
        self.chk_use_src_dir = QCheckBox("Use original file's folder as default output location")

        out_row = QHBoxLayout()
        self.default_out_edit = QLineEdit()
        btn_out_dir = QPushButton("Browse...")
        btn_out_dir.clicked.connect(self._browse_default_out)
        out_row.addWidget(self.default_out_edit, 1)
        out_row.addWidget(btn_out_dir)

        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(0, 3650)
        self.retention_spin.setSuffix(" days")

        def_form.addRow(self.chk_lossless_first)
        def_form.addRow(self.chk_confirm_lossy)
        def_form.addRow(self.chk_preserve_ts)
        def_form.addRow("Default Objective:", self.default_obj_combo)
        def_form.addRow("Default Naming Template:", self.default_tpl_edit)
        def_form.addRow("Default Collision Policy:", self.default_col_combo)
        def_form.addRow(self.chk_use_src_dir)
        def_form.addRow("Fallback Output Folder:", out_row)
        def_form.addRow("History Retention:", self.retention_spin)
        def_card.body_layout.addLayout(def_form)
        layout.addWidget(def_card)

        # 4. Watch-Folder Manager (disabled by default)
        watch_card = SectionCard(
            "Watch Folders (Disabled by Default)",
            "Automatically convert files placed into monitored folders. Off by default to avoid unexpected disk activity.",
        )
        self.chk_watch_enabled = QCheckBox("Enable Watch-Folder background monitoring")
        self.chk_watch_enabled.toggled.connect(self._on_watch_toggled)

        watch_btns = QHBoxLayout()
        self.btn_add_rule = QPushButton("Add Watch Rule...")
        self.btn_add_rule.clicked.connect(self._add_watch_rule)
        self.btn_remove_rule = QPushButton("Remove Selected Rule")
        self.btn_remove_rule.clicked.connect(self._remove_watch_rule)
        self.btn_scan_now = QPushButton("Scan Watch Folders Now")
        self.btn_scan_now.clicked.connect(self._scan_watch_now)
        watch_btns.addWidget(self.chk_watch_enabled)
        watch_btns.addStretch(1)
        watch_btns.addWidget(self.btn_add_rule)
        watch_btns.addWidget(self.btn_remove_rule)
        watch_btns.addWidget(self.btn_scan_now)
        watch_card.body_layout.addLayout(watch_btns)

        self.watch_table = QTableWidget(0, 5)
        self.watch_table.setHorizontalHeaderLabels(
            ["Rule ID", "Watch Folder", "Output Folder", "Target", "Recursive / Enabled"]
        )
        self.watch_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.watch_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.watch_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.watch_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.watch_table.setMinimumHeight(140)
        watch_card.body_layout.addWidget(self.watch_table)
        layout.addWidget(watch_card)

        # 5. Diagnostics
        diag_card = SectionCard(
            "Diagnostics & Local Maintenance",
            "Export a privacy-safe diagnostic bundle (engine versions, format coverage, preferences, sanitized logs).",
        )
        diag_row = QHBoxLayout()
        self.btn_export_diag = QPushButton("Export Diagnostic Bundle (.zip)...")
        self.btn_export_diag.clicked.connect(self._export_diagnostic_bundle)
        diag_row.addWidget(self.btn_export_diag)
        diag_row.addStretch(1)
        diag_card.body_layout.addLayout(diag_row)
        layout.addWidget(diag_card)

        layout.addStretch(1)
        self.load_from_preferences()

    def load_from_preferences(self) -> None:
        prefs = self._orchestrator.preferences.get()

        self.theme_combo.blockSignals(True)
        idx_t = self.theme_combo.findData(prefs.theme)
        if idx_t >= 0:
            self.theme_combo.setCurrentIndex(idx_t)
        self.theme_combo.blockSignals(False)

        idx_p = self.profile_combo.findText(prefs.performance_profile)
        if idx_p >= 0:
            self.profile_combo.setCurrentIndex(idx_p)
        self.workers_spin.setValue(prefs.max_workers)
        self.max_size_spin.setValue(prefs.max_file_size_mb)

        self.chk_lossless_first.setChecked(prefs.lossless_first)
        self.chk_confirm_lossy.setChecked(prefs.confirm_before_lossy)
        self.chk_preserve_ts.setChecked(prefs.preserve_timestamps)

        idx_obj = self.default_obj_combo.findData(prefs.default_objective)
        if idx_obj >= 0:
            self.default_obj_combo.setCurrentIndex(idx_obj)
        self.default_tpl_edit.setText(prefs.default_naming_template)
        idx_col = self.default_col_combo.findData(prefs.default_collision_policy)
        if idx_col >= 0:
            self.default_col_combo.setCurrentIndex(idx_col)
        self.chk_use_src_dir.setChecked(prefs.use_source_dir_for_output)
        self.default_out_edit.setText(prefs.default_output_dir)
        self.retention_spin.setValue(prefs.history_retention_days)

        self.chk_watch_enabled.blockSignals(True)
        self.chk_watch_enabled.setChecked(
            prefs.watch_folders_enabled and self._orchestrator.watch_manager.is_enabled
        )
        self.chk_watch_enabled.blockSignals(False)
        self._refresh_watch_table()

    def select_theme(self, name: str) -> None:
        idx = self.theme_combo.findData(name)
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)
        else:
            self._theme_manager.apply_theme(name)
            self._orchestrator.preferences.update(theme=name)

    def _on_theme_selected(self) -> None:
        name = self.theme_combo.currentData()
        if name:
            self._theme_manager.apply_theme(str(name))
            self._orchestrator.preferences.update(theme=str(name))

    def _browse_default_out(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose Fallback Output Directory")
        if d:
            self.default_out_edit.setText(d)

    def save_settings(self) -> None:
        theme_name = self.theme_combo.currentData() or "Dark"
        updated = self._orchestrator.preferences.update(
            theme=str(theme_name),
            performance_profile=self.profile_combo.currentText(),
            max_workers=self.workers_spin.value(),
            max_file_size_mb=self.max_size_spin.value(),
            lossless_first=self.chk_lossless_first.isChecked(),
            confirm_before_lossy=self.chk_confirm_lossy.isChecked(),
            preserve_timestamps=self.chk_preserve_ts.isChecked(),
            default_objective=self.default_obj_combo.currentData(),
            default_naming_template=self.default_tpl_edit.text().strip() or "{stem}",
            default_collision_policy=self.default_col_combo.currentData(),
            use_source_dir_for_output=self.chk_use_src_dir.isChecked(),
            default_output_dir=self.default_out_edit.text().strip(),
            history_retention_days=self.retention_spin.value(),
            watch_folders_enabled=self.chk_watch_enabled.isChecked(),
        )
        self._job_manager.set_max_workers(updated.effective_workers())
        self.preferences_saved.emit()
        QMessageBox.information(
            self,
            "Settings Saved",
            f"Preferences saved. Worker pool set to {updated.effective_workers()} thread(s).",
        )

    def _reset_defaults(self) -> None:
        self._orchestrator.preferences.update(
            theme="Dark",
            performance_profile="Balanced",
            max_workers=0,
            max_file_size_mb=0,
            lossless_first=True,
            confirm_before_lossy=True,
            preserve_timestamps=False,
            default_objective=ConversionObjective.PRESERVE_VISUAL.value,
            default_naming_template="{stem}",
            default_collision_policy=CollisionPolicy.RENAME.value,
            use_source_dir_for_output=True,
            default_output_dir="",
            history_retention_days=90,
            watch_folders_enabled=False,
        )
        self._orchestrator.watch_manager.set_enabled(False)
        self._theme_manager.apply_theme("Dark")
        self.load_from_preferences()
        self.preferences_saved.emit()

    def _refresh_watch_table(self) -> None:
        rules = self._orchestrator.watch_manager.list_rules()
        self.watch_table.setRowCount(len(rules))
        for row, rule in enumerate(rules):
            self.watch_table.setItem(row, 0, QTableWidgetItem(rule.rule_id))
            self.watch_table.setItem(row, 1, QTableWidgetItem(rule.watch_dir))
            self.watch_table.setItem(row, 2, QTableWidgetItem(rule.output_dir))
            self.watch_table.setItem(row, 3, QTableWidgetItem(f".{rule.target_ext}"))
            self.watch_table.setItem(
                row,
                4,
                QTableWidgetItem(
                    f"{'Recursive' if rule.recursive else 'Top-level'} / {'Enabled' if rule.enabled else 'Disabled'}"
                ),
            )

    def _on_watch_toggled(self, enabled: bool) -> None:
        self._orchestrator.watch_manager.set_enabled(enabled)
        self._orchestrator.preferences.update(watch_folders_enabled=enabled)

    def _add_watch_rule(self) -> None:
        dlg = AddWatchRuleDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            rule = dlg.build_rule()
            self._orchestrator.watch_manager.add_rule(rule)
            self._refresh_watch_table()

    def _remove_watch_rule(self) -> None:
        rows = self.watch_table.selectionModel().selectedRows()
        if not rows:
            return
        rule_id = self.watch_table.item(rows[0].row(), 0).text()
        self._orchestrator.watch_manager.remove_rule(rule_id)
        self._refresh_watch_table()

    def _scan_watch_now(self) -> None:
        count = self._orchestrator.watch_manager.scan_once()
        QMessageBox.information(
            self,
            "Watch-Folder Scan Complete",
            f"Submitted {count} new file(s) from enabled watch rules.",
        )

    def _export_diagnostic_bundle(self) -> None:
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Diagnostic Bundle",
            str(Path.home() / "ufc_diagnostics.zip"),
            "ZIP Archive (*.zip)",
        )
        if dest:
            out = self._orchestrator.export_diagnostic_bundle(Path(dest))
            QMessageBox.information(
                self,
                "Diagnostic Bundle Created",
                f"Privacy-safe diagnostic bundle written to:\n{out}",
            )
