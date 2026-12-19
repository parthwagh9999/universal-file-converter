# User Guide

Welcome to **Universal File Converter**—an offline, local-first, fidelity-preserving desktop suite for inspecting and converting files across documents, spreadsheets, presentations, ebooks, images, vectors, audio, video, subtitles, archives, structured data, databases, fonts, 3D meshes, CAD, and GIS.

---

## Core Principles

1. **Zero Telemetry, 100% Local**: Files never leave your computer. There are no cloud uploads, accounts, or file-size paywalls.
2. **Original File Immutability**: Every job executes inside an isolated temporary working directory (`security/temp_isolation.py`). Your original input files are **never modified or overwritten**.
3. **Honest Fidelity Classification**: Every conversion route displays a fidelity badge before you run:
   - **Lossless**: Bit-exact or mathematically equivalent preservation (e.g., container remux `-c copy`, lossless PNG/FLAC/WAV, structured JSON↔YAML↔TOML).
   - **High-Fidelity**: Preserves layout, structure, fonts, or stream quality across formats with minimal variance.
   - **Lossy**: Introduces irreversible compression, quantization, or rasterization (triggers a preflight confirmation prompt).
   - **Partial**: Some source features (e.g., interactive forms, VBA macros, proprietary CAD history) cannot map to the target format.
   - **Unsupported**: No verified route exists or an optional external engine is missing.

---

## Screen-by-Screen Walkthrough

### 1. Dashboard (`Ctrl+1`)
- **Global Search (`Ctrl+K` / `Ctrl+F`) & Category Filter Pills**: Instantly filter all 284+ converters and routes across 15 categories (`Documents & PDF`, `Spreadsheets`, `Presentations`, `Ebooks`, `Images & RAW`, `Vectors`, `Audio`, `Video`, `Subtitles`, `Archives`, `Data & DB`, `Fonts`, `3D & CAD`, `GIS`).
- **1-2-3 Guided Stepper & Hero Drop Zone**: Drop files or folders directly, or click any **Popular 1-Click Route Box** or **Converter Card** to launch a guided conversion flow.
- **Select Files (`Ctrl+O`) / Select Folder (`Ctrl+Shift+O`)**: Browse files or recursively scan a directory.
- **Persistent Navigation (`← Back` / `Alt+Left` & `↺ Reset`)**: Step back through screen history or reset loaded files, selections, and search filters cleanly at any time.

### 2. File Inspection Panel (`Ctrl+2`)
Before converting, inspect deep file diagnostics:
- **True Format Detection**: Compares declared file extension against magic bytes and container structure. Displays a prominent warning banner if an extension mismatch is detected (e.g., a JPEG renamed `.png`).
- **Metadata & Structural Stats**: Page count, pixel dimensions, DPI, color mode, bit depth, alpha transparency, ICC profile, EXIF/XMP, animation frames, layer count, audio sample rate/channels, video/subtitle streams, chapters, archive entry count, 3D geometry bounds, or tabular row/column counts.
- **Font Audit**: Lists embedded vs. installed vs. missing fonts in PDF/DOCX/PPTX/ODT/font files.
- **Security & Dangerous Content Flags**: Warns on password encryption, VBA macros, PDF JavaScript/launch actions, SVG `<script>`/XXE entities, or `pickle` opcodes (inspected statically without execution).

### 3. Convert & Adaptive Options (`Ctrl+3`)
- **Target Format & Recommendations**: Shows recommended target formats tailored to your objective alongside fidelity badges and expected preserves/drops.
- **Custom Save Location & Timestamps**: Choose any output directory via **Output Folder**, **Browse Folder...**, quick-location chips (`Same as Source`, `Desktop`, `Documents`, `Downloads`), or **Save As...** for single files. By default, newly converted files receive the **current date/time** (optional checkbox preserves the original file's timestamps when desired).
- **Adaptive Options**: Shows only controls relevant to your source/target pair (image quality/DPI/resize/ICC/EXIF/alpha, PDF page ranges/PDF/A/font handling, audio/video stream copy vs. codec/sample rate/CRF, archive compression/store-only/hash verification, data pretty-print/encoding/delimiter, 3D scale/normals).
- **Preflight Warning & Font Missing Dialog**:
  - Clean lossless routes execute directly without unnecessary popups.
  - Lossy, partial, or dangerous routes display a clear Preflight summary before proceeding.
  - Missing document fonts pause for your explicit choice: **Cancel**, **Locate Font**, **Explicit Substitute**, **Visual Preserve**, or **Export Original**.

### 4. Queue & Batch Panel (`Ctrl+4`)
- Monitor pending, running, paused, completed, failed, and cancelled jobs.
- **Controls**: Pause, Resume, Cancel, and Retry individual or batch jobs.
- **Output Naming Templates**: Preview resolved filenames using tokens like `{stem}`, `{ext}`, `{target_ext}`, `{date}`, and configure collision policies (`Rename`, `Overwrite`, `Skip`, `Fail`).

### 5. Results & Reports Panel (`Ctrl+5`)
For every completed conversion:
- **Open Original Location** / **Save/Copy Original (untouched)**
- **Open Converted File** / **Save/Copy Converted File**
- **View Human-Readable Report** (includes source/output SHA-256 hashes, route steps, duration, and independent post-conversion verification checks)
- **Export JSON Report** & **View Warnings**

### 6. Format Explorer (`Ctrl+6`)
- Browse all registered canonical formats by category (`Document`, `Spreadsheet`, `Presentation`, `Ebook`, `Image`, `Vector`, `Audio`, `Video`, `Subtitle`, `Archive`, `Data`, `Database`, `Font`, `CAD/3D`, `GIS`).
- Search by extension, format name, MIME type, or capability (e.g. `alpha`, `icc`, `streams`, `subtitles`).
- View live engine availability and verified route coverage statistics.
- See [SUPPORTED_FORMATS.md](SUPPORTED_FORMATS.md) and [COMPATIBILITY_MATRIX.md](COMPATIBILITY_MATRIX.md) for the generated reference tables.

### 7. History (`Ctrl+7`), Settings (`Ctrl+8`), and Help (`Ctrl+9` / `F1`)
- **History**: Searchable local SQLite log (`history.db`) with configurable retention and one-click clear-all.
- **Settings**:
  - **6 Built-in Themes** (`Ctrl+T` cycles themes): `White`, `Dark`, `Night`, `Day`, `Vibrant`, `Aesthetic`.
  - **Performance Profile**: `Low`, `Balanced`, or `Max` parallel worker limits.
  - **Watch Folders**: Disabled by default; explicitly opt-in to monitor a folder with a chosen preset and target directory.
  - **Diagnostic Bundle Export**: Export sanitized environment/engine/log diagnostics without user file contents.

---

## Keyboard Shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+K` / `Ctrl+F` | Focus Global Converter Search |
| `Alt+Left` | Go Back (`← Back`) |
| `Ctrl+O` | Open files |
| `Ctrl+Shift+O` | Open folder |
| `Ctrl+1` … `Ctrl+9` | Switch navigation screen |
| `Ctrl+Enter` | Start conversion |
| `Ctrl+T` | Cycle built-in themes |
| `Ctrl+,` | Open Settings |
| `F1` | Open Help & About |
