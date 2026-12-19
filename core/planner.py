"""Objective-aware conversion planner and target recommendation engine."""

from __future__ import annotations

from dataclasses import dataclass

from core.graph import ConversionGraph
from core.models import (
    ConversionObjective,
    ConversionOptions,
    ConversionPlan,
    EngineStatus,
    FidelityLevel,
    FormatCategory,
)
from core.registry import AdapterRegistry


@dataclass(frozen=True)
class TargetRecommendation:
    """Recommended target extension for a given source file and objective."""

    target_ext: str
    format_name: str
    fidelity: FidelityLevel
    reason: str
    is_direct: bool


_OBJECTIVE_TARGETS: dict[tuple[FormatCategory, ConversionObjective], list[tuple[str, str]]] = {
    (FormatCategory.DOCUMENT, ConversionObjective.PRESERVE_VISUAL): [
        ("pdf", "Preserves fixed page layout, fonts, and visual appearance"),
        ("png", "Lossless raster snapshot of pages"),
    ],
    (FormatCategory.DOCUMENT, ConversionObjective.PRESERVE_EDITABLE): [
        ("docx", "Widely editable structured word-processing document"),
        ("odt", "OpenDocument editable word-processing format"),
        ("md", "Clean editable plain-text markup"),
    ],
    (FormatCategory.DOCUMENT, ConversionObjective.PRINT_READY): [
        ("pdf", "Standard print-ready fixed-layout document"),
    ],
    (FormatCategory.DOCUMENT, ConversionObjective.WEB_READY): [
        ("html", "Web-native semantic markup"),
        ("pdf", "Universal browser-viewable document"),
    ],
    (FormatCategory.DOCUMENT, ConversionObjective.EXTRACT_CONTENT): [
        ("txt", "Plain extracted text content"),
        ("md", "Structured text extraction with headings/lists"),
    ],
    (FormatCategory.IMAGE, ConversionObjective.PRESERVE_VISUAL): [
        ("png", "Lossless RGBA raster format with ICC/alpha support"),
        ("tiff", "Lossless archival raster format with ICC/EXIF/multipage"),
        ("webp", "Modern raster supporting lossless & alpha"),
    ],
    (FormatCategory.IMAGE, ConversionObjective.SMALLEST_LOSSLESS): [
        ("webp", "High-efficiency lossless compression with alpha"),
        ("png", "Lossless DEFLATE raster compression"),
    ],
    (FormatCategory.IMAGE, ConversionObjective.WEB_READY): [
        ("webp", "Compact modern web image with alpha & animation"),
        ("avif", "High-efficiency next-gen web image"),
        ("png", "Lossless universal web raster"),
        ("jpg", "Universal photographic web format (lossy)"),
    ],
    (FormatCategory.IMAGE, ConversionObjective.PRINT_READY): [
        ("tiff", "Archival uncompressed/lossless print format with ICC/DPI"),
        ("pdf", "Print-ready page container"),
    ],
    (FormatCategory.VECTOR, ConversionObjective.PRESERVE_EDITABLE): [
        ("svg", "Editable XML vector graphics"),
        ("pdf", "Vector-preserving page format"),
        ("dxf", "CAD vector interchange"),
    ],
    (FormatCategory.AUDIO, ConversionObjective.PRESERVE_VISUAL): [
        ("flac", "Lossless compressed audio preserving tags & bit depth"),
        ("wav", "Uncompressed PCM audio"),
    ],
    (FormatCategory.AUDIO, ConversionObjective.SMALLEST_LOSSLESS): [
        ("flac", "Compact lossless audio compression"),
        ("wv", "WavPack lossless compression"),
    ],
    (FormatCategory.AUDIO, ConversionObjective.WEB_READY): [
        ("opus", "High-efficiency modern web audio"),
        ("mp3", "Universal audio compatibility"),
        ("m4a", "AAC audio container"),
    ],
    (FormatCategory.VIDEO, ConversionObjective.PRESERVE_VISUAL): [
        ("mkv", "Flexible container supporting lossless stream copy & subtitles"),
        ("mp4", "Universal video container"),
    ],
    (FormatCategory.VIDEO, ConversionObjective.WEB_READY): [
        ("mp4", "Universal browser/mobile playback (H.264/AAC)"),
        ("webm", "Open web video container (VP9/Opus)"),
    ],
    (FormatCategory.SPREADSHEET, ConversionObjective.PRESERVE_EDITABLE): [
        ("xlsx", "Editable workbook with formulas & sheets"),
        ("ods", "OpenDocument spreadsheet"),
    ],
    (FormatCategory.SPREADSHEET, ConversionObjective.EXTRACT_CONTENT): [
        ("csv", "Universal flat tabular text"),
        ("json", "Structured record export"),
        ("parquet", "Columnar analytics format"),
    ],
    (FormatCategory.ARCHIVE, ConversionObjective.SMALLEST_LOSSLESS): [
        ("7z", "High-ratio LZMA2 lossless archive"),
        ("zst", "Fast modern lossless compression"),
        ("zip", "Universal lossless archive"),
    ],
    (FormatCategory.DATA, ConversionObjective.STANDARDIZE_BATCH): [
        ("json", "Standard structured interchange"),
        ("parquet", "Typed columnar dataset"),
        ("yaml", "Human-readable config/data"),
    ],
    (FormatCategory.CAD_3D, ConversionObjective.PRESERVE_VISUAL): [
        ("glb", "Binary glTF with geometry, materials, and normals"),
        ("3mf", "Modern 3D manufacturing container"),
        ("stl", "Universal 3D print mesh"),
    ],
}


class ConversionPlanner:
    """High-level planner combining registry, graph, and objective heuristics."""

    def __init__(self, registry: AdapterRegistry, graph: ConversionGraph) -> None:
        self._registry = registry
        self._graph = graph

    def plan(
        self,
        source_ext: str,
        target_ext: str,
        options: ConversionOptions,
        engine_statuses: dict[str, EngineStatus] | None = None,
    ) -> ConversionPlan:
        return self._graph.find_best_plan(
            source_ext=source_ext,
            target_ext=target_ext,
            engine_statuses=engine_statuses,
            objective=options.objective,
            prefer_lossless=options.prefer_lossless,
            preferred_engine=options.preferred_engine,
            allow_multi_step=options.allow_multi_step,
            max_steps=options.max_steps,
        )

    def recommend_targets(
        self,
        source_ext: str,
        objective: ConversionObjective,
        engine_statuses: dict[str, EngineStatus] | None = None,
        limit: int = 8,
    ) -> list[TargetRecommendation]:
        src = self._registry.resolve_extension(source_ext)
        spec = self._registry.get_format(src)
        category = spec.category if spec else FormatCategory.OTHER

        recommendations: list[TargetRecommendation] = []
        seen: set[str] = {src}

        # 1. Objective-specific curated priorities
        for ext, reason in _OBJECTIVE_TARGETS.get((category, objective), []):
            if ext in seen:
                continue
            plan = self._graph.find_best_plan(
                src,
                ext,
                engine_statuses=engine_statuses,
                objective=objective,
                allow_multi_step=True,
                max_steps=2,
            )
            if plan.is_available and plan.overall_fidelity != FidelityLevel.UNSUPPORTED:
                target_spec = self._registry.get_format(ext)
                recommendations.append(
                    TargetRecommendation(
                        target_ext=ext,
                        format_name=target_spec.name if target_spec else ext.upper(),
                        fidelity=plan.overall_fidelity,
                        reason=reason,
                        is_direct=plan.is_direct,
                    )
                )
                seen.add(ext)
            if len(recommendations) >= limit:
                return recommendations

        # 2. Fill remaining slots with highest-fidelity direct available routes
        direct_routes = self._registry.get_routes_from(src, engine_statuses, available_only=True)
        direct_routes.sort(key=lambda r: (r.fidelity.rank, -r.priority, r.target_ext))
        for route in direct_routes:
            if route.target_ext in seen:
                continue
            target_spec = self._registry.get_format(route.target_ext)
            recommendations.append(
                TargetRecommendation(
                    target_ext=route.target_ext,
                    format_name=target_spec.name if target_spec else route.target_ext.upper(),
                    fidelity=route.fidelity,
                    reason=route.notes or f"Direct conversion via {route.engine_name}",
                    is_direct=True,
                )
            )
            seen.add(route.target_ext)
            if len(recommendations) >= limit:
                break

        return recommendations
