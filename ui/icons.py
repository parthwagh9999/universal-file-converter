"""Theme-aware SVG icon generation for brand logo, sidebar nav, QSS controls, and category badges."""

from __future__ import annotations

import tempfile
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from core.models import FormatCategory


_CATEGORY_SVG_PATHS: dict[FormatCategory, str] = {
    FormatCategory.DOCUMENT: (
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
        '<polyline points="14 2 14 8 20 8"/>'
        '<line x1="8" y1="13" x2="16" y2="13"/>'
        '<line x1="8" y1="17" x2="14" y2="17"/>'
    ),
    FormatCategory.SPREADSHEET: (
        '<rect x="3" y="3" width="18" height="18" rx="2"/>'
        '<line x1="3" y1="9" x2="21" y2="9"/>'
        '<line x1="3" y1="15" x2="21" y2="15"/>'
        '<line x1="9" y1="3" x2="9" y2="21"/>'
        '<line x1="15" y1="9" x2="15" y2="21"/>'
    ),
    FormatCategory.PRESENTATION: (
        '<rect x="2" y="3" width="20" height="14" rx="2"/>'
        '<line x1="8" y1="21" x2="16" y2="21"/>'
        '<line x1="12" y1="17" x2="12" y2="21"/>'
        '<polyline points="7 12 10 9 13 11 17 7"/>'
    ),
    FormatCategory.EBOOK: (
        '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>'
        '<path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>'
    ),
    FormatCategory.IMAGE: (
        '<rect x="3" y="3" width="18" height="18" rx="2"/>'
        '<circle cx="8.5" cy="8.5" r="1.5"/>'
        '<polyline points="21 15 16 10 5 21"/>'
    ),
    FormatCategory.VECTOR: (
        '<path d="M12 19l7-7 3 3-7 7-3-3z"/>'
        '<path d="M18 13l-1.5-7.5L2 2l3.5 14.5L13 18l5-5z"/>'
        '<circle cx="11" cy="11" r="2"/>'
    ),
    FormatCategory.AUDIO: (
        '<path d="M9 18V5l12-2v13"/>'
        '<circle cx="6" cy="18" r="3"/>'
        '<circle cx="18" cy="16" r="3"/>'
    ),
    FormatCategory.VIDEO: (
        '<rect x="2" y="5" width="15" height="14" rx="2"/>'
        '<polygon points="23 7 17 11 17 13 23 17 23 7"/>'
    ),
    FormatCategory.SUBTITLE: (
        '<rect x="2" y="4" width="20" height="16" rx="2"/>'
        '<line x1="6" y1="12" x2="10" y2="12"/>'
        '<line x1="13" y1="12" x2="18" y2="12"/>'
        '<line x1="6" y1="16" x2="14" y2="16"/>'
    ),
    FormatCategory.ARCHIVE: (
        '<path d="M21 8v13H3V8"/>'
        '<path d="M1 3h22v5H1z"/>'
        '<path d="M10 12h4"/>'
    ),
    FormatCategory.DATA: (
        '<polyline points="16 18 22 12 16 6"/>'
        '<polyline points="8 6 2 12 8 18"/>'
    ),
    FormatCategory.DATABASE: (
        '<ellipse cx="12" cy="5" rx="9" ry="3"/>'
        '<path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/>'
        '<path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>'
    ),
    FormatCategory.FONT: (
        '<polyline points="4 7 4 4 20 4 20 7"/>'
        '<line x1="9" y1="20" x2="15" y2="20"/>'
        '<line x1="12" y1="4" x2="12" y2="20"/>'
    ),
    FormatCategory.CAD_3D: (
        '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/>'
        '<polyline points="3.27 6.96 12 12.01 20.73 6.96"/>'
        '<line x1="12" y1="22.08" x2="12" y2="12"/>'
    ),
    FormatCategory.GIS: (
        '<circle cx="12" cy="12" r="10"/>'
        '<line x1="2" y1="12" x2="22" y2="12"/>'
        '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>'
    ),
    FormatCategory.OTHER: (
        '<path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>'
        '<polyline points="13 2 13 9 20 9"/>'
    ),
}

_UI_SVG_PATHS: dict[str, str] = {
    "dashboard": (
        '<rect x="3" y="3" width="7" height="7" rx="1.5"/>'
        '<rect x="14" y="3" width="7" height="7" rx="1.5"/>'
        '<rect x="14" y="14" width="7" height="7" rx="1.5"/>'
        '<rect x="3" y="14" width="7" height="7" rx="1.5"/>'
    ),
    "inspector": (
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
        '<polyline points="14 2 14 8 20 8"/>'
        '<circle cx="11.5" cy="14.5" r="2.5"/>'
        '<line x1="13.5" y1="16.5" x2="15.5" y2="18.5"/>'
    ),
    "convert": (
        '<polyline points="16 3 21 3 21 8"/>'
        '<line x1="4" y1="20" x2="21" y2="3"/>'
        '<polyline points="21 16 21 21 16 21"/>'
        '<line x1="15" y1="15" x2="21" y2="21"/>'
        '<line x1="4" y1="4" x2="9" y2="9"/>'
    ),
    "queue": (
        '<polygon points="12 2 2 7 12 12 22 7 12 2"/>'
        '<polyline points="2 12 12 17 22 12"/>'
        '<polyline points="2 17 12 22 22 17"/>'
    ),
    "results": (
        '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/>'
        '<polyline points="22 4 12 14.01 9 11.01"/>'
    ),
    "explorer": (
        '<circle cx="12" cy="12" r="10"/>'
        '<polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/>'
    ),
    "history": (
        '<circle cx="12" cy="12" r="10"/>'
        '<polyline points="12 6 12 12 16 14"/>'
    ),
    "settings": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.77 1 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>'
    ),
    "help": (
        '<circle cx="12" cy="12" r="10"/>'
        '<path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/>'
        '<line x1="12" y1="17" x2="12.01" y2="17"/>'
    ),
    "upload": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="17 8 12 3 7 8"/>'
        '<line x1="12" y1="3" x2="12" y2="15"/>'
    ),
    "file": (
        '<path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/>'
        '<polyline points="13 2 13 9 20 9"/>'
    ),
    "folder": (
        '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>'
    ),
    "play": '<polygon points="5 3 19 12 5 21 5 3"/>',
    "back": '<line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>',
    "reset": (
        '<polyline points="1 4 1 10 7 10"/>'
        '<path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>'
    ),
    "save": (
        '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/>'
        '<polyline points="17 21 17 13 7 13 7 21"/>'
        '<polyline points="7 3 7 8 15 8"/>'
    ),
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "theme": (
        '<circle cx="12" cy="12" r="5"/>'
        '<line x1="12" y1="1" x2="12" y2="3"/>'
        '<line x1="12" y1="21" x2="12" y2="23"/>'
        '<line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/>'
        '<line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/>'
        '<line x1="1" y1="12" x2="3" y2="12"/>'
        '<line x1="21" y1="12" x2="23" y2="12"/>'
    ),
}


def ensure_qss_icons(
    theme_name: str,
    chevron_color: str,
    check_color: str,
    radio_color: str,
) -> dict[str, str]:
    """Write crisp SVG icons for QSS `url(...)` controls and return POSIX file paths."""
    icon_dir = Path(tempfile.gettempdir()) / "ufc_qss_icons" / theme_name.lower()
    icon_dir.mkdir(parents=True, exist_ok=True)

    chevron_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        f'<path d="M2.5 4.25L6 7.75L9.5 4.25" fill="none" stroke="{chevron_color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    check_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
        f'<path d="M2.3 6.2L4.9 8.8L9.7 3.4" fill="none" stroke="{check_color}" '
        'stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    radio_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
        f'<circle cx="5" cy="5" r="3" fill="{radio_color}"/></svg>'
    )

    files = {
        "chevron": (icon_dir / "chevron.svg", chevron_svg),
        "check": (icon_dir / "check.svg", check_svg),
        "radio": (icon_dir / "radio.svg", radio_svg),
    }
    paths: dict[str, str] = {}
    for key, (path, content) in files.items():
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
        paths[key] = path.as_posix()
    return paths


@lru_cache(maxsize=64)
def app_logo_pixmap(accent_hex: str, accent_text_hex: str, size: int = 44) -> QPixmap:
    """Render the custom geometric Universal File Converter SVG logo mark."""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">'
        f'<rect x="2" y="2" width="44" height="44" rx="12" fill="{accent_hex}"/>'
        f'<path d="M14 14h10l6 6v14a2 2 0 0 1-2 2H14a2 2 0 0 1-2-2V16a2 2 0 0 1 2-2z" '
        f'fill="none" stroke="{accent_text_hex}" stroke-width="2.2" stroke-linejoin="round"/>'
        f'<polyline points="24 14 24 20 30 20" fill="none" stroke="{accent_text_hex}" stroke-width="2.2" stroke-linejoin="round"/>'
        f'<path d="M17 27h14m0 0-3.5-3.5M31 27l-3.5 3.5" fill="none" stroke="{accent_text_hex}" '
        f'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'
        f'<circle cx="35" cy="14" r="3" fill="{accent_text_hex}" opacity="0.9"/>'
        f'</svg>'
    ).encode("utf-8")
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    QSvgRenderer(svg).render(painter, pm.rect())
    painter.end()
    return pm


def app_window_icon(accent_hex: str, accent_text_hex: str) -> QIcon:
    """Build multi-resolution QIcon for MainWindow titlebar & taskbar."""
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64):
        icon.addPixmap(app_logo_pixmap(accent_hex, accent_text_hex, size=sz))
    return icon


@lru_cache(maxsize=256)
def ui_pixmap(name: str, fg_hex: str, size: int = 18) -> QPixmap:
    """Render a crisp Lucide-style UI vector icon as QPixmap."""
    body = _UI_SVG_PATHS.get(name, _UI_SVG_PATHS["file"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
        f'fill="none" stroke="{fg_hex}" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round">{body}</svg>'
    ).encode("utf-8")
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    QSvgRenderer(svg).render(painter, pm.rect())
    painter.end()
    return pm


def ui_icon(name: str, fg_hex: str, size: int = 18) -> QIcon:
    """Return a QIcon for sidebar navigation or action buttons."""
    return QIcon(ui_pixmap(name, fg_hex, size=size))


@lru_cache(maxsize=256)
def category_pixmap(
    category: FormatCategory,
    fg_hex: str,
    bg_hex: str,
    size: int = 34,
) -> QPixmap:
    """Render a crisp rounded badge QPixmap with a vector SVG icon for the given category."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(QColor(bg_hex))
    painter.setPen(Qt.PenStyle.NoPen)
    radius = max(6, size // 4)
    painter.drawRoundedRect(0, 0, size, size, radius, radius)

    body = _CATEGORY_SVG_PATHS.get(category, _CATEGORY_SVG_PATHS[FormatCategory.OTHER])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
        f'fill="none" stroke="{fg_hex}" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round">{body}</svg>'
    ).encode("utf-8")
    renderer = QSvgRenderer(svg)
    pad = max(5, size // 5)
    renderer.render(painter, pm.rect().adjusted(pad, pad, -pad, -pad))
    painter.end()
    return pm


def search_icon(fg_hex: str, size: int = 16) -> QIcon:
    """Render a crisp magnifying-glass QIcon for search inputs."""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" '
        f'fill="none" stroke="{fg_hex}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="11" cy="11" r="7"/>'
        '<line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>'
    ).encode("utf-8")
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    QSvgRenderer(svg).render(painter, pm.rect())
    painter.end()
    return QIcon(pm)
