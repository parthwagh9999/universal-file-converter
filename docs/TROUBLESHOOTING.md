# Troubleshooting Guide

Common setup, runtime, Qt display, and external-engine issues across Windows, Linux, and macOS.

---

## 1. Launcher & Startup Issues

### Windows: `run.bat` reports "Python 3.12 or newer was not found"
- Install Python 3.12 or 3.13 from [python.org](https://www.python.org/downloads/windows/).
- Ensure **Add Python to PATH** or the Windows `py` launcher is enabled.
- Verify in Command Prompt: `py -3.13 --version` or `python --version`.

### Windows: `run.bat` closes or fails immediately
- Run `run_debug.bat` instead—it keeps the console open, enables `-X dev` and `PYTHONFAULTHANDLER=1`, passes `--verbose --console`, and prints exact tracebacks and engine paths.
- Check the rotating log file at:
  `%LOCALAPPDATA%\Universal File Converter\logs\converter.log`

### Windows: `convert.exe` is detected in `C:\Windows\System32`
- Windows ships a built-in filesystem utility at `C:\Windows\System32\convert.exe` (FAT-to-NTFS converter). It is **not** ImageMagick.
- Universal File Converter's `EngineManager` specifically probes `magick.exe` (ImageMagick 7+) and never invokes Windows `convert.exe`.

### Linux: Qt fails to start (`qt.qpa.plugin: Could not load the Qt platform plugin "xcb"` or Wayland errors)
Install the required system XCB/OpenGL libraries:
```bash
# Debian / Ubuntu:
sudo apt-get install -y libxcb-cursor0 libegl1 libgl1 libxkbcommon-x11-0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0

# Fedora / RHEL:
sudo dnf install -y xcb-util-cursor mesa-libEGL mesa-libGL libxkbcommon-x11

# Arch Linux:
sudo pacman -S --needed xcb-util-cursor libglvnd libxkbcommon-x11
```
To run headlessly in CI or SSH sessions without a display server:
```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m app.main --info
```
For verbose plugin loading diagnostics, run `./run.sh --debug`.

### macOS: Gatekeeper / "cannot be opened because the developer cannot be verified"
Release binaries and downloaded archives are **unsigned and un-notarized** unless built with an Apple Developer ID certificate.
- Right-click `run.command` or `Universal File Converter.app` and select **Open**, or inspect **System Settings → Privacy & Security**.
- If you cloned or verified the archive yourself, you may clear the quarantine attribute:
  ```bash
  xattr -dr com.apple.quarantine "/path/to/All in one file converter"
  ```

---

## 2. Conversion & Engine Issues

### Route shows "Unsupported" or "Engine Missing"
- Open **Format Explorer** (`Ctrl+6`) or run `python -m app.main --info` to see which optional external engines (`ffmpeg`, `7z`, `soffice`, `gs`, `pandoc`, `ebook-convert`, `inkscape`, `magick`) are missing.
- Pure-Python routes remain active offline, while legacy proprietary formats (`.doc`, `.ppt`, `.xls`, `.wpd`, `.mobi`, `.azw3`, `.ps`, `.eps`) require the corresponding optional CLI engine installed on your `PATH` (see [INSTALLATION.md](INSTALLATION.md)).

### Extension Mismatch Warning Banner
- If you drop a JPEG file saved with a `.png` extension, `FileIdentifier` inspects magic bytes and flags `extension_mismatch=True`.
- This is intentional protection against mislabeled or spoofed files. Rename the file or proceed knowing the true detected source format will be used.

### Missing Document Font Dialog
- When converting PDF/DOCX/PPTX/ODT documents that reference fonts not installed on your system, Universal File Converter **never silently substitutes fonts**.
- Choose one of:
  - **Locate Font**: Point to a local `.ttf`/`.otf` file.
  - **Explicit Substitute**: Choose a specific fallback font explicitly.
  - **Visual Preserve**: Render/preserve visual layout cleanly where supported.
  - **Export Original / Cancel**: Abort without altering the source file.

### RAR Write Operations Unsupported
- Reading/extracting `.rar` archives is supported when `7z` (or `unrar`) is installed, subject to 7-Zip's unRAR license restriction. Creating `.rar` archives is proprietary to RARLab and is intentionally not supported; choose `.7z`, `.zip`, or `.tar.zst` instead.

### Dangerous Content Warning (Macros, PDF JavaScript, SVG `<script>`, Pickle)
- Files containing VBA macros, PDF `/JavaScript`/`/Launch` actions, SVG `<script>`/XXE entities, or Python `pickle` payloads are flagged statically without executing them.
- `pickle` files are inspected read-only via `pickletools` (`pickle.load()` is **never** called).

---

## 3. Resetting Local State

User config and history live in OS-standard local directories (never inside your project folders):
- **Windows**: `%APPDATA%\Universal File Converter\` (config) and `%LOCALAPPDATA%\Universal File Converter\` (history DB, logs, temp work dirs)
- **Linux**: `~/.config/universal-file-converter/` and `~/.local/share/universal-file-converter/`
- **macOS**: `~/Library/Application Support/Universal File Converter/`

Delete or move `preferences.json` or `history.db` (or use **Clear All** in History) to reset state cleanly.
