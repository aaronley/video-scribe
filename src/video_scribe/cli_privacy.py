"""Local-only Privacy Shield CLI commands."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from video_scribe.cancellation import JobCancelledError
from video_scribe.cli_helpers import console, stderr_console
from video_scribe.config import (
    AppConfig,
    PrivacyConfig,
    _fail_closed_privacy_config,
    _load_privacy_document,
    load_config,
    merge_privacy_configs,
    resolve_org_policy_path,
    tighten_with_org_policy,
)
from video_scribe.privacy import PrivacyError
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    PrivacyDecision,
    PrivacyMode,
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
    """Load the effective org lock. Corrupt/missing forced locks fail closed."""
    path, _explicit = resolve_org_policy_path()
    if path is None:
        return None
    try:
        return _load_privacy_document(path)
    except Exception:
        return _fail_closed_privacy_config()


def resolve_cli_privacy_config(
    base_config: AppConfig,
    *,
    privacy_mode: str | None = None,
    privacy_policy: Path | None = None,
    privacy_auth: Path | None = None,
) -> PrivacyConfig:
    """Start from fail-closed defaults and monotonically tighten."""
    if not (privacy_mode or privacy_policy or privacy_auth):
        return base_config.privacy
    effective = (
        base_config.privacy
        if base_config.privacy.enabled
        else PrivacyConfig.strict_default()
    )
    if privacy_policy is not None:
        effective = merge_privacy_configs(
            [effective, _load_privacy_document(Path(privacy_policy))]
        )
    if privacy_mode:
        mode = privacy_mode.strip().lower()
        if mode not in {"standard", "strict", "offline"}:
            raise ValueError(f"invalid privacy mode: {privacy_mode!r}")
        effective = effective.model_copy(
            update={"enabled": True, "mode": PrivacyMode(mode)}
        )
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
    work_root: Annotated[
        Path | None, typer.Option("--work-root", help="Job work root directory")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON")] = False,
) -> None:
    """Inspect local metadata and rules; this command never opens a socket."""
    try:
        config = resolve_cli_privacy_config(
            _load_base_config(), privacy_mode=mode, privacy_policy=policy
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
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Job id (defaults to directory name)")
    ] = None,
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
            _load_base_config(), privacy_mode=mode, privacy_policy=policy
        )
        payload = prepare_job_privacy(root, resolved_job, privacy_config=config)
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
