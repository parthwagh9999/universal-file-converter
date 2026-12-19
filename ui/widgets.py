"""Reusable theme-aware PySide6 widgets and off-UI-thread task helpers."""

from __future__ import annotations

import traceback
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent, QFontMetrics, QMouseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.models import ConversionStatus, FidelityLevel, FormatCategory, FormatSpec
from ui.icons import category_pixmap, ui_icon, ui_pixmap
from ui.themes import ThemeManager, ThemeSpec


class _WorkerSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)


class _FunctionRunnable(QRunnable):
    def __init__(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self.signals = _WorkerSignals()

    def run(self) -> None:
        try:
            result = self._fn(*self._args, **self._kwargs)
            self.signals.finished.emit(result)
        except Exception as exc:
            detail = f"{exc}\n{traceback.format_exc()}"
            self.signals.failed.emit(detail)


class BackgroundRunner(QObject):
    """Runs arbitrary callables off the UI thread via QThreadPool and delivers results on Qt signals."""

    def __init__(self, parent: QObject | None = None, max_threads: int = 4) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, max_threads))
        self._active: set[_FunctionRunnable] = set()

    def submit(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> None:
        runnable = _FunctionRunnable(fn, *args, **kwargs)
        self._active.add(runnable)

        def _cleanup_and_ok(res: Any) -> None:
            self._active.discard(runnable)
            if on_success is not None:
                on_success(res)

        def _cleanup_and_err(err: str) -> None:
            self._active.discard(runnable)
            if on_error is not None:
                on_error(err)

        runnable.signals.finished.connect(_cleanup_and_ok)
        runnable.signals.failed.connect(_cleanup_and_err)
        self._pool.start(runnable)

    def wait_all(self, timeout_ms: int = 3000) -> None:
        self._pool.waitForDone(timeout_ms)


def format_bytes(size: int | float) -> str:
    """Human-readable byte formatter."""
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} TB"


class SectionCard(QFrame):
    """Standard rounded surface card with optional title and subtitle."""

    def __init__(
        self,
        title: str = "",
        subtitle: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SectionCard")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(16, 14, 16, 14)
        self._layout.setSpacing(10)

        if title or subtitle:
            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            title_box = QVBoxLayout()
            title_box.setSpacing(2)
            if title:
                self.title_label = QLabel(title)
                self.title_label.setObjectName("SectionTitle")
                title_box.addWidget(self.title_label)
            else:
                self.title_label = None
            if subtitle:
                self.subtitle_label = QLabel(subtitle)
                self.subtitle_label.setObjectName("MutedText")
                self.subtitle_label.setWordWrap(True)
                title_box.addWidget(self.subtitle_label)
            else:
                self.subtitle_label = None
            header.addLayout(title_box, 1)
            self.header_actions = QHBoxLayout()
            self.header_actions.setSpacing(8)
            header.addLayout(self.header_actions)
            self._layout.addLayout(header)
        else:
            self.title_label = None
            self.subtitle_label = None
            self.header_actions = None

        self.body_layout = QVBoxLayout()
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(8)
        self._layout.addLayout(self.body_layout)


class StatCard(QFrame):
    """Compact metric display card."""

    def __init__(
        self,
        label: str,
        value: str = "0",
        hint: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StatCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(4)

        self.label_widget = QLabel(label)
        self.label_widget.setObjectName("MutedText")
        self.value_widget = QLabel(value)
        self.value_widget.setObjectName("StatValue")
        layout.addWidget(self.label_widget)
        layout.addWidget(self.value_widget)

        self.hint_widget = QLabel(hint)
        self.hint_widget.setObjectName("MutedText")
        self.hint_widget.setVisible(bool(hint))
        layout.addWidget(self.hint_widget)

    def set_value(self, value: str, hint: str | None = None) -> None:
        self.value_widget.setText(value)
        if hint is not None:
            self.hint_widget.setText(hint)
            self.hint_widget.setVisible(bool(hint))


class FidelityBadge(QLabel):
    """Color-coded pill badge representing FidelityLevel."""

    def __init__(
        self,
        fidelity: FidelityLevel = FidelityLevel.UNSUPPORTED,
        theme_manager: ThemeManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._fidelity = fidelity
        self._theme_manager = theme_manager
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if theme_manager is not None:
            theme_manager.theme_changed.connect(self._on_theme_changed)
        self.set_fidelity(fidelity)

    def set_fidelity(self, fidelity: FidelityLevel) -> None:
        self._fidelity = fidelity
        self.setText(fidelity.label)
        self.setAccessibleName(f"Fidelity {fidelity.label}")
        if self._theme_manager is not None:
            self._apply_style(self._theme_manager.current)
        else:
            self.setStyleSheet(
                "padding: 3px 10px; border-radius: 10px; font-weight: 600; font-size: 11px;"
                "background: #1E3A5F; color: #93C5FD;"
            )

    def _on_theme_changed(self, theme: ThemeSpec) -> None:
        self._apply_style(theme)

    def _apply_style(self, t: ThemeSpec) -> None:
        colors = {
            FidelityLevel.LOSSLESS: (t.badge_lossless_fg, t.badge_lossless_bg),
            FidelityLevel.HIGH_FIDELITY: (t.badge_high_fg, t.badge_high_bg),
            FidelityLevel.LOSSY: (t.badge_lossy_fg, t.badge_lossy_bg),
            FidelityLevel.PARTIAL: (t.badge_partial_fg, t.badge_partial_bg),
            FidelityLevel.UNSUPPORTED: (t.badge_unsupported_fg, t.badge_unsupported_bg),
        }
        fg, bg = colors.get(self._fidelity, (t.text_primary, t.bg_elevated))
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {fg}; "
            f"border-radius: 10px; padding: 2px 10px; font-size: 11px; font-weight: 700;"
        )


class StatusBadge(QLabel):
    """Color-coded pill badge representing ConversionStatus."""

    def __init__(
        self,
        status: ConversionStatus = ConversionStatus.PENDING,
        theme_manager: ThemeManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._status = status
        self._theme_manager = theme_manager
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if theme_manager is not None:
            theme_manager.theme_changed.connect(self._on_theme_changed)
        self.set_status(status)

    def set_status(self, status: ConversionStatus) -> None:
        self._status = status
        self.setText(status.value.capitalize())
        if self._theme_manager is not None:
            self._apply_style(self._theme_manager.current)

    def _on_theme_changed(self, theme: ThemeSpec) -> None:
        self._apply_style(theme)

    def _apply_style(self, t: ThemeSpec) -> None:
        mapping = {
            ConversionStatus.PENDING: (t.text_secondary, t.bg_elevated),
            ConversionStatus.RUNNING: (t.info, t.info_bg),
            ConversionStatus.PAUSED: (t.warning, t.warning_bg),
            ConversionStatus.COMPLETED: (t.success, t.success_bg),
            ConversionStatus.FAILED: (t.error, t.error_bg),
            ConversionStatus.CANCELLED: (t.text_muted, t.bg_sidebar),
            ConversionStatus.SKIPPED: (t.warning, t.warning_bg),
        }
        fg, bg = mapping.get(self._status, (t.text_primary, t.bg_elevated))
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {fg}; "
            f"border-radius: 10px; padding: 2px 10px; font-size: 11px; font-weight: 700;"
        )


class AlertBanner(QFrame):
    """Contextual alert banner supporting info, success, warning, and error severities."""

    def __init__(
        self,
        severity: str = "info",
        title: str = "",
        message: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AlertBanner")
        self.setProperty("severity", severity)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        self.title_label = QLabel(title)
        self.title_label.setStyleSheet("font-weight: 700;")
        self.title_label.setWordWrap(True)
        self.message_label = QLabel(message)
        self.message_label.setWordWrap(True)
        text_col.addWidget(self.title_label)
        text_col.addWidget(self.message_label)
        layout.addLayout(text_col, 1)

        self.action_layout = QHBoxLayout()
        self.action_layout.setSpacing(6)
        layout.addLayout(self.action_layout)

        if not title and not message:
            self.hide()

    def set_alert(self, severity: str, title: str, message: str) -> None:
        self.setProperty("severity", severity)
        self.style().unpolish(self)
        self.style().polish(self)
        self.title_label.setText(title)
        self.message_label.setText(message)
        if self.parent() is not None:
            self.show()


class ElidedPathLabel(QLabel):
    """Single-line middle-elided label for long file paths with full-path tooltip."""

    def __init__(self, text: str = "—", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full_text = text or "—"
        self.setToolTip(self._full_text)
        self._update_elision()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elision()

    def _update_elision(self) -> None:
        avail = max(40, self.width() - 4)
        fm = QFontMetrics(self.font())
        super().setText(fm.elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, avail))


class DropZoneWidget(QFrame):
    """Compact, inviting drag-and-drop file/folder landing zone with SVG upload mark."""

    paths_dropped = Signal(list, bool)  # (list[Path], recursive_folders)
    select_files_clicked = Signal()
    select_folder_clicked = Signal(bool)  # recursive

    def __init__(
        self,
        compact: bool = False,
        theme_manager: ThemeManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme_manager = theme_manager
        self.setObjectName("DropZone")
        self.setProperty("dragActive", False)
        self.setAcceptDrops(True)
        self.setMinimumHeight(148 if compact else 172)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("Drag and drop files or folders here")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        layout.addStretch(1)

        self.upload_icon_lbl = QLabel(self)
        self.upload_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.upload_icon_lbl)

        headline = QLabel("Drop any file or folder here")
        headline.setObjectName("SectionTitle")
        headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        headline.setWordWrap(True)
        layout.addWidget(headline)

        sub = QLabel(
            "Or pick a converter card below. 100% offline — original files stay untouched."
        )
        sub.setObjectName("MutedText")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setWordWrap(True)
        layout.addWidget(sub)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.select_files_btn = QPushButton("Select Files...")
        self.select_files_btn.setObjectName("PrimaryButton")
        self.select_files_btn.setToolTip("Browse and add one or more files (Ctrl+O)")
        self.select_files_btn.setAccessibleName("Select Files")
        self.select_files_btn.clicked.connect(self.select_files_clicked.emit)

        self.select_folder_btn = QPushButton("Select Folder...")
        self.select_folder_btn.setToolTip("Browse and add all supported files from a folder (Ctrl+Shift+O)")
        self.select_folder_btn.setAccessibleName("Select Folder")
        self.select_folder_btn.clicked.connect(
            lambda: self.select_folder_clicked.emit(self.recursive_checkbox.isChecked())
        )

        self.recursive_checkbox = QCheckBox("Subfolders")
        self.recursive_checkbox.setChecked(True)
        self.recursive_checkbox.setToolTip("When adding or dropping a folder, scan subfolders recursively")

        btn_row.addWidget(self.select_files_btn)
        btn_row.addWidget(self.select_folder_btn)
        btn_row.addWidget(self.recursive_checkbox)
        layout.addLayout(btn_row)
        layout.addStretch(1)

        if theme_manager is not None:
            theme_manager.theme_changed.connect(self._apply_theme_icons)
            self._apply_theme_icons(theme_manager.current)

    def _apply_theme_icons(self, theme: ThemeSpec) -> None:
        self.upload_icon_lbl.setPixmap(ui_pixmap("upload", theme.accent, size=32))
        self.select_files_btn.setIcon(ui_icon("file", theme.accent_text, size=15))
        self.select_folder_btn.setIcon(ui_icon("folder", theme.text_primary, size=15))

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
            self.paths_dropped.emit(paths, self.recursive_checkbox.isChecked())
            event.acceptProposedAction()
        else:
            event.ignore()


class QuickRouteCard(QFrame):
    """Clickable 1-click popular conversion route card (e.g. PDF -> DOCX)."""

    route_clicked = Signal(str, str)  # source_ext, target_ext

    def __init__(
        self,
        source_ext: str,
        target_ext: str,
        subtitle: str,
        fidelity: FidelityLevel,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.source_ext = source_ext.lower()
        self.target_ext = target_ext.lower()
        self.setObjectName("QuickRouteCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(210)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(6)
        route_lbl = QLabel(f"{self.source_ext.upper()} → {self.target_ext.upper()}")
        route_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        badge = FidelityBadge(fidelity, theme_manager, parent=self)
        top.addWidget(route_lbl, 1)
        top.addWidget(badge)
        layout.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        sub_lbl = QLabel(subtitle)
        sub_lbl.setObjectName("MutedText")
        bottom.addWidget(sub_lbl, 1)

        self.action_btn = QPushButton("Convert →")
        self.action_btn.setObjectName("CardActionButton")
        self.action_btn.clicked.connect(
            lambda: self.route_clicked.emit(self.source_ext, self.target_ext)
        )
        bottom.addWidget(self.action_btn)
        layout.addLayout(bottom)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.route_clicked.emit(self.source_ext, self.target_ext)
            event.accept()
            return
        super().mousePressEvent(event)


class ConverterCard(QFrame):
    """Clickable converter card representing one canonical format with icon, targets, and CTA."""

    converter_clicked = Signal(str)  # canonical source extension

    def __init__(
        self,
        spec: FormatSpec,
        top_targets: list[str],
        route_count: int,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.spec = spec
        self._theme_manager = theme_manager
        self.setObjectName("ConverterCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(210)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 10)
        layout.setSpacing(6)

        # Header: SVG category icon + .EXT pill + category label
        top = QHBoxLayout()
        top.setSpacing(8)
        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(32, 32)
        self._refresh_icon(theme_manager.current)
        theme_manager.theme_changed.connect(self._refresh_icon)

        ext_pill = QLabel(f".{spec.extension.upper()}")
        ext_pill.setObjectName("ExtPill")

        cat_lbl = QLabel(spec.category.value.replace("_", " ").title())
        cat_lbl.setObjectName("MutedText")
        cat_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        top.addWidget(self.icon_lbl)
        top.addWidget(ext_pill)
        top.addStretch(1)
        top.addWidget(cat_lbl)
        layout.addLayout(top)

        # Format human name
        name_lbl = QLabel(spec.name)
        name_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        name_lbl.setWordWrap(True)
        layout.addWidget(name_lbl)

        # Plain-English description + top target pills
        targets_txt = (
            "To: " + ", ".join(t.upper() for t in top_targets[:4])
            if top_targets
            else (spec.description or f"{route_count} conversion route(s)")
        )
        desc_text = spec.description.strip()
        if desc_text and top_targets:
            summary_line = f"{desc_text} • {targets_txt}"
        elif desc_text:
            summary_line = desc_text
        else:
            summary_line = f"{targets_txt} ({route_count} routes)"

        info_lbl = QLabel(summary_line)
        info_lbl.setObjectName("MutedText")
        info_lbl.setWordWrap(True)
        info_lbl.setMinimumHeight(30)
        layout.addWidget(info_lbl)

        self.convert_btn = QPushButton("Click to Convert →")
        self.convert_btn.setObjectName("CardActionButton")
        self.convert_btn.setToolTip(f"Open .{spec.extension.upper()} converter")
        self.convert_btn.clicked.connect(lambda: self.converter_clicked.emit(self.spec.extension))
        layout.addWidget(self.convert_btn)

    def _refresh_icon(self, theme: ThemeSpec) -> None:
        self.icon_lbl.setPixmap(
            category_pixmap(self.spec.category, theme.accent, theme.accent_soft, size=32)
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.converter_clicked.emit(self.spec.extension)
            event.accept()
            return
        super().mousePressEvent(event)
