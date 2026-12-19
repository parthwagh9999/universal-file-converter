"""Strongly-typed shared data models and contracts for the Universal File Converter."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


class FidelityLevel(str, Enum):
    """Classification of conversion fidelity."""

    LOSSLESS = "lossless"
    HIGH_FIDELITY = "high_fidelity"
    LOSSY = "lossy"
    PARTIAL = "partial"
    UNSUPPORTED = "unsupported"

    @property
    def rank(self) -> int:
        """Numeric rank where lower is higher fidelity."""
        return {
            FidelityLevel.LOSSLESS: 0,
            FidelityLevel.HIGH_FIDELITY: 1,
            FidelityLevel.LOSSY: 2,
            FidelityLevel.PARTIAL: 3,
            FidelityLevel.UNSUPPORTED: 4,
        }[self]

    @property
    def label(self) -> str:
        """Human-readable display label."""
        return {
            FidelityLevel.LOSSLESS: "Lossless",
            FidelityLevel.HIGH_FIDELITY: "High-Fidelity",
            FidelityLevel.LOSSY: "Lossy",
            FidelityLevel.PARTIAL: "Partial",
            FidelityLevel.UNSUPPORTED: "Unsupported",
        }[self]

    @classmethod
    def combine(cls, first: FidelityLevel, second: FidelityLevel) -> FidelityLevel:
        """Combine two sequential step fidelities using cumulative degradation rules.

        - Anything combined with UNSUPPORTED is UNSUPPORTED.
        - Anything combined with PARTIAL is PARTIAL.
        - LOSSY + LOSSY -> LOSSY; LOSSLESS + X -> X.
        - HIGH_FIDELITY + HIGH_FIDELITY -> HIGH_FIDELITY (or LOSSY if many hops handled by planner).
        """
        if first == cls.UNSUPPORTED or second == cls.UNSUPPORTED:
            return cls.UNSUPPORTED
        if first == cls.PARTIAL or second == cls.PARTIAL:
            return cls.PARTIAL
        if first == cls.LOSSY or second == cls.LOSSY:
            return cls.LOSSY
        if first == cls.HIGH_FIDELITY or second == cls.HIGH_FIDELITY:
            return cls.HIGH_FIDELITY
        return cls.LOSSLESS


class FormatCategory(str, Enum):
    """High-level format categories."""

    DOCUMENT = "document"
    SPREADSHEET = "spreadsheet"
    PRESENTATION = "presentation"
    EBOOK = "ebook"
    IMAGE = "image"
    VECTOR = "vector"
    AUDIO = "audio"
    VIDEO = "video"
    SUBTITLE = "subtitle"
    ARCHIVE = "archive"
    DATA = "data"
    DATABASE = "database"
    FONT = "font"
    CAD_3D = "cad_3d"
    GIS = "gis"
    OTHER = "other"


class ConversionObjective(str, Enum):
    """User-facing conversion optimization objective."""

    PRESERVE_VISUAL = "preserve_visual"
    PRESERVE_EDITABLE = "preserve_editable"
    SMALLEST_LOSSLESS = "smallest_lossless"
    PRINT_READY = "print_ready"
    WEB_READY = "web_ready"
    EXTRACT_CONTENT = "extract_content"
    STANDARDIZE_BATCH = "standardize_batch"
    CUSTOM = "custom"

    @property
    def label(self) -> str:
        return {
            ConversionObjective.PRESERVE_VISUAL: "Preserve visual appearance",
            ConversionObjective.PRESERVE_EDITABLE: "Preserve editable content",
            ConversionObjective.SMALLEST_LOSSLESS: "Smallest lossless",
            ConversionObjective.PRINT_READY: "Print-ready",
            ConversionObjective.WEB_READY: "Web-ready",
            ConversionObjective.EXTRACT_CONTENT: "Extract content",
            ConversionObjective.STANDARDIZE_BATCH: "Standardize batch",
            ConversionObjective.CUSTOM: "Custom",
        }[self]


class CollisionPolicy(str, Enum):
    """How to handle existing output files."""

    RENAME = "rename"
    OVERWRITE = "overwrite"
    SKIP = "skip"
    FAIL = "fail"


class FontMissingAction(str, Enum):
    """User action when a required document font is missing from the system."""

    CANCEL = "cancel"
    LOCATE_FONT = "locate_font"
    EXPLICIT_SUBSTITUTE = "explicit_substitute"
    VISUAL_PRESERVE = "visual_preserve"
    EXPORT_ORIGINAL = "export_original"


class ConversionStatus(str, Enum):
    """Lifecycle status of a conversion job."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


def _serialize_value(val: Any) -> Any:
    if isinstance(val, Enum):
        return val.value
    if isinstance(val, Path):
        return str(val)
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, (list, tuple)):
        return [_serialize_value(item) for item in val]
    if isinstance(val, dict):
        return {str(k): _serialize_value(v) for k, v in val.items()}
    if hasattr(val, "to_dict") and callable(val.to_dict):
        return val.to_dict()
    return val


@dataclass(frozen=True)
class FormatSpec:
    """Canonical specification for a supported file extension."""

    extension: str  # lowercase without leading dot, e.g. "png"
    name: str
    category: FormatCategory
    mime_types: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    description: str = ""
    can_read: bool = True
    can_write: bool = True
    supports_alpha: bool = False
    supports_animation: bool = False
    supports_icc: bool = False
    supports_exif: bool = False
    supports_layers: bool = False
    supports_multipage: bool = False
    supports_streams: bool = False
    supports_subtitles: bool = False
    supports_fonts: bool = False
    supports_encryption: bool = False
    supports_metadata: bool = True
    lossless_capable: bool = False
    is_container: bool = False
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        ext = self.extension.lower().lstrip(".")
        object.__setattr__(self, "extension", ext)
        object.__setattr__(
            self,
            "aliases",
            tuple(a.lower().lstrip(".") for a in self.aliases if a.lower().lstrip(".") != ext),
        )

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(frozen=True)
class ConversionRoute:
    """A single direct conversion edge between source_ext and target_ext."""

    source_ext: str
    target_ext: str
    adapter_name: str
    engine_name: str
    fidelity: FidelityLevel
    cost: float = 1.0
    priority: int = 100
    notes: str = ""
    warnings: tuple[str, ...] = ()
    required_engine: str | None = None
    supports_objectives: tuple[ConversionObjective, ...] = ()
    preserves: tuple[str, ...] = ()
    drops: tuple[str, ...] = ()
    is_implemented: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_ext", self.source_ext.lower().lstrip("."))
        object.__setattr__(self, "target_ext", self.target_ext.lower().lstrip("."))

    @property
    def is_lossless(self) -> bool:
        return self.fidelity == FidelityLevel.LOSSLESS

    def to_dict(self) -> dict[str, Any]:
        data = _serialize_value(asdict(self))
        data["is_lossless"] = self.is_lossless
        return data


@dataclass
class ConversionPlan:
    """Resolved single-step or multi-step conversion path."""

    source_ext: str
    target_ext: str
    steps: tuple[ConversionRoute, ...] = ()
    overall_fidelity: FidelityLevel = FidelityLevel.UNSUPPORTED
    total_cost: float = 0.0
    warnings: list[str] = field(default_factory=list)
    preserves: list[str] = field(default_factory=list)
    drops: list[str] = field(default_factory=list)
    is_available: bool = False
    unavailable_reason: str | None = None

    @property
    def is_direct(self) -> bool:
        return len(self.steps) == 1

    @property
    def step_extensions(self) -> list[str]:
        if not self.steps:
            return []
        exts = [self.steps[0].source_ext]
        exts.extend(step.target_ext for step in self.steps)
        return exts

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_ext": self.source_ext,
            "target_ext": self.target_ext,
            "steps": [s.to_dict() for s in self.steps],
            "step_extensions": self.step_extensions,
            "overall_fidelity": self.overall_fidelity.value,
            "total_cost": self.total_cost,
            "warnings": list(self.warnings),
            "preserves": list(self.preserves),
            "drops": list(self.drops),
            "is_direct": self.is_direct,
            "is_available": self.is_available,
            "unavailable_reason": self.unavailable_reason,
        }


@dataclass
class FontInfo:
    """Font inspection entry for documents/presentations/font files."""

    name: str
    embedded: bool = False
    installed: bool = False
    subset: bool = False
    style: str = ""
    license_fs_type: int | None = None
    substitute_candidate: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class DangerousContentFlag:
    """Security or untrusted-content indicator discovered during inspection."""

    category: str
    severity: str  # "high", "medium", "low"
    description: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class FileInspection:
    """Deep inspection results for an input or output file."""

    path: Path
    filename: str
    declared_extension: str
    detected_extension: str
    detected_format_name: str
    category: FormatCategory = FormatCategory.OTHER
    mime_type: str = "application/octet-stream"
    confidence: float = 0.0
    extension_mismatch: bool = False
    mismatch_details: str = ""
    file_size_bytes: int = 0
    sha256: str = ""
    is_corrupted: bool = False
    corruption_details: str = ""
    is_encrypted: bool = False
    encryption_details: str = ""
    dangerous_flags: list[DangerousContentFlag] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    technical_details: dict[str, Any] = field(default_factory=dict)
    page_count: int | None = None
    dimensions: tuple[int, int] | None = None
    dpi: tuple[float, float] | None = None
    color_mode: str | None = None
    bit_depth: int | None = None
    has_alpha: bool | None = None
    has_icc_profile: bool = False
    icc_profile_name: str | None = None
    has_exif: bool = False
    has_xmp: bool = False
    is_animated: bool = False
    frame_count: int | None = None
    layer_count: int | None = None
    duration_seconds: float | None = None
    sample_rate: int | None = None
    audio_channels: int | None = None
    streams: list[dict[str, Any]] = field(default_factory=list)
    subtitles: list[dict[str, Any]] = field(default_factory=list)
    chapters: list[dict[str, Any]] = field(default_factory=list)
    fonts: list[FontInfo] = field(default_factory=list)
    missing_fonts: list[str] = field(default_factory=list)
    archive_entries: int | None = None
    geometry_stats: dict[str, Any] = field(default_factory=dict)
    tabular_stats: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def has_dangerous_content(self) -> bool:
        return len(self.dangerous_flags) > 0

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class PreflightIssue:
    """Single preflight finding prior to running conversion."""

    severity: str  # "info", "warning", "blocking", "error"
    code: str
    message: str
    details: str = ""
    action_required: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class PreflightReport:
    """Preflight analysis report predicting conversion behavior and fidelity risks."""

    source_path: Path
    target_ext: str
    plan: ConversionPlan | None = None
    inspection: FileInspection | None = None
    can_proceed: bool = True
    requires_confirmation: bool = False
    fidelity: FidelityLevel = FidelityLevel.UNSUPPORTED
    issues: list[PreflightIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    expected_changes: list[str] = field(default_factory=list)
    missing_fonts: list[str] = field(default_factory=list)
    requires_font_decision: bool = False
    estimated_output_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))

    def to_text(self) -> str:
        lines = [
            f"Preflight Report: {self.source_path.name} -> .{self.target_ext}",
            f"Fidelity: {self.fidelity.label}",
            f"Can Proceed: {self.can_proceed}",
            f"Requires Confirmation: {self.requires_confirmation}",
        ]
        if self.plan and self.plan.steps:
            lines.append(f"Route: {' -> '.join(self.plan.step_extensions)}")
        if self.missing_fonts:
            lines.append(f"Missing Fonts: {', '.join(self.missing_fonts)}")
        if self.expected_changes:
            lines.append("Expected Changes:")
            lines.extend(f"  - {c}" for c in self.expected_changes)
        if self.warnings:
            lines.append("Warnings:")
            lines.extend(f"  - {w}" for w in self.warnings)
        if self.issues:
            lines.append("Issues:")
            for issue in self.issues:
                lines.append(f"  - [{issue.severity.upper()}] {issue.code}: {issue.message}")
        return "\n".join(lines)


@dataclass
class VerificationCheck:
    """Single post-conversion verification assertion."""

    name: str
    passed: bool
    expected: Any = None
    actual: Any = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class VerificationReport:
    """Post-conversion output verification report."""

    passed: bool
    output_exists: bool
    output_size_bytes: int = 0
    output_inspection: FileInspection | None = None
    checks: list[VerificationCheck] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class ConversionOptions:
    """User and policy options controlling a conversion run."""

    objective: ConversionObjective = ConversionObjective.PRESERVE_VISUAL
    prefer_lossless: bool = True
    preferred_engine: str | None = None
    allow_multi_step: bool = True
    max_steps: int = 3
    confirm_lossy: bool = False
    collision_policy: CollisionPolicy = CollisionPolicy.RENAME
    naming_template: str = "{stem}"
    preserve_metadata: bool = True
    preserve_icc: bool = True
    preserve_exif: bool = True
    preserve_alpha: bool = True
    preserve_animation: bool = True
    preserve_layers: bool = True
    preserve_subtitles: bool = True
    preserve_chapters: bool = True
    preserve_timestamps: bool = False
    # Image options
    quality: int | None = None
    dpi: int | None = None
    resize: tuple[int, int] | None = None
    background_color: str | None = None
    compression: str | None = None
    # Document / PDF options
    page_range: str | None = None
    password: str | None = None
    pdfa: bool = False
    embed_fonts: bool = True
    font_missing_action: FontMissingAction = FontMissingAction.CANCEL
    font_substitutions: dict[str, str] = field(default_factory=dict)
    custom_font_paths: list[Path] = field(default_factory=list)
    # Audio / Video options
    stream_copy_if_compatible: bool = True
    audio_codec: str | None = None
    video_codec: str | None = None
    sample_rate: int | None = None
    channels: int | None = None
    bitrate: str | None = None
    crf: int | None = None
    fps: float | None = None
    subtitle_mode: str = "preserve"
    # Archive options
    archive_compression_level: int | None = None
    store_only: bool = False
    verify_entry_hashes: bool = True
    # Data / 3D options
    delimiter: str | None = None
    encoding: str = "utf-8"
    sheet_name: str | None = None
    pretty: bool = True
    reorient_normals: bool = False
    scale_factor: float | None = None
    # Execution limits
    timeout_seconds: int = 300
    max_output_bytes: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class ConversionResult:
    """Complete result record for an executed conversion."""

    success: bool
    status: ConversionStatus
    source_path: Path
    output_path: Path | None = None
    additional_outputs: list[Path] = field(default_factory=list)
    source_ext: str = ""
    target_ext: str = ""
    adapter_name: str = ""
    engine_name: str = ""
    fidelity: FidelityLevel = FidelityLevel.UNSUPPORTED
    route_steps: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    source_size_bytes: int = 0
    output_size_bytes: int = 0
    source_sha256: str = ""
    output_sha256: str = ""
    inspection: FileInspection | None = None
    preflight: PreflightReport | None = None
    verification: VerificationReport | None = None
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None
    error_traceback: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))

    def to_human_report(self) -> str:
        lines = [
            f"Status: {self.status.value.upper()} ({'SUCCESS' if self.success else 'FAILED'})",
            f"Source: {self.source_path}",
            f"Output: {self.output_path if self.output_path else 'None'}",
            f"Format: .{self.source_ext} -> .{self.target_ext}",
            f"Fidelity: {self.fidelity.label}",
            f"Engine/Adapter: {self.engine_name} ({self.adapter_name})",
            f"Duration: {self.duration_seconds:.3f}s",
            f"Sizes: {self.source_size_bytes} B -> {self.output_size_bytes} B",
        ]
        if self.route_steps:
            lines.append(f"Route: {' -> '.join(self.route_steps)}")
        if self.source_sha256:
            lines.append(f"Source SHA-256: {self.source_sha256}")
        if self.output_sha256:
            lines.append(f"Output SHA-256: {self.output_sha256}")
        if self.warnings:
            lines.append("Warnings:")
            lines.extend(f"  - {w}" for w in self.warnings)
        if self.error_message:
            lines.append(f"Error: {self.error_message}")
        if self.verification:
            lines.append(
                f"Verification: {'PASSED' if self.verification.passed else 'FAILED'} "
                f"({len(self.verification.checks)} checks)"
            )
            for chk in self.verification.checks:
                state = "PASS" if chk.passed else "FAIL"
                lines.append(f"  [{state}] {chk.name}: {chk.message}")
        return "\n".join(lines)


@dataclass
class EngineStatus:
    """Availability and license metadata for an internal or external conversion engine."""

    name: str
    display_name: str
    available: bool
    version: str | None = None
    executable_path: Path | None = None
    is_builtin: bool = False
    license_name: str = ""
    capabilities: list[str] = field(default_factory=list)
    missing_reason: str | None = None
    install_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class ConversionJob:
    """Queued conversion job managed by JobManager."""

    job_id: str
    source_path: Path
    target_ext: str
    output_dir: Path
    options: ConversionOptions = field(default_factory=ConversionOptions)
    status: ConversionStatus = ConversionStatus.PENDING
    progress: float = 0.0
    status_message: str = "Queued"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: ConversionResult | None = None
    batch_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class HistoryRecord:
    """Persisted conversion history entry stored in SQLite."""

    id: int | None
    job_id: str
    source_path: str
    output_path: str | None
    source_ext: str
    target_ext: str
    status: str
    fidelity: str
    engine_name: str
    duration_seconds: float
    source_size_bytes: int
    output_size_bytes: int
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None
    created_at: str = ""
    report_json: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class PresetConfig:
    """Saved reusable conversion preset."""

    name: str
    description: str = ""
    target_ext: str | None = None
    objective: ConversionObjective = ConversionObjective.PRESERVE_VISUAL
    options: ConversionOptions = field(default_factory=ConversionOptions)
    builtin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))
