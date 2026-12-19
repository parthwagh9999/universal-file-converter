"""Dynamic adapter discovery, strict unique extension registry, and coverage reporting."""

from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
from collections import defaultdict
from typing import Any

from adapters.base import BaseAdapter
from core.models import (
    ConversionRoute,
    EngineStatus,
    FidelityLevel,
    FormatCategory,
    FormatSpec,
)

logger = logging.getLogger("ufc.registry")


class RegistryError(ValueError):
    """Raised when an adapter violates unique format or route invariants."""


class AdapterRegistry:
    """Central registry of format specifications, adapters, and conversion routes.

    Enforces strict deduplication:
    - Canonical extensions are unique across the entire registry (aliases cannot be
      registered separately as duplicate formats, nor can two adapters claim the
      same canonical extension).
    - Coverage metrics explicitly separate canonical convertible extensions from
      alias mappings so extension counts are never inflated.
    """

    def __init__(self) -> None:
        self._adapters: dict[str, BaseAdapter] = {}
        self._formats: dict[str, FormatSpec] = {}
        self._format_owners: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._routes: list[ConversionRoute] = []
        self._routes_from: dict[str, list[ConversionRoute]] = defaultdict(list)
        self._routes_to: dict[str, list[ConversionRoute]] = defaultdict(list)
        self._seen_route_keys: set[tuple[str, str, str, str]] = set()

    def discover_adapters(self, package_name: str = "adapters") -> list[str]:
        """Dynamically import all modules in `adapters/` and register `BaseAdapter` subclasses."""
        discovered: list[str] = []
        try:
            package = importlib.import_module(package_name)
        except ImportError as exc:
            logger.warning("Adapter package '%s' could not be imported: %s", package_name, exc)
            return discovered

        package_path = getattr(package, "__path__", None)
        if not package_path:
            return discovered

        for module_info in pkgutil.iter_modules(package_path):
            if module_info.name.startswith("_") or module_info.name == "base":
                continue
            full_name = f"{package_name}.{module_info.name}"
            try:
                module = importlib.import_module(full_name)
            except Exception as exc:
                logger.exception("Failed importing adapter module %s: %s", full_name, exc)
                continue

            for _, obj in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(obj, BaseAdapter)
                    and obj is not BaseAdapter
                    and not inspect.isabstract(obj)
                    and obj.__module__ == module.__name__
                ):
                    adapter_instance = obj()
                    self.register_adapter(adapter_instance)
                    discovered.append(adapter_instance.name)

        return discovered

    def register_adapter(self, adapter: BaseAdapter) -> None:
        """Register an adapter instance along with its formats and routes."""
        if adapter.name in self._adapters:
            raise RegistryError(f"Duplicate adapter name: {adapter.name}")

        self._adapters[adapter.name] = adapter

        for spec in adapter.get_formats():
            self._register_format(spec, adapter.name)

        for route in adapter.get_routes():
            self._register_route(route, adapter)

    def _register_format(self, spec: FormatSpec, adapter_name: str) -> None:
        ext = spec.extension.lower().lstrip(".")
        if not ext:
            raise RegistryError(f"Adapter '{adapter_name}' registered empty extension")

        if ext in self._formats:
            owner = self._format_owners[ext]
            raise RegistryError(
                f"Duplicate canonical extension '.{ext}' in '{adapter_name}' "
                f"(already owned by '{owner}')"
            )
        if ext in self._aliases:
            canonical = self._aliases[ext]
            raise RegistryError(
                f"Extension '.{ext}' in '{adapter_name}' conflicts with existing alias "
                f"for '.{canonical}'"
            )

        for alias in spec.aliases:
            a = alias.lower().lstrip(".")
            if a in self._formats:
                raise RegistryError(
                    f"Alias '.{a}' for '.{ext}' conflicts with canonical extension '.{a}'"
                )
            if a in self._aliases and self._aliases[a] != ext:
                raise RegistryError(
                    f"Alias '.{a}' for '.{ext}' already mapped to '.{self._aliases[a]}'"
                )

        self._formats[ext] = spec
        self._format_owners[ext] = adapter_name
        for alias in spec.aliases:
            self._aliases[alias.lower().lstrip(".")] = ext

    def _register_route(self, route: ConversionRoute, adapter: BaseAdapter) -> None:
        if not route.is_implemented or route.fidelity == FidelityLevel.UNSUPPORTED:
            return

        src = self.resolve_extension(route.source_ext)
        dst = self.resolve_extension(route.target_ext)
        if src == dst:
            return

        normalized = ConversionRoute(
            source_ext=src,
            target_ext=dst,
            adapter_name=route.adapter_name or adapter.name,
            engine_name=route.engine_name,
            fidelity=route.fidelity,
            cost=route.cost,
            priority=route.priority,
            notes=route.notes,
            warnings=route.warnings,
            required_engine=route.required_engine,
            supports_objectives=route.supports_objectives,
            preserves=route.preserves,
            drops=route.drops,
            is_implemented=route.is_implemented,
        )

        key = (
            normalized.source_ext,
            normalized.target_ext,
            normalized.adapter_name,
            normalized.engine_name,
        )
        if key in self._seen_route_keys:
            return

        self._seen_route_keys.add(key)
        self._routes.append(normalized)
        self._routes_from[normalized.source_ext].append(normalized)
        self._routes_to[normalized.target_ext].append(normalized)

    def resolve_extension(self, ext: str) -> str:
        """Resolve an extension or alias to its canonical lowercase extension."""
        cleaned = ext.lower().lstrip(".")
        return self._aliases.get(cleaned, cleaned)

    def get_adapter(self, name: str) -> BaseAdapter | None:
        return self._adapters.get(name)

    def list_adapters(self) -> list[BaseAdapter]:
        return list(self._adapters.values())

    def get_format(self, ext: str) -> FormatSpec | None:
        return self._formats.get(self.resolve_extension(ext))

    def list_formats(
        self,
        category: FormatCategory | None = None,
        query: str | None = None,
    ) -> list[FormatSpec]:
        """Filter canonical formats by category and/or search query."""
        results: list[FormatSpec] = []
        q = query.strip().lower() if query else ""
        for spec in self._formats.values():
            if category is not None and spec.category != category:
                continue
            if q:
                haystack = " ".join(
                    [
                        spec.extension,
                        spec.name.lower(),
                        spec.description.lower(),
                        " ".join(spec.aliases),
                        " ".join(spec.mime_types),
                        " ".join(spec.capabilities),
                    ]
                )
                if q not in haystack:
                    continue
            results.append(spec)
        return sorted(results, key=lambda s: (s.category.value, s.extension))

    def get_all_routes(
        self,
        engine_statuses: dict[str, EngineStatus] | None = None,
        available_only: bool = False,
    ) -> list[ConversionRoute]:
        if not available_only:
            return list(self._routes)
        return [r for r in self._routes if self.is_route_available(r, engine_statuses)]

    def get_routes_from(
        self,
        source_ext: str,
        engine_statuses: dict[str, EngineStatus] | None = None,
        available_only: bool = False,
    ) -> list[ConversionRoute]:
        src = self.resolve_extension(source_ext)
        routes = self._routes_from.get(src, [])
        if not available_only:
            return list(routes)
        return [r for r in routes if self.is_route_available(r, engine_statuses)]

    def get_routes_to(
        self,
        target_ext: str,
        engine_statuses: dict[str, EngineStatus] | None = None,
        available_only: bool = False,
    ) -> list[ConversionRoute]:
        dst = self.resolve_extension(target_ext)
        routes = self._routes_to.get(dst, [])
        if not available_only:
            return list(routes)
        return [r for r in routes if self.is_route_available(r, engine_statuses)]

    def is_route_available(
        self,
        route: ConversionRoute,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> bool:
        adapter = self._adapters.get(route.adapter_name)
        if adapter is None:
            return False
        return adapter.is_route_available(route, engine_statuses)

    def get_supported_targets(
        self,
        source_ext: str,
        engine_statuses: dict[str, EngineStatus] | None = None,
        available_only: bool = True,
    ) -> list[str]:
        routes = self.get_routes_from(source_ext, engine_statuses, available_only=available_only)
        return sorted({r.target_ext for r in routes})

    def get_convertible_extensions(
        self,
        engine_statuses: dict[str, EngineStatus] | None = None,
        available_only: bool = False,
    ) -> set[str]:
        """Return unique canonical extensions that participate in at least one real route."""
        exts: set[str] = set()
        for route in self.get_all_routes(engine_statuses, available_only=available_only):
            if route.source_ext in self._formats:
                exts.add(route.source_ext)
            if route.target_ext in self._formats:
                exts.add(route.target_ext)
        return exts

    def get_coverage_report(
        self,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> dict[str, Any]:
        """Generate an auditable, alias-free format & route coverage report."""
        convertible_all = self.get_convertible_extensions(engine_statuses, available_only=False)
        convertible_avail = self.get_convertible_extensions(engine_statuses, available_only=True)
        avail_routes = self.get_all_routes(engine_statuses, available_only=True)

        by_category: dict[str, dict[str, Any]] = {}
        for cat in FormatCategory:
            cat_specs = [s for s in self._formats.values() if s.category == cat]
            if not cat_specs:
                continue
            cat_exts = {s.extension for s in cat_specs}
            by_category[cat.value] = {
                "registered": len(cat_exts),
                "convertible": len(cat_exts & convertible_all),
                "available_now": len(cat_exts & convertible_avail),
                "extensions": sorted(cat_exts),
            }

        orphaned = sorted(set(self._formats.keys()) - convertible_all)

        return {
            "adapters_count": len(self._adapters),
            "adapters": sorted(self._adapters.keys()),
            "unique_canonical_formats": len(self._formats),
            "unique_convertible_extensions": len(convertible_all),
            "unique_available_extensions": len(convertible_avail),
            "alias_mappings_count": len(self._aliases),
            "total_implemented_routes": len(self._routes),
            "available_routes_now": len(avail_routes),
            "orphaned_formats": orphaned,
            "by_category": by_category,
        }
