"""Track 4B unit tests: CLI watermark/cleanup/audit and Studio P4 surfaces."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.cli_privacy import resolve_cli_privacy_config
from video_scribe.config import AppConfig
from video_scribe.schemas.privacy import (
    PrivacyJobState,
    PrivacyMode,
    SourceClassification,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.web import WebStudioServer
from video_scribe.web.privacy_governance_views import sanitize_http_privacy_overrides
from video_scribe.web.privacy_views import get_effective_privacy_policy_payload

JOB_ID = "job_p4_unit"
FRAME_ID = "kf_000001"


def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 36), color=(180, 190, 200)).save(path)


def _seed_job(tmp_path: Path, *, job_id: str = JOB_ID) -> tuple[Path, JobStore]:
    work_root = tmp_path / "work"
    job_dir = work_root / job_id
    store = JobStore(job_dir)
    frame_path = job_dir / "keyframes" / f"{FRAME_ID}.png"
    _write_png(frame_path)
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id=FRAME_ID,
            seq_index=0,
            timestamp_sec=1.0,
            frame_index=30,
            image_path=str(frame_path),
            width=64,
            height=36,
            sharpness=90.0,
            trigger_kind=FrameTriggerKind.INITIAL,
        )
    )
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp-p4",
        policy_snapshot={
            "mode": "strict",
            "retention": {"z0_retention_days": 0, "z1_retention_days": 0},
        },
    )
    return work_root, store


def _org_policy(tmp_path: Path, *, watermark: str = "on") -> Path:
    path = tmp_path / "org-policy.yaml"
    path.write_text(
        "privacy:\n"
        "  enabled: true\n"
        "  mode: strict\n"
        f"  watermark_attenuation: {watermark}\n",
        encoding="utf-8",
    )
    return path


def test_cli_watermark_invalid_exits_two(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"not-a-real-video")
    result = CliRunner().invoke(
        app,
        ["extract", str(video), "--watermark-attenuation", "bogus"],
    )
    assert result.exit_code == 2


def test_cli_watermark_cannot_downgrade_org_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = _org_policy(tmp_path, watermark="on")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(policy))
    effective = resolve_cli_privacy_config(
        AppConfig(), watermark_attenuation="off"
    )
    assert effective.enabled is True
    assert effective.watermark_attenuation == "on"


def test_privacy_cleanup_cli_dry_run(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "cleanup",
            "--job-id",
            JOB_ID,
            "--work-root",
            str(work_root),
            "--zone",
            "all",
            "--dry-run",
            "--force",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["requested_zone"] == "all"


def test_privacy_cleanup_cli_rejects_unknown_zone(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "cleanup",
            "--job-id",
            JOB_ID,
            "--work-root",
            str(work_root),
            "--zone",
            "z9",
        ],
    )
    assert result.exit_code == 2


def test_privacy_audit_export_writes_atomically(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    output = tmp_path / "audit.json"
    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "audit-export",
            "--job-id",
            JOB_ID,
            "--work-root",
            str(work_root),
            "--format",
            "json",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    assert output.is_file()
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["job_id"] == JOB_ID
    assert payload["schema_version"] == "1.0"


def test_privacy_audit_export_rejects_job_directory_target(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    inside = work_root / JOB_ID / "audit.json"
    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "audit-export",
            "--job-id",
            JOB_ID,
            "--work-root",
            str(work_root),
            "--output",
            str(inside),
        ],
    )
    assert result.exit_code == 2
    assert not inside.exists()


def test_privacy_audit_export_rejects_symlink(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlinks unavailable on this platform")
    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "audit-export",
            "--job-id",
            JOB_ID,
            "--work-root",
            str(work_root),
            "--output",
            str(link),
        ],
    )
    assert result.exit_code == 2


def test_policy_payload_exposes_org_and_proxy_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = _org_policy(tmp_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(policy))
    payload = get_effective_privacy_policy_payload(None)
    for key in (
        "org_policy_locked",
        "org_policy_locked_failure",
        "org_policy_source",
        "org_policy_sha256",
        "org_policy_fingerprint",
        "org_locked_watermark_attenuation",
        "watermark_attenuation",
        "proxy",
    ):
        assert key in payload
    assert payload["org_policy_locked"] is True
    assert payload["org_locked_watermark_attenuation"] == "on"
    assert "ca_bundle_path" not in payload["proxy"]
    assert "proxy_url" not in payload["proxy"]


def test_sanitize_http_privacy_overrides_blocks_all_dangerous_keys() -> None:
    cleaned = sanitize_http_privacy_overrides(
        {
            "enabled": True,
            "mode": "strict",
            "watermark_attenuation": "auto",
            "proxy": {"mode": "corporate_explicit"},
            "approved_destinations": [{"destination_id": "evil"}],
            "org_policy_locked_failure": False,
            "allow_original_upload": True,
            "allow_raw_audio_upload": True,
            "allow_external_tools": True,
            "allow_unapproved_destinations": True,
            "unknown_field": "x",
            "semantic": {"company_names": ["Acme"], "not_a_field": 1},
        }
    )
    assert cleaned["enabled"] is True
    assert cleaned["watermark_attenuation"] == "auto"
    assert cleaned["semantic"] == {"company_names": ["Acme"]}
    for key in (
        "proxy",
        "approved_destinations",
        "org_policy_locked_failure",
        "allow_original_upload",
        "allow_raw_audio_upload",
        "allow_external_tools",
        "allow_unapproved_destinations",
        "unknown_field",
    ):
        assert key not in cleaned


def test_sanitize_http_privacy_overrides_logo_raises() -> None:
    with pytest.raises(ValueError, match="logo_template_paths"):
        sanitize_http_privacy_overrides({"logo_template_paths": ["C:/secret.png"]})
    with pytest.raises(ValueError, match="logo_template_paths"):
        sanitize_http_privacy_overrides(
            {"semantic": {"logo_template_paths": ["C:/secret.png"]}}
        )


def test_web_policy_route_and_cleanup_routes(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        status, _headers, body = _http(
            f"{server.url}api/privacy/policy",
            headers={"X-VS-Token": server.token},
        )
        assert status == 200
        policy = json.loads(body)
        assert "org_policy_source" in policy
        assert "watermark_attenuation" in policy

        status, headers, body = _http(
            f"{server.url}api/jobs/{JOB_ID}/privacy/audit-export?format=md",
            headers={"X-VS-Token": server.token},
        )
        assert status == 200
        assert headers.get("Content-Type", headers.get("content-type")) == (
            "text/markdown; charset=utf-8"
        )
        assert "Cache-Control" in headers or "cache-control" in headers
        assert b"# " in body

        status, _headers, body = _http(
            f"{server.url}api/jobs/{JOB_ID}/privacy/cleanup",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Content-Type": "application/json",
            },
            body=json.dumps({"zone": "all", "dry_run": True}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(body)["dry_run"] is True

        status, _headers, body = _http(
            f"{server.url}api/privacy/retention/cleanup",
            method="POST",
            headers={
                "X-VS-Token": server.token,
                "Content-Type": "application/json",
            },
            body=json.dumps({"zone": "all", "dry_run": True}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(body)["dry_run"] is True


def test_studio_template_has_p4_controls_and_bilingual_keys() -> None:
    from video_scribe.web import STUDIO_TEMPLATE_PATH

    text = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    for control in (
        "stepPrivacyWatermark",
        "privacyWatermarkSelect",
        "privacyCleanupResult",
        "privacyViewState",
        "privacy-export-json",
        "privacy-export-md",
        "privacy-cleanup-dry",
    ):
        assert control in text
    for key in (
        "privacy.watermark.label",
        "privacy.watermark.locked",
        "privacy.retention",
        "privacy.audit",
        "privacy.status.active",
        "privacy.status.expired",
        "privacy.status.revoked",
    ):
        assert f'"{key}"' in text
    assert "http://" not in text.lower()
    assert "https://" not in text.lower()
    assert "innerHTML" not in text
    assert "outerHTML" not in text
