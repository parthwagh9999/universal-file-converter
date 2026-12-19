# Release & Packaging Guide

This guide documents how to run verification checks, build PyInstaller bundles and OS installers, update legal/SBOM artifacts, and publish releases cleanly.

---

## 1. Signing & Notarization Disclosure

**Important**: Unless a release maintainer explicitly supplies code-signing certificates and Apple Developer ID / `notarytool` credentials, all artifacts produced by the scripts in `packaging/` and `.github/workflows/ci-release.yml` are **UNSIGNED and UN-NOTARIZED**.

- Never claim or imply that unsigned CI artifacts are Windows Authenticode signed or Apple notarized.
- Always publish `SHA256SUMS-*.txt` alongside release assets so users can verify artifact integrity.

---

## 2. Pre-Release Verification Checklist

Before cutting a release:

1. **Run the full test suite** (offscreen Qt on headless machines):
   ```bash
   # Windows PowerShell:
   $env:QT_QPA_PLATFORM="offscreen"; .\.venv\Scripts\python.exe -m pytest -v

   # Linux / macOS:
   QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -v
   ```
2. **Regenerate format coverage documentation**:
   ```bash
   python tools/generate_coverage_report.py
   ```
   Verify `docs/SUPPORTED_FORMATS.md`, `docs/COMPATIBILITY_MATRIX.md`, and `docs/coverage_report.json` are up to date.
3. **Audit licenses & SBOM**:
   - Confirm `LICENSE` (AGPL-3.0), `NOTICE`, `THIRD_PARTY_LICENSES.md`, and `SBOM.json` match the pinned versions in `requirements.txt`.
   - Confirm PySide6 / Qt 6 LGPL-3.0 dynamic library layout (`onedir` / `COLLECT`) is preserved in all `.spec` files.
4. **Update `CHANGELOG.md`** and version constants in `app/__init__.py`, `pyproject.toml`, `packaging/windows/installer.iss`, `packaging/windows/installer.nsi`, `packaging/macos/Info.plist`, `packaging/macos/macos.spec`, and `packaging/linux/*.metainfo.xml`.

---

## 3. Platform Build Instructions

### Windows (PyInstaller + Inno Setup / NSIS)

```powershell
# 1. Build onedir bundle (keeps PySide6 Qt DLLs dynamically relinkable)
.\.venv\Scripts\pyinstaller.exe --noconfirm packaging\windows.spec

# 2. Optional: Build Inno Setup installer (requires Inno Setup 6 iscc.exe)
iscc packaging\windows\installer.iss

#    Or build NSIS installer (requires NSIS makensis.exe):
makensis packaging\windows\installer.nsi
```

Output:
- Portable bundle: `dist/UniversalFileConverter/UniversalFileConverter.exe`
- Installer (if built): `dist/installers/UniversalFileConverter-1.0.0-win64-setup.exe` (**unsigned** unless `SignTool` is configured)

### Linux (PyInstaller + AppImage / Flatpak)

```bash
# 1. Build PyInstaller onedir bundle
.venv/bin/pyinstaller --noconfirm packaging/linux.spec

# 2. Build AppImage (requires appimagetool on PATH)
chmod +x packaging/linux/build_appimage.sh
./packaging/linux/build_appimage.sh
```

For Flatpak, generate offline pip wheel sources with `flatpak-pip-generator` from `requirements.txt` into `./wheels` and run:
```bash
flatpak-builder --force-clean build-dir packaging/linux/org.universalconverter.UniversalFileConverter.yml
```

### macOS (PyInstaller `.app` + DMG)

```bash
# 1. Build .app bundle (arm64 on Apple Silicon, x86_64 on Intel)
.venv/bin/pyinstaller --noconfirm packaging/macos.spec

# 2. Create compressed DMG
chmod +x packaging/macos/build_dmg.sh
./packaging/macos/build_dmg.sh
```

To optionally sign & notarize with your own Apple Developer credentials:
```bash
export APPLE_CODESIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)"
export APPLE_NOTARY_PROFILE="your-notary-keychain-profile"
./packaging/macos/build_dmg.sh
```

---

## 4. Automated CI/CD Release Workflow

The workflow in [.github/workflows/ci-release.yml](../.github/workflows/ci-release.yml):
1. Runs `pytest -v` (`QT_QPA_PLATFORM=offscreen`) across `ubuntu-latest`, `windows-latest`, and `macos-latest`.
2. Syntax-checks all bash launchers and packaging build scripts (`bash -n`).
3. On version tags (`v*`) or manual `workflow_dispatch`, builds PyInstaller bundles on all 3 OSes, computes SHA-256 checksums, and publishes **explicitly marked unsigned** release assets.
