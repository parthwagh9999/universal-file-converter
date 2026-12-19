# Developer Guide & Custom Format Adapter Plugin Tutorial

This guide covers the codebase architecture, core contracts, security rules, and a complete step-by-step tutorial for building, registering, and testing a new format adapter plugin.

---

## 1. Repository Architecture

```text
All in one file converter/
├── app/                # Entrypoint (main.py), local OS paths (config.py), privacy-filtered logging
├── core/               # Pure-Python orchestration (NO PySide6 UI imports)
│   ├── models.py       # Shared dataclasses & enums (FormatSpec, ConversionRoute, FidelityLevel, ...)
│   ├── registry.py     # Dynamic adapter discovery & strict unique-extension registry
│   ├── graph.py        # Fidelity-first Dijkstra route finder & cumulative degradation
│   ├── planner.py      # Objective-based target recommendations
│   ├── identifier.py   # Magic-byte/container inspection & mismatch/corruption detection
│   ├── engine_manager.py # Runtime probe for Python libs and optional external CLIs
│   ├── preflight.py    # Pre-conversion risk, font, and safety checks
│   ├── verifier.py     # Independent post-conversion verification
│   ├── orchestrator.py # End-to-end 6-stage pipeline coordinator
│   ├── jobs.py         # Bounded worker pool with pause/resume/cancel
│   ├── naming.py       # Template-based collision-safe output naming
│   ├── history.py      # Local SQLite persistence (WAL mode)
│   ├── presets.py      # Reusable conversion presets
│   ├── preferences.py  # Persistent user preferences
│   └── watch.py        # Opt-in watch-folder automation
├── security/           # Hardened safety utilities
│   ├── validation.py   # Path traversal, Windows reserved names, symlink/junction & disk guards
│   ├── subprocess_safe.py # list-only, shell=False, CREATE_NO_WINDOW, clean env, timeout/cancel
│   ├── archive_safe.py # Zip-slip, symlink escape, compression-ratio / zip-bomb protection
│   ├── temp_isolation.py # Isolated per-job work_dir ensuring source immutability
│   └── dangerous_files.py # Static inspection for macros, PDF JS, SVG/XXE, pickle opcodes
├── engines/            # Low-level conversion implementations (documents, media, data, 3d, ...)
├── adapters/           # BaseAdapter subclasses discovered automatically by AdapterRegistry
├── ui/                 # PySide6 desktop frontend (zero conversion logic)
├── packaging/          # PyInstaller specs, Windows/Linux/macOS installers & manifests
├── tools/              # Maintenance scripts (generate_coverage_report.py)
└── tests/              # Comprehensive pytest suite + programmatically generated fixtures
```

---

## 2. How Adapter Discovery Works

At startup, `ConversionOrchestrator` calls `AdapterRegistry.discover_adapters("adapters")` (defined in `core/registry.py`):

1. `pkgutil.iter_modules` scans every non-private module in `adapters/` (skipping `base.py` and `_*`).
2. Every concrete subclass of `adapters.base.BaseAdapter` defined in that module is instantiated (`obj()`) and passed to `register_adapter()`.
3. `AdapterRegistry` enforces strict invariants:
   - **No duplicate canonical extensions**: Two adapters cannot declare a `FormatSpec` for the same `extension` (raises `RegistryError`).
   - **No alias inflation**: Aliases (e.g. `jpeg` -> `jpg`, `tif` -> `tiff`) live in `FormatSpec.aliases` and are resolved via `resolve_extension()`. Never register an alias as its own `FormatSpec`.
   - **No fake routes**: Routes with `is_implemented=False` or `fidelity=FidelityLevel.UNSUPPORTED` are excluded from convertible coverage.

---

## 3. Step-by-Step Tutorial: Adding a Custom Format Adapter Plugin

Suppose you want to add support for **CBOR** (Concise Binary Object Representation, `.cbor`) converting losslessly to/from **JSON** (`.json`) and **YAML** (`.yaml`).

### Step 1: Create the Low-Level Engine (`engines/cbor_engine.py`)

Keep format parsing and serialization logic inside `engines/`, independent of adapter registration or UI code:

```python
"""Pure conversion engine for CBOR <-> JSON/YAML."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_cbor(source_path: Path) -> Any:
    import cbor2  # example dependency

    with source_path.open("rb") as fh:
        return cbor2.load(fh)


def write_cbor(data: Any, target_path: Path) -> None:
    import cbor2

    with target_path.open("wb") as fh:
        cbor2.dump(data, fh)
```

> **Security Rule**: Never deserialize untrusted inputs with `pickle.load()`, `marshal.loads()`, or `yaml.load()` (always use `yaml.safe_load()`). Never pass user paths into `shell=True`.

### Step 2: Implement `BaseAdapter` in `adapters/cbor_adapter.py`

Create a new module inside `adapters/`. `AdapterRegistry` discovers it automatically!

```python
"""Adapter plugin registering CBOR format and routes."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from adapters.base import BaseAdapter, ProgressCallback
from core.models import (
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FormatCategory,
    FormatSpec,
    VerificationCheck,
    VerificationReport,
)


class CborAdapter(BaseAdapter):
    """Modular adapter for Concise Binary Object Representation (.cbor)."""

    name = "cbor"
    display_name = "CBOR Structured Data Adapter"
    description = "Lossless conversion between CBOR and JSON."
    supported_categories = (FormatCategory.DATA,)

    def get_formats(self) -> list[FormatSpec]:
        # Declare ONLY new canonical extensions not already owned by another adapter!
        # Since `json` is already owned by data_3d_adapters, only declare `cbor` here.
        return [
            FormatSpec(
                extension="cbor",
                name="Concise Binary Object Representation",
                category=FormatCategory.DATA,
                mime_types=("application/cbor",),
                aliases=(),
                description="RFC 8949 binary structured data format",
                can_read=True,
                can_write=True,
                supports_metadata=False,
                lossless_capable=True,
                capabilities=("structured_data", "binary_json"),
            )
        ]

    def get_routes(self) -> list[ConversionRoute]:
        return [
            ConversionRoute(
                source_ext="cbor",
                target_ext="json",
                adapter_name=self.name,
                engine_name="cbor2",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                cost=1.0,
                priority=90,
                preserves=("keys", "lists", "numbers", "strings", "booleans"),
                drops=("cbor_tags_not_native_to_json",),
                notes="Byte strings are base64-encoded if present.",
                is_implemented=True,
            ),
            ConversionRoute(
                source_ext="json",
                target_ext="cbor",
                adapter_name=self.name,
                engine_name="cbor2",
                fidelity=FidelityLevel.LOSSLESS,
                cost=1.0,
                priority=90,
                preserves=("keys", "lists", "numbers", "strings", "booleans", "nulls"),
                is_implemented=True,
            ),
        ]

    def inspect(
        self,
        path: Path,
        base_inspection: FileInspection | None = None,
    ) -> FileInspection | None:
        if base_inspection is None or path.suffix.lower().lstrip(".") != "cbor":
            return base_inspection
        # Optionally enrich inspection with structured stats (read-only!)
        base_inspection.technical_details["cbor_rfc"] = "8949"
        return base_inspection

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
        if cancel_event and cancel_event.is_set():
            return ConversionResult(
                success=False,
                status=ConversionStatus.CANCELLED,
                source_path=source_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=route.engine_name,
                fidelity=route.fidelity,
            )

        if progress_cb:
            progress_cb(0.2, "Reading source structured data")

        # 1. Stage output in isolated work_dir before writing final target_path
        staged = work_dir / f"output.{route.target_ext}"

        if route.source_ext == "cbor" and route.target_ext == "json":
            from engines.cbor_engine import read_cbor

            payload = read_cbor(source_path)
            indent = 2 if options.pretty else None
            staged.write_text(json.dumps(payload, indent=indent), encoding=options.encoding)
        elif route.source_ext == "json" and route.target_ext == "cbor":
            from engines.cbor_engine import write_cbor

            payload = json.loads(source_path.read_text(encoding=options.encoding))
            write_cbor(payload, staged)
        else:
            return ConversionResult(
                success=False,
                status=ConversionStatus.FAILED,
                source_path=source_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=route.engine_name,
                fidelity=FidelityLevel.UNSUPPORTED,
                error_message=f"Unsupported route: {route.source_ext} -> {route.target_ext}",
            )

        if progress_cb:
            progress_cb(0.9, "Writing verified output")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        staged.replace(target_path)

        return ConversionResult(
            success=True,
            status=ConversionStatus.COMPLETED,
            source_path=source_path,
            output_path=target_path,
            source_ext=route.source_ext,
            target_ext=route.target_ext,
            adapter_name=self.name,
            engine_name=route.engine_name,
            fidelity=route.fidelity,
        )

    def verify(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
    ) -> VerificationReport | None:
        exists = target_path.is_file()
        size = target_path.stat().st_size if exists else 0
        checks = [
            VerificationCheck(
                name="non_empty_output",
                passed=exists and size > 0,
                expected="> 0 bytes",
                actual=f"{size} bytes",
                message="Output file exists and is non-empty",
            )
        ]
        return VerificationReport(
            passed=all(c.passed for c in checks),
            output_exists=exists,
            output_size_bytes=size,
            checks=checks,
            summary="CBOR verification passed" if all(c.passed for c in checks) else "Verification failed",
        )
```

### Step 3: Register Engine Availability (If Using New Dependencies or CLIs)

If your adapter relies on an optional library or external binary:

1. Declare `required_engine="my-engine"` on the `ConversionRoute`.
2. Add the engine probe to `core/engine_manager.py` (`_PYTHON_ENGINES` or a `_probe_*` method).
3. Override `is_route_available()` only if custom multi-engine logic is needed (by default `BaseAdapter.is_route_available()` checks `engine_statuses[route.required_engine].available`).
4. Add license metadata to `THIRD_PARTY_LICENSES.md`, `SBOM.json`, and `docs/ENGINE_LICENSING.md`.

### Step 4: Add Format Magic Bytes (Optional, Recommended)

If your format has a distinct magic signature or container structure, add detection logic to `core/identifier.py` so `FileIdentifier` detects mismatches accurately (e.g., a `.cbor` file renamed to `.bin` or `.json`).

### Step 5: Write Automated Tests & Regenerate Coverage Reports

1. Add programmatic fixture generation and round-trip fidelity checks in `tests/` (never commit copyrighted test files):
   - Verify source file SHA-256 before and after conversion is unchanged.
   - Independently parse the converted output and assert structural/semantic equivalence.
2. Run tests and coverage generation:

```bash
pytest -v
python tools/generate_coverage_report.py
```

### Step 6: Verify Multi-Step Graph Integration

Because `core/graph.py` automatically composes routes using `FidelityLevel.combine()`, registering `cbor <-> json` automatically enables multi-step paths such as `cbor -> json -> yaml` or `cbor -> json -> csv` when `allow_multi_step=True`, without writing N×N conversion code!
