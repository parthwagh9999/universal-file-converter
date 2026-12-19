"""Base adapter contract implemented by every format/domain adapter."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable

from core.models import (
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    EngineStatus,
    FileInspection,
    FormatCategory,
    FormatSpec,
    VerificationReport,
)

ProgressCallback = Callable[[float, str], None]


class BaseAdapter(ABC):
    """Abstract base class for modular format conversion adapters.

    Subclasses are discovered dynamically by `core.registry.AdapterRegistry` from
    modules inside `adapters/`. Each adapter declares its supported `FormatSpec`s
    and `ConversionRoute`s and executes conversions inside an isolated `work_dir`
    without modifying `source_path`.
    """

    name: str = "base"
    display_name: str = "Base Adapter"
    description: str = ""
    supported_categories: tuple[FormatCategory, ...] = ()

    @abstractmethod
    def get_formats(self) -> list[FormatSpec]:
        """Return canonical `FormatSpec` declarations provided by this adapter."""

    @abstractmethod
    def get_routes(self) -> list[ConversionRoute]:
        """Return direct `ConversionRoute` edges implemented by this adapter."""

    def is_route_available(
        self,
        route: ConversionRoute,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> bool:
        """Return True if all required engines/libraries for `route` are available."""
        if not route.is_implemented:
            return False
        if route.required_engine and engine_statuses is not None:
            status = engine_statuses.get(route.required_engine)
            if status is None or not status.available:
                return False
        return True

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        """Optionally enrich `base_inspection` with domain-specific metadata/checks.

        Adapters may return `None` to fall back to core inspection, or return the
        updated `FileInspection` object.
        """
        return base_inspection

    @abstractmethod
    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        """Execute a direct conversion from `source_path` to `target_path`.

        Implementations MUST:
        1. Treat `source_path` as strictly read-only.
        2. Place any intermediate artifacts inside `work_dir`.
        3. Check `cancel_event.is_set()` periodically for long-running work.
        4. Populate `ConversionResult` accurately (warnings, engine_name, fidelity).
        """

    def verify(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
    ) -> VerificationReport | None:
        """Optionally run domain-specific post-conversion verification."""
        return None
