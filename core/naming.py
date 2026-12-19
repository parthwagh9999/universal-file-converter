"""Output naming template expansion and collision policy resolution."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from core.models import CollisionPolicy, ConversionOptions, FidelityLevel


_UNSAFE_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_stem(name: str) -> str:
    """Sanitize a filename stem across Windows, macOS, and Linux."""
    cleaned = _UNSAFE_CHARS_RE.sub("_", name).strip(" .")
    return cleaned or "converted"


def render_output_stem(
    source_path: Path,
    target_ext: str,
    options: ConversionOptions,
    fidelity: FidelityLevel = FidelityLevel.LOSSLESS,
    counter: int = 1,
) -> str:
    """Expand naming template safely without path traversal."""
    now = datetime.now()
    stem = sanitize_stem(source_path.stem)
    tokens = {
        "stem": stem,
        "name": stem,
        "orig_ext": source_path.suffix.lower().lstrip("."),
        "ext": target_ext.lower().lstrip("."),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H%M%S"),
        "counter": str(counter),
        "fidelity": fidelity.value,
        "objective": options.objective.value,
    }
    template = options.naming_template or "{stem}"
    try:
        rendered = template.format(**tokens)
    except Exception:
        rendered = stem
    return sanitize_stem(rendered)


def resolve_output_path(
    source_path: Path,
    output_dir: Path,
    target_ext: str,
    options: ConversionOptions,
    fidelity: FidelityLevel = FidelityLevel.LOSSLESS,
) -> tuple[Path | None, str | None]:
    """Resolve destination path respecting `CollisionPolicy`.

    Returns `(target_path, skip_reason)`. Raises `FileExistsError` when policy is FAIL.
    """
    ext = target_ext.lower().lstrip(".")
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    stem = render_output_stem(source_path, ext, options, fidelity=fidelity)
    candidate = (output_dir / f"{stem}.{ext}").resolve()

    # Never overwrite the source file itself
    try:
        same_as_source = candidate == source_path.resolve()
    except OSError:
        same_as_source = False

    if not candidate.exists() and not same_as_source:
        return candidate, None

    policy = options.collision_policy
    if policy == CollisionPolicy.OVERWRITE and not same_as_source:
        return candidate, None
    if policy == CollisionPolicy.SKIP:
        return None, f"Skipped because destination exists: {candidate}"
    if policy == CollisionPolicy.FAIL:
        raise FileExistsError(f"Destination already exists: {candidate}")

    # Default: RENAME (also used if same_as_source even under OVERWRITE to protect original!)
    idx = 1
    while True:
        alt = (output_dir / f"{stem} ({idx}).{ext}").resolve()
        if not alt.exists() and alt != source_path.resolve():
            return alt, None
        idx += 1
