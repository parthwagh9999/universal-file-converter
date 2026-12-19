# Engine & Dependency Licensing Guide

This document explains the open-source license model of **Universal File Converter**, how its Python dependencies and optional external conversion engines interact legally, and what obligations apply when running or redistributing builds.

> **Disclaimer**: This document is provided for engineering transparency and license compliance guidance; it is not formal legal advice. Consult qualified legal counsel for commercial redistribution or custom licensing scenarios.

---

## 1. Main Project License: `AGPL-3.0-or-later`

Universal File Converter is licensed under the **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** as defined in [app/__init__.py](../app/__init__.py) and [LICENSE](../LICENSE).

### Why `AGPL-3.0-or-later`?

The application integrates components across copyleft and permissive open-source ecosystems, including **PyMuPDF (`AGPL-3.0-only`)** and **PySide6 (`LGPL-3.0-only`)**:

| Component | Role | License | Compatibility with `AGPL-3.0-or-later` |
| --- | --- | --- | --- |
| **Universal File Converter** | Application code (`app/`, `core/`, `ui/`, `adapters/`, `engines/`, `security/`) | `AGPL-3.0-or-later` | Base project license |
| **PyMuPDF (`pymupdf` / `fitz`)** | PDF/XPS/EPUB rendering, font & metadata inspection | `AGPL-3.0-only` (or Artifex Commercial License) | Directly compatible (same AGPL-3.0 copyleft terms) |
| **PySide6 / Qt 6** | Desktop GUI framework | `LGPL-3.0-only` (or GPL-2.0/3.0/Commercial) | Compatible; combined work satisfies LGPL-3.0 §4 via dynamic shared library linkage & prominent notices |
| **mutagen** | Audio container tag reading/writing | `GPL-2.0-or-later` | Compatible via GPL-3.0 / AGPL-3.0 §13 combination rules (upgrades under `-or-later` to GPL-3.0 combined with AGPL-3.0) |
| **pikepdf** (QPDF bindings) | Lossless PDF structure & metadata manipulation | `MPL-2.0` | Compatible (MPL-2.0 §3.3 permits combination into AGPL-3.0 Larger Works) |
| **cryptography** | Cryptographic primitives | `Apache-2.0 OR BSD-3-Clause` | Compatible with AGPL-3.0 |
| **pyarrow** | Parquet / Arrow / Feather tabular engines | `Apache-2.0` | Compatible with AGPL-3.0 |
| **Pillow**, **pandas**, **openpyxl**, **python-docx**, **python-pptx**, **trimesh**, **ezdxf**, **fontTools**, **PyYAML**, **reportlab**, **scipy**, **lxml**, **defusedxml** | Built-in format parsers & converters | Permissive (`MIT`, `BSD-3-Clause`, `HPND`, `PSF`, `Apache-2.0`) | Compatible with AGPL-3.0 |

---

## 2. Important Copyleft & Dual-License Notes

### PyMuPDF (`AGPL-3.0-only` unless dual-licensed)

**PyMuPDF** (and MuPDF) is dual-licensed under the **GNU Affero General Public License v3.0 (`AGPL-3.0`)** or a separate commercial license from Artifex Software, Inc.

- **Local desktop use**: Running Universal File Converter locally on your own workstation does not trigger network distribution clauses.
- **Network / hosted services**: Under **AGPL-3.0 Section 13**, if you modify and expose Universal File Converter (or a combined work using PyMuPDF) to users remotely over a computer network, you must offer all remote users access to the complete Corresponding Source under AGPL-3.0 at no charge.
- **Redistributing packaged binaries**: Any binary distribution bundling `PyMuPDF` must include full AGPL-3.0 copyright notices, license text, and corresponding source availability.
- **Alternative builds**: If you obtain a commercial Artifex PyMuPDF license or remove the PyMuPDF engine in favor of `pikepdf` (`MPL-2.0`), `pypdf` (`BSD-3-Clause`), or `pypdfium2` (`Apache-2.0`/`BSD-3-Clause`), note that Universal File Converter's own codebase remains licensed under `AGPL-3.0-or-later` unless separately licensed by all copyright holders.

### PySide6 (`LGPL-3.0-only`)

PySide6 and the bundled Qt 6 shared libraries are used under the **GNU Lesser General Public License v3.0 (`LGPL-3.0`)**. When distributing frozen/packaged builds (`PyInstaller`, Windows installers, Linux AppImage/Flatpak, macOS `.app`/DMG):

1. Include prominent copyright and LGPL-3.0 notices (`NOTICE`, `THIRD_PARTY_LICENSES.md`, and in-app Help/About).
2. Distribute Qt/PySide6 as dynamically linked shared libraries (`.dll`, `.so`, `.dylib`) inside the bundle directory rather than static single-file binaries that prevent relinking, so users remain able to inspect or replace the LGPL-3.0 Qt libraries.
3. Preserve Qt's `LICENSE` / `LGPL` files inside packaged distributions.

### GPL-3.0 + AGPL-3.0 Interoperability

Under **GNU AGPL-3.0 Section 13** (and **GNU GPL-3.0 Section 13**), `AGPL-3.0` works and `GPL-3.0` works may be combined into a single combined work; the terms of each license continue to apply to their respective covered parts, and AGPL-3.0 Section 13 applies to the combined work as a whole.

---

## 3. Optional External Engines (Subprocess-Isolated)

Universal File Converter dynamically detects optional third-party command-line tools on your system and invokes them in isolated subprocesses (`security/subprocess_safe.py`) with `shell=False` and no bundled proprietary binaries by default.

| External Engine | Typical Formats | Upstream License | Distribution & Compliance Notes |
| --- | --- | --- | --- |
| **FFmpeg / FFprobe** | Audio/Video containers, streams, subtitles | `LGPL-2.1-or-later` **OR** `GPL-2.0-or-later` / `GPL-3.0-or-later` (depending on build flags such as `--enable-gpl`, `--enable-version3`, `libx264`, `libx265`) | Inspect `ffmpeg -version` for your local build. Many prebuilt Windows/Linux distributions (e.g. Gyan.dev essentials/full) are `--enable-gpl --enable-version3`. **Never** bundle `--enable-nonfree` builds (e.g., `libfdk_aac`) in redistributable packages. |
| **7-Zip (`7z`)** | `.7z`, `.zip`, `.tar`, `.xz`, `.wim`, `.cab`, `.iso`, `.rar` (read/extract) | `LGPL-2.1-or-later` (with **unRAR license restriction** on RAR decompression code, plus BSD/public-domain modules) | 7-Zip's RAR decoder carries Igor Pavlov / Alexander Roshal unRAR restrictions (prohibiting reverse-engineering of the RAR compression algorithm). Pure LGPL `7zz` (without unRAR) or user-installed `7z` keeps packaging clean. |
| **Ghostscript (`gs` / `gswin64c`)** | PostScript (`.ps`), `.eps`, PDF rendering/PDF/A | `AGPL-3.0-only` (or Artifex Commercial License) | Compatible with `AGPL-3.0-or-later`; installed separately by the user by default. |
| **LibreOffice (`soffice`)** | Legacy `.doc`, `.xls`, `.ppt`, `.odt`, `.ods`, `.odp`, `.rtf`, `.wpd` | `MPL-2.0` (with minor third-party permissive/LGPL components) | Invoked out-of-process in headless mode (`--headless --norestore`); user-installed separately. |
| **Calibre (`ebook-convert`)** | `.mobi`, `.azw`, `.azw3`, `.fb2`, `.chm`, `.epub` | `GPL-3.0-or-later` | Invoked out-of-process; user-installed separately. |
| **Pandoc** | `.md`, `.rst`, `.tex`, `.docx`, `.odt`, `.epub`, `.html`, `.adoc` | `GPL-2.0-or-later` | Invoked out-of-process; user-installed separately. |
| **Inkscape** | `.svg`, `.emf`, `.wmf`, `.pdf`, `.eps` | `GPL-2.0-or-later` | Invoked out-of-process; user-installed separately. |
| **ImageMagick (`magick`)** | Additional raster/RAW formats | `Apache-2.0` (ImageMagick License) | Invoked out-of-process; user-installed separately. |

---

## 4. Packaging & Code Signing Honesty Policy

- **No silent bundling of external binaries**: Default PyInstaller and OS packages bundle the Python runtime and PySide6 libraries only; optional system tools (`ffmpeg`, `7z`, `soffice`, `gs`, `ebook-convert`, `pandoc`, `inkscape`) are detected from the user's system `PATH` or configured locations.
- **Code Signing & Notarization**: Release builds produced by the open-source CI workflow are **unsigned and un-notarized** unless a maintainer explicitly configures code-signing certificates and Apple notarization credentials. See [RELEASE_GUIDE.md](RELEASE_GUIDE.md) and `packaging/` documentation for accurate Windows SmartScreen and macOS Gatekeeper notes.
