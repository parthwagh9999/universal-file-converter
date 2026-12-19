"""Format Explorer panel: searchable catalog of formats, routes, fidelity, and engine coverage."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.engine_manager import EngineManager
from core.models import EngineStatus, FormatCategory, FormatSpec
from core.registry import AdapterRegistry
from ui.themes import ThemeManager
from ui.widgets import FidelityBadge, SectionCard, StatCard


class FormatExplorerPanel(QWidget):
    """Interactive browser for supported formats, conversion routes, coverage stats, and engines."""

    use_target_requested = Signal(str)  # canonical extension
    convert_source_requested = Signal(str)  # canonical extension

    def __init__(
        self,
        registry: AdapterRegistry,
        engine_manager: EngineManager,
        theme_manager: ThemeManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = registry
        self._engine_manager = engine_manager
        self._theme_manager = theme_manager
        self._statuses: dict[str, EngineStatus] = {}
        self._formats: list[FormatSpec] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(14)

        # Header
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Format & Engine Explorer")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            "Browse canonical file formats, verified conversion routes, fidelity levels, and local engine availability."
        )
        subtitle.setObjectName("MutedText")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header.addLayout(title_col, 1)

        self.refresh_btn = QPushButton("Re-probe Engines && Refresh")
        self.refresh_btn.setToolTip("Re-detect installed Python libraries and external CLI engines")
        self.refresh_btn.clicked.connect(lambda: self.refresh_data(force_refresh=True))
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        # Coverage Stat Cards
        stats_row = QHBoxLayout()
        stats_row.setSpacing(10)
        self.stat_formats = StatCard("Canonical Formats", "0")
        self.stat_convertible = StatCard("Convertible Extensions", "0")
        self.stat_routes = StatCard("Available Routes", "0")
        self.stat_engines = StatCard("Engines Ready", "0")
        for card in (self.stat_formats, self.stat_convertible, self.stat_routes, self.stat_engines):
            stats_row.addWidget(card)
        root.addLayout(stats_row)

        # Main Tabs: Formats & Routes | Engines & Licenses
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # --- Tab 1: Formats & Routes ---
        fmt_tab = QWidget()
        fmt_layout = QVBoxLayout(fmt_tab)
        fmt_layout.setContentsMargins(12, 12, 12, 12)
        fmt_layout.setSpacing(10)

        # Search & filter bar
        filter_row = QHBoxLayout()
        filter_row.setSpacing(10)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search by extension, format name, MIME type, or capability (e.g. icc, alpha, pdf)...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._apply_filters)

        self.category_combo = QComboBox()
        self.category_combo.addItem("All Categories", None)
        for cat in FormatCategory:
            self.category_combo.addItem(cat.value.replace("_", " ").title(), cat.value)
        self.category_combo.currentIndexChanged.connect(self._apply_filters)

        self.avail_only_chk = QCheckBox("Available routes only")
        self.avail_only_chk.setChecked(False)
        self.avail_only_chk.toggled.connect(self._on_format_selected)

        filter_row.addWidget(self.search_input, 2)
        filter_row.addWidget(self.category_combo, 1)
        filter_row.addWidget(self.avail_only_chk)
        fmt_layout.addLayout(filter_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        fmt_layout.addWidget(splitter, 1)

        # Left: Formats table (spacious 4 columns so names never truncate!)
        self.formats_table = QTableWidget(0, 4)
        self.formats_table.setHorizontalHeaderLabels(
            ["Ext", "Format Name", "Category", "Routes"]
        )
        self.formats_table.verticalHeader().setVisible(False)
        self.formats_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.formats_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.formats_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.formats_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.formats_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.formats_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.formats_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.formats_table.setAlternatingRowColors(True)
        self.formats_table.itemSelectionChanged.connect(self._on_format_selected)
        splitter.addWidget(self.formats_table)

        # Right: Selected format details & routes
        detail_card = SectionCard("Format Details & Routes")
        self.detail_title = QLabel("Select a format to view capabilities and routes")
        self.detail_title.setObjectName("SectionTitle")
        self.detail_desc = QLabel("")
        self.detail_desc.setObjectName("MutedText")
        self.detail_desc.setWordWrap(True)
        self.detail_caps = QLabel("")
        self.detail_caps.setWordWrap(True)

        self.convert_src_btn = QPushButton("Convert This Format →")
        self.convert_src_btn.setEnabled(False)
        self.convert_src_btn.clicked.connect(self._emit_convert_source)

        self.use_target_btn = QPushButton("Use as Target →")
        self.use_target_btn.setObjectName("PrimaryButton")
        self.use_target_btn.setEnabled(False)
        self.use_target_btn.clicked.connect(self._emit_use_target)
        if detail_card.header_actions is not None:
            detail_card.header_actions.addWidget(self.convert_src_btn)
            detail_card.header_actions.addWidget(self.use_target_btn)

        detail_card.body_layout.addWidget(self.detail_title)
        detail_card.body_layout.addWidget(self.detail_desc)
        detail_card.body_layout.addWidget(self.detail_caps)

        self.routes_table = QTableWidget(0, 5)
        self.routes_table.setHorizontalHeaderLabels(
            ["Dir", "Format", "Fidelity", "Engine", "Status / Notes"]
        )
        self.routes_table.verticalHeader().setVisible(False)
        self.routes_table.verticalHeader().setDefaultSectionSize(32)
        self.routes_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.routes_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.routes_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.routes_table.setColumnWidth(2, 110)
        self.routes_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.routes_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.routes_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.routes_table.setAlternatingRowColors(True)
        detail_card.body_layout.addWidget(self.routes_table, 1)

        splitter.addWidget(detail_card)
        splitter.setSizes([520, 540])
        self.tabs.addTab(fmt_tab, "Formats && Routes")

        # --- Tab 2: Engines & Availability ---
        eng_tab = QWidget()
        eng_layout = QVBoxLayout(eng_tab)
        eng_layout.setContentsMargins(12, 12, 12, 12)
        eng_layout.setSpacing(10)

        self.engines_table = QTableWidget(0, 6)
        self.engines_table.setHorizontalHeaderLabels(
            ["Engine", "Status", "Version", "License", "Capabilities", "Path / Install Hint"]
        )
        self.engines_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.engines_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.engines_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.engines_table.setAlternatingRowColors(True)
        eng_layout.addWidget(self.engines_table, 1)
        self.engines_table.verticalHeader().setVisible(False)
        self.tabs.addTab(eng_tab, "Engines && Capabilities")

        self.refresh_data(force_refresh=False)

    def refresh_data(self, force_refresh: bool = False) -> None:
        self._statuses = (
            self._engine_manager.refresh()
            if force_refresh
            else self._engine_manager.get_all_statuses()
        )
        report = self._registry.get_coverage_report(self._statuses)

        self.stat_formats.set_value(
            str(report.get("unique_canonical_formats", 0)),
            f"+{report.get('alias_mappings_count', 0)} alias mappings",
        )
        self.stat_convertible.set_value(
            str(report.get("unique_convertible_extensions", 0)),
            f"{report.get('unique_available_extensions', 0)} ready now",
        )
        self.stat_routes.set_value(
            str(report.get("available_routes_now", 0)),
            f"of {report.get('total_implemented_routes', 0)} implemented",
        )
        avail_engines = sum(1 for st in self._statuses.values() if st.available)
        self.stat_engines.set_value(
            f"{avail_engines} / {len(self._statuses)}",
            "Built-in + external tools",
        )

        self._apply_filters()
        self._populate_engines_table()

    def _apply_filters(self) -> None:
        cat_raw = self.category_combo.currentData()
        cat = FormatCategory(str(cat_raw)) if cat_raw else None
        query = self.search_input.text().strip()
        self._formats = self._registry.list_formats(category=cat, query=query or None)

        self.formats_table.setRowCount(len(self._formats))
        for row, spec in enumerate(self._formats):
            out_routes = self._registry.get_routes_from(
                spec.extension, self._statuses, available_only=True
            )
            ext_item = QTableWidgetItem(f".{spec.extension}")
            ext_item.setData(Qt.ItemDataRole.UserRole, spec.extension)
            self.formats_table.setItem(row, 0, ext_item)
            self.formats_table.setItem(row, 1, QTableWidgetItem(spec.name))
            self.formats_table.setItem(
                row, 2, QTableWidgetItem(spec.category.value.replace("_", " ").title())
            )
            self.formats_table.setItem(row, 3, QTableWidgetItem(str(len(out_routes))))

        if self._formats:
            self.formats_table.selectRow(0)
        else:
            self.use_target_btn.setEnabled(False)
            self.convert_src_btn.setEnabled(False)
            self.routes_table.setRowCount(0)

    def _on_format_selected(self) -> None:
        items = self.formats_table.selectedItems()
        if not items:
            self.use_target_btn.setEnabled(False)
            self.convert_src_btn.setEnabled(False)
            return
        ext = items[0].data(Qt.ItemDataRole.UserRole)
        if not ext:
            row = items[0].row()
            first = self.formats_table.item(row, 0)
            ext = first.data(Qt.ItemDataRole.UserRole) if first else None
        if not ext:
            return
        spec = self._registry.get_format(ext)
        if spec is None:
            return

        self.convert_src_btn.setEnabled(spec.can_read)
        self.convert_src_btn.setProperty("selected_ext", spec.extension)
        self.use_target_btn.setEnabled(spec.can_write)
        self.use_target_btn.setProperty("selected_ext", spec.extension)
        alias_str = ", ".join(f".{a}" for a in spec.aliases)
        self.detail_title.setText(f".{spec.extension.upper()} — {spec.name}")
        desc_parts = [p for p in (spec.description, f"Aliases: {alias_str}" if alias_str else "") if p]
        self.detail_desc.setText("   |   ".join(desc_parts) if desc_parts else f"MIME: {', '.join(spec.mime_types) or 'n/a'}")

        flags: list[str] = []
        if spec.lossless_capable:
            flags.append("Lossless-capable")
        if spec.supports_alpha:
            flags.append("Alpha")
        if spec.supports_icc:
            flags.append("ICC")
        if spec.supports_exif:
            flags.append("EXIF")
        if spec.supports_animation:
            flags.append("Animation")
        if spec.supports_layers:
            flags.append("Layers")
        if spec.supports_multipage:
            flags.append("Multipage")
        if spec.supports_streams:
            flags.append("Streams")
        if spec.supports_subtitles:
            flags.append("Subtitles")
        if spec.supports_fonts:
            flags.append("Fonts")
        if spec.supports_encryption:
            flags.append("Encryption")
        if spec.capabilities:
            flags.extend(spec.capabilities)
        mime_str = ", ".join(spec.mime_types) if spec.mime_types else "—"
        self.detail_caps.setText(
            f"MIME: {mime_str}   |   Capabilities: {', '.join(flags) if flags else 'Standard'}"
        )

        avail_only = self.avail_only_chk.isChecked()
        out_routes = self._registry.get_routes_from(spec.extension, self._statuses, available_only=avail_only)
        in_routes = self._registry.get_routes_to(spec.extension, self._statuses, available_only=avail_only)

        rows: list[tuple[str, str, object, str, str]] = []
        for r in out_routes:
            avail = self._registry.is_route_available(r, self._statuses)
            status = "Ready" if avail else f"Requires {r.required_engine or r.engine_name}"
            note = f"{status} — {r.notes}" if r.notes else status
            rows.append(("OUT →", f".{r.target_ext}", r.fidelity, r.engine_name, note))
        for r in in_routes:
            avail = self._registry.is_route_available(r, self._statuses)
            status = "Ready" if avail else f"Requires {r.required_engine or r.engine_name}"
            note = f"{status} — {r.notes}" if r.notes else status
            rows.append(("← IN", f".{r.source_ext}", r.fidelity, r.engine_name, note))

        self.routes_table.setRowCount(len(rows))
        for idx, (direction, other_ext, fidelity, engine, note) in enumerate(rows):
            self.routes_table.setItem(idx, 0, QTableWidgetItem(direction))
            self.routes_table.setItem(idx, 1, QTableWidgetItem(other_ext))
            badge = FidelityBadge(fidelity, self._theme_manager, parent=self.routes_table)
            self.routes_table.setCellWidget(idx, 2, badge)
            self.routes_table.setItem(idx, 3, QTableWidgetItem(engine))
            self.routes_table.setItem(idx, 4, QTableWidgetItem(note))

    def _populate_engines_table(self) -> None:
        ordered = sorted(
            self._statuses.values(),
            key=lambda s: (not s.available, s.display_name.lower()),
        )
        self.engines_table.setRowCount(len(ordered))
        for row, st in enumerate(ordered):
            self.engines_table.setItem(row, 0, QTableWidgetItem(st.display_name))
            self.engines_table.setItem(
                row, 1, QTableWidgetItem("Available" if st.available else "Not Installed")
            )
            self.engines_table.setItem(row, 2, QTableWidgetItem(st.version or "—"))
            self.engines_table.setItem(row, 3, QTableWidgetItem(st.license_name or "—"))
            self.engines_table.setItem(row, 4, QTableWidgetItem(", ".join(st.capabilities)))
            hint = (
                str(st.executable_path)
                if st.executable_path
                else (st.install_hint or st.missing_reason or ("Built-in Python package" if st.available else "—"))
            )
            self.engines_table.setItem(row, 5, QTableWidgetItem(hint))

    def _emit_use_target(self) -> None:
        ext = self.use_target_btn.property("selected_ext")
        if ext:
            self.use_target_requested.emit(str(ext))

    def _emit_convert_source(self) -> None:
        ext = self.convert_src_btn.property("selected_ext")
        if ext:
            self.convert_source_requested.emit(str(ext))
