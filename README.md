# Universal File Converter

An open-source, **100% local-first**, fidelity-preserving cross-platform desktop file inspection and conversion suite built with **Python 3.13** and **PySide6 (Qt 6)**.

Licensed under **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** — see [LICENSE](LICENSE), [NOTICE](NOTICE), and [docs/ENGINE_LICENSING.md](docs/ENGINE_LICENSING.md).

---

## Key Guarantees

- **Zero Telemetry & Zero Cloud Uploads**: Every conversion runs locally on your machine with zero automatic outbound network requests.
- **Original File Immutability**: Source files are treated as strictly read-only. Jobs run inside isolated temporary working directories (`security/temp_isolation.py`) and never overwrite originals.
- **Honest Fidelity Classification**: Every direct or multi-step route is classified as `Lossless`, `High-Fidelity`, `Lossy`, `Partial`, or `Unsupported`. Clean lossless routes run immediately; lossy/partial routes warn clearly in preflight.
- **Deep Inspection & Security Hardening**: Magic-byte format identification with extension-mismatch detection, missing-font audit (never silently substituted), zip-slip/zip-bomb protection, `shell=False` subprocess execution, and static inspection of macros, PDF JavaScript, SVG/XXE, and `pickle` opcodes (never calling `pickle.load()`).
- **6 Built-in UI Themes**: `White`, `Dark`, `Night`, `Day`, `Vibrant`, and `Aesthetic`.

---

## Screenshots Showcase

### Home Hub & Global Search

| Dark Theme — Above-the-Fold Hub & 284 Converter Boxes | White Theme — Live Global Search (`Ctrl+K`) |
| :---: | :---: |
| ![Home Hub (Dark)](docs/screenshots/01_home_hub_dark.png) | ![Home Search (White)](docs/screenshots/02_home_search_white.png) |

### Deep File Inspection (Live Thumbnails, Fonts & Security)

| Aesthetic Theme — PDF Thumbnail, Font Audit & Security Shield | Vibrant Theme — RGBA PNG Thumbnail, ICC/EXIF & Metadata |
| :---: | :---: |
| ![File Inspector PDF (Aesthetic)](docs/screenshots/03_inspector_pdf_aesthetic.png) | ![File Inspector Image (Vibrant)](docs/screenshots/04_inspector_image_vibrant.png) |

### Guided Conversion, Adaptive Options & Batch Queue

| Night Theme — Guided `PDF → DOCX` Flow & Quick Locations | Dark Theme — Active Convert & Adaptive Image Options |
| :---: | :---: |
| ![Guided Convert (Night)](docs/screenshots/05_guided_convert_night.png) | ![Convert Options (Dark)](docs/screenshots/06_convert_options_dark.png) |

| White Theme — Live Batch Queue & Progress Monitor | Day Theme — Verification Results & Report Exports |
| :---: | :---: |
| ![Batch Queue (White)](docs/screenshots/07_batch_queue_white.png) | ![Results Report (Day)](docs/screenshots/08_results_report_day.png) |

### Format Explorer, History, Settings & Built-in Help

| Aesthetic Theme — 284-Format Explorer & Fidelity Badges | Vibrant Theme — Local SQLite Conversion History |
| :---: | :---: |
| ![Format Explorer (Aesthetic)](docs/screenshots/09_format_explorer_aesthetic.png) | ![History (Vibrant)](docs/screenshots/10_history_settings_vibrant.png) |

| Night Theme — Themes, Performance Profiles & Watch Folders | Dark Theme — Built-in Help, Shortcuts & Licensing |
| :---: | :---: |
| ![Settings (Night)](docs/screenshots/11_settings_themes_night.png) | ![Help & Shortcuts (Dark)](docs/screenshots/12_help_shortcuts_dark.png) |

---

## Quickstart (One-Click Launchers)

Requires **Python 3.12+** (3.13 recommended). Each launcher automatically creates `.venv`, installs pinned dependencies from `requirements.txt` if needed, checks system diagnostics, and starts the GUI:

| Platform | Standard Launch | Debug / Verbose Console |
| --- | --- | --- |
| **Windows 10/11** | Double-click [`run.bat`](run.bat) (launches cleanly via `pythonw.exe`) | Double-click [`run_debug.bat`](run_debug.bat) |
| **Linux (X11/Wayland)** | `chmod +x run.sh && ./run.sh` | `./run.sh --debug` |
| **macOS (Apple Silicon / Intel)** | `chmod +x run.command && ./run.command` (or double-click in Finder) | `./run.command --debug` |

Manual CLI / headless inspection:
```bash
# Print detected engines and format coverage without opening GUI:
.venv/Scripts/python.exe -m app.main --info   # Windows
.venv/bin/python -m app.main --info           # Linux / macOS
```

---

## Supported Formats & Compatibility

Format counts strictly track **unique canonical extensions** with real, implemented conversion routes—aliases (`.jpeg` → `.jpg`, `.tif` → `.tiff`, `.htm` → `.html`) are never double-counted.

- **[Supported Formats & Engine Status](docs/SUPPORTED_FORMATS.md)**
- **[Conversion Compatibility Matrix](docs/COMPATIBILITY_MATRIX.md)**

Domains covered across pure-Python engines and optional external CLI tools:
- **Documents & Office**: PDF, XPS, OXPS, DOCX, ODT, RTF, TXT, Markdown, HTML, XHTML, XML, LaTeX, RST, AsciiDoc, plus legacy DOC/WPD/WPS (with LibreOffice) and PS/EPS (with Ghostscript).
- **Spreadsheets & Presentations**: XLSX, XLSM, XLS, ODS, CSV, TSV, PPTX, ODP (plus legacy formats with LibreOffice).
- **Ebooks & Comics**: EPUB, FB2, CBZ, CBT (plus MOBI/AZW/AZW3/CHM with Calibre).
- **Images, RAW & Vector**: PNG, APNG, JPG, GIF, WEBP, AVIF, HEIC/HEIF, JXL, TIFF, BMP, TGA, PSD, EXR, HDR, ICO/ICNS, camera RAWs (`rawpy`), SVG, SVGZ, DXF.
- **Audio, Video & Subtitles**: WAV, FLAC, MP3, M4A/AAC, ALAC, OGG, OPUS, AIFF, MP4, MKV, MOV, AVI, WEBM, TS, SRT, ASS/SSA, VTT, LRC, TTML (`ffmpeg`/`ffprobe` + `PyAV` + `mutagen`).
- **Archives, Data, Databases, Fonts, 3D & GIS**: ZIP, 7Z, TAR, GZ/TGZ, BZ2, XZ, ZST, RAR (extract only via `7z`), JSON, JSONL, YAML, TOML, INI, Parquet, Arrow/Feather, Avro, HDF5, NetCDF, MAT, IPYNB, SQLite/SQL, VCF, ICS, EML/MBOX, TTF, OTF, WOFF, WOFF2, STL, OBJ, 3MF, GLB/GLTF, PLY, DXF, GeoJSON, KML, GPX, WKT/WKB, Shapefile/GeoPackage.

---

## Project Structure

```text
├── app/                   # Application entrypoint, OS paths, privacy-sanitizing logging
├── core/                  # Registry, fidelity graph, identifier, preflight, orchestrator, jobs, SQLite history
├── security/              # Path validation, safe subprocesses, archive guards, temp isolation, dangerous file checks
├── engines/               # Pure conversion engines per domain
├── adapters/              # Modular BaseAdapter plugins auto-discovered by AdapterRegistry
├── ui/                    # PySide6 desktop GUI (6 themes, zero conversion logic)
├── packaging/             # PyInstaller specs, Windows Inno/NSIS, Linux AppImage/Flatpak, macOS Info.plist/DMG
├── docs/                  # Architecture ADR, user/dev/install/troubleshooting/licensing/coverage docs
├── tools/                 # Coverage report generator
├── tests/                 # Automated security, identifier, coverage, conversion, fidelity, batch, and UI tests
├── run.bat / run_debug.bat / run.sh / run.command
├── LICENSE / NOTICE / THIRD_PARTY_LICENSES.md / SBOM.json
└── SECURITY.md / CONTRIBUTING.md / CODE_OF_CONDUCT.md / CHANGELOG.md
```

---

## Documentation Index

- [Installation Guide](docs/INSTALLATION.md) — One-click launchers, manual `.venv` setup, Qt Linux libs, optional engines
- [User Guide](docs/USER_GUIDE.md) — Walkthrough of all 9 screens, themes, preflight, font decisions, batch & reports
- [Developer Guide](docs/DEVELOPER_GUIDE.md) — Architecture overview & step-by-step custom `BaseAdapter` plugin tutorial
- [Engine & Dependency Licensing](docs/ENGINE_LICENSING.md) — `AGPL-3.0-or-later`, `PyMuPDF` AGPL-3.0, `PySide6` LGPL-3.0, optional tools
- [Troubleshooting Guide](docs/TROUBLESHOOTING.md) — Common Windows/Linux/macOS issues & diagnostics
- [Release & Packaging Guide](docs/RELEASE_GUIDE.md) — Building PyInstaller bundles, installers, and CI releases
- [Architecture Decision Record (ADR-001)](docs/ADR-001-architecture.md)

---

## Known Limitations & Disclosures

1. **Optional External Tools**: Legacy Office binaries (`.doc`, `.xls`, `.ppt`), `.mobi`/`.azw3`/`.chm`, and PostScript (`.ps`/`.eps`) require user-installed external tools (`LibreOffice`, `Calibre`, `Ghostscript`) to unlock full routes; pure-Python routes always work offline without them.
2. **Proprietary RAR Creation**: Extracting `.rar` files is supported via `7z` (subject to 7-Zip's unRAR license restriction); creating `.rar` archives is intentionally unsupported.
3. **Pickle Security Policy**: `.pkl`/`.pickle` files are supported only for read-only static opcode/metadata inspection via `pickletools`. Deserializing untrusted pickle files with `pickle.load()` is never performed.
4. **Unsigned Open-Source Releases**: Prebuilt bundles produced from `packaging/` and CI workflows are **unsigned and un-notarized** by default; Windows SmartScreen and macOS Gatekeeper may require explicit user confirmation.

---

## Building From Source & Running Tests

```bash
# Run full test suite (offscreen Qt)
QT_QPA_PLATFORM=offscreen pytest -v

# Build PyInstaller bundle (examples)
pyinstaller --noconfirm packaging/windows.spec   # Windows
pyinstaller --noconfirm packaging/linux.spec     # Linux
pyinstaller --noconfirm packaging/macos.spec     # macOS
```
