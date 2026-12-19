"""Main application window coordinating navigation, shortcuts, background inspection, and themes."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from app import APP_NAME, APP_VERSION
from app.config import AppConfig
from core.jobs import JobManager
from core.models import ConversionJob, ConversionObjective, ConversionResult, FileInspection, PresetConfig
from core.orchestrator import ConversionOrchestrator
from ui.conversion_panel import ConversionPanel
from ui.dashboard import DashboardPanel
from ui.format_explorer import FormatExplorerPanel
from ui.help_panel import HelpPanel
from ui.history_panel import HistoryPanel
from ui.icons import app_logo_pixmap, app_window_icon, ui_icon
from ui.inspector_panel import InspectorPanel
from ui.queue_panel import QueuePanel
from ui.results_panel import ResultsPanel
from ui.settings_panel import SettingsPanel
from ui.themes import ThemeManager, ThemeSpec
from ui.widgets import BackgroundRunner


class MainWindow(QMainWindow):
    """Primary desktop window for Universal File Converter."""

    NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
        ("dashboard", "Dashboard", "Home, drop zone, objectives & presets (Ctrl+1)"),
        ("inspector", "File Inspector", "Magic-byte detection, fonts & security audit (Ctrl+2)"),
        ("convert", "Convert && Options", "Target format, fidelity & adaptive options (Ctrl+3)"),
        ("queue", "Queue && Batch", "Live jobs, progress, pause/cancel/retry (Ctrl+4)"),
        ("results", "Results && Reports", "Verification checks, reports & file actions (Ctrl+5)"),
        ("explorer", "Format Explorer", "Supported formats, routes & engines (Ctrl+6)"),
        ("history", "History", "Local SQLite conversion history (Ctrl+7)"),
        ("settings", "Settings", "Themes, performance, watch folders & diagnostics (Ctrl+8)"),
        ("help", "Help && About", "Guide, shortcuts & licensing (Ctrl+9 / F1)"),
    )

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        job_manager: JobManager,
        config: AppConfig | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.orchestrator = orchestrator
        self.job_manager = job_manager
        self.config = config or orchestrator.config

        prefs = self.orchestrator.preferences.get()
        self.theme_manager = ThemeManager(initial_theme=prefs.theme)
        self.theme_manager.apply_theme(prefs.theme, QApplication.instance())

        self._runner = BackgroundRunner(self, max_threads=4)
        self._loaded_files: list[Path] = []
        self._inspections: dict[str, FileInspection] = {}
        self._nav_history: list[str] = []
        self._current_page_key: str = "dashboard"

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(1320, 860)
        self.setMinimumSize(1020, 680)
        self.setAcceptDrops(True)

        self._build_ui()
        self._build_menus_and_shortcuts()
        self._connect_signals()
        self.navigate("dashboard", record_history=False)
        self._update_status_summary()

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("CentralRoot")
        self.setCentralWidget(central)

        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Left Navigation Sidebar
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(240)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(12, 16, 12, 14)
        side_layout.setSpacing(6)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(8)
        self._sidebar_logo = QLabel()
        self._sidebar_logo.setFixedSize(28, 28)
        brand_col = QVBoxLayout()
        brand_col.setSpacing(1)
        brand_title = QLabel("Universal Converter")
        brand_title.setObjectName("SectionTitle")
        brand_sub = QLabel("Offline • Lossless-First")
        brand_sub.setObjectName("MutedText")
        brand_col.addWidget(brand_title)
        brand_col.addWidget(brand_sub)
        brand_row.addWidget(self._sidebar_logo)
        brand_row.addLayout(brand_col, 1)
        side_layout.addLayout(brand_row)
        side_layout.addSpacing(10)

        self._nav_buttons: dict[str, QPushButton] = {}
        for key, label, tip in self.NAV_ITEMS:
            btn = QPushButton(f"  {label}")
            btn.setObjectName("NavButton")
            btn.setIconSize(QSize(17, 17))
            btn.setProperty("active", False)
            btn.setToolTip(tip)
            btn.setAccessibleName(label)
            btn.clicked.connect(lambda _c=False, k=key: self.navigate(k))
            self._nav_buttons[key] = btn
            side_layout.addWidget(btn)

        side_layout.addStretch(1)

        # Sidebar footer: quick theme switcher & active count
        self.sidebar_files_lbl = QLabel("0 file(s) loaded")
        self.sidebar_files_lbl.setObjectName("MutedText")
        side_layout.addWidget(self.sidebar_files_lbl)

        self.theme_cycle_btn = QPushButton(f"Theme: {self.theme_manager.current.name}")
        self.theme_cycle_btn.setToolTip("Cycle through the 6 built-in themes (Ctrl+T)")
        self.theme_cycle_btn.clicked.connect(self.cycle_theme)
        side_layout.addWidget(self.theme_cycle_btn)

        root_layout.addWidget(sidebar)

        # Right workspace column (Top Navigation Utility Bar + Stacked Pages)
        workspace_col = QVBoxLayout()
        workspace_col.setContentsMargins(0, 0, 0, 0)
        workspace_col.setSpacing(0)

        topbar = QFrame()
        topbar.setObjectName("Sidebar")
        topbar.setStyleSheet("border-right: none; border-bottom: 1px solid rgba(128,128,128,0.2);")
        top_layout = QHBoxLayout(topbar)
        top_layout.setContentsMargins(16, 8, 16, 8)
        top_layout.setSpacing(10)

        self.btn_back = QPushButton("Back")
        self.btn_back.setToolTip("Return to previous screen (Alt+Left)")
        self.btn_back.setEnabled(False)
        self.btn_back.clicked.connect(self.go_back)

        self.breadcrumb_lbl = QLabel("Dashboard")
        self.breadcrumb_lbl.setObjectName("SecondaryText")
        self.breadcrumb_lbl.setStyleSheet("font-weight: 600;")

        self.btn_reset_all = QPushButton("Reset")
        self.btn_reset_all.setToolTip("Clear loaded files, search filters, and reset options")
        self.btn_reset_all.clicked.connect(self.reset_workspace)

        top_layout.addWidget(self.btn_back)
        top_layout.addWidget(self.breadcrumb_lbl, 1)
        top_layout.addWidget(self.btn_reset_all)
        workspace_col.addWidget(topbar)

        # Stacked Workspace
        self.stack = QStackedWidget()
        workspace_col.addWidget(self.stack, 1)
        root_layout.addLayout(workspace_col, 1)

        self.dashboard_panel = DashboardPanel(self.orchestrator, self.theme_manager)
        self.inspector_panel = InspectorPanel(self.theme_manager)
        self.conversion_panel = ConversionPanel(self.orchestrator, self.theme_manager)
        self.queue_panel = QueuePanel(self.job_manager, self.theme_manager)
        self.results_panel = ResultsPanel(self.theme_manager)
        self.explorer_panel = FormatExplorerPanel(
            self.orchestrator.registry,
            self.orchestrator.engine_manager,
            self.theme_manager,
        )
        self.history_panel = HistoryPanel(self.orchestrator, self.theme_manager)
        self.settings_panel = SettingsPanel(self.orchestrator, self.job_manager, self.theme_manager)
        self.help_panel = HelpPanel(self.theme_manager)

        self._pages: dict[str, QWidget] = {
            "dashboard": self.dashboard_panel,
            "inspector": self.inspector_panel,
            "convert": self.conversion_panel,
            "queue": self.queue_panel,
            "results": self.results_panel,
            "explorer": self.explorer_panel,
            "history": self.history_panel,
            "settings": self.settings_panel,
            "help": self.help_panel,
        }
        for key, _, _ in self.NAV_ITEMS:
            self.stack.addWidget(self._pages[key])

        # Status Bar
        status_bar = QStatusBar()
        self.setStatusBar(status_bar)
        self.status_label = QLabel("Ready — 100% offline")
        status_bar.addWidget(self.status_label, 1)

    def _build_menus_and_shortcuts(self) -> None:
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu("&File")
        act_open_files = QAction("Open Files...", self)
        act_open_files.setShortcut(QKeySequence("Ctrl+O"))
        act_open_files.triggered.connect(self.open_files_dialog)
        file_menu.addAction(act_open_files)

        act_open_folder = QAction("Open Folder...", self)
        act_open_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        act_open_folder.triggered.connect(lambda: self.open_folder_dialog(True))
        file_menu.addAction(act_open_folder)

        act_clear_files = QAction("Clear Loaded Files", self)
        act_clear_files.triggered.connect(self.clear_loaded_files)
        file_menu.addAction(act_clear_files)

        file_menu.addSeparator()
        act_quit = QAction("Exit", self)
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        view_menu = menu_bar.addMenu("&View")
        for idx, (key, label, _) in enumerate(self.NAV_ITEMS, start=1):
            act = QAction(label, self)
            act.setShortcut(QKeySequence(f"Ctrl+{idx}"))
            act.triggered.connect(lambda _c=False, k=key: self.navigate(k))
            view_menu.addAction(act)

        theme_menu = menu_bar.addMenu("&Theme")
        for name in self.theme_manager.theme_names:
            act_t = QAction(name, self)
            act_t.triggered.connect(lambda _c=False, n=name: self.set_theme(n))
            theme_menu.addAction(act_t)
        theme_menu.addSeparator()
        act_cycle = QAction("Cycle Theme", self)
        act_cycle.setShortcut(QKeySequence("Ctrl+T"))
        act_cycle.triggered.connect(self.cycle_theme)
        theme_menu.addAction(act_cycle)

        help_menu = menu_bar.addMenu("&Help")
        act_help = QAction("Help & Shortcuts", self)
        act_help.setShortcut(QKeySequence("F1"))
        act_help.triggered.connect(lambda: self.navigate("help"))
        help_menu.addAction(act_help)

        # Extra shortcuts
        sc_settings = QShortcut(QKeySequence("Ctrl+,"), self)
        sc_settings.activated.connect(lambda: self.navigate("settings"))

        sc_convert = QShortcut(QKeySequence("Ctrl+Return"), self)
        sc_convert.activated.connect(self._trigger_convert_shortcut)

        sc_search_k = QShortcut(QKeySequence("Ctrl+K"), self)
        sc_search_k.activated.connect(self._focus_global_search)

        sc_search_f = QShortcut(QKeySequence("Ctrl+F"), self)
        sc_search_f.activated.connect(self._focus_global_search)

        sc_back = QShortcut(QKeySequence("Alt+Left"), self)
        sc_back.activated.connect(self.go_back)

    def _connect_signals(self) -> None:
        self.theme_manager.theme_changed.connect(self._on_theme_changed)
        self._on_theme_changed(self.theme_manager.current)
        self.dashboard_panel.files_added.connect(self.add_paths)
        self.dashboard_panel.select_files_requested.connect(self.open_files_dialog)
        self.dashboard_panel.select_folder_requested.connect(self.open_folder_dialog)
        self.dashboard_panel.objective_changed.connect(self._on_dashboard_objective_changed)
        self.dashboard_panel.preset_applied.connect(self._on_preset_applied)
        self.dashboard_panel.converter_selected.connect(self._on_converter_box_clicked)
        self.dashboard_panel.quick_route_selected.connect(self._on_quick_route_clicked)
        self.dashboard_panel.navigate_requested.connect(self.navigate)

        self.inspector_panel.convert_requested.connect(lambda _p: self.navigate("convert"))
        self.inspector_panel.reinspect_requested.connect(self._reinspect_file)
        self.inspector_panel.back_requested.connect(self.go_back)
        self.inspector_panel.reset_requested.connect(self.reset_workspace)

        self.conversion_panel.convert_jobs_requested.connect(self._submit_jobs)
        self.conversion_panel.files_dropped.connect(self._add_paths_to_convert)
        self.conversion_panel.preset_saved.connect(self.dashboard_panel.refresh_presets)
        self.conversion_panel.back_requested.connect(self.go_back)
        self.conversion_panel.reset_requested.connect(self.reset_workspace)

        self.queue_panel.result_selected.connect(self._show_result)
        self.queue_panel.queue_changed.connect(self._on_queue_changed)

        self.results_panel.back_requested.connect(self.go_back)
        self.results_panel.reset_requested.connect(self.reset_workspace)

        self.explorer_panel.use_target_requested.connect(self._use_explorer_target)
        self.explorer_panel.convert_source_requested.connect(self._on_converter_box_clicked)
        self.history_panel.reload_source_requested.connect(lambda p: self.add_paths([p], False))
        self.settings_panel.preferences_saved.connect(self._on_preferences_saved)

    def navigate(self, key: str, record_history: bool = True) -> None:
        widget = self._pages.get(key)
        if widget is None:
            return
        if record_history and self._current_page_key and self._current_page_key != key:
            self._nav_history.append(self._current_page_key)
        self._current_page_key = key
        self.btn_back.setEnabled(len(self._nav_history) > 0)
        label_map = {k: lbl.replace("&&", "&") for k, lbl, _ in self.NAV_ITEMS}
        self.breadcrumb_lbl.setText(label_map.get(key, key.title()))

        self.stack.setCurrentWidget(widget)
        t = self.theme_manager.current
        for k, btn in self._nav_buttons.items():
            is_active = k == key
            btn.setProperty("active", is_active)
            btn.setIcon(ui_icon(k, t.accent if is_active else t.text_secondary, size=17))
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if key == "history":
            self.history_panel.refresh_history()
        elif key == "dashboard":
            self.dashboard_panel.refresh_recent()
            self.dashboard_panel.update_job_summary(len(self._loaded_files), self.job_manager.list_jobs())

    def _on_theme_changed(self, theme: ThemeSpec) -> None:
        self.theme_cycle_btn.setText(f"Theme: {theme.name}")
        self.theme_cycle_btn.setIcon(ui_icon("theme", theme.text_primary, size=15))
        self.btn_back.setIcon(ui_icon("back", theme.text_primary, size=15))
        self.btn_reset_all.setIcon(ui_icon("reset", theme.text_primary, size=15))
        self._sidebar_logo.setPixmap(app_logo_pixmap(theme.accent, theme.accent_text, size=28))
        self.setWindowIcon(app_window_icon(theme.accent, theme.accent_text))
        for k, btn in self._nav_buttons.items():
            is_active = k == self._current_page_key
            btn.setIcon(ui_icon(k, theme.accent if is_active else theme.text_secondary, size=17))

    def go_back(self) -> None:
        if self._nav_history:
            prev = self._nav_history.pop()
            self.navigate(prev, record_history=False)
        elif self._current_page_key != "dashboard":
            self.navigate("dashboard", record_history=False)

    def reset_workspace(self) -> None:
        self.clear_loaded_files()
        self.conversion_panel.reset_options()
        self.dashboard_panel.reset_filters()
        self._nav_history.clear()
        self.navigate("dashboard", record_history=False)
        self.status_label.setText("Workspace reset — ready")

    def set_theme(self, name: str) -> None:
        self.theme_manager.apply_theme(name, QApplication.instance())
        self.orchestrator.preferences.update(theme=name)
        self.settings_panel.load_from_preferences()

    def cycle_theme(self) -> None:
        names = self.theme_manager.theme_names
        cur = self.theme_manager.current.name
        next_idx = (names.index(cur) + 1) % len(names) if cur in names else 0
        self.set_theme(names[next_idx])

    def open_files_dialog(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Select Files to Convert")
        if files:
            self.add_paths([Path(f) for f in files], recursive=False)

    def open_folder_dialog(self, recursive: bool = True) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Folder to Convert")
        if folder:
            self.add_paths([Path(folder)], recursive=recursive)

    def clear_loaded_files(self) -> None:
        self._loaded_files.clear()
        self._inspections.clear()
        self.inspector_panel.set_files([], {})
        self.conversion_panel.set_files([], {})
        self._update_status_summary()

    def add_paths(
        self,
        paths: list[Path],
        recursive: bool = True,
        target_page: str | None = None,
    ) -> None:
        """Expand dropped/selected files and folders, then inspect asynchronously off the UI thread."""
        self.status_label.setText("Scanning selected files...")

        def _expand_and_inspect() -> tuple[list[Path], dict[str, FileInspection]]:
            discovered: list[Path] = []
            seen: set[str] = {str(p.resolve()) for p in self._loaded_files}
            for raw in paths:
                p = Path(raw)
                if p.is_file():
                    key = str(p.resolve())
                    if key not in seen:
                        seen.add(key)
                        discovered.append(p)
                elif p.is_dir():
                    it = p.rglob("*") if recursive else p.glob("*")
                    for child in it:
                        if child.is_file():
                            key = str(child.resolve())
                            if key not in seen:
                                seen.add(key)
                                discovered.append(child)

            inspections: dict[str, FileInspection] = {}
            for item in discovered:
                inspections[str(item)] = self.orchestrator.inspect_file(item)
            return discovered, inspections

        def _on_done(res: tuple[list[Path], dict[str, FileInspection]]) -> None:
            new_files, new_inspections = res
            if not new_files:
                self.status_label.setText("No new files found.")
                return
            self._loaded_files.extend(new_files)
            self._inspections.update(new_inspections)
            self.inspector_panel.set_files(self._loaded_files, self._inspections)
            self.conversion_panel.set_files(self._loaded_files, self._inspections)
            self._update_status_summary()
            self.status_label.setText(f"Loaded and inspected {len(new_files)} file(s).")
            dest_page = target_page or ("inspector" if len(new_files) == 1 else "convert")
            self.navigate(dest_page)

        def _on_err(err: str) -> None:
            self.status_label.setText("Inspection error.")
            QMessageBox.warning(self, "File Inspection Error", err.splitlines()[0])

        self._runner.submit(_expand_and_inspect, on_success=_on_done, on_error=_on_err)

    def _add_paths_to_convert(self, paths: list[Path], recursive: bool) -> None:
        self.add_paths(paths, recursive=recursive, target_page="convert")

    def _focus_global_search(self) -> None:
        self.navigate("dashboard")
        self.dashboard_panel.focus_search()

    def _on_converter_box_clicked(self, source_ext: str) -> None:
        self.conversion_panel.set_guided_converter(source_ext, None)
        self.navigate("convert")

    def _on_quick_route_clicked(self, source_ext: str, target_ext: str) -> None:
        self.conversion_panel.set_guided_converter(source_ext, target_ext)
        self.navigate("convert")

    def _reinspect_file(self, path: Path, _password: str) -> None:
        self.status_label.setText(f"Re-inspecting {path.name}...")

        def _do() -> FileInspection:
            return self.orchestrator.inspect_file(path)

        def _done(insp: FileInspection) -> None:
            self._inspections[str(path)] = insp
            self.inspector_panel.display_inspection(insp)
            self.conversion_panel.set_files(self._loaded_files, self._inspections)
            self.status_label.setText(f"Re-inspected {path.name}.")

        self._runner.submit(_do, on_success=_done)

    def _on_dashboard_objective_changed(self, objective: ConversionObjective) -> None:
        self.conversion_panel.set_objective(objective)

    def _on_preset_applied(self, preset: PresetConfig) -> None:
        self.dashboard_panel.set_objective(preset.objective)
        self.conversion_panel.apply_preset(preset)
        self.navigate("convert")

    def _use_explorer_target(self, ext: str) -> None:
        self.conversion_panel.select_target_ext(ext)
        self.navigate("convert")

    def _submit_jobs(self, jobs_payload: list) -> None:
        submitted: list[ConversionJob] = self.job_manager.submit_batch(jobs_payload)
        self.queue_panel.refresh_all()
        self._update_status_summary()
        self.status_label.setText(f"Queued {len(submitted)} conversion job(s).")
        self.navigate("queue")

    def _on_queue_changed(self) -> None:
        jobs = self.job_manager.list_jobs()
        self.dashboard_panel.update_job_summary(len(self._loaded_files), jobs)
        self.dashboard_panel.refresh_recent()
        # Automatically surface latest finished result in Results panel
        for job in reversed(jobs):
            if job.result is not None and not getattr(job, "_ui_recorded", False):
                setattr(job, "_ui_recorded", True)
                self.results_panel.add_result(job.result)
        self._update_status_summary()

    def _show_result(self, result: ConversionResult) -> None:
        self.results_panel.display_result(result)
        self.navigate("results")

    def _on_preferences_saved(self) -> None:
        prefs = self.orchestrator.preferences.get()
        self.conversion_panel._apply_preferences_defaults()
        self.history_panel.retention_spin.setValue(prefs.history_retention_days)

    def _trigger_convert_shortcut(self) -> None:
        if self.stack.currentWidget() is self.conversion_panel:
            self.conversion_panel.btn_convert.click()
        else:
            self.navigate("convert")

    def _update_status_summary(self) -> None:
        jobs = self.job_manager.list_jobs()
        self.sidebar_files_lbl.setText(f"{len(self._loaded_files)} file(s) loaded")
        self.dashboard_panel.update_job_summary(len(self._loaded_files), jobs)

    # Global drag-and-drop fallback on MainWindow
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        paths = [Path(u.toLocalFile()) for u in urls if u.isLocalFile() and u.toLocalFile()]
        if paths:
            self.add_paths(paths, recursive=True)
            event.acceptProposedAction()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._runner.wait_all(2000)
        super().closeEvent(event)
