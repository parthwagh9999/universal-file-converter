"""File Inspection Panel showing magic-byte detection, security flags, fonts, and technical details."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.models import FileInspection, FormatCategory
from ui.icons import category_pixmap
from ui.themes import ThemeManager
from ui.widgets import AlertBanner, SectionCard, format_bytes


def _render_file_thumbnail(insp: FileInspection, theme_manager: ThemeManager, max_side: int = 152) -> QPixmap:
    """Safely render a live preview thumbnail for images, SVGs, or PDF/XPS page 1."""
    ext = (insp.detected_extension or insp.declared_extension or "").lower()
    path = insp.path
    try:
        if ext in {"png", "jpg", "jpeg", "webp", "gif", "bmp", "tiff", "tif", "ico", "tga", "avif", "heic", "heif"}:
            from PIL import Image, ImageOps

            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode != "RGBA":
                    im = im.convert("RGBA")
                im.thumbnail((max_side, max_side))
                data = im.tobytes("raw", "RGBA")
                qimg = QImage(data, im.width, im.height, im.width * 4, QImage.Format.Format_RGBA8888)
                return QPixmap.fromImage(qimg.copy())
        if ext == "svg":
            from PySide6.QtSvg import QSvgRenderer
            from PySide6.QtGui import QPainter

            renderer = QSvgRenderer(str(path))
            if renderer.isValid():
                pm = QPixmap(max_side, max_side)
                pm.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pm)
                renderer.render(painter)
                painter.end()
                return pm
        if ext in {"pdf", "xps", "oxps"} and not insp.is_encrypted:
            import pymupdf

            with pymupdf.open(str(path)) as doc:
                if doc.page_count > 0:
                    page = doc.load_page(0)
                    rect = page.rect
                    scale = min(max_side / max(1.0, rect.width), max_side / max(1.0, rect.height))
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                    qimg = QImage(
                        pix.samples,
                        pix.width,
                        pix.height,
                        pix.stride,
                        QImage.Format.Format_RGB888,
                    )
                    return QPixmap.fromImage(qimg.copy())
    except Exception:
        pass

    t = theme_manager.current
    return category_pixmap(insp.category, t.accent, t.accent_soft, size=72)


class InspectorPanel(QWidget):
    """Deep file inspection view with warnings, fonts, metadata, and expandable technical JSON."""

    convert_requested = Signal(Path)
    reinspect_requested = Signal(Path, str)  # path, optional password
    back_requested = Signal()
    reset_requested = Signal()

    def __init__(
        self,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme_manager = theme_manager
        self._inspections: dict[str, FileInspection] = {}
        self._current_path: Path | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)
        self._layout = QVBoxLayout(container)
        self._layout.setContentsMargins(20, 20, 20, 20)
        self._layout.setSpacing(14)

        # Header (2-row so Configure Conversion never clips on 1020-1400px windows)
        header = QHBoxLayout()
        header.setSpacing(10)
        self.btn_back = QPushButton("← Back")
        self.btn_back.setToolTip("Return to previous screen (Alt+Left)")
        self.btn_back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.btn_back)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("File Inspection")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Magic-byte format verification, visual preview, font audit, and security screening."
        )
        subtitle.setObjectName("MutedText")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)

        self.btn_reset = QPushButton("↺ Reset")
        self.btn_reset.setToolTip("Clear loaded files and reset workspace")
        self.btn_reset.clicked.connect(self.reset_requested.emit)

        self.convert_btn = QPushButton("Configure Conversion →")
        self.convert_btn.setObjectName("PrimaryButton")
        self.convert_btn.setToolTip("Open this file in the Conversion & Options screen")
        self.convert_btn.clicked.connect(self._on_convert_clicked)

        header.addWidget(self.btn_reset)
        header.addWidget(self.convert_btn)
        self._layout.addLayout(header)

        file_bar = QHBoxLayout()
        file_bar.setSpacing(8)
        file_bar.addWidget(QLabel("Active Input File:"))
        self.file_combo = QComboBox()
        self.file_combo.setMinimumWidth(220)
        self.file_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.file_combo.setMinimumContentsLength(22)
        self.file_combo.setToolTip("Select an active input file to inspect")
        self.file_combo.setAccessibleName("Inspected file selector")
        self.file_combo.currentIndexChanged.connect(self._on_file_selected)

        self.refresh_btn = QPushButton("Re-inspect")
        self.refresh_btn.setToolTip("Re-run inspection on the selected file")
        self.refresh_btn.clicked.connect(self._on_reinspect)

        file_bar.addWidget(self.file_combo, 1)
        file_bar.addWidget(self.refresh_btn)
        self._layout.addLayout(file_bar)

        # Empty state banner
        self.empty_banner = AlertBanner(
            "info",
            "No file inspected yet",
            "Drop a file on the Dashboard or use File → Open Files (Ctrl+O) to inspect its true format, metadata, fonts, and security flags.",
        )
        self._layout.addWidget(self.empty_banner)

        # Contextual warning banners
        self.mismatch_banner = AlertBanner()
        self.dangerous_banner = AlertBanner()
        self.corruption_banner = AlertBanner()
        self.encryption_banner = AlertBanner()

        # Password row inside encryption banner
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Enter password (if encrypted)...")
        self.password_edit.setFixedWidth(200)
        self.unlock_btn = QPushButton("Re-inspect with Password")
        self.unlock_btn.clicked.connect(self._on_reinspect)
        self.encryption_banner.action_layout.addWidget(self.password_edit)
        self.encryption_banner.action_layout.addWidget(self.unlock_btn)

        for banner in (
            self.mismatch_banner,
            self.dangerous_banner,
            self.corruption_banner,
            self.encryption_banner,
        ):
            self._layout.addWidget(banner)

        # Core Identification Card (Thumbnail Preview + Security Shield + Metadata Grid)
        self.identity_card = SectionCard("Identification & Visual Preview")
        self.shield_badge = QLabel("Verified Safe")
        self.shield_badge.setObjectName("ShieldSafe")
        if self.identity_card.header_actions is not None:
            self.identity_card.header_actions.addWidget(self.shield_badge)

        id_split = QHBoxLayout()
        id_split.setSpacing(16)

        thumb_box = QFrame()
        thumb_box.setObjectName("ThumbnailBox")
        thumb_box.setFixedSize(172, 172)
        thumb_layout = QVBoxLayout(thumb_box)
        thumb_layout.setContentsMargins(8, 8, 8, 8)
        thumb_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_label = QLabel()
        self.thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_caption = QLabel("Preview")
        self.thumb_caption.setObjectName("MutedText")
        self.thumb_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumb_layout.addWidget(self.thumb_label, 1)
        thumb_layout.addWidget(self.thumb_caption)
        id_split.addWidget(thumb_box)

        id_grid = QGridLayout()
        id_grid.setSpacing(10)

        self.lbl_filename = QLabel("—")
        self.lbl_filename.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_detected_fmt = QLabel("—")
        self.lbl_declared_ext = QLabel("—")
        self.lbl_detected_ext = QLabel("—")
        self.lbl_size = QLabel("—")
        self.lbl_mime = QLabel("—")
        self.lbl_confidence = QLabel("—")
        self.lbl_category = QLabel("—")
        self.lbl_encryption = QLabel("—")
        self.lbl_sha256 = QLabel("—")
        self.lbl_sha256.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        fields = [
            ("Original Filename:", self.lbl_filename, 0, 0),
            ("Detected Format:", self.lbl_detected_fmt, 0, 2),
            ("Declared Extension:", self.lbl_declared_ext, 1, 0),
            ("Detected Extension:", self.lbl_detected_ext, 1, 2),
            ("File Size:", self.lbl_size, 2, 0),
            ("MIME Type:", self.lbl_mime, 2, 2),
            ("Detection Confidence:", self.lbl_confidence, 3, 0),
            ("Category:", self.lbl_category, 3, 2),
            ("Encryption / Password:", self.lbl_encryption, 4, 0),
            ("SHA-256 (unchanged):", self.lbl_sha256, 4, 2),
        ]
        for label_text, val_lbl, r, c in fields:
            k = QLabel(label_text)
            k.setObjectName("MutedText")
            val_lbl.setWordWrap(True)
            val_lbl.setStyleSheet("font-weight: 600;")
            id_grid.addWidget(k, r, c)
            id_grid.addWidget(val_lbl, r, c + 1)
        id_grid.setColumnStretch(1, 1)
        id_grid.setColumnStretch(3, 1)
        id_split.addLayout(id_grid, 1)
        self.identity_card.body_layout.addLayout(id_split)
        self._layout.addWidget(self.identity_card)

        # Structural & Media Characteristics Card
        self.props_card = SectionCard(
            "Structure, Media & Color Characteristics",
            "Page count, dimensions, duration, transparency/alpha, ICC profile, layers, and stream details.",
        )
        self.props_form = QFormLayout()
        self.props_form.setSpacing(6)
        self.props_card.body_layout.addLayout(self.props_form)
        self._layout.addWidget(self.props_card)

        # Fonts Audit Card
        self.fonts_card = SectionCard(
            "Document Fonts Audit",
            "Embedded vs. locally installed fonts. Missing fonts are flagged before conversion.",
        )
        self.fonts_table = QTableWidget(0, 6)
        self.fonts_table.setHorizontalHeaderLabels(
            ["Font Name", "Embedded", "Installed", "Subset", "Style", "Substitute Candidate"]
        )
        self.fonts_table.verticalHeader().setVisible(False)
        self.fonts_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col_i in range(1, 6):
            self.fonts_table.horizontalHeader().setSectionResizeMode(col_i, QHeaderView.ResizeMode.ResizeToContents)
        self.fonts_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.fonts_table.setAlternatingRowColors(True)
        self.fonts_table.setMinimumHeight(140)
        self.fonts_card.body_layout.addWidget(self.fonts_table)
        self._layout.addWidget(self.fonts_card)

        # Metadata Table Card
        self.meta_card = SectionCard("Embedded Metadata")
        self.meta_table = QTableWidget(0, 2)
        self.meta_table.setHorizontalHeaderLabels(["Property", "Value"])
        self.meta_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.meta_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.meta_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.meta_table.setAlternatingRowColors(True)
        self.meta_table.setMinimumHeight(150)
        self.meta_card.body_layout.addWidget(self.meta_table)
        self._layout.addWidget(self.meta_card)

        # Expandable Technical Inspection View
        self.tech_card = SectionCard("Technical Inspection")
        self.tech_toggle_btn = QToolButton()
        self.tech_toggle_btn.setText("Show Technical Details ▾")
        self.tech_toggle_btn.setCheckable(True)
        self.tech_toggle_btn.setChecked(False)
        self.tech_toggle_btn.toggled.connect(self._toggle_technical)

        self.copy_tech_btn = QPushButton("Copy JSON")
        self.copy_tech_btn.setToolTip("Copy full technical inspection JSON to clipboard")
        self.copy_tech_btn.clicked.connect(self._copy_technical_json)

        if self.tech_card.header_actions is not None:
            self.tech_card.header_actions.addWidget(self.copy_tech_btn)
            self.tech_card.header_actions.addWidget(self.tech_toggle_btn)

        self.tech_text = QPlainTextEdit()
        self.tech_text.setReadOnly(True)
        self.tech_text.setMinimumHeight(220)
        self.tech_text.setVisible(False)
        self.tech_card.body_layout.addWidget(self.tech_text)
        self._layout.addWidget(self.tech_card)

        self._layout.addStretch(1)
        self._set_has_data(False)

    def set_files(self, paths: list[Path], inspections: dict[str, FileInspection] | None = None) -> None:
        if inspections:
            self._inspections.update(inspections)
        self.file_combo.blockSignals(True)
        current_key = str(self._current_path) if self._current_path else None
        self.file_combo.clear()
        for p in paths:
            self.file_combo.addItem(p.name, str(p))
        if current_key:
            idx = self.file_combo.findData(current_key)
            if idx >= 0:
                self.file_combo.setCurrentIndex(idx)
        self.file_combo.blockSignals(False)

        if paths:
            selected = Path(self.file_combo.currentData())
            self._current_path = selected
            insp = self._inspections.get(str(selected))
            if insp is not None:
                self.display_inspection(insp)
        else:
            self._current_path = None
            self._set_has_data(False)

    def display_inspection(self, insp: FileInspection) -> None:
        key = str(insp.path)
        self._inspections[key] = insp
        self._current_path = insp.path

        idx = self.file_combo.findData(key)
        if idx < 0:
            self.file_combo.blockSignals(True)
            self.file_combo.addItem(insp.filename, key)
            self.file_combo.setCurrentIndex(self.file_combo.count() - 1)
            self.file_combo.blockSignals(False)
        elif self.file_combo.currentIndex() != idx:
            self.file_combo.blockSignals(True)
            self.file_combo.setCurrentIndex(idx)
            self.file_combo.blockSignals(False)

        self._set_has_data(True)

        # Banners
        if insp.extension_mismatch:
            self.mismatch_banner.set_alert(
                "warning",
                f"Extension Mismatch Detected (.{insp.declared_extension or '?'} vs .{insp.detected_extension})",
                insp.mismatch_details
                or f"File extension says '.{insp.declared_extension}', but magic bytes indicate '{insp.detected_format_name}' (.{insp.detected_extension}). Conversion will use the actual detected format.",
            )
        else:
            self.mismatch_banner.hide()

        if insp.has_dangerous_content:
            lines = [f"[{f.severity.upper()}] {f.category}: {f.description}" for f in insp.dangerous_flags]
            self.dangerous_banner.set_alert(
                "error",
                f"Potentially Dangerous Content Flagged ({len(insp.dangerous_flags)})",
                "\n".join(lines),
            )
        else:
            self.dangerous_banner.hide()

        if insp.is_corrupted:
            self.corruption_banner.set_alert(
                "error",
                "Corrupted or Malformed File",
                insp.corruption_details or "The file failed integrity checks during inspection.",
            )
        else:
            self.corruption_banner.hide()

        if insp.is_encrypted:
            self.encryption_banner.set_alert(
                "warning",
                "Encrypted / Password-Protected File",
                insp.encryption_details or "This file is encrypted or password-protected.",
            )
        else:
            self.encryption_banner.hide()

        # Thumbnail & Security Shield
        thumb_pm = _render_file_thumbnail(insp, self._theme_manager)
        self.thumb_label.setPixmap(thumb_pm)
        self.thumb_caption.setText(
            f".{(insp.detected_extension or 'file').upper()} • {insp.category.value.replace('_', ' ').title()}"
        )
        if insp.has_dangerous_content or insp.is_corrupted:
            self.shield_badge.setObjectName("ShieldWarn")
            self.shield_badge.setText(
                f"Flagged ({len(insp.dangerous_flags)})" if insp.has_dangerous_content else "Corrupted"
            )
        else:
            self.shield_badge.setObjectName("ShieldSafe")
            self.shield_badge.setText("Security Shield: Clean")
        self.shield_badge.style().unpolish(self.shield_badge)
        self.shield_badge.style().polish(self.shield_badge)

        # Core identity
        self.lbl_filename.setText(insp.filename)
        self.lbl_detected_fmt.setText(insp.detected_format_name or insp.detected_extension.upper())
        self.lbl_declared_ext.setText(f".{insp.declared_extension}" if insp.declared_extension else "(none)")
        self.lbl_detected_ext.setText(f".{insp.detected_extension}" if insp.detected_extension else "(unknown)")
        self.lbl_size.setText(f"{format_bytes(insp.file_size_bytes)} ({insp.file_size_bytes:,} bytes)")
        self.lbl_mime.setText(insp.mime_type or "application/octet-stream")
        self.lbl_confidence.setText(f"{insp.confidence * 100:.0f}%")
        self.lbl_category.setText(insp.category.value.replace("_", " ").title())
        self.lbl_encryption.setText(
            f"Protected ({insp.encryption_details})" if insp.is_encrypted else "Not encrypted"
        )
        self.lbl_sha256.setText(insp.sha256[:24] + "…" if len(insp.sha256) > 24 else (insp.sha256 or "—"))
        self.lbl_sha256.setToolTip(insp.sha256)

        # Structural / Media characteristics
        while self.props_form.rowCount():
            self.props_form.removeRow(0)

        prop_rows: list[tuple[str, str]] = []
        if insp.page_count is not None:
            prop_rows.append(("Page Count", str(insp.page_count)))
        if insp.dimensions is not None:
            prop_rows.append(("Dimensions", f"{insp.dimensions[0]} × {insp.dimensions[1]} px"))
        if insp.dpi is not None:
            prop_rows.append(("Resolution (DPI)", f"{insp.dpi[0]:.1f} × {insp.dpi[1]:.1f}"))
        if insp.color_mode:
            depth = f" ({insp.bit_depth}-bit)" if insp.bit_depth else ""
            prop_rows.append(("Color Mode", f"{insp.color_mode}{depth}"))
        if insp.has_alpha is not None:
            prop_rows.append(("Transparency / Alpha", "Yes (alpha channel present)" if insp.has_alpha else "No"))
        if insp.has_icc_profile:
            prop_rows.append(("ICC Color Profile", insp.icc_profile_name or "Embedded ICC profile"))
        if insp.has_exif or insp.has_xmp:
            tags = [t for t, flag in (("EXIF", insp.has_exif), ("XMP", insp.has_xmp)) if flag]
            prop_rows.append(("Camera / Sidecar Tags", ", ".join(tags)))
        if insp.is_animated or insp.frame_count:
            prop_rows.append(("Animation / Frames", f"{insp.frame_count or '?'} frames"))
        if insp.layer_count is not None:
            prop_rows.append(("Layers", str(insp.layer_count)))
        if insp.duration_seconds is not None:
            prop_rows.append(("Duration", f"{insp.duration_seconds:.2f} s"))
        if insp.sample_rate is not None or insp.audio_channels is not None:
            sr = f"{insp.sample_rate} Hz" if insp.sample_rate else "?"
            ch = f"{insp.audio_channels} ch" if insp.audio_channels else "?"
            prop_rows.append(("Audio Format", f"{sr}, {ch}"))
        if insp.streams:
            stream_desc = ", ".join(
                f"{s.get('type', '?')}:{s.get('codec', '?')}" for s in insp.streams[:8]
            )
            prop_rows.append((f"Streams ({len(insp.streams)})", stream_desc))
        if insp.subtitles:
            prop_rows.append(("Subtitles", f"{len(insp.subtitles)} track(s)"))
        if insp.chapters:
            prop_rows.append(("Chapters", f"{len(insp.chapters)} chapter(s)"))
        if insp.archive_entries is not None:
            prop_rows.append(("Archive Entries", str(insp.archive_entries)))
        if insp.geometry_stats:
            stats_str = ", ".join(f"{k}={v}" for k, v in list(insp.geometry_stats.items())[:8])
            prop_rows.append(("Geometry Stats", stats_str))
        if insp.tabular_stats:
            tab_str = ", ".join(f"{k}={v}" for k, v in list(insp.tabular_stats.items())[:8])
            prop_rows.append(("Tabular Stats", tab_str))

        if not prop_rows:
            prop_rows.append(("Characteristics", "Standard file payload (see Technical Details below)"))

        for label_text, value_text in prop_rows:
            val = QLabel(value_text)
            val.setWordWrap(True)
            val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.props_form.addRow(label_text + ":", val)

        # Fonts
        if insp.fonts or insp.missing_fonts:
            self.fonts_card.show()
            rows = list(insp.fonts)
            known_names = {f.name for f in rows}
            self.fonts_table.setRowCount(len(rows) + len([m for m in insp.missing_fonts if m not in known_names]))
            r_idx = 0
            for f in rows:
                self.fonts_table.setItem(r_idx, 0, QTableWidgetItem(f.name))
                self.fonts_table.setItem(r_idx, 1, QTableWidgetItem("Yes" if f.embedded else "No"))
                self.fonts_table.setItem(r_idx, 2, QTableWidgetItem("Yes" if f.installed else "Missing"))
                self.fonts_table.setItem(r_idx, 3, QTableWidgetItem("Yes" if f.subset else "No"))
                self.fonts_table.setItem(r_idx, 4, QTableWidgetItem(f.style or "—"))
                self.fonts_table.setItem(r_idx, 5, QTableWidgetItem(f.substitute_candidate or "—"))
                r_idx += 1
            for mf in insp.missing_fonts:
                if mf in known_names:
                    continue
                self.fonts_table.setItem(r_idx, 0, QTableWidgetItem(mf))
                self.fonts_table.setItem(r_idx, 1, QTableWidgetItem("No"))
                self.fonts_table.setItem(r_idx, 2, QTableWidgetItem("Missing"))
                self.fonts_table.setItem(r_idx, 3, QTableWidgetItem("—"))
                self.fonts_table.setItem(r_idx, 4, QTableWidgetItem("—"))
                self.fonts_table.setItem(r_idx, 5, QTableWidgetItem("—"))
                r_idx += 1
        else:
            self.fonts_card.hide()

        # Metadata
        meta_items = sorted(insp.metadata.items(), key=lambda kv: str(kv[0]))
        self.meta_table.setRowCount(len(meta_items))
        for idx_m, (k, v) in enumerate(meta_items):
            self.meta_table.setItem(idx_m, 0, QTableWidgetItem(str(k)))
            self.meta_table.setItem(idx_m, 1, QTableWidgetItem(str(v)))
        self.meta_card.setVisible(len(meta_items) > 0)

        # Technical JSON
        self.tech_text.setPlainText(json.dumps(insp.to_dict(), indent=2, default=str))

    def _set_has_data(self, has_data: bool) -> None:
        self.empty_banner.setVisible(not has_data)
        self.identity_card.setVisible(has_data)
        self.props_card.setVisible(has_data)
        self.tech_card.setVisible(has_data)
        self.refresh_btn.setEnabled(has_data)
        self.convert_btn.setEnabled(has_data)
        if not has_data:
            for b in (
                self.mismatch_banner,
                self.dangerous_banner,
                self.corruption_banner,
                self.encryption_banner,
            ):
                b.hide()
            self.fonts_card.hide()
            self.meta_card.hide()

    def _on_file_selected(self) -> None:
        data = self.file_combo.currentData()
        if not data:
            return
        self._current_path = Path(data)
        insp = self._inspections.get(data)
        if insp is not None:
            self.display_inspection(insp)

    def _on_reinspect(self) -> None:
        if self._current_path is not None:
            self.reinspect_requested.emit(self._current_path, self.password_edit.text())

    def _on_convert_clicked(self) -> None:
        if self._current_path is not None:
            self.convert_requested.emit(self._current_path)

    def _toggle_technical(self, checked: bool) -> None:
        self.tech_text.setVisible(checked)
        self.tech_toggle_btn.setText("Hide Technical Details ▴" if checked else "Show Technical Details ▾")

    def _copy_technical_json(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.tech_text.toPlainText())
