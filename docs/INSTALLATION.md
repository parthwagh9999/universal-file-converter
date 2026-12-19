# Installation Guide

**Universal File Converter** runs cleanly offline as a portable local-first Python 3.12+ / PySide6 desktop application on **Windows 11/10**, **Linux (X11 & Wayland)**, and **macOS (Apple Silicon & Intel)**.

---

## System Requirements

| Requirement | Minimum | Recommended |
| --- | --- | --- |
| **Python** | 3.12+ (for source/one-click launchers) | 3.13 |
| **Operating System** | Windows 10/11 (x64), macOS 12+, Linux x86_64/arm64 | Windows 11, macOS 14+, Ubuntu 24.04 / Fedora 40+ |
| **RAM** | 4 GB | 8 GB+ (for large video/3D/archive conversions) |
| **Disk Space** | ~900 MB for `.venv` + PySide6 + scientific wheels | 2 GB+ (plus scratch space for temp conversion jobs) |

---

## 1. One-Click Source Launchers (Recommended)

Clone or download the repository, then use the launcher for your operating system. Each launcher creates `.venv`, installs pinned dependencies from `requirements.txt` if needed, checks system diagnostics, and starts the GUI.

### Windows

- **Standard Launch (No Console)**: Double-click `run.bat`
  - Uses `.venv\Scripts\pythonw.exe` after a startup preflight check so no console window lingers.
  - Displays a readable error dialog and pauses if Python 3.12+ or dependencies are missing.
- **Debug Launch (Verbose Console)**: Double-click `run_debug.bat` (or run from PowerShell/cmd)
  - Keeps the console open, enables `PYTHONFAULTHANDLER=1` and `-X dev`, passes `--verbose --console`, and lists detected external engines.

### Linux

```bash
chmod +x run.sh
./run.sh
# Or with verbose Qt/app diagnostics:
./run.sh --debug
```

If Qt fails to initialize the X11 or Wayland platform plugin, install the OS Qt/OpenGL dependencies:

- **Debian / Ubuntu**:
  ```bash
  sudo apt-get update
  sudo apt-get install -y python3-venv libxcb-cursor0 libegl1 libgl1 libxkbcommon-x11-0
  ```
- **Fedora / RHEL**:
  ```bash
  sudo dnf install -y python3 xcb-util-cursor mesa-libEGL mesa-libGL libxkbcommon-x11
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -S --needed python xcb-util-cursor libglvnd libxkbcommon-x11
  ```

### macOS (Apple Silicon & Intel)

```bash
chmod +x run.command
./run.command
```

You can also double-click `run.command` in Finder once executable (`chmod +x run.command`).

- **Python**: Install Python 3.13 via Homebrew (`brew install python@3.13`) or [python.org](https://www.python.org/downloads/macos/).
- **Gatekeeper / Quarantine Note**: If downloaded from a browser as a ZIP archive, macOS sets `com.apple.quarantine`. Only if you trust the repository source, inspect and clear quarantine with:
  ```bash
  xattr -dr com.apple.quarantine "/path/to/All in one file converter"
  ```

---

## 2. Manual Virtual Environment Setup

```bash
python -m venv .venv

# Windows (PowerShell or cmd):
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install --upgrade pip
pip install -r requirements.txt

# Verify installation and inspect available engines/formats:
python -m app.main --info

# Launch GUI:
python -m app.main
```

---

## 3. Optional External Conversion Engines

Pure-Python engines (`Pillow`, `PyMuPDF`, `pikepdf`, `python-docx`, `python-pptx`, `openpyxl`, `pandas`, `pyarrow`, `odfpy`, `ebooklib`, `fontTools`, `trimesh`, `ezdxf`, `PyAV`, `mutagen`, `scipy`, `py7zr`) work **completely offline** without external tools.

Installing optional system tools unlocks additional codecs, legacy formats, and engines:

| Tool | Unlocks / Enhances | Windows Install | Linux Install | macOS Install |
| --- | --- | --- | --- | --- |
| **FFmpeg / FFprobe** | Full audio/video remuxing, transcoding, stream copy, subtitle muxing | `winget install Gyan.FFmpeg` | `sudo apt install ffmpeg` | `brew install ffmpeg` |
| **7-Zip (`7z` / `7zz`)** | `.7z`, `.cab`, `.iso`, `.wim`, `.rar` extraction | `winget install 7zip.7zip` | `sudo apt install p7zip-full` | `brew install sevenzip` |
| **LibreOffice (`soffice`)** | Legacy `.doc`, `.xls`, `.ppt`, `.rtf`, `.wpd`, `.odt`->`.pdf`/`.docx` | `winget install TheDocumentFoundation.LibreOffice` | `sudo apt install libreoffice` | `brew install --cask libreoffice` |
| **Ghostscript (`gs`)** | `.ps`, `.eps`, PDF/A & PDF optimization | `winget install ArtifexSoftware.Ghostscript` | `sudo apt install ghostscript` | `brew install ghostscript` |
| **Pandoc** | `.md`, `.rst`, `.tex`, `.adoc`, `.docx`, `.epub` | `winget install JohnMacFarlane.Pandoc` | `sudo apt install pandoc` | `brew install pandoc` |
| **Calibre (`ebook-convert`)** | `.mobi`, `.azw`, `.azw3`, `.chm`, `.fb2` | `winget install calibre.calibre` | `sudo apt install calibre` | `brew install --cask calibre` |
| **Inkscape** | Vector `.svg`, `.emf`, `.wmf`, `.eps` | `winget install Inkscape.Inkscape` | `sudo apt install inkscape` | `brew install --cask inkscape` |

Check [ENGINE_LICENSING.md](ENGINE_LICENSING.md) for license compatibility notes on each external tool.
