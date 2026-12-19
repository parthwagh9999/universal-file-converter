"""Registry coverage and route-integrity verification tests."""

from __future__ import annotations

from core.graph import ConversionGraph
from core.models import ConversionObjective, EngineStatus, FidelityLevel
from core.registry import AdapterRegistry


def test_registry_has_at_least_250_unique_convertible_extensions(
    registry: AdapterRegistry,
    engine_manager,
) -> None:
    statuses = engine_manager.refresh()
    report = registry.get_coverage_report(statuses)

    # Strictly unique canonical extensions participating in at least one real implemented route
    assert report["unique_canonical_formats"] >= 250, (
        f"Expected >= 250 canonical formats, got {report['unique_canonical_formats']}"
    )
    assert report["unique_convertible_extensions"] >= 250, (
        f"Expected >= 250 unique convertible extensions with real routes, got "
        f"{report['unique_convertible_extensions']} (orphaned: {report['orphaned_formats']})"
    )
    assert report["orphaned_formats"] == [], (
        f"Orphaned formats with zero implemented routes: {report['orphaned_formats']}"
    )
    assert report["total_implemented_routes"] > 0


def test_registry_rejects_aliases_stubs_and_duplicate_extensions(
    registry: AdapterRegistry,
) -> None:
    specs = registry.list_formats()
    seen_exts: set[str] = set()
    seen_aliases: set[str] = set()

    for spec in specs:
        assert spec.extension == spec.extension.lower().lstrip(".")
        assert spec.extension not in seen_exts, f"Duplicate canonical extension: {spec.extension}"
        seen_exts.add(spec.extension)

        for alias in spec.aliases:
            assert alias not in seen_exts, f"Alias {alias} collides with canonical extension"
            assert alias not in seen_aliases, f"Alias {alias} registered twice"
            seen_aliases.add(alias)

    # Every route must be genuinely implemented and non-UNSUPPORTED, and have a real adapter
    for route in registry.get_all_routes():
        assert route.is_implemented is True
        assert route.fidelity != FidelityLevel.UNSUPPORTED
        assert route.source_ext != route.target_ext
        assert registry.get_adapter(route.adapter_name) is not None
        assert route.engine_name.strip() != ""


def test_conversion_graph_cumulative_fidelity_rules(
    registry: AdapterRegistry,
    graph: ConversionGraph,
    engine_manager,
) -> None:
    statuses: dict[str, EngineStatus] = engine_manager.refresh()

    # Identity plan is lossless and 0 steps
    same = graph.find_best_plan("png", "png", statuses)
    assert same.overall_fidelity == FidelityLevel.LOSSLESS
    assert len(same.steps) == 0
    assert same.is_available is True

    # Verify FidelityLevel.combine invariants
    assert FidelityLevel.combine(FidelityLevel.LOSSLESS, FidelityLevel.LOSSLESS) == FidelityLevel.LOSSLESS
    assert FidelityLevel.combine(FidelityLevel.LOSSLESS, FidelityLevel.LOSSY) == FidelityLevel.LOSSY
    assert FidelityLevel.combine(FidelityLevel.HIGH_FIDELITY, FidelityLevel.PARTIAL) == FidelityLevel.PARTIAL
    assert FidelityLevel.combine(FidelityLevel.LOSSLESS, FidelityLevel.UNSUPPORTED) == FidelityLevel.UNSUPPORTED

    # Non-existent format returns UNSUPPORTED cleanly
    bogus = graph.find_best_plan("nonexistent_xyz_1", "nonexistent_xyz_2", statuses)
    assert bogus.overall_fidelity == FidelityLevel.UNSUPPORTED
    assert bogus.is_available is False

    # Multi-step vs direct plan sanity for an image route if registered
    if registry.get_format("png") and registry.get_format("webp"):
        plan = graph.find_best_plan(
            "png",
            "webp",
            statuses,
            objective=ConversionObjective.SMALLEST_LOSSLESS,
            prefer_lossless=True,
        )
        assert plan.is_available is True
        assert len(plan.steps) >= 1
