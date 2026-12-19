"""Shared pytest fixtures for Universal File Converter QA suite."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.engine_manager import EngineManager
from core.graph import ConversionGraph
from core.identifier import FileIdentifier
from core.planner import ConversionPlanner
from core.registry import AdapterRegistry
from tests.fixtures.generate_fixtures import FIXTURES_ROOT, ensure_all_fixtures


@pytest.fixture(scope="session")
def fixtures_manifest() -> dict[str, dict[str, Path]]:
    """Ensure all synthetic fixtures exist on disk and return their path mapping."""
    return ensure_all_fixtures(FIXTURES_ROOT, force=False)


@pytest.fixture(scope="session")
def engine_manager() -> EngineManager:
    return EngineManager()


@pytest.fixture(scope="session")
def registry() -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.discover_adapters("adapters")
    return reg


@pytest.fixture(scope="session")
def graph(registry: AdapterRegistry) -> ConversionGraph:
    return ConversionGraph(registry)


@pytest.fixture(scope="session")
def planner(registry: AdapterRegistry, graph: ConversionGraph) -> ConversionPlanner:
    return ConversionPlanner(registry, graph)


@pytest.fixture(scope="session")
def identifier(registry: AdapterRegistry) -> FileIdentifier:
    return FileIdentifier(registry=registry)


@pytest.fixture(scope="session", autouse=True)
def _qt_offscreen_env() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
