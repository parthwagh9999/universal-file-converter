"""3D Mesh, Point Cloud, CAD (DXF), and GIS conversion & inspection engine.

Supports:
- 3D Meshes: STL, OBJ, 3MF, GLB, GLTF (self-contained embedded buffers), PLY, OFF,
  DAE (pure-Python COLLADA 1.4.1 XML via hardened parser)
- Point Clouds: XYZ, PTS, PCD (ASCII/binary PCL v0.7), PLY
- CAD: DXF (via `ezdxf`, with `SVG`/`PDF`/`GeoJSON`/3D mesh export and mesh/GIS -> DXF)
- GIS: GEOJSON, KML, KMZ (via `security.archive_safe` + XXE-safe XML), GPX, WKT, WKB,
  GPKG, SHP (preserving companion `.shx`/`.dbf`/`.prj` files)

Distinguishes tessellated geometric meshes from parametric B-rep CAD formats
(STEP/IGES/FCSTD are only enabled if FreeCAD/OCP/cadquery is installed).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import shutil
import struct
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import ezdxf
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.config import Configuration
from ezdxf.addons.drawing.layout import Page
from ezdxf.addons.drawing.svg import SVGBackend
import geopandas as gpd
import lxml.etree as LET
import numpy as np
import shapely.geometry as sg
import shapely.wkb as swkb
import shapely.wkt as swkt
import trimesh

from security.archive_safe import ArchiveLimits, safe_extract_archive
from security.dangerous_files import parse_xml_safely
from security.validation import sanitize_filename, validate_input_file, validate_output_path

try:
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
except ImportError:  # pragma: no cover
    PyMuPdfBackend = None  # type: ignore[assignment]


ProgressCB = Callable[[float, str], None]

MESH_EXTS: frozenset[str] = frozenset({"stl", "obj", "3mf", "glb", "gltf", "ply", "off", "dae"})
POINTCLOUD_EXTS: frozenset[str] = frozenset({"xyz", "pts", "pcd"})
CAD_EXTS: frozenset[str] = frozenset({"dxf"})
GIS_EXTS: frozenset[str] = frozenset({"geojson", "kml", "kmz", "gpx", "wkt", "wkb", "gpkg", "shp"})

_MATERIAL_CAPABLE_3D: frozenset[str] = frozenset({"obj", "3mf", "glb", "gltf", "dae"})
_GEOM_ONLY_3D: frozenset[str] = frozenset({"stl", "off", "xyz", "pts", "pcd"})


@dataclass
class GeometryInspectionInfo:
    """Geometry / CAD / GIS inspection metadata."""

    ext: str
    kind: str  # "mesh", "point_cloud", "cad", "gis"
    vertex_count: int | None = None
    face_count: int | None = None
    bounds_min: list[float] | None = None
    bounds_max: list[float] | None = None
    extents: list[float] | None = None
    is_watertight: bool | None = None
    volume: float | None = None
    entity_count: int | None = None
    layers: list[str] = field(default_factory=list)
    feature_count: int | None = None
    geometry_types: list[str] = field(default_factory=list)
    crs: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class Cad3DGisConversionSummary:
    """Summary returned by `convert_cad_3d_gis`."""

    source_ext: str
    target_ext: str
    engine_used: str
    vertex_count: int | None = None
    face_count: int | None = None
    feature_count: int | None = None
    additional_outputs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("3D/CAD/GIS conversion cancelled by user.")


# ---------------------------------------------------------------------------
# Pure-Python COLLADA (.dae) reader & writer (XXE-safe)
# ---------------------------------------------------------------------------

def _load_dae_mesh(path: Path) -> trimesh.Trimesh:
    raw = path.read_bytes()
    root = parse_xml_safely(raw)
    ns_uri = ""
    if root.tag.startswith("{"):
        ns_uri = root.tag[1:].split("}", 1)[0]
    ns = {"c": ns_uri} if ns_uri else {}

    def _find_all(parent: ET.Element, tag: str) -> list[ET.Element]:
        if ns_uri:
            return parent.findall(f".//c:{tag}", ns)
        return parent.findall(f".//{tag}")

    def _find(parent: ET.Element, tag: str) -> ET.Element | None:
        if ns_uri:
            return parent.find(f"c:{tag}", ns)
        return parent.find(tag)

    meshes: list[trimesh.Trimesh] = []
    for geom in _find_all(root, "geometry"):
        mesh_el = _find(geom, "mesh")
        if mesh_el is None:
            continue
        sources: dict[str, np.ndarray] = {}
        for src_el in _find_all(mesh_el, "source"):
            sid = src_el.attrib.get("id", "")
            fa = _find(src_el, "float_array")
            if fa is not None and fa.text:
                vals = np.fromstring(fa.text.strip(), sep=" ", dtype=np.float64)
                acc = _find(src_el, "technique_common")
                stride = 3
                if acc is not None:
                    accessor = _find(acc, "accessor")
                    if accessor is not None:
                        stride = int(accessor.attrib.get("stride", "3"))
                if stride > 0 and len(vals) >= stride:
                    sources[sid] = vals.reshape((-1, stride))

        # Map vertices element id -> position source id
        vert_to_src: dict[str, str] = {}
        for verts_el in _find_all(mesh_el, "vertices"):
            vid = verts_el.attrib.get("id", "")
            for inp in _find_all(verts_el, "input"):
                if inp.attrib.get("semantic") == "POSITION":
                    vert_to_src[vid] = inp.attrib.get("source", "").lstrip("#")

        for prim_tag in ("triangles", "polylist"):
            for prim in _find_all(mesh_el, prim_tag):
                inputs = _find_all(prim, "input")
                n_inputs = max((int(i.attrib.get("offset", "0")) for i in inputs), default=0) + 1
                pos_src_id = ""
                pos_offset = 0
                for inp in inputs:
                    sem = inp.attrib.get("semantic", "")
                    if sem == "VERTEX":
                        vref = inp.attrib.get("source", "").lstrip("#")
                        pos_src_id = vert_to_src.get(vref, "")
                        pos_offset = int(inp.attrib.get("offset", "0"))
                        break
                    if sem == "POSITION":
                        pos_src_id = inp.attrib.get("source", "").lstrip("#")
                        pos_offset = int(inp.attrib.get("offset", "0"))
                        break
                if pos_src_id not in sources:
                    continue
                pts = sources[pos_src_id][:, :3]
                p_el = _find(prim, "p")
                if p_el is None or not p_el.text:
                    continue
                idx_arr = np.fromstring(p_el.text.strip(), sep=" ", dtype=np.int64)
                if prim_tag == "triangles":
                    v_indices = idx_arr[pos_offset::n_inputs]
                    if len(v_indices) >= 3:
                        faces = v_indices[: (len(v_indices) // 3) * 3].reshape((-1, 3))
                        meshes.append(trimesh.Trimesh(vertices=pts, faces=faces, process=False))
                else:
                    vcount_el = _find(prim, "vcount")
                    if vcount_el is None or not vcount_el.text:
                        continue
                    vcounts = [int(x) for x in vcount_el.text.strip().split()]
                    tri_faces: list[list[int]] = []
                    cursor = 0
                    for vc in vcounts:
                        poly_verts = [
                            int(idx_arr[cursor + k * n_inputs + pos_offset]) for k in range(vc)
                        ]
                        cursor += vc * n_inputs
                        for k in range(1, vc - 1):
                            tri_faces.append([poly_verts[0], poly_verts[k], poly_verts[k + 1]])
                    if tri_faces:
                        meshes.append(trimesh.Trimesh(vertices=pts, faces=np.array(tri_faces), process=False))

    if not meshes:
        raise ValueError("COLLADA (.dae) file contains no valid triangle/polygon mesh geometry.")
    return meshes[0] if len(meshes) == 1 else trimesh.util.concatenate(meshes)


def _write_dae_mesh(mesh: trimesh.Trimesh, path: Path) -> None:
    ns = "http://www.collada.org/2005/11/COLLADASchema"
    root = LET.Element("COLLADA", nsmap={None: ns}, version="1.4.1")
    asset = LET.SubElement(root, "asset")
    LET.SubElement(asset, "created").text = dt.datetime.now(dt.timezone.utc).isoformat()
    LET.SubElement(asset, "up_axis").text = "Z_UP"

    lib_geom = LET.SubElement(root, "library_geometries")
    geom = LET.SubElement(lib_geom, "geometry", id="mesh-geom", name="mesh")
    mesh_el = LET.SubElement(geom, "mesh")

    verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    pos_src = LET.SubElement(mesh_el, "source", id="mesh-positions")
    fa = LET.SubElement(pos_src, "float_array", id="mesh-positions-array", count=str(verts.size))
    fa.text = " ".join(f"{v:.6g}" for v in verts.ravel())
    tc = LET.SubElement(pos_src, "technique_common")
    acc = LET.SubElement(tc, "accessor", source="#mesh-positions-array", count=str(len(verts)), stride="3")
    for pname in ("X", "Y", "Z"):
        LET.SubElement(acc, "param", name=pname, type="float")

    verts_el = LET.SubElement(mesh_el, "vertices", id="mesh-vertices")
    LET.SubElement(verts_el, "input", semantic="POSITION", source="#mesh-positions")

    tris = LET.SubElement(mesh_el, "triangles", count=str(len(faces)))
    LET.SubElement(tris, "input", semantic="VERTEX", source="#mesh-vertices", offset="0")
    p_el = LET.SubElement(tris, "p")
    p_el.text = " ".join(str(int(i)) for i in faces.ravel())

    lib_scenes = LET.SubElement(root, "library_visual_scenes")
    vscene = LET.SubElement(lib_scenes, "visual_scene", id="Scene", name="Scene")
    node = LET.SubElement(vscene, "node", id="mesh-node", name="mesh")
    LET.SubElement(node, "instance_geometry", url="#mesh-geom")
    scene = LET.SubElement(root, "scene")
    LET.SubElement(scene, "instance_visual_scene", url="#Scene")

    path.write_bytes(LET.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True))


# ---------------------------------------------------------------------------
# Point Cloud (XYZ, PTS, PCD) readers & writers
# ---------------------------------------------------------------------------

def _load_point_cloud(path: Path, ext: str) -> trimesh.PointCloud:
    if ext == "xyz":
        rows: list[list[float]] = []
        colors: list[list[int]] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split()
            if len(parts) >= 3:
                rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
                if len(parts) >= 6:
                    colors.append([int(float(parts[3])), int(float(parts[4])), int(float(parts[5])), 255])
        pts = np.array(rows, dtype=np.float64) if rows else np.zeros((0, 3))
        col_arr = np.array(colors, dtype=np.uint8) if len(colors) == len(rows) and colors else None
        return trimesh.PointCloud(pts, colors=col_arr)

    if ext == "pts":
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        start_idx = 1 if (lines and len(lines[0].split()) == 1 and lines[0].isdigit()) else 0
        rows = []
        colors = []
        for ln in lines[start_idx:]:
            parts = ln.split()
            if len(parts) >= 3:
                rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
                if len(parts) >= 7:
                    colors.append([int(float(parts[4])), int(float(parts[5])), int(float(parts[6])), 255])
        pts = np.array(rows, dtype=np.float64) if rows else np.zeros((0, 3))
        col_arr = np.array(colors, dtype=np.uint8) if len(colors) == len(rows) and colors else None
        return trimesh.PointCloud(pts, colors=col_arr)

    if ext == "pcd":
        raw = path.read_bytes()
        header_end = raw.find(b"\nDATA ")
        if header_end == -1:
            raise ValueError("Invalid PCD file: missing DATA header.")
        next_nl = raw.find(b"\n", header_end + 1)
        if next_nl == -1:
            next_nl = len(raw)
        header_txt = raw[:next_nl].decode("ascii", errors="replace")
        body = raw[next_nl + 1 :]
        fields: list[str] = []
        sizes: list[int] = []
        types: list[str] = []
        points_n = 0
        data_mode = "ascii"
        for ln in header_txt.splitlines():
            parts = ln.strip().split()
            if not parts or parts[0].startswith("#"):
                continue
            kw = parts[0].upper()
            if kw == "FIELDS":
                fields = parts[1:]
            elif kw == "SIZE":
                sizes = [int(x) for x in parts[1:]]
            elif kw == "TYPE":
                types = parts[1:]
            elif kw == "POINTS":
                points_n = int(parts[1])
            elif kw == "DATA":
                data_mode = parts[1].lower()

        xi = fields.index("x") if "x" in fields else 0
        yi = fields.index("y") if "y" in fields else 1
        zi = fields.index("z") if "z" in fields else 2

        if data_mode == "ascii":
            pts_list: list[list[float]] = []
            for ln in body.decode("ascii", errors="replace").splitlines():
                parts = ln.strip().split()
                if len(parts) > max(xi, yi, zi):
                    pts_list.append([float(parts[xi]), float(parts[yi]), float(parts[zi])])
            return trimesh.PointCloud(np.array(pts_list, dtype=np.float64))
        if data_mode == "binary":
            fmt_map = {("F", 4): "f", ("F", 8): "d", ("I", 4): "i", ("U", 4): "I", ("U", 1): "B"}
            struct_fmt = "<" + "".join(fmt_map.get((t, s), "f") for t, s in zip(types, sizes))
            rec_size = struct.calcsize(struct_fmt)
            pts_list = []
            for i in range(min(points_n, len(body) // max(rec_size, 1))):
                vals = struct.unpack_from(struct_fmt, body, i * rec_size)
                pts_list.append([float(vals[xi]), float(vals[yi]), float(vals[zi])])
            return trimesh.PointCloud(np.array(pts_list, dtype=np.float64))
        raise ValueError(f"Unsupported PCD DATA mode: {data_mode}")

    raise ValueError(f"Unsupported point cloud format: .{ext}")


def _write_point_cloud(pc: trimesh.PointCloud, path: Path, ext: str) -> None:
    verts = np.asarray(pc.vertices, dtype=np.float64)
    has_colors = pc.colors is not None and len(pc.colors) == len(verts)
    if ext == "xyz":
        lines = []
        for idx, (x, y, z) in enumerate(verts):
            if has_colors:
                r, g, b = pc.colors[idx][:3]
                lines.append(f"{x:.6f} {y:.6f} {z:.6f} {int(r)} {int(g)} {int(b)}")
            else:
                lines.append(f"{x:.6f} {y:.6f} {z:.6f}")
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return
    if ext == "pts":
        lines = [str(len(verts))]
        for idx, (x, y, z) in enumerate(verts):
            if has_colors:
                r, g, b = pc.colors[idx][:3]
                lines.append(f"{x:.6f} {y:.6f} {z:.6f} 0 {int(r)} {int(g)} {int(b)}")
            else:
                lines.append(f"{x:.6f} {y:.6f} {z:.6f}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    if ext == "pcd":
        n = len(verts)
        hdr = [
            "# .PCD v0.7 - Point Cloud Data file format",
            "VERSION 0.7",
            "FIELDS x y z",
            "SIZE 4 4 4",
            "TYPE F F F",
            "COUNT 1 1 1",
            f"WIDTH {n}",
            "HEIGHT 1",
            "VIEWPOINT 0 0 0 1 0 0 0",
            f"POINTS {n}",
            "DATA ascii",
        ]
        pts_lines = [f"{x:.6f} {y:.6f} {z:.6f}" for x, y, z in verts]
        path.write_text("\n".join(hdr + pts_lines) + "\n", encoding="utf-8")
        return
    raise ValueError(f"Unsupported point cloud target format: .{ext}")


# ---------------------------------------------------------------------------
# 3D Mesh / Scene loader & exporter
# ---------------------------------------------------------------------------

def _load_3d_object(path: Path, ext: str) -> trimesh.Trimesh | trimesh.PointCloud:
    if ext in POINTCLOUD_EXTS:
        return _load_point_cloud(path, ext)
    if ext == "dae":
        return _load_dae_mesh(path)
    loaded = trimesh.load(str(path), file_type=ext, force=None)
    if isinstance(loaded, trimesh.Scene):
        if not loaded.geometry:
            raise ValueError(f"3D scene .{ext} contains no geometry.")
        dumped = loaded.to_geometry()
        if isinstance(dumped, (trimesh.Trimesh, trimesh.PointCloud)):
            return dumped
        return trimesh.util.concatenate(list(loaded.geometry.values()))
    if isinstance(loaded, (trimesh.Trimesh, trimesh.PointCloud)):
        return loaded
    raise ValueError(f"Unsupported loaded 3D object type: {type(loaded).__name__}")


def _export_3d_object(
    obj: trimesh.Trimesh | trimesh.PointCloud,
    target_path: Path,
    dst_ext: str,
    warnings: list[str],
) -> str:
    if dst_ext in POINTCLOUD_EXTS:
        if isinstance(obj, trimesh.Trimesh):
            warnings.append(f"Extracted {len(obj.vertices)} vertices to point cloud .{dst_ext}; faces/topology dropped.")
            pc = trimesh.PointCloud(obj.vertices)
        else:
            pc = obj
        _write_point_cloud(pc, target_path, dst_ext)
        return "cad_3d_gis(pointcloud)"

    if isinstance(obj, trimesh.PointCloud):
        if dst_ext == "ply":
            obj.export(str(target_path), file_type="ply")
            return "trimesh"
        warnings.append(
            f"Reconstructed convex-hull surface mesh from point cloud ({len(obj.vertices)} points) for .{dst_ext}; original topology unavailable."
        )
        mesh = obj.convex_hull
    else:
        mesh = obj

    if dst_ext == "dae":
        _write_dae_mesh(mesh, target_path)
        return "lxml(collada)"
    if dst_ext == "gltf":
        gltf_bytes = trimesh.exchange.gltf.export_gltf(mesh, embed_buffers=True)
        if isinstance(gltf_bytes, dict):
            model_bytes = gltf_bytes.get("model.gltf") or next(iter(gltf_bytes.values()))
            target_path.write_bytes(model_bytes)
        else:
            target_path.write_bytes(gltf_bytes)
        return "trimesh"
    mesh.export(str(target_path), file_type=dst_ext)
    return "trimesh"


# ---------------------------------------------------------------------------
# DXF <-> SVG / PDF / Mesh / GeoJSON helpers
# ---------------------------------------------------------------------------

def _dxf_to_mesh(doc: ezdxf.document.Drawing, warnings: list[str]) -> trimesh.Trimesh:
    msp = doc.modelspace()
    verts: list[list[float]] = []
    faces: list[list[int]] = []

    def _add_tri(p0: Any, p1: Any, p2: Any) -> None:
        base = len(verts)
        verts.extend([[float(p0[0]), float(p0[1]), float(p0[2])], [float(p1[0]), float(p1[1]), float(p1[2])], [float(p2[0]), float(p2[1]), float(p2[2])]])
        faces.append([base, base + 1, base + 2])

    for ent in msp:
        dxftype = ent.dxftype()
        if dxftype == "3DFACE":
            pts = [tuple(ent.dxf.get(k, (0, 0, 0))) for k in ("vtx0", "vtx1", "vtx2", "vtx3")]
            _add_tri(pts[0], pts[1], pts[2])
            if pts[3] != pts[2]:
                _add_tri(pts[0], pts[2], pts[3])
        elif dxftype == "MESH":
            v_arr = list(ent.vertices)
            base = len(verts)
            verts.extend([[float(v[0]), float(v[1]), float(v[2])] for v in v_arr])
            for f in ent.faces:
                fl = list(f)
                for k in range(1, len(fl) - 1):
                    faces.append([base + fl[0], base + fl[k], base + fl[k + 1]])

    if not faces:
        # Extrude 2D entities slightly in Z so 2D CAD drawings can still export valid 3D mesh shells
        warnings.append("DXF contains 2D entities without 3D faces; extruded lines/polylines by 1.0 unit in Z.")
        for ent in msp:
            dxftype = ent.dxftype()
            pts_2d: list[tuple[float, float]] = []
            if dxftype == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                pts_2d = [(s.x, s.y), (e.x, e.y)]
            elif dxftype == "LWPOLYLINE":
                pts_2d = [(p[0], p[1]) for p in ent.get_points("xy")]
                if ent.closed and len(pts_2d) > 2:
                    pts_2d.append(pts_2d[0])
            elif dxftype == "CIRCLE":
                cx, cy, r = ent.dxf.center.x, ent.dxf.center.y, ent.dxf.radius
                pts_2d = [(cx + r * math.cos(2 * math.pi * i / 24), cy + r * math.sin(2 * math.pi * i / 24)) for i in range(25)]
            for i in range(len(pts_2d) - 1):
                x0, y0 = pts_2d[i]
                x1, y1 = pts_2d[i + 1]
                base = len(verts)
                verts.extend([[x0, y0, 0.0], [x1, y1, 0.0], [x1, y1, 1.0], [x0, y0, 1.0]])
                faces.append([base, base + 1, base + 2])
                faces.append([base, base + 2, base + 3])

    if not faces:
        raise ValueError("DXF file contains no convertible 2D or 3D geometry.")
    return trimesh.Trimesh(vertices=np.array(verts, dtype=np.float64), faces=np.array(faces, dtype=np.int64))


def _mesh_to_dxf(mesh: trimesh.Trimesh, target_path: Path) -> None:
    doc = ezdxf.new()
    msp = doc.modelspace()
    verts = mesh.vertices
    for f in mesh.faces:
        p0, p1, p2 = [tuple(float(c) for c in verts[idx]) for idx in f[:3]]
        msp.add_3dface([p0, p1, p2, p2])
    doc.saveas(str(target_path))


def _dxf_to_geodataframe(doc: ezdxf.document.Drawing) -> gpd.GeoDataFrame:
    msp = doc.modelspace()
    geoms: list[Any] = []
    layers: list[str] = []
    types: list[str] = []
    for ent in msp:
        dxftype = ent.dxftype()
        layer = str(ent.dxf.get("layer", "0"))
        geom = None
        if dxftype == "POINT":
            loc = ent.dxf.location
            geom = sg.Point(loc.x, loc.y)
        elif dxftype == "LINE":
            geom = sg.LineString([(ent.dxf.start.x, ent.dxf.start.y), (ent.dxf.end.x, ent.dxf.end.y)])
        elif dxftype == "LWPOLYLINE":
            pts = [(p[0], p[1]) for p in ent.get_points("xy")]
            if len(pts) >= 3 and ent.closed:
                geom = sg.Polygon(pts)
            elif len(pts) >= 2:
                geom = sg.LineString(pts)
        elif dxftype == "CIRCLE":
            cx, cy, r = ent.dxf.center.x, ent.dxf.center.y, ent.dxf.radius
            pts = [(cx + r * math.cos(2 * math.pi * i / 32), cy + r * math.sin(2 * math.pi * i / 32)) for i in range(33)]
            geom = sg.Polygon(pts)
        if geom is not None:
            geoms.append(geom)
            layers.append(layer)
            types.append(dxftype)
    if not geoms:
        return gpd.GeoDataFrame({"layer": [], "entity_type": []}, geometry=[])
    return gpd.GeoDataFrame({"layer": layers, "entity_type": types}, geometry=geoms)


def _geodataframe_to_dxf(gdf: gpd.GeoDataFrame, target_path: Path) -> None:
    doc = ezdxf.new()
    msp = doc.modelspace()

    def _emit(geom: Any) -> None:
        if geom is None or geom.is_empty:
            return
        gtype = geom.geom_type
        if gtype == "Point":
            msp.add_point((geom.x, geom.y))
        elif gtype == "LineString":
            coords = list(geom.coords)
            if len(coords) >= 2:
                msp.add_lwpolyline([(c[0], c[1]) for c in coords])
        elif gtype == "Polygon":
            coords = list(geom.exterior.coords)
            if len(coords) >= 3:
                msp.add_lwpolyline([(c[0], c[1]) for c in coords], close=True)
        elif hasattr(geom, "geoms"):
            for sub in geom.geoms:
                _emit(sub)

    for geom in gdf.geometry:
        _emit(geom)
    doc.saveas(str(target_path))


# ---------------------------------------------------------------------------
# GIS Readers & Writers (GEOJSON, KML, KMZ, GPX, WKT, WKB, GPKG, SHP)
# ---------------------------------------------------------------------------

def _read_kml_safe(xml_bytes: bytes) -> gpd.GeoDataFrame:
    root = parse_xml_safely(xml_bytes)
    ns_uri = ""
    if root.tag.startswith("{"):
        ns_uri = root.tag[1:].split("}", 1)[0]
    ns = {"k": ns_uri} if ns_uri else {}

    def _fa(el: ET.Element, tag: str) -> list[ET.Element]:
        return el.findall(f".//k:{tag}", ns) if ns_uri else el.findall(f".//{tag}")

    def _f(el: ET.Element, tag: str) -> ET.Element | None:
        return el.find(f"k:{tag}", ns) if ns_uri else el.find(tag)

    def _parse_coords(text: str | None) -> list[tuple[float, ...]]:
        pts: list[tuple[float, ...]] = []
        if not text:
            return pts
        for tok in text.strip().split():
            vals = [float(x) for x in tok.split(",")]
            if len(vals) >= 2:
                pts.append((vals[0], vals[1]))
        return pts

    rows: list[dict[str, Any]] = []
    geoms: list[Any] = []
    for pm in _fa(root, "Placemark"):
        name_el = _f(pm, "name")
        desc_el = _f(pm, "description")
        name = name_el.text if name_el is not None and name_el.text else ""
        desc = desc_el.text if desc_el is not None and desc_el.text else ""

        geom = None
        pt_el = _fa(pm, "Point")
        ls_el = _fa(pm, "LineString")
        pg_el = _fa(pm, "Polygon")
        if pt_el:
            c = _f(pt_el[0], "coordinates")
            pts = _parse_coords(c.text if c is not None else "")
            if pts:
                geom = sg.Point(pts[0])
        elif ls_el:
            c = _f(ls_el[0], "coordinates")
            pts = _parse_coords(c.text if c is not None else "")
            if len(pts) >= 2:
                geom = sg.LineString(pts)
        elif pg_el:
            c_list = _fa(pg_el[0], "coordinates")
            if c_list:
                pts = _parse_coords(c_list[0].text)
                if len(pts) >= 3:
                    geom = sg.Polygon(pts)
        if geom is not None:
            rows.append({"name": name, "description": desc})
            geoms.append(geom)

    return gpd.GeoDataFrame(rows or [], geometry=geoms, crs="EPSG:4326")


def _write_kml_bytes(gdf: gpd.GeoDataFrame) -> bytes:
    ns = "http://www.opengis.net/kml/2.2"
    root = LET.Element("kml", nsmap={None: ns})
    doc = LET.SubElement(root, "Document")

    def _geom_xml(parent: LET._Element, geom: Any) -> None:
        if geom is None or geom.is_empty:
            return
        gt = geom.geom_type
        if gt == "Point":
            el = LET.SubElement(parent, "Point")
            LET.SubElement(el, "coordinates").text = f"{geom.x},{geom.y},0"
        elif gt == "LineString":
            el = LET.SubElement(parent, "LineString")
            LET.SubElement(el, "coordinates").text = " ".join(f"{c[0]},{c[1]},0" for c in geom.coords)
        elif gt == "Polygon":
            el = LET.SubElement(parent, "Polygon")
            ob = LET.SubElement(el, "outerBoundaryIs")
            lr = LET.SubElement(ob, "LinearRing")
            LET.SubElement(lr, "coordinates").text = " ".join(f"{c[0]},{c[1]},0" for c in geom.exterior.coords)
        elif hasattr(geom, "geoms"):
            mg = LET.SubElement(parent, "MultiGeometry")
            for sub in geom.geoms:
                _geom_xml(mg, sub)

    for idx, row in gdf.iterrows():
        pm = LET.SubElement(doc, "Placemark")
        name_val = row["name"] if "name" in gdf.columns and row["name"] is not None else f"feature_{idx}"
        LET.SubElement(pm, "name").text = str(name_val)
        if "description" in gdf.columns and row["description"] is not None:
            LET.SubElement(pm, "description").text = str(row["description"])
        _geom_xml(pm, row.geometry)

    return LET.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)


def _read_gpx_safe(xml_bytes: bytes) -> gpd.GeoDataFrame:
    root = parse_xml_safely(xml_bytes)
    ns_uri = ""
    if root.tag.startswith("{"):
        ns_uri = root.tag[1:].split("}", 1)[0]
    ns = {"g": ns_uri} if ns_uri else {}

    def _fa(el: ET.Element, tag: str) -> list[ET.Element]:
        return el.findall(f".//g:{tag}", ns) if ns_uri else el.findall(f".//{tag}")

    def _f(el: ET.Element, tag: str) -> ET.Element | None:
        return el.find(f"g:{tag}", ns) if ns_uri else el.find(tag)

    rows: list[dict[str, Any]] = []
    geoms: list[Any] = []

    for wpt in _fa(root, "wpt"):
        lat, lon = float(wpt.attrib["lat"]), float(wpt.attrib["lon"])
        nm = _f(wpt, "name")
        rows.append({"name": nm.text if nm is not None and nm.text else "", "kind": "waypoint"})
        geoms.append(sg.Point(lon, lat))

    for trk in _fa(root, "trk"):
        nm = _f(trk, "name")
        for seg in _fa(trk, "trkseg"):
            pts = [(float(pt.attrib["lon"]), float(pt.attrib["lat"])) for pt in _fa(seg, "trkpt")]
            if len(pts) >= 2:
                rows.append({"name": nm.text if nm is not None and nm.text else "", "kind": "track"})
                geoms.append(sg.LineString(pts))

    for rte in _fa(root, "rte"):
        nm = _f(rte, "name")
        pts = [(float(pt.attrib["lon"]), float(pt.attrib["lat"])) for pt in _fa(rte, "rtept")]
        if len(pts) >= 2:
            rows.append({"name": nm.text if nm is not None and nm.text else "", "kind": "route"})
            geoms.append(sg.LineString(pts))

    return gpd.GeoDataFrame(rows or [], geometry=geoms, crs="EPSG:4326")


def _write_gpx_bytes(gdf: gpd.GeoDataFrame) -> bytes:
    ns = "http://www.topografix.com/GPX/1/1"
    root = LET.Element("gpx", nsmap={None: ns}, version="1.1", creator="Universal File Converter")
    for idx, row in gdf.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue
        name = str(row["name"]) if "name" in gdf.columns and row["name"] is not None else f"feature_{idx}"
        if geom.geom_type == "Point":
            wpt = LET.SubElement(root, "wpt", lat=f"{geom.y:.8f}", lon=f"{geom.x:.8f}")
            LET.SubElement(wpt, "name").text = name
        elif geom.geom_type == "LineString":
            trk = LET.SubElement(root, "trk")
            LET.SubElement(trk, "name").text = name
            seg = LET.SubElement(trk, "trkseg")
            for c in geom.coords:
                LET.SubElement(seg, "trkpt", lat=f"{c[1]:.8f}", lon=f"{c[0]:.8f}")
        elif geom.geom_type == "Polygon":
            trk = LET.SubElement(root, "trk")
            LET.SubElement(trk, "name").text = name
            seg = LET.SubElement(trk, "trkseg")
            for c in geom.exterior.coords:
                LET.SubElement(seg, "trkpt", lat=f"{c[1]:.8f}", lon=f"{c[0]:.8f}")
    return LET.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)


def _load_geodataframe(src: Path, ext: str, work_root: Path) -> gpd.GeoDataFrame:
    if ext in {"geojson", "gpkg", "shp"}:
        return gpd.read_file(src)
    if ext == "kml":
        return _read_kml_safe(src.read_bytes())
    if ext == "kmz":
        kmz_dir = work_root / "_kmz_extract"
        safe_extract_archive(src, kmz_dir, limits=ArchiveLimits(), extract_nested=False)
        kml_files = sorted(kmz_dir.rglob("*.kml"))
        if not kml_files:
            raise ValueError("KMZ archive does not contain a .kml file.")
        return _read_kml_safe(kml_files[0].read_bytes())
    if ext == "gpx":
        return _read_gpx_safe(src.read_bytes())
    if ext == "wkt":
        text = src.read_text(encoding="utf-8").strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) > 1:
            geoms = [swkt.loads(ln) for ln in lines]
        else:
            geom = swkt.loads(text)
            geoms = list(geom.geoms) if geom.geom_type == "GeometryCollection" else [geom]
        return gpd.GeoDataFrame({"id": list(range(len(geoms)))}, geometry=geoms, crs="EPSG:4326")
    if ext == "wkb":
        raw = src.read_bytes()
        try:
            geom = swkb.loads(raw)
        except Exception:
            geom = swkb.loads(raw.decode("ascii").strip(), hex=True)
        geoms = list(geom.geoms) if geom.geom_type == "GeometryCollection" else [geom]
        return gpd.GeoDataFrame({"id": list(range(len(geoms)))}, geometry=geoms, crs="EPSG:4326")
    raise ValueError(f"Unsupported GIS source format: .{ext}")


def _write_geodataframe(
    gdf: gpd.GeoDataFrame,
    temp_out: Path,
    dst: Path,
    dst_ext: str,
    warnings: list[str],
) -> tuple[str, list[Path]]:
    additional_outputs: list[Path] = []
    if gdf.crs is None and dst_ext in {"geojson", "kml", "kmz", "gpx"}:
        gdf = gdf.set_crs("EPSG:4326", allow_override=True)
    elif gdf.crs is not None and dst_ext in {"kml", "kmz", "gpx"} and str(gdf.crs) != "EPSG:4326":
        gdf = gdf.to_crs("EPSG:4326")

    if dst_ext == "geojson":
        gdf.to_file(temp_out, driver="GeoJSON")
        return "geopandas", additional_outputs
    if dst_ext == "gpkg":
        gdf.to_file(temp_out, driver="GPKG")
        return "geopandas", additional_outputs
    if dst_ext == "shp":
        if len(gdf.columns) <= 1:
            gdf = gdf.copy()
            gdf["id"] = list(range(len(gdf)))
        shp_dir = temp_out.parent / "_shp_stage"
        shp_dir.mkdir(parents=True, exist_ok=True)
        stage_shp = shp_dir / f"{dst.stem}.shp"
        gdf.to_file(stage_shp)
        # Copy companion files (.shx, .dbf, .prj, .cpg) to dst.parent
        dst.parent.mkdir(parents=True, exist_ok=True)
        for comp in shp_dir.glob(f"{dst.stem}.*"):
            if comp.suffix.lower() == ".shp":
                shutil.copy2(comp, temp_out)
            else:
                comp_dst = dst.parent / comp.name
                shutil.copy2(comp, comp_dst)
                additional_outputs.append(comp_dst)
        return "geopandas+pyogrio", additional_outputs
    if dst_ext == "kml":
        temp_out.write_bytes(_write_kml_bytes(gdf))
        return "lxml", additional_outputs
    if dst_ext == "kmz":
        kml_bytes = _write_kml_bytes(gdf)
        with zipfile.ZipFile(temp_out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.kml", kml_bytes)
        return "lxml+zipfile", additional_outputs
    if dst_ext == "gpx":
        temp_out.write_bytes(_write_gpx_bytes(gdf))
        return "lxml", additional_outputs
    if dst_ext == "wkt":
        if len(gdf) == 1:
            temp_out.write_text(gdf.geometry.iloc[0].wkt + "\n", encoding="utf-8")
        else:
            col = sg.GeometryCollection(list(gdf.geometry))
            temp_out.write_text(col.wkt + "\n", encoding="utf-8")
        warnings.append("WKT stores geometry only; feature attributes and CRS metadata are dropped.")
        return "shapely", additional_outputs
    if dst_ext == "wkb":
        if len(gdf) == 1:
            temp_out.write_bytes(gdf.geometry.iloc[0].wkb)
        else:
            col = sg.GeometryCollection(list(gdf.geometry))
            temp_out.write_bytes(col.wkb)
        warnings.append("WKB stores geometry only; feature attributes and CRS metadata are dropped.")
        return "shapely", additional_outputs
    raise ValueError(f"Unsupported GIS target format: .{dst_ext}")


# ---------------------------------------------------------------------------
# Public Inspection & Conversion Entrypoints
# ---------------------------------------------------------------------------

def inspect_cad_3d_gis(
    source_path: str | Path,
    *,
    ext_override: str | None = None,
    work_dir: Path | None = None,
) -> GeometryInspectionInfo:
    """Inspect 3D meshes, point clouds, DXF drawings, or GIS datasets."""
    src = validate_input_file(source_path, allow_symlinks=False)
    ext = (ext_override or src.suffix).lower().lstrip(".")

    if ext in MESH_EXTS:
        obj = _load_3d_object(src, ext)
        bounds = obj.bounds.tolist() if getattr(obj, "bounds", None) is not None else None
        extents = obj.extents.tolist() if getattr(obj, "extents", None) is not None else None
        return GeometryInspectionInfo(
            ext=ext,
            kind="mesh" if isinstance(obj, trimesh.Trimesh) else "point_cloud",
            vertex_count=int(len(obj.vertices)),
            face_count=int(len(obj.faces)) if isinstance(obj, trimesh.Trimesh) else 0,
            bounds_min=bounds[0] if bounds else None,
            bounds_max=bounds[1] if bounds else None,
            extents=extents,
            is_watertight=bool(obj.is_watertight) if isinstance(obj, trimesh.Trimesh) else None,
            volume=float(obj.volume) if isinstance(obj, trimesh.Trimesh) and obj.is_watertight else None,
        )

    if ext in POINTCLOUD_EXTS:
        pc = _load_point_cloud(src, ext)
        bounds = pc.bounds.tolist() if len(pc.vertices) else None
        extents = pc.extents.tolist() if len(pc.vertices) else None
        return GeometryInspectionInfo(
            ext=ext,
            kind="point_cloud",
            vertex_count=int(len(pc.vertices)),
            face_count=0,
            bounds_min=bounds[0] if bounds else None,
            bounds_max=bounds[1] if bounds else None,
            extents=extents,
        )

    if ext == "dxf":
        doc = ezdxf.readfile(str(src))
        msp = doc.modelspace()
        return GeometryInspectionInfo(
            ext="dxf",
            kind="cad",
            entity_count=len(msp),
            layers=[layer.dxf.name for layer in doc.layers],
        )

    if ext in GIS_EXTS:
        tmp = work_dir or Path(os.path.abspath("."))
        gdf = _load_geodataframe(src, ext, tmp)
        gtypes = sorted({str(g.geom_type) for g in gdf.geometry if g is not None})
        return GeometryInspectionInfo(
            ext=ext,
            kind="gis",
            feature_count=int(len(gdf)),
            geometry_types=gtypes,
            crs=str(gdf.crs) if gdf.crs is not None else None,
        )

    raise ValueError(f"Unsupported 3D/CAD/GIS format: .{ext}")


def convert_cad_3d_gis(
    source_path: str | Path,
    target_path: str | Path,
    *,
    work_dir: str | Path,
    source_ext_override: str | None = None,
    target_ext_override: str | None = None,
    scale_factor: float | None = None,
    reorient_normals: bool = False,
    progress_cb: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> Cad3DGisConversionSummary:
    """Convert between 3D meshes, point clouds, DXF drawings, and GIS vector formats."""
    src = validate_input_file(source_path, allow_symlinks=False)
    dst = validate_output_path(target_path, allow_symlinks=False)
    src_ext = (source_ext_override or src.suffix).lower().lstrip(".")
    dst_ext = (target_ext_override or dst.suffix).lower().lstrip(".")

    work_root = Path(os.path.abspath(os.fspath(work_dir)))
    work_root.mkdir(parents=True, exist_ok=True)
    temp_out = work_root / f"out_{sanitize_filename(dst.stem)}.{dst_ext}"

    warnings: list[str] = []
    additional_outputs: list[Path] = []
    v_count: int | None = None
    f_count: int | None = None
    feat_count: int | None = None

    if progress_cb:
        progress_cb(0.2, f"Loading .{src_ext} geometry")
    _check_cancelled(cancel_event)

    # 1. 3D Mesh / Point Cloud -> 3D Mesh / Point Cloud / DXF
    if src_ext in (MESH_EXTS | POINTCLOUD_EXTS):
        obj = _load_3d_object(src, src_ext)
        if scale_factor is not None and scale_factor != 1.0:
            obj.apply_scale(float(scale_factor))
        if reorient_normals and isinstance(obj, trimesh.Trimesh):
            trimesh.repair.fix_normals(obj)

        v_count = int(len(obj.vertices))
        f_count = int(len(obj.faces)) if isinstance(obj, trimesh.Trimesh) else 0

        if src_ext in _MATERIAL_CAPABLE_3D and dst_ext in _GEOM_ONLY_3D:
            warnings.append(f"Converting .{src_ext} -> .{dst_ext} exports geometry only (materials/textures/UVs are dropped).")

        if dst_ext == "dxf":
            mesh = obj if isinstance(obj, trimesh.Trimesh) else obj.convex_hull
            if isinstance(obj, trimesh.PointCloud):
                warnings.append("Reconstructed convex-hull 3DFACE mesh from point cloud for DXF.")
            _mesh_to_dxf(mesh, temp_out)
            engine = "ezdxf"
        else:
            engine = _export_3d_object(obj, temp_out, dst_ext, warnings)

    # 2. DXF -> SVG / PDF / 3D Mesh / GIS / DXF
    elif src_ext == "dxf":
        doc = ezdxf.readfile(str(src))
        if dst_ext == "dxf":
            doc.saveas(str(temp_out))
            engine = "ezdxf"
        elif dst_ext == "svg":
            ctx = RenderContext(doc)
            backend = SVGBackend()
            Frontend(ctx, backend, config=Configuration()).draw_layout(doc.modelspace())
            temp_out.write_text(backend.get_string(Page(0, 0)), encoding="utf-8")
            engine = "ezdxf"
        elif dst_ext == "pdf":
            if PyMuPdfBackend is None:
                raise RuntimeError("PyMuPDF is required for DXF -> PDF rendering.")
            ctx = RenderContext(doc)
            backend = PyMuPdfBackend()
            Frontend(ctx, backend, config=Configuration()).draw_layout(doc.modelspace())
            pdf_bytes = backend.get_pdf_bytes(Page(0, 0))
            temp_out.write_bytes(pdf_bytes)
            engine = "ezdxf+pymupdf"
        elif dst_ext in (MESH_EXTS | POINTCLOUD_EXTS):
            mesh = _dxf_to_mesh(doc, warnings)
            if scale_factor is not None and scale_factor != 1.0:
                mesh.apply_scale(float(scale_factor))
            v_count = int(len(mesh.vertices))
            f_count = int(len(mesh.faces))
            engine = _export_3d_object(mesh, temp_out, dst_ext, warnings)
        elif dst_ext in GIS_EXTS:
            gdf = _dxf_to_geodataframe(doc)
            feat_count = int(len(gdf))
            engine, additional_outputs = _write_geodataframe(gdf, temp_out, dst, dst_ext, warnings)
        else:
            raise ValueError(f"Unsupported DXF conversion target: .{dst_ext}")

    # 3. GIS -> GIS / DXF / JSON
    elif src_ext in GIS_EXTS:
        gdf = _load_geodataframe(src, src_ext, work_root)
        feat_count = int(len(gdf))
        if dst_ext == "dxf":
            _geodataframe_to_dxf(gdf, temp_out)
            engine = "ezdxf"
        elif dst_ext == "json":
            temp_out.write_text(gdf.to_json(indent=2), encoding="utf-8")
            engine = "geopandas"
        elif dst_ext in GIS_EXTS:
            engine, additional_outputs = _write_geodataframe(gdf, temp_out, dst, dst_ext, warnings)
        else:
            raise ValueError(f"Unsupported GIS conversion target: .{dst_ext}")
    else:
        raise ValueError(f"Unsupported 3D/CAD/GIS conversion route: .{src_ext} -> .{dst_ext}")

    _check_cancelled(cancel_event)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_out), str(dst))
    if progress_cb:
        progress_cb(1.0, "3D/CAD/GIS conversion complete")

    return Cad3DGisConversionSummary(
        source_ext=src_ext,
        target_ext=dst_ext,
        engine_used=engine,
        vertex_count=v_count,
        face_count=f_count,
        feature_count=feat_count,
        additional_outputs=additional_outputs,
        warnings=warnings,
    )
