"""Preflight inspection and fidelity risk analysis prior to conversion."""

from __future__ import annotations

import shutil
from pathlib import Path

from core.identifier import FileIdentifier
from core.models import (
    ConversionOptions,
    EngineStatus,
    FidelityLevel,
    FileInspection,
    FontMissingAction,
    FormatCategory,
    PreflightIssue,
    PreflightReport,
)
from core.planner import ConversionPlanner
from core.registry import AdapterRegistry


class PreflightChecker:
    """Evaluates whether a planned conversion can proceed cleanly or needs user confirmation."""

    def __init__(
        self,
        registry: AdapterRegistry,
        planner: ConversionPlanner,
        identifier: FileIdentifier,
    ) -> None:
        self._registry = registry
        self._planner = planner
        self._identifier = identifier

    def analyze(
        self,
        source_path: Path,
        target_ext: str,
        output_dir: Path,
        options: ConversionOptions,
        engine_statuses: dict[str, EngineStatus] | None = None,
        inspection: FileInspection | None = None,
    ) -> PreflightReport:
        source_path = Path(source_path)
        target_canon = self._registry.resolve_extension(target_ext)

        issues: list[PreflightIssue] = []
        warnings: list[str] = []
        expected_changes: list[str] = []
        can_proceed = True
        requires_confirmation = False
        requires_font_decision = False

        # 1. Security path/disk validation (delegates to security.validation)
        try:
            from security.validation import validate_input_file  # type: ignore

            validate_input_file(source_path)
        except ImportError:
            if "\x00" in str(source_path):
                can_proceed = False
                issues.append(
                    PreflightIssue(
                        severity="error",
                        code="INVALID_PATH",
                        message="Source path contains null bytes.",
                    )
                )
        except Exception as exc:
            can_proceed = False
            issues.append(
                PreflightIssue(
                    severity="error",
                    code="PATH_VALIDATION_FAILED",
                    message=str(exc),
                )
            )

        # Disk space pre-check (at least 2x source file size + 16 MB headroom if file exists)
        if source_path.is_file():
            try:
                usage = shutil.disk_usage(output_dir if output_dir.exists() else output_dir.parent)
                needed = source_path.stat().st_size * 2 + (16 * 1024 * 1024)
                if usage.free < needed:
                    can_proceed = False
                    issues.append(
                        PreflightIssue(
                            severity="error",
                            code="INSUFFICIENT_DISK_SPACE",
                            message=f"Insufficient disk space ({usage.free} bytes free, {needed} bytes recommended).",
                        )
                    )
            except OSError:
                pass

        # 2. Inspect source file
        if inspection is None and can_proceed:
            inspection = self._identifier.inspect(source_path)

        if inspection is None:
            return PreflightReport(
                source_path=source_path,
                target_ext=target_canon,
                can_proceed=False,
                requires_confirmation=False,
                fidelity=FidelityLevel.UNSUPPORTED,
                issues=issues,
            )

        if inspection.is_corrupted:
            can_proceed = False
            issues.append(
                PreflightIssue(
                    severity="error",
                    code="CORRUPTED_INPUT",
                    message=inspection.corruption_details or "Input file appears corrupted or unreadable.",
                )
            )

        if inspection.is_encrypted and not options.password:
            can_proceed = False
            issues.append(
                PreflightIssue(
                    severity="blocking",
                    code="ENCRYPTED_INPUT",
                    message=inspection.encryption_details or "Input file is encrypted and requires a password.",
                    action_required="provide_password",
                )
            )

        if inspection.extension_mismatch:
            requires_confirmation = True
            msg = inspection.mismatch_details or (
                f"File extension '.{inspection.declared_extension}' does not match detected "
                f"signature '.{inspection.detected_extension}'."
            )
            warnings.append(msg)
            issues.append(
                PreflightIssue(
                    severity="warning",
                    code="EXTENSION_MISMATCH",
                    message=msg,
                )
            )

        for flag in inspection.dangerous_flags:
            requires_confirmation = True
            warnings.append(flag.description)
            issues.append(
                PreflightIssue(
                    severity="warning" if flag.severity != "high" else "blocking",
                    code=f"SECURITY_{flag.category.upper()}",
                    message=flag.description,
                )
            )

        # 3. Missing font check for documents/presentations
        unresolved_missing_fonts: list[str] = []
        if inspection.missing_fonts:
            for font_name in inspection.missing_fonts:
                if font_name not in options.font_substitutions:
                    unresolved_missing_fonts.append(font_name)

        if unresolved_missing_fonts and inspection.category in (
            FormatCategory.DOCUMENT,
            FormatCategory.PRESENTATION,
            FormatCategory.EBOOK,
        ):
            if options.font_missing_action == FontMissingAction.CANCEL:
                can_proceed = False
                requires_font_decision = True
                requires_confirmation = True
                msg = f"Missing system font(s): {', '.join(unresolved_missing_fonts)}"
                warnings.append(msg)
                issues.append(
                    PreflightIssue(
                        severity="blocking",
                        code="MISSING_FONTS",
                        message=msg,
                        action_required="font_decision",
                    )
                )
            elif options.font_missing_action in (
                FontMissingAction.EXPLICIT_SUBSTITUTE,
                FontMissingAction.VISUAL_PRESERVE,
            ):
                expected_changes.append(
                    f"Missing font handling ({options.font_missing_action.value}) for: "
                    f"{', '.join(unresolved_missing_fonts)}"
                )

        # 4. Plan route
        src_ext = inspection.detected_extension or inspection.declared_extension
        plan = self._planner.plan(
            source_ext=src_ext,
            target_ext=target_canon,
            options=options,
            engine_statuses=engine_statuses,
        )

        if not plan.is_available or plan.overall_fidelity == FidelityLevel.UNSUPPORTED:
            can_proceed = False
            issues.append(
                PreflightIssue(
                    severity="error",
                    code="UNSUPPORTED_ROUTE",
                    message=plan.unavailable_reason or f"No conversion route from .{src_ext} to .{target_canon}.",
                )
            )
            return PreflightReport(
                source_path=source_path,
                target_ext=target_canon,
                plan=plan,
                inspection=inspection,
                can_proceed=False,
                requires_confirmation=False,
                fidelity=plan.overall_fidelity,
                issues=issues,
                warnings=warnings,
                expected_changes=expected_changes,
                missing_fonts=unresolved_missing_fonts,
                requires_font_decision=requires_font_decision,
            )

        # 5. Fidelity & feature-drop inspection
        for drop in plan.drops:
            expected_changes.append(f"Feature not preserved in .{target_canon}: {drop}")

        for w in plan.warnings:
            if w not in warnings:
                warnings.append(w)

        target_spec = self._registry.get_format(target_canon)
        if target_spec is not None:
            if inspection.has_alpha and not target_spec.supports_alpha:
                msg = f"Source has alpha/transparency which .{target_canon} does not support; alpha will be flattened."
                expected_changes.append(msg)
                warnings.append(msg)
            if inspection.is_animated and not target_spec.supports_animation:
                msg = f"Source is animated ({inspection.frame_count} frames) which .{target_canon} does not support; only first frame may be kept."
                expected_changes.append(msg)
                warnings.append(msg)
            if inspection.has_icc_profile and not target_spec.supports_icc:
                expected_changes.append(f"ICC color profile is not supported by .{target_canon}.")
            if inspection.has_exif and not target_spec.supports_exif:
                expected_changes.append(f"EXIF metadata is not supported by .{target_canon}.")

        # Gate confirmation strictly on unavoidable losses/changes/warnings
        if plan.overall_fidelity in (FidelityLevel.LOSSY, FidelityLevel.PARTIAL):
            requires_confirmation = True
            issues.append(
                PreflightIssue(
                    severity="warning",
                    code="LOSSY_CONVERSION",
                    message=f"Conversion .{src_ext} -> .{target_canon} is {plan.overall_fidelity.label}.",
                )
            )
        elif expected_changes or warnings:
            requires_confirmation = True

        if options.confirm_lossy and not requires_font_decision:
            requires_confirmation = False

        return PreflightReport(
            source_path=source_path,
            target_ext=target_canon,
            plan=plan,
            inspection=inspection,
            can_proceed=can_proceed,
            requires_confirmation=requires_confirmation,
            fidelity=plan.overall_fidelity,
            issues=issues,
            warnings=warnings,
            expected_changes=expected_changes,
            missing_fonts=unresolved_missing_fonts,
            requires_font_decision=requires_font_decision,
            estimated_output_notes=(
                f"Route: {' -> '.join(plan.step_extensions)} ({plan.overall_fidelity.label})"
                if plan.steps
                else "Direct identity copy"
            ),
        )
