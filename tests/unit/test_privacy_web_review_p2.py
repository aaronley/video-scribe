"""Track 2C tests: interactive privacy review API and Studio template guards."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from video_scribe.privacy.models import (
    ManualRedactionBox,
    compute_manual_boxes_sha256,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyJobState,
    PrivacyMode,
    ReasonCode,
    SanitizedArtifactRef,
    SourceClassification,
    SourceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.web import STUDIO_TEMPLATE_PATH, WebStudioServer
from video_scribe.web.privacy_review_helpers import semantic_policy_summary
from video_scribe.web.privacy_views import (
    _coerce_manual_boxes,
    approve_job_privacy,
    get_job_privacy_payload,
    prepare_job_privacy,
    resolve_privacy_preview_image,
    save_job_privacy_boxes,
)

JOB_ID = "job_privacy_review"
EMPTY_SHA = compute_manual_boxes_sha256(())
FRAME_IDS = ("kf_000001", "kf_000002")


def _http_request(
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


def _write_png(path: Path, color: tuple[int, int, int] = (210, 220, 230)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (96, 54), color=color).save(path)


def _seed_job(
    tmp_path: Path,
    *,
    with_z1: bool = True,
    stale_sha: bool = False,
) -> tuple[Path, JobStore]:
    work_root = tmp_path / "work"
    job_dir = work_root / JOB_ID
    store = JobStore(job_dir)
    for index, frame_id in enumerate(FRAME_IDS):
        frame_path = job_dir / "keyframes" / f"{frame_id}.png"
        _write_png(frame_path, color=(200 + index * 10, 210, 220))
        store.upsert_keyframe(
            KeyframeRecord(
                frame_id=frame_id,
                seq_index=index,
                timestamp_sec=float(index + 1),
                frame_index=(index + 1) * 30,
                image_path=str(frame_path),
                width=96,
                height=54,
                sharpness=100.0,
                trigger_kind=FrameTriggerKind.INITIAL,
            )
        )
    store.upsert_privacy_job(
        JOB_ID,
        privacy_mode=PrivacyMode.STRICT,
        state=PrivacyJobState.CANDIDATE_READY,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="fp-current",
        policy_snapshot={"mode": "strict"},
    )
    if with_z1:
        artifact_dir = job_dir / "privacy" / "candidates"
        for index, frame_id in enumerate(FRAME_IDS):
            artifact_path = artifact_dir / f"{frame_id}_z1.png"
            _write_png(artifact_path, color=(120, 130, 140))
            ref = SanitizedArtifactRef(
                artifact_id=f"art_{frame_id}",
                source_id=f"src_{index}",
                frame_id=frame_id,
                content_type="image/png",
                sha256="a" * 64,
                size_bytes=artifact_path.stat().st_size,
                policy_fingerprint="fp-current",
                unreadable_regions=(NormBBox(x1=0.1, y1=0.1, x2=0.2, y2=0.2),),
            )
            store.save_privacy_artifact_ref(
                ref,
                job_id=JOB_ID,
                zone="Z1",
                rel_path=f"privacy/candidates/{frame_id}_z1.png",
                manual_boxes_sha256=("b" * 64 if stale_sha else EMPTY_SHA),
            )
    return work_root, store


def _finding(
    frame_id: str,
    *,
    finding_id: str,
    category: MarkCategory,
    confidence: float = 0.9,
    reason: ReasonCode | None = None,
    bbox: tuple[float, float, float, float] = (0.2, 0.2, 0.6, 0.5),
) -> PrivacyFinding:
    return PrivacyFinding(
        finding_id=finding_id,
        source=SourceRef(
            job_id=JOB_ID,
            source_id=f"src_{finding_id}",
            frame_id=frame_id,
            page_index=0,
            timestamp_ms=1000,
        ),
        category=category,
        confidence=confidence,
        detector_id="det",
        detector_version="1",
        bbox_norm=NormBBox(x1=bbox[0], y1=bbox[1], x2=bbox[2], y2=bbox[3]),
        policy_reason=reason,
    )


def test_manual_box_validator_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        _coerce_manual_boxes([42])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        _coerce_manual_boxes(
            [
                {
                    "bbox_norm": [0.1, 0.1, 0.2, 0.2],
                    "category": MarkCategory.PROTECTED.value,
                }
            ]
        )
    with pytest.raises(ValueError):
        _coerce_manual_boxes(
            [
                {
                    "bbox_norm": [0.1, 0.1, 0.2, 0.2],
                    "category": MarkCategory.SECRET_BODY.value,
                }
            ]
        )
    with pytest.raises(ValueError):
        _coerce_manual_boxes(
            [{"bbox_norm": [0.1, 0.1, 0.2, 0.2], "label": "x" * 121}]
        )
    with pytest.raises(ValueError):
        _coerce_manual_boxes(
            [
                {"bbox_norm": [0.1, 0.1, 0.2, 0.2]}
                for _ in range(257)
            ]
        )

    boxes = _coerce_manual_boxes(
        [{"bbox_norm": [0.1, 0.1, 0.2, 0.2], "label": "ok"}]
    )
    assert len(boxes) == 1
    assert boxes[0].category is MarkCategory.VIS_TEXT


def test_semantic_summary_never_exposes_terms() -> None:
    semantic = SimpleNamespace(
        company_names=["Acme Secret Holdings"],
        person_names=["Alice Example"],
        project_codes=["PROJECT-FALCON"],
        internal_domains=["corp.invalid"],
        custom_terms=["needle"],
        high_sensitivity_terms=["needle-2"],
        enabled_languages=["en", "zh"],
        custom_rules=[object(), object()],
        logo_template_paths=["C:/secret/logo.png"],
        min_confidence_for_auto_redact=0.8,
        max_body_overlap_ratio=0.2,
    )
    summary = semantic_policy_summary(semantic)
    encoded = json.dumps(summary, ensure_ascii=False)
    assert "Acme" not in encoded
    assert "Alice" not in encoded
    assert "PROJECT-FALCON" not in encoded
    assert "corp.invalid" not in encoded
    assert "C:/secret" not in encoded
    assert summary["term_count"] == 6
    assert summary["enabled_languages"] == ["en", "zh"]
    assert summary["custom_rule_count"] == 2
    assert summary["logo_template_count"] == 1


def test_payload_enriches_findings_frames_and_quality(tmp_path: Path) -> None:
    work_root, store = _seed_job(tmp_path)
    store.save_privacy_findings(
        JOB_ID,
        [
            _finding(
                FRAME_IDS[0],
                finding_id="f_protected",
                category=MarkCategory.PROTECTED,
                reason=ReasonCode.PROTECTED_MARK,
            ),
            _finding(
                FRAME_IDS[1],
                finding_id="f_meta",
                category=MarkCategory.DOC_METADATA,
                reason=ReasonCode.LOW_CONFIDENCE,
                confidence=0.4,
            ),
        ],
    )

    payload = get_job_privacy_payload(work_root, JOB_ID)
    protected = next(f for f in payload["findings"] if f["finding_id"] == "f_protected")
    metadata = next(f for f in payload["findings"] if f["finding_id"] == "f_meta")
    assert protected["severity"] == "high"
    assert protected["source"] == "visual"
    assert "PROTECTED_MARK" in protected["reason_codes"]
    assert metadata["severity"] == "medium"
    assert metadata["source"] == "metadata"
    assert "LOW_CONFIDENCE" in metadata["reason_codes"]

    assert len(payload["frames"]) == 2
    first = payload["frames"][0]
    assert first["frame_id"] == FRAME_IDS[0]
    assert first["has_z1"] is True
    assert first["unreadable_regions"] == [[0.1, 0.1, 0.2, 0.2]]
    assert first["z0_preview_url"].endswith("?zone=z0")
    assert first["z1_preview_url"].endswith("?zone=z1")
    assert payload["stale_z1"] is False
    assert payload["quality_summary"]["total_frames"] == 2
    assert payload["quality_summary"]["prepared_frames"] == 2
    assert payload["quality_summary"]["unreadable_region_count"] == 2
    assert payload["quality_summary"]["findings_by_category"] == {
        "DOC_METADATA": 1,
        "PROTECTED": 1,
    }
    assert payload["manual_boxes"] == []
    assert payload["manual_boxes_sha256"] == EMPTY_SHA


def test_saving_boxes_invalidates_z1_and_sets_stale(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path)
    payload = save_job_privacy_boxes(
        work_root,
        JOB_ID,
        manual_boxes=[
            {
                "bbox_norm": [0.1, 0.1, 0.3, 0.3],
                "category": "VIS_TEXT",
                "frame_id": FRAME_IDS[0],
            }
        ],
    )
    assert payload["boxes_changed"] is True
    assert payload["stale_z1"] is True
    assert len(payload["manual_boxes"]) == 1
    assert payload["manual_boxes_sha256"] != EMPTY_SHA
    assert all(not frame["has_z1"] for frame in payload["frames"])

    again = save_job_privacy_boxes(
        work_root,
        JOB_ID,
        manual_boxes=[
            {
                "bbox_norm": [0.2, 0.1, 0.3, 0.3],
                "category": "VIS_TEXT",
                "frame_id": FRAME_IDS[0],
            }
        ],
    )
    assert again["boxes_changed"] is True


def test_prepare_rejects_logo_template_overrides(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path, with_z1=False)
    with pytest.raises(ValueError, match="logo_template_paths"):
        prepare_job_privacy(
            work_root,
            JOB_ID,
            policy_overrides={"semantic": {"logo_template_paths": ["/tmp/logo.png"]}},
            manual_boxes=[],
        )
    with pytest.raises(ValueError, match="logo_template_paths"):
        prepare_job_privacy(
            work_root,
            JOB_ID,
            policy_overrides={"logo_template_paths": ["/tmp/logo.png"]},
            manual_boxes=[],
        )
    assert not (_store.load_privacy_job(JOB_ID) or {}).get("state") == "COMPLETE"


def test_approve_rejects_stale_sanitized_artifacts(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path, with_z1=False)
    with pytest.raises(ValueError, match="sanitized Z1 artifacts are stale"):
        approve_job_privacy(
            work_root,
            JOB_ID,
            grantor_role="owner",
            source_classification=SourceClassification.INTERNAL_AUTHORIZED,
            allowed_categories=[MarkCategory.VIS_TEXT],
            allowed_purposes=["recognize_batch"],
            allowed_destination_ids=["local"],
        )


def test_preview_prefers_z1_zone_and_sets_no_store(tmp_path: Path) -> None:
    work_root, store = _seed_job(tmp_path)
    job_dir = work_root / JOB_ID
    z0_path = job_dir / "keyframes" / "z0_preview.png"
    _write_png(z0_path, color=(1, 2, 3))
    z0_ref = SanitizedArtifactRef(
        artifact_id="z0_artifact",
        source_id="src_z0",
        frame_id=FRAME_IDS[0],
        content_type="image/png",
        sha256="c" * 64,
        size_bytes=z0_path.stat().st_size,
        policy_fingerprint="fp-current",
    )
    store.save_privacy_artifact_ref(
        z0_ref,
        job_id=JOB_ID,
        zone="Z0",
        rel_path="keyframes/z0_preview.png",
        manual_boxes_sha256=EMPTY_SHA,
    )

    status, path, _mime = resolve_privacy_preview_image(
        work_root, JOB_ID, FRAME_IDS[0], zone="z1"
    )
    assert status == "ok"
    assert path is not None
    assert path.name == f"{FRAME_IDS[0]}_z1.png"

    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        url = (
            f"{server.url}api/jobs/{JOB_ID}/privacy/preview/{FRAME_IDS[0]}?zone=z1"
        )
        status_code, headers, body = _http_request(
            url, headers={"X-VS-Token": server.token}
        )
        assert status_code == 200
        assert headers.get("Cache-Control") == "no-store"
        assert body == path.read_bytes()

        denied, _, _ = _http_request(url)
        assert denied == 403


def test_boxes_route_persists_and_validates(tmp_path: Path) -> None:
    work_root, _store = _seed_job(tmp_path, with_z1=False)
    with WebStudioServer(work_root=work_root, output_root=tmp_path / "out") as server:
        headers = {
            "X-VS-Token": server.token,
            "Content-Type": "application/json",
        }
        body = json.dumps(
            {
                "manual_boxes": [
                    {
                        "bbox_norm": [0.05, 0.05, 0.25, 0.25],
                        "category": "VIS_TEXT",
                        "frame_id": FRAME_IDS[0],
                    }
                ]
            }
        ).encode("utf-8")
        status, _headers, raw = _http_request(
            f"{server.url}api/jobs/{JOB_ID}/privacy/boxes",
            method="POST",
            headers=headers,
            body=body,
        )
        assert status == 200
        payload = json.loads(raw)
        assert payload["stale_z1"] is True
        assert payload["boxes_changed"] is True
        assert len(payload["manual_boxes"]) == 1

        bad_body = json.dumps({"manual_boxes": [42]}).encode("utf-8")
        bad_status, _bad_headers, bad_raw = _http_request(
            f"{server.url}api/jobs/{JOB_ID}/privacy/boxes",
            method="POST",
            headers=headers,
            body=bad_body,
        )
        assert bad_status == 400
        assert json.loads(bad_raw)["ok"] is False


def test_studio_template_privacy_ui_guards() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    assert "eval(" not in html
    assert "http://" not in html and "https://" not in html
    for required in (
        'id="privacyPill"',
        'id="stepPrivacy"',
        'id="privacyReviewModal"',
        'id="privacyZ0Overlay"',
        'id="privacyApproveBtn"',
        'id="privacySaveBoxesBtn"',
        'id="privacyPrepareBtn"',
        'data-action="privacy-view"',
        'data-action="privacy-tool"',
        '"privacy-revoke"',
    ):
        assert required in html
    assert "X-VS-Token" in html
    assert "cache: \"no-store\"" in html
    assert "createObjectURL" in html
    assert "revokeObjectURL" in html
    assert "force-upload" not in html
    assert "unlock-org" not in html
    assert ManualRedactionBox is not None
    assert PrivacyDecision is not None
