"""Watch-folder automation manager (disabled by default, loop-safe)."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from core.models import CollisionPolicy, ConversionObjective, ConversionOptions

logger = logging.getLogger("ufc.watch")


@dataclass
class WatchFolderRule:
    """Configuration for a single watched directory."""

    rule_id: str
    watch_dir: str
    output_dir: str
    target_ext: str
    source_extensions: list[str] = field(default_factory=list)  # empty = any supported
    recursive: bool = False
    enabled: bool = False
    objective: str = ConversionObjective.PRESERVE_VISUAL.value
    naming_template: str = "{stem}"
    collision_policy: str = CollisionPolicy.RENAME.value


class WatchFolderManager:
    """Polls enabled watch folders and submits conversions via callback.

    Disabled by default to avoid unexpected background disk activity.
    """

    def __init__(
        self,
        config_path: Path,
        submit_callback: Callable[[Path, str, Path, ConversionOptions], object] | None = None,
        poll_interval_seconds: float = 2.0,
    ) -> None:
        self._config_path = Path(config_path)
        self._submit_cb = submit_callback
        self._poll_interval = max(0.5, float(poll_interval_seconds))
        self._lock = threading.RLock()
        self._rules: dict[str, WatchFolderRule] = {}
        self._seen_files: dict[str, tuple[int, int]] = {}  # path -> (mtime_ns, size)
        self._global_enabled = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._load()

    def set_submit_callback(
        self,
        cb: Callable[[Path, str, Path, ConversionOptions], object],
    ) -> None:
        self._submit_cb = cb

    def _load(self) -> None:
        if not self._config_path.exists():
            return
        try:
            data = json.loads(self._config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._global_enabled = bool(data.get("enabled", False))
                for item in data.get("rules", []):
                    rule = WatchFolderRule(**item)
                    self._rules[rule.rule_id] = rule
        except Exception:
            pass

    def _save(self) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled": self._global_enabled,
            "rules": [asdict(r) for r in self._rules.values()],
        }
        self._config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    @property
    def is_enabled(self) -> bool:
        return self._global_enabled

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._global_enabled = bool(enabled)
            self._save()
        if enabled:
            self.start()
        else:
            self.stop()

    def list_rules(self) -> list[WatchFolderRule]:
        with self._lock:
            return list(self._rules.values())

    def add_rule(self, rule: WatchFolderRule) -> None:
        with self._lock:
            self._rules[rule.rule_id] = rule
            self._save()

    def remove_rule(self, rule_id: str) -> bool:
        with self._lock:
            if rule_id in self._rules:
                del self._rules[rule_id]
                self._save()
                return True
            return False

    def start(self) -> None:
        with self._lock:
            if not self._global_enabled:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="ufc-watch", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._thread = None

    def scan_once(self) -> int:
        """Run one deterministic scan pass across enabled rules. Returns count submitted."""
        if self._submit_cb is None:
            return 0

        submitted = 0
        with self._lock:
            rules = [r for r in self._rules.values() if r.enabled]

        for rule in rules:
            watch_dir = Path(rule.watch_dir)
            out_dir = Path(rule.output_dir)
            if not watch_dir.is_dir():
                continue

            iterator = watch_dir.rglob("*") if rule.recursive else watch_dir.glob("*")
            allowed_exts = {e.lower().lstrip(".") for e in rule.source_extensions if e.strip()}
            target_ext = rule.target_ext.lower().lstrip(".")

            for path in iterator:
                if not path.is_file():
                    continue
                # Never pick up files inside output_dir or partial temp files
                try:
                    if out_dir.resolve() in path.resolve().parents:
                        continue
                except OSError:
                    continue
                if path.suffix.lower() in {".tmp", ".part", ".crdownload"}:
                    continue

                ext = path.suffix.lower().lstrip(".")
                if ext == target_ext and not allowed_exts:
                    continue
                if allowed_exts and ext not in allowed_exts:
                    continue

                try:
                    st = path.stat()
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                key = f"{rule.rule_id}::{path.resolve()}"
                if self._seen_files.get(key) == sig:
                    continue

                self._seen_files[key] = sig
                try:
                    obj = ConversionObjective(rule.objective)
                except ValueError:
                    obj = ConversionObjective.PRESERVE_VISUAL
                try:
                    col = CollisionPolicy(rule.collision_policy)
                except ValueError:
                    col = CollisionPolicy.RENAME

                opts = ConversionOptions(
                    objective=obj,
                    naming_template=rule.naming_template or "{stem}",
                    collision_policy=col,
                    confirm_lossy=True,
                )
                try:
                    self._submit_cb(path, target_ext, out_dir, opts)
                    submitted += 1
                except Exception as exc:
                    logger.warning("Watch-folder submit failed for %s: %s", path.name, exc)
        return submitted

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._global_enabled:
                self.scan_once()
            self._stop_event.wait(self._poll_interval)
