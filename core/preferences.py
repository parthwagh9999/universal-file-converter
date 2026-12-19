"""Persistent local user preferences and performance profile settings."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.models import CollisionPolicy, ConversionObjective


VALID_THEMES = ("White", "Dark", "Night", "Day", "Vibrant", "Aesthetic")
VALID_PERFORMANCE_PROFILES = ("Low", "Balanced", "Max")


def recommended_workers(profile: str) -> int:
    cpus = os.cpu_count() or 4
    if profile == "Low":
        return 1
    if profile == "Max":
        return max(2, cpus)
    return max(2, min(4, cpus // 2 or 2))


@dataclass
class UserPreferences:
    """User-configurable settings persisted locally in JSON."""

    theme: str = "Dark"
    performance_profile: str = "Balanced"
    max_workers: int = 0  # 0 means derive from performance_profile
    lossless_first: bool = True
    default_objective: str = ConversionObjective.PRESERVE_VISUAL.value
    default_collision_policy: str = CollisionPolicy.RENAME.value
    default_naming_template: str = "{stem}"
    default_output_dir: str = ""
    use_source_dir_for_output: bool = True
    history_retention_days: int = 90
    watch_folders_enabled: bool = False
    temp_retention_hours: int = 0
    confirm_before_lossy: bool = True
    preserve_timestamps: bool = False
    max_file_size_mb: int = 0  # 0 = unlimited (no artificial paywall limits)

    def effective_workers(self) -> int:
        if self.max_workers and self.max_workers > 0:
            return self.max_workers
        return recommended_workers(self.performance_profile)


class PreferencesManager:
    """Thread-safe loader and saver for `UserPreferences`."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._prefs = self._load()

    def _load(self) -> UserPreferences:
        if not self._path.exists():
            return UserPreferences()
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return UserPreferences()
            defaults = asdict(UserPreferences())
            filtered = {k: v for k, v in data.items() if k in defaults}
            prefs = UserPreferences(**filtered)
            if prefs.theme not in VALID_THEMES:
                prefs.theme = "Dark"
            if prefs.performance_profile not in VALID_PERFORMANCE_PROFILES:
                prefs.performance_profile = "Balanced"
            return prefs
        except Exception:
            return UserPreferences()

    def get(self) -> UserPreferences:
        with self._lock:
            return UserPreferences(**asdict(self._prefs))

    def update(self, **kwargs: Any) -> UserPreferences:
        with self._lock:
            current = asdict(self._prefs)
            for k, v in kwargs.items():
                if k in current:
                    current[k] = v
            if current["theme"] not in VALID_THEMES:
                current["theme"] = "Dark"
            if current["performance_profile"] not in VALID_PERFORMANCE_PROFILES:
                current["performance_profile"] = "Balanced"
            self._prefs = UserPreferences(**current)
            self.save()
            return UserPreferences(**asdict(self._prefs))

    def save(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(asdict(self._prefs), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
