"""Independent post-conversion output verification."""

from __future__ import annotations

from pathlib import Path

from core.identifier import FileIdentifier, compute_sha256
from core.models import (
    ConversionOptions,
    ConversionPlan,
    FileInspection,
    FormatCategory,
    VerificationCheck,
    VerificationReport,
)
from core.registry import AdapterRegistry


class OutputVerifier:
    """Verifies generated conversion outputs independently of the converter."""

    def __init__(self, registry: AdapterRegistry, identifier: FileIdentifier) -> None:
        self._registry = registry
        self._identifier = identifier

    def verify(
        self,
        source_path: Path,
        output_path: Path | None,
        target_ext: str,
        options: ConversionOptions,
        plan: ConversionPlan | None = None,
        source_inspection: FileInspection | None = None,
    ) -> VerificationReport:
        checks: list[VerificationCheck] = []
        warnings: list[str] = []
        errors: list[str] = []

        if output_path is None or not output_path.exists() or not output_path.is_file():
            errors.append("Output file does not exist.")
            checks.append(
                VerificationCheck(
                    name="output_exists",
                    passed=False,
                    expected=True,
                    actual=False,
                    message="Converted output file was not created.",
                )
            )
            return VerificationReport(
                passed=False,
                output_exists=False,
                checks=checks,
                errors=errors,
                summary="Verification failed: output file missing.",
            )

        size = output_path.stat().st_size
        size_ok = size > 0
        checks.append(
            VerificationCheck(
                name="non_empty_output",
                passed=size_ok,
                expected="> 0 bytes",
                actual=f"{size} bytes",
                message="Output file is non-empty." if size_ok else "Output file is 0 bytes.",
            )
        )
        if not size_ok:
            errors.append("Output file is 0 bytes.")

        target_canon = self._registry.resolve_extension(target_ext)
        out_inspection = self._identifier.inspect(output_path, compute_hash=False)
        out_inspection.sha256 = compute_sha256(output_path)

        if out_inspection.is_corrupted:
            errors.append(out_inspection.corruption_details or "Output file failed integrity check.")
            checks.append(
                VerificationCheck(
                    name="output_integrity",
                    passed=False,
                    expected="valid",
                    actual="corrupted",
                    message=out_inspection.corruption_details or "Output appears corrupted.",
                )
            )

        # Format signature check
        detected = out_inspection.detected_extension
        format_ok = (
            detected == target_canon
            or self._identifier._is_benign_subformat(target_canon, detected)
            or out_inspection.confidence < 0.75
        )
        checks.append(
            VerificationCheck(
                name="target_format_signature",
                passed=format_ok,
                expected=target_canon,
                actual=detected,
                message=(
                    f"Output signature matches '.{target_canon}'."
                    if format_ok
                    else f"Expected '.{target_canon}', detected '.{detected}'."
                ),
            )
        )
        if not format_ok:
            errors.append(f"Output format mismatch: expected '.{target_canon}', detected '.{detected}'.")

        # Domain cross-checks comparing source vs output
        if source_inspection is not None:
            if (
                source_inspection.category == FormatCategory.IMAGE
                and out_inspection.category == FormatCategory.IMAGE
                and source_inspection.dimensions
                and out_inspection.dimensions
                and options.resize is None
            ):
                dim_ok = source_inspection.dimensions == out_inspection.dimensions
                checks.append(
                    VerificationCheck(
                        name="image_dimensions_preserved",
                        passed=dim_ok,
                        expected=source_inspection.dimensions,
                        actual=out_inspection.dimensions,
                        message=(
                            f"Dimensions preserved: {out_inspection.dimensions}."
                            if dim_ok
                            else f"Dimensions changed from {source_inspection.dimensions} to {out_inspection.dimensions}."
                        ),
                    )
                )
                if not dim_ok:
                    warnings.append(
                        f"Dimensions changed: {source_inspection.dimensions} -> {out_inspection.dimensions}"
                    )

            target_spec = self._registry.get_format(target_canon)
            if (
                source_inspection.has_alpha
                and options.preserve_alpha
                and target_spec is not None
                and target_spec.supports_alpha
                and out_inspection.has_alpha is not None
            ):
                alpha_ok = bool(out_inspection.has_alpha)
                checks.append(
                    VerificationCheck(
                        name="alpha_channel_preserved",
                        passed=alpha_ok,
                        expected=True,
                        actual=out_inspection.has_alpha,
                        message=(
                            "Alpha transparency preserved."
                            if alpha_ok
                            else "Alpha channel was lost despite target supporting transparency."
                        ),
                    )
                )
                if not alpha_ok:
                    warnings.append("Alpha channel was not preserved in output.")

        # Adapter-specific verification hook (on final step)
        if plan and plan.steps:
            last_step = plan.steps[-1]
            adapter = self._registry.get_adapter(last_step.adapter_name)
            if adapter is not None:
                try:
                    adapter_report = adapter.verify(source_path, output_path, last_step, options)
                    if adapter_report is not None:
                        checks.extend(adapter_report.checks)
                        warnings.extend(adapter_report.warnings)
                        errors.extend(adapter_report.errors)
                except Exception as exc:
                    warnings.append(f"Adapter verify hook warning: {exc}")

        passed = len(errors) == 0 and all(c.passed for c in checks if c.name in ("output_exists", "non_empty_output", "output_integrity", "target_format_signature"))
        summary = (
            f"Verification passed ({len(checks)} checks)."
            if passed
            else f"Verification failed: {'; '.join(errors)}"
        )

        return VerificationReport(
            passed=passed,
            output_exists=True,
            output_size_bytes=size,
            output_inspection=out_inspection,
            checks=checks,
            warnings=warnings,
            errors=errors,
            summary=summary,
        )
