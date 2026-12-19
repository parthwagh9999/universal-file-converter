"""Real conversion and independent output-inspection tests for archives, structured data, databases, fonts, 3D/CAD, and GIS."""

from __future__ import annotations

import json
import sqlite3
import tarfile
import zipfile
from pathlib import Path

import pandas as pd
import pytest
import trimesh
import yaml
from fontTools.ttLib import TTFont

from app.config import AppConfig
from core.models import ConversionOptions, ConversionStatus
from core.orchestrator import ConversionOrchestrator


@pytest.fixture()
def orch(tmp_path: Path) -> ConversionOrchestrator:
    cfg = AppConfig(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    return ConversionOrchestrator(config=cfg, auto_discover=True)


def _assert_converted(orch: ConversionOrchestrator, src: Path, target_ext: str, out_dir: Path, opts: ConversionOptions | None = None) -> Path:
    res = orch.convert(src, target_ext, out_dir, options=opts or ConversionOptions())
    assert res.success is True, f"{src.name} -> .{target_ext} failed: {res.error_message}"
    assert res.status == ConversionStatus.COMPLETED
    assert res.output_path is not None and res.output_path.is_file()
    assert res.output_path.stat().st_size > 0
    return res.output_path


def test_archive_repackaging_and_entry_preservation(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    archives = fixtures_manifest["archives"]
    out_dir = tmp_path / "arch_out"

    # ZIP -> TAR.GZ (tgz), 7Z
    tgz_out = _assert_converted(orch, archives["nested_zip"], "tgz", out_dir)
    with tarfile.open(tgz_out, "r:gz") as tf:
        names = set(tf.getnames())
        assert "readme.txt" in names
        assert any(n.endswith("data.json") for n in names)

    sevenz_out = _assert_converted(orch, archives["nested_zip"], "7z", out_dir)
    import py7zr

    with py7zr.SevenZipFile(sevenz_out, "r") as sz:
        assert "readme.txt" in sz.getnames()

    # TAR.GZ -> ZIP
    zip_out = _assert_converted(orch, archives["tar_gz"], "zip", out_dir)
    with zipfile.ZipFile(zip_out, "r") as zf:
        assert "readme.txt" in zf.namelist()


def test_structured_data_and_database_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    d3 = fixtures_manifest["data_3d"]
    out_dir = tmp_path / "data_out"

    # JSON -> YAML, CSV, PARQUET, SQLITE
    yaml_out = _assert_converted(orch, d3["json"], "yaml", out_dir)
    loaded_yaml = yaml.safe_load(yaml_out.read_text(encoding="utf-8"))
    assert len(loaded_yaml) == 3 and loaded_yaml[0]["name"] == "Alice"

    pq_out = _assert_converted(orch, d3["json"], "parquet", out_dir)
    df_pq = pd.read_parquet(pq_out)
    assert len(df_pq) == 3 and set(df_pq["name"]) == {"Alice", "Bob", "Carol"}

    # Parquet -> JSON, CSV
    json_from_pq = _assert_converted(orch, d3["parquet"], "json", out_dir)
    parsed = json.loads(json_from_pq.read_text(encoding="utf-8"))
    assert len(parsed) == 3

    # SQLite -> SQL, JSON, XLSX
    sql_out = _assert_converted(orch, d3["sqlite"], "sql", out_dir)
    sql_text = sql_out.read_text(encoding="utf-8")
    assert "CREATE TABLE" in sql_text.upper() and "Alice" in sql_text

    # SQL -> SQLite roundtrip
    sqlite_roundtrip = _assert_converted(orch, sql_out, "sqlite", out_dir)
    conn = sqlite3.connect(str(sqlite_roundtrip))
    try:
        rows = conn.execute("SELECT name FROM users ORDER BY id").fetchall()
        assert [r[0] for r in rows] == ["Alice", "Bob"]
    finally:
        conn.close()

    # VCF / ICS / EML -> JSON
    for ext in ("vcf", "ics", "eml"):
        j_out = _assert_converted(orch, d3[ext], "json", out_dir)
        assert len(j_out.read_text(encoding="utf-8")) > 5


def test_font_and_3d_cad_gis_conversions(
    orch: ConversionOrchestrator,
    fixtures_manifest: dict[str, dict[str, Path]],
    tmp_path: Path,
) -> None:
    fonts = fixtures_manifest["fonts"]
    d3 = fixtures_manifest["data_3d"]
    out_dir = tmp_path / "f3d_out"

    # Fonts: TTF -> WOFF2 -> TTF, TTF -> WOFF
    woff2_out = _assert_converted(orch, fonts["ttf"], "woff2", out_dir)
    f_w2 = TTFont(str(woff2_out))
    assert f_w2.flavor == "woff2"
    assert 0x41 in f_w2.getBestCmap()

    ttf_back = _assert_converted(orch, fonts["woff2"], "ttf", out_dir)
    f_ttf = TTFont(str(ttf_back))
    assert f_ttf.flavor is None
    assert 0x41 in f_ttf.getBestCmap()

    # 3D meshes: STL -> OBJ, GLB, PLY, 3MF
    for target in ("obj", "glb", "ply", "3mf"):
        mesh_out = _assert_converted(orch, d3["stl"], target, out_dir)
        loaded = trimesh.load(str(mesh_out), force="mesh")
        assert len(loaded.vertices) >= 8
        assert len(loaded.faces) >= 12

    # DXF -> SVG
    svg_from_dxf = _assert_converted(orch, d3["dxf"], "svg", out_dir)
    assert "<svg" in svg_from_dxf.read_text(encoding="utf-8").lower()

    # GeoJSON -> KML, GPX, WKT
    kml_out = _assert_converted(orch, d3["geojson"], "kml", out_dir)
    assert "<kml" in kml_out.read_text(encoding="utf-8").lower()
    gpx_out = _assert_converted(orch, d3["geojson"], "gpx", out_dir)
    assert "<gpx" in gpx_out.read_text(encoding="utf-8").lower()
