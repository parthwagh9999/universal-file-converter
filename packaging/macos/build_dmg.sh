#!/usr/bin/env bash
# ============================================================================
# Build macOS .app + .dmg disk image from PyInstaller (packaging/macos.spec)
#
# IMPORTANT SIGNING & NOTARIZATION NOTICE:
# By default, builds produced by this script are UNSIGNED and NOT NOTARIZED.
# macOS Gatekeeper will warn on downloaded unsigned bundles unless you supply
# APPLE_CODESIGN_IDENTITY and Apple notarytool credentials.
# ============================================================================

set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_DIR"

ARCH="$(uname -m)"
APP_BUNDLE="$REPO_DIR/dist/Universal File Converter.app"
OUT_DIR="$REPO_DIR/dist/installers"
STAGING="$REPO_DIR/build/dmg_staging"
DMG_OUT="$OUT_DIR/UniversalFileConverter-1.0.0-macos-${ARCH}.dmg"

if [[ ! -d "$APP_BUNDLE" ]]; then
    echo "[ERROR] Expected .app bundle not found at: $APP_BUNDLE"
    echo "Run: .venv/bin/pyinstaller --noconfirm packaging/macos.spec"
    exit 1
fi

# Refresh Info.plist from canonical packaging/macos/Info.plist
cp "packaging/macos/Info.plist" "$APP_BUNDLE/Contents/Info.plist"

if [[ -n "${APPLE_CODESIGN_IDENTITY:-}" ]]; then
    echo "[SIGN] Signing .app bundle with identity: $APPLE_CODESIGN_IDENTITY"
    codesign --deep --force --options runtime --timestamp \
        --sign "$APPLE_CODESIGN_IDENTITY" "$APP_BUNDLE"
else
    echo "[INFO] APPLE_CODESIGN_IDENTITY not set; producing UNSIGNED / UN-NOTARIZED bundle."
fi

rm -rf "$STAGING"
mkdir -p "$STAGING" "$OUT_DIR"
cp -R "$APP_BUNDLE" "$STAGING/"
ln -s /Applications "$STAGING/Applications"
cp LICENSE NOTICE THIRD_PARTY_LICENSES.md SBOM.json "$STAGING/"

rm -f "$DMG_OUT"
hdiutil create \
    -volname "Universal File Converter" \
    -srcfolder "$STAGING" \
    -ov -format UDZO \
    "$DMG_OUT"

if [[ -n "${APPLE_CODESIGN_IDENTITY:-}" ]]; then
    codesign --force --timestamp --sign "$APPLE_CODESIGN_IDENTITY" "$DMG_OUT"
    if [[ -n "${APPLE_NOTARY_PROFILE:-}" ]]; then
        echo "[NOTARY] Submitting DMG to Apple notarization service..."
        xcrun notarytool submit "$DMG_OUT" --keychain-profile "$APPLE_NOTARY_PROFILE" --wait
        xcrun stapler staple "$DMG_OUT"
    else
        echo "[INFO] APPLE_NOTARY_PROFILE not set; DMG is signed but NOT notarized."
    fi
fi

echo "[OK] DMG created at: $DMG_OUT"
