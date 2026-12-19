"""Complete multi-theme system (6 built-in themes) with full QSS & QPalette generation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

from ui.icons import ensure_qss_icons


@dataclass(frozen=True)
class ThemeSpec:
    """Color tokens and styling parameters for a complete application theme."""

    name: str
    display_name: str
    description: str
    is_dark: bool

    # Surfaces
    bg_base: str
    bg_surface: str
    bg_elevated: str
    bg_sidebar: str
    bg_input: str
    bg_hover: str
    bg_selected: str

    # Typography
    text_primary: str
    text_secondary: str
    text_muted: str

    # Accents
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_text: str
    accent_soft: str

    # Borders & dividers
    border: str
    border_subtle: str
    border_focus: str

    # Semantic states
    success: str
    success_bg: str
    warning: str
    warning_bg: str
    error: str
    error_bg: str
    info: str
    info_bg: str

    # Fidelity badge colors
    badge_lossless_fg: str
    badge_lossless_bg: str
    badge_high_fg: str
    badge_high_bg: str
    badge_lossy_fg: str
    badge_lossy_bg: str
    badge_partial_fg: str
    badge_partial_bg: str
    badge_unsupported_fg: str
    badge_unsupported_bg: str

    # Scrollbar
    scrollbar_bg: str
    scrollbar_handle: str
    scrollbar_handle_hover: str


BUILTIN_THEMES: Dict[str, ThemeSpec] = {
    "White": ThemeSpec(
        name="White",
        display_name="White (Studio)",
        description="Crisp daylight studio white with sharp slate typography and cobalt accents.",
        is_dark=False,
        bg_base="#F6F8FB",
        bg_surface="#FFFFFF",
        bg_elevated="#FFFFFF",
        bg_sidebar="#EEF2F7",
        bg_input="#FFFFFF",
        bg_hover="#E9EFF6",
        bg_selected="#DCE9FF",
        text_primary="#0F172A",
        text_secondary="#334155",
        text_muted="#64748B",
        accent="#2563EB",
        accent_hover="#1D4ED8",
        accent_pressed="#1E40AF",
        accent_text="#FFFFFF",
        accent_soft="#EFF6FF",
        border="#CBD5E1",
        border_subtle="#E2E8F0",
        border_focus="#2563EB",
        success="#15803D",
        success_bg="#DCFCE7",
        warning="#B45309",
        warning_bg="#FEF3C7",
        error="#B91C1C",
        error_bg="#FEE2E2",
        info="#0369A1",
        info_bg="#E0F2FE",
        badge_lossless_fg="#14532D",
        badge_lossless_bg="#BBF7D0",
        badge_high_fg="#1E3A8A",
        badge_high_bg="#DBEAFE",
        badge_lossy_fg="#92400E",
        badge_lossy_bg="#FDE68A",
        badge_partial_fg="#7C2D12",
        badge_partial_bg="#FED7AA",
        badge_unsupported_fg="#7F1D1D",
        badge_unsupported_bg="#FECACA",
        scrollbar_bg="#F1F5F9",
        scrollbar_handle="#CBD5E1",
        scrollbar_handle_hover="#94A3B8",
    ),
    "Dark": ThemeSpec(
        name="Dark",
        display_name="Dark (Slate)",
        description="Balanced modern dark slate engineered for comfortable long sessions.",
        is_dark=True,
        bg_base="#11161F",
        bg_surface="#1A2230",
        bg_elevated="#222C3D",
        bg_sidebar="#141B26",
        bg_input="#151C28",
        bg_hover="#273347",
        bg_selected="#1E3A5F",
        text_primary="#F1F5F9",
        text_secondary="#CBD5E1",
        text_muted="#8B9BB4",
        accent="#3B82F6",
        accent_hover="#60A5FA",
        accent_pressed="#2563EB",
        accent_text="#FFFFFF",
        accent_soft="#1B2E4B",
        border="#2E3B52",
        border_subtle="#232E40",
        border_focus="#60A5FA",
        success="#4ADE80",
        success_bg="#143324",
        warning="#FBBF24",
        warning_bg="#3A2811",
        error="#F87171",
        error_bg="#3D171A",
        info="#38BDF8",
        info_bg="#132F44",
        badge_lossless_fg="#86EFAC",
        badge_lossless_bg="#143D28",
        badge_high_fg="#93C5FD",
        badge_high_bg="#1B3459",
        badge_lossy_fg="#FCD34D",
        badge_lossy_bg="#422C10",
        badge_partial_fg="#FDBA74",
        badge_partial_bg="#452312",
        badge_unsupported_fg="#FCA5A5",
        badge_unsupported_bg="#47181D",
        scrollbar_bg="#141B26",
        scrollbar_handle="#334155",
        scrollbar_handle_hover="#475569",
    ),
    "Night": ThemeSpec(
        name="Night",
        display_name="Night (OLED Midnight)",
        description="Deep OLED midnight black with low-glare contrast and cool cyan highlights.",
        is_dark=True,
        bg_base="#05070B",
        bg_surface="#0C1018",
        bg_elevated="#131924",
        bg_sidebar="#080B11",
        bg_input="#090D14",
        bg_hover="#1A2232",
        bg_selected="#112E42",
        text_primary="#E6EDF7",
        text_secondary="#A8B5C9",
        text_muted="#6E7D96",
        accent="#06B6D4",
        accent_hover="#22D3EE",
        accent_pressed="#0891B2",
        accent_text="#041318",
        accent_soft="#0B2732",
        border="#1E293B",
        border_subtle="#151D2B",
        border_focus="#22D3EE",
        success="#34D399",
        success_bg="#0B291E",
        warning="#F59E0B",
        warning_bg="#2B1E08",
        error="#FB7185",
        error_bg="#311018",
        info="#38BDF8",
        info_bg="#0D2538",
        badge_lossless_fg="#6EE7B7",
        badge_lossless_bg="#0A2E22",
        badge_high_fg="#7DD3FC",
        badge_high_bg="#0D2B40",
        badge_lossy_fg="#FCD34D",
        badge_lossy_bg="#332209",
        badge_partial_fg="#FDBA74",
        badge_partial_bg="#361A0D",
        badge_unsupported_fg="#FDA4AF",
        badge_unsupported_bg="#38121B",
        scrollbar_bg="#080B11",
        scrollbar_handle="#1E293B",
        scrollbar_handle_hover="#334155",
    ),
    "Day": ThemeSpec(
        name="Day",
        display_name="Day (Warm Paper)",
        description="Warm editorial paper daylight with soft espresso ink and terracotta accents.",
        is_dark=False,
        bg_base="#F7F3EB",
        bg_surface="#FFFDF9",
        bg_elevated="#FFFFFF",
        bg_sidebar="#EFE9DD",
        bg_input="#FFFDF9",
        bg_hover="#EAE2D3",
        bg_selected="#FCE8D5",
        text_primary="#29221B",
        text_secondary="#52463A",
        text_muted="#7D6E5D",
        accent="#C2410C",
        accent_hover="#9A3412",
        accent_pressed="#7C2D12",
        accent_text="#FFFFFF",
        accent_soft="#FFF1E6",
        border="#D8CEBE",
        border_subtle="#E8E0D2",
        border_focus="#C2410C",
        success="#166534",
        success_bg="#DCFCE7",
        warning="#A16207",
        warning_bg="#FEF3C7",
        error="#991B1B",
        error_bg="#FEE2E2",
        info="#0F766E",
        info_bg="#CCFBF1",
        badge_lossless_fg="#14532D",
        badge_lossless_bg="#BBF7D0",
        badge_high_fg="#115E59",
        badge_high_bg="#CCFBF1",
        badge_lossy_fg="#854D0E",
        badge_lossy_bg="#FDE68A",
        badge_partial_fg="#9A3412",
        badge_partial_bg="#FED7AA",
        badge_unsupported_fg="#7F1D1D",
        badge_unsupported_bg="#FECACA",
        scrollbar_bg="#EFE9DD",
        scrollbar_handle="#CFC2AE",
        scrollbar_handle_hover="#B4A48C",
    ),
    "Vibrant": ThemeSpec(
        name="Vibrant",
        display_name="Vibrant (Electric)",
        description="High-contrast dark canvas with energetic electric-indigo and neon-mint accents.",
        is_dark=True,
        bg_base="#0E0D1B",
        bg_surface="#17162B",
        bg_elevated="#211F3D",
        bg_sidebar="#121124",
        bg_input="#131226",
        bg_hover="#2A274D",
        bg_selected="#322366",
        text_primary="#F8FAFC",
        text_secondary="#D8D4F2",
        text_muted="#9B96C2",
        accent="#8B5CF6",
        accent_hover="#A78BFA",
        accent_pressed="#7C3AED",
        accent_text="#FFFFFF",
        accent_soft="#2A1F54",
        border="#383466",
        border_subtle="#28254A",
        border_focus="#00E5A8",
        success="#00E5A8",
        success_bg="#0B332D",
        warning="#FFB020",
        warning_bg="#3B290B",
        error="#FF4D6D",
        error_bg="#3D1221",
        info="#38BDF8",
        info_bg="#122B4A",
        badge_lossless_fg="#5EEAD4",
        badge_lossless_bg="#0B3831",
        badge_high_fg="#C4B5FD",
        badge_high_bg="#2E2061",
        badge_lossy_fg="#FCD34D",
        badge_lossy_bg="#422E0B",
        badge_partial_fg="#FDBA74",
        badge_partial_bg="#472213",
        badge_unsupported_fg="#FDA4AF",
        badge_unsupported_bg="#471323",
        scrollbar_bg="#121124",
        scrollbar_handle="#3E3970",
        scrollbar_handle_hover="#585199",
    ),
    "Aesthetic": ThemeSpec(
        name="Aesthetic",
        display_name="Aesthetic (Nordic Lavender)",
        description="Curated soft glassmorphic dark-lavender palette with rose-quartz & sage tones.",
        is_dark=True,
        bg_base="#1A1826",
        bg_surface="#232033",
        bg_elevated="#2D2942",
        bg_sidebar="#1E1B2C",
        bg_input="#1F1C2E",
        bg_hover="#35304D",
        bg_selected="#3D3154",
        text_primary="#F3EFFA",
        text_secondary="#CFC8E3",
        text_muted="#9990B5",
        accent="#D8A7CA",
        accent_hover="#E5BDD9",
        accent_pressed="#C48AB4",
        accent_text="#1A1624",
        accent_soft="#36283E",
        border="#3E3859",
        border_subtle="#2E2944",
        border_focus="#D8A7CA",
        success="#9CD5B5",
        success_bg="#1F362C",
        warning="#F0C987",
        warning_bg="#3A301C",
        error="#EEA0A8",
        error_bg="#3E2027",
        info="#A5C8E4",
        info_bg="#1F3042",
        badge_lossless_fg="#B4E7CA",
        badge_lossless_bg="#1F3D31",
        badge_high_fg="#C2DCF2",
        badge_high_bg="#21344A",
        badge_lossy_fg="#F5D7A1",
        badge_lossy_bg="#3F341E",
        badge_partial_fg="#F3BEA1",
        badge_partial_bg="#422B20",
        badge_unsupported_fg="#F4B4BC",
        badge_unsupported_bg="#45222A",
        scrollbar_bg="#1E1B2C",
        scrollbar_handle="#433D61",
        scrollbar_handle_hover="#5A5280",
    ),
}

THEME_ORDER: tuple[str, ...] = ("White", "Dark", "Night", "Day", "Vibrant", "Aesthetic")


def build_palette(theme: ThemeSpec) -> QPalette:
    """Create a matching QPalette so native dialogs & focus rings blend with the theme."""
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(theme.bg_base))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(theme.text_primary))
    pal.setColor(QPalette.ColorRole.Base, QColor(theme.bg_input))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(theme.bg_surface))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(theme.bg_elevated))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(theme.text_primary))
    pal.setColor(QPalette.ColorRole.Text, QColor(theme.text_primary))
    pal.setColor(QPalette.ColorRole.Button, QColor(theme.bg_elevated))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(theme.text_primary))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(theme.accent_text))
    pal.setColor(QPalette.ColorRole.Link, QColor(theme.accent))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(theme.accent))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(theme.accent_text))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(theme.text_muted))
    return pal


def build_qss(t: ThemeSpec) -> str:
    """Generate a comprehensive QSS stylesheet covering all PySide6 controls and custom cards."""
    icons = ensure_qss_icons(
        theme_name=t.name,
        chevron_color=t.text_secondary,
        check_color=t.accent_text,
        radio_color=t.accent_text,
    )
    chevron_url = icons["chevron"]
    check_url = icons["check"]
    radio_url = icons["radio"]

    return f"""
    QWidget {{
        background-color: transparent;
        color: {t.text_primary};
        font-family: "Segoe UI", "Inter", "SF Pro Text", "Ubuntu", sans-serif;
        font-size: 13px;
    }}

    QMainWindow, QDialog {{
        background-color: {t.bg_base};
        color: {t.text_primary};
    }}

    QWidget#CentralRoot {{
        background-color: {t.bg_base};
    }}

    QFrame#Sidebar {{
        background-color: {t.bg_sidebar};
        border-right: 1px solid {t.border_subtle};
    }}

    QFrame#SectionCard, QFrame#StatCard {{
        background-color: {t.bg_surface};
        border: 1px solid {t.border_subtle};
        border-radius: 12px;
    }}

    QFrame#ElevatedCard, QFrame#StepperBar, QFrame#HeroCard, QFrame#ComparisonCard {{
        background-color: {t.bg_surface};
        border: 1px solid {t.border};
        border-radius: 12px;
    }}

    QFrame#ThumbnailBox {{
        background-color: {t.bg_elevated};
        border: 1px solid {t.border};
        border-radius: 12px;
    }}

    QLabel#TrustPill {{
        background-color: {t.bg_elevated};
        color: {t.text_secondary};
        border: 1px solid {t.border_subtle};
        border-radius: 10px;
        padding: 3px 9px;
        font-size: 11px;
        font-weight: 600;
    }}

    QLabel#ShieldSafe {{
        background-color: {t.success_bg};
        color: {t.success};
        border: 1px solid {t.success};
        border-radius: 10px;
        padding: 3px 10px;
        font-size: 11px;
        font-weight: 700;
    }}

    QLabel#ShieldWarn {{
        background-color: {t.error_bg};
        color: {t.error};
        border: 1px solid {t.error};
        border-radius: 10px;
        padding: 3px 10px;
        font-size: 11px;
        font-weight: 700;
    }}

    QFrame#ConverterCard {{
        background-color: {t.bg_surface};
        border: 1px solid {t.border_subtle};
        border-radius: 12px;
    }}
    QFrame#ConverterCard:hover {{
        background-color: {t.bg_elevated};
        border: 1.5px solid {t.accent};
    }}

    QFrame#QuickRouteCard {{
        background-color: {t.bg_surface};
        border: 1px solid {t.border};
        border-radius: 10px;
    }}
    QFrame#QuickRouteCard:hover {{
        background-color: {t.accent_soft};
        border: 1.5px solid {t.accent};
    }}

    QFrame#DropZone, QFrame#GuidedDropCard {{
        background-color: {t.bg_surface};
        border: 2px dashed {t.border};
        border-radius: 14px;
    }}
    QFrame#DropZone[dragActive="true"], QFrame#GuidedDropCard[dragActive="true"] {{
        background-color: {t.accent_soft};
        border: 2px dashed {t.accent};
    }}

    QLabel#ExtPill {{
        background-color: {t.accent_soft};
        color: {t.accent};
        border: 1px solid {t.border};
        border-radius: 6px;
        padding: 2px 8px;
        font-size: 11px;
        font-weight: 700;
    }}

    QLabel#StepPill {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border_subtle};
        border-radius: 8px;
        padding: 5px 10px;
        font-size: 12px;
        font-weight: 600;
    }}

    QLineEdit#GlobalSearch {{
        background-color: {t.bg_surface};
        color: {t.text_primary};
        border: 1.5px solid {t.border};
        border-radius: 12px;
        padding: 10px 14px;
        font-size: 14px;
    }}
    QLineEdit#GlobalSearch:focus {{
        border: 2px solid {t.accent};
        background-color: {t.bg_input};
    }}

    QFrame#AlertBanner[severity="info"] {{
        background-color: {t.info_bg};
        border: 1px solid {t.info};
        border-radius: 10px;
    }}
    QFrame#AlertBanner[severity="success"] {{
        background-color: {t.success_bg};
        border: 1px solid {t.success};
        border-radius: 10px;
    }}
    QFrame#AlertBanner[severity="warning"] {{
        background-color: {t.warning_bg};
        border: 1px solid {t.warning};
        border-radius: 10px;
    }}
    QFrame#AlertBanner[severity="error"] {{
        background-color: {t.error_bg};
        border: 1px solid {t.error};
        border-radius: 10px;
    }}

    QLabel#PageTitle {{
        font-size: 22px;
        font-weight: 700;
        color: {t.text_primary};
    }}
    QLabel#SectionTitle {{
        font-size: 15px;
        font-weight: 600;
        color: {t.text_primary};
    }}
    QLabel#MutedText {{
        color: {t.text_muted};
        font-size: 12px;
    }}
    QLabel#SecondaryText {{
        color: {t.text_secondary};
    }}
    QLabel#StatValue {{
        font-size: 22px;
        font-weight: 700;
        color: {t.text_primary};
    }}

    QPushButton {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border};
        border-radius: 8px;
        padding: 7px 14px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background-color: {t.bg_hover};
        border-color: {t.border_focus};
    }}
    QPushButton:pressed {{
        background-color: {t.bg_selected};
    }}
    QPushButton:disabled {{
        color: {t.text_muted};
        background-color: {t.bg_surface};
        border-color: {t.border_subtle};
    }}

    QPushButton#PrimaryButton {{
        background-color: {t.accent};
        color: {t.accent_text};
        border: 1px solid {t.accent};
        font-weight: 600;
    }}
    QPushButton#PrimaryButton:hover {{
        background-color: {t.accent_hover};
        border-color: {t.accent_hover};
    }}
    QPushButton#PrimaryButton:pressed {{
        background-color: {t.accent_pressed};
    }}
    QPushButton#PrimaryButton:disabled {{
        background-color: {t.border_subtle};
        color: {t.text_muted};
        border-color: {t.border_subtle};
    }}

    QPushButton#DangerButton {{
        background-color: {t.error_bg};
        color: {t.error};
        border: 1px solid {t.error};
        font-weight: 600;
    }}
    QPushButton#DangerButton:hover {{
        background-color: {t.error};
        color: {t.accent_text};
    }}

    QPushButton#NavButton {{
        background-color: transparent;
        color: {t.text_secondary};
        border: none;
        border-radius: 8px;
        padding: 9px 12px;
        text-align: left;
        font-weight: 500;
    }}
    QPushButton#NavButton:hover {{
        background-color: {t.bg_hover};
        color: {t.text_primary};
    }}
    QPushButton#NavButton[active="true"] {{
        background-color: {t.accent_soft};
        color: {t.accent};
        border-left: 3px solid {t.accent};
        font-weight: 600;
    }}

    QPushButton#ChipButton, QPushButton#CategoryPill {{
        background-color: {t.bg_surface};
        color: {t.text_secondary};
        border: 1px solid {t.border};
        border-radius: 14px;
        padding: 5px 12px;
        font-size: 12px;
        font-weight: 500;
    }}
    QPushButton#ChipButton:hover, QPushButton#CategoryPill:hover {{
        background-color: {t.accent_soft};
        color: {t.accent};
        border-color: {t.accent};
    }}
    QPushButton#ChipButton:checked, QPushButton#CategoryPill:checked {{
        background-color: {t.accent};
        color: {t.accent_text};
        border-color: {t.accent};
        font-weight: 600;
    }}

    QPushButton#CardActionButton {{
        background-color: {t.accent_soft};
        color: {t.accent};
        border: 1px solid {t.border_subtle};
        border-radius: 8px;
        padding: 5px 10px;
        font-size: 12px;
        font-weight: 600;
    }}
    QPushButton#CardActionButton:hover {{
        background-color: {t.accent};
        color: {t.accent_text};
        border-color: {t.accent};
    }}

    QPushButton#RowActionButton {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border};
        border-radius: 6px;
        padding: 2px 9px;
        font-size: 11px;
        font-weight: 600;
    }}
    QPushButton#RowActionButton:hover {{
        background-color: {t.accent_soft};
        color: {t.accent};
        border-color: {t.accent};
    }}

    QToolButton {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border_subtle};
        border-radius: 6px;
        padding: 5px 10px;
    }}
    QToolButton:hover {{
        background-color: {t.bg_hover};
        border-color: {t.border_focus};
    }}

    QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
        background-color: {t.bg_input};
        color: {t.text_primary};
        border: 1px solid {t.border};
        border-radius: 8px;
        padding: 6px 10px;
        selection-background-color: {t.accent};
        selection-color: {t.accent_text};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,
    QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
        border: 1.5px solid {t.border_focus};
    }}
    QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
        color: {t.text_muted};
        background-color: {t.bg_sidebar};
    }}

    QComboBox {{
        padding-right: 30px;
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 26px;
        border-left: 1px solid {t.border_subtle};
        border-top-right-radius: 8px;
        border-bottom-right-radius: 8px;
    }}
    QComboBox::down-arrow {{
        image: url({chevron_url});
        width: 12px;
        height: 12px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border};
        selection-background-color: {t.bg_selected};
        selection-color: {t.text_primary};
        outline: none;
    }}

    QCheckBox, QRadioButton {{
        spacing: 8px;
        color: {t.text_primary};
    }}
    QCheckBox::indicator, QRadioButton::indicator {{
        width: 17px;
        height: 17px;
        border: 1.5px solid {t.border};
        background-color: {t.bg_input};
    }}
    QCheckBox::indicator {{
        border-radius: 4px;
    }}
    QRadioButton::indicator {{
        border-radius: 9px;
    }}
    QCheckBox::indicator:checked {{
        background-color: {t.accent};
        border-color: {t.accent};
        image: url({check_url});
    }}
    QRadioButton::indicator:checked {{
        background-color: {t.accent};
        border-color: {t.accent};
        image: url({radio_url});
    }}
    QCheckBox::indicator:hover, QRadioButton::indicator:hover {{
        border-color: {t.accent_hover};
    }}

    QSlider::groove:horizontal {{
        border: 1px solid {t.border_subtle};
        height: 6px;
        background: {t.bg_input};
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        background: {t.accent};
        border: 2px solid {t.bg_surface};
        width: 16px;
        height: 16px;
        margin: -6px 0;
        border-radius: 8px;
    }}
    QSlider::sub-page:horizontal {{
        background: {t.accent};
        border-radius: 3px;
    }}

    QGroupBox {{
        background-color: {t.bg_surface};
        border: 1px solid {t.border_subtle};
        border-radius: 10px;
        margin-top: 14px;
        padding: 12px 10px 10px 10px;
        font-weight: 600;
        color: {t.text_primary};
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        subcontrol-position: top left;
        left: 12px;
        padding: 0 6px;
        background-color: {t.bg_surface};
        color: {t.text_secondary};
    }}

    QTabWidget::pane {{
        border: 1px solid {t.border_subtle};
        background-color: {t.bg_surface};
        border-radius: 10px;
        top: -1px;
    }}
    QTabBar::tab {{
        background-color: {t.bg_sidebar};
        color: {t.text_secondary};
        border: 1px solid {t.border_subtle};
        border-bottom: none;
        padding: 8px 16px;
        margin-right: 4px;
        border-top-left-radius: 8px;
        border-top-right-radius: 8px;
        font-weight: 500;
    }}
    QTabBar::tab:selected {{
        background-color: {t.bg_surface};
        color: {t.accent};
        border-color: {t.border_subtle};
        font-weight: 600;
    }}
    QTabBar::tab:hover:!selected {{
        background-color: {t.bg_hover};
        color: {t.text_primary};
    }}

    QTableWidget, QTreeWidget, QListWidget {{
        background-color: {t.bg_surface};
        alternate-background-color: {t.bg_base};
        color: {t.text_primary};
        border: 1px solid {t.border_subtle};
        border-radius: 10px;
        gridline-color: {t.border_subtle};
        outline: none;
    }}
    QTableWidget::item, QTreeWidget::item, QListWidget::item {{
        padding: 6px 8px;
    }}
    QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {{
        background-color: {t.bg_selected};
        color: {t.text_primary};
    }}
    QTableWidget::item:hover, QTreeWidget::item:hover, QListWidget::item:hover {{
        background-color: {t.bg_hover};
    }}

    QHeaderView::section {{
        background-color: {t.bg_sidebar};
        color: {t.text_secondary};
        border: none;
        border-bottom: 1px solid {t.border};
        border-right: 1px solid {t.border_subtle};
        padding: 7px 10px;
        font-weight: 600;
        font-size: 12px;
    }}

    QProgressBar {{
        background-color: {t.bg_input};
        border: 1px solid {t.border_subtle};
        border-radius: 6px;
        text-align: center;
        color: {t.text_primary};
        min-height: 16px;
        font-size: 11px;
        font-weight: 600;
    }}
    QProgressBar::chunk {{
        background-color: {t.accent};
        border-radius: 5px;
    }}

    QScrollArea {{
        border: none;
        background-color: transparent;
    }}
    QScrollBar:vertical {{
        background: {t.scrollbar_bg};
        width: 10px;
        border-radius: 5px;
        margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {t.scrollbar_handle};
        min-height: 28px;
        border-radius: 5px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {t.scrollbar_handle_hover};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: none;
        height: 0px;
    }}
    QScrollBar:horizontal {{
        background: {t.scrollbar_bg};
        height: 10px;
        border-radius: 5px;
        margin: 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {t.scrollbar_handle};
        min-width: 28px;
        border-radius: 5px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {t.scrollbar_handle_hover};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: none;
        width: 0px;
    }}

    QSplitter::handle {{
        background-color: {t.border_subtle};
    }}
    QSplitter::handle:hover {{
        background-color: {t.accent};
    }}

    QMenuBar {{
        background-color: {t.bg_sidebar};
        color: {t.text_primary};
        border-bottom: 1px solid {t.border_subtle};
        padding: 2px 6px;
    }}
    QMenuBar::item {{
        padding: 5px 10px;
        border-radius: 6px;
    }}
    QMenuBar::item:selected {{
        background-color: {t.bg_hover};
    }}
    QMenu {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border};
        border-radius: 8px;
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 24px 6px 12px;
        border-radius: 6px;
    }}
    QMenu::item:selected {{
        background-color: {t.bg_selected};
    }}

    QStatusBar {{
        background-color: {t.bg_sidebar};
        color: {t.text_secondary};
        border-top: 1px solid {t.border_subtle};
    }}

    QToolTip {{
        background-color: {t.bg_elevated};
        color: {t.text_primary};
        border: 1px solid {t.border};
        border-radius: 6px;
        padding: 5px 8px;
    }}
    """


class ThemeManager(QObject):
    """Applies, switches, and broadcasts theme changes across the entire application."""

    theme_changed = Signal(ThemeSpec)

    def __init__(self, initial_theme: str = "Dark") -> None:
        super().__init__()
        self._current: ThemeSpec = BUILTIN_THEMES.get(initial_theme, BUILTIN_THEMES["Dark"])

    @property
    def current(self) -> ThemeSpec:
        return self._current

    @property
    def theme_names(self) -> list[str]:
        return [name for name in THEME_ORDER if name in BUILTIN_THEMES]

    def get_theme(self, name: str) -> ThemeSpec:
        return BUILTIN_THEMES.get(name, BUILTIN_THEMES["Dark"])

    def apply_theme(self, name: str, app: QApplication | None = None) -> ThemeSpec:
        """Apply the named theme to the active QApplication and emit theme_changed."""
        theme = BUILTIN_THEMES.get(name)
        if theme is None:
            # Case-insensitive fallback
            for key, spec in BUILTIN_THEMES.items():
                if key.lower() == name.strip().lower():
                    theme = spec
                    break
        if theme is None:
            theme = BUILTIN_THEMES["Dark"]

        self._current = theme
        target_app = app or QApplication.instance()
        if isinstance(target_app, QApplication):
            target_app.setPalette(build_palette(theme))
            target_app.setStyleSheet(build_qss(theme))
            font = target_app.font()
            if font.pointSize() <= 0:
                target_app.setFont(QFont("Segoe UI", 10))
        self.theme_changed.emit(theme)
        return theme
