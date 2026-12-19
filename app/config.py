"""Application paths and environment configuration (local-first, zero telemetry)."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from app import APP_ID, APP_NAME, APP_SLUG, APP_VERSION


def default_data_dir() -> Path:
    """Return the platform-appropriate local application data directory."""
    override = os.environ.get("UFC_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()

    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        return (base / APP_NAME).resolve()
    if sys.platform == "darwin":
        return (home / "Library" / "Application Support" / APP_NAME).resolve()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (home / ".local" / "share")
    return (base / APP_SLUG).resolve()


def default_config_dir() -> Path:
    """Return the platform-appropriate local configuration directory."""
    override = os.environ.get("UFC_CONFIG_DIR")
    if override:
        return Path(override).expanduser().resolve()

    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        return (base / APP_NAME).resolve()
    if sys.platform == "darwin":
        return (home / "Library" / "Application Support" / APP_NAME).resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (home / ".config")
    return (base / APP_SLUG).resolve()


def project_root() -> Path:
    """Return repository / bundle root directory."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class AppConfig:
    """Resolved runtime directories and metadata for the application."""

    app_name: str = APP_NAME
    app_slug: str = APP_SLUG
    app_id: str = APP_ID
    version: str = APP_VERSION
    data_dir: Path = default_data_dir()
    config_dir: Path = default_config_dir()

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "history.db"

    @property
    def preferences_path(self) -> Path:
        return self.config_dir / "preferences.json"

    @property
    def presets_path(self) -> Path:
        return self.config_dir / "presets.json"

    @property
    def watch_folders_path(self) -> Path:
        return self.config_dir / "watch_folders.json"

    @property
    def temp_root(self) -> Path:
        return self.data_dir / "work"

    def ensure_dirs(self) -> None:
        for directory in (self.data_dir, self.config_dir, self.logs_dir, self.temp_root):
            directory.mkdir(parents=True, exist_ok=True)
