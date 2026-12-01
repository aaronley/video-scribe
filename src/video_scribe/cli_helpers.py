"""Stateless CLI parsing, formatting, and printing helpers.

Extracted from :mod:`video_scribe.cli`; the CLI module re-exports every symbol
defined here so existing imports and monkeypatch anchors stay stable.
"""

from __future__ import annotations

import inspect as inspectlib
import sys

import typer
from rich.console import Console
from rich.table import Table

from video_scribe.batch import BatchCollectionResult
from video_scribe.config import PROVIDER_OR_PRESET_NAMES, resolve_provider_or_preset
from video_scribe.ingest.dewarp import DEWARP_MODES
from video_scribe.ingest.images import IMAGE_SORT_MODES, ImageSortMode
from video_scribe.pipeline import PipelineResult, ScanResult
from video_scribe.schemas.export import ExportResult
from video_scribe.schemas.pipeline import BenchmarkMetrics, InspectReport

console = Console()
stderr_console = Console(stderr=True)

_ENHANCE_VALUES = ("auto", "on", "off")


def _console() -> Console:
    """Resolve stdout console through ``video_scribe.cli`` when loaded (monkeypatch-safe)."""
    cli_mod = sys.modules.get("video_scribe.cli")
    if cli_mod is not None:
        bound = getattr(cli_mod, "console", None)
        if bound is not None:
            return bound
    return console


def _stderr_console() -> Console:
    """Resolve stderr console through ``video_scribe.cli`` when loaded (monkeypatch-safe)."""
    cli_mod = sys.modules.get("video_scribe.cli")
    if cli_mod is not None:
        bound = getattr(cli_mod, "stderr_console", None)
        if bound is not None:
            return bound
    return stderr_console


def _parse_provider(value: str | None) -> str | None:
    """Normalize ``--provider`` and reject unknown backends with exit code 2."""
    if value is None:
        return None
    try:
        resolved = resolve_provider_or_preset(value)
    except ValueError:
        _stderr_console().print(
            f"[bold red]Error:[/bold red] invalid provider {value!r}; "
            f"use {', '.join(PROVIDER_OR_PRESET_NAMES)}"
        )
        raise typer.Exit(code=2) from None
    return resolved.preset_id or resolved.provider


def _parse_sort_mode(value: str) -> ImageSortMode:
    """Normalize ``--sort`` for image-sequence commands (exit code 2 if invalid)."""
    normalized = value.strip().lower()
    if normalized not in IMAGE_SORT_MODES:
        _stderr_console().print(
            f"[bold red]Error:[/bold red] invalid sort mode {value!r}; "
            f"use {', '.join(IMAGE_SORT_MODES)}"
        )
        raise typer.Exit(code=2)
    return normalized  # type: ignore[return-value]


def _parse_dewarp(value: str | None) -> str | None:
    """Normalize ``--dewarp`` for image-sequence commands (exit code 2 if invalid)."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized not in DEWARP_MODES:
        _stderr_console().print(
            f"[bold red]Error:[/bold red] invalid dewarp mode {value!r}; "
            f"use {', '.join(DEWARP_MODES)}"
        )
        raise typer.Exit(code=2)
    return normalized


def _recognition_overrides(
    *,
    provider: str | None,
    base_url: str | None,
    model: str | None,
    photo_enhance: str | None = None,
) -> dict[str, object]:
    overrides: dict[str, object] = {}
    if provider is not None:
        overrides["provider"] = provider
    if base_url is not None:
        overrides["base_url"] = base_url
    if model is not None:
        overrides["model"] = model
    if photo_enhance is not None:
        overrides["photo_enhance"] = photo_enhance
    return overrides


def _accepts_keyword(func: object, name: str) -> bool:
    """True when ``func`` declares ``name`` or takes arbitrary keyword args."""
    try:
        parameters = inspectlib.signature(func).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(
        parameter.kind is inspectlib.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _parse_enhance(value: str | None) -> str | None:
    """Normalize ``--enhance`` case-insensitively; reject unknown values with exit 2."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized not in _ENHANCE_VALUES:
        _stderr_console().print(
            f"[bold red]Error:[/bold red] invalid enhance mode {value!r}; "
            "use auto/on/off"
        )
        raise typer.Exit(code=2)
    return normalized


def _artifact_table(result: ExportResult) -> Table:
    table = Table(title="Export artifacts", show_lines=False)
    table.add_column("Format")
    table.add_column("Engine")
    table.add_column("Size")
    table.add_column("Path")
    for artifact in result.artifacts:
        table.add_row(
            str(artifact.format),
            artifact.engine,
            f"{artifact.size_bytes:,} B",
            artifact.path,
        )
    return table


def _print_result(result: PipelineResult) -> None:
    out = _console()
    out.print(
        f"[bold green]Job complete[/bold green] {result.job_id} "
        f"({result.manifest.detected_mode} mode)"
    )
    out.print(
        f"Keyframes: {len(result.keyframes)} | Batches: {len(result.batches)} | "
        f"Blocks: {len(result.document.blocks)}"
    )
    out.print(f"Work directory: {result.work_dir}")
    if result.export_result.artifacts:
        out.print(_artifact_table(result.export_result))
    if result.export_result.provenance_path:
        out.print(f"Provenance: {result.export_result.provenance_path}")


def _print_inspect(report: InspectReport) -> None:
    meta = report.video_meta
    table = Table(title="Video inspection", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Path", meta.path)
    table.add_row("Duration", f"{meta.duration_sec:.2f} s")
    table.add_row("Resolution", f"{meta.width}x{meta.height}")
    table.add_row("FPS", f"{meta.fps:.3f} (avg {meta.avg_fps:.3f}{', VFR' if meta.is_vfr else ''})")
    table.add_row("Codec", meta.codec or "unknown")
    table.add_row("File size", f"{meta.file_size_bytes:,} B")
    table.add_row("Partial SHA-256", meta.sha256_head)
    table.add_row("Detected mode", str(report.detected_mode))
    table.add_row(
        "ROI",
        f"{report.roi.width}x{report.roi.height} at ({report.roi.x},{report.roi.y}) "
        f"sticky {report.roi.sticky_top_px}/{report.roi.sticky_bottom_px} "
        f"scrollbar {report.roi.scrollbar_right_px} conf {report.roi.confidence:.2f}",
    )
    table.add_row("Estimated keyframes", str(report.estimated_keyframes))
    table.add_row("Estimated batches", str(report.estimated_batches))
    table.add_row("Estimated prompt tokens", f"{report.estimated_prompt_tokens:,}")
    if report.roi_preview_path:
        table.add_row("ROI preview", report.roi_preview_path)
    stats = report.sample_frame_stats
    if stats:
        table.add_row("Active transition ratio", str(stats.get("active_transition_ratio", "-")))
        table.add_row("Mean changed area", str(stats.get("mean_changed_area_ratio", "-")))
        table.add_row("Mean |scroll dy|", str(stats.get("mean_abs_shift_dy", "-")))
    _console().print(table)


def _print_scan(result: ScanResult) -> None:
    out = _console()
    manifest = result.manifest
    out.print(
        f"[bold green]Scan complete[/bold green] {result.job_id} "
        f"({manifest.detected_mode} mode)"
    )
    out.print(
        f"Keyframes: {len(result.keyframes)} | Planned batches: {manifest.total_batches}"
    )
    out.print(f"Work directory: {result.work_dir}")
    out.print(f"Batch plan: {result.plan_path}")


def _scan_payload(result: ScanResult) -> dict[str, object]:
    return {
        "job_id": result.job_id,
        "work_dir": str(result.work_dir),
        "plan_path": str(result.plan_path),
        "keyframe_count": len(result.keyframes),
        "batch_count": result.manifest.total_batches,
        "manifest": result.manifest.model_dump(mode="json"),
    }


def _print_benchmarks(metrics: list[BenchmarkMetrics]) -> None:
    table = Table(title="Synthetic benchmarks", show_lines=False)
    table.add_column("Scenario")
    table.add_column("Passed")
    table.add_column("Keyframes", justify="right")
    table.add_column("Coverage", justify="right")
    table.add_column("Recall", justify="right")
    table.add_column("Dup", justify="right")
    table.add_column("Headings", justify="right")
    table.add_column("Table", justify="right")
    table.add_column("Code", justify="right")
    table.add_column("LaTeX", justify="right")
    table.add_column("Peak MB", justify="right")
    table.add_column("Secs", justify="right")
    for metric in metrics:
        table.add_row(
            metric.scenario_name,
            "[green]yes[/green]" if metric.passed else "[red]no[/red]",
            str(metric.keyframe_count),
            f"{metric.expected_section_coverage:.2f}",
            f"{metric.text_recall:.2f}",
            f"{metric.duplication_rate:.2f}",
            f"{metric.heading_accuracy:.2f}",
            f"{metric.table_fidelity:.2f}",
            f"{metric.code_fidelity:.2f}",
            f"{metric.latex_fidelity:.2f}",
            f"{metric.peak_rss_mb:.1f}",
            f"{metric.elapsed_sec:.2f}",
        )
    _console().print(table)


def _print_batch_result(result: BatchCollectionResult) -> None:
    out = _console()
    err = _stderr_console()
    done = sum(1 for item in result.items if item.status == "done")
    failed = sum(1 for item in result.items if item.status == "failed")
    out.print(
        f"[bold green]Batch complete[/bold green] {result.collection_id} "
        f"({done}/{len(result.items)} succeeded"
        + (f", [red]{failed} failed[/red]" if failed else "")
        + ")"
    )
    table = Table(title=f"Collection: {result.title}", show_lines=False)
    table.add_column("#", justify="right")
    table.add_column("Kind")
    table.add_column("Chapter")
    table.add_column("Status")
    table.add_column("Keyframes", justify="right")
    table.add_column("Blocks", justify="right")
    table.add_column("Footnotes", justify="right")
    for item in result.items:
        status_markup = (
            "[green]done[/green]" if item.status == "done" else f"[red]{item.status}[/red]"
        )
        table.add_row(
            str(item.index + 1),
            item.kind,
            item.chapter_title,
            status_markup,
            str(item.keyframe_count),
            str(item.block_count),
            str(item.subtitle_footnotes_added),
        )
    out.print(table)
    out.print(f"Work directory: {result.work_dir}")
    if result.export_result.artifacts:
        out.print(_artifact_table(result.export_result))
    out.print(f"Collection provenance: {result.provenance_path}")
    if result.report_artifact is not None:
        out.print(f"Inspection report: {result.report_artifact.path}")
    for warning in result.warnings:
        err.print(f"[yellow]Warning:[/yellow] {warning}")


__all__ = [
    "console",
    "stderr_console",
    "_ENHANCE_VALUES",
    "_accepts_keyword",
    "_artifact_table",
    "_parse_dewarp",
    "_parse_enhance",
    "_parse_provider",
    "_parse_sort_mode",
    "_print_batch_result",
    "_print_benchmarks",
    "_print_inspect",
    "_print_result",
    "_print_scan",
    "_recognition_overrides",
    "_scan_payload",
]
