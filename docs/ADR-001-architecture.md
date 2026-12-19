# ADR-001: Universal File Converter Architecture

- **Status:** Accepted
- **Date:** 2026-12-18
- **Author:** Product Architect & Core Platform Lead
- **Target Platforms:** Windows 11, macOS (Intel & Apple Silicon), Linux (X11 / Wayland)

## 1. Context & Problem Statement

Users frequently need to inspect, validate, and convert files across hundreds of formats spanning documents, spreadsheets, presentations, ebooks, raster/RAW images, vector graphics, audio, video, subtitles, archives, structured/scientific data, databases, fonts, 3D meshes, CAD drawings, and GIS datasets. Existing solutions suffer from:
1. **Cloud privacy risks:** Uploading sensitive documents to remote web converters leaks user data and imposes artificial file-size/daily limits.
2. **Silent fidelity destruction:** Naive converters silently flatten alpha channels, drop ICC/EXIF metadata, substitute missing fonts without warning, re-encode streams lossily when a lossless remux was possible, or corrupt input files.
3. **Brittle monolithic code:** Hardcoding conversion logic inside UI callbacks makes testing, security auditing, and adding new formats difficult.

## 2. Architectural Decisions

### 2.1 Runtime & Language: Python 3.13
- **Rationale:** Python 3.13 provides mature, actively maintained bindings and pure-Python libraries across every domain (`Pillow`, `PyMuPDF`, `pikepdf`, `python-docx`, `python-pptx`, `openpyxl`, `pandas`, `pyarrow`, `odfpy`, `ebooklib`, `fontTools`, `trimesh`, `ezdxf`, `av`/PyAV, `mutagen`, `cryptography`, `scipy`, `defusedxml`), while coordinating native external tools (`FFmpeg`, `7-Zip`, `LibreOffice`, `Pandoc`, `Ghostscript`, `Calibre`) cleanly via hardened subprocess wrappers.
- **Trade-offs:** Packaging requires bundling a Python runtime (via PyInstaller / briefcases / platform packages), mitigated by pinned dependencies in `requirements.txt` and platform `.spec` manifests.

### 2.2 Desktop UI Framework: PySide6 (Qt 6)
- **Rationale:** PySide6 offers native-looking cross-platform desktop rendering across Windows, macOS, and Linux, first-class drag-and-drop, high-DPI support, offscreen testing (`QT_QPA_PLATFORM=offscreen`), rich QSS theming (6 built-in themes: White, Dark, Night, Day, Vibrant, Aesthetic), and responsive `QThread` worker isolation so heavy conversions never block the UI.
- **Licensing alignment:** PySide6 is LGPL-3.0, compatible with our open-source distribution (`AGPL-3.0-or-later` when bundled with `PyMuPDF`, or GPL/AGPL-compatible optional engines documented in `THIRD_PARTY_LICENSES.md`).

### 2.3 Modular Plugin Adapter Graph (`core/registry.py` + `core/graph.py` + `adapters/`)
- **Rationale:** Each domain implements `adapters.base.BaseAdapter`, declaring canonical `FormatSpec` items (with explicit aliases that are never double-counted as separate unique formats) and `ConversionRoute` edges tagged with `FidelityLevel` (`LOSSLESS`, `HIGH_FIDELITY`, `LOSSY`, `PARTIAL`, `UNSUPPORTED`), required engines, preserved attributes, and dropped attributes.
- **Dynamic Graph Pathfinding:** `core/graph.py` runs a fidelity-first Dijkstra search over available routes. Cumulative degradation follows strict composition rules: `LOSSLESS + X -> X`, `LOSSY` dominates `HIGH_FIDELITY`, and `PARTIAL` dominates `LOSSY`. Direct lossless or stream-copy routes always win over multi-step lossy detours.
- **Separation of Concerns:**
  - `engines/`: Low-level format readers/writers/transformers (zero UI coupling).
  - `adapters/`: Thin `BaseAdapter` wrappers registering formats, routes, inspection hooks, and verification hooks.
  - `core/`: Platform orchestration (`identifier`, `registry`, `graph`, `engine_manager`, `preflight`, `verifier`, `orchestrator`, `jobs`, `history`, `naming`, `presets`, `watch`, `preferences`).
  - `security/`: Self-contained safety & privacy guards (`validation`, `subprocess_safe`, `archive_safe`, `temp_isolation`, `dangerous_files`).
  - `ui/`: Pure PySide6 presentation layer calling `core/` services exclusively.

### 2.4 Local-First SQLite Store (`core/history.py`) & JSON Config
- **Rationale:** Conversion history, job audit metadata, and user-defined presets/preferences are stored locally in an OS-appropriate user data directory using Python's built-in `sqlite3` (WAL mode, parameterized queries) and JSON config files. There is **zero telemetry**, **zero automatic network activity**, and **zero cloud dependency**.

### 2.5 Security, Immutability & Fidelity-First Pipeline
Every conversion follows a deterministic 6-stage pipeline:
1. **Validate & Isolate (`security/`):** Reject path traversal, null bytes, zip-bombs, XXE/SVG scripts, and untrusted pickle deserialization; allocate an isolated per-job temp working directory so the original file is **never modified in place**.
2. **Inspect (`core/identifier.py` + adapter hooks):** Detect true format via magic bytes, container signatures, and structured headers; flag extension mismatches, encryption, dangerous content, missing fonts, ICC/EXIF/alpha, streams, and geometry/tabular stats.
3. **Plan (`core/graph.py`):** Resolve the highest-fidelity available direct or multi-step route aligned with the user's `ConversionObjective`.
4. **Preflight (`core/preflight.py`):** Surface unavoidable fidelity losses, missing fonts (requiring explicit user choice), or unsupported routes *before* execution, while staying silent/non-intrusive for clean lossless routes.
5. **Execute (`core/orchestrator.py` + `core/jobs.py`):** Run inside a bounded worker pool supporting pause, resume, cancel, timeout, and collision-safe output naming (`core/naming.py`).
6. **Verify (`core/verifier.py`):** Independently inspect the generated output (existence, size, magic signature, dimensions/alpha/ICC/frames/streams/entries/geometry/hashes) and produce both human-readable and JSON reports.

## 3. Consequences
- Adding a new format requires only implementing a `BaseAdapter` subclass (or adding routes to an existing adapter) and passing automated fidelity tests.
- External binaries (`ffmpeg`, `7z`, `soffice`, `pandoc`, `ebook-convert`, `gs`) are detected dynamically at runtime; their absence degrades only dependent routes while pure-Python routes continue operating offline.
