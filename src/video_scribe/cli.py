"""Typer + Rich command line interface."""

from __future__ import annotations

import dataclasses
import json
import webbrowser
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.table import Table

from video_scribe import __version__
from video_scribe.cancellation import JobCancelledError
from video_scribe.cli_helpers import (
    _ENHANCE_VALUES as _ENHANCE_VALUES,
)
from video_scribe.cli_helpers import (
    _accepts_keyword,
    _artifact_table,
    _parse_dewarp,
    _parse_enhance,
    _parse_provider,
    _parse_sort_mode,
    _print_batch_result,
    _print_benchmarks,
    _print_inspect,
    _print_result,
    _print_scan,
    _recognition_overrides,
    _scan_payload,
    console,
    stderr_console,
)
from video_scribe.cli_privacy import (
    EXIT_BLOCKED,
    EXIT_LOCAL_ONLY,
    exit_code_for_privacy_error,
    load_privacy_authorization_file,
    privacy_app,
    resolve_cli_privacy_config,
)
from video_scribe.config import PROVIDER_OR_PRESET_NAMES, AppConfig, load_config
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.export.review_server import ReviewSyncServer
from video_scribe.ingest.images import IMAGE_SORT_MODES
from video_scribe.pipeline import PipelineError, PipelineResult, VideoScribePipeline
from video_scribe.recognition.openai_vlm import check_vlm_endpoint, is_local_endpoint
from video_scribe.revision import RevisionError
from video_scribe.schemas.document_ir import DiagramMode
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.video import MotionMode
from video_scribe.state.store import StateStoreError

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="High-fidelity structured document extraction from screen recordings.",
)
app.add_typer(privacy_app, name="privacy")


def _load_config(
    config_path: Path | None,
    *,
    recognition_overrides: dict[str, object] | None = None,
    studio_config_dir: Path | None = None,
    privacy_overrides: dict[str, object] | None = None,
    privacy_policy_path: Path | None = None,
) -> AppConfig:
    try:
        return load_config(
            config_path,
            recognition_overrides=recognition_overrides,
            studio_config_dir=studio_config_dir,
            privacy_overrides=privacy_overrides,
            privacy_policy_path=privacy_policy_path,
        )
    except Exception as exc:
        stderr_console.print(f"[bold red]Config error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc


def _pipeline(
    config_path: Path | None,
    *,
    recognition_overrides: dict[str, object] | None = None,
    work_root: Path | None = None,
    progress_to_stderr: bool = False,
    privacy_mode: str | None = None,
    privacy_policy: Path | None = None,
    privacy_auth: Path | None = None,
    watermark_attenuation: str | None = None,
    processing_profile: str | None = None,
    local_ocr: str = "auto",
) -> VideoScribePipeline:
    """Build a pipeline whose progress lines stay off stdout when JSON is requested."""
    progress_console = stderr_console if progress_to_stderr else console
    base = _load_config(config_path, recognition_overrides=recognition_overrides)
    privacy_overrides: dict[str, object] | None = None
    privacy_authorization = None
    if (
        privacy_mode
        or privacy_policy
        or privacy_auth
        or watermark_attenuation is not None
        or processing_profile is not None
    ):
        try:
            effective = resolve_cli_privacy_config(
                base,
                privacy_mode=privacy_mode,
                privacy_policy=privacy_policy,
                privacy_auth=privacy_auth,
                watermark_attenuation=watermark_attenuation,
                processing_profile=processing_profile,
            )
        except ValueError as exc:
            stderr_console.print(f"[bold red]Config error:[/bold red] {exc}")
            raise typer.Exit(code=2) from exc
        privacy_overrides = effective.model_dump(mode="json")
        if privacy_auth is not None:
            privacy_authorization = load_privacy_authorization_file(Path(privacy_auth))
    return VideoScribePipeline(
        _load_config(
            config_path,
            recognition_overrides=recognition_overrides,
            privacy_overrides=privacy_overrides,
            privacy_policy_path=privacy_policy,
        ),
        work_root=work_root,
        progress=lambda message: progress_console.print(f"[dim]{message}[/dim]"),
        privacy_authorization=privacy_authorization,
        privacy_local_ocr=_ensure_local_ocr_available(local_ocr),
    )


_CLASSIFIED_ERRORS: tuple[type[BaseException], ...] = (
    JobCancelledError,
    PipelineError,
    RevisionError,
    StateStoreError,
    ValueError,
    FileNotFoundError,
    OSError,
)


def _parse_local_ocr(value: str) -> Literal["off", "auto", "on"]:
    normalized = str(value).strip().lower()
    if normalized not in {"off", "auto", "on"}:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid --local-ocr {value!r}; use off/auto/on"
        )
        raise typer.Exit(code=2)
    return normalized  # type: ignore[return-value]


def _ensure_local_ocr_available(value: str) -> Literal["off", "auto", "on"]:
    """Fail closed (exit 12) when ``--local-ocr on`` lacks its local engine.

    Explicitly requesting local OCR must never silently degrade to no OCR, even
    on commands that would not otherwise touch the Privacy Shield pipeline.
    """
    mode = _parse_local_ocr(value)
    if mode != "on":
        return mode
    from video_scribe.privacy.models import PrivacyValidationError
    from video_scribe.privacy.ocr_adapter import resolve_local_ocr_provider

    try:
        resolve_local_ocr_provider(mode)
    except PrivacyValidationError as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_BLOCKED) from exc
    return mode


def _parse_export_formats(formats: list[str] | None) -> list[ExportFormat] | None:
    if not formats:
        return None
    parsed: list[ExportFormat] = []
    seen: set[ExportFormat] = set()
    for raw in formats:
        for item in raw.split(","):
            token = item.strip().lower()
            if not token:
                continue
            try:
                fmt = ExportFormat(token)
            except ValueError as exc:
                stderr_console.print(f"[bold red]Error:[/bold red] {exc}")
                raise typer.Exit(code=2) from None
            if fmt not in seen:
                seen.add(fmt)
                parsed.append(fmt)
    if not parsed:
        stderr_console.print("[bold red]Error:[/bold red] --format cannot be empty")
        raise typer.Exit(code=2) from None
    return parsed


def _apply_export_formats(
    pipeline: VideoScribePipeline, parsed_formats: list[ExportFormat] | None
) -> None:
    if not parsed_formats or not hasattr(pipeline, "config"):
        return
    pipeline.config = pipeline.config.model_copy(
        update={
            "export": pipeline.config.export.model_copy(
                update={"formats": list(parsed_formats)}
            )
        }
    )


def _fail(exc: Exception) -> None:
    """Print a classified, user-facing error and exit with code 1."""
    from video_scribe.privacy import PrivacyError

    if isinstance(exc, PrivacyError):
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc))
    if isinstance(exc, JobCancelledError):
        stderr_console.print(f"[bold yellow]Cancelled:[/bold yellow] {exc}")
    elif isinstance(exc, (PipelineError, RevisionError, StateStoreError)):
        stderr_console.print(f"[bold red]Error:[/bold red] {exc}")
    elif isinstance(exc, FileNotFoundError):
        stderr_console.print(f"[bold red]Error: file not found:[/bold red] {exc}")
    elif isinstance(exc, OSError):
        stderr_console.print(f"[bold red]Error: I/O failure:[/bold red] {exc}")
    elif isinstance(exc, ValueError):
        stderr_console.print(f"[bold red]Error: invalid input:[/bold red] {exc}")
    else:
        stderr_console.print(f"[bold red]Error:[/bold red] {exc}")
    raise typer.Exit(code=1)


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
    pipeline = _pipeline(config, progress_to_stderr=as_json)
    try:
        report = pipeline.inspect(video, roi_preview_path=roi_preview)
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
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
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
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
    formats: Annotated[
        list[str] | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Figure enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
    local_ocr: Annotated[
        str,
        typer.Option("--local-ocr", help="Local offline OCR: off, auto, on"),
    ] = "auto",
) -> None:
    """Run the full pipeline: probe, scan, recognize, stitch, and export."""
    enhance_value = _parse_enhance(enhance)
    provider_value = _parse_provider(provider)
    recognition_overrides = _recognition_overrides(
        provider=provider_value,
        base_url=base_url,
        model=model,
        photo_enhance=enhance_value,
    )
    parsed_formats = _parse_export_formats(formats)
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid mode {mode!r}; use auto/page/scroll"
        )
        raise typer.Exit(code=2) from None
    pipeline = _pipeline(
        config,
        recognition_overrides=recognition_overrides,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        privacy_auth=privacy_auth,
        watermark_attenuation=watermark_attenuation,
        processing_profile=processing_profile,
        local_ocr=local_ocr,
    )
    _apply_export_formats(pipeline, parsed_formats)
    try:
        extract_kwargs: dict[str, object] = {
            "job_id": job_id,
            "mode": requested_mode,
            "work_dir": work_dir,
            "output_dir": output_dir,
        }
        if _accepts_keyword(pipeline.extract, "photo_enhance"):
            extract_kwargs["photo_enhance"] = enhance_value
        result = pipeline.extract(video, **extract_kwargs)  # type: ignore[arg-type]
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    _print_result(result)


@app.command()
def scan(
    video: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, help="Screen-recording video to scan"),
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
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the scan result as JSON")
    ] = False,
) -> None:
    """Scan keyframes offline and write ``batches_plan.json`` (no VLM calls)."""
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid mode {mode!r}; use auto/page/scroll"
        )
        raise typer.Exit(code=2) from None
    pipeline = _pipeline(config, progress_to_stderr=as_json)
    try:
        result = pipeline.scan(
            video,
            job_id=job_id,
            mode=requested_mode,
            work_dir=work_dir,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    if as_json:
        typer.echo(json.dumps(_scan_payload(result), ensure_ascii=False, indent=2))
    else:
        _print_scan(result)


@app.command(name="extract-images")
def extract_images(
    inputs: Annotated[
        list[Path],
        typer.Argument(help="Ordered image files or directories containing document photos"),
    ],
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
    ] = None,
    mode: Annotated[
        str,
        typer.Option("--mode", help="Layout mode: page, scroll, or auto (auto -> page)"),
    ] = "page",
    sort: Annotated[
        str,
        typer.Option("--sort", help="Photo ordering: " + ", ".join(IMAGE_SORT_MODES)),
    ] = "auto",
    recursive: Annotated[
        bool,
        typer.Option("--recursive", "-r", help="Recurse into subdirectories when scanning"),
    ] = False,
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Explicit job id (default: timestamped)")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Job state directory override")
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Export output directory")
    ] = None,
    formats: Annotated[
        list[str] | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Photo enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    dedup_burst: Annotated[
        bool | None,
        typer.Option(
            "--dedup-burst/--no-dedup-burst",
            help="Prune consecutive duplicate/blurry burst retakes, keeping sharpest shot",
        ),
    ] = None,
    dewarp: Annotated[
        str | None,
        typer.Option(
            "--dewarp",
            help="4-point document perspective rectification: auto, on, or off",
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
    local_ocr: Annotated[
        str,
        typer.Option("--local-ocr", help="Local offline OCR: off, auto, on"),
    ] = "auto",
) -> None:
    """Reconstruct Markdown/Word documents directly from ordered document photos."""
    enhance_value = _parse_enhance(enhance)
    dewarp_value = _parse_dewarp(dewarp)
    provider_value = _parse_provider(provider)
    sort_value = _parse_sort_mode(sort)
    recognition_overrides = _recognition_overrides(
        provider=provider_value,
        base_url=base_url,
        model=model,
        photo_enhance=enhance_value,
    )
    parsed_formats = _parse_export_formats(formats)
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid mode {mode!r}; use page/scroll/auto"
        )
        raise typer.Exit(code=2) from None
    pipeline = _pipeline(
        config,
        recognition_overrides=recognition_overrides,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        privacy_auth=privacy_auth,
        watermark_attenuation=watermark_attenuation,
        processing_profile=processing_profile,
        local_ocr=local_ocr,
    )
    _apply_export_formats(pipeline, parsed_formats)
    try:
        extract_kwargs: dict[str, object] = {
            "job_id": job_id,
            "mode": requested_mode,
            "sort_mode": sort_value,
            "recursive": recursive,
            "work_dir": work_dir,
            "output_dir": output_dir,
            "photo_enhance": enhance_value,
        }
        if _accepts_keyword(pipeline.extract_images, "dedup_burst"):
            extract_kwargs["dedup_burst"] = dedup_burst
        if _accepts_keyword(pipeline.extract_images, "dewarp"):
            extract_kwargs["dewarp"] = dewarp_value
        result = pipeline.extract_images(inputs, **extract_kwargs)  # type: ignore[arg-type]
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    _print_result(result)


@app.command(name="scan-images")
def scan_images(
    inputs: Annotated[
        list[Path],
        typer.Argument(help="Ordered image files or directories containing document photos"),
    ],
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    mode: Annotated[
        str,
        typer.Option("--mode", help="Layout mode: page, scroll, or auto (auto -> page)"),
    ] = "page",
    sort: Annotated[
        str,
        typer.Option("--sort", help="Photo ordering: " + ", ".join(IMAGE_SORT_MODES)),
    ] = "auto",
    recursive: Annotated[
        bool,
        typer.Option("--recursive", "-r", help="Recurse into subdirectories when scanning"),
    ] = False,
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Explicit job id (default: timestamped)")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Job state directory override")
    ] = None,
    dedup_burst: Annotated[
        bool | None,
        typer.Option(
            "--dedup-burst/--no-dedup-burst",
            help="Prune consecutive duplicate/blurry burst retakes, keeping sharpest shot",
        ),
    ] = None,
    dewarp: Annotated[
        str | None,
        typer.Option(
            "--dewarp",
            help="4-point document perspective rectification: auto, on, or off",
        ),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the scan result as JSON")
    ] = False,
) -> None:
    """Ingest ordered photos offline and write ``batches_plan.json`` (no VLM calls)."""
    sort_value = _parse_sort_mode(sort)
    dewarp_value = _parse_dewarp(dewarp)
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid mode {mode!r}; use page/scroll/auto"
        )
        raise typer.Exit(code=2) from None
    pipeline = _pipeline(config, progress_to_stderr=as_json)
    try:
        scan_kwargs: dict[str, object] = {
            "job_id": job_id,
            "mode": requested_mode,
            "sort_mode": sort_value,
            "recursive": recursive,
            "work_dir": work_dir,
        }
        if _accepts_keyword(pipeline.scan_images, "dedup_burst"):
            scan_kwargs["dedup_burst"] = dedup_burst
        if _accepts_keyword(pipeline.scan_images, "dewarp"):
            scan_kwargs["dewarp"] = dewarp_value
        result = pipeline.scan_images(inputs, **scan_kwargs)  # type: ignore[arg-type]
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    if as_json:
        typer.echo(json.dumps(_scan_payload(result), ensure_ascii=False, indent=2))
    else:
        _print_scan(result)


@app.command()
def resume(
    job_id: Annotated[
        str | None, typer.Argument(help="Job id under the work root (or use --work-dir)")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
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
    formats: Annotated[
        list[str] | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
    local_ocr: Annotated[
        str,
        typer.Option("--local-ocr", help="Local offline OCR: off, auto, on"),
    ] = "auto",
) -> None:
    """Resume an interrupted or completed job without repeating cached VLM calls."""
    provider_value = _parse_provider(provider)
    parsed_formats = _parse_export_formats(formats)
    pipeline = _pipeline(
        config,
        recognition_overrides=_recognition_overrides(
            provider=provider_value, base_url=base_url, model=model
        ),
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        privacy_auth=privacy_auth,
        watermark_attenuation=watermark_attenuation,
        processing_profile=processing_profile,
        local_ocr=local_ocr,
    )
    _apply_export_formats(pipeline, parsed_formats)
    try:
        result = pipeline.resume(
            job_id,
            work_dir=work_dir,
            video_path=video,
            output_dir=output_dir,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    _print_result(result)


@app.command("import-batches")
def import_batches_command(
    batches_path: Annotated[
        Path, typer.Argument(exists=True, help="Batch JSON file or directory of JSON files")
    ],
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
    no_export: Annotated[
        bool,
        typer.Option("--no-export", help="Import batches only; skip stitching and export"),
    ] = False,
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Figure enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
) -> None:
    """Import externally recognized batches and stitch/export without a VLM."""
    enhance_value = _parse_enhance(enhance)
    pipeline = _pipeline(
        config,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        privacy_auth=privacy_auth,
        watermark_attenuation=watermark_attenuation,
        processing_profile=processing_profile,
    )
    try:
        import_kwargs: dict[str, object] = {
            "work_dir": work_dir,
            "output_dir": output_dir,
            "run_stitch_export": not no_export,
        }
        if _accepts_keyword(pipeline.import_batches, "photo_enhance"):
            import_kwargs["photo_enhance"] = enhance_value
        result = pipeline.import_batches(
            batches_path, job_id, **import_kwargs  # type: ignore[arg-type]
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    if isinstance(result, PipelineResult):
        _print_result(result)
    else:
        console.print(
            f"[bold green]Imported[/bold green] {len(result)} batches "
            f"(stitch/export skipped)"
        )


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
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    diagram_mode: Annotated[
        str | None,
        typer.Option(
            "--diagram-mode",
            help="Figure rendering: hybrid, crop, or mermaid (default: config value)",
        ),
    ] = None,
    render_mermaid: Annotated[
        bool | None,
        typer.Option(
            "--render-mermaid/--no-render-mermaid",
            help="Render Mermaid diagrams to high-DPI PNG for Word (default: config value)",
        ),
    ] = None,
    mermaid_svg: Annotated[
        bool | None,
        typer.Option(
            "--mermaid-svg/--no-mermaid-svg",
            help="Also export sanitized Mermaid SVGs for Markdown (default: config value)",
        ),
    ] = None,
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Figure enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    prefer_clean_figures: Annotated[
        bool | None,
        typer.Option(
            "--prefer-clean-figures/--keep-original-figures",
            help=(
                "Reuse verified clean Z1 figures for local exports when available "
                "(default: config value; sanitized views always enforce Z1)"
            ),
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
) -> None:
    """Re-export a stored merged document offline (no video or VLM calls)."""
    enhance_value = _parse_enhance(enhance)
    pipeline = _pipeline(
        config,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        processing_profile=processing_profile,
    )
    app_config = pipeline.config
    try:
        summary = app_config.export
        if formats:
            parsed_formats = [ExportFormat(value.lower()) for value in formats]
            summary = summary.model_copy(update={"formats": parsed_formats})
        if diagram_mode is not None:
            summary = summary.model_copy(
                update={"diagram_mode": DiagramMode(diagram_mode.lower())}
            )
        if render_mermaid is not None:
            summary = summary.model_copy(
                update={"render_mermaid_for_docx": render_mermaid}
            )
        if mermaid_svg is not None:
            summary = summary.model_copy(update={"export_mermaid_svg": mermaid_svg})
        if enhance_value is not None:
            summary = summary.model_copy(update={"photo_enhance": enhance_value})
        if prefer_clean_figures is not None:
            summary = summary.model_copy(
                update={"prefer_clean_z1_figures": prefer_clean_figures}
            )
    except ValueError as exc:
        console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=2) from None
    try:
        result = pipeline.re_export(
            job_id,
            work_dir=work_dir,
            output_dir=output_dir,
            options=summary,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    console.print(_artifact_table(result))
    if result.provenance_path:
        console.print(f"Provenance: {result.provenance_path}")


@app.command("report")
def report_command(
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
        Path | None, typer.Option("--output", "-o", help="Report output directory")
    ] = None,
    embed_keyframes: Annotated[
        bool,
        typer.Option(
            "--embed-keyframes",
            help="Inline keyframes and figures as base64 data URIs (single self-contained file)",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the report summary as pure JSON on stdout")
    ] = False,
    lang: Annotated[
        str,
        typer.Option(
            "--lang",
            "-l",
            help="Report UI initial language: zh or en (page also has live toggle)",
        ),
    ] = "zh",
    serve: Annotated[
        bool,
        typer.Option(
            "--serve",
            help="Serve the report over 127.0.0.1 with automatic <work-dir>/review.json sync",
        ),
    ] = False,
    port: Annotated[
        int,
        typer.Option(
            "--port",
            help="Loopback port for --serve (0 = auto-pick free port)",
        ),
    ] = 0,
    no_open: Annotated[
        bool,
        typer.Option(
            "--no-open",
            help="With --serve, do not automatically open the browser",
        ),
    ] = False,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
) -> None:
    """Render the offline interactive HTML inspection report (no video or VLM calls)."""

    def usage_error(message: str) -> None:
        stderr_console.print(f"[bold red]Error:[/bold red] {message}")
        raise typer.Exit(code=2)

    normalized_lang = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if normalized_lang not in SUPPORTED_REPORT_LOCALES:
        usage_error(
            f"Unsupported report language {lang!r}; "
            f"supported: {', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    if serve and as_json:
        usage_error("--serve cannot be combined with --json")
    if not serve and (port != 0 or no_open):
        usage_error("--port and --no-open are only valid with --serve")
    if port < 0 or port > 65535:
        usage_error(f"Invalid --port {port}; expected an integer between 0 and 65535")

    pipeline = _pipeline(
        config,
        progress_to_stderr=as_json,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        processing_profile=processing_profile,
    )
    resolved_work_dir: Path | None = None
    served_job_id: str | None = None
    try:
        if serve:
            resolved_work_dir, served_job_id = pipeline.resolve_report_serve_target(
                job_id, work_dir=work_dir
            )
            artifact = pipeline.generate_report(
                None,
                work_dir=resolved_work_dir,
                output_dir=output_dir,
                embed_keyframes=embed_keyframes,
                locale=normalized_lang,
            )
        else:
            artifact = pipeline.generate_report(
                job_id,
                work_dir=work_dir,
                output_dir=output_dir,
                embed_keyframes=embed_keyframes,
                locale=normalized_lang,
            )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return

    if as_json:
        payload = {
            "path": str(artifact.path),
            "size_bytes": artifact.size_bytes,
            "keyframe_count": artifact.keyframe_count,
            "block_count": artifact.block_count,
            "seam_count": artifact.seam_count,
            "warning_count": artifact.warning_count,
            "thumbs_dir": str(artifact.thumbs_dir) if artifact.thumbs_dir else None,
            "embedded_keyframes": artifact.embedded_keyframes,
            "warnings": list(artifact.warnings),
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    table = Table(title="Inspection report", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Report", str(artifact.path))
    table.add_row("Size", f"{artifact.size_bytes:,} B")
    table.add_row("Keyframes", str(artifact.keyframe_count))
    table.add_row("Blocks", str(artifact.block_count))
    table.add_row("Seams", str(artifact.seam_count))
    table.add_row("Warnings", str(artifact.warning_count))
    table.add_row(
        "Thumbnails",
        "embedded data URIs" if artifact.embedded_keyframes else str(artifact.thumbs_dir or "none"),
    )
    console.print(table)
    for warning in artifact.warnings:
        stderr_console.print(f"[yellow]Warning:[/yellow] {warning}")

    if serve:
        assert resolved_work_dir is not None and served_job_id is not None
        try:
            server = ReviewSyncServer(
                job_id=served_job_id,
                work_dir=resolved_work_dir,
                report_path=artifact.path,
                port=port,
            )
        except _CLASSIFIED_ERRORS as exc:
            _fail(exc)
            return
        except Exception as exc:
            _fail(exc)
            return
        console.print(f"[bold green]Live review sync ready:[/bold green] {server.url}")
        console.print(f"Auto-sync file: {server.review_path}")
        console.print("Press Ctrl+C to stop.")
        if not no_open:
            try:
                webbrowser.open(server.url)
            except Exception as exc:
                stderr_console.print(
                    f"[yellow]Warning:[/yellow] Could not open browser automatically: {exc}"
                )
        try:
            server.serve_forever()
            if server.stopped_by_client:
                console.print(
                    "\n[bold green]Review finished:[/bold green] "
                    f"live sync server stopped from browser ({server.review_path})."
                )
        except KeyboardInterrupt:
            console.print("\n[dim]Live review sync server stopped.[/dim]")
        finally:
            server.stop()


@app.command("revise")
def revise_command(
    job_id: Annotated[
        str | None, typer.Argument(help="Job id under the work root (or use --work-dir)")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Existing job state directory")
    ] = None,
    review: Annotated[
        Path | None,
        typer.Option("--review", "-r", help="Offline review JSON exported by the report"),
    ] = None,
    plan_only: Annotated[
        bool,
        typer.Option("--plan-only", help="Write revision_plan.json only (no VLM calls)"),
    ] = False,
    apply_patch: Annotated[
        Path | None,
        typer.Option("--apply-patch", help="Apply a revision patch JSON atomically"),
    ] = None,
    vlm: Annotated[
        bool,
        typer.Option("--vlm", help="Ask the VLM to revise every actionable block"),
    ] = False,
    plan_out: Annotated[
        Path | None,
        typer.Option(
            "--plan-out", help="Plan output path (default: <work-dir>/revision_plan.json)"
        ),
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Export output directory")
    ] = None,
    formats: Annotated[
        list[str] | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    diagram_mode: Annotated[
        str | None,
        typer.Option(
            "--diagram-mode",
            help="Figure rendering: hybrid, crop, or mermaid (default: config value)",
        ),
    ] = None,
    render_mermaid: Annotated[
        bool | None,
        typer.Option(
            "--render-mermaid/--no-render-mermaid",
            help="Render Mermaid diagrams to high-DPI PNG for Word (default: config value)",
        ),
    ] = None,
    mermaid_svg: Annotated[
        bool | None,
        typer.Option(
            "--mermaid-svg/--no-mermaid-svg",
            help="Also export sanitized Mermaid SVGs for Markdown (default: config value)",
        ),
    ] = None,
    no_export: Annotated[
        bool, typer.Option("--no-export", help="Skip the cascade document re-export")
    ] = False,
    no_report: Annotated[
        bool, typer.Option("--no-report", help="Skip the cascade HTML report rebuild")
    ] = False,
    embed_keyframes: Annotated[
        bool,
        typer.Option(
            "--embed-keyframes",
            help="Inline keyframes and figures as base64 data URIs in the report",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the result as pure JSON on stdout")
    ] = False,
    lang: Annotated[
        str,
        typer.Option("--lang", "-l", help="Report UI language: zh or en"),
    ] = "zh",
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Figure enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
    local_ocr: Annotated[
        str,
        typer.Option("--local-ocr", help="Local offline OCR: off, auto, on"),
    ] = "auto",
) -> None:
    """Plan, apply, or VLM-revise extracted blocks from an offline review."""

    def usage_error(message: str) -> None:
        stderr_console.print(f"[bold red]Error:[/bold red] {message}")
        raise typer.Exit(code=2)

    modes = int(plan_only) + int(apply_patch is not None) + int(vlm)
    if modes != 1:
        usage_error("Specify exactly one of --plan-only, --apply-patch, or --vlm")
    if (plan_only or vlm) and review is None and job_id is None and work_dir is None:
        usage_error(
            "--plan-only and --vlm require --review, or a job_id/--work-dir containing review.json"
        )
    if plan_out is not None and not plan_only:
        usage_error("--plan-out is only valid with --plan-only")
    if plan_only and (
        no_export
        or no_report
        or formats
        or diagram_mode
        or embed_keyframes
        or render_mermaid is not None
        or mermaid_svg is not None
        or enhance is not None
    ):
        usage_error(
            "--plan-only only writes the plan; drop --no-export, --no-report, "
            "--format, --diagram-mode, --embed-keyframes, --render-mermaid, "
            "--mermaid-svg, and --enhance"
        )
    if not vlm and (
        provider is not None or base_url is not None or model is not None
    ):
        usage_error(
            "--provider, --base-url, and --model are only valid with --vlm"
        )
    normalized_lang = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if normalized_lang not in SUPPORTED_REPORT_LOCALES:
        usage_error(
            f"Unsupported report language {lang!r}; supported: "
            f"{', '.join(SUPPORTED_REPORT_LOCALES)}"
        )

    enhance_value = _parse_enhance(enhance)
    provider_value = _parse_provider(provider)
    recognition_overrides = _recognition_overrides(
        provider=provider_value,
        base_url=base_url,
        model=model,
        photo_enhance=enhance_value if vlm else None,
    )
    app_config = _load_config(config, recognition_overrides=recognition_overrides)
    privacy_authorization = None
    if (
        privacy_mode
        or privacy_policy
        or privacy_auth
        or watermark_attenuation is not None
        or processing_profile is not None
        or app_config.privacy.enabled
        or app_config.privacy.org_policy_locked_failure
    ):
        if privacy_auth is not None:
            privacy_authorization = load_privacy_authorization_file(Path(privacy_auth))
        try:
            effective_privacy = resolve_cli_privacy_config(
                app_config,
                privacy_mode=privacy_mode,
                privacy_policy=privacy_policy,
                privacy_auth=privacy_auth,
                watermark_attenuation=watermark_attenuation,
                processing_profile=processing_profile,
            )
        except ValueError as exc:
            stderr_console.print(f"[bold red]Error:[/bold red] {exc}")
            raise typer.Exit(code=2) from exc
        app_config = _load_config(
            config,
            recognition_overrides=recognition_overrides,
            privacy_overrides=effective_privacy.model_dump(mode="json"),
            privacy_policy_path=privacy_policy,
        )
    export_options = app_config.export
    try:
        if formats:
            export_options = export_options.model_copy(
                update={
                    "formats": [ExportFormat(value.lower()) for value in formats]
                }
            )
        if diagram_mode is not None:
            export_options = export_options.model_copy(
                update={"diagram_mode": DiagramMode(diagram_mode.lower())}
            )
        if render_mermaid is not None:
            export_options = export_options.model_copy(
                update={"render_mermaid_for_docx": render_mermaid}
            )
        if mermaid_svg is not None:
            export_options = export_options.model_copy(
                update={"export_mermaid_svg": mermaid_svg}
            )
    except ValueError as exc:
        usage_error(str(exc))

    progress_console = stderr_console if as_json else console
    pipeline = VideoScribePipeline(
        app_config,
        progress=lambda message: progress_console.print(f"[dim]{message}[/dim]"),
        privacy_authorization=privacy_authorization,
        privacy_local_ocr=_ensure_local_ocr_available(local_ocr),
    )

    if plan_only:
        try:
            plan = pipeline.plan_revision(
                review,
                job_id,
                work_dir=work_dir,
                plan_output_path=plan_out,
            )
        except _CLASSIFIED_ERRORS as exc:
            _fail(exc)
            return
        except Exception as exc:
            _fail(exc)
            return
        if as_json:
            typer.echo(
                json.dumps(
                    plan.model_dump(mode="json", by_alias=True),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        plan_path = (
            Path(plan_out)
            if plan_out is not None
            else Path(plan.work_dir) / "revision_plan.json"
        )
        table = Table(title="Revision plan", show_header=False)
        table.add_column("Field", style="bold cyan")
        table.add_column("Value")
        table.add_row("Job", plan.job_id)
        table.add_row("Plan", str(plan_path))
        table.add_row("Actionable", str(plan.summary.total_actionable))
        table.add_row("Matched", str(plan.summary.matched_blocks))
        table.add_row("Missing", ", ".join(plan.summary.missing_block_ids) or "none")
        table.add_row(
            "Batches", ", ".join(plan.summary.affected_batches) or "none"
        )
        console.print(table)
        return

    try:
        if apply_patch is not None:
            patch_kwargs: dict[str, object] = {
                "work_dir": work_dir,
                "output_dir": output_dir,
                "review_path": review,
                "export_options": export_options,
                "run_export": not no_export,
                "generate_report": not no_report,
                "report_locale": normalized_lang,
                "embed_keyframes": embed_keyframes,
            }
            if _accepts_keyword(pipeline.apply_revision_patch, "photo_enhance"):
                patch_kwargs["photo_enhance"] = enhance_value
            result = pipeline.apply_revision_patch(
                apply_patch, job_id, **patch_kwargs  # type: ignore[arg-type]
            )
        else:
            vlm_kwargs: dict[str, object] = {
                "work_dir": work_dir,
                "output_dir": output_dir,
                "export_options": export_options,
                "run_export": not no_export,
                "generate_report": not no_report,
                "report_locale": normalized_lang,
                "embed_keyframes": embed_keyframes,
            }
            if _accepts_keyword(pipeline.revise_with_vlm, "photo_enhance"):
                vlm_kwargs["photo_enhance"] = enhance_value
            result = pipeline.revise_with_vlm(
                review, job_id, **vlm_kwargs  # type: ignore[arg-type]
            )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return

    artifacts = result.export_result.artifacts if result.export_result else []
    if as_json:
        payload = {
            "job_id": result.job_id,
            "revision_id": result.revision_id,
            "source": result.source,
            "applied_block_ids": list(result.applied_block_ids),
            "deleted_block_ids": list(result.deleted_block_ids),
            "recropped_block_ids": list(result.recropped_block_ids),
            "cached_block_ids": list(result.cached_block_ids),
            "warnings": list(result.warnings),
            "export_artifacts": [
                {
                    "format": str(artifact.format),
                    "path": str(artifact.path),
                    "size_bytes": artifact.size_bytes,
                }
                for artifact in artifacts
            ],
            "report_path": (
                str(result.report_artifact.path)
                if result.report_artifact is not None
                else None
            ),
        }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    table = Table(title="Revision result", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Job", result.job_id)
    table.add_row("Revision", result.revision_id or "none")
    table.add_row("Source", result.source)
    table.add_row("Applied", str(len(result.applied_block_ids)))
    table.add_row("Deleted", str(len(result.deleted_block_ids)))
    table.add_row("Recropped", str(len(result.recropped_block_ids)))
    table.add_row("Cached", str(len(result.cached_block_ids)))
    table.add_row("Warnings", str(len(result.warnings)))
    if result.history_path is not None:
        table.add_row("History", str(result.history_path))
    console.print(table)
    if artifacts:
        console.print(_artifact_table(result.export_result))
    if result.report_artifact is not None:
        console.print(f"Report: {result.report_artifact.path}")
    for warning in result.warnings:
        stderr_console.print(f"[yellow]Warning:[/yellow] {warning}")


@app.command("check-vlm")
def check_vlm_command(
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
    ] = None,
    timeout: Annotated[
        float, typer.Option("--timeout", help="Health probe timeout in seconds")
    ] = 10.0,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the full health check as JSON")
    ] = False,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
) -> None:
    """Check that the configured VLM endpoint is reachable and serves the model."""
    provider_value = _parse_provider(provider)
    app_config = _load_config(
        config,
        recognition_overrides=_recognition_overrides(
            provider=provider_value, base_url=base_url, model=model
        ),
    )
    if (
        privacy_mode
        or privacy_policy
        or privacy_auth
        or watermark_attenuation is not None
        or processing_profile is not None
        or app_config.privacy.enabled
        or app_config.privacy.org_policy_locked_failure
    ):
        from video_scribe.web.settings_store import diagnose_vlm_connection

        try:
            effective_privacy = resolve_cli_privacy_config(
                app_config,
                privacy_mode=privacy_mode,
                privacy_policy=privacy_policy,
                privacy_auth=privacy_auth,
                watermark_attenuation=watermark_attenuation,
                processing_profile=processing_profile,
            )
        except ValueError as exc:
            stderr_console.print(f"[bold red]Error:[/bold red] {exc}")
            raise typer.Exit(code=2) from exc
        diag = diagnose_vlm_connection(
            group="local"
            if is_local_endpoint(app_config.recognition.base_url)
            else "cloud",
            preset="custom",
            base_url=app_config.recognition.base_url,
            model=app_config.recognition.model,
            api_key=app_config.recognition.api_key,
            probe="vision",
            timeout_sec=timeout,
            privacy_config=effective_privacy,
        )
        if as_json:
            typer.echo(json.dumps(diag, ensure_ascii=False, indent=2, default=str))
        else:
            for key in ("ok", "code", "detail_safe", "model_detected", "latency_ms"):
                console.print(f"[bold]{key}:[/bold] {diag.get(key)}")
        if diag.get("ok"):
            raise typer.Exit(code=0)
        raise typer.Exit(
            code=(
                EXIT_LOCAL_ONLY
                if diag.get("code") in {"OFFLINE_MODE", "LOCAL_ONLY"}
                else EXIT_BLOCKED
            )
        )
    result = check_vlm_endpoint(app_config.recognition, timeout_sec=timeout)
    ok = result.configured and result.reachable and result.model_found is not False
    if as_json:
        typer.echo(
            json.dumps(dataclasses.asdict(result), ensure_ascii=False, indent=2)
        )
    else:
        table = Table(title="VLM health check", show_header=False)
        table.add_column("Field", style="bold cyan")
        table.add_column("Value")
        table.add_row("Provider", result.provider)
        table.add_row("Base URL", result.base_url)
        table.add_row("Model", result.model)
        table.add_row("Local endpoint", "yes" if result.is_local else "no")
        table.add_row("Configured", "yes" if result.configured else "no")
        table.add_row("Reachable", "yes" if result.reachable else "no")
        table.add_row(
            "Model found",
            "unknown" if result.model_found is None else ("yes" if result.model_found else "no"),
        )
        if result.latency_ms is not None:
            table.add_row("Latency", f"{result.latency_ms:.1f} ms")
        if result.error:
            table.add_row("Error", result.error)
        if result.hint:
            table.add_row("Hint", result.hint)
        console.print(table)
        if result.available_models:
            console.print(
                "Models: " + ", ".join(result.available_models[:10])
                + (" ..." if len(result.available_models) > 10 else "")
            )
    raise typer.Exit(code=0 if ok else 1)


@app.command()
def benchmark(
    work_dir: Annotated[
        Path | None,
        typer.Option("--work-dir", help="Benchmark scratch root (default: work/benchmarks)"),
    ] = None,
    scenario: Annotated[
        list[str] | None,
        typer.Option("--scenario", help="Benchmark scenario name (repeatable)"),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print BenchmarkMetrics as JSON")
    ] = False,
) -> None:
    """Run synthetic end-to-end benchmarks (Track A scenarios, zero real VLM calls)."""
    try:
        from video_scribe.benchmark import BENCHMARK_SCENARIOS, run_synthetic_benchmarks
    except ImportError as exc:
        _fail(PipelineError(f"Synthetic benchmark module is unavailable: {exc}"))
        return
    available = set(BENCHMARK_SCENARIOS)
    if scenario:
        unknown = [name for name in scenario if name not in available]
        if unknown:
            stderr_console.print(
                f"[bold red]Error:[/bold red] unknown scenario(s) {', '.join(unknown)}; "
                f"available: {', '.join(sorted(available))}"
            )
            raise typer.Exit(code=2)
    work_root = Path(work_dir) if work_dir is not None else Path("work") / "benchmarks"
    try:
        metrics = run_synthetic_benchmarks(work_root, scenarios=scenario)
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    if as_json:
        payload = [metric.model_dump(mode="json") for metric in metrics]
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_benchmarks(metrics)
    if any(not metric.passed for metric in metrics):
        raise typer.Exit(code=1)


@app.command("batch-extract")
def batch_extract_command(
    input_dir: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            help="Directory containing videos and/or photo subdirectories",
        ),
    ],
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="VLM backend: " + ", ".join(PROVIDER_OR_PRESET_NAMES)),
    ] = None,
    base_url: Annotated[
        str | None, typer.Option("--base-url", help="Override the VLM base URL")
    ] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override the VLM model name")
    ] = None,
    mode: Annotated[
        str,
        typer.Option("--mode", help="Motion mode: auto, page, or scroll"),
    ] = "auto",
    sort: Annotated[
        str,
        typer.Option("--sort", help="Photo ordering: " + ", ".join(IMAGE_SORT_MODES)),
    ] = "auto",
    recursive: Annotated[
        bool,
        typer.Option("--recursive", "-r", help="Recursively discover videos and photo folders"),
    ] = False,
    job_id: Annotated[
        str | None,
        typer.Option("--job-id", help="Collection id (re-using the same id resumes cleanly)"),
    ] = None,
    title: Annotated[
        str | None, typer.Option("--title", help="Unified document title override")
    ] = None,
    work_dir: Annotated[
        Path | None, typer.Option("--work-dir", help="Collection state directory override")
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output", "-o", help="Unified export output directory")
    ] = None,
    formats: Annotated[
        list[str] | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: md, docx, pdf, obsidian, notion, json (repeatable)",
        ),
    ] = None,
    enhance: Annotated[
        str | None,
        typer.Option(
            "--enhance",
            help="Photo/figure enhancement: auto, on, or off (default: config value)",
        ),
    ] = None,
    dedup_burst: Annotated[
        bool | None,
        typer.Option(
            "--dedup-burst/--no-dedup-burst",
            help="Prune consecutive duplicate/blurry burst retakes in photo folders",
        ),
    ] = None,
    dewarp: Annotated[
        str | None,
        typer.Option(
            "--dewarp",
            help="4-point document perspective rectification: auto, on, or off",
        ),
    ] = None,
    subtitles: Annotated[
        str,
        typer.Option(
            "--subtitles",
            help="Align video subtitles to lecturer footnotes: off or auto",
        ),
    ] = "off",
    asr_model: Annotated[
        str | None,
        typer.Option(
            "--asr-model",
            help="Optional OpenAI-compatible audio ASR model (e.g. whisper-1)",
        ),
    ] = None,
    asr_base_url: Annotated[
        str | None,
        typer.Option("--asr-base-url", help="Override base URL for audio ASR endpoint"),
    ] = None,
    asr_language: Annotated[
        str | None,
        typer.Option("--asr-language", help="Optional ISO language hint for ASR (e.g. zh, en)"),
    ] = None,
    asr_force: Annotated[
        bool,
        typer.Option("--asr-force", help="Force ASR even when sidecar subtitles exist"),
    ] = False,
    toc: Annotated[
        bool,
        typer.Option("--toc/--no-toc", help="Include unified Table of Contents (default: on)"),
    ] = True,
    report: Annotated[
        bool,
        typer.Option(
            "--report/--no-report",
            help="Generate unified offline inspection_report.html (default: on)",
        ),
    ] = True,
    locale: Annotated[
        str,
        typer.Option(
            "--locale",
            help="Inspection report locale: " + ", ".join(SUPPORTED_REPORT_LOCALES),
        ),
    ] = "zh",
    continue_on_error: Annotated[
        bool,
        typer.Option(
            "--continue-on-error",
            help="Continue remaining sources if one item fails",
        ),
    ] = False,
    privacy_mode: Annotated[
        str | None,
        typer.Option("--privacy-mode", help="Privacy Shield mode: standard, strict, offline"),
    ] = None,
    privacy_policy: Annotated[
        Path | None, typer.Option("--privacy-policy", help="Privacy policy YAML")
    ] = None,
    privacy_auth: Annotated[
        Path | None, typer.Option("--privacy-auth", help="Local authorization JSON")
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="Privacy processing profile (A/B/C/D).",
        ),
    ] = None,
) -> None:
    """Batch-extract a mixed directory of videos and photo folders into one unified document."""
    enhance_value = _parse_enhance(enhance)
    dewarp_value = _parse_dewarp(dewarp)
    provider_value = _parse_provider(provider)
    sort_value = _parse_sort_mode(sort)
    sub_value = subtitles.strip().lower()
    if sub_value not in {"off", "auto"}:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid subtitles mode {subtitles!r}; use off/auto"
        )
        raise typer.Exit(code=2)
    locale_norm = locale.strip().lower().replace("_", "-").split("-", 1)[0]
    if locale_norm not in SUPPORTED_REPORT_LOCALES:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid locale {locale!r}; "
            f"use {', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
        raise typer.Exit(code=2)
    try:
        requested_mode = MotionMode(mode)
    except ValueError:
        stderr_console.print(
            f"[bold red]Error:[/bold red] invalid mode {mode!r}; use auto/page/scroll"
        )
        raise typer.Exit(code=2) from None

    parsed_formats: list[ExportFormat] | None = None
    if formats:
        parsed_formats = []
        for raw_fmt in formats:
            try:
                parsed_formats.append(ExportFormat(raw_fmt.strip().lower()))
            except ValueError:
                stderr_console.print(
                    f"[bold red]Error:[/bold red] invalid format {raw_fmt!r}; use md/docx/json"
                )
                raise typer.Exit(code=2) from None

    recognition_overrides = _recognition_overrides(
        provider=provider_value,
        base_url=base_url,
        model=model,
        photo_enhance=enhance_value,
    )
    pipeline = _pipeline(
        config,
        recognition_overrides=recognition_overrides,
        privacy_mode=privacy_mode,
        privacy_policy=privacy_policy,
        privacy_auth=privacy_auth,
        watermark_attenuation=watermark_attenuation,
        processing_profile=processing_profile,
    )
    export_opts = (
        pipeline.config.export.model_copy(update={"formats": parsed_formats})
        if parsed_formats is not None
        else None
    )
    try:
        result = pipeline.batch_extract(
            input_dir,
            collection_id=job_id,
            title=title,
            recursive=recursive,
            mode=requested_mode,
            sort_mode=sort_value,
            work_dir=work_dir,
            output_dir=output_dir,
            export_options=export_opts,
            photo_enhance=enhance_value,
            dedup_burst=dedup_burst,
            dewarp=dewarp_value,
            subtitles=sub_value,
            asr_model=asr_model,
            asr_base_url=asr_base_url,
            asr_language=asr_language,
            asr_force=asr_force,
            include_toc=toc,
            generate_report=report,
            report_locale=locale_norm,
            continue_on_error=continue_on_error,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return
    _print_batch_result(result)


@app.command("ui")
def ui_command(
    data_root: Annotated[
        Path | None,
        typer.Option(
            "--data-root",
            help=(
                "Combined data directory (sets <data_root>/work and <data_root>/output; "
                "recommended on a non-C: drive)"
            ),
        ),
    ] = None,
    work_root: Annotated[
        Path | None,
        typer.Option("--work-root", help="Root directory for job state and uploads"),
    ] = None,
    output_root: Annotated[
        Path | None,
        typer.Option("--output-root", help="Root directory for exported documents and reports"),
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help="Bind address (default 127.0.0.1; use 0.0.0.0 inside Docker containers)",
        ),
    ] = "127.0.0.1",
    port: Annotated[
        int, typer.Option("--port", help="Loopback port (0 = auto-pick free port)")
    ] = 0,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Do not automatically open the browser")
    ] = False,
    lang: Annotated[
        str, typer.Option("--lang", "-l", help="Initial Web Studio UI language: zh or en")
    ] = "zh",
) -> None:
    """Launch the zero-CLI loopback Web Studio over 127.0.0.1."""
    if not (0 <= port <= 65535):
        stderr_console.print(
            f"[red]Error:[/red] Invalid --port {port!r}; expected an integer in 0..65535"
        )
        raise typer.Exit(code=2)
    locale_norm = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if locale_norm not in SUPPORTED_REPORT_LOCALES:
        stderr_console.print(
            f"[red]Error:[/red] Unsupported Web Studio language {lang!r}; "
            f"supported: {', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
        raise typer.Exit(code=2)
    effective_work = (
        work_root
        if work_root is not None
        else (data_root / "work" if data_root is not None else Path("work"))
    )
    effective_output = (
        output_root
        if output_root is not None
        else (data_root / "output" if data_root is not None else Path("output"))
    )
    app_config = _load_config(config)

    from video_scribe.web.server import WebStudioServer

    try:
        server = WebStudioServer(
            config=app_config,
            work_root=effective_work,
            output_root=effective_output,
            host=host,
            port=port,
            lang=locale_norm,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return

    table = Table(title="Video-Scribe Web Studio", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("URL", server.url)
    table.add_row("Work root", str(server.work_root))
    table.add_row("Output root", str(server.output_root))
    table.add_row("Language", locale_norm)
    console.print(table)
    console.print("Press Ctrl+C or click Stop Server in the browser to exit.")

    if not no_open:
        try:
            webbrowser.open(server.url)
        except Exception as exc:
            stderr_console.print(f"[yellow]Could not open browser automatically:[/yellow] {exc}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


@app.command("install-shortcut")
def install_shortcut_command(
    target_dir: Annotated[
        Path | None,
        typer.Option("--target-dir", help="Custom folder to place the shortcut (default: Desktop)"),
    ] = None,
    start_menu: Annotated[
        bool,
        typer.Option("--start-menu", help="Also create an application / Start Menu shortcut"),
    ] = False,
    data_root: Annotated[
        Path | None,
        typer.Option(
            "--data-root",
            help=(
                "Combined data directory for the shortcut (sets work/ and output/ inside; "
                "recommended on a non-C: drive)"
            ),
        ),
    ] = None,
    work_root: Annotated[
        Path | None,
        typer.Option("--work-root", help="Default work root passed to Web Studio"),
    ] = None,
    output_root: Annotated[
        Path | None,
        typer.Option("--output-root", help="Default output root passed to Web Studio"),
    ] = None,
    lang: Annotated[
        str,
        typer.Option("--lang", "-l", help="Initial Web Studio UI language: zh or en"),
    ] = "zh",
    remove: Annotated[
        bool,
        typer.Option("--remove", help="Remove previously installed Video-Scribe Studio shortcuts"),
    ] = False,
) -> None:
    """Create (or remove) a one-click desktop shortcut for Video-Scribe Web Studio."""
    locale_norm = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if locale_norm not in SUPPORTED_REPORT_LOCALES:
        stderr_console.print(
            f"[red]Error:[/red] Unsupported Web Studio language {lang!r}; "
            f"supported: {', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
        raise typer.Exit(code=2)

    effective_work = (
        work_root
        if work_root is not None
        else (data_root / "work" if data_root is not None else None)
    )
    effective_output = (
        output_root
        if output_root is not None
        else (data_root / "output" if data_root is not None else None)
    )

    from video_scribe.web.launcher import install_desktop_shortcut, remove_desktop_shortcut

    try:
        if remove:
            removed = remove_desktop_shortcut(target_dir=target_dir, start_menu=start_menu)
            if not removed:
                console.print("No Video-Scribe Studio shortcuts found to remove.")
            else:
                for path in removed:
                    console.print(f"[green]Removed shortcut:[/green] {path}")
            return

        result = install_desktop_shortcut(
            target_dir=target_dir,
            start_menu=start_menu,
            work_root=effective_work,
            output_root=effective_output,
            lang=locale_norm,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return

    table = Table(title="Desktop Shortcut Installed", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Platform", result.platform)
    table.add_row("Target", result.target_executable)
    for created_path in result.created:
        table.add_row("Shortcut", str(created_path))
    console.print(table)


mcp_app = typer.Typer(
    help="Built-in zero-dependency MCP Server and AI client installer.",
    no_args_is_help=False,
)
app.add_typer(mcp_app, name="mcp")


@mcp_app.callback(invoke_without_command=True)
def mcp_command(
    ctx: typer.Context,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file")
    ] = None,
    work_root: Annotated[
        Path,
        typer.Option("--work-root", help="Root directory for job state"),
    ] = Path("work"),
    output_root: Annotated[
        Path,
        typer.Option("--output-root", help="Root directory for exported documents and reports"),
    ] = Path("output"),
    allowed_root: Annotated[
        list[Path] | None,
        typer.Option(
            "--allowed-root",
            help="Optional sandbox root directory (repeatable); restricts all path arguments",
        ),
    ] = None,
) -> None:
    """Run the built-in zero-dependency MCP Server over JSON-RPC 2.0 stdio."""
    if ctx.invoked_subcommand is not None:
        return
    app_config = _load_config(config, studio_config_dir=work_root.resolve().parent)

    from video_scribe.mcp.server import VideoScribeMCPServer

    server = VideoScribeMCPServer(
        config=app_config,
        work_root=work_root,
        output_root=output_root,
        allowed_roots=allowed_root or (),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


@mcp_app.command("clients")
def mcp_clients_command(
    as_json: Annotated[
        bool, typer.Option("--json", help="Print detected AI clients as JSON")
    ] = False,
) -> None:
    """Detect supported AI clients (Claude Desktop, Cursor, Windsurf, OpenCode)."""
    from video_scribe.mcp.installer import detect_mcp_clients

    clients = detect_mcp_clients()
    if as_json:
        typer.echo(json.dumps(clients, ensure_ascii=False, indent=2))
        return

    table = Table(title="Detected MCP Clients")
    table.add_column("Client ID", style="bold cyan")
    table.add_column("Name")
    table.add_column("Status")
    table.add_column("Config Path")
    for item in clients:
        table.add_row(
            str(item["id"]),
            str(item["label"]),
            str(item["status"]),
            str(item["config_path_hint"]),
        )
    console.print(table)


@mcp_app.command("install")
def mcp_install_command(
    client: Annotated[
        str,
        typer.Option(
            "--client",
            help="Target AI client: claude_desktop, cursor, windsurf, or opencode",
        ),
    ],
    data_root: Annotated[
        Path,
        typer.Option(
            "--data-root",
            help="Absolute data directory for MCP work/output (recommended on a non-C: drive)",
        ),
    ] = Path("VideoScribeData"),
    work_root: Annotated[
        Path | None,
        typer.Option("--work-root", help="Optional explicit work directory override"),
    ] = None,
    output_root: Annotated[
        Path | None,
        typer.Option("--output-root", help="Optional explicit output directory override"),
    ] = None,
    allowed_root: Annotated[
        list[Path] | None,
        typer.Option("--allowed-root", help="Optional additional allowed root (repeatable)"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview config snippet without modifying any files"),
    ] = False,
    uninstall: Annotated[
        bool,
        typer.Option("--uninstall", help="Remove only the video-scribe MCP entry"),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the installation result as JSON")
    ] = False,
) -> None:
    """Install (or preview/uninstall) Video-Scribe MCP config for a supported AI client."""
    from video_scribe.mcp.installer import install_mcp_client

    resolved_data = data_root.expanduser()
    if not resolved_data.is_absolute():
        resolved_data = (Path.cwd() / resolved_data).resolve()
    try:
        result = install_mcp_client(
            client.strip().lower(),
            data_root=resolved_data,
            work_root=work_root.expanduser().resolve() if work_root is not None else None,
            output_root=output_root.expanduser().resolve() if output_root is not None else None,
            allowed_roots=tuple(p.expanduser().resolve() for p in (allowed_root or ())),
            dry_run=dry_run,
            uninstall=uninstall,
        )
    except _CLASSIFIED_ERRORS as exc:
        _fail(exc)
        return
    except Exception as exc:
        _fail(exc)
        return

    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("ok"):
            raise typer.Exit(code=1)
        return

    if not result.get("ok"):
        stderr_console.print(
            f"[bold red]Error ({result.get('code', 'failed')}):[/bold red] "
            f"{result.get('detail') or result.get('message_key') or 'Installation failed'}"
        )
        raise typer.Exit(code=1)

    if dry_run:
        console.print(
            f"[bold cyan]Dry-run preview for {client}[/bold cyan] "
            f"({result['config_path_hint']})"
        )
        console.print(result.get("snippet", ""))
        return

    table = Table(title=f"MCP {result.get('action', 'updated').title()}", show_header=False)
    table.add_column("Field", style="bold cyan")
    table.add_column("Value")
    table.add_row("Client", str(result["client_id"]))
    table.add_row("Config", str(result["config_path_hint"]))
    if result.get("backup_path_hint"):
        table.add_row("Backup", str(result["backup_path_hint"]))
    table.add_row("Data root", str(resolved_data))
    table.add_row(
        "Note",
        "Restart the AI client to load the updated MCP server. No API keys were embedded.",
    )
    console.print(table)


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"video-scribe {__version__}")


def main() -> None:  # pragma: no cover - console entry point
    app()


if __name__ == "__main__":  # pragma: no cover
    app()
