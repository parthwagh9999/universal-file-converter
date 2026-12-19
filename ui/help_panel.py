"""Built-in Help, Keyboard Shortcuts, Fidelity Guide, and About Panel."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHeaderView,
    QLabel,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import APP_ID, APP_LICENSE, APP_NAME, APP_VERSION
from ui.themes import ThemeManager
from ui.widgets import SectionCard


class HelpPanel(QWidget):
    """Documentation, fidelity classifications, keyboard shortcuts, and about details."""

    def __init__(self, theme_manager: ThemeManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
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

        title = QLabel("Help & About")
        title.setObjectName("PageTitle")
        subtitle = QLabel(
            f"{APP_NAME} v{APP_VERSION} — Local-first, fidelity-first open-source universal file converter."
        )
        subtitle.setObjectName("MutedText")
        layout.addWidget(title)
        layout.addWidget(subtitle)

        # Quickstart Card
        qs_card = SectionCard("Quickstart Guide")
        qs_text = QLabel(
            "1. Drop files or folders onto the Dashboard (or press Ctrl+O / Ctrl+Shift+O).\n"
            "2. Review the File Inspection panel for true magic-byte format, fonts, encryption, and safety flags.\n"
            "3. Choose your Objective and Target Format in Convert & Options (adaptive options adjust automatically).\n"
            "4. Run immediately or queue a batch; monitor live progress and inspect Results & Verification Reports.\n"
            "5. Your original input files are NEVER overwritten or modified in place."
        )
        qs_text.setWordWrap(True)
        qs_card.body_layout.addWidget(qs_text)
        layout.addWidget(qs_card)

        # Fidelity Classifications Card
        fid_card = SectionCard("Fidelity Classifications")
        fid_text = QLabel(
            "• Lossless: Bit-exact or mathematically equivalent data/pixel/audio preservation (no quality loss).\n"
            "• High-Fidelity: Preserves layout, structure, fonts, or stream fidelity across containers with minimal variance.\n"
            "• Lossy: Introduces irreversible compression, quantization, or rasterization (preflight warns before running).\n"
            "• Partial: Some source features (e.g., interactive forms, macros, or proprietary layers) cannot map to target.\n"
            "• Unsupported: No verified route or required external engine is missing."
        )
        fid_text.setWordWrap(True)
        fid_card.body_layout.addWidget(fid_text)
        layout.addWidget(fid_card)

        # Privacy & Security Card
        sec_card = SectionCard("Privacy, Security & Original-File Safety")
        sec_text = QLabel(
            "• 100% Offline: Zero telemetry, zero cloud uploads, and zero automatic network requests.\n"
            "• Original Immutability: All conversions execute in isolated temporary working directories; outputs never overwrite source files.\n"
            "• Safe Parsing: Untrusted archives are guarded against zip-slip/zip-bombs; dangerous macros, scripts, XXE, PDF actions, and pickle payloads are flagged without execution."
        )
        sec_text.setWordWrap(True)
        sec_card.body_layout.addWidget(sec_text)
        layout.addWidget(sec_card)

        # Keyboard Shortcuts Card
        sc_card = SectionCard("Keyboard Shortcuts")
        shortcuts = [
            ("Ctrl+K / Ctrl+F", "Focus the Global Converter Search bar on Home"),
            ("Ctrl+O", "Open files for inspection and conversion"),
            ("Ctrl+Shift+O", "Open a folder of files"),
            ("Ctrl+1 … Ctrl+9", "Switch between Dashboard, Inspector, Convert, Queue, Results, Explorer, History, Settings, Help"),
            ("Ctrl+Enter", "Start conversion on the Convert screen"),
            ("Alt+Left", "Navigate back to previous screen"),
            ("Ctrl+T", "Cycle through the 6 built-in themes"),
            ("Ctrl+,", "Open Settings"),
            ("F1", "Open Help & About"),
        ]
        sc_table = QTableWidget(len(shortcuts), 2)
        sc_table.setHorizontalHeaderLabels(["Shortcut", "Action"])
        sc_table.verticalHeader().setVisible(False)
        sc_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        sc_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        sc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        sc_table.setMinimumHeight(210)
        for idx, (k, desc) in enumerate(shortcuts):
            sc_table.setItem(idx, 0, QTableWidgetItem(k))
            sc_table.setItem(idx, 1, QTableWidgetItem(desc))
        sc_card.body_layout.addWidget(sc_table)
        layout.addWidget(sc_card)

        # About & Licensing Card
        about_card = SectionCard("Application & Open-Source Licensing")
        about_lbl = QLabel(
            f"Application: {APP_NAME}\n"
            f"Version: {APP_VERSION}\n"
            f"Application ID: {APP_ID}\n"
            f"Project License: {APP_LICENSE}\n\n"
            "Powered by open-source libraries & optional external engines including PySide6 (LGPL-3.0), "
            "Pillow, PyMuPDF, pikepdf, python-docx, python-pptx, openpyxl, pandas, PyArrow, fontTools, "
            "trimesh, ezdxf, PyAV, mutagen, FFmpeg, 7-Zip, LibreOffice, Pandoc, Calibre, and Ghostscript."
        )
        about_lbl.setWordWrap(True)
        about_card.body_layout.addWidget(about_lbl)
        layout.addWidget(about_card)

        layout.addStretch(1)
