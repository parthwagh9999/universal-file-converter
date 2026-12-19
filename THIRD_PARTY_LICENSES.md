# Third-Party Licenses

Universal File Converter (`AGPL-3.0-or-later`) uses the open-source Python packages listed below (verified against the pinned `.venv` environment) and optionally integrates with external CLI tools if installed on the user's system.

For legal compatibility analysis (including `PyMuPDF` AGPL-3.0, `PySide6` LGPL-3.0, `mutagen` GPL-2.0+, `pikepdf` MPL-2.0, and optional external engines), see [docs/ENGINE_LICENSING.md](docs/ENGINE_LICENSING.md) and [NOTICE](NOTICE).

## Copyleft & Dual-Licensed Core Dependencies (Highlights)

| Package | Version | License | Compliance Note |
| --- | --- | --- | --- |
| `pymupdf` / `pymupdf4llm` / `pymupdf_layout` | 2.3 | `AGPL-3.0-only` (or Artifex Commercial) | Triggers AGPL-3.0 §13 obligations for network deployments; compatible with `AGPL-3.0-or-later` |
| `EbookLib` | 0.21 | `AGPL-3.0-or-later` | Compatible directly with `AGPL-3.0-or-later` |
| `PySide6` / `shiboken6` | 6.12.1 | `LGPL-3.0-only` (or GPL-2.0/3.0) | Distribute dynamically linked Qt shared libs + notices for LGPL-3.0 relinking |
| `pillow-jxl-plugin` | 1.3.8 | `GPL-3.0-or-later` | Compatible via AGPL-3.0 §13 combination clause |
| `mutagen` | 1.48.1 | `GPL-2.0-or-later` | Upgrades under `-or-later` to GPL-3.0 combined with AGPL-3.0 |
| `svglib` | 2.6.0 | `LGPL-3.0-or-later` | Dynamic LGPL library |
| `py7zr` / `inflate64` / `pybcj` / `pyppmd` / `multivolumefile` | pinned | `LGPL-2.1-or-later` | Dynamic LGPL libraries |
| `pikepdf` | 10.18.5 | `MPL-2.0` | Compatible with Larger Works under AGPL-3.0 |
| `pyinstaller` (dev/build tool only) | 6.22.3 | `GPL-2.0-or-later` + Bootloader Exception | Build-time packager only |

## Complete Python Dependency Inventory (124 Packages)

| Package | Version | SPDX / License | Details |
| --- | --- | --- | --- |
| `altgraph` | `0.17.5` | `MIT` | MIT |
| `attrs` | `26.1.0` | `MIT` | MIT |
| `av` | `19.1.0` | `BSD-3-Clause` | BSD-3-Clause |
| `backports.zstd` | `1.9.0` | `PSF-2.0` | PSF-2.0 |
| `beautifulsoup4` | `4.15.0` | `MIT` | MIT License |
| `brotli` | `1.2.1` | `MIT` | MIT |
| `certifi` | `2026.11.20` | `MPL-2.0` | MPL-2.0 |
| `cffi` | `2.1.1` | `MIT-0` | MIT-0 |
| `cftime` | `1.6.7` | `MIT` | MIT |
| `chardet` | `7.7.0` | `0BSD` | 0BSD |
| `charset-normalizer` | `3.5.3` | `MIT` | MIT |
| `click` | `8.5.1` | `BSD-3-Clause` | BSD-3-Clause |
| `click-plugins` | `1.1.1.2` | `BSD-3-Clause` | BSD-3-Clause |
| `cligj` | `0.7.2` | `BSD-3-Clause` | BSD-3-Clause |
| `colorama` | `0.4.6` | `BSD-3-Clause` | BSD License |
| `cryptography` | `51.0.1` | `Apache-2.0` | Apache-2.0 OR BSD-3-Clause |
| `cssselect2` | `0.10.1` | `BSD-3-Clause` | BSD License |
| `darkdetect` | `0.8.0` | `BSD-3-Clause` | BSD-3-Clause |
| `defusedxml` | `0.7.1` | `PSF-2.0` | Python Software Foundation License 2.0 |
| `EbookLib` | `0.21` | `AGPL-3.0-or-later` | GNU Affero General Public License v3.0 or later |
| `et_xmlfile` | `2.0.0` | `MIT` | MIT |
| `ezdxf` | `1.4.5` | `MIT` | MIT License |
| `fastavro` | `1.14.0` | `MIT` | MIT |
| `fastjsonschema` | `2.22.3` | `BSD-3-Clause` | BSD-3-Clause |
| `fiona` | `1.10.1` | `BSD-3-Clause` | BSD-3-Clause |
| `flatbuffers` | `26.12.11` | `Apache-2.0` | Apache 2.0 |
| `fonttools` | `4.69.1` | `MIT` | MIT |
| `geopandas` | `1.2.1` | `BSD-3-Clause` | BSD-3-Clause |
| `h5py` | `3.16.0` | `BSD-3-Clause` | BSD-3-Clause |
| `icalendar` | `7.3.3` | `BSD-2-Clause` | BSD-2-Clause |
| `ImageIO` | `2.38.2` | `BSD-2-Clause` | BSD-2-Clause |
| `inflate64` | `1.0.4` | `LGPL-2.1-or-later` | GNU Lesser General Public License v2.1 or later |
| `iniconfig` | `2.3.1` | `MIT` | MIT |
| `jsonschema` | `4.26.0` | `MIT` | MIT |
| `jsonschema-specifications` | `2025.9.1` | `MIT` | MIT |
| `jupyter_core` | `5.9.1` | `BSD-3-Clause` | BSD-3-Clause |
| `lxml` | `6.2.1` | `BSD-3-Clause` | BSD-3-Clause |
| `Markdown` | `3.11.4` | `BSD-3-Clause` | BSD-3-Clause |
| `multivolumefile` | `0.2.3` | `LGPL-2.1-or-later` | GNU Lesser General Public License v2.1 or later |
| `mutagen` | `1.48.1` | `GPL-2.0-or-later` | GNU General Public License v2.0 or later |
| `narwhals` | `2.31.0` | `MIT` | MIT |
| `nbformat` | `5.11.1` | `BSD-3-Clause` | BSD-3-Clause |
| `netCDF4` | `1.7.5.1.post1` | `MIT` | MIT |
| `networkx` | `3.7` | `BSD-3-Clause` | BSD-3-Clause |
| `numpy` | `2.5.5` | `BSD-3-Clause` | BSD-3-Clause |
| `odfpy` | `1.4.1` | `Apache-2.0` | Apache-2.0 / GPL-2.0-or-later / LGPL-2.1-or-later |
| `onnxruntime` | `1.32.0` | `MIT` | MIT License |
| `openpyxl` | `3.1.5` | `MIT` | MIT |
| `packaging` | `26.4` | `Apache-2.0 OR BSD-2-Clause` | Apache-2.0 OR BSD-2-Clause |
| `pandas` | `3.1.2` | `BSD-3-Clause` | BSD-3-Clause |
| `pefile` | `2024.8.26` | `MIT` | MIT |
| `piexif` | `1.1.3` | `MIT` | MIT |
| `pikepdf` | `10.18.5` | `MPL-2.0` | MPL-2.0 |
| `pillow` | `13.0.0` | `HPND` | MIT-CMU / Historical Permission Notice and Disclaimer |
| `pillow-avif-plugin` | `1.6.0` | `MIT` | MIT License |
| `pillow-jxl-plugin` | `1.3.8` | `GPL-3.0-or-later` | GNU General Public License v3.0 or later |
| `pillow_heif` | `1.9.0` | `BSD-3-Clause` | BSD-3-Clause |
| `pip` | `26.2.1` | `MIT` | MIT |
| `platformdirs` | `4.16.0` | `MIT` | MIT |
| `pluggy` | `1.7.0` | `MIT` | MIT |
| `protobuf` | `7.37.0` | `BSD-3-Clause` | BSD-3-Clause |
| `psd-tools` | `1.28.0` | `MIT` | MIT |
| `psutil` | `7.2.2` | `BSD-3-Clause` | BSD-3-Clause |
| `py7zr` | `1.1.4` | `LGPL-2.1-or-later` | GNU Lesser General Public License v2.1 or later |
| `pyarrow` | `26.0.1` | `Apache-2.0` | Apache-2.0 |
| `pybcj` | `1.0.8` | `LGPL-2.1-or-later` | GNU Lesser General Public License v2.1 or later |
| `pycparser` | `3.12` | `BSD-3-Clause` | BSD-3-Clause |
| `pycryptodomex` | `3.24.2` | `BSD-2-Clause` | BSD-2-Clause and Public Domain |
| `Pygments` | `2.21.0` | `BSD-2-Clause` | BSD-2-Clause |
| `pyinstaller` | `6.22.3` | `GPL-2.0-or-later` | GPL-2.0-or-later with PyInstaller bootloader exception |
| `pyinstaller-hooks-contrib` | `2026.11` | `Apache-2.0` | Apache-2.0 OR GPL-2.0-or-later |
| `pymupdf` | `2.3` | `AGPL-3.0-only` | GNU Affero General Public License v3.0 (or Artifex Commercial License) |
| `pymupdf4llm` | `2.3` | `AGPL-3.0-only` | GNU Affero General Public License v3.0 (or Artifex Commercial License) |
| `pymupdf_layout` | `2.3` | `AGPL-3.0-only` | GNU Affero General Public License v3.0 (or Artifex Commercial License) |
| `pyogrio` | `0.13.0` | `MIT` | MIT License |
| `pyparsing` | `3.3.4` | `MIT` | MIT |
| `pyppmd` | `1.3.3` | `LGPL-2.1-or-later` | GNU Lesser General Public License v2.1 or later |
| `pyproj` | `3.8.0` | `MIT` | MIT |
| `pyreadstat` | `1.3.8` | `Apache-2.0` | Apache-2.0 |
| `pyshp` | `3.2.0` | `MIT` | MIT License |
| `PySide6` | `6.12.1` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_Addons` | `6.12.1` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_Essentials` | `6.12.1` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_Pdf` | `6.12.1.140` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `PySide6_WebEngine` | `6.12.1.140` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `pytest` | `9.2.0` | `MIT` | MIT |
| `python-dateutil` | `4.0.0` | `Apache-2.0` | Dual License: Apache-2.0 OR BSD-3-Clause |
| `python-docx` | `1.2.0` | `MIT` | MIT License |
| `python-magic-bin` | `0.4.14` | `MIT` | MIT License (bundles libmagic BSD-2-Clause DLL on Windows) |
| `python-pptx` | `1.0.2` | `MIT` | MIT License |
| `pytz` | `2026.6` | `MIT` | MIT |
| `pywin32` | `312` | `PSF-2.0` | Python Software Foundation License |
| `pywin32-ctypes` | `0.2.3` | `BSD-3-Clause` | BSD-3-Clause |
| `PyYAML` | `6.0.5` | `MIT` | MIT |
| `pyzipper` | `0.4.0` | `MIT` | MIT |
| `rarfile` | `4.5` | `ISC` | ISC |
| `rawpy` | `0.28.0` | `MIT` | MIT |
| `referencing` | `0.37.0` | `MIT` | MIT |
| `reportlab` | `5.1.3` | `BSD-3-Clause` | BSD-3-Clause |
| `rpds-py` | `2026.9.1` | `MIT` | MIT |
| `scipy` | `1.18.1` | `BSD-3-Clause` | BSD-3-Clause |
| `setuptools` | `84.2.1` | `MIT` | MIT |
| `shapely` | `2.2.0` | `BSD-3-Clause` | BSD-3-Clause |
| `shiboken6` | `6.12.1` | `LGPL-3.0-only` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| `six` | `1.17.0` | `MIT` | MIT |
| `soupsieve` | `4.1.5` | `MIT` | MIT |
| `striprtf` | `0.0.35` | `BSD-3-Clause` | BSD-3-Clause |
| `svglib` | `2.6.0` | `LGPL-3.0-or-later` | GNU Lesser General Public License v3.0 or later |
| `tabulate` | `0.10.0` | `MIT` | MIT |
| `texttable` | `1.7.5` | `MIT` | MIT |
| `tinycss2` | `1.5.1` | `BSD-3-Clause` | BSD License |
| `toml` | `0.10.2` | `MIT` | MIT |
| `tomli_w` | `1.2.0` | `MIT` | MIT License |
| `traitlets` | `5.16.1` | `BSD-3-Clause` | BSD-3-Clause |
| `trimesh` | `5.2.5` | `MIT` | MIT License |
| `typing_extensions` | `4.16.0` | `PSF-2.0` | PSF-2.0 |
| `tzdata` | `2026.6` | `Apache-2.0` | Apache-2.0 |
| `vobject` | `0.9.12` | `Apache-2.0` | Apache-2.0 |
| `webencodings` | `0.6.1` | `BSD-3-Clause` | BSD License |
| `xlrd` | `2.0.2` | `BSD-3-Clause` | BSD-3-Clause |
| `xlsxwriter` | `3.3.6` | `BSD-2-Clause` | BSD-2-Clause |
| `xlwings` | `0.37.17` | `BSD-3-Clause` | BSD-3-Clause |
| `xlwt` | `1.3.0` | `BSD-3-Clause` | BSD-3-Clause |
| `zopfli` | `0.4.3` | `Apache-2.0` | Apache-2.0 |

## Optional External CLI Engines (Not Bundled)

These tools are detected dynamically at runtime if installed separately by the user:

| Tool | Upstream License | Notes |
| --- | --- | --- |
| **FFmpeg / FFprobe** | `LGPL-2.1-or-later` or `GPL-2.0+/GPL-3.0+` | License depends on build flags (`--enable-gpl`, `--enable-version3`). Never bundle `--enable-nonfree` builds. |
| **7-Zip (`7z`)** | `LGPL-2.1-or-later` + **unRAR restriction** | RAR extraction code in `7z` carries Igor Pavlov / Alexander Roshal unRAR restrictions; `7zz` avoids unRAR. |
| **Ghostscript (`gs`)** | `AGPL-3.0-only` (or Artifex Commercial) | Compatible with `AGPL-3.0-or-later`. |
| **LibreOffice (`soffice`)** | `MPL-2.0` | Invoked headless out-of-process. |
| **Calibre (`ebook-convert`)** | `GPL-3.0-or-later` | Invoked out-of-process. |
| **Pandoc** | `GPL-2.0-or-later` | Invoked out-of-process. |
| **Inkscape** | `GPL-2.0-or-later` | Invoked out-of-process. |
| **ImageMagick (`magick`)** | `Apache-2.0` | Invoked out-of-process. |
