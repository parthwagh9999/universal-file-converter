# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for Windows (onedir, LGPL-3.0 Qt compliant)."""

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
    name="UniversalFileConverter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# onedir layout keeps PySide6/Qt LGPL-3.0 DLLs dynamically relinkable
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="UniversalFileConverter",
)
