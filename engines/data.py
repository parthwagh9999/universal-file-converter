"""Structured data, columnar, scientific, statistical, notebook, and pickle-inspection engine.

Security guarantees:
- XML parsed strictly via `security.dangerous_files.parse_xml_safely` (XXE/DTD blocked).
- YAML scanned for `!!python/*` tags and loaded strictly via `yaml.safe_load`.
- Pickle files are NEVER deserialized (`pickle.load` is never called); inspection uses
  `pickletools.genops` + `security.dangerous_files.inspect_dangerous_bytes` only.
- Source files are strictly read-only; outputs are written via temp paths inside `work_dir`.
"""

from __future__ import annotations

import configparser
import csv
import html
import io
import json
import os
import pickletools
import re
import shutil
import threading
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import chardet
import lxml.etree as LET
import openpyxl
import pandas as pd
import toml
import tomli_w
import yaml

from security.dangerous_files import (
    UntrustedSerializationError,
    inspect_dangerous_bytes,
    parse_xml_safely,
)
from security.validation import sanitize_filename, validate_input_file, validate_output_path

try:
    import pyarrow as pa
    import pyarrow.feather as pa_feather
    import pyarrow.ipc as pa_ipc
    import pyarrow.orc as pa_orc
    import pyarrow.parquet as pa_parquet
except ImportError:  # pragma: no cover
    pa = None  # type: ignore[assignment]
    pa_feather = None  # type: ignore[assignment]
    pa_ipc = None  # type: ignore[assignment]
    pa_orc = None  # type: ignore[assignment]
    pa_parquet = None  # type: ignore[assignment]

try:
    import fastavro
except ImportError:  # pragma: no cover
    fastavro = None  # type: ignore[assignment]

try:
    import h5py
except ImportError:  # pragma: no cover
    h5py = None  # type: ignore[assignment]

try:
    import netCDF4
except ImportError:  # pragma: no cover
    netCDF4 = None  # type: ignore[assignment]

try:
    import pyreadstat
except ImportError:  # pragma: no cover
    pyreadstat = None  # type: ignore[assignment]

try:
    import nbformat
except ImportError:  # pragma: no cover
    nbformat = None  # type: ignore[assignment]

try:
    import numpy as np
    import scipy.io as scipy_io
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]
    scipy_io = None  # type: ignore[assignment]

try:
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer
except ImportError:  # pragma: no cover
    SimpleDocTemplate = None  # type: ignore[assignment]


ProgressCB = Callable[[float, str], None]

CONFIG_EXTS: frozenset[str] = frozenset(
    {"json", "yaml", "toml", "ini", "cfg", "conf", "properties", "xml"}
)
TABULAR_EXTS: frozenset[str] = frozenset(
    {
        "jsonl",
        "ndjson",
        "csv",
        "tsv",
        "xlsx",
        "parquet",
        "feather",
        "arrow",
        "avro",
        "orc",
        "sav",
        "dta",
        "sas7bdat",
        "xpt",
    }
)
SCIENTIFIC_EXTS: frozenset[str] = frozenset({"mat", "hdf5", "netcdf"})
NOTEBOOK_EXTS: frozenset[str] = frozenset({"ipynb"})
PICKLE_EXTS: frozenset[str] = frozenset({"pickle"})


@dataclass
class DataInspectionInfo:
    """Inspection summary for structured/tabular/scientific/notebook/pickle files."""

    ext: str
    row_count: int | None = None
    column_count: int | None = None
    columns: list[str] = field(default_factory=list)
    keys_or_groups: list[str] = field(default_factory=list)
    encoding: str = "utf-8"
    warnings: list[str] = field(default_factory=list)
    dangerous_summary: list[str] = field(default_factory=list)


@dataclass
class DataConversionSummary:
    """Summary returned by `convert_data`."""

    source_ext: str
    target_ext: str
    engine_used: str
    row_count: int | None = None
    column_count: int | None = None
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Data conversion cancelled by user.")


def _detect_encoding(raw: bytes, default: str = "utf-8") -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    det = chardet.detect(raw[:65536])
    enc = det.get("encoding")
    conf = det.get("confidence") or 0.0
    if enc and conf >= 0.6:
        return enc
    return default


def _read_text_safe(path: Path, encoding: str = "utf-8") -> tuple[str, str]:
    raw = path.read_bytes()
    enc = encoding or _detect_encoding(raw)
    try:
        return raw.decode(enc), enc
    except UnicodeDecodeError:
        detected = _detect_encoding(raw, default="latin-1")
        return raw.decode(detected, errors="replace"), detected


def _to_json_safe(obj: Any) -> Any:
    """Recursively convert numpy/pandas/bytes/set objects into JSON-serializable Python values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        if isinstance(obj, float) and (obj != obj):  # NaN
            return None
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, Path):
        return str(obj)
    if np is not None and isinstance(obj, np.generic):
        return _to_json_safe(obj.item())
    if np is not None and isinstance(obj, np.ndarray):
        return [_to_json_safe(x) for x in obj.tolist()]
    if isinstance(obj, (list, tuple, set)):
        return [_to_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:
            pass
    if pd.isna(obj):
        return None
    return str(obj)


# ---------------------------------------------------------------------------
# Properties / INI / XML helpers
# ---------------------------------------------------------------------------

_PROP_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _parse_properties(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].lstrip()
        idx += 1
        if not line or line.startswith(("#", "!")):
            continue
        while line.endswith("\\") and idx < len(lines):
            # Count trailing backslashes; odd number means continuation
            bs = len(line) - len(line.rstrip("\\"))
            if bs % 2 == 1:
                line = line[:-1] + lines[idx].lstrip()
                idx += 1
            else:
                break
        sep_idx = -1
        escaped = False
        for pos, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch in ("=", ":"):
                sep_idx = pos
                break
        if sep_idx == -1:
            parts = line.split(None, 1)
            key = parts[0]
            val = parts[1] if len(parts) > 1 else ""
        else:
            key = line[:sep_idx].strip()
            val = line[sep_idx + 1 :].lstrip()

        def _unescape(s: str) -> str:
            s = _PROP_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
            return (
                s.replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t")
                .replace("\\\\", "\\")
                .replace("\\=", "=")
                .replace("\\:", ":")
            )

        result[_unescape(key)] = _unescape(val)
    return result


def _write_properties(data: Any) -> str:
    flat: dict[str, Any] = {}

    def _flatten(prefix: str, val: Any) -> None:
        if isinstance(val, dict):
            for k, v in val.items():
                nxt = f"{prefix}.{k}" if prefix else str(k)
                _flatten(nxt, v)
        elif isinstance(val, list):
            for i, v in enumerate(val):
                nxt = f"{prefix}.{i}" if prefix else str(i)
                _flatten(nxt, v)
        else:
            flat[prefix or "value"] = val

    _flatten("", data)
    lines = []
    for k, v in flat.items():
        ks = str(k).replace("\\", "\\\\").replace("=", "\\=").replace(":", "\\:")
        vs = "" if v is None else str(v).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        lines.append(f"{ks}={vs}")
    return "\n".join(lines) + ("\n" if lines else "")


def _parse_ini(text: str) -> dict[str, Any]:
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # preserve case
    try:
        cp.read_string(text)
    except configparser.MissingSectionHeaderError:
        cp.read_string("[DEFAULT]\n" + text)
    out: dict[str, Any] = {}
    if cp.defaults():
        out["DEFAULT"] = dict(cp.defaults())
    for sec in cp.sections():
        out[sec] = {k: v for k, v in cp.items(sec) if k not in cp.defaults() or cp[sec][k] != cp.defaults().get(k)}
    return out


def _write_ini(data: Any) -> str:
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    if isinstance(data, dict):
        has_sections = any(isinstance(v, dict) for v in data.values())
        if has_sections:
            for sec, val in data.items():
                if isinstance(val, dict):
                    if sec == "DEFAULT":
                        for k, v in val.items():
                            cp["DEFAULT"][str(k)] = "" if v is None else str(v)
                    else:
                        cp[str(sec)] = {str(k): ("" if v is None else str(v)) for k, v in val.items()}
                else:
                    cp["DEFAULT"][str(sec)] = "" if val is None else str(val)
        else:
            cp["DEFAULT"] = {str(k): ("" if v is None else str(v)) for k, v in data.items()}
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            sec = f"item_{idx}"
            if isinstance(item, dict):
                cp[sec] = {str(k): ("" if v is None else str(v)) for k, v in item.items()}
            else:
                cp["DEFAULT"][sec] = str(item)
    else:
        cp["DEFAULT"]["value"] = str(data)
    buf = io.StringIO()
    cp.write(buf)
    return buf.getvalue()


def _elem_to_dict(elem: ET.Element) -> Any:
    children = list(elem)
    text = (elem.text or "").strip()
    if not children and not elem.attrib:
        return text
    node: dict[str, Any] = {}
    if elem.attrib:
        node["@attributes"] = dict(elem.attrib)
    if children:
        grouped: dict[str, list[Any]] = {}
        for child in children:
            tag = child.tag.rsplit("}", 1)[-1]
            grouped.setdefault(tag, []).append(_elem_to_dict(child))
        for tag, items in grouped.items():
            node[tag] = items[0] if len(items) == 1 else items
    if text:
        node["#text"] = text
    return node


def _dict_to_xml_bytes(data: Any, root_tag: str = "root") -> bytes:
    def _safe_tag(name: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))
        if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == "_"):
            cleaned = f"item_{cleaned}"
        return cleaned

    def _build(parent: LET._Element, value: Any) -> None:
        if isinstance(value, dict):
            attrs = value.get("@attributes")
            if isinstance(attrs, dict):
                for ak, av in attrs.items():
                    parent.set(_safe_tag(ak), str(av))
            for k, v in value.items():
                if k == "@attributes":
                    continue
                if k == "#text":
                    parent.text = str(v)
                    continue
                tag = _safe_tag(k)
                if isinstance(v, list):
                    for item in v:
                        child = LET.SubElement(parent, tag)
                        _build(child, item)
                else:
                    child = LET.SubElement(parent, tag)
                    _build(child, v)
        elif isinstance(value, list):
            for item in value:
                child = LET.SubElement(parent, "row")
                _build(child, item)
        elif value is not None:
            parent.text = str(value)

    if isinstance(data, dict) and len(data) == 1 and not any(k in data for k in ("@attributes", "#text")):
        only_key = next(iter(data))
        root = LET.Element(_safe_tag(only_key))
        _build(root, data[only_key])
    else:
        root = LET.Element(_safe_tag(root_tag))
        _build(root, data)
    return LET.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)


# ---------------------------------------------------------------------------
# Pickle static inspection (NEVER executes pickle.load)
# ---------------------------------------------------------------------------

def inspect_pickle_safely(path: Path) -> dict[str, Any]:
    """Disassemble and inspect a pickle file via `pickletools` without ever deserializing it."""
    raw = path.read_bytes()
    report = inspect_dangerous_bytes(raw, filename=path.name, file_path=path, raise_on_dangerous=False)

    opcodes: list[dict[str, Any]] = []
    opcode_counts: dict[str, int] = {}
    referenced_globals: list[str] = []
    protocols_seen: set[int] = set()
    string_literals: list[str] = []
    string_stack: list[str] = []
    parse_error: str | None = None

    try:
        for idx, (op, arg, pos) in enumerate(pickletools.genops(raw)):
            opcode_counts[op.name] = opcode_counts.get(op.name, 0) + 1
            if op.name == "PROTO" and isinstance(arg, int):
                protocols_seen.add(arg)
            if op.name in {
                "UNICODE",
                "BINUNICODE",
                "SHORT_BINUNICODE",
                "BINUNICODE8",
                "STRING",
                "BINSTRING",
                "SHORT_BINSTRING",
            } and isinstance(arg, str):
                string_stack.append(arg)
                if len(string_literals) < 200:
                    string_literals.append(arg)
                if len(string_stack) > 64:
                    string_stack.pop(0)
            elif op.name == "STACK_GLOBAL" and len(string_stack) >= 2:
                attr = string_stack.pop()
                mod = string_stack.pop()
                referenced_globals.append(f"{mod}.{attr}")
            elif op.name in {"GLOBAL", "INST"} and isinstance(arg, str):
                referenced_globals.append(arg.replace(" ", "."))

            if idx < 500:
                opcodes.append({"pos": pos, "opcode": op.name, "arg": _to_json_safe(arg)})
    except Exception as exc:
        parse_error = str(exc)

    return {
        "file": path.name,
        "size_bytes": len(raw),
        "read_only_inspection": True,
        "deserialized": False,
        "protocols": sorted(protocols_seen),
        "total_opcodes": sum(opcode_counts.values()),
        "opcode_histogram": opcode_counts,
        "referenced_globals": sorted(set(referenced_globals)),
        "sample_strings": string_literals[:50],
        "security_risk_level": report.risk_level.value,
        "security_findings": [
            {
                "category": f.category,
                "severity": f.severity.value,
                "title": f.title,
                "description": f.description,
            }
            for f in report.findings
        ],
        "opcodes_preview": opcodes[:200],
        "parse_error": parse_error,
    }


# ---------------------------------------------------------------------------
# Generic structured / tabular loaders & writers
# ---------------------------------------------------------------------------

def _structured_to_dataframe(data: Any) -> pd.DataFrame:
    if isinstance(data, pd.DataFrame):
        return data
    if isinstance(data, list):
        if not data:
            return pd.DataFrame()
        if all(isinstance(x, dict) for x in data):
            return pd.DataFrame(data)
        return pd.DataFrame({"value": data})
    if isinstance(data, dict):
        # If dict of equal-length lists, orient='columns'
        if data and all(isinstance(v, list) for v in data.values()):
            lengths = {len(v) for v in data.values()}
            if len(lengths) == 1:
                return pd.DataFrame(data)
        # Flatten key/value or sections
        rows: list[dict[str, Any]] = []
        for k, v in data.items():
            if isinstance(v, dict):
                row = {"section": str(k)}
                row.update({str(sk): _to_json_safe(sv) for sk, sv in v.items()})
                rows.append(row)
            else:
                rows.append({"key": str(k), "value": _to_json_safe(v)})
        return pd.DataFrame(rows)
    return pd.DataFrame([{"value": _to_json_safe(data)}])


def _dataframe_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    records = df.to_dict(orient="records")
    return [_to_json_safe(r) for r in records]


def _infer_avro_schema(df: pd.DataFrame, name: str = "Record") -> dict[str, Any]:
    fields: list[dict[str, Any]] = []
    for col in df.columns:
        safe_col = re.sub(r"[^A-Za-z0-9_]", "_", str(col))
        if not safe_col or safe_col[0].isdigit():
            safe_col = f"col_{safe_col}"
        dtype = df[col].dtype
        if pd.api.types.is_bool_dtype(dtype):
            avro_t: Any = ["null", "boolean"]
        elif pd.api.types.is_integer_dtype(dtype):
            avro_t = ["null", "long"]
        elif pd.api.types.is_float_dtype(dtype):
            avro_t = ["null", "double"]
        else:
            avro_t = ["null", "string"]
        fields.append({"name": safe_col, "type": avro_t, "default": None})
    return {"type": "record", "name": name, "fields": fields}


def _read_hdf5(path: Path) -> dict[str, Any]:
    if h5py is None:
        raise RuntimeError("h5py is required to read HDF5 files.")
    out: dict[str, Any] = {}

    def _visit(grp: Any, target: dict[str, Any]) -> None:
        for key in grp.keys():
            item = grp[key]
            if isinstance(item, h5py.Dataset):
                target[key] = _to_json_safe(item[()])
            elif isinstance(item, h5py.Group):
                sub: dict[str, Any] = {}
                _visit(item, sub)
                target[key] = sub

    with h5py.File(path, "r") as f:
        if f.attrs:
            out["_attrs"] = {str(k): _to_json_safe(v) for k, v in f.attrs.items()}
        _visit(f, out)
    return out


def _write_hdf5(path: Path, data: Any) -> None:
    if h5py is None or np is None:
        raise RuntimeError("h5py and numpy are required to write HDF5 files.")
    with h5py.File(path, "w") as f:
        if isinstance(data, pd.DataFrame):
            grp = f.create_group("table")
            for col in data.columns:
                arr = data[col].to_numpy()
                if arr.dtype == object or str(arr.dtype).startswith("str"):
                    dt = h5py.string_dtype(encoding="utf-8")
                    grp.create_dataset(str(col), data=np.array(["" if v is None else str(v) for v in arr], dtype=object), dtype=dt)
                else:
                    grp.create_dataset(str(col), data=arr)
            return

        def _store(grp: Any, key: str, val: Any) -> None:
            safe_key = str(key).replace("/", "_") or "data"
            if isinstance(val, dict):
                sub = grp.create_group(safe_key)
                for sk, sv in val.items():
                    _store(sub, str(sk), sv)
            elif isinstance(val, list):
                arr = np.array(val)
                if arr.dtype == object:
                    dt = h5py.string_dtype(encoding="utf-8")
                    grp.create_dataset(safe_key, data=np.array([json.dumps(_to_json_safe(x)) for x in val], dtype=object), dtype=dt)
                else:
                    grp.create_dataset(safe_key, data=arr)
            elif isinstance(val, (int, float, bool)):
                grp.create_dataset(safe_key, data=val)
            else:
                dt = h5py.string_dtype(encoding="utf-8")
                grp.create_dataset(safe_key, data=str(val), dtype=dt)

        if isinstance(data, dict):
            for k, v in data.items():
                if k == "_attrs" and isinstance(v, dict):
                    for ak, av in v.items():
                        f.attrs[str(ak)] = _to_json_safe(av)
                else:
                    _store(f, str(k), v)
        else:
            _store(f, "data", data)


def _read_netcdf(path: Path) -> dict[str, Any]:
    if netCDF4 is not None:
        with netCDF4.Dataset(path, "r") as ds:
            out: dict[str, Any] = {
                "_dimensions": {k: len(v) for k, v in ds.dimensions.items()},
                "_attrs": {k: _to_json_safe(ds.getncattr(k)) for k in ds.ncattrs()},
                "variables": {},
            }
            for vname, var in ds.variables.items():
                arr = var[:]
                if hasattr(arr, "filled"):
                    arr = arr.filled(np.nan) if np is not None else arr
                out["variables"][vname] = _to_json_safe(arr)
            return out
    if scipy_io is not None:
        with scipy_io.netcdf_file(str(path), "r", mmap=False) as ds:
            return {
                "_dimensions": dict(ds.dimensions),
                "variables": {k: _to_json_safe(v[:]) for k, v in ds.variables.items()},
            }
    raise RuntimeError("netCDF4 or scipy is required to read NetCDF files.")


def _write_netcdf(path: Path, data: Any) -> None:
    if netCDF4 is None or np is None:
        raise RuntimeError("netCDF4 and numpy are required to write NetCDF files.")
    with netCDF4.Dataset(path, "w", format="NETCDF4") as ds:
        if isinstance(data, pd.DataFrame):
            ds.createDimension("row", len(data))
            for col in data.columns:
                safe_col = re.sub(r"[^A-Za-z0-9_]", "_", str(col)) or "col"
                ser = data[col]
                if pd.api.types.is_numeric_dtype(ser):
                    dtype = "f8" if pd.api.types.is_float_dtype(ser) else "i8"
                    var = ds.createVariable(safe_col, dtype, ("row",))
                    var[:] = ser.fillna(0).to_numpy()
                else:
                    var = ds.createVariable(safe_col, str, ("row",))
                    for i, v in enumerate(ser.astype(str).tolist()):
                        var[i] = v
            return

        vars_dict = data.get("variables", data) if isinstance(data, dict) else {"value": [data]}
        dim_counter = 0
        for vname, raw_vals in vars_dict.items():
            if str(vname).startswith("_"):
                continue
            safe_name = re.sub(r"[^A-Za-z0-9_]", "_", str(vname)) or f"var_{dim_counter}"
            arr = np.asarray(raw_vals if isinstance(raw_vals, list) else [raw_vals])
            if arr.ndim == 0:
                arr = arr.reshape((1,))
            dims = []
            for dsize in arr.shape:
                dname = f"dim_{dim_counter}_{dsize}"
                dim_counter += 1
                if dname not in ds.dimensions:
                    ds.createDimension(dname, int(dsize))
                dims.append(dname)
            if np.issubdtype(arr.dtype, np.number) or arr.dtype == bool:
                dt = "f8" if np.issubdtype(arr.dtype, np.floating) else "i8"
                var = ds.createVariable(safe_name, dt, tuple(dims))
                var[:] = arr.astype(np.float64 if dt == "f8" else np.int64)
            else:
                var = ds.createVariable(safe_name, str, tuple(dims))
                flat = arr.ravel()
                for idx, val in enumerate(flat):
                    var[np.unravel_index(idx, arr.shape)] = str(val)


def _read_mat(path: Path) -> dict[str, Any]:
    if scipy_io is None:
        raise RuntimeError("scipy is required to read MAT files.")
    mat = scipy_io.loadmat(str(path), simplify_cells=True)
    return {k: _to_json_safe(v) for k, v in mat.items() if not k.startswith("__")}


def _write_mat(path: Path, data: Any) -> None:
    if scipy_io is None or np is None:
        raise RuntimeError("scipy and numpy are required to write MAT files.")
    payload: dict[str, Any] = {}
    if isinstance(data, pd.DataFrame):
        for col in data.columns:
            safe_col = re.sub(r"[^A-Za-z0-9_]", "_", str(col))[:31] or "col"
            vals = data[col].to_numpy()
            if vals.dtype == object:
                vals = np.array(["" if v is None else str(v) for v in vals], dtype=object)
            payload[safe_col] = vals
    elif isinstance(data, dict):
        for k, v in data.items():
            safe_k = re.sub(r"[^A-Za-z0-9_]", "_", str(k))[:31] or "var"
            payload[safe_k] = v if v is not None else ""
    else:
        payload["data"] = data if data is not None else ""
    scipy_io.savemat(str(path), payload)


# ---------------------------------------------------------------------------
# Notebook (.ipynb) helpers
# ---------------------------------------------------------------------------

def _read_ipynb(path: Path) -> dict[str, Any]:
    text, _ = _read_text_safe(path)
    if nbformat is not None:
        nb = nbformat.reads(text, as_version=4)
        return dict(nb)
    return json.loads(text)


def _ipynb_to_markdown(nb: dict[str, Any]) -> str:
    parts: list[str] = []
    for cell in nb.get("cells", []):
        ctype = cell.get("cell_type", "code")
        src = cell.get("source", "")
        if isinstance(src, list):
            src = "".join(src)
        if ctype == "markdown":
            parts.append(src.strip())
        elif ctype == "code":
            lang = nb.get("metadata", {}).get("kernelspec", {}).get("language", "python")
            parts.append(f"```{lang}\n{src.rstrip()}\n```")
            outputs = cell.get("outputs", [])
            text_outs: list[str] = []
            for out in outputs:
                if "text" in out:
                    t = out["text"]
                    text_outs.append("".join(t) if isinstance(t, list) else str(t))
                elif "data" in out and "text/plain" in out["data"]:
                    t = out["data"]["text/plain"]
                    text_outs.append("".join(t) if isinstance(t, list) else str(t))
            if text_outs:
                parts.append("```text\n" + "\n".join(text_outs).strip() + "\n```")
        else:
            parts.append(src.strip())
    return "\n\n".join(p for p in parts if p) + "\n"


def _ipynb_to_python(nb: dict[str, Any]) -> str:
    lines: list[str] = ["# %% [notebook]"]
    for cell in nb.get("cells", []):
        ctype = cell.get("cell_type", "code")
        src = cell.get("source", "")
        if isinstance(src, list):
            src = "".join(src)
        if ctype == "markdown":
            lines.append("# %% [markdown]")
            for ln in src.splitlines():
                lines.append(f"# {ln}")
        elif ctype == "code":
            lines.append("# %%")
            lines.append(src.rstrip())
        else:
            lines.append(f"# %% [{ctype}]")
            for ln in src.splitlines():
                lines.append(f"# {ln}")
    return "\n".join(lines) + "\n"


def _ipynb_to_html(nb: dict[str, Any], title: str = "Notebook") -> str:
    body: list[str] = [f"<h1>{html.escape(title)}</h1>"]
    for cell in nb.get("cells", []):
        ctype = cell.get("cell_type", "code")
        src = cell.get("source", "")
        if isinstance(src, list):
            src = "".join(src)
        if ctype == "markdown":
            body.append(f"<div class='cell markdown'><pre>{html.escape(src)}</pre></div>")
        else:
            body.append(f"<div class='cell code'><pre><code>{html.escape(src)}</code></pre></div>")
            for out in cell.get("outputs", []):
                txt = ""
                if "text" in out:
                    t = out["text"]
                    txt = "".join(t) if isinstance(t, list) else str(t)
                elif "data" in out and "text/plain" in out["data"]:
                    t = out["data"]["text/plain"]
                    txt = "".join(t) if isinstance(t, list) else str(t)
                if txt:
                    body.append(f"<div class='output'><pre>{html.escape(txt)}</pre></div>")
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;}"
        ".code{background:#f5f5f5;padding:0.75rem;border-radius:6px;overflow-x:auto;}"
        ".output{background:#eef;padding:0.5rem;margin-top:0.25rem;border-left:3px solid #66a;}"
        "</style></head><body>"
        + "\n".join(body)
        + "</body></html>\n"
    )


def _ipynb_to_pdf(nb: dict[str, Any], target_path: Path, title: str = "Notebook") -> None:
    if SimpleDocTemplate is None:
        raise RuntimeError("reportlab is required to export IPYNB to PDF.")
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(target_path), pagesize=letter, title=title)
    story: list[Any] = [Paragraph(html.escape(title), styles["Title"]), Spacer(1, 12)]
    for cell in nb.get("cells", []):
        ctype = cell.get("cell_type", "code")
        src = cell.get("source", "")
        if isinstance(src, list):
            src = "".join(src)
        if ctype == "markdown":
            story.append(Paragraph(html.escape(src).replace("\n", "<br/>"), styles["Normal"]))
        else:
            story.append(Preformatted(src, styles["Code"]))
        story.append(Spacer(1, 8))
    doc.build(story)


def _script_or_md_to_ipynb(path: Path, ext: str) -> dict[str, Any]:
    text, _ = _read_text_safe(path)
    cells: list[dict[str, Any]] = []
    if ext == "py":
        chunks = re.split(r"(?m)^# %%.*$", text)
        markers = re.findall(r"(?m)^# %%.*$", text)
        if not markers:
            cells.append({"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": text})
        else:
            for idx, chunk in enumerate(chunks):
                if idx == 0 and not chunk.strip():
                    continue
                marker = markers[idx - 1] if idx > 0 else ""
                if "[markdown]" in marker.lower():
                    md_lines = [ln[2:] if ln.startswith("# ") else ln.lstrip("#") for ln in chunk.strip().splitlines()]
                    cells.append({"cell_type": "markdown", "metadata": {}, "source": "\n".join(md_lines)})
                else:
                    if chunk.strip():
                        cells.append({"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": chunk.strip()})
    else:
        # Markdown -> split code fences vs markdown sections
        pattern = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)
        last = 0
        for m in pattern.finditer(text):
            md_part = text[last : m.start()].strip()
            if md_part:
                cells.append({"cell_type": "markdown", "metadata": {}, "source": md_part})
            code_part = m.group(1).strip()
            if code_part:
                cells.append({"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": code_part})
            last = m.end()
        tail = text[last:].strip()
        if tail:
            cells.append({"cell_type": "markdown", "metadata": {}, "source": tail})
    for idx, c in enumerate(cells):
        c.setdefault("id", f"cell_{idx}")
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
        "cells": cells,
    }


# ---------------------------------------------------------------------------
# Unified Reader / Writer
# ---------------------------------------------------------------------------

def _load_source_payload(
    src: Path,
    src_ext: str,
    *,
    encoding: str = "utf-8",
    delimiter: str | None = None,
    sheet_name: str | None = None,
    warnings: list[str],
) -> tuple[Any, str]:
    """Load `src` safely into either a DataFrame or Python dict/list object."""
    if src_ext == "pickle":
        return inspect_pickle_safely(src), "python-stdlib(pickletools)"

    if src_ext == "json":
        text, _ = _read_text_safe(src, encoding)
        return json.loads(text), "python-stdlib"

    if src_ext in {"jsonl", "ndjson"}:
        text, _ = _read_text_safe(src, encoding)
        rows = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
        return pd.DataFrame(rows) if all(isinstance(r, dict) for r in rows) else rows, "python-stdlib"

    if src_ext == "yaml":
        raw = src.read_bytes()
        inspect_dangerous_bytes(raw, filename=src.name, file_path=src, raise_on_dangerous=True)
        text = raw.decode(encoding or _detect_encoding(raw))
        return yaml.safe_load(text), "pyyaml"

    if src_ext == "toml":
        raw = src.read_bytes()
        return tomllib.loads(raw.decode("utf-8")), "python-stdlib(tomllib)"

    if src_ext in {"ini", "cfg", "conf"}:
        text, _ = _read_text_safe(src, encoding)
        return _parse_ini(text), "python-stdlib(configparser)"

    if src_ext == "properties":
        text, _ = _read_text_safe(src, encoding)
        return _parse_properties(text), "python-stdlib"

    if src_ext == "xml":
        raw = src.read_bytes()
        root = parse_xml_safely(raw)
        return {root.tag.rsplit("}", 1)[-1]: _elem_to_dict(root)}, "defusedxml/expat"

    if src_ext in {"csv", "tsv"}:
        sep = delimiter or ("\t" if src_ext == "tsv" else ",")
        text, used_enc = _read_text_safe(src, encoding)
        return pd.read_csv(io.StringIO(text), sep=sep), "pandas"

    if src_ext == "xlsx":
        return pd.read_excel(src, sheet_name=sheet_name or 0, engine="openpyxl"), "openpyxl/pandas"

    if src_ext == "parquet":
        if pa_parquet is None:
            raise RuntimeError("pyarrow is required for Parquet.")
        return pa_parquet.read_table(src).to_pandas(), "pyarrow"

    if src_ext == "feather":
        if pa_feather is None:
            raise RuntimeError("pyarrow is required for Feather.")
        return pa_feather.read_table(src).to_pandas(), "pyarrow"

    if src_ext == "arrow":
        if pa_ipc is None:
            raise RuntimeError("pyarrow is required for Arrow IPC.")
        try:
            with pa_ipc.open_file(src) as reader:
                return reader.read_all().to_pandas(), "pyarrow"
        except Exception:
            with pa_ipc.open_stream(src) as reader:
                return reader.read_all().to_pandas(), "pyarrow"

    if src_ext == "avro":
        if fastavro is None:
            raise RuntimeError("fastavro is required for Avro.")
        with open(src, "rb") as f:
            records = list(fastavro.reader(f))
        return pd.DataFrame(records), "fastavro"

    if src_ext == "orc":
        if pa_orc is None:
            raise RuntimeError("pyarrow.orc is required for ORC.")
        return pa_orc.read_table(src).to_pandas(), "pyarrow"

    if src_ext == "sav":
        if pyreadstat is not None:
            try:
                df, _ = pyreadstat.read_sav(str(src))
                return df, "pyreadstat"
            except Exception:
                pass
        if scipy_io is not None:
            res = scipy_io.readsav(str(src), python_dict=True)
            warnings.append("Loaded IDL .sav file via scipy.io.readsav.")
            return {k: _to_json_safe(v) for k, v in res.items()}, "scipy"
        raise RuntimeError("pyreadstat or scipy is required to read .sav files.")

    if src_ext == "dta":
        if pyreadstat is not None:
            df, _ = pyreadstat.read_dta(str(src))
            return df, "pyreadstat"
        return pd.read_stata(src), "pandas"

    if src_ext == "sas7bdat":
        if pyreadstat is not None:
            df, _ = pyreadstat.read_sas7bdat(str(src))
            return df, "pyreadstat"
        return pd.read_sas(src, format="sas7bdat"), "pandas"

    if src_ext == "xpt":
        if pyreadstat is not None:
            df, _ = pyreadstat.read_xport(str(src))
            return df, "pyreadstat"
        return pd.read_sas(src, format="xport"), "pandas"

    if src_ext == "mat":
        return _read_mat(src), "scipy"

    if src_ext == "hdf5":
        return _read_hdf5(src), "h5py"

    if src_ext == "netcdf":
        return _read_netcdf(src), "netCDF4"

    if src_ext == "ipynb":
        return _read_ipynb(src), "nbformat" if nbformat is not None else "python-stdlib"

    if src_ext in {"py", "md"}:
        return _script_or_md_to_ipynb(src, src_ext), "python-stdlib"

    raise ValueError(f"Unsupported data source format: .{src_ext}")


def _write_target_payload(
    payload: Any,
    target_path: Path,
    src_ext: str,
    dst_ext: str,
    *,
    source_stem: str,
    pretty: bool = True,
    encoding: str = "utf-8",
    delimiter: str | None = None,
    warnings: list[str],
) -> str:
    """Write loaded payload to `target_path` in `dst_ext` format."""
    if src_ext == "pickle":
        if dst_ext == "json":
            target_path.write_text(json.dumps(payload, indent=2 if pretty else None), encoding="utf-8")
            return "python-stdlib(pickletools)"
        if dst_ext == "md":
            lines = [
                f"# Pickle Static Inspection: `{payload.get('file', '')}`",
                "",
                f"- **Deserialized**: `False` (read-only `pickletools` opcode scan)",
                f"- **Protocols**: `{payload.get('protocols')}`",
                f"- **Total Opcodes**: `{payload.get('total_opcodes')}`",
                f"- **Risk Level**: `{payload.get('security_risk_level')}`",
                "",
                "## Referenced Globals",
                *[f"- `{g}`" for g in payload.get("referenced_globals", [])],
                "",
                "## Security Findings",
                *[
                    f"- **[{f['severity'].upper()}]** {f['title']}: {f['description']}"
                    for f in payload.get("security_findings", [])
                ],
            ]
            target_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return "python-stdlib(pickletools)"
        if dst_ext == "txt":
            target_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return "python-stdlib(pickletools)"
        raise ValueError(f"Pickle files can only be safely exported as inspection reports (json/md/txt), not .{dst_ext}.")

    # Notebook conversions
    if src_ext == "ipynb" or dst_ext == "ipynb":
        nb = payload if isinstance(payload, dict) and "cells" in payload else _script_or_md_to_ipynb(target_path, src_ext)
        if dst_ext == "ipynb":
            target_path.write_text(json.dumps(nb, indent=2 if pretty else None), encoding="utf-8")
            return "nbformat" if nbformat is not None else "python-stdlib"
        if dst_ext == "md":
            target_path.write_text(_ipynb_to_markdown(nb), encoding="utf-8")
            return "nbformat" if nbformat is not None else "python-stdlib"
        if dst_ext == "py":
            target_path.write_text(_ipynb_to_python(nb), encoding="utf-8")
            return "nbformat" if nbformat is not None else "python-stdlib"
        if dst_ext == "html":
            target_path.write_text(_ipynb_to_html(nb, title=source_stem), encoding="utf-8")
            return "nbformat" if nbformat is not None else "python-stdlib"
        if dst_ext == "json":
            target_path.write_text(json.dumps(nb, indent=2 if pretty else None), encoding="utf-8")
            return "nbformat" if nbformat is not None else "python-stdlib"
        if dst_ext == "pdf":
            _ipynb_to_pdf(nb, target_path, title=source_stem)
            return "reportlab"

    # Non-tabular / hierarchical formats
    if dst_ext == "json":
        obj = _dataframe_to_records(payload) if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        target_path.write_text(json.dumps(obj, indent=2 if pretty else None, ensure_ascii=False), encoding=encoding)
        return "python-stdlib"

    if dst_ext in {"jsonl", "ndjson"}:
        if isinstance(payload, pd.DataFrame):
            records = _dataframe_to_records(payload)
        elif isinstance(payload, list):
            records = [_to_json_safe(r) for r in payload]
        elif isinstance(payload, dict):
            records = [{"key": k, "value": _to_json_safe(v)} for k, v in payload.items()]
        else:
            records = [{"value": _to_json_safe(payload)}]
        lines = [json.dumps(r, ensure_ascii=False) for r in records]
        target_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding=encoding)
        return "python-stdlib"

    if dst_ext == "yaml":
        obj = _dataframe_to_records(payload) if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        target_path.write_text(yaml.safe_dump(obj, sort_keys=False, allow_unicode=True), encoding=encoding)
        return "pyyaml"

    if dst_ext == "toml":
        obj = {"records": _dataframe_to_records(payload)} if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        if not isinstance(obj, dict):
            obj = {"data": obj}
        # Strip None values because TOML has no null type
        def _strip_none(v: Any) -> Any:
            if isinstance(v, dict):
                return {str(k): _strip_none(val) for k, val in v.items() if val is not None}
            if isinstance(v, list):
                return [_strip_none(x) for x in v if x is not None]
            return v
        cleaned = _strip_none(obj)
        try:
            target_path.write_bytes(tomli_w.dumps(cleaned).encode("utf-8"))
            return "tomli-w"
        except Exception:
            target_path.write_text(toml.dumps(cleaned), encoding="utf-8")
            return "toml"

    if dst_ext in {"ini", "cfg", "conf"}:
        obj = _dataframe_to_records(payload) if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        target_path.write_text(_write_ini(obj), encoding=encoding)
        return "python-stdlib(configparser)"

    if dst_ext == "properties":
        obj = _dataframe_to_records(payload) if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        target_path.write_text(_write_properties(obj), encoding=encoding)
        return "python-stdlib"

    if dst_ext == "xml":
        obj = {"records": {"record": _dataframe_to_records(payload)}} if isinstance(payload, pd.DataFrame) else _to_json_safe(payload)
        target_path.write_bytes(_dict_to_xml_bytes(obj, root_tag=sanitize_filename(source_stem) or "data"))
        return "lxml"

    if dst_ext == "mat":
        _write_mat(target_path, payload)
        return "scipy"

    if dst_ext == "hdf5":
        _write_hdf5(target_path, payload)
        return "h5py"

    if dst_ext == "netcdf":
        _write_netcdf(target_path, payload)
        return "netCDF4"

    # Tabular targets
    df = _structured_to_dataframe(payload)
    if dst_ext == "csv":
        sep = delimiter or ","
        df.to_csv(target_path, index=False, sep=sep, encoding=encoding)
        return "pandas"

    if dst_ext == "tsv":
        df.to_csv(target_path, index=False, sep="\t", encoding=encoding)
        return "pandas"

    if dst_ext == "xlsx":
        df.to_excel(target_path, index=False, engine="openpyxl")
        return "openpyxl/pandas"

    if dst_ext == "parquet":
        if pa_parquet is None or pa is None:
            raise RuntimeError("pyarrow is required to write Parquet.")
        table = pa.Table.from_pandas(df, preserve_index=False)
        pa_parquet.write_table(table, target_path)
        return "pyarrow"

    if dst_ext == "feather":
        if pa_feather is None or pa is None:
            raise RuntimeError("pyarrow is required to write Feather.")
        table = pa.Table.from_pandas(df, preserve_index=False)
        pa_feather.write_feather(table, target_path)
        return "pyarrow"

    if dst_ext == "arrow":
        if pa_ipc is None or pa is None:
            raise RuntimeError("pyarrow is required to write Arrow IPC.")
        table = pa.Table.from_pandas(df, preserve_index=False)
        with pa_ipc.new_file(target_path, table.schema) as writer:
            writer.write_table(table)
        return "pyarrow"

    if dst_ext == "avro":
        if fastavro is None:
            raise RuntimeError("fastavro is required to write Avro.")
        schema = fastavro.parse_schema(_infer_avro_schema(df))
        field_names = [f["name"] for f in schema["fields"]]
        raw_cols = list(df.columns)
        records = []
        for row in _dataframe_to_records(df):
            records.append({fn: row.get(orig) for fn, orig in zip(field_names, raw_cols)})
        with open(target_path, "wb") as f:
            fastavro.writer(f, schema, records)
        return "fastavro"

    if dst_ext == "orc":
        if pa_orc is None or pa is None:
            raise RuntimeError("pyarrow.orc is required to write ORC.")
        table = pa.Table.from_pandas(df, preserve_index=False)
        pa_orc.write_table(table, str(target_path))
        return "pyarrow"

    if dst_ext == "sav":
        if pyreadstat is None:
            raise RuntimeError("pyreadstat is required to write SPSS .sav.")
        pyreadstat.write_sav(df, str(target_path))
        return "pyreadstat"

    if dst_ext == "dta":
        if pyreadstat is not None:
            pyreadstat.write_dta(df, str(target_path))
            return "pyreadstat"
        df.to_stata(str(target_path), write_index=False)
        return "pandas"

    if dst_ext == "sas7bdat":
        if pyreadstat is None:
            raise RuntimeError("pyreadstat is required to write SAS7BDAT.")
        pyreadstat.write_sas7bdat(df, str(target_path))
        return "pyreadstat"

    if dst_ext == "xpt":
        if pyreadstat is None:
            raise RuntimeError("pyreadstat is required to write XPT.")
        pyreadstat.write_xport(df, str(target_path))
        return "pyreadstat"

    if dst_ext == "html":
        html_tbl = df.to_html(index=False, border=1)
        doc = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>{html.escape(source_stem)}</title></head><body>{html_tbl}</body></html>"
        )
        target_path.write_text(doc, encoding=encoding)
        return "pandas"

    if dst_ext == "md":
        cols = [str(c) for c in df.columns]
        lines = [
            "| " + " | ".join(cols) + " |",
            "| " + " | ".join("---" for _ in cols) + " |",
        ]
        for row in _dataframe_to_records(df):
            vals = [str(row.get(c, "")).replace("|", "\\|").replace("\n", " ") for c in df.columns]
            lines.append("| " + " | ".join(vals) + " |")
        target_path.write_text("\n".join(lines) + "\n", encoding=encoding)
        return "pandas"

    if dst_ext == "txt":
        target_path.write_text(df.to_string(index=False) + "\n", encoding=encoding)
        return "pandas"

    raise ValueError(f"Unsupported data target format: .{dst_ext}")


def inspect_data_file(
    source_path: str | Path,
    *,
    ext_override: str | None = None,
) -> DataInspectionInfo:
    """Safely inspect structured/tabular/scientific/notebook/pickle files."""
    src = validate_input_file(source_path, allow_symlinks=False)
    ext = (ext_override or src.suffix).lower().lstrip(".")
    warnings: list[str] = []
    dangerous: list[str] = []

    if ext == "pickle":
        info = inspect_pickle_safely(src)
        for f in info.get("security_findings", []):
            dangerous.append(f"[{f['severity']}] {f['title']}: {f['description']}")
        warnings.append("Pickle files are inspected read-only via pickletools (never deserialized).")
        return DataInspectionInfo(
            ext="pickle",
            keys_or_groups=info.get("referenced_globals", []),
            warnings=warnings,
            dangerous_summary=dangerous,
        )

    payload, _ = _load_source_payload(src, ext, warnings=warnings)
    if isinstance(payload, pd.DataFrame):
        return DataInspectionInfo(
            ext=ext,
            row_count=int(len(payload)),
            column_count=int(len(payload.columns)),
            columns=[str(c) for c in payload.columns],
            warnings=warnings,
        )
    if isinstance(payload, dict):
        return DataInspectionInfo(
            ext=ext,
            keys_or_groups=[str(k) for k in list(payload.keys())[:50]],
            warnings=warnings,
        )
    if isinstance(payload, list):
        return DataInspectionInfo(
            ext=ext,
            row_count=len(payload),
            warnings=warnings,
        )
    return DataInspectionInfo(ext=ext, warnings=warnings)


def convert_data(
    source_path: str | Path,
    target_path: str | Path,
    *,
    work_dir: str | Path,
    source_ext_override: str | None = None,
    target_ext_override: str | None = None,
    encoding: str = "utf-8",
    delimiter: str | None = None,
    sheet_name: str | None = None,
    pretty: bool = True,
    progress_cb: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> DataConversionSummary:
    """Convert structured, columnar, statistical, scientific, notebook, or pickle inspection files."""
    src = validate_input_file(source_path, allow_symlinks=False)
    dst = validate_output_path(target_path, allow_symlinks=False)
    src_ext = (source_ext_override or src.suffix).lower().lstrip(".")
    dst_ext = (target_ext_override or dst.suffix).lower().lstrip(".")

    work_root = Path(os.path.abspath(os.fspath(work_dir)))
    work_root.mkdir(parents=True, exist_ok=True)
    temp_out = work_root / f"out_{sanitize_filename(dst.stem)}.{dst_ext}"

    warnings: list[str] = []
    if progress_cb:
        progress_cb(0.2, f"Reading .{src_ext} safely")
    _check_cancelled(cancel_event)

    payload, read_engine = _load_source_payload(
        src,
        src_ext,
        encoding=encoding,
        delimiter=delimiter,
        sheet_name=sheet_name,
        warnings=warnings,
    )

    _check_cancelled(cancel_event)
    if progress_cb:
        progress_cb(0.6, f"Writing .{dst_ext}")

    write_engine = _write_target_payload(
        payload,
        temp_out,
        src_ext,
        dst_ext,
        source_stem=src.stem,
        pretty=pretty,
        encoding=encoding,
        delimiter=delimiter,
        warnings=warnings,
    )

    _check_cancelled(cancel_event)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_out), str(dst))

    row_count: int | None = None
    col_count: int | None = None
    if isinstance(payload, pd.DataFrame):
        row_count = int(len(payload))
        col_count = int(len(payload.columns))
    elif isinstance(payload, list):
        row_count = len(payload)

    if progress_cb:
        progress_cb(1.0, "Data conversion complete")

    engine_used = write_engine if write_engine == read_engine else f"{read_engine} -> {write_engine}"
    return DataConversionSummary(
        source_ext=src_ext,
        target_ext=dst_ext,
        engine_used=engine_used,
        row_count=row_count,
        column_count=col_count,
        warnings=warnings,
        metadata={"read_engine": read_engine, "write_engine": write_engine},
    )
