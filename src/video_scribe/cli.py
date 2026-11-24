"""Typer + Rich command line interface."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from video_scribe import __version__
from video_scribe.config import AppConfig, load_config
from video_scribe.pipeline import PipelineResult, VideoScribePipeline
from video_scribe.schemas.document_ir import DiagramMode
from video_scribe.schemas.export import ExportFormat, ExportResult
from video_scribe.schemas.pipeline import InspectReport
from video_scribe.schemas.video import MotionMode

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="High-fidelity structured document extraction from screen recordings.",
)
console = Console()


def _load_config(config_path: Path | None) -> AppConfig:
    try:
        return load_config(config_path)
    except Exception as exc:
        console.print(f"[bold red]Config error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc


def _pipeline(config_path: Path | None, *, work_root: Path | None = None) -> VideoScribePipeline:
    return VideoScribePipeline(
        _load_config(config_path),
        work_root=work_root,
        progress=lambda message: console.print(f"[dim]{message}[/dim]"),
    )


def _fail(exc: Exception) -> None:
    console.print(f"[bold red]Error:[/bold red] {exc}")
    raise typer.Exit(code=1) from exc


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
    console.print(
        f"[bold green]Job complete[/bold green] {result.job_id} "
        f"({result.manifest.detected_mode} mode)"
    )
    console.print(
        f"Keyframes: {len(result.keyframes)} | Batches: {len(result.batches)} | "
        f"Blocks: {len(result.document.blocks)}"
    )
    console.print(f"Work directory: {result.work_dir}")
    if result.export_result.artifacts:
        console.print(_artifact_table(result.export_result))
    if result.export_result.provenance_path:
        console.print(f"Provenance: {result.export_result.provenance_path}")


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
    console.print(table)


@app.command()
def inspect(
    video: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, help="Screen-recording video to inspect"),
    ],
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    roi_preview: Annotated[
        Path | None,
        typer.Option("--roi-preview", help="Write an annotated ROI preview PNG here"),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the InspectReport as JSON")
    ] = False,
) -> None:
    """Probe metadata, detect ROI, and estimate keyframe/batch/token counts."""
    pipeline = _pipeline(config)
    try:
        report = pipeline.inspect(video, roi_preview_path=roi_preview)
    except Exception as exc:
        _fail(exc)
        return
    if as_json:
        console.print_json(report.model_dump_json())
    else:
        _print_inspect(report)


@app.command()
def extract(
    video: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, help="Screen-recording video to extract"),
    ],
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    mode: Annotated[
        str,
        typer.Option("--mode", help="Motion mode: auto, page, or scroll"),
    ] = "auto",
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Explicit job id (default: timestamped)")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Job state directory override")
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Export output directory")
    ] = None,
) -> None:
    """Run the full pipeline: probe, scan, recognize, stitch, and export."""
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        console.print(f"[bold red]Error:[/bold red] invalid mode {mode!r}; use auto/page/scroll")
        raise typer.Exit(code=2) from None
    pipeline = _pipeline(config)
    try:
        result = pipeline.extract(
            video,
            job_id=job_id,
            mode=requested_mode,
            work_dir=work_dir,
            output_dir=output_dir,
        )
    except Exception as exc:
        _fail(exc)
        return
    _print_result(result)


@app.command()
def resume(
    job_id: Annotated[
        str | None, typer.Argument(help="Job id under the work root (or use --work-dir)")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Existing job state directory")
    ] = None,
    video: Annotated[
        Path | None, typer.Option("--video", help="Override the source video path")
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Export output directory")
    ] = None,
) -> None:
    """Resume an interrupted or completed job without repeating cached VLM calls."""
    pipeline = _pipeline(config)
    try:
        result = pipeline.resume(
            job_id,
            work_dir=work_dir,
            video_path=video,
            output_dir=output_dir,
        )
    except Exception as exc:
        _fail(exc)
        return
    _print_result(result)


@app.command("export")
def export_command(
    job_id: Annotated[
        str | None, typer.Argument(help="Job id under the work root (or use --work-dir)")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Existing job state directory")
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Export output directory")
    ] = None,
    formats: Annotated[
        list[str] | None,
        typer.Option("--format", "-f", help="Output format: md, docx, json (repeatable)"),
    ] = None,
    diagram_mode: Annotated[
        str | None,
        typer.Option(
            "--diagram-mode",
            help="Figure rendering: hybrid, crop, or mermaid (default: config value)",
        ),
    ] = None,
) -> None:
    """Re-export a stored merged document offline (no video or VLM calls)."""
    app_config = _load_config(config)
    try:
        summary = app_config.export
        if formats:
            parsed_formats = [ExportFormat(value.lower()) for value in formats]
            summary = summary.model_copy(update={"formats": parsed_formats})
        if diagram_mode is not None:
            summary = summary.model_copy(
                update={"diagram_mode": DiagramMode(diagram_mode.lower())}
            )
    except ValueError as exc:
        console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=2) from None
    pipeline = VideoScribePipeline(
        app_config,
        progress=lambda message: console.print(f"[dim]{message}[/dim]"),
    )
    try:
        result = pipeline.re_export(
            job_id,
            work_dir=work_dir,
            output_dir=output_dir,
            options=summary,
        )
    except Exception as exc:
        _fail(exc)
        return
    console.print(_artifact_table(result))
    if result.provenance_path:
        console.print(f"Provenance: {result.provenance_path}")


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"video-scribe {__version__}")


def main() -> None:  # pragma: no cover - console entry point
    app()


if __name__ == "__main__":  # pragma: no cover
    app()
