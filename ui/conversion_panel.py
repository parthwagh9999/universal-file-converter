"""Conversion & Adaptive Advanced Options Panel, Preflight Warning Dialog, and Font Missing Dialog."""

from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.models import (
    CollisionPolicy,
    ConversionObjective,
    ConversionOptions,
    ConversionPlan,
    FidelityLevel,
    FileInspection,
    FontMissingAction,
    FormatCategory,
    PreflightReport,
    PresetConfig,
)
from core.naming import render_output_stem
from core.orchestrator import ConversionOrchestrator
from ui.themes import ThemeManager
from ui.widgets import AlertBanner, FidelityBadge, SectionCard


class PreflightWarningDialog(QDialog):
    """Shown ONLY when preflight detects unavoidable changes, lossy routes, or blocking issues."""

    def __init__(
        self,
        report: PreflightReport,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Preflight Fidelity & Safety Review")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        top_row = QHBoxLayout()
        hdr = QLabel(f"{report.source_path.name} → .{report.target_ext}")
        hdr.setObjectName("SectionTitle")
        badge = FidelityBadge(report.fidelity, theme_manager)
        top_row.addWidget(hdr, 1)
        top_row.addWidget(badge)
        layout.addLayout(top_row)

        if not report.can_proceed:
            banner = AlertBanner(
                "error",
                "Conversion Blocked",
                "One or more blocking preflight issues prevent conversion.",
            )
            layout.addWidget(banner)
        else:
            banner = AlertBanner(
                "warning",
                "Unavoidable Format Changes Detected",
                "Review the expected changes and warnings below before proceeding.",
            )
            layout.addWidget(banner)

        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText(report.to_text())
        details.setMinimumHeight(200)
        layout.addWidget(details)

        buttons = QDialogButtonBox()
        if report.can_proceed:
            proceed_btn = buttons.addButton("Proceed Anyway", QDialogButtonBox.ButtonRole.AcceptRole)
            proceed_btn.setObjectName("PrimaryButton")
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class FontMissingDialog(QDialog):
    """Explicit user decision dialog when document fonts are missing from the system."""

    def __init__(
        self,
        source_path: Path,
        missing_fonts: list[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Missing Document Fonts Detected")
        self.setMinimumWidth(520)
        self._source_path = source_path
        self.chosen_action: FontMissingAction = FontMissingAction.CANCEL
        self.custom_font_paths: list[Path] = []
        self.font_substitutions: dict[str, str] = {}

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        banner = AlertBanner(
            "warning",
            f"{len(missing_fonts)} Font(s) Not Installed Locally",
            f"File '{source_path.name}' references fonts not found on this system: {', '.join(missing_fonts)}.\n"
            "Universal File Converter never silently substitutes fonts. Choose how to proceed:",
        )
        layout.addWidget(banner)

        sub_row = QHBoxLayout()
        sub_row.addWidget(QLabel("Explicit substitute font (if substituting):"))
        self.substitute_edit = QLineEdit("Liberation Sans")
        self.substitute_edit.setToolTip("Font family name to substitute for missing fonts")
        sub_row.addWidget(self.substitute_edit, 1)
        layout.addLayout(sub_row)

        self.located_label = QLabel("No external font files selected.")
        self.located_label.setObjectName("MutedText")
        layout.addWidget(self.located_label)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(8)

        btn_locate = QPushButton("1. Locate Font File (.ttf / .otf / .ttc)...")
        btn_locate.setToolTip("Provide font files from disk for embedding/rendering")
        btn_locate.clicked.connect(self._on_locate_font)

        btn_sub = QPushButton("2. Explicit Substitute (Use Specified Substitute Font)")
        btn_sub.clicked.connect(lambda: self._finish(FontMissingAction.EXPLICIT_SUBSTITUTE, missing_fonts))

        btn_visual = QPushButton("3. Visual Preserve (Render Visual Layout / Rasterize if Needed)")
        btn_visual.clicked.connect(lambda: self._finish(FontMissingAction.VISUAL_PRESERVE, missing_fonts))

        btn_export = QPushButton("4. Export Untouched Original Instead")
        btn_export.clicked.connect(lambda: self._finish(FontMissingAction.EXPORT_ORIGINAL, missing_fonts))

        btn_cancel = QPushButton("5. Cancel Conversion")
        btn_cancel.clicked.connect(self.reject)

        for b in (btn_locate, btn_sub, btn_visual, btn_export, btn_cancel):
            btn_col.addWidget(b)
        layout.addLayout(btn_col)

    def _on_locate_font(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Locate Font Files",
            str(self._source_path.parent),
            "Font Files (*.ttf *.otf *.ttc *.woff *.woff2);;All Files (*)",
        )
        if files:
            self.custom_font_paths = [Path(f) for f in files]
            self.chosen_action = FontMissingAction.LOCATE_FONT
            self.accept()

    def _finish(self, action: FontMissingAction, missing_fonts: list[str]) -> None:
        self.chosen_action = action
        if action == FontMissingAction.EXPLICIT_SUBSTITUTE:
            sub = self.substitute_edit.text().strip() or "sans-serif"
            self.font_substitutions = {mf: sub for mf in missing_fonts}
        self.accept()


class _GuidedDropCard(QFrame):
    """Contextual drag-and-drop card shown when the user opens a converter before picking a file."""

    paths_dropped = Signal(list, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GuidedDropCard")
        self.setProperty("dragActive", False)
        self.setAcceptDrops(True)

        self.setMinimumHeight(132)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(8)

        self.title_lbl = QLabel("Drop a file here or click Browse to begin")
        self.title_lbl.setObjectName("SectionTitle")
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_lbl.setWordWrap(True)

        self.sub_lbl = QLabel(
            "Select a file matching this converter, or pick any file to inspect and convert it offline."
        )
        self.sub_lbl.setObjectName("MutedText")
        self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_lbl.setWordWrap(True)

        self.btn_row = QHBoxLayout()
        self.btn_row.setSpacing(8)
        self.btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.btn_browse_match = QPushButton("Browse File...")
        self.btn_browse_match.setObjectName("PrimaryButton")
        self.btn_browse_any = QPushButton("Browse Any File...")
        self.btn_clear_guided = QPushButton("Clear Selection")
        self.btn_clear_guided.setVisible(False)

        self.btn_row.addWidget(self.btn_browse_match)
        self.btn_row.addWidget(self.btn_browse_any)
        self.btn_row.addWidget(self.btn_clear_guided)

        layout.addWidget(self.title_lbl)
        layout.addWidget(self.sub_lbl)
        layout.addLayout(self.btn_row)

    def _set_drag_active(self, active: bool) -> None:
        self.setProperty("dragActive", active)
        self.style().unpolish(self)
        self.style().polish(self)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            self._set_drag_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drag_active(False)
        urls = event.mimeData().urls()
        paths = [Path(u.toLocalFile()) for u in urls if u.isLocalFile() and u.toLocalFile()]
        if paths:
            self.paths_dropped.emit(paths, False)
            event.acceptProposedAction()
        else:
            event.ignore()


class ConversionPanel(QWidget):
    """Source -> Target conversion configuration, adaptive options, and preflight trigger."""

    convert_jobs_requested = Signal(list)  # list[tuple[Path, str, Path, ConversionOptions]]
    files_dropped = Signal(list, bool)  # list[Path], recursive
    preset_saved = Signal()
    back_requested = Signal()
    reset_requested = Signal()

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._theme_manager = theme_manager
        self._files: list[Path] = []
        self._inspections: dict[str, FileInspection] = {}
        self._current_plan: ConversionPlan | None = None
        self._guided_source_ext: str | None = None
        self._guided_target_ext: str | None = None
        self._is_executing: bool = False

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

        # Header (compact 2-row action bar so Convert Now & Back/Reset never clip at 1020px)
        header = QHBoxLayout()
        self.btn_back = QPushButton("← Back")
        self.btn_back.setToolTip("Return to previous screen (Alt+Left)")
        self.btn_back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.btn_back)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Convert & Adaptive Options")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Select target format, inspect route fidelity & engine, and tune category-specific options."
        )
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)

        self.btn_reset = QPushButton("↺ Reset")
        self.btn_reset.setToolTip("Clear loaded files, target selection, and reset options")
        self.btn_reset.clicked.connect(self.reset_requested.emit)
        self.btn_convert = QPushButton("Convert Now")
        self.btn_convert.setObjectName("PrimaryButton")
        self.btn_convert.setToolTip("Run preflight and start converting selected file(s) (Ctrl+Enter)")
        self.btn_convert.clicked.connect(lambda: self._execute_conversion(auto_navigate=True))

        header.addWidget(self.btn_reset)
        header.addWidget(self.btn_convert)
        self._layout.addLayout(header)

        sub_actions = QHBoxLayout()
        sub_actions.setSpacing(8)
        sub_actions.addStretch(1)
        self.btn_save_preset = QPushButton("Save as Preset")
        self.btn_save_preset.clicked.connect(self._save_as_preset)
        self.btn_preflight = QPushButton("Run Preflight Check")
        self.btn_preflight.clicked.connect(self._run_manual_preflight)
        self.btn_queue = QPushButton("Add to Queue")
        self.btn_queue.clicked.connect(lambda: self._execute_conversion(auto_navigate=False))
        for b in (self.btn_save_preset, self.btn_preflight, self.btn_queue):
            sub_actions.addWidget(b)
        self._layout.addLayout(sub_actions)

        self.guided_drop_card = _GuidedDropCard(self)
        self.guided_drop_card.paths_dropped.connect(self.files_dropped.emit)
        self.guided_drop_card.btn_browse_match.clicked.connect(lambda: self._browse_guided_files(True))
        self.guided_drop_card.btn_browse_any.clicked.connect(lambda: self._browse_guided_files(False))
        self.guided_drop_card.btn_clear_guided.clicked.connect(self.clear_guided_converter)
        self._layout.addWidget(self.guided_drop_card)

        # Source & Target Selection Card
        route_card = SectionCard("Source → Target & Fidelity")
        top_grid = QHBoxLayout()
        top_grid.setSpacing(14)

        # Left: Loaded files list
        left_col = QVBoxLayout()
        left_col.setSpacing(6)
        self.files_header_lbl = QLabel("Input Files (0)")
        self.files_header_lbl.setStyleSheet("font-weight: 600;")
        self.files_list = QListWidget()
        self.files_list.setMaximumHeight(140)
        self.files_list.currentRowChanged.connect(self._on_selected_file_changed)
        self.batch_all_chk = QCheckBox("Apply to all loaded files (Batch mode)")
        self.batch_all_chk.setChecked(True)
        left_col.addWidget(self.files_header_lbl)
        left_col.addWidget(self.files_list)
        left_col.addWidget(self.batch_all_chk)
        top_grid.addLayout(left_col, 1)

        # Right: Objective, Target Format, Engine, Fidelity
        right_col = QFormLayout()
        right_col.setSpacing(8)

        self.objective_combo = QComboBox()
        self.objective_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.objective_combo.setMinimumContentsLength(18)
        for obj in ConversionObjective:
            self.objective_combo.addItem(obj.label, obj.value)
        self.objective_combo.currentIndexChanged.connect(self._on_objective_or_source_changed)

        self.target_filter_edit = QLineEdit()
        self.target_filter_edit.setPlaceholderText("Filter targets (e.g. pdf, png, mp4, parquet)...")
        self.target_filter_edit.setClearButtonEnabled(True)
        self.target_filter_edit.textChanged.connect(self._filter_target_combo)

        self.target_combo = QComboBox()
        self.target_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target_combo.setMinimumContentsLength(18)
        self.target_combo.currentIndexChanged.connect(self._update_plan_preview)

        self.engine_combo = QComboBox()
        self.engine_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.engine_combo.setMinimumContentsLength(18)
        self.engine_combo.addItem("Auto (Best Available Fidelity)", None)
        self.engine_combo.currentIndexChanged.connect(self._update_plan_preview)

        fid_row = QHBoxLayout()
        self.fidelity_badge = FidelityBadge(FidelityLevel.UNSUPPORTED, theme_manager)
        self.route_path_lbl = QLabel("—")
        self.route_path_lbl.setObjectName("SecondaryText")
        fid_row.addWidget(self.fidelity_badge)
        fid_row.addWidget(self.route_path_lbl, 1)

        right_col.addRow("Objective:", self.objective_combo)
        right_col.addRow("Filter Target:", self.target_filter_edit)
        right_col.addRow("Target Format:", self.target_combo)
        right_col.addRow("Engine:", self.engine_combo)
        right_col.addRow("Fidelity / Route:", fid_row)
        top_grid.addLayout(right_col, 1)
        route_card.body_layout.addLayout(top_grid)

        # Recommended formats strip
        rec_lbl = QLabel("Recommended Targets for Objective:")
        rec_lbl.setObjectName("MutedText")
        route_card.body_layout.addWidget(rec_lbl)
        self.rec_container = QWidget()
        self.rec_layout = QHBoxLayout(self.rec_container)
        self.rec_layout.setContentsMargins(0, 0, 0, 0)
        self.rec_layout.setSpacing(6)
        route_card.body_layout.addWidget(self.rec_container)

        # Expected limitations & preserves/drops banner
        self.limitations_lbl = QLabel("")
        self.limitations_lbl.setWordWrap(True)
        self.limitations_lbl.setObjectName("SecondaryText")
        route_card.body_layout.addWidget(self.limitations_lbl)
        self._layout.addWidget(route_card)

        # Output Location & Naming Card
        out_card = SectionCard("Output Destination & Naming")
        out_form = QFormLayout()
        out_form.setSpacing(8)

        self.same_dir_chk = QCheckBox("Save converted file(s) alongside original source folder (never overwrites original)")
        self.same_dir_chk.setChecked(True)
        self.same_dir_chk.toggled.connect(self._toggle_output_dir)

        loc_chips_row = QHBoxLayout()
        loc_chips_row.setSpacing(6)
        self.btn_loc_same = QPushButton("Same as Source")
        self.btn_loc_same.setObjectName("ChipButton")
        self.btn_loc_same.clicked.connect(lambda: self._set_quick_output_dir(None))
        loc_chips_row.addWidget(self.btn_loc_same)

        for label, folder_name in (("Desktop", "Desktop"), ("Documents", "Documents"), ("Downloads", "Downloads")):
            btn = QPushButton(label)
            btn.setObjectName("ChipButton")
            target_dir = Path.home() / folder_name
            btn.clicked.connect(lambda _c=False, d=target_dir: self._set_quick_output_dir(d))
            loc_chips_row.addWidget(btn)

        self.btn_loc_choose = QPushButton("Choose Folder...")
        self.btn_loc_choose.setObjectName("ChipButton")
        self.btn_loc_choose.clicked.connect(self._browse_output_dir)
        loc_chips_row.addWidget(self.btn_loc_choose)
        loc_chips_row.addStretch(1)

        dir_row = QHBoxLayout()
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.setMinimumWidth(140)
        self.output_dir_edit.setPlaceholderText("Using source file's folder — or type/browse custom folder...")
        self.output_dir_edit.textEdited.connect(self._on_output_dir_edited)
        self.browse_out_btn = QPushButton("Browse Folder...")
        self.browse_out_btn.clicked.connect(self._browse_output_dir)
        dir_row.addWidget(self.output_dir_edit, 1)
        dir_row.addWidget(self.browse_out_btn)

        self.chk_save_as = QCheckBox("Save As... (ask exact output file path when converting a single file)")
        self.chk_save_as.setChecked(False)

        tpl_row = QHBoxLayout()
        self.naming_edit = QLineEdit("{stem}")
        self.naming_edit.textChanged.connect(self._update_naming_preview)
        self.collision_combo = QComboBox()
        for pol in CollisionPolicy:
            self.collision_combo.addItem(pol.value.capitalize(), pol.value)
        self.naming_preview_lbl = QLabel("Preview: —")
        self.naming_preview_lbl.setObjectName("MutedText")
        tpl_row.addWidget(self.naming_edit, 1)
        tpl_row.addWidget(QLabel("Collision:"))
        tpl_row.addWidget(self.collision_combo)
        tpl_row.addWidget(self.naming_preview_lbl)

        out_form.addRow(self.same_dir_chk)
        out_form.addRow("Quick Locations:", loc_chips_row)
        out_form.addRow("Output Folder:", dir_row)
        out_form.addRow(self.chk_save_as)
        out_form.addRow("Naming Template:", tpl_row)
        out_card.body_layout.addLayout(out_form)
        self._layout.addWidget(out_card)

        # Adaptive Advanced Options Card
        self.adv_card = SectionCard(
            "Adaptive Conversion Options",
            "Only options relevant to the active file category and target format are displayed.",
        )

        # Common fidelity options
        common_box = QGroupBox("General Fidelity && Route Policy")
        common_form = QFormLayout(common_box)
        self.chk_prefer_lossless = QCheckBox("Prefer lossless codecs / routes whenever possible")
        self.chk_prefer_lossless.setChecked(True)
        self.chk_prefer_lossless.toggled.connect(self._update_plan_preview)
        self.chk_allow_multistep = QCheckBox("Allow multi-step graph routes when direct conversion is unavailable")
        self.chk_allow_multistep.setChecked(True)
        self.chk_allow_multistep.toggled.connect(self._update_plan_preview)
        self.chk_preserve_meta = QCheckBox("Preserve embedded metadata")
        self.chk_preserve_meta.setChecked(True)
        self.chk_preserve_ts = QCheckBox("Keep original file's old date/time (unchecked = use current date/time)")
        self.chk_preserve_ts.setChecked(False)
        common_form.addRow(self.chk_prefer_lossless)
        common_form.addRow(self.chk_allow_multistep)
        common_form.addRow(self.chk_preserve_meta)
        common_form.addRow(self.chk_preserve_ts)
        self.adv_card.body_layout.addWidget(common_box)

        # 1. Image & Vector Options
        self.grp_image = QGroupBox("Image && Vector Options")
        img_form = QFormLayout(self.grp_image)
        qual_row = QHBoxLayout()
        self.img_quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.img_quality_slider.setRange(1, 100)
        self.img_quality_slider.setValue(92)
        self.img_quality_lbl = QLabel("92")
        self.img_quality_slider.valueChanged.connect(lambda v: self.img_quality_lbl.setText(str(v)))
        qual_row.addWidget(self.img_quality_slider, 1)
        qual_row.addWidget(self.img_quality_lbl)

        self.img_dpi_spin = QSpinBox()
        self.img_dpi_spin.setRange(0, 2400)
        self.img_dpi_spin.setValue(0)
        self.img_dpi_spin.setSpecialValueText("Original DPI")

        resize_row = QHBoxLayout()
        self.img_w_spin = QSpinBox()
        self.img_w_spin.setRange(0, 32768)
        self.img_w_spin.setSpecialValueText("Orig W")
        self.img_h_spin = QSpinBox()
        self.img_h_spin.setRange(0, 32768)
        self.img_h_spin.setSpecialValueText("Orig H")
        resize_row.addWidget(self.img_w_spin)
        resize_row.addWidget(QLabel("×"))
        resize_row.addWidget(self.img_h_spin)

        self.img_bg_edit = QLineEdit()
        self.img_bg_edit.setPlaceholderText("Optional hex (e.g. #FFFFFF) if flattening alpha")
        self.chk_preserve_alpha = QCheckBox("Preserve alpha / transparency")
        self.chk_preserve_alpha.setChecked(True)
        self.chk_preserve_icc = QCheckBox("Preserve ICC color profile")
        self.chk_preserve_icc.setChecked(True)
        self.chk_preserve_exif = QCheckBox("Preserve EXIF / XMP tags")
        self.chk_preserve_exif.setChecked(True)
        self.chk_preserve_anim = QCheckBox("Preserve animation frames & timing")
        self.chk_preserve_anim.setChecked(True)
        self.chk_preserve_layers = QCheckBox("Preserve layers when target supports them")
        self.chk_preserve_layers.setChecked(True)

        img_form.addRow("Lossy Quality (if applicable):", qual_row)
        img_form.addRow("Target DPI:", self.img_dpi_spin)
        img_form.addRow("Resize (W × H px):", resize_row)
        img_form.addRow("Background Color:", self.img_bg_edit)
        img_form.addRow(self.chk_preserve_alpha)
        img_form.addRow(self.chk_preserve_icc)
        img_form.addRow(self.chk_preserve_exif)
        img_form.addRow(self.chk_preserve_anim)
        img_form.addRow(self.chk_preserve_layers)
        self.adv_card.body_layout.addWidget(self.grp_image)

        # 2. Document / PDF / Presentation / Ebook Options
        self.grp_doc = QGroupBox("Document, PDF && Ebook Options")
        doc_form = QFormLayout(self.grp_doc)
        self.doc_page_range = QLineEdit()
        self.doc_page_range.setPlaceholderText("All pages (or e.g. 1-5, 8)")
        self.doc_password = QLineEdit()
        self.doc_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.doc_password.setPlaceholderText("Optional password for protected PDF/document")
        self.chk_pdfa = QCheckBox("PDF/A archival compliance (when supported)")
        self.chk_embed_fonts = QCheckBox("Embed fonts in output PDF/document")
        self.chk_embed_fonts.setChecked(True)
        doc_form.addRow("Page Range:", self.doc_page_range)
        doc_form.addRow("Password:", self.doc_password)
        doc_form.addRow(self.chk_pdfa)
        doc_form.addRow(self.chk_embed_fonts)
        self.adv_card.body_layout.addWidget(self.grp_doc)

        # 3. Audio Options
        self.grp_audio = QGroupBox("Audio Options")
        aud_form = QFormLayout(self.grp_audio)
        self.chk_aud_stream_copy = QCheckBox("Stream copy without re-encoding when compatible")
        self.chk_aud_stream_copy.setChecked(True)
        self.aud_sample_rate = QComboBox()
        for label, val in [("Original", None), ("44100 Hz", 44100), ("48000 Hz", 48000), ("96000 Hz", 96000)]:
            self.aud_sample_rate.addItem(label, val)
        self.aud_channels = QComboBox()
        for label, val in [("Original", None), ("Mono (1)", 1), ("Stereo (2)", 2)]:
            self.aud_channels.addItem(label, val)
        self.aud_bitrate = QComboBox()
        for label, val in [("Auto / Lossless", None), ("320k", "320k"), ("256k", "256k"), ("192k", "192k"), ("128k", "128k")]:
            self.aud_bitrate.addItem(label, val)
        aud_form.addRow(self.chk_aud_stream_copy)
        aud_form.addRow("Sample Rate:", self.aud_sample_rate)
        aud_form.addRow("Channels:", self.aud_channels)
        aud_form.addRow("Bitrate (lossy):", self.aud_bitrate)
        self.adv_card.body_layout.addWidget(self.grp_audio)

        # 4. Video Options
        self.grp_video = QGroupBox("Video Options")
        vid_form = QFormLayout(self.grp_video)
        self.chk_vid_stream_copy = QCheckBox("Stream copy video/audio tracks when container supports them")
        self.chk_vid_stream_copy.setChecked(True)
        self.vid_crf_spin = QSpinBox()
        self.vid_crf_spin.setRange(0, 51)
        self.vid_crf_spin.setValue(18)
        self.vid_crf_spin.setToolTip("0 = Lossless (for x264), 18 = Visually lossless, 23 = Default")
        self.vid_fps_spin = QDoubleSpinBox()
        self.vid_fps_spin.setRange(0.0, 240.0)
        self.vid_fps_spin.setValue(0.0)
        self.vid_fps_spin.setSpecialValueText("Original FPS")
        self.vid_subtitle_mode = QComboBox()
        self.vid_subtitle_mode.addItems(["preserve", "burn", "drop"])
        self.chk_preserve_chapters = QCheckBox("Preserve chapters")
        self.chk_preserve_chapters.setChecked(True)
        vid_form.addRow(self.chk_vid_stream_copy)
        vid_form.addRow("CRF Quality (0=lossless):", self.vid_crf_spin)
        vid_form.addRow("Frame Rate (FPS):", self.vid_fps_spin)
        vid_form.addRow("Subtitles Mode:", self.vid_subtitle_mode)
        vid_form.addRow(self.chk_preserve_chapters)
        self.adv_card.body_layout.addWidget(self.grp_video)

        # 5. Spreadsheet / Data / Database Options
        self.grp_data = QGroupBox("Spreadsheet, Structured Data && Database Options")
        dat_form = QFormLayout(self.grp_data)
        self.data_delimiter = QComboBox()
        for label, val in [("Auto / Comma (,)", None), ("Comma (,)", ","), ("Tab (\\t)", "\t"), ("Semicolon (;)", ";"), ("Pipe (|)", "|")]:
            self.data_delimiter.addItem(label, val)
        self.data_encoding = QComboBox()
        self.data_encoding.addItems(["utf-8", "utf-8-sig", "utf-16", "latin-1", "cp1252"])
        self.data_sheet = QLineEdit()
        self.data_sheet.setPlaceholderText("Default / all sheets")
        self.chk_pretty = QCheckBox("Pretty-print structured JSON/XML/YAML")
        self.chk_pretty.setChecked(True)
        dat_form.addRow("Delimiter:", self.data_delimiter)
        dat_form.addRow("Text Encoding:", self.data_encoding)
        dat_form.addRow("Sheet / Table Name:", self.data_sheet)
        dat_form.addRow(self.chk_pretty)
        self.adv_card.body_layout.addWidget(self.grp_data)

        # 6. Archive Options
        self.grp_archive = QGroupBox("Archive && Package Options")
        arc_form = QFormLayout(self.grp_archive)
        self.arc_level_spin = QSpinBox()
        self.arc_level_spin.setRange(0, 9)
        self.arc_level_spin.setValue(6)
        self.chk_store_only = QCheckBox("Store only (0 compression, fastest lossless repack)")
        self.chk_verify_hashes = QCheckBox("Verify every entry SHA-256 hash after repackaging")
        self.chk_verify_hashes.setChecked(True)
        arc_form.addRow("Compression Level (0-9):", self.arc_level_spin)
        arc_form.addRow(self.chk_store_only)
        arc_form.addRow(self.chk_verify_hashes)
        self.adv_card.body_layout.addWidget(self.grp_archive)

        # 7. 3D / CAD / GIS Options
        self.grp_3d = QGroupBox("3D Mesh, CAD && GIS Options")
        d3_form = QFormLayout(self.grp_3d)
        self.chk_reorient_normals = QCheckBox("Reorient / fix face normals on export")
        self.d3_scale_spin = QDoubleSpinBox()
        self.d3_scale_spin.setRange(0.0, 10000.0)
        self.d3_scale_spin.setDecimals(4)
        self.d3_scale_spin.setValue(1.0)
        d3_form.addRow(self.chk_reorient_normals)
        d3_form.addRow("Scale Factor:", self.d3_scale_spin)
        self.adv_card.body_layout.addWidget(self.grp_3d)

        self._layout.addWidget(self.adv_card)
        self._layout.addStretch(1)

        self._apply_preferences_defaults()
        self._update_adaptive_groups(FormatCategory.OTHER, None)
        self._set_has_files(False)

    def _apply_preferences_defaults(self) -> None:
        prefs = self._orchestrator.preferences.get()
        self.chk_prefer_lossless.setChecked(prefs.lossless_first)
        self.chk_preserve_ts.setChecked(prefs.preserve_timestamps)
        self.naming_edit.setText(prefs.default_naming_template or "{stem}")
        self.same_dir_chk.setChecked(prefs.use_source_dir_for_output)
        if prefs.default_output_dir:
            self.output_dir_edit.setText(prefs.default_output_dir)
        idx_col = self.collision_combo.findData(prefs.default_collision_policy)
        if idx_col >= 0:
            self.collision_combo.setCurrentIndex(idx_col)
        try:
            obj = ConversionObjective(prefs.default_objective)
            idx_obj = self.objective_combo.findData(obj.value)
            if idx_obj >= 0:
                self.objective_combo.setCurrentIndex(idx_obj)
        except ValueError:
            pass

    def set_files(self, paths: list[Path], inspections: dict[str, FileInspection]) -> None:
        self._files = list(paths)
        self._inspections.update(inspections)
        self.files_header_lbl.setText(f"Input Files ({len(self._files)})")
        self.files_list.blockSignals(True)
        self.files_list.clear()
        for p in self._files:
            insp = self._inspections.get(str(p))
            ext = insp.detected_extension if insp and insp.detected_extension else p.suffix.lstrip(".").lower()
            self.files_list.addItem(f"{p.name}  [.{ext or '?'}]")
        self.files_list.blockSignals(False)

        self._set_has_files(len(self._files) > 0)
        if self._files:
            # Prefer matching file if guided source extension is set
            select_idx = 0
            if self._guided_source_ext:
                for i, p in enumerate(self._files):
                    insp = self._inspections.get(str(p))
                    ext = insp.detected_extension if insp else p.suffix.lstrip(".").lower()
                    if ext == self._guided_source_ext:
                        select_idx = i
                        break
            self.files_list.setCurrentRow(select_idx)
            self._on_selected_file_changed(select_idx)
            if self._guided_target_ext:
                self.select_target_ext(self._guided_target_ext)
        elif self._guided_source_ext:
            self._on_objective_or_source_changed()

    def set_guided_converter(
        self,
        source_ext: str | None,
        target_ext: str | None = None,
    ) -> None:
        """Configure guided drop/pick context or jump straight to a loaded matching file."""
        src = self._orchestrator.registry.resolve_extension(source_ext) if source_ext else None
        dst = self._orchestrator.registry.resolve_extension(target_ext) if target_ext else None
        self._guided_source_ext = src
        self._guided_target_ext = dst

        # Update guided card copy
        if src and dst:
            self.guided_drop_card.title_lbl.setText(
                f"Drop your .{src.upper()} file here to convert to .{dst.upper()}"
            )
            self.guided_drop_card.sub_lbl.setText(
                f"Route .{src.upper()} → .{dst.upper()} is pre-selected below. Drop a .{src.upper()} file or click Browse to convert."
            )
            self.guided_drop_card.btn_browse_match.setText(f"Browse .{src.upper()} File...")
            self.guided_drop_card.btn_browse_any.setVisible(True)
            self.guided_drop_card.btn_clear_guided.setVisible(True)
        elif src:
            spec = self._orchestrator.registry.get_format(src)
            fmt_name = spec.name if spec else src.upper()
            self.guided_drop_card.title_lbl.setText(f"Convert .{src.upper()} ({fmt_name})")
            self.guided_drop_card.sub_lbl.setText(
                f"Drop a .{src.upper()} file here or click Browse. Recommended targets and options are ready below."
            )
            self.guided_drop_card.btn_browse_match.setText(f"Browse .{src.upper()} File...")
            self.guided_drop_card.btn_browse_any.setVisible(True)
            self.guided_drop_card.btn_clear_guided.setVisible(True)
        else:
            self.guided_drop_card.title_lbl.setText("Drop a file here or click Browse to begin")
            self.guided_drop_card.sub_lbl.setText(
                "Select any file to inspect its true format, fidelity route, and adaptive options."
            )
            self.guided_drop_card.btn_browse_match.setText("Browse File...")
            self.guided_drop_card.btn_browse_any.setVisible(False)
            self.guided_drop_card.btn_clear_guided.setVisible(False)

        # If a matching file is already loaded, select it immediately
        if self._files:
            matched_idx = None
            if src:
                for i, p in enumerate(self._files):
                    insp = self._inspections.get(str(p))
                    ext = insp.detected_extension if insp else p.suffix.lstrip(".").lower()
                    if ext == src:
                        matched_idx = i
                        break
            if matched_idx is not None:
                self.files_list.setCurrentRow(matched_idx)
                self._on_selected_file_changed(matched_idx)
            elif dst and not src:
                self.select_target_ext(dst)
                return
            if dst:
                self.select_target_ext(dst)
        else:
            self._on_objective_or_source_changed()
            if dst:
                self.select_target_ext(dst)

    def clear_guided_converter(self) -> None:
        self.set_guided_converter(None, None)

    def _browse_guided_files(self, match_source_ext: bool) -> None:
        if match_source_ext and self._guided_source_ext:
            ext = self._guided_source_ext
            spec = self._orchestrator.registry.get_format(ext)
            patterns = [f"*.{ext}", *(f"*.{a}" for a in (spec.aliases if spec else ()))]
            flt = f"{ext.upper()} Files ({' '.join(patterns)});;All Files (*)"
        else:
            flt = "All Files (*)"
        files, _ = QFileDialog.getOpenFileNames(self, "Select File(s) to Convert", "", flt)
        if files:
            self.files_dropped.emit([Path(f) for f in files], False)

    def set_objective(self, objective: ConversionObjective) -> None:
        idx = self.objective_combo.findData(objective.value)
        if idx >= 0 and self.objective_combo.currentIndex() != idx:
            self.objective_combo.setCurrentIndex(idx)

    def apply_preset(self, preset: PresetConfig) -> None:
        idx = self.objective_combo.findData(preset.objective.value)
        if idx >= 0:
            self.objective_combo.setCurrentIndex(idx)
        opts = preset.options
        self.chk_prefer_lossless.setChecked(opts.prefer_lossless)
        self.chk_preserve_meta.setChecked(opts.preserve_metadata)
        self.chk_preserve_alpha.setChecked(opts.preserve_alpha)
        self.chk_preserve_icc.setChecked(opts.preserve_icc)
        self.chk_preserve_exif.setChecked(opts.preserve_exif)
        self.chk_preserve_anim.setChecked(opts.preserve_animation)
        self.chk_embed_fonts.setChecked(opts.embed_fonts)
        self.chk_aud_stream_copy.setChecked(opts.stream_copy_if_compatible)
        self.chk_vid_stream_copy.setChecked(opts.stream_copy_if_compatible)
        self.chk_verify_hashes.setChecked(opts.verify_entry_hashes)
        if opts.quality is not None:
            self.img_quality_slider.setValue(int(opts.quality))
        if preset.target_ext:
            self.select_target_ext(preset.target_ext)

    def select_target_ext(self, ext: str) -> None:
        canon = self._orchestrator.registry.resolve_extension(ext)
        idx = self.target_combo.findData(canon)
        if idx >= 0:
            self.target_combo.setCurrentIndex(idx)
        else:
            # Ensure it's listed if writable
            spec = self._orchestrator.registry.get_format(canon)
            if spec and spec.can_write:
                self.target_combo.addItem(f".{spec.extension} — {spec.name}", spec.extension)
                self.target_combo.setCurrentIndex(self.target_combo.count() - 1)

    def _set_has_files(self, has: bool) -> None:
        self.guided_drop_card.setVisible(not has)
        self.btn_convert.setEnabled(has)
        self.btn_queue.setEnabled(has)
        self.btn_preflight.setEnabled(has)

    def _selected_source(self) -> tuple[Path | None, str, FormatCategory]:
        if not self._files:
            if self._guided_source_ext:
                spec = self._orchestrator.registry.get_format(self._guided_source_ext)
                return None, self._guided_source_ext, spec.category if spec else FormatCategory.OTHER
            return None, "", FormatCategory.OTHER
        row = self.files_list.currentRow()
        if row < 0 or row >= len(self._files):
            row = 0
        p = self._files[row]
        insp = self._inspections.get(str(p))
        if insp and insp.detected_extension:
            spec = self._orchestrator.registry.get_format(insp.detected_extension)
            cat = spec.category if spec else insp.category
            return p, insp.detected_extension, cat
        ext = self._orchestrator.registry.resolve_extension(p.suffix.lstrip("."))
        spec = self._orchestrator.registry.get_format(ext)
        return p, ext, spec.category if spec else FormatCategory.OTHER

    def _on_selected_file_changed(self, _row: int) -> None:
        self._on_objective_or_source_changed()

    def _on_objective_or_source_changed(self) -> None:
        src_path, src_ext, src_cat = self._selected_source()
        obj_raw = self.objective_combo.currentData() or ConversionObjective.PRESERVE_VISUAL.value
        objective = ConversionObjective(str(obj_raw))

        # Populate recommended chips
        while self.rec_layout.count():
            item = self.rec_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        recs = self._orchestrator.recommend_targets(src_ext, objective, limit=5) if src_ext else []
        for rec in recs:
            btn = QPushButton(f".{rec.target_ext.upper()} ({rec.fidelity.label})", parent=self.rec_container)
            btn.setObjectName("ChipButton")
            btn.setToolTip(f"{rec.format_name}: {rec.reason}")
            btn.clicked.connect(lambda _c=False, e=rec.target_ext: self.select_target_ext(e))
            self.rec_layout.addWidget(btn)
        self.rec_layout.addStretch(1)

        preferred = self._guided_target_ext if self._guided_target_ext else (recs[0].target_ext if recs else None)
        self._populate_targets(src_ext, preferred)
        self._update_adaptive_groups(src_cat, self.target_combo.currentData())
        self._update_plan_preview()
        self._update_naming_preview()

    def _populate_targets(self, src_ext: str, preferred_ext: str | None = None) -> None:
        current = self.target_combo.currentData()
        query = self.target_filter_edit.text().strip().lower()
        statuses = self._orchestrator.get_engine_statuses()

        # Reachable targets via direct routes + multi-step graph
        direct_targets = set(self._orchestrator.registry.get_supported_targets(src_ext, statuses, available_only=False)) if src_ext else set()
        all_specs = self._orchestrator.registry.list_formats()

        candidates: list[tuple[bool, str, str]] = []
        for spec in all_specs:
            if not spec.can_write or spec.extension == src_ext:
                continue
            if query and query not in spec.extension and query not in spec.name.lower():
                continue
            is_direct = spec.extension in direct_targets
            candidates.append((not is_direct, spec.extension, f".{spec.extension} — {spec.name}"))

        candidates.sort(key=lambda x: (x[0], x[1]))

        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        for _, ext, label in candidates:
            self.target_combo.addItem(label, ext)
        chosen = preferred_ext or current
        if chosen:
            idx = self.target_combo.findData(chosen)
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        self.target_combo.blockSignals(False)

    def _filter_target_combo(self) -> None:
        _, src_ext, _ = self._selected_source()
        self._populate_targets(src_ext, None)
        self._update_plan_preview()

    def _update_plan_preview(self) -> None:
        src_path, src_ext, src_cat = self._selected_source()
        target_ext = self.target_combo.currentData()
        if not src_ext or not target_ext:
            self.fidelity_badge.set_fidelity(FidelityLevel.UNSUPPORTED)
            self.route_path_lbl.setText("Select a valid source and target format")
            self.limitations_lbl.setText("")
            return

        # Populate engine choices for direct routes
        statuses = self._orchestrator.get_engine_statuses()
        direct_routes = [
            r
            for r in self._orchestrator.registry.get_routes_from(src_ext, statuses, available_only=True)
            if r.target_ext == target_ext
        ]
        prev_engine = self.engine_combo.currentData()
        self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        self.engine_combo.addItem("Auto (Best Available Fidelity)", None)
        seen_engines: set[str] = set()
        for r in direct_routes:
            if r.engine_name not in seen_engines:
                seen_engines.add(r.engine_name)
                self.engine_combo.addItem(f"{r.engine_name} ({r.fidelity.label})", r.engine_name)
        if prev_engine:
            idx = self.engine_combo.findData(prev_engine)
            if idx >= 0:
                self.engine_combo.setCurrentIndex(idx)
        self.engine_combo.blockSignals(False)

        opts = self.build_options()
        plan = self._orchestrator.plan(src_ext, target_ext, opts)
        self._current_plan = plan
        self.fidelity_badge.set_fidelity(plan.overall_fidelity)

        if plan.is_available and plan.steps:
            engines = " + ".join(s.engine_name for s in plan.steps)
            self.route_path_lbl.setText(f"{' → '.join(plan.step_extensions)}  via {engines}")
        else:
            self.route_path_lbl.setText(plan.unavailable_reason or "No available conversion route")

        notes: list[str] = []
        if plan.preserves:
            notes.append(f"Preserves: {', '.join(plan.preserves)}")
        if plan.drops:
            notes.append(f"Drops / Limitations: {', '.join(plan.drops)}")
        if plan.warnings:
            notes.append(f"Warnings: {' | '.join(plan.warnings)}")
        self.limitations_lbl.setText("   •   ".join(notes))

        target_spec = self._orchestrator.registry.get_format(target_ext)
        self._update_adaptive_groups(src_cat, target_spec.category if target_spec else None)
        self._update_naming_preview()

    def _update_adaptive_groups(
        self,
        src_cat: FormatCategory,
        dst_cat: FormatCategory | None,
    ) -> None:
        cats = {src_cat}
        if dst_cat is not None:
            cats.add(dst_cat)

        self.grp_image.setVisible(bool(cats & {FormatCategory.IMAGE, FormatCategory.VECTOR}))
        self.grp_doc.setVisible(
            bool(cats & {FormatCategory.DOCUMENT, FormatCategory.PRESENTATION, FormatCategory.EBOOK})
        )
        self.grp_audio.setVisible(FormatCategory.AUDIO in cats)
        self.grp_video.setVisible(FormatCategory.VIDEO in cats)
        self.grp_data.setVisible(
            bool(cats & {FormatCategory.SPREADSHEET, FormatCategory.DATA, FormatCategory.DATABASE})
        )
        self.grp_archive.setVisible(FormatCategory.ARCHIVE in cats)
        self.grp_3d.setVisible(bool(cats & {FormatCategory.CAD_3D, FormatCategory.GIS}))

    def _toggle_output_dir(self, same_dir: bool) -> None:
        # Keep output folder input & Browse always interactive; update placeholder clarity
        if same_dir:
            self.output_dir_edit.setPlaceholderText("Using source file's folder — or type/browse any custom folder...")
        else:
            self.output_dir_edit.setPlaceholderText("Enter or browse custom output folder...")

    def _on_output_dir_edited(self, text: str) -> None:
        if text.strip() and self.same_dir_chk.isChecked():
            self.same_dir_chk.blockSignals(True)
            self.same_dir_chk.setChecked(False)
            self.same_dir_chk.blockSignals(False)
        elif not text.strip() and not self.same_dir_chk.isChecked():
            self.same_dir_chk.setChecked(True)

    def _set_quick_output_dir(self, folder: Path | None) -> None:
        if folder is None:
            self.same_dir_chk.setChecked(True)
            self.output_dir_edit.clear()
        else:
            self.output_dir_edit.setText(str(folder))
            self.same_dir_chk.setChecked(False)

    def _browse_output_dir(self) -> None:
        start_dir = self.output_dir_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Choose Output Directory", start_dir)
        if chosen:
            self.output_dir_edit.setText(chosen)
            self.same_dir_chk.setChecked(False)

    def reset_options(self) -> None:
        self.target_filter_edit.clear()
        self.clear_guided_converter()
        self.chk_save_as.setChecked(False)
        self.output_dir_edit.clear()
        self._apply_preferences_defaults()
        self.chk_preserve_ts.setChecked(False)
        self._update_naming_preview()

    def _update_naming_preview(self) -> None:
        src_path, _, _ = self._selected_source()
        target_ext = self.target_combo.currentData() or "out"
        if src_path is None:
            self.naming_preview_lbl.setText("Preview: —")
            return
        opts = self.build_options()
        fid = self._current_plan.overall_fidelity if self._current_plan else FidelityLevel.LOSSLESS
        stem = render_output_stem(src_path, target_ext, opts, fidelity=fid)
        self.naming_preview_lbl.setText(f"Preview: {stem}.{target_ext}")

    def build_options(self) -> ConversionOptions:
        objective = ConversionObjective(
            str(self.objective_combo.currentData() or ConversionObjective.PRESERVE_VISUAL.value)
        )
        collision = CollisionPolicy(
            str(self.collision_combo.currentData() or CollisionPolicy.RENAME.value)
        )
        resize = (
            (self.img_w_spin.value(), self.img_h_spin.value())
            if (self.img_w_spin.value() > 0 and self.img_h_spin.value() > 0)
            else None
        )
        return ConversionOptions(
            objective=objective,
            prefer_lossless=self.chk_prefer_lossless.isChecked(),
            preferred_engine=self.engine_combo.currentData(),
            allow_multi_step=self.chk_allow_multistep.isChecked(),
            collision_policy=collision,
            naming_template=self.naming_edit.text().strip() or "{stem}",
            preserve_metadata=self.chk_preserve_meta.isChecked(),
            preserve_icc=self.chk_preserve_icc.isChecked(),
            preserve_exif=self.chk_preserve_exif.isChecked(),
            preserve_alpha=self.chk_preserve_alpha.isChecked(),
            preserve_animation=self.chk_preserve_anim.isChecked(),
            preserve_layers=self.chk_preserve_layers.isChecked(),
            preserve_chapters=self.chk_preserve_chapters.isChecked(),
            preserve_timestamps=self.chk_preserve_ts.isChecked(),
            quality=self.img_quality_slider.value() if not self.chk_prefer_lossless.isChecked() else None,
            dpi=self.img_dpi_spin.value() or None,
            resize=resize,
            background_color=self.img_bg_edit.text().strip() or None,
            page_range=self.doc_page_range.text().strip() or None,
            password=self.doc_password.text() or None,
            pdfa=self.chk_pdfa.isChecked(),
            embed_fonts=self.chk_embed_fonts.isChecked(),
            stream_copy_if_compatible=(
                self.chk_aud_stream_copy.isChecked() or self.chk_vid_stream_copy.isChecked()
            ),
            sample_rate=self.aud_sample_rate.currentData(),
            channels=self.aud_channels.currentData(),
            bitrate=self.aud_bitrate.currentData(),
            crf=None if self.chk_prefer_lossless.isChecked() else self.vid_crf_spin.value(),
            fps=self.vid_fps_spin.value() or None,
            subtitle_mode=self.vid_subtitle_mode.currentText(),
            archive_compression_level=self.arc_level_spin.value(),
            store_only=self.chk_store_only.isChecked(),
            verify_entry_hashes=self.chk_verify_hashes.isChecked(),
            delimiter=self.data_delimiter.currentData(),
            encoding=self.data_encoding.currentText(),
            sheet_name=self.data_sheet.text().strip() or None,
            pretty=self.chk_pretty.isChecked(),
            reorient_normals=self.chk_reorient_normals.isChecked(),
            scale_factor=self.d3_scale_spin.value() if self.d3_scale_spin.value() != 1.0 else None,
        )

    def _resolve_output_dir(self, src_path: Path) -> Path:
        if not self.same_dir_chk.isChecked() and self.output_dir_edit.text().strip():
            return Path(self.output_dir_edit.text().strip())
        return src_path.parent

    def _run_manual_preflight(self) -> None:
        src_path, _, _ = self._selected_source()
        target_ext = self.target_combo.currentData()
        if src_path is None or not target_ext:
            return
        opts = self.build_options()
        report = self._orchestrator.preflight(
            source_path=src_path,
            target_ext=target_ext,
            output_dir=self._resolve_output_dir(src_path),
            options=opts,
            inspection=self._inspections.get(str(src_path)),
        )
        if not report.requires_confirmation and report.can_proceed and not report.requires_font_decision:
            QMessageBox.information(
                self,
                "Preflight Passed (Clean / Lossless)",
                f"{src_path.name} → .{target_ext}\nFidelity: {report.fidelity.label}\nNo unavoidable losses or warnings detected.",
            )
            return
        dlg = PreflightWarningDialog(report, self._theme_manager, self)
        dlg.exec()

    def _execute_conversion(self, auto_navigate: bool) -> None:
        if self._is_executing or not self._files:
            return
        target_ext = self.target_combo.currentData()
        if not target_ext:
            QMessageBox.warning(self, "No Target Format", "Please select a valid target format first.")
            return

        if self.batch_all_chk.isChecked():
            targets = list(self._files)
        else:
            src_path, _, _ = self._selected_source()
            targets = [src_path] if src_path else []

        if not targets:
            return

        self._is_executing = True
        self.btn_convert.setEnabled(False)
        self.btn_queue.setEnabled(False)
        try:
            base_opts = self.build_options()
            prepared: list[tuple[Path, Path, ConversionOptions, PreflightReport]] = []

            for src in targets:
                out_dir = self._resolve_output_dir(src)
                opts = ConversionOptions(
                    **{k: getattr(base_opts, k) for k in base_opts.__dataclass_fields__}
                )

                if len(targets) == 1 and self.chk_save_as.isChecked():
                    default_stem = render_output_stem(src, target_ext, opts)
                    suggested = str(out_dir / f"{default_stem}.{target_ext}")
                    save_path, _ = QFileDialog.getSaveFileName(
                        self,
                        "Save Converted File As",
                        suggested,
                        f"{target_ext.upper()} Files (*.{target_ext});;All Files (*)",
                    )
                    if not save_path:
                        return
                    chosen_path = Path(save_path)
                    out_dir = chosen_path.parent
                    opts.naming_template = chosen_path.stem
                    opts.collision_policy = CollisionPolicy.OVERWRITE

                report = self._orchestrator.preflight(
                    source_path=src,
                    target_ext=target_ext,
                    output_dir=out_dir,
                    options=opts,
                    inspection=self._inspections.get(str(src)),
                )
                prepared.append((src, out_dir, opts, report))

            # 1. Aggregated Font Missing decision (at most 1 modal dialog for the entire batch)
            font_items = [item for item in prepared if item[3].requires_font_decision]
            if font_items:
                all_missing: list[str] = []
                seen_fonts: set[str] = set()
                for _, _, _, rpt in font_items:
                    for fname in rpt.missing_fonts:
                        if fname not in seen_fonts:
                            seen_fonts.add(fname)
                            all_missing.append(fname)

                fdlg = FontMissingDialog(font_items[0][0], all_missing, self)
                if fdlg.exec() != QDialog.DialogCode.Accepted:
                    return
                if fdlg.chosen_action == FontMissingAction.CANCEL:
                    return
                if fdlg.chosen_action == FontMissingAction.EXPORT_ORIGINAL:
                    if len(font_items) == 1:
                        src0 = font_items[0][0]
                        dest, _ = QFileDialog.getSaveFileName(
                            self,
                            "Export Untouched Original",
                            str(src0.parent / f"original_{src0.name}"),
                        )
                        if dest:
                            shutil.copy2(src0, dest)
                    else:
                        dest_dir = QFileDialog.getExistingDirectory(
                            self, "Choose Folder to Export Untouched Originals"
                        )
                        if dest_dir:
                            for src_f, _, _, _ in font_items:
                                shutil.copy2(src_f, Path(dest_dir) / f"original_{src_f.name}")
                    prepared = [item for item in prepared if not item[3].requires_font_decision]
                else:
                    for _, _, opts_f, _ in font_items:
                        opts_f.font_missing_action = fdlg.chosen_action
                        opts_f.custom_font_paths = fdlg.custom_font_paths
                        opts_f.font_substitutions = fdlg.font_substitutions

            if not prepared:
                return

            # 2. Aggregated Preflight confirmation (at most 1 modal dialog for the entire batch)
            if len(prepared) == 1:
                src, out_dir, opts, report = prepared[0]
                if not report.can_proceed or report.requires_confirmation:
                    dlg = PreflightWarningDialog(report, self._theme_manager, self)
                    if dlg.exec() != QDialog.DialogCode.Accepted or not report.can_proceed:
                        return
                opts.confirm_lossy = True
                jobs_payload = [(src, target_ext, out_dir, opts)]
            else:
                flagged = [item for item in prepared if not item[3].can_proceed or item[3].requires_confirmation]
                valid_items = [item for item in prepared if item[3].can_proceed]
                if flagged:
                    worst_fid = max(
                        (item[3].fidelity for item in flagged),
                        key=lambda f: f.rank,
                    )
                    agg_changes: list[str] = []
                    agg_warnings: list[str] = []
                    agg_issues = []
                    for src_i, _, _, rpt in flagged:
                        prefix = f"[{src_i.name}] "
                        for chg in rpt.expected_changes:
                            agg_changes.append(prefix + chg)
                        for wrn in rpt.warnings:
                            agg_warnings.append(prefix + wrn)
                        for iss in rpt.issues:
                            agg_issues.append(iss)

                    summary_report = PreflightReport(
                        source_path=Path(f"{len(prepared)} batch files ({len(valid_items)} ready)"),
                        target_ext=target_ext,
                        can_proceed=len(valid_items) > 0,
                        requires_confirmation=True,
                        fidelity=worst_fid,
                        issues=agg_issues,
                        warnings=agg_warnings,
                        expected_changes=agg_changes,
                    )
                    dlg = PreflightWarningDialog(summary_report, self._theme_manager, self)
                    if dlg.exec() != QDialog.DialogCode.Accepted or not valid_items:
                        return

                jobs_payload = []
                for src, out_dir, opts, _ in valid_items:
                    opts.confirm_lossy = True
                    jobs_payload.append((src, target_ext, out_dir, opts))

            if jobs_payload:
                self.convert_jobs_requested.emit(jobs_payload)
        finally:
            self._is_executing = False
            has_files = len(self._files) > 0
            self.btn_convert.setEnabled(has_files)
            self.btn_queue.setEnabled(has_files)

    def _save_as_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save Conversion Preset", "Preset name:")
        if not ok or not name.strip():
            return
        opts = self.build_options()
        preset = PresetConfig(
            name=name.strip(),
            description=f"Custom preset targeting .{self.target_combo.currentData() or 'auto'}",
            target_ext=self.target_combo.currentData(),
            objective=opts.objective,
            options=opts,
            builtin=False,
        )
        self._orchestrator.presets.save_preset(preset)
        self.preset_saved.emit()
        QMessageBox.information(self, "Preset Saved", f"Preset '{preset.name}' saved locally.")
