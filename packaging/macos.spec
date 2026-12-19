# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for macOS (.app bundle, LGPL-3.0 Qt compliant)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parent

hiddenimports = (
    collect_submodules("app")
    + collect_submodules("core")
    + collect_submodules("adapters")
    + collect_submodules("engines")
    + collect_submodules("security")
    + collect_submodules("ui")
    + [
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "PySide6.QtSvg",
        "PIL",
        "pillow_heif",
        "pillow_avif",
        "pymupdf",
        "pikepdf",
        "defusedxml",
    ]
)

datas = [
    (str(REPO_ROOT / "LICENSE"), "."),
    (str(REPO_ROOT / "NOTICE"), "."),
    (str(REPO_ROOT / "THIRD_PARTY_LICENSES.md"), "."),
    (str(REPO_ROOT / "SBOM.json"), "."),
    (str(REPO_ROOT / "docs"), "docs"),
]
datas += collect_data_files("certifi")

a = Analysis(
    [str(REPO_ROOT / "app" / "main.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib.tests", "pytest"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Universal File Converter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=True,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Universal File Converter",
)

app = BUNDLE(
    coll,
    name="Universal File Converter.app",
    icon=None,
    bundle_identifier="org.universalconverter.UniversalFileConverter",
    version="1.0.0",
    info_plist={
        "CFBundleName": "Universal File Converter",
        "CFBundleDisplayName": "Universal File Converter",
        "CFBundleIdentifier": "org.universalconverter.UniversalFileConverter",
        "CFBundleVersion": "1.0.0",
        "CFBundleShortVersionString": "1.0.0",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "Any File",
                "CFBundleTypeRole": "Viewer",
                "LSItemContentTypes": ["public.data", "public.content"],
            }
        ],
    },
)
