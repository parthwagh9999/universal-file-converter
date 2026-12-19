"""Built-in and user-defined conversion presets persisted locally in JSON."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from core.models import (
    CollisionPolicy,
    ConversionObjective,
    ConversionOptions,
    PresetConfig,
)


def _builtin_presets() -> list[PresetConfig]:
    return [
        PresetConfig(
            name="Archival Lossless PDF",
            description="Preserve document layout, embedded fonts, and metadata into PDF.",
            target_ext="pdf",
            objective=ConversionObjective.PRESERVE_VISUAL,
            options=ConversionOptions(
                objective=ConversionObjective.PRESERVE_VISUAL,
                prefer_lossless=True,
                embed_fonts=True,
                preserve_metadata=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Lossless Image (PNG)",
            description="Preserve pixel dimensions, alpha transparency, and ICC color profiles.",
            target_ext="png",
            objective=ConversionObjective.PRESERVE_VISUAL,
            options=ConversionOptions(
                objective=ConversionObjective.PRESERVE_VISUAL,
                prefer_lossless=True,
                preserve_alpha=True,
                preserve_icc=True,
                preserve_metadata=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Web-Ready Image (WebP)",
            description="Compact modern web image preserving alpha and animation.",
            target_ext="webp",
            objective=ConversionObjective.WEB_READY,
            options=ConversionOptions(
                objective=ConversionObjective.WEB_READY,
                prefer_lossless=False,
                quality=88,
                preserve_alpha=True,
                preserve_animation=True,
                preserve_icc=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Lossless Audio (FLAC)",
            description="Lossless FLAC audio preserving tags, sample rate, and cover art.",
            target_ext="flac",
            objective=ConversionObjective.SMALLEST_LOSSLESS,
            options=ConversionOptions(
                objective=ConversionObjective.SMALLEST_LOSSLESS,
                prefer_lossless=True,
                preserve_metadata=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Universal Video (MP4)",
            description="Stream-copy when compatible or high-quality H.264/AAC MP4.",
            target_ext="mp4",
            objective=ConversionObjective.WEB_READY,
            options=ConversionOptions(
                objective=ConversionObjective.WEB_READY,
                stream_copy_if_compatible=True,
                preserve_subtitles=True,
                preserve_chapters=True,
                preserve_metadata=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Compact Lossless Archive (7z)",
            description="LZMA2 compressed archive with entry hash verification.",
            target_ext="7z",
            objective=ConversionObjective.SMALLEST_LOSSLESS,
            options=ConversionOptions(
                objective=ConversionObjective.SMALLEST_LOSSLESS,
                prefer_lossless=True,
                verify_entry_hashes=True,
            ),
            builtin=True,
        ),
        PresetConfig(
            name="Analytics Dataset (Parquet)",
            description="Convert tabular spreadsheets or JSON/CSV to typed Apache Parquet.",
            target_ext="parquet",
            objective=ConversionObjective.STANDARDIZE_BATCH,
            options=ConversionOptions(
                objective=ConversionObjective.STANDARDIZE_BATCH,
                prefer_lossless=True,
            ),
            builtin=True,
        ),
    ]


class PresetManager:
    """Manages built-in and custom user presets."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._custom: dict[str, PresetConfig] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            for item in raw:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                opts_raw = item.get("options", {})
                obj_val = item.get("objective", ConversionObjective.PRESERVE_VISUAL.value)
                objective = ConversionObjective(obj_val) if obj_val in {o.value for o in ConversionObjective} else ConversionObjective.PRESERVE_VISUAL
                col_val = opts_raw.get("collision_policy", CollisionPolicy.RENAME.value)
                collision = CollisionPolicy(col_val) if col_val in {c.value for c in CollisionPolicy} else CollisionPolicy.RENAME
                options = ConversionOptions(
                    objective=objective,
                    prefer_lossless=bool(opts_raw.get("prefer_lossless", True)),
                    collision_policy=collision,
                    naming_template=str(opts_raw.get("naming_template", "{stem}")),
                    preserve_metadata=bool(opts_raw.get("preserve_metadata", True)),
                    preserve_icc=bool(opts_raw.get("preserve_icc", True)),
                    preserve_exif=bool(opts_raw.get("preserve_exif", True)),
                    preserve_alpha=bool(opts_raw.get("preserve_alpha", True)),
                    quality=opts_raw.get("quality"),
                )
                preset = PresetConfig(
                    name=str(item["name"]),
                    description=str(item.get("description", "")),
                    target_ext=item.get("target_ext"),
                    objective=objective,
                    options=options,
                    builtin=False,
                )
                self._custom[preset.name] = preset
        except Exception:
            pass

    def list_presets(self) -> list[PresetConfig]:
        with self._lock:
            builtins = _builtin_presets()
            customs = sorted(self._custom.values(), key=lambda p: p.name.lower())
            return [*builtins, *customs]

    def get_preset(self, name: str) -> PresetConfig | None:
        for preset in self.list_presets():
            if preset.name == name:
                return preset
        return None

    def save_preset(self, preset: PresetConfig) -> None:
        with self._lock:
            custom_copy = PresetConfig(
                name=preset.name,
                description=preset.description,
                target_ext=preset.target_ext,
                objective=preset.objective,
                options=preset.options,
                builtin=False,
            )
            self._custom[preset.name] = custom_copy
            self._persist()

    def delete_preset(self, name: str) -> bool:
        with self._lock:
            if name in self._custom:
                del self._custom[name]
                self._persist()
                return True
            return False

    def _persist(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [p.to_dict() for p in self._custom.values()]
        self._path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
