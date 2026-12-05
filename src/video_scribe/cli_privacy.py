"""Local-only Privacy Shield CLI commands."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

import typer

from video_scribe.cancellation import JobCancelledError
from video_scribe.cli_helpers import console, stderr_console
from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    _clamp_non_media_profile_flags,
    _fail_closed_privacy_config,
    _tightest_processing_profile,
    load_config,
    merge_privacy_configs,
    tighten_with_org_policy,
)
from video_scribe.privacy import PrivacyError, PrivacyKeystoreError
from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.pseudonymizer import EncryptedMappingStore
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    PrivacyDecision,
    PrivacyMode,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.web.privacy_views import (
    PRIVACY_LIMITATION_STATEMENT,
    approve_job_privacy,
    get_effective_privacy_policy_payload,
    get_job_privacy_payload,
    get_job_privacy_report_payload,
    prepare_job_privacy,
    revoke_job_privacy,
)

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_REVIEW_REQUIRED = 10
EXIT_LOCAL_ONLY = 11
EXIT_BLOCKED = 12
EXIT_CANCELLED = 13

privacy_app = typer.Typer(
    name="privacy",
    no_args_is_help=True,
    help="Local-only privacy risk review, sanitization, and authorization.",
)


def load_org_locked_policy() -> PrivacyConfig | None:
    """Load the org lock through the single hardened governance entry point."""
    policy, status = load_active_org_policy_with_status()
    if status.locked_failure:
        return _fail_closed_privacy_config()
    return policy


def resolve_cli_privacy_config(
    base_config: AppConfig,
    *,
    privacy_mode: str | None = None,
    privacy_policy: Path | None = None,
    privacy_auth: Path | None = None,
    watermark_attenuation: str | None = None,
    processing_profile: str | None = None,
) -> PrivacyConfig:
    """Start from fail-closed defaults and monotonically tighten."""
    normalized_watermark: str | None = None
    if watermark_attenuation is not None:
        normalized_watermark = str(watermark_attenuation).strip().lower()
        if normalized_watermark not in {"off", "auto", "on"}:
            raise ValueError(
                f"invalid watermark attenuation: {watermark_attenuation!r}"
            )
    requested_profile: ProcessingProfile | None = None
    if processing_profile is not None:
        try:
            requested_profile = ProcessingProfile(
                str(processing_profile).strip().lower()
            )
        except ValueError as exc:
            raise ValueError(
                f"invalid processing profile: {processing_profile!r}"
            ) from exc
    if not (
        privacy_mode
        or privacy_policy
        or privacy_auth
        or watermark_attenuation is not None
        or requested_profile is not None
    ):
        locked = load_org_locked_policy()
        if locked is not None:
            return tighten_with_org_policy(base_config.privacy, locked)
        return base_config.privacy
    effective = (
        base_config.privacy
        if base_config.privacy.enabled
        else PrivacyConfig.strict_default()
    )
    if privacy_policy is not None:
        from video_scribe.config import _load_privacy_document

        effective = merge_privacy_configs(
            [effective, _load_privacy_document(Path(privacy_policy))]
        )
    if privacy_mode:
        mode = privacy_mode.strip().lower()
        if mode not in {"standard", "strict", "offline"}:
            raise ValueError(f"invalid privacy mode: {privacy_mode!r}")
        requested_mode = PrivacyMode(mode)
        if base_config.privacy.enabled or privacy_policy is not None:
            from video_scribe.config import _tightest_mode

            requested_mode = _tightest_mode(effective.mode, requested_mode)
        effective = effective.model_copy(
            update={"enabled": True, "mode": requested_mode}
        )
    if normalized_watermark is not None:
        order = {"off": 0, "auto": 1, "on": 2}
        current = effective.watermark_attenuation
        chosen = (
            normalized_watermark
            if order[normalized_watermark] >= order[current]
            else current
        )
        effective = effective.model_copy(
            update={"enabled": True, "watermark_attenuation": chosen}
        )
    if requested_profile is not None:
        effective = effective.model_copy(
            update={
                "enabled": True,
                "processing_profile": _tightest_processing_profile(
                    effective.processing_profile, requested_profile
                ),
            }
        )
        effective = _clamp_non_media_profile_flags(effective)
    locked = load_org_locked_policy()
    if locked is not None:
        effective = tighten_with_org_policy(effective, locked)
    return effective


def load_privacy_authorization_file(path: Path) -> AuthorizationRecord:
    """Load and validate a local privacy authorization file (fail closed)."""
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "authorization" in raw:
            raw = raw["authorization"]
        record = AuthorizationRecord.model_validate(raw)
        now = datetime.now(UTC)
        expires = datetime.fromisoformat(record.expires_at_utc.replace("Z", "+00:00"))
        issued = datetime.fromisoformat(record.issued_at_utc.replace("Z", "+00:00"))
        if issued.tzinfo is None or expires.tzinfo is None:
            raise ValueError("authorization timestamps must be timezone-aware")
        if record.revoked_at_utc is not None:
            raise ValueError("authorization is revoked")
        if expires <= now:
            raise ValueError("authorization is expired")
    except typer.Exit:
        raise
    except Exception as exc:
        stderr_console.print(f"[red]Invalid privacy authorization file:[/red] {exc}")
        raise typer.Exit(EXIT_CONFIG_ERROR) from exc
    return record


def exit_code_for_privacy_error(exc: BaseException) -> int:
    """Map privacy failures onto the frozen CLI exit codes."""
    if isinstance(exc, JobCancelledError):
        return EXIT_CANCELLED
    if isinstance(exc, PrivacyError):
        decision = getattr(exc, "decision", None)
        if decision == PrivacyDecision.REVIEW:
            return EXIT_REVIEW_REQUIRED
        if decision == PrivacyDecision.LOCAL_ONLY:
            return EXIT_LOCAL_ONLY
        if decision == PrivacyDecision.BLOCK:
            return EXIT_BLOCKED
        reasons = set(getattr(exc, "reason_codes", ()))
        if ReasonCode.OFFLINE_MODE in reasons:
            return EXIT_LOCAL_ONLY
        if ReasonCode.AUTHORIZATION_MISSING in reasons:
            return EXIT_REVIEW_REQUIRED
        return EXIT_BLOCKED
    return EXIT_CONFIG_ERROR


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
        return
    for key in ("job_id", "active", "decision", "state", "policy_fingerprint"):
        if key in payload:
            console.print(f"[bold]{key}:[/bold] {payload[key]}")
    if payload.get("limitation_statement"):
        console.print(f"[dim]{payload['limitation_statement']}[/dim]")


def _exit_for_decision(decision: str) -> int:
    if decision == PrivacyDecision.REVIEW.value:
        return EXIT_REVIEW_REQUIRED
    if decision == PrivacyDecision.LOCAL_ONLY.value:
        return EXIT_LOCAL_ONLY
    if decision == PrivacyDecision.BLOCK.value:
        return EXIT_BLOCKED
    return EXIT_OK


def _load_base_config() -> AppConfig:
    return load_config()


@privacy_app.command("scan")
def scan(
    input_path: Annotated[Path, typer.Argument(exists=True, help="File or job directory to scan")],
    policy: Annotated[Path | None, typer.Option("--policy", help="Privacy policy YAML")] = None,
    mode: Annotated[
        str | None, typer.Option("--mode", help="standard | strict | offline")
    ] = None,
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="sanitized_media | structured_only | task_minimal | local_only",
        ),
    ] = None,
    work_root: Annotated[
        Path | None, typer.Option("--work-root", help="Job work root directory")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Inspect local metadata and rules; this command never opens a socket."""
    try:
        config = resolve_cli_privacy_config(
            _load_base_config(),
            privacy_mode=mode,
            privacy_policy=policy,
            processing_profile=processing_profile,
        )
    except Exception as exc:
        stderr_console.print(f"[bold red]Config error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    target = Path(input_path)
    markers: list[str] = []
    projection: dict[str, Any] | None = None
    projection_decision: PrivacyDecision | None = None
    lowered = target.name.lower()
    for token in ("secret", "password", "credential", "token", "private"):
        if token in lowered:
            markers.append(f"filename:{token}")
    if target.is_dir() and (target / "privacy").is_dir():
        markers.append("local:privacy-artifacts")
    if target.is_file() and target.suffix.lower() in {
        ".pdf",
        ".docx",
        ".pptx",
        ".txt",
        ".md",
    }:
        try:
            from video_scribe.privacy.adapters import inspect_and_project_document
            from video_scribe.privacy.policy import PrivacyPolicyEngine
            from video_scribe.schemas.privacy import SourceClassification
        except Exception:  # pragma: no cover - adapter optional in partial installs
            inspect_and_project_document = None  # type: ignore[assignment]
        if inspect_and_project_document is not None:
            try:
                result = inspect_and_project_document(
                    target,
                    job_id=f"scan-{target.stem}",
                    source_id=target.name,
                    policy_engine=PrivacyPolicyEngine(config),
                    source_classification=SourceClassification.UNKNOWN,
                )
            except Exception as exc:  # noqa: BLE001 - scan must degrade to markers
                markers.append(f"adapter:error:{exc.__class__.__name__}")
            else:
                projection_decision = result.decision
                projection = {
                    "source_format": result.source_format,
                    "decision": result.decision.value,
                    "reason_codes": list(result.reason_codes),
                    "hidden_content_types": list(result.hidden_content_types),
                    "detector_unavailable": bool(result.detector_unavailable),
                    "block_count": len(result.blocks),
                    "finding_count": len(result.findings),
                }
    if config.mode.value == "offline":
        decision = PrivacyDecision.LOCAL_ONLY
    elif projection_decision is not None and projection_decision != PrivacyDecision.ALLOW:
        decision = projection_decision
    elif markers:
        decision = PrivacyDecision.REVIEW
    else:
        decision = PrivacyDecision.ALLOW
    payload: dict[str, Any] = {
        "input": str(target),
        "privacy_mode": config.mode.value,
        "processing_profile": config.processing_profile.value,
        "effective_processing_profile": config.effective_processing_profile.value,
        "effective_payload_profile": config.effective_payload_profile.value,
        "org_locked_processing_profile": (
            locked.effective_processing_profile.value
            if (locked := load_org_locked_policy())
            else None
        ),
        "decision": decision.value,
        "markers": markers,
        "network_requests": 0,
        "limitation_statement": PRIVACY_LIMITATION_STATEMENT,
    }
    if projection is not None:
        payload["projection"] = projection
    _emit(payload, as_json=as_json)
    raise typer.Exit(code=_exit_for_decision(decision.value))


@privacy_app.command("prepare")
def prepare(
    input_path: Annotated[Path, typer.Argument(exists=True, help="Job work directory")],
    policy: Annotated[Path | None, typer.Option("--policy", help="Privacy policy YAML")] = None,
    mode: Annotated[
        str, typer.Option("--mode", help="standard | strict | offline")
    ] = "strict",
    processing_profile: Annotated[
        str | None,
        typer.Option(
            "--processing-profile",
            help="sanitized_media | structured_only | task_minimal | local_only",
        ),
    ] = None,
    watermark_attenuation: Annotated[
        str | None,
        typer.Option(
            "--watermark-attenuation",
            help="Watermark attenuation: off, auto, on",
        ),
    ] = None,
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Job id (defaults to directory name)")
    ] = None,
    local_ocr: Annotated[
        Literal["off", "auto", "on"],
        typer.Option("--local-ocr", help="Local offline OCR: off, auto, on"),
    ] = "auto",
    work_root: Annotated[
        Path | None, typer.Option("--work-root", help="Job work root directory")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Build local Z1 candidates and a review report; zero egress."""
    target = Path(input_path)
    resolved_job = job_id or target.name
    root = work_root or (target.parent if target.is_dir() else target.parent)
    try:
        config = resolve_cli_privacy_config(
            _load_base_config(),
            privacy_mode=mode,
            privacy_policy=policy,
            watermark_attenuation=watermark_attenuation,
            processing_profile=processing_profile,
        )
        payload = prepare_job_privacy(
            root, resolved_job, privacy_config=config, local_ocr=local_ocr
        )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    _emit(payload, as_json=as_json)
    raise typer.Exit(code=_exit_for_decision(payload["prepare"]["decision"]))


@privacy_app.command("status")
def status(
    job_id: Annotated[str, typer.Option("--job-id", help="Job id")],
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Show local privacy state for a job."""
    try:
        payload = get_job_privacy_payload(work_root, job_id)
        policy_summary = get_effective_privacy_policy_payload(None)
        for key in (
            "org_policy_locked",
            "org_policy_locked_failure",
            "org_policy_source",
            "org_policy_sha256",
            "org_policy_fingerprint",
            "org_locked_watermark_attenuation",
            "org_locked_processing_profile",
            "processing_profile",
            "effective_processing_profile",
            "effective_payload_profile",
            "watermark_attenuation",
            "proxy",
            "retention",
        ):
            payload.setdefault(key, policy_summary.get(key))
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    _emit(payload, as_json=as_json)


@privacy_app.command("approve")
def approve(
    job_id: Annotated[str, typer.Option("--job-id", help="Job id")],
    role: Annotated[
        str, typer.Option("--role", help="owner | org_admin | user_confirmed")
    ],
    classification: Annotated[
        str, typer.Option("--classification", help="Source classification")
    ],
    destination: Annotated[
        list[str] | None,
        typer.Option("--destination", help="Approved destination id (repeatable)"),
    ] = None,
    purpose: Annotated[
        list[str] | None,
        typer.Option("--purpose", help="Allowed request purpose (repeatable)"),
    ] = None,
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Persist a server-validated local authorization record."""
    try:
        payload = approve_job_privacy(
            work_root,
            job_id,
            grantor_role=role,
            source_classification=SourceClassification(classification),
            allowed_purposes=[RequestPurpose(item) for item in (purpose or ())],
            allowed_destination_ids=destination or (),
        )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    _emit(payload, as_json=as_json)


@privacy_app.command("revoke")
def revoke(
    job_id: Annotated[str, typer.Option("--job-id", help="Job id")],
    authorization_id: Annotated[
        str | None, typer.Option("--authorization-id", help="Revoke one authorization")
    ] = None,
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Revoke authorizations and pending approvals for a job."""
    try:
        payload = revoke_job_privacy(
            work_root, job_id, authorization_id=authorization_id
        )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    _emit(payload, as_json=as_json)


@privacy_app.command("report")
def report(
    job_id: Annotated[str, typer.Option("--job-id", help="Job id")],
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Print the minimized local privacy review report."""
    try:
        payload = get_job_privacy_report_payload(work_root, job_id)
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    _emit(payload, as_json=as_json)


@privacy_app.command("restore")
def restore(
    job_id: Annotated[str, typer.Option("--job-id", help="Sanitized job id")],
    authorization: Annotated[
        Path, typer.Option("--authorization", exists=True, help="Authorization JSON")
    ],
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    output_dir: Annotated[
        Path | None, typer.Option("--output-dir", help="Local output directory")
    ] = None,
    formats: Annotated[
        list[str] | None,
        typer.Option("--format", help="Export format (repeatable); default md"),
    ] = None,
    recrop_z0_figures: Annotated[
        bool,
        typer.Option(
            "--recrop-z0/--no-recrop-z0",
            help="Re-crop Z0 figures into a throwaway staging directory",
        ),
    ] = True,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Restore a sanitized job locally (never writes the pipeline output/state)."""
    from video_scribe.export.privacy_export import export_local_restored_document
    from video_scribe.schemas.export import ExportFormat, ExportOptions
    from video_scribe.state.store import JobStore

    try:
        record = load_privacy_authorization_file(authorization)
        store = JobStore(Path(work_root) / job_id)
        document = store.load_merged_document()
        if document is None:
            raise ValueError(f"No merged document found in {store.work_dir}")
        view = document.privacy_view
        if view is None or view.view_kind != "sanitized":
            raise ValueError("Local restore requires a sanitized privacy view")
        try:
            selected = [ExportFormat(name) for name in (formats or ["md"])]
        except ValueError as exc:
            raise ValueError(f"Unknown export format: {exc}") from exc
        target = (
            Path(output_dir)
            if output_dir is not None
            else store.work_dir / "output_local_full"
        )
        mapping_store = None
        mappings_path = store.work_dir / "privacy" / "mappings.enc"
        if mappings_path.is_file():
            from video_scribe.privacy.keystore import LocalKeyProvider
            from video_scribe.privacy.pseudonymizer import EncryptedMappingStore

            key_provider = LocalKeyProvider(
                work_dir=store.work_dir,
                state_db_path=store.state_db_path,
                require_persistent=True,
                allow_memory_fallback=False,
            )
            mapping_store = EncryptedMappingStore(
                mappings_path,
                job_id=job_id,
                scope=view.mapping_scope or "job",
                key_provider=key_provider,
                state_store=store,
            )
        _restored, export_result, validation = export_local_restored_document(
            document,
            target,
            ExportOptions(formats=selected),
            mapping_store=mapping_store,
            authorization=record,
            work_dir=store.work_dir,
            keyframes=store.load_keyframes(),
            recrop_z0_figures=recrop_z0_figures,
        )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    payload = {
        "job_id": job_id,
        "output_dir": export_result.output_dir,
        "artifacts": [artifact.path for artifact in export_result.artifacts],
        "placeholders_valid": validation.valid,
        "unknown_placeholders": list(validation.unknown_placeholders),
        "missing_placeholders": list(validation.missing_placeholders),
    }
    _emit(payload, as_json=as_json)


@privacy_app.command("cleanup")
def cleanup(
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Clean one job (default: whole root)")
    ] = None,
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    zone: Annotated[
        str, typer.Option("--zone", help="Retention zone: z0, z1, all")
    ] = "all",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Plan only; delete nothing")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Ignore the retention window")
    ] = False,
    policy: Annotated[Path | None, typer.Option("--policy", help="Privacy policy YAML")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Apply Z0/Z1 retention cleanup locally; never issues a network request."""
    from video_scribe.web.privacy_governance_views import (
        cleanup_job_privacy_payload,
        cleanup_work_root_privacy_payload,
    )

    try:
        privacy_config = (
            resolve_cli_privacy_config(_load_base_config(), privacy_policy=policy)
            if policy is not None
            else None
        )
        if job_id:
            payload = cleanup_job_privacy_payload(
                work_root,
                job_id,
                zone=zone,
                dry_run=dry_run,
                force=force,
                privacy_config=privacy_config,
            )
        else:
            payload = cleanup_work_root_privacy_payload(
                work_root,
                zone=zone,
                dry_run=dry_run,
                force=force,
                privacy_config=privacy_config,
            )
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
        return
    console.print(
        f"[bold]dry_run:[/bold] {payload.get('dry_run')} "
        f"[bold]zone:[/bold] {payload.get('requested_zone')}"
    )
    if payload.get("job_id"):
        console.print(f"[bold]job_id:[/bold] {payload['job_id']}")
    else:
        console.print(f"[bold]jobs:[/bold] {len(payload.get('jobs') or ())}")
    console.print(f"[dim]{payload.get('deletion_limitation_note', '')}[/dim]")


def _audit_export_target(
    output: Path, *, work_root: Path, job_id: str
) -> Path:
    raw_target = Path(output).expanduser()
    target = Path(os.path.abspath(str(raw_target)))
    if is_link_or_reparse(target):
        raise ValueError("refusing to write audit export through a symlink or reparse point")
    posix_mount_allowlist = (
        "/",
        "/var",
        "/tmp",
        "/etc",
        "/private",
        "/private/var",
        "/private/tmp",
        "/private/etc",
    )
    current = target.parent
    while True:
        if os.name == "posix" and str(current) in posix_mount_allowlist:
            break
        if is_link_or_reparse(current):
            raise ValueError(
                "refusing to write audit export through a symlink or reparse point"
            )
        if current.parent == current:
            break
        current = current.parent
    root = Path(work_root).resolve()
    job_dir = (root / job_id).resolve()
    target_abs = target.parent.resolve() / target.name
    if target_abs == job_dir or job_dir in target_abs.parents:
        raise ValueError("refusing to write audit export inside the job directory")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"output directory not found: {target.parent}")
    return target_abs


def _atomic_write_text(target: Path, content: str) -> None:
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


@privacy_app.command("audit-export")
def audit_export(
    job_id: Annotated[str, typer.Option("--job-id", help="Job id")],
    work_root: Annotated[
        Path, typer.Option("--work-root", help="Job work root directory")
    ] = Path("work"),
    format: Annotated[
        str, typer.Option("--format", help="Export format: json or md")
    ] = "json",
    output: Annotated[
        Path | None, typer.Option("--output", help="Write the export to this path")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Export a body-free, secret-free privacy audit summary."""
    from video_scribe.web.privacy_governance_views import (
        export_job_privacy_audit_payload,
    )

    try:
        payload = export_job_privacy_audit_payload(work_root, job_id, fmt=format)
        if output is not None:
            target = _audit_export_target(output, work_root=work_root, job_id=job_id)
            _atomic_write_text(target, str(payload["content"]))
            result = {
                "job_id": payload["job_id"],
                "format": payload["format"],
                "output": str(target),
                "bytes": len(str(payload["content"]).encode("utf-8")),
            }
            typer.echo(json.dumps(result, indent=2, default=str))
            return
    except (ValueError, FileNotFoundError, PrivacyError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=exit_code_for_privacy_error(exc)) from exc
    if as_json:
        typer.echo(json.dumps(payload, indent=2, default=str))
        return
    typer.echo(str(payload["content"]))


@privacy_app.command("key-status")
def key_status(
    key_file: Annotated[
        Path | None,
        typer.Option("--key-file", help="Restricted privacy key file to inspect"),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Show the active key backend and key fingerprint without revealing secrets."""
    try:
        provider = LocalKeyProvider(
            key_file_path=key_file,
            prefer_keyring=key_file is None,
        )
        payload = provider.inspect_key_security()
    except (PrivacyError, ValueError, OSError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    for field in (
        "source",
        "is_persistent",
        "key_id",
        "permissions_enforced",
        "platform",
        "acl_note",
    ):
        typer.echo(f"{field}: {payload[field]}")


@privacy_app.command("rotate-key")
def rotate_key(
    key_file: Annotated[
        Path | None,
        typer.Option("--key-file", help="Restricted privacy key file to rotate"),
    ] = None,
    work_dir: Annotated[
        Path,
        typer.Option(
            "--work-dir",
            help="Job work directory (or work root when --job-id is given)",
        ),
    ] = Path("work"),
    job_id: Annotated[
        str | None,
        typer.Option("--job-id", help="Job id below --work-dir to re-encrypt"),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Rotate the persistent key and re-encrypt a job mapping envelope if present."""
    work_root = Path(work_dir)
    provider_job_dir = (
        work_root if work_root.name == job_id else work_root / job_id
    ) if job_id else work_root
    state_db = provider_job_dir / "state.db"
    try:
        provider_kwargs: dict[str, Any] = {
            "key_file_path": key_file,
            "work_dir": provider_job_dir,
            "state_db_path": state_db,
            "require_persistent": True,
            "prefer_keyring": key_file is None,
            "allow_memory_fallback": False,
        }
        old_provider = LocalKeyProvider(**provider_kwargs)
        new_provider = LocalKeyProvider(**provider_kwargs)

        candidates: list[tuple[Path, str]] = []
        if job_id:
            candidates.append((provider_job_dir, job_id))
        else:
            if (work_root / "privacy" / "mappings.enc").is_file():
                candidates.append((work_root, work_root.name))
            if work_root.is_dir():
                for child in sorted(work_root.iterdir()):
                    if is_link_or_reparse(child) or not child.is_dir():
                        continue
                    if (child / "privacy" / "mappings.enc").is_file():
                        candidates.append((child, child.name))

        from video_scribe.state.store import JobStore

        stores: list[EncryptedMappingStore] = []
        for candidate_dir, candidate_job_id in candidates:
            target = candidate_dir / "privacy" / "mappings.enc"
            if not target.is_file():
                continue
            candidate_state_db = candidate_dir / "state.db"
            job_store = JobStore(candidate_dir) if candidate_state_db.is_file() else None
            store = EncryptedMappingStore(
                target,
                job_id=candidate_job_id,
                key_provider=old_provider,
                state_store=job_store,
            )
            try:
                store.load()
            except Exception as exc:
                raise PrivacyKeystoreError(
                    "mapping envelope cannot be decrypted with the current key"
                ) from exc
            if (
                job_store is not None
                and hasattr(job_store, "load_privacy_job")
                and job_store.load_privacy_job(candidate_job_id) is None
            ):
                raise PrivacyKeystoreError(
                    "privacy job row is missing; refusing to rotate the key"
                )
            stores.append(store)

        old_key_id = old_provider.key_id
        new_key_id, previous_key = new_provider.rotate_key()
        reencrypted_version: int | None = None
        attempted: list[EncryptedMappingStore] = []
        try:
            for store in stores:
                attempted.append(store)
                version = store.reencrypt_mapping_store(
                    old_key_provider=old_provider,
                    new_key_provider=new_provider,
                )
                reencrypted_version = (
                    version
                    if reencrypted_version is None
                    else max(reencrypted_version, version)
                )
        except Exception as exc:
            # Restore every touched envelope to the previous key, then put the
            # previous key material back so a failure never loses access.
            for done in reversed(attempted):
                try:
                    done.reencrypt_mapping_store(
                        old_key_provider=new_provider,
                        new_key_provider=old_provider,
                    )
                except Exception:
                    pass
            try:
                new_provider.rotate_key(new_key_material=previous_key)
            except Exception:
                pass
            raise PrivacyKeystoreError(
                "key rotation aborted; the previous key was restored"
            ) from exc
    except (PrivacyError, ValueError, OSError) as exc:
        stderr_console.print(f"[bold red]Privacy error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_CONFIG_ERROR) from exc
    payload = {
        "old_key_id": old_key_id,
        "new_key_id": new_key_id,
        "reencrypted_version": reencrypted_version,
        "source": new_provider.source,
        "is_persistent": new_provider.is_persistent,
        "mapping_reencrypted": reencrypted_version is not None,
    }
    if as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
        return
    for field in (
        "old_key_id",
        "new_key_id",
        "reencrypted_version",
        "source",
        "is_persistent",
        "mapping_reencrypted",
    ):
        typer.echo(f"{field}: {payload[field]}")


@privacy_app.command("policy")
def policy(
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Show the effective privacy policy summary."""
    _emit(get_effective_privacy_policy_payload(None), as_json=as_json)


__all__ = [
    "EXIT_BLOCKED",
    "EXIT_CANCELLED",
    "EXIT_CONFIG_ERROR",
    "EXIT_LOCAL_ONLY",
    "EXIT_OK",
    "EXIT_REVIEW_REQUIRED",
    "exit_code_for_privacy_error",
    "privacy_app",
    "resolve_cli_privacy_config",
]
