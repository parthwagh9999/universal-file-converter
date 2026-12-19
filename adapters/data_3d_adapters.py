"""Adapters for Archives, Structured/Scientific Data, Databases/Exchange, Fonts, and 3D/CAD/GIS."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from adapters.base import BaseAdapter, ProgressCallback
from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionResult,
    ConversionRoute,
    ConversionStatus,
    FidelityLevel,
    FileInspection,
    FontInfo,
    FormatCategory,
    FormatSpec,
)
from engines.archives import (
    READ_ONLY_ARCHIVE_EXTS,
    READ_WRITE_ARCHIVE_EXTS,
    convert_archive,
    inspect_archive_details,
)
from engines.cad_3d_gis import (
    CAD_EXTS,
    GIS_EXTS,
    MESH_EXTS,
    POINTCLOUD_EXTS,
    convert_cad_3d_gis,
    inspect_cad_3d_gis,
)
from engines.data import (
    convert_data,
    inspect_data_file,
)
from engines.databases import (
    SQLITE_EXTS,
    convert_database_or_exchange,
    inspect_database_file,
)
from engines.fonts import (
    ALL_FONT_EXTS,
    BITMAP_EXTS,
    METRICS_EXTS,
    SFNT_EXTS,
    TYPE1_EXTS,
    convert_font,
    inspect_font,
)
from security.archive_safe import ArchiveLimits


def _build_error_result(
    source_path: Path,
    route: ConversionRoute,
    exc: Exception,
) -> ConversionResult:
    status = ConversionStatus.CANCELLED if isinstance(exc, InterruptedError) else ConversionStatus.FAILED
    return ConversionResult(
        success=False,
        status=status,
        source_path=source_path,
        source_ext=route.source_ext,
        target_ext=route.target_ext,
        adapter_name=route.adapter_name,
        engine_name=route.engine_name,
        fidelity=route.fidelity,
        error_message=str(exc),
    )


# ---------------------------------------------------------------------------
# 1. Archives & Packages Adapter
# ---------------------------------------------------------------------------

_ARCHIVE_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool]] = [
    # (ext, name, mimes, aliases, can_write)
    ("zip", "ZIP Archive", ("application/zip",), (), True),
    ("7z", "7-Zip Archive", ("application/x-7z-compressed",), (), True),
    ("tar", "POSIX TAR Archive", ("application/x-tar",), (), True),
    ("gz", "GZIP Compressed Stream", ("application/gzip",), ("gzip",), True),
    ("tgz", "GZIP TAR Archive", ("application/gzip",), ("tar.gz",), True),
    ("bz2", "BZIP2 Compressed Stream", ("application/x-bzip2",), ("bzip2",), True),
    ("tbz2", "BZIP2 TAR Archive", ("application/x-bzip2",), ("tbz", "tar.bz2"), True),
    ("xz", "XZ Compressed Stream", ("application/x-xz",), (), True),
    ("txz", "XZ TAR Archive", ("application/x-xz",), ("tar.xz",), True),
    ("zst", "Zstandard Compressed Stream", ("application/zstd",), ("zstd",), True),
    ("tzst", "Zstandard TAR Archive", ("application/zstd",), ("tar.zst",), True),
    ("lzma", "LZMA Standalone Stream", ("application/x-lzma",), (), True),
    ("cpio", "CPIO Archive (SVR4 newc)", ("application/x-cpio",), (), True),
    ("ar", "Unix AR Archive", ("application/x-archive",), (), True),
    ("apk", "Android Package (APK)", ("application/vnd.android.package-archive",), (), True),
    ("jar", "Java Archive (JAR)", ("application/java-archive",), (), True),
    ("war", "Java Web Archive (WAR)", ("application/java-archive",), (), True),
    ("ear", "Java Enterprise Archive (EAR)", ("application/java-archive",), (), True),
    ("wim", "Windows Imaging Format (WIM)", ("application/x-ms-wim",), ("swm", "esd"), True),
    ("rar", "RAR Archive (Read-Only)", ("application/vnd.rar",), ("r00",), False),
    ("iso", "ISO 9660 Disc Image (Read-Only)", ("application/x-iso9660-image",), (), False),
    ("cab", "Microsoft Cabinet (Read-Only)", ("application/vnd.ms-cab-compressed",), (), False),
    ("deb", "Debian Package (Read-Only)", ("application/vnd.debian.binary-package",), (), False),
]

_SEVENZIP_REQUIRED_EXTS = {"7z", "wim", "rar", "iso", "cab", "deb"}


class ArchivesAdapter(BaseAdapter):
    name = "archives"
    display_name = "Archives & Packages Engine"
    description = "Safe archive conversion with zip-slip/zip-bomb protection, timestamp preservation, and SHA-256 verification."
    supported_categories = (FormatCategory.ARCHIVE,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=label,
                category=FormatCategory.ARCHIVE,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=can_write,
                supports_encryption=(ext in {"zip", "7z", "rar", "wim"}),
                lossless_capable=True,
                is_container=True,
                capabilities=("hierarchy", "timestamps", "hash_verified", "zip_slip_safe"),
            )
            for ext, label, mimes, aliases, can_write in _ARCHIVE_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        all_sources = sorted(READ_WRITE_ARCHIVE_EXTS | READ_ONLY_ARCHIVE_EXTS)
        all_targets = sorted(READ_WRITE_ARCHIVE_EXTS)

        for src in all_sources:
            for dst in all_targets:
                if src == dst:
                    continue
                req_engine = "7z" if (src in _SEVENZIP_REQUIRED_EXTS or dst in _SEVENZIP_REQUIRED_EXTS) else "python-stdlib"
                engine_label = "7z" if req_engine == "7z" else "python-stdlib"
                drops: list[str] = []
                fidelity = FidelityLevel.LOSSLESS
                if dst == "ar":
                    drops.append("directory hierarchy (flattened)")
                    fidelity = FidelityLevel.HIGH_FIDELITY
                elif src in {"apk", "jar", "war", "ear"}:
                    drops.append("package digital signatures")
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=engine_label,
                        fidelity=fidelity,
                        cost=1.0 if fidelity == FidelityLevel.LOSSLESS else 1.5,
                        priority=100,
                        required_engine=req_engine,
                        supports_objectives=(
                            ConversionObjective.SMALLEST_LOSSLESS,
                            ConversionObjective.STANDARDIZE_BATCH,
                            ConversionObjective.EXTRACT_CONTENT,
                        ),
                        preserves=("entry bytes (SHA-256 verified)", "hierarchy" if dst != "ar" else "filenames", "timestamps"),
                        drops=tuple(drops),
                        notes="Proprietary RAR/ISO/CAB/DEB writing is unsupported; extract/repack to open archive formats."
                        if src in READ_ONLY_ARCHIVE_EXTS
                        else "",
                    )
                )
        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if base_inspection is None:
            return None
        ext = (base_inspection.detected_extension or path.suffix).lower().lstrip(".")
        if ext not in (READ_WRITE_ARCHIVE_EXTS | READ_ONLY_ARCHIVE_EXTS):
            return base_inspection
        try:
            info = inspect_archive_details(path, ext_override=ext)
            base_inspection.archive_entries = info.entry_count
            if info.is_encrypted:
                base_inspection.is_encrypted = True
            base_inspection.technical_details.update(
                {
                    "archive_files": info.file_count,
                    "archive_dirs": info.dir_count,
                    "uncompressed_bytes": info.total_uncompressed_bytes,
                    "has_package_signatures": info.has_signatures,
                }
            )
            base_inspection.warnings.extend(info.warnings)
        except Exception as exc:
            base_inspection.warnings.append(f"Archive inspection note: {exc}")
        return base_inspection

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        try:
            limits = ArchiveLimits()
            if options.max_output_bytes:
                limits = ArchiveLimits(max_total_bytes=options.max_output_bytes)
            summary = convert_archive(
                source_path,
                target_path,
                work_dir=work_dir,
                source_ext_override=route.source_ext,
                target_ext_override=route.target_ext,
                limits=limits,
                store_only=options.store_only,
                compression_level=options.archive_compression_level,
                verify_entry_hashes=options.verify_entry_hashes,
                preserve_timestamps=options.preserve_timestamps,
                password=options.password,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=summary.engine_used,
                fidelity=route.fidelity,
                warnings=summary.warnings,
                metadata={
                    "entry_count": summary.entry_count,
                    "verified_entries": summary.verified_entries,
                    "entry_hashes": summary.entry_hashes,
                    "store_only": summary.store_only,
                    "tar_wrapped": summary.tar_wrapped,
                },
            )
        except Exception as exc:
            return _build_error_result(source_path, route, exc)


# ---------------------------------------------------------------------------
# 2. Structured Data, Columnar, Scientific, Statistical, Notebook & Pickle
# ---------------------------------------------------------------------------

_DATA_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool, bool]] = [
    # (ext, name, mimes, aliases, can_write, lossless)
    ("json", "JSON Data", ("application/json",), (), True, True),
    ("jsonl", "JSON Lines / NDJSON", ("application/x-ndjson",), ("ndjson",), True, True),
    ("yaml", "YAML Document", ("application/yaml",), ("yml",), True, True),
    ("toml", "TOML Configuration", ("application/toml",), (), True, True),
    ("ini", "INI Configuration", ("text/plain",), (), True, True),
    ("cfg", "CFG Configuration", ("text/plain",), (), True, True),
    ("conf", "CONF Configuration", ("text/plain",), (), True, True),
    ("properties", "Java Properties", ("text/x-java-properties",), (), True, True),
    ("parquet", "Apache Parquet", ("application/vnd.apache.parquet",), (), True, True),
    ("feather", "Apache Feather", ("application/vnd.apache.arrow.file",), (), True, True),
    ("arrow", "Apache Arrow IPC", ("application/vnd.apache.arrow.file",), (), True, True),
    ("avro", "Apache Avro", ("application/avro",), (), True, True),
    ("orc", "Apache ORC", ("application/x-orc",), (), True, True),
    ("mat", "MATLAB MAT-File", ("application/x-matlab-data",), (), True, True),
    ("hdf5", "HDF5 Scientific Data", ("application/x-hdf5",), ("h5", "hdf"), True, True),
    ("netcdf", "NetCDF Scientific Data", ("application/x-netcdf",), ("nc",), True, True),
    ("sav", "SPSS / IDL SAV Data", ("application/x-spss-sav",), (), True, True),
    ("dta", "Stata Dataset (DTA)", ("application/x-stata-dta",), (), True, True),
    ("sas7bdat", "SAS7BDAT Dataset", ("application/x-sas-data",), (), True, True),
    ("xpt", "SAS Transport (XPORT)", ("application/x-sas-xport",), (), True, True),
    ("ipynb", "Jupyter Notebook", ("application/x-ipynb+json",), (), True, True),
    ("pickle", "Python Pickle (Read-Only Opcode Inspection)", ("application/octet-stream",), ("pkl", "pck"), False, False),
]


class StructuredDataAdapter(BaseAdapter):
    name = "structured_data"
    display_name = "Structured Data, Columnar, Scientific & Notebook Engine"
    description = "Converts JSON/YAML/TOML/INI/XML/Parquet/Arrow/Avro/ORC/MAT/HDF5/NetCDF/SPSS/Stata/IPYNB and safely inspects Pickle."
    supported_categories = (FormatCategory.DATA,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=label,
                category=FormatCategory.DATA,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=can_write,
                lossless_capable=lossless,
                capabilities=("xxe_safe", "safe_yaml", "pickle_ast_only") if ext in {"yaml", "pickle"} else ("schema_preserving",),
            )
            for ext, label, mimes, aliases, can_write, lossless in _DATA_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        config_group = ["json", "yaml", "toml", "ini", "cfg", "conf", "properties", "xml"]
        tabular_group = [
            "csv", "tsv", "xlsx", "jsonl", "parquet", "feather", "arrow",
            "avro", "orc", "sav", "dta", "sas7bdat", "xpt", "json", "yaml", "html", "md",
        ]
        sci_group = ["mat", "hdf5", "netcdf", "json", "csv", "xlsx", "parquet"]

        def _req(ext: str) -> str:
            return {
                "yaml": "pyyaml",
                "toml": "tomli-w",
                "xml": "defusedxml",
                "csv": "pandas",
                "tsv": "pandas",
                "xlsx": "openpyxl",
                "parquet": "pyarrow",
                "feather": "pyarrow",
                "arrow": "pyarrow",
                "orc": "pyarrow",
                "avro": "fastavro",
                "sav": "pyreadstat",
                "dta": "pyreadstat",
                "sas7bdat": "pyreadstat",
                "xpt": "pyreadstat",
                "mat": "scipy",
                "hdf5": "h5py",
                "netcdf": "netcdf4",
                "ipynb": "nbformat",
                "pdf": "reportlab",
            }.get(ext, "python-stdlib")

        # Config <-> Config + Tabular
        for src in config_group:
            for dst in config_group + ["csv", "tsv", "xlsx", "jsonl", "html", "md"]:
                if src == dst:
                    continue
                if dst in {"csv", "tsv", "xlsx", "html", "md"} and src in {"ini", "cfg", "conf", "properties"}:
                    fidelity = FidelityLevel.HIGH_FIDELITY
                elif src == "json" and dst == "yaml":
                    fidelity = FidelityLevel.LOSSLESS
                elif src in {"ini", "cfg", "conf", "properties"} and dst in {"ini", "cfg", "conf", "properties"}:
                    fidelity = FidelityLevel.LOSSLESS
                else:
                    fidelity = FidelityLevel.HIGH_FIDELITY
                req = _req(dst) if _req(dst) != "python-stdlib" else _req(src)
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=fidelity,
                        required_engine=req,
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.STANDARDIZE_BATCH),
                    )
                )

        # Tabular / Columnar / Statistical <-> each other
        for src in tabular_group:
            for dst in tabular_group:
                if src == dst:
                    continue
                if src in {"json", "yaml", "html", "md"} and dst in {"json", "yaml", "html", "md"}:
                    continue  # html/md are write-only targets here
                if src in {"html", "md"}:
                    continue
                col_fmt = {"parquet", "feather", "arrow", "avro", "orc"}
                fidelity = FidelityLevel.LOSSLESS if (src in col_fmt and dst in col_fmt) else FidelityLevel.HIGH_FIDELITY
                req = _req(src) if _req(src) != "python-stdlib" else _req(dst)
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=fidelity,
                        required_engine=req,
                        supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.SMALLEST_LOSSLESS),
                    )
                )

        # Scientific <-> Scientific + Tabular/JSON
        for src in ["mat", "hdf5", "netcdf"]:
            for dst in sci_group:
                if src == dst:
                    continue
                req = _req(src) if _req(dst) == "python-stdlib" else _req(dst)
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )
        for src in ["json", "csv", "xlsx", "parquet"]:
            for dst in ["mat", "hdf5", "netcdf"]:
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=_req(dst),
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=_req(dst),
                    )
                )

        # Notebooks (ipynb <-> md/py/json -> html/pdf)
        for dst, fid, req in [
            ("md", FidelityLevel.HIGH_FIDELITY, "nbformat"),
            ("py", FidelityLevel.HIGH_FIDELITY, "nbformat"),
            ("json", FidelityLevel.LOSSLESS, "nbformat"),
            ("html", FidelityLevel.HIGH_FIDELITY, "nbformat"),
            ("pdf", FidelityLevel.LOSSY, "reportlab"),
        ]:
            routes.append(
                ConversionRoute(
                    source_ext="ipynb",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name=req,
                    fidelity=fid,
                    required_engine=req,
                    supports_objectives=(ConversionObjective.EXTRACT_CONTENT, ConversionObjective.WEB_READY),
                )
            )
        for src in ("md", "py"):
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext="ipynb",
                    adapter_name=self.name,
                    engine_name="nbformat",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    required_engine="nbformat",
                )
            )

        # Pickle READ-ONLY opcode/metadata inspection -> json/md/txt
        for dst in ("json", "md", "txt"):
            routes.append(
                ConversionRoute(
                    source_ext="pickle",
                    target_ext=dst,
                    adapter_name=self.name,
                    engine_name="python-stdlib",
                    fidelity=FidelityLevel.PARTIAL,
                    required_engine="python-stdlib",
                    preserves=("pickle protocol", "opcode stream", "referenced globals", "security findings"),
                    drops=("live deserialized Python objects (never calls pickle.load for security)",),
                    notes="Read-only static opcode/AST inspection via pickletools; never executes untrusted pickles.",
                    supports_objectives=(ConversionObjective.EXTRACT_CONTENT,),
                )
            )
        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if base_inspection is None:
            return None
        ext = (base_inspection.detected_extension or path.suffix).lower().lstrip(".")
        supported = {s.extension for s in self.get_formats()} | {"csv", "tsv", "xml", "xlsx"}
        if ext not in supported:
            return base_inspection
        try:
            info = inspect_data_file(path, ext_override=ext)
            if info.row_count is not None or info.column_count is not None:
                base_inspection.tabular_stats = {
                    "rows": info.row_count,
                    "columns": info.column_count,
                    "column_names": info.columns[:50],
                }
            if info.keys_or_groups:
                base_inspection.technical_details["keys_or_groups"] = info.keys_or_groups
            base_inspection.warnings.extend(info.warnings)
        except Exception as exc:
            base_inspection.warnings.append(f"Data inspection note: {exc}")
        return base_inspection

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        try:
            summary = convert_data(
                source_path,
                target_path,
                work_dir=work_dir,
                source_ext_override=route.source_ext,
                target_ext_override=route.target_ext,
                encoding=options.encoding,
                delimiter=options.delimiter,
                sheet_name=options.sheet_name,
                pretty=options.pretty,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=summary.engine_used,
                fidelity=route.fidelity,
                warnings=summary.warnings,
                metadata={
                    "row_count": summary.row_count,
                    "column_count": summary.column_count,
                    **summary.metadata,
                },
            )
        except Exception as exc:
            return _build_error_result(source_path, route, exc)


# ---------------------------------------------------------------------------
# 3. Databases & Exchange Adapter (SQLite, SQL, VCF, ICS, EML, MBOX)
# ---------------------------------------------------------------------------

_DB_SPECS: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = [
    ("sqlite", "SQLite 3 Database", ("application/vnd.sqlite3",), ("db", "sqlite3", "db3")),
    ("sql", "SQLite SQL Dump / Script", ("application/sql",), ()),
    ("vcf", "vCard Contacts (VCF)", ("text/vcard",), ("vcard",)),
    ("ics", "iCalendar Events (ICS)", ("text/calendar",), ("ical", "ifb")),
    ("eml", "Email Message (RFC 5322)", ("message/rfc822",), ()),
    ("mbox", "Unix Mailbox (MBOX)", ("application/mbox",), ()),
]


class DatabaseExchangeAdapter(BaseAdapter):
    name = "database_exchange"
    display_name = "Databases & Exchange Engine"
    description = "SQLite/SQL dump & import, table export, vCard (VCF), iCalendar (ICS), and Email (EML/MBOX) converters."
    supported_categories = (FormatCategory.DATABASE,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=label,
                category=FormatCategory.DATABASE,
                mime_types=mimes,
                aliases=aliases,
                can_read=True,
                can_write=True,
                lossless_capable=(ext in {"sqlite", "sql", "vcf", "ics", "eml", "mbox"}),
                is_container=(ext in {"sqlite", "mbox"}),
            )
            for ext, label, mimes, aliases in _DB_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        table_targets = ["csv", "tsv", "json", "jsonl", "xlsx", "parquet", "yaml", "html", "md"]

        # SQLite <-> SQL + Table exports
        for src in ("sqlite", "sql"):
            other = "sql" if src == "sqlite" else "sqlite"
            routes.append(
                ConversionRoute(
                    source_ext=src,
                    target_ext=other,
                    adapter_name=self.name,
                    engine_name="python-stdlib",
                    fidelity=FidelityLevel.LOSSLESS,
                    required_engine="python-stdlib",
                    supports_objectives=(ConversionObjective.PRESERVE_EDITABLE, ConversionObjective.EXTRACT_CONTENT),
                )
            )
            for dst in table_targets:
                req = "pyarrow" if dst == "parquet" else ("openpyxl" if dst == "xlsx" else "python-stdlib")
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )

        # Tabular/JSON -> SQLite / SQL
        for src in ("csv", "tsv", "json", "jsonl", "xlsx", "parquet"):
            for dst in ("sqlite", "sql"):
                req = "pyarrow" if src == "parquet" else ("openpyxl" if src == "xlsx" else "python-stdlib")
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )

        # VCF / ICS <-> Tabular
        for src in ("vcf", "ics"):
            req_base = "icalendar" if src == "ics" else "python-stdlib"
            for dst in table_targets + ["txt"]:
                req = "pyarrow" if dst == "parquet" else ("openpyxl" if dst == "xlsx" else req_base)
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )
        for src in ("csv", "tsv", "json", "jsonl", "xlsx"):
            for dst in ("vcf", "ics"):
                req = "openpyxl" if src == "xlsx" else ("icalendar" if dst == "ics" else "python-stdlib")
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )

        # EML <-> MBOX + Exports
        routes.append(
            ConversionRoute(
                source_ext="eml",
                target_ext="mbox",
                adapter_name=self.name,
                engine_name="python-stdlib",
                fidelity=FidelityLevel.LOSSLESS,
                required_engine="python-stdlib",
            )
        )
        routes.append(
            ConversionRoute(
                source_ext="mbox",
                target_ext="eml",
                adapter_name=self.name,
                engine_name="python-stdlib",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                required_engine="python-stdlib",
            )
        )
        for src in ("eml", "mbox"):
            for dst in table_targets + ["txt"]:
                req = "pyarrow" if dst == "parquet" else ("openpyxl" if dst == "xlsx" else "python-stdlib")
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                    )
                )
        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if base_inspection is None:
            return None
        ext = (base_inspection.detected_extension or path.suffix).lower().lstrip(".")
        if ext not in (SQLITE_EXTS | {"sql", "vcf", "ics", "eml", "mbox"}):
            return base_inspection
        try:
            info = inspect_database_file(path, ext_override=ext)
            base_inspection.technical_details.update(
                {"tables": info.tables, "row_counts": info.row_counts, "record_count": info.record_count}
            )
            base_inspection.warnings.extend(info.warnings)
        except Exception as exc:
            base_inspection.warnings.append(f"Database/exchange inspection note: {exc}")
        return base_inspection

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        try:
            summary = convert_database_or_exchange(
                source_path,
                target_path,
                work_dir=work_dir,
                source_ext_override=route.source_ext,
                target_ext_override=route.target_ext,
                sheet_name=options.sheet_name,
                pretty=options.pretty,
                encoding=options.encoding,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=summary.engine_used,
                fidelity=route.fidelity,
                warnings=summary.warnings,
                metadata={"record_count": summary.record_count, "tables": summary.tables},
            )
        except Exception as exc:
            return _build_error_result(source_path, route, exc)


# ---------------------------------------------------------------------------
# 4. Fonts Adapter
# ---------------------------------------------------------------------------

_FONT_SPECS: list[tuple[str, str, tuple[str, ...]]] = [
    ("ttf", "TrueType Font", ("font/ttf",)),
    ("otf", "OpenType Font (CFF)", ("font/otf",)),
    ("woff", "Web Open Font Format 1.0", ("font/woff",)),
    ("woff2", "Web Open Font Format 2.0", ("font/woff2",)),
    ("pfa", "PostScript Type 1 ASCII (PFA)", ("application/x-font-type1",)),
    ("pfb", "PostScript Type 1 Binary (PFB)", ("application/x-font-type1",)),
    ("bdf", "Glyph Bitmap Distribution Format (BDF)", ("application/x-font-bdf",)),
    ("pcf", "X11 Portable Compiled Font (PCF)", ("application/x-font-pcf",)),
    ("afm", "Adobe Font Metrics (AFM)", ("application/x-font-afm",)),
    # Note: `pfm` FormatSpec is owned by `raster_images`; FontAdapter still registers AFM/SFNT -> PFM routes.
    ("eot", "Embedded OpenType (EOT)", ("application/vnd.ms-fontobject",)),
]


class FontAdapter(BaseAdapter):
    name = "fonts"
    display_name = "Font Conversion Engine"
    description = "Converts TTF, OTF, WOFF, WOFF2, EOT, PFA, PFB, BDF, PCF, AFM, PFM with fsType license inspection."
    supported_categories = (FormatCategory.FONT,)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=label,
                category=FormatCategory.FONT,
                mime_types=mimes,
                can_read=True,
                can_write=True,
                supports_fonts=True,
                lossless_capable=(ext in SFNT_EXTS | TYPE1_EXTS | BITMAP_EXTS),
                capabilities=("cmap", "outlines", "fvar", "fsType_check") if ext in SFNT_EXTS else ("metrics_or_bitmap",),
            )
            for ext, label, mimes in _FONT_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        # SFNT <-> SFNT
        for src in sorted(SFNT_EXTS):
            for dst in sorted(SFNT_EXTS):
                if src == dst:
                    continue
                same_outline = not ((src == "ttf" and dst == "otf") or (src == "otf" and dst == "ttf"))
                fidelity = FidelityLevel.LOSSLESS if same_outline else FidelityLevel.HIGH_FIDELITY
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="fontTools",
                        fidelity=fidelity,
                        required_engine="fonttools",
                        preserves=("glyph coverage", "cmap", "metadata", "outlines"),
                        supports_objectives=(ConversionObjective.SMALLEST_LOSSLESS, ConversionObjective.WEB_READY),
                    )
                )

        # Type 1 PFA <-> PFB and -> SFNT
        routes.append(
            ConversionRoute(
                source_ext="pfa",
                target_ext="pfb",
                adapter_name=self.name,
                engine_name="fontTools",
                fidelity=FidelityLevel.LOSSLESS,
                required_engine="fonttools",
            )
        )
        routes.append(
            ConversionRoute(
                source_ext="pfb",
                target_ext="pfa",
                adapter_name=self.name,
                engine_name="fontTools",
                fidelity=FidelityLevel.LOSSLESS,
                required_engine="fonttools",
            )
        )
        for src in sorted(TYPE1_EXTS):
            for dst in sorted(SFNT_EXTS):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="fontTools",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine="fonttools",
                    )
                )

        # Bitmap BDF <-> PCF and <-> SFNT
        routes.append(
            ConversionRoute(
                source_ext="bdf",
                target_ext="pcf",
                adapter_name=self.name,
                engine_name="python-stdlib",
                fidelity=FidelityLevel.LOSSLESS,
                required_engine="python-stdlib",
            )
        )
        routes.append(
            ConversionRoute(
                source_ext="pcf",
                target_ext="bdf",
                adapter_name=self.name,
                engine_name="python-stdlib",
                fidelity=FidelityLevel.LOSSLESS,
                required_engine="python-stdlib",
            )
        )
        for src in sorted(BITMAP_EXTS):
            for dst in sorted(SFNT_EXTS):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="fontTools",
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine="fonttools",
                    )
                )
        for src in sorted(SFNT_EXTS):
            for dst in sorted(BITMAP_EXTS):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="fontTools+Pillow",
                        fidelity=FidelityLevel.LOSSY,
                        required_engine="pillow",
                        drops=("scalable vector outlines (rasterized to bitmap)",),
                    )
                )

        # Metrics AFM <-> PFM and SFNT/Type1 -> AFM/PFM
        routes.append(
            ConversionRoute(
                source_ext="afm",
                target_ext="pfm",
                adapter_name=self.name,
                engine_name="fontTools",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                required_engine="fonttools",
            )
        )
        routes.append(
            ConversionRoute(
                source_ext="pfm",
                target_ext="afm",
                adapter_name=self.name,
                engine_name="fontTools",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                required_engine="fonttools",
            )
        )
        for src in sorted(SFNT_EXTS | TYPE1_EXTS):
            for dst in sorted(METRICS_EXTS):
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="fontTools",
                        fidelity=FidelityLevel.PARTIAL,
                        required_engine="fonttools",
                        preserves=("character widths", "kerning pairs", "metrics"),
                        drops=("glyph outlines (metrics file only)",),
                    )
                )
        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if base_inspection is None:
            return None
        ext = (base_inspection.detected_extension or path.suffix).lower().lstrip(".")
        if ext not in ALL_FONT_EXTS:
            return base_inspection
        # Guard `.pfm` ambiguity: only inspect as font if header matches Windows PFM version, not Portable FloatMap (`PF`/`Pf`)
        if ext == "pfm":
            try:
                head = path.read_bytes()[:4]
                if head[:2] in (b"PF", b"Pf"):
                    return base_inspection
            except OSError:
                return base_inspection
        try:
            info = inspect_font(path, ext_override=ext)
            base_inspection.metadata.update(info.metadata)
            if info.full_name or info.family_name:
                base_inspection.fonts = [
                    FontInfo(
                        name=info.full_name or info.family_name,
                        embedded=True,
                        installed=False,
                        style=info.subfamily_name,
                        license_fs_type=info.fs_type,
                    )
                ]
            base_inspection.technical_details.update(
                {
                    "outline_format": info.outline_format,
                    "glyph_count": info.glyph_count,
                    "cmap_codepoint_count": info.cmap_codepoint_count,
                    "units_per_em": info.units_per_em,
                    "variation_axes": info.variation_axes,
                    "fs_type": info.fs_type,
                    "fs_type_flags": info.fs_type_flags,
                }
            )
            base_inspection.warnings.extend(info.warnings)
        except Exception as exc:
            base_inspection.warnings.append(f"Font inspection note: {exc}")
        return base_inspection

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        try:
            summary = convert_font(
                source_path,
                target_path,
                work_dir=work_dir,
                source_ext_override=route.source_ext,
                target_ext_override=route.target_ext,
                use_zopfli=(options.objective == ConversionObjective.SMALLEST_LOSSLESS),
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=summary.engine_used,
                fidelity=route.fidelity,
                warnings=summary.warnings,
                metadata={
                    "glyph_count": summary.glyph_count,
                    "cmap_count": summary.cmap_count,
                    "variation_axes": summary.variation_axes,
                    "fs_type": summary.fs_type,
                },
            )
        except Exception as exc:
            return _build_error_result(source_path, route, exc)


# ---------------------------------------------------------------------------
# 5. 3D, CAD & GIS Adapter
# ---------------------------------------------------------------------------

_CAD_3D_GIS_SPECS: list[tuple[str, str, FormatCategory, tuple[str, ...]]] = [
    # Note: `stl` (owned by subtitles) and `pcd` (owned by raster_images) FormatSpecs already exist;
    # Cad3DGisAdapter registers all 3D mesh/point-cloud ConversionRoutes for them without duplicate FormatSpec.
    ("obj", "Wavefront OBJ Mesh", FormatCategory.CAD_3D, ("model/obj",)),
    ("3mf", "3D Manufacturing Format (3MF)", FormatCategory.CAD_3D, ("model/3mf",)),
    ("glb", "Binary glTF 2.0", FormatCategory.CAD_3D, ("model/gltf-binary",)),
    ("gltf", "glTF 2.0 JSON", FormatCategory.CAD_3D, ("model/gltf+json",)),
    ("ply", "Polygon File Format (PLY)", FormatCategory.CAD_3D, ("application/octet-stream",)),
    ("off", "Object File Format (OFF)", FormatCategory.CAD_3D, ("text/plain",)),
    ("dae", "COLLADA 3D Asset (DAE)", FormatCategory.CAD_3D, ("model/vnd.collada+xml",)),
    ("xyz", "XYZ Point Cloud", FormatCategory.CAD_3D, ("text/plain",)),
    ("pts", "Leica PTS Point Cloud", FormatCategory.CAD_3D, ("text/plain",)),
    ("dxf", "AutoCAD Drawing Exchange (DXF)", FormatCategory.CAD_3D, ("image/vnd.dxf",)),
    ("geojson", "GeoJSON FeatureCollection", FormatCategory.GIS, ("application/geo+json",)),
    ("kml", "Keyhole Markup Language (KML)", FormatCategory.GIS, ("application/vnd.google-earth.kml+xml",)),
    ("kmz", "Compressed KML (KMZ)", FormatCategory.GIS, ("application/vnd.google-earth.kmz",)),
    ("gpx", "GPS Exchange Format (GPX)", FormatCategory.GIS, ("application/gpx+xml",)),
    ("wkt", "Well-Known Text Geometry (WKT)", FormatCategory.GIS, ("text/plain",)),
    ("wkb", "Well-Known Binary Geometry (WKB)", FormatCategory.GIS, ("application/octet-stream",)),
    ("gpkg", "OGC GeoPackage (GPKG)", FormatCategory.GIS, ("application/geopackage+sqlite3",)),
    ("shp", "ESRI Shapefile (SHP)", FormatCategory.GIS, ("application/octet-stream",)),
]


class Cad3DGisAdapter(BaseAdapter):
    name = "cad_3d_gis"
    display_name = "3D Mesh, Point Cloud, CAD & GIS Engine"
    description = "Converts 3D meshes, point clouds, DXF CAD drawings, and GIS vector formats."
    supported_categories = (FormatCategory.CAD_3D, FormatCategory.GIS)

    def get_formats(self) -> list[FormatSpec]:
        return [
            FormatSpec(
                extension=ext,
                name=label,
                category=cat,
                mime_types=mimes,
                can_read=True,
                can_write=True,
                lossless_capable=(ext not in {"wkt", "wkb"}),
                capabilities=("mesh_geometry",) if ext in MESH_EXTS else (
                    ("point_cloud",) if ext in POINTCLOUD_EXTS else ("cad_entities",) if ext == "dxf" else ("gis_features",)
                ),
            )
            for ext, label, cat, mimes in _CAD_3D_GIS_SPECS
        ]

    def get_routes(self) -> list[ConversionRoute]:
        routes: list[ConversionRoute] = []
        meshes = sorted(MESH_EXTS)
        pcs = sorted(POINTCLOUD_EXTS)
        gis = sorted(GIS_EXTS)

        # Mesh <-> Mesh
        for src in meshes:
            for dst in meshes:
                if src == dst:
                    continue
                req = "lxml" if (src == "dae" or dst == "dae") else "trimesh"
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=FidelityLevel.HIGH_FIDELITY,
                        required_engine=req,
                        preserves=("vertices", "faces", "bounding_box"),
                    )
                )

        # Point Cloud <-> Point Cloud + PLY + Mesh
        for src in pcs:
            for dst in pcs + ["ply", "stl", "obj", "glb", "gltf", "off", "3mf"]:
                if src == dst:
                    continue
                is_hull = dst not in pcs and dst != "ply"
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="trimesh",
                        fidelity=FidelityLevel.LOSSY if is_hull else FidelityLevel.LOSSLESS,
                        required_engine="trimesh",
                        notes="Point cloud converted to convex-hull surface mesh." if is_hull else "",
                    )
                )
        for src in meshes:
            for dst in pcs:
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name="trimesh",
                        fidelity=FidelityLevel.LOSSY,
                        required_engine="trimesh",
                        drops=("mesh faces/topology (vertices only)",),
                    )
                )

        # DXF <-> SVG / PDF / Meshes / GIS
        routes.append(
            ConversionRoute(
                source_ext="dxf",
                target_ext="svg",
                adapter_name=self.name,
                engine_name="ezdxf",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                required_engine="ezdxf",
            )
        )
        routes.append(
            ConversionRoute(
                source_ext="dxf",
                target_ext="pdf",
                adapter_name=self.name,
                engine_name="ezdxf+pymupdf",
                fidelity=FidelityLevel.HIGH_FIDELITY,
                required_engine="pymupdf",
            )
        )
        for m_ext in meshes:
            routes.append(
                ConversionRoute(
                    source_ext="dxf",
                    target_ext=m_ext,
                    adapter_name=self.name,
                    engine_name="ezdxf+trimesh",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    required_engine="ezdxf",
                )
            )
            routes.append(
                ConversionRoute(
                    source_ext=m_ext,
                    target_ext="dxf",
                    adapter_name=self.name,
                    engine_name="ezdxf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    required_engine="ezdxf",
                )
            )
        for g_ext in gis:
            routes.append(
                ConversionRoute(
                    source_ext="dxf",
                    target_ext=g_ext,
                    adapter_name=self.name,
                    engine_name="ezdxf+shapely",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    required_engine="ezdxf",
                )
            )
            routes.append(
                ConversionRoute(
                    source_ext=g_ext,
                    target_ext="dxf",
                    adapter_name=self.name,
                    engine_name="ezdxf",
                    fidelity=FidelityLevel.HIGH_FIDELITY,
                    required_engine="ezdxf",
                )
            )

        # GIS <-> GIS + JSON
        for src in gis:
            for dst in gis + ["json"]:
                if src == dst:
                    continue
                req = "pyshp" if (src == "shp" or dst == "shp") else "shapely"
                fid = FidelityLevel.LOSSY if dst in {"wkt", "wkb"} else FidelityLevel.HIGH_FIDELITY
                routes.append(
                    ConversionRoute(
                        source_ext=src,
                        target_ext=dst,
                        adapter_name=self.name,
                        engine_name=req,
                        fidelity=fid,
                        required_engine=req,
                        drops=("attributes and CRS metadata",) if dst in {"wkt", "wkb"} else (),
                    )
                )
        return routes

    def inspect(self, path: Path, base_inspection: FileInspection | None = None) -> FileInspection | None:
        if base_inspection is None:
            return None
        ext = (base_inspection.detected_extension or path.suffix).lower().lstrip(".")
        if ext not in (MESH_EXTS | POINTCLOUD_EXTS | CAD_EXTS | GIS_EXTS):
            return base_inspection
        if ext == "stl" and base_inspection.category == FormatCategory.SUBTITLE:
            return base_inspection
        if ext == "pcd":
            try:
                head = path.read_bytes()[:64]
                if b"PCD" not in head and b"FIELDS" not in head:
                    return base_inspection
            except OSError:
                return base_inspection
        try:
            info = inspect_cad_3d_gis(path, ext_override=ext)
            base_inspection.geometry_stats = {
                "kind": info.kind,
                "vertex_count": info.vertex_count,
                "face_count": info.face_count,
                "bounds_min": info.bounds_min,
                "bounds_max": info.bounds_max,
                "extents": info.extents,
                "is_watertight": info.is_watertight,
                "volume": info.volume,
                "entity_count": info.entity_count,
                "layers": info.layers,
                "feature_count": info.feature_count,
                "geometry_types": info.geometry_types,
                "crs": info.crs,
            }
            base_inspection.warnings.extend(info.warnings)
        except Exception as exc:
            base_inspection.warnings.append(f"3D/CAD/GIS inspection note: {exc}")
        return base_inspection

    def convert(
        self,
        source_path: Path,
        target_path: Path,
        route: ConversionRoute,
        options: ConversionOptions,
        work_dir: Path,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConversionResult:
        try:
            summary = convert_cad_3d_gis(
                source_path,
                target_path,
                work_dir=work_dir,
                source_ext_override=route.source_ext,
                target_ext_override=route.target_ext,
                scale_factor=options.scale_factor,
                reorient_normals=options.reorient_normals,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            return ConversionResult(
                success=True,
                status=ConversionStatus.COMPLETED,
                source_path=source_path,
                output_path=target_path,
                additional_outputs=summary.additional_outputs,
                source_ext=route.source_ext,
                target_ext=route.target_ext,
                adapter_name=self.name,
                engine_name=summary.engine_used,
                fidelity=route.fidelity,
                warnings=summary.warnings,
                metadata={
                    "vertex_count": summary.vertex_count,
                    "face_count": summary.face_count,
                    "feature_count": summary.feature_count,
                },
            )
        except Exception as exc:
            return _build_error_result(source_path, route, exc)
