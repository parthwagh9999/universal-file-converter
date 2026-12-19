"""Dynamic detection and health reporting for built-in and external conversion engines."""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterable
from pathlib import Path

from core.models import EngineStatus


_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _hidden_startupinfo():
    """Return a Windows STARTUPINFO configured to hide console windows."""
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return si


def _resolve_windows_shim(exe: Path) -> Path:
    """Resolve Scoop `.shim` wrappers on Windows to the underlying direct `.exe`.

    Launching a Scoop shim from a GUI (`pythonw.exe`) causes the shim to spawn
    the target console binary without `CREATE_NO_WINDOW`, flashing console
    windows. Reading the sibling `.shim` `path = ...` avoids the wrapper.
    """
    if sys.platform != "win32":
        return exe
    try:
        shim_file = exe.with_suffix(".shim")
        if not shim_file.is_file():
            return exe
        for raw_line in shim_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, val = line.partition("=")
            if sep and key.strip().lower() == "path":
                raw_target = val.strip().strip('"').strip("'")
                if not raw_target or "\x00" in raw_target:
                    break
                target = Path(os.path.expandvars(raw_target))
                if not target.is_absolute():
                    target = (exe.parent / target).resolve()
                if target.is_file():
                    return target
                break
    except OSError:
        pass
    return exe


def _probe_executable_version(exe: Path, version_args: list[str]) -> str | None:
    """Safely run an external binary with version flags and extract first line."""
    try:
        resolved = _resolve_windows_shim(exe)
        proc = subprocess.run(
            [str(resolved), *version_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_CREATE_NO_WINDOW,
            startupinfo=_hidden_startupinfo(),
            shell=False,
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if not output:
            return None
        first_line = output.splitlines()[0].strip()
        return first_line[:160]
    except Exception:
        return None


def _find_candidate_executable(
    names: Iterable[str],
    extra_paths: Iterable[Path] = (),
) -> Path | None:
    for candidate in extra_paths:
        if candidate.is_file():
            return _resolve_windows_shim(candidate)
    for name in names:
        found = shutil.which(name)
        if found:
            p = Path(found)
            if p.is_file():
                return _resolve_windows_shim(p)
    return None


def _windows_glob_candidates(pattern_base: Path, glob_expr: str, rel_bin: str) -> list[Path]:
    if sys.platform != "win32" or not pattern_base.exists():
        return []
    results: list[Path] = []
    try:
        for match in sorted(pattern_base.glob(glob_expr), reverse=True):
            candidate = match / rel_bin
            if candidate.is_file():
                results.append(candidate)
    except OSError:
        pass
    return results


class EngineManager:
    """Tracks availability, paths, versions, and licenses of all conversion engines."""

    _PYTHON_ENGINES: tuple[tuple[str, str, str, str, list[str]], ...] = (
        ("pillow", "Pillow", "PIL", "HPND", ["raster_images", "icc", "exif", "animation"]),
        ("pymupdf", "PyMuPDF (fitz)", "pymupdf", "AGPL-3.0-or-later", ["pdf", "xps", "oxps", "svg", "rasterize"]),
        ("pikepdf", "pikepdf (QPDF)", "pikepdf", "MPL-2.0", ["pdf_lossless", "pdf_metadata", "pdf_encrypt"]),
        ("python-docx", "python-docx", "docx", "MIT", ["docx"]),
        ("python-pptx", "python-pptx", "pptx", "MIT", ["pptx"]),
        ("openpyxl", "openpyxl", "openpyxl", "MIT", ["xlsx", "xlsm"]),
        ("pandas", "pandas", "pandas", "BSD-3-Clause", ["tabular", "csv", "excel", "json"]),
        ("pyarrow", "Apache Arrow / PyArrow", "pyarrow", "Apache-2.0", ["parquet", "feather", "arrow"]),
        ("odfpy", "odfpy", "odf", "GPL-2.0-or-later", ["odt", "ods", "odp"]),
        ("ebooklib", "EbookLib", "ebooklib", "AGPL-3.0-or-later", ["epub"]),
        ("beautifulsoup4", "BeautifulSoup4", "bs4", "MIT", ["html", "xhtml", "xml"]),
        ("lxml", "lxml", "lxml", "BSD-3-Clause", ["xml", "html", "xslt"]),
        ("reportlab", "ReportLab", "reportlab", "BSD-3-Clause", ["pdf_generation"]),
        ("svglib", "svglib", "svglib", "LGPL-3.0-or-later", ["svg_to_pdf"]),
        ("markdown", "Python-Markdown", "markdown", "BSD-3-Clause", ["markdown"]),
        ("fonttools", "fontTools", "fontTools", "MIT", ["ttf", "otf", "woff", "woff2", "font_inspect"]),
        ("trimesh", "trimesh", "trimesh", "MIT", ["3d_meshes", "stl", "obj", "glb", "ply", "3mf"]),
        ("ezdxf", "ezdxf", "ezdxf", "MIT", ["dxf"]),
        ("av", "PyAV", "av", "BSD-3-Clause", ["audio_decode", "video_decode", "remux"]),
        ("mutagen", "mutagen", "mutagen", "GPL-2.0-or-later", ["audio_tags", "cover_art"]),
        ("scipy", "SciPy", "scipy", "BSD-3-Clause", ["mat", "wav"]),
        ("py7zr", "py7zr", "py7zr", "LGPL-2.1-or-later", ["7z"]),
        ("pyyaml", "PyYAML", "yaml", "MIT", ["yaml"]),
        ("toml", "toml", "toml", "MIT", ["toml_read"]),
        ("tomli-w", "tomli-w", "tomli_w", "MIT", ["toml_write"]),
        ("cryptography", "cryptography", "cryptography", "Apache-2.0 OR BSD-3-Clause", ["crypto"]),
        ("defusedxml", "defusedxml", "defusedxml", "PSF-2.0", ["safe_xml"]),
        ("chardet", "chardet", "chardet", "LGPL-2.1-or-later", ["encoding_detection"]),
        ("shapely", "Shapely", "shapely", "BSD-3-Clause", ["wkt", "wkb", "geojson"]),
        ("pyshp", "PyShp", "shapefile", "MIT", ["shapefile"]),
        ("h5py", "h5py", "h5py", "BSD-3-Clause", ["hdf5"]),
        ("netcdf4", "netCDF4", "netCDF4", "MIT", ["netcdf"]),
        ("fastavro", "fastavro", "fastavro", "MIT", ["avro"]),
        ("nbformat", "nbformat", "nbformat", "BSD-3-Clause", ["ipynb"]),
        ("pillow-heif", "pillow-heif", "pillow_heif", "Apache-2.0", ["heif", "heic"]),
        ("pillow-avif-plugin", "pillow-avif-plugin", "pillow_avif", "BSD-2-Clause", ["avif"]),
        ("vobject", "vobject", "vobject", "Apache-2.0", ["vcf", "ics"]),
        ("icalendar", "icalendar", "icalendar", "BSD-2-Clause", ["ics"]),
        ("xlrd", "xlrd", "xlrd", "BSD-3-Clause", ["xls_read"]),
        ("xlwt", "xlwt", "xlwt", "BSD-3-Clause", ["xls_write"]),
        ("striprtf", "striprtf", "striprtf", "BSD-3-Clause", ["rtf_read"]),
        ("imageio", "imageio", "imageio", "BSD-2-Clause", ["exr", "hdr", "images"]),
        ("rawpy", "rawpy", "rawpy", "MIT", ["camera_raw"]),
        ("psd-tools", "psd-tools", "psd_tools", "MIT", ["psd", "psb"]),
        ("pyreadstat", "pyreadstat", "pyreadstat", "Apache-2.0", ["sav", "dta", "sas7bdat", "xpt"]),
    )

    _shared_lock = threading.RLock()
    _shared_instance: EngineManager | None = None
    _cached_statuses: dict[str, EngineStatus] | None = None

    def __init__(self, *, force_refresh: bool = False) -> None:
        self._statuses: dict[str, EngineStatus] = {}
        with EngineManager._shared_lock:
            if not force_refresh and EngineManager._cached_statuses is not None:
                self._statuses = dict(EngineManager._cached_statuses)
                return
        self.refresh()

    @classmethod
    def shared(cls) -> EngineManager:
        """Return the process-wide cached EngineManager without re-spawning probes."""
        with cls._shared_lock:
            if cls._shared_instance is None:
                cls._shared_instance = cls()
            return cls._shared_instance

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the cached engine probe results (primarily for testing)."""
        with cls._shared_lock:
            cls._cached_statuses = None
            cls._shared_instance = None

    def refresh(self) -> dict[str, EngineStatus]:
        """Re-probe all built-in Python libraries and external binaries."""
        statuses: dict[str, EngineStatus] = {}

        # 1. Python built-in / installed library engines
        for key, display_name, import_name, license_name, caps in self._PYTHON_ENGINES:
            statuses[key] = self._probe_python_module(
                key=key,
                display_name=display_name,
                import_name=import_name,
                license_name=license_name,
                capabilities=caps,
            )

        # Standard-library guaranteed engines
        statuses["python-stdlib"] = EngineStatus(
            name="python-stdlib",
            display_name="Python Standard Library",
            available=True,
            version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            is_builtin=True,
            license_name="PSF-2.0",
            capabilities=["json", "csv", "sqlite3", "zipfile", "tarfile", "email", "mailbox", "ini"],
        )

        # 2. External CLI engines
        statuses["ffmpeg"] = self._probe_ffmpeg()
        statuses["ffprobe"] = self._probe_ffprobe(statuses["ffmpeg"].executable_path)
        statuses["7z"] = self._probe_7z()
        statuses["libreoffice"] = self._probe_libreoffice()
        statuses["pandoc"] = self._probe_generic_cli(
            key="pandoc",
            display_name="Pandoc",
            names=("pandoc", "pandoc.exe"),
            extra_paths=(
                Path(r"C:\Program Files\Pandoc\pandoc.exe"),
                Path(os.path.expanduser(r"~\AppData\Local\Pandoc\pandoc.exe")),
            ),
            version_args=["--version"],
            license_name="GPL-2.0-or-later",
            capabilities=["docx", "odt", "rtf", "latex", "rst", "asciidoc", "epub", "html", "markdown"],
            install_hint="Install Pandoc from https://pandoc.org/installing.html",
        )
        statuses["calibre"] = self._probe_generic_cli(
            key="calibre",
            display_name="Calibre (ebook-convert)",
            names=("ebook-convert", "ebook-convert.exe"),
            extra_paths=(
                Path(r"C:\Program Files\Calibre2\ebook-convert.exe"),
                Path(r"C:\Program Files (x86)\Calibre2\ebook-convert.exe"),
                Path("/Applications/calibre.app/Contents/MacOS/ebook-convert"),
            ),
            version_args=["--version"],
            license_name="GPL-3.0-or-later",
            capabilities=["epub", "mobi", "azw3", "fb2", "chm", "pdf"],
            install_hint="Install Calibre from https://calibre-ebook.com/",
        )
        gs_extras = [
            *_windows_glob_candidates(Path(r"C:\Program Files\gs"), "gs*", "bin/gswin64c.exe"),
            *_windows_glob_candidates(Path(r"C:\Program Files (x86)\gs"), "gs*", "bin/gswin32c.exe"),
        ]
        statuses["ghostscript"] = self._probe_generic_cli(
            key="ghostscript",
            display_name="Ghostscript",
            names=("gswin64c", "gswin64c.exe", "gswin32c", "gs"),
            extra_paths=gs_extras,
            version_args=["--version"],
            license_name="AGPL-3.0-or-later",
            capabilities=["ps", "eps", "pdf_pdfa", "pdf_optimize"],
            install_hint="Install Ghostscript from https://www.ghostscript.com/",
        )
        statuses["imagemagick"] = self._probe_generic_cli(
            key="imagemagick",
            display_name="ImageMagick",
            names=("magick", "magick.exe"),
            extra_paths=_windows_glob_candidates(Path(r"C:\Program Files"), "ImageMagick*", "magick.exe"),
            version_args=["--version"],
            license_name="ImageMagick License",
            capabilities=["raster_images", "raw_decode", "svg", "xcf", "eps"],
            install_hint="Install ImageMagick from https://imagemagick.org/",
        )
        statuses["inkscape"] = self._probe_generic_cli(
            key="inkscape",
            display_name="Inkscape",
            names=("inkscape", "inkscape.exe"),
            extra_paths=(
                Path(r"C:\Program Files\Inkscape\bin\inkscape.exe"),
                Path("/Applications/Inkscape.app/Contents/MacOS/inkscape"),
            ),
            version_args=["--version"],
            license_name="GPL-2.0-or-later",
            capabilities=["svg", "emf", "wmf", "eps", "pdf_vector"],
            install_hint="Install Inkscape from https://inkscape.org/",
        )

        with EngineManager._shared_lock:
            self._statuses = statuses
            EngineManager._cached_statuses = dict(statuses)
        return dict(self._statuses)

    def _probe_python_module(
        self,
        key: str,
        display_name: str,
        import_name: str,
        license_name: str,
        capabilities: list[str],
    ) -> EngineStatus:
        try:
            spec = importlib.util.find_spec(import_name)
            if spec is None:
                return EngineStatus(
                    name=key,
                    display_name=display_name,
                    available=False,
                    is_builtin=True,
                    license_name=license_name,
                    capabilities=capabilities,
                    missing_reason=f"Python package '{import_name}' is not installed.",
                    install_hint=f"pip install {key}",
                )
            version: str | None = None
            for dist_name in (key, import_name):
                try:
                    version = importlib.metadata.version(dist_name)
                    break
                except importlib.metadata.PackageNotFoundError:
                    continue
            return EngineStatus(
                name=key,
                display_name=display_name,
                available=True,
                version=version,
                is_builtin=True,
                license_name=license_name,
                capabilities=capabilities,
            )
        except Exception as exc:
            return EngineStatus(
                name=key,
                display_name=display_name,
                available=False,
                is_builtin=True,
                license_name=license_name,
                capabilities=capabilities,
                missing_reason=str(exc),
                install_hint=f"pip install {key}",
            )

    def _probe_ffmpeg(self) -> EngineStatus:
        extras: list[Path] = [
            Path(r"C:\Tools\ffmpeg-8.1.2-essentials_build\ffmpeg-8.1.2-essentials_build\bin\ffmpeg.exe"),
            Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
            Path(os.path.expanduser(r"~\scoop\shims\ffmpeg.exe")),
        ]
        extras.extend(_windows_glob_candidates(Path(r"C:\Tools"), "ffmpeg*", "bin/ffmpeg.exe"))
        exe = _find_candidate_executable(("ffmpeg", "ffmpeg.exe"), extras)
        if not exe:
            return EngineStatus(
                name="ffmpeg",
                display_name="FFmpeg",
                available=False,
                is_builtin=False,
                license_name="LGPL-2.1+ / GPL-2.0+",
                capabilities=["audio", "video", "subtitles", "stream_copy"],
                missing_reason="ffmpeg executable not found on PATH or standard install directories.",
                install_hint="Install FFmpeg and ensure ffmpeg is on PATH.",
            )
        ver = _probe_executable_version(exe, ["-version"])
        return EngineStatus(
            name="ffmpeg",
            display_name="FFmpeg",
            available=True,
            version=ver,
            executable_path=exe,
            is_builtin=False,
            license_name="LGPL-2.1+ / GPL-2.0+",
            capabilities=["audio", "video", "subtitles", "stream_copy"],
        )

    def _probe_ffprobe(self, ffmpeg_exe: Path | None) -> EngineStatus:
        extras: list[Path] = []
        if ffmpeg_exe is not None:
            extras.append(ffmpeg_exe.with_name("ffprobe.exe" if sys.platform == "win32" else "ffprobe"))
        extras.extend(
            [
                Path(r"C:\Tools\ffmpeg-8.1.2-essentials_build\ffmpeg-8.1.2-essentials_build\bin\ffprobe.exe"),
                Path(r"C:\Program Files\ffmpeg\bin\ffprobe.exe"),
                Path(os.path.expanduser(r"~\scoop\shims\ffprobe.exe")),
            ]
        )
        exe = _find_candidate_executable(("ffprobe", "ffprobe.exe"), extras)
        if not exe:
            return EngineStatus(
                name="ffprobe",
                display_name="FFprobe",
                available=False,
                is_builtin=False,
                license_name="LGPL-2.1+ / GPL-2.0+",
                capabilities=["media_inspection"],
                missing_reason="ffprobe executable not found.",
                install_hint="Install FFmpeg (includes ffprobe).",
            )
        ver = _probe_executable_version(exe, ["-version"])
        return EngineStatus(
            name="ffprobe",
            display_name="FFprobe",
            available=True,
            version=ver,
            executable_path=exe,
            is_builtin=False,
            license_name="LGPL-2.1+ / GPL-2.0+",
            capabilities=["media_inspection"],
        )

    def _probe_7z(self) -> EngineStatus:
        extras = (
            Path(os.path.expanduser(r"~\scoop\apps\7zip\current\7z.exe")),
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
            Path(os.path.expanduser(r"~\scoop\shims\7z.exe")),
        )
        exe = _find_candidate_executable(("7z", "7z.exe", "7zz", "7za"), extras)
        if not exe:
            return EngineStatus(
                name="7z",
                display_name="7-Zip",
                available=False,
                is_builtin=False,
                license_name="LGPL-2.1+ (with unRAR restriction)",
                capabilities=["7z", "zip", "tar", "wim", "cab", "iso", "rar_extract"],
                missing_reason="7z executable not found.",
                install_hint="Install 7-Zip / p7zip.",
            )
        ver = _probe_executable_version(exe, ["i"])
        return EngineStatus(
            name="7z",
            display_name="7-Zip",
            available=True,
            version=ver,
            executable_path=exe,
            is_builtin=False,
            license_name="LGPL-2.1+ (with unRAR restriction)",
            capabilities=["7z", "zip", "tar", "wim", "cab", "iso", "rar_extract"],
        )

    def _probe_libreoffice(self) -> EngineStatus:
        extras = (
            Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
            Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
            Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
        )
        exe = _find_candidate_executable(("soffice", "soffice.exe", "libreoffice"), extras)
        if not exe:
            return EngineStatus(
                name="libreoffice",
                display_name="LibreOffice (soffice)",
                available=False,
                is_builtin=False,
                license_name="MPL-2.0",
                capabilities=["doc", "docx", "odt", "rtf", "xls", "xlsx", "ods", "ppt", "pptx", "odp", "pdf"],
                missing_reason="LibreOffice soffice executable not found.",
                install_hint="Install LibreOffice from https://www.libreoffice.org/",
            )
        ver = _probe_executable_version(exe, ["--version"])
        return EngineStatus(
            name="libreoffice",
            display_name="LibreOffice (soffice)",
            available=True,
            version=ver,
            executable_path=exe,
            is_builtin=False,
            license_name="MPL-2.0",
            capabilities=["doc", "docx", "odt", "rtf", "xls", "xlsx", "ods", "ppt", "pptx", "odp", "pdf"],
        )

    def _probe_generic_cli(
        self,
        key: str,
        display_name: str,
        names: Iterable[str],
        extra_paths: Iterable[Path],
        version_args: list[str],
        license_name: str,
        capabilities: list[str],
        install_hint: str,
    ) -> EngineStatus:
        exe = _find_candidate_executable(names, extra_paths)
        if not exe:
            return EngineStatus(
                name=key,
                display_name=display_name,
                available=False,
                is_builtin=False,
                license_name=license_name,
                capabilities=capabilities,
                missing_reason=f"{display_name} executable not found.",
                install_hint=install_hint,
            )
        ver = _probe_executable_version(exe, version_args)
        return EngineStatus(
            name=key,
            display_name=display_name,
            available=True,
            version=ver,
            executable_path=exe,
            is_builtin=False,
            license_name=license_name,
            capabilities=capabilities,
        )

    def get_all_statuses(self) -> dict[str, EngineStatus]:
        return dict(self._statuses)

    def get_status(self, name: str) -> EngineStatus | None:
        return self._statuses.get(name)

    def is_available(self, name: str) -> bool:
        status = self._statuses.get(name)
        return bool(status and status.available)

    def get_executable(self, name: str) -> Path | None:
        status = self._statuses.get(name)
        if status and status.available:
            return status.executable_path
        return None
