"""Flagship Home / Dashboard: Hero Strip, Global Search, 2-Col Drop Zone + 2x4 Quick Routes, and 284+ Converter Boxes."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app import APP_NAME, APP_VERSION
from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionStatus,
    FormatCategory,
    FormatSpec,
    PresetConfig,
)
from core.orchestrator import ConversionOrchestrator
from ui.icons import app_logo_pixmap, search_icon, ui_icon
from ui.themes import ThemeManager, ThemeSpec
from ui.widgets import ConverterCard, DropZoneWidget, QuickRouteCard


_POPULAR_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("pdf", "docx", "Editable Word doc"),
    ("docx", "pdf", "Printable fixed PDF"),
    ("png", "webp", "Compact web image"),
    ("heic", "png", "Lossless photo"),
    ("wav", "flac", "Lossless audio"),
    ("mp4", "mkv", "Stream-copy video"),
    ("zip", "7z", "Compact 7z archive"),
    ("svg", "png", "Crisp raster export"),
)

_CATEGORY_PILLS: tuple[tuple[str, tuple[FormatCategory, ...] | None], ...] = (
    ("All", None),
    ("Documents & PDF", (FormatCategory.DOCUMENT,)),
    ("Spreadsheets", (FormatCategory.SPREADSHEET,)),
    ("Presentations", (FormatCategory.PRESENTATION,)),
    ("Ebooks", (FormatCategory.EBOOK,)),
    ("Images & RAW", (FormatCategory.IMAGE,)),
    ("Vectors", (FormatCategory.VECTOR,)),
    ("Audio", (FormatCategory.AUDIO,)),
    ("Video", (FormatCategory.VIDEO,)),
    ("Subtitles", (FormatCategory.SUBTITLE,)),
    ("Archives", (FormatCategory.ARCHIVE,)),
    ("Data & DB", (FormatCategory.DATA, FormatCategory.DATABASE)),
    ("Fonts", (FormatCategory.FONT,)),
    ("3D & CAD", (FormatCategory.CAD_3D,)),
    ("GIS", (FormatCategory.GIS,)),
)


class DashboardPanel(QWidget):
    """Above-the-fold Converter Hub with hero, search, 2-column drop/quick-routes, and 284 converter boxes."""

    files_added = Signal(list, bool)  # paths, recursive
    select_files_requested = Signal()
    select_folder_requested = Signal(bool)  # recursive
    objective_changed = Signal(ConversionObjective)
    preset_applied = Signal(PresetConfig)
    converter_selected = Signal(str)  # canonical extension
    quick_route_selected = Signal(str, str)  # source_ext, target_ext
    navigate_requested = Signal(str)  # screen key

    def __init__(
        self,
        orchestrator: ConversionOrchestrator,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._orchestrator = orchestrator
        self._theme_manager = theme_manager
        self._presets: list[PresetConfig] = []
        self._active_categories: tuple[FormatCategory, ...] | None = None
        self._current_cols: int = 4

        self._all_specs: list[FormatSpec] = []
        self._converter_cards: list[ConverterCard] = []
        self._visible_cards: list[ConverterCard] = []
        self._quick_cards: list[QuickRouteCard] = []

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(90)
        self._search_timer.timeout.connect(self._apply_search_and_category_filter)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self._scroll)

        self._container = QWidget()
        self._scroll.setWidget(self._container)
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(20, 14, 20, 20)
        self._layout.setSpacing(12)

        # 1. Refined Hero Strip (SVG logo + Title + Trust Pills + Action Shortcuts)
        hero_card = QFrame()
        hero_card.setObjectName("HeroCard")
        hero = QHBoxLayout(hero_card)
        hero.setContentsMargins(14, 10, 14, 10)
        hero.setSpacing(12)

        self._logo_badge = QLabel()
        self._logo_badge.setFixedSize(42, 42)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = QLabel(APP_NAME)
        title.setObjectName("PageTitle")
        ver_lbl = QLabel(f"v{APP_VERSION}")
        ver_lbl.setObjectName("ExtPill")
        title_row.addWidget(title)
        title_row.addWidget(ver_lbl)
        title_row.addStretch(1)
        title_col.addLayout(title_row)

        trust_row = QHBoxLayout()
        trust_row.setSpacing(6)
        for pill_txt in ("100% Offline", "284+ Formats", "Zero Telemetry", "Originals Safe"):
            tp = QLabel(pill_txt)
            tp.setObjectName("TrustPill")
            trust_row.addWidget(tp)
        trust_row.addStretch(1)
        title_col.addLayout(trust_row)

        hero.addWidget(self._logo_badge)
        hero.addLayout(title_col, 1)

        self.btn_queue_shortcut = QPushButton("Queue (0)")
        self.btn_queue_shortcut.setToolTip("View active and completed conversion jobs (Ctrl+4)")
        self.btn_queue_shortcut.clicked.connect(lambda: self.navigate_requested.emit("queue"))

        self.btn_explorer = QPushButton("Format Explorer")
        self.btn_explorer.setToolTip("Inspect full compatibility matrix and engines (Ctrl+6)")
        self.btn_explorer.clicked.connect(lambda: self.navigate_requested.emit("explorer"))

        self.btn_settings = QPushButton("Settings")
        self.btn_settings.setToolTip("Themes, performance, watch folders, and defaults (Ctrl+,)")
        self.btn_settings.clicked.connect(lambda: self.navigate_requested.emit("settings"))

        hero.addWidget(self.btn_queue_shortcut)
        hero.addWidget(self.btn_explorer)
        hero.addWidget(self.btn_settings)
        self._layout.addWidget(hero_card)

        # 2. Prominent Global Search Bar + Objective Selector
        search_row = QHBoxLayout()
        search_row.setSpacing(10)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("GlobalSearch")
        self.search_edit.setPlaceholderText(
            "Search 284+ converters or routes (e.g. 'pdf', 'pdf to docx', 'heic', 'flac', 'mp4', 'stl', 'zip') — Ctrl+K"
        )
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("Global Converter Search")
        self.search_edit.textChanged.connect(lambda _txt: self._search_timer.start())

        self.objective_combo = QComboBox()
        self.objective_combo.setMinimumWidth(205)
        self.objective_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.objective_combo.setMinimumContentsLength(18)
        self.objective_combo.setToolTip("Conversion optimization goal")
        for obj in ConversionObjective:
            self.objective_combo.addItem(obj.label, obj.value)
        self.objective_combo.currentIndexChanged.connect(self._on_objective_changed)

        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.objective_combo)
        self._layout.addLayout(search_row)

        # 3. Above-the-Fold 2-Column Top Area: Left (Stepper + DropZone) | Right (2x4 Quick Routes)
        top_split = QHBoxLayout()
        top_split.setSpacing(12)

        left_col = QVBoxLayout()
        left_col.setSpacing(8)

        stepper_frame = QFrame()
        stepper_frame.setObjectName("StepperBar")
        stepper_layout = QHBoxLayout(stepper_frame)
        stepper_layout.setContentsMargins(8, 6, 8, 6)
        stepper_layout.setSpacing(6)
        for step_txt in ("1. Pick / Drop", "2. Review Fidelity", "3. Save Output"):
            pill = QLabel(step_txt)
            pill.setObjectName("StepPill")
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            stepper_layout.addWidget(pill, 1)
        left_col.addWidget(stepper_frame)

        self.drop_zone = DropZoneWidget(compact=True, theme_manager=theme_manager)
        self.drop_zone.paths_dropped.connect(self.files_added.emit)
        self.drop_zone.select_files_clicked.connect(self.select_files_requested.emit)
        self.drop_zone.select_folder_clicked.connect(self.select_folder_requested.emit)
        left_col.addWidget(self.drop_zone, 1)
        top_split.addLayout(left_col, 5)

        right_col = QVBoxLayout()
        right_col.setSpacing(6)
        self.quick_header_lbl = QLabel("Popular 1-Click Conversions")
        self.quick_header_lbl.setObjectName("SectionTitle")
        right_col.addWidget(self.quick_header_lbl)

        self.quick_grid_host = QWidget()
        self.quick_grid = QGridLayout(self.quick_grid_host)
        self.quick_grid.setContentsMargins(0, 0, 0, 0)
        self.quick_grid.setSpacing(8)
        right_col.addWidget(self.quick_grid_host, 1)
        top_split.addLayout(right_col, 6)

        self._layout.addLayout(top_split)

        # 4. Category Filter Pills + All Format Converters Header (immediately visible above the fold!)
        cat_header_row = QHBoxLayout()
        self.converters_title_lbl = QLabel("All Format Converters")
        self.converters_title_lbl.setObjectName("SectionTitle")
        self.match_count_lbl = QLabel("0 converters")
        self.match_count_lbl.setObjectName("MutedText")
        cat_header_row.addWidget(self.converters_title_lbl)
        cat_header_row.addStretch(1)
        cat_header_row.addWidget(self.match_count_lbl)
        self._layout.addLayout(cat_header_row)

        self._cat_group = QButtonGroup(self)
        self._cat_group.setExclusive(True)
        self._cat_buttons: list[tuple[QPushButton, tuple[FormatCategory, ...] | None]] = []

        pills_container = QWidget()
        pills_vbox = QVBoxLayout(pills_container)
        pills_vbox.setContentsMargins(0, 0, 0, 0)
        pills_vbox.setSpacing(6)

        row_hbox = QHBoxLayout()
        row_hbox.setSpacing(6)
        for idx, (label, cats) in enumerate(_CATEGORY_PILLS):
            if idx > 0 and idx % 8 == 0:
                row_hbox.addStretch(1)
                pills_vbox.addLayout(row_hbox)
                row_hbox = QHBoxLayout()
                row_hbox.setSpacing(6)
            btn = QPushButton(label.replace("&", "&&"))
            btn.setObjectName("CategoryPill")
            btn.setCheckable(True)
            btn.setChecked(cats is None)
            btn.clicked.connect(lambda _c=False, c=cats: self._select_category(c))
            self._cat_group.addButton(btn)
            self._cat_buttons.append((btn, cats))
            row_hbox.addWidget(btn)
        row_hbox.addStretch(1)
        pills_vbox.addLayout(row_hbox)
        self._layout.addWidget(pills_container)

        # 5. Clickable Converter Boxes Grid
        self.cards_grid_host = QWidget()
        self.cards_grid = QGridLayout(self.cards_grid_host)
        self.cards_grid.setContentsMargins(0, 0, 0, 0)
        self.cards_grid.setSpacing(10)
        self._layout.addWidget(self.cards_grid_host)

        self.no_results_lbl = QLabel(
            "No converters match your search. Try an extension like 'pdf', 'mp4', 'heic', or 'zip'."
        )
        self.no_results_lbl.setObjectName("MutedText")
        self.no_results_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_results_lbl.setVisible(False)
        self._layout.addWidget(self.no_results_lbl)

        self._layout.addStretch(1)

        theme_manager.theme_changed.connect(self._on_theme_changed)
        self._on_theme_changed(theme_manager.current)

        self._build_cards_catalog()
        self.refresh_presets()

    def _on_theme_changed(self, theme: ThemeSpec) -> None:
        self._logo_badge.setPixmap(app_logo_pixmap(theme.accent, theme.accent_text, size=42))
        self.btn_queue_shortcut.setIcon(ui_icon("queue", theme.text_primary, size=15))
        self.btn_explorer.setIcon(ui_icon("explorer", theme.text_primary, size=15))
        self.btn_settings.setIcon(ui_icon("settings", theme.text_primary, size=15))
        if not self.search_edit.actions():
            self.search_edit.addAction(
                search_icon(theme.text_muted), QLineEdit.ActionPosition.LeadingPosition
            )
        else:
            self.search_edit.actions()[0].setIcon(search_icon(theme.text_muted))

    def focus_search(self) -> None:
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def reset_filters(self) -> None:
        self.search_edit.clear()
        self._active_categories = None
        for btn, cats in self._cat_buttons:
            if cats is None:
                btn.setChecked(True)
                break
        self._apply_search_and_category_filter()

    def _build_cards_catalog(self) -> None:
        statuses = self._orchestrator.get_engine_statuses()
        registry = self._orchestrator.registry

        # Build 2x4 popular 1-click route cards parented to quick_grid_host
        default_opts = ConversionOptions()
        for src, dst, desc in _POPULAR_ROUTES:
            plan = self._orchestrator.planner.plan(
                src,
                dst,
                default_opts,
                engine_statuses=statuses,
            )
            if not plan.is_available:
                continue
            card = QuickRouteCard(
                src,
                dst,
                desc,
                plan.overall_fidelity,
                self._theme_manager,
                parent=self.quick_grid_host,
            )
            card.route_clicked.connect(self.quick_route_selected.emit)
            self._quick_cards.append(card)

        # Build all canonical converter boxes parented to cards_grid_host
        specs = registry.list_formats()
        self._all_specs = specs
        for spec in specs:
            routes = registry.get_routes_from(spec.extension, statuses, available_only=True)
            if not routes:
                routes = registry.get_routes_from(spec.extension, statuses, available_only=False)
            routes_sorted = sorted(routes, key=lambda r: (r.fidelity.rank, -r.priority, r.target_ext))
            top_targets: list[str] = []
            seen_t: set[str] = set()
            for r in routes_sorted:
                if r.target_ext not in seen_t:
                    seen_t.add(r.target_ext)
                    top_targets.append(r.target_ext)
                if len(top_targets) >= 4:
                    break
            card = ConverterCard(
                spec,
                top_targets,
                len(routes),
                self._theme_manager,
                parent=self.cards_grid_host,
            )
            card.converter_clicked.connect(self.converter_selected.emit)
            self._converter_cards.append(card)

        for btn, cats in self._cat_buttons:
            base = btn.text().split(" (")[0]
            if cats is None:
                btn.setText(f"{base} ({len(specs)})")
            else:
                cnt = sum(1 for s in specs if s.category in cats)
                btn.setText(f"{base} ({cnt})")

        self._apply_search_and_category_filter()

    def _select_category(self, cats: tuple[FormatCategory, ...] | None) -> None:
        self._active_categories = cats
        self._apply_search_and_category_filter()

    def _apply_search_and_category_filter(self) -> None:
        query = self.search_edit.text().strip().lower()
        route_query: tuple[str, str] | None = None
        for sep in (" to ", "->", "→"):
            if sep in query:
                parts = [p.strip().lstrip(".") for p in query.split(sep, 1)]
                if len(parts) == 2 and parts[0]:
                    route_query = (parts[0], parts[1])
                    break

        visible_quick: list[QuickRouteCard] = []
        for qcard in self._quick_cards:
            if self._active_categories is not None:
                spec = self._orchestrator.registry.get_format(qcard.source_ext)
                if spec is None or spec.category not in self._active_categories:
                    continue
            if route_query is not None:
                s_q, d_q = route_query
                match = (s_q in qcard.source_ext) and (not d_q or d_q in qcard.target_ext)
            elif query:
                match = (
                    query in qcard.source_ext
                    or query in qcard.target_ext
                    or query in f"{qcard.source_ext} {qcard.target_ext}"
                )
            else:
                match = True
            if match:
                visible_quick.append(qcard)

        self._layout_quick_grid(visible_quick)
        visible_quick_set = set(visible_quick)
        for qcard in self._quick_cards:
            qcard.setVisible(qcard in visible_quick_set)
        self.quick_header_lbl.setVisible(len(visible_quick) > 0)
        self.quick_grid_host.setVisible(len(visible_quick) > 0)

        visible_cards: list[ConverterCard] = []
        for card in self._converter_cards:
            spec = card.spec
            if self._active_categories is not None and spec.category not in self._active_categories:
                continue
            if route_query is not None:
                s_q, d_q = route_query
                match = s_q in spec.extension or any(s_q in a for a in spec.aliases)
                if match and d_q:
                    targets = self._orchestrator.registry.get_supported_targets(
                        spec.extension, self._orchestrator.get_engine_statuses(), available_only=False
                    )
                    match = any(d_q in t for t in targets)
            elif query:
                haystack = " ".join(
                    [
                        spec.extension,
                        spec.name.lower(),
                        spec.description.lower(),
                        " ".join(spec.aliases),
                        " ".join(spec.mime_types),
                        " ".join(spec.capabilities),
                        spec.category.value,
                    ]
                )
                match = query in haystack
            else:
                match = True

            if match:
                visible_cards.append(card)

        self._visible_cards = visible_cards
        self.match_count_lbl.setText(f"Showing {len(visible_cards)} of {len(self._converter_cards)} converters")
        self.no_results_lbl.setVisible(len(visible_cards) == 0)
        self._relayout_converter_grid()
        visible_set = set(visible_cards)
        for card in self._converter_cards:
            card.setVisible(card in visible_set)

    def _compute_columns(self) -> int:
        w = max(600, self.width())
        if w >= 1120:
            return 4
        if w >= 840:
            return 3
        return 2

    def _layout_quick_grid(self, cards: list[QuickRouteCard]) -> None:
        while self.quick_grid.count():
            self.quick_grid.takeAt(0)
        cols = 2
        for idx, card in enumerate(cards):
            self.quick_grid.addWidget(card, idx // cols, idx % cols)
        for c in range(cols):
            self.quick_grid.setColumnStretch(c, 1)

    def _relayout_converter_grid(self) -> None:
        self.cards_grid_host.setUpdatesEnabled(False)
        try:
            while self.cards_grid.count():
                self.cards_grid.takeAt(0)
            cols = self._compute_columns()
            self._current_cols = cols
            for idx, card in enumerate(self._visible_cards):
                self.cards_grid.addWidget(card, idx // cols, idx % cols)
            for c in range(cols):
                self.cards_grid.setColumnStretch(c, 1)
        finally:
            self.cards_grid_host.setUpdatesEnabled(True)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        new_cols = self._compute_columns()
        if new_cols != self._current_cols:
            self._layout_quick_grid([c for c in self._quick_cards if not c.isHidden()])
            self._relayout_converter_grid()

    def set_objective(self, objective: ConversionObjective) -> None:
        idx = self.objective_combo.findData(objective.value)
        if idx >= 0 and self.objective_combo.currentIndex() != idx:
            self.objective_combo.setCurrentIndex(idx)

    def current_objective(self) -> ConversionObjective:
        data = self.objective_combo.currentData()
        try:
            return ConversionObjective(str(data))
        except ValueError:
            return ConversionObjective.PRESERVE_VISUAL

    def _on_objective_changed(self) -> None:
        self.objective_changed.emit(self.current_objective())

    def refresh_presets(self) -> None:
        self._presets = self._orchestrator.presets.list_presets()

    def update_job_summary(self, loaded_count: int, jobs: list) -> None:
        active = sum(
            1
            for j in jobs
            if j.status in {ConversionStatus.PENDING, ConversionStatus.RUNNING, ConversionStatus.PAUSED}
        )
        total = len(jobs)
        if active:
            self.btn_queue_shortcut.setText(f"Queue ({active} active / {total})")
        else:
            self.btn_queue_shortcut.setText(f"Queue ({total})")

    def refresh_recent(self) -> None:
        pass
