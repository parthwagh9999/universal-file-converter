#!/usr/bin/env bash
# ============================================================================
# Build Linux AppImage from PyInstaller output (packaging/linux.spec)
# Requirements: PyInstaller bundle built in dist/universal-file-converter/ and
#               appimagetool available on PATH (or APPIMAGETOOL env var).
# Note: Resulting AppImage is unsigned unless GPG signing is explicitly set.
# ============================================================================

set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_DIR"

ARCH="${ARCH:-$(uname -m)}"
DIST_DIR="$REPO_DIR/dist/universal-file-converter"
APPDIR="$REPO_DIR/build/AppDir"
OUT_DIR="$REPO_DIR/dist/installers"
APPIMAGE_OUT="$OUT_DIR/UniversalFileConverter-1.0.0-${ARCH}.AppImage"

if [[ ! -d "$DIST_DIR" ]]; then
    echo "[ERROR] PyInstaller output not found at $DIST_DIR"
    echo "Run: .venv/bin/pyinstaller --noconfirm packaging/linux.spec"
    exit 1
fi

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/lib/universal-file-converter" \
         "$APPDIR/usr/share/applications" "$APPDIR/usr/share/metainfo" \
         "$APPDIR/usr/share/icons/hicolor/scalable/apps" "$OUT_DIR"

cp -a "$DIST_DIR/." "$APPDIR/usr/lib/universal-file-converter/"
ln -sf "../lib/universal-file-converter/universal-file-converter" "$APPDIR/usr/bin/universal-file-converter"

cp "packaging/linux/org.universalconverter.UniversalFileConverter.desktop" \
   "$APPDIR/org.universalconverter.UniversalFileConverter.desktop"
cp "packaging/linux/org.universalconverter.UniversalFileConverter.desktop" \
   "$APPDIR/usr/share/applications/org.universalconverter.UniversalFileConverter.desktop"
cp "packaging/linux/org.universalconverter.UniversalFileConverter.metainfo.xml" \
   "$APPDIR/usr/share/metainfo/org.universalconverter.UniversalFileConverter.metainfo.xml"

# Minimal clean SVG icon fallback if custom icon asset is not yet supplied
cat > "$APPDIR/org.universalconverter.UniversalFileConverter.svg" <<'SVG'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="24" fill="#1e293b"/>
  <path d="M36 44h56v12H36zm0 28h56v12H36z" fill="#38bdf8"/>
  <circle cx="92" cy="50" r="10" fill="#a855f7"/>
  <circle cx="36" cy="78" r="10" fill="#22c55e"/>
</svg>
SVG
cp "$APPDIR/org.universalconverter.UniversalFileConverter.svg" \
   "$APPDIR/usr/share/icons/hicolor/scalable/apps/org.universalconverter.UniversalFileConverter.svg"

cat > "$APPDIR/AppRun" <<'APPRUN'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/universal-file-converter/universal-file-converter" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

TOOL="${APPIMAGETOOL:-$(command -v appimagetool || true)}"
if [[ -z "$TOOL" ]]; then
    echo "[WARN] appimagetool not found on PATH. AppDir prepared at: $APPDIR"
    exit 0
fi

ARCH="$ARCH" "$TOOL" "$APPDIR" "$APPIMAGE_OUT"
echo "[OK] Built unsigned AppImage: $APPIMAGE_OUT"
