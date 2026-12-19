# Changelog

All notable changes to **Universal File Converter** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-18

### Added
- **Modular Core Platform (`core/`)**:
  - Strongly-typed data models (`FormatSpec`, `ConversionRoute`, `ConversionPlan`, `FileInspection`, `PreflightReport`, `VerificationReport`, `ConversionOptions`, `ConversionResult`).
  - Dynamic plugin adapter registry (`core/registry.py`) enforcing unique canonical extensions without inflating counts via aliases.
  - Fidelity-first Dijkstra conversion graph (`core/graph.py`) and planner (`core/planner.py`) with cumulative degradation rules (`LOSSLESS`, `HIGH_FIDELITY`, `LOSSY`, `PARTIAL`, `UNSUPPORTED`).
  - Deep file inspection (`core/identifier.py`) using magic bytes, container inspection, extension-mismatch detection, font analysis, stream/layer/encryption inspection, and dangerous-content flagging.
  - Preflight risk analysis (`core/preflight.py`), post-conversion independent verification (`core/verifier.py`), collision-safe output naming (`core/naming.py`), bounded worker pool with pause/resume/cancel (`core/jobs.py`), SQLite local history (`core/history.py`), presets (`core/presets.py`), preferences (`core/preferences.py`), and opt-in watch folders (`core/watch.py`).
- **Security & Privacy Isolation (`security/`)**:
  - Strict local-first operation (zero telemetry, zero automatic network calls).
  - Original-file immutability via isolated per-job temp working directories (`security/temp_isolation.py`).
  - Zip-slip, symlink escape, and zip-bomb protection (`security/archive_safe.py`).
  - Path traversal, reserved filename, and disk-space validation (`security/validation.py`).
  - Hardened `shell=False` subprocess execution with hidden Windows consoles (`security/subprocess_safe.py`).
  - Untrusted payload detection for macros, PDF JavaScript, SVG scripts/XXE, and `pickle` opcodes without executing untrusted data (`security/dangerous_files.py`).
- **Multi-Domain Engines & Adapters (`engines/`, `adapters/`)**:
  - Documents, Spreadsheets, Presentations, PDF, and Ebooks.
  - Raster Images, Camera RAW, Vector Graphics, Audio, Video Containers, and Subtitles.
  - Archives, Structured/Scientific Data, Databases/Email/Calendar, Fonts, 3D Meshes, CAD, and GIS.
- **PySide6 Desktop UI (`ui/`)**:
  - Six built-in themes: `White`, `Dark`, `Night`, `Day`, `Vibrant`, and `Aesthetic`.
  - Dashboard, File Inspection Panel, Conversion & Adaptive Advanced Options, Queue & Batch Panel, Results & Reports Panel, Format Explorer, Settings, History, and Help/About.
- **Cross-Platform Launchers, Packaging & Legal Artifacts**:
  - One-click launchers: `run.bat`, `run_debug.bat`, `run.sh`, `run.command`.
  - PyInstaller specs (`packaging/windows.spec`, `packaging/linux.spec`, `packaging/macos.spec`), Windows Inno Setup/NSIS scripts, Linux `.desktop`/AppImage/Flatpak manifest, macOS `Info.plist`/DMG script, and GitHub Actions CI/release workflow.
  - Complete `AGPL-3.0-or-later` licensing, `NOTICE`, `THIRD_PARTY_LICENSES.md`, CycloneDX `SBOM.json`, `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, and `docs/`.
