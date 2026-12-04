"""Track 3C unit tests: subtitle/ASR sanitization and batched privacy merge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_scribe.config import PrivacyConfig
from video_scribe.ingest.subtitles import SubtitleCue, transcribe_video_audio
from video_scribe.privacy.batch_privacy import (
    is_child_privacy_reuse_valid,
    merge_collection_privacy_views,
    opaque_collection_id,
    resolve_child_authorization,
    sanitize_collection_provenance_and_warnings,
    sanitize_collection_warnings,
)
from video_scribe.privacy.models import PrivacyPolicyError
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.subtitle_privacy import sanitize_subtitle_cues
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyMode,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.state.store import JobStore


def _auth(
    *,
    job_id: str = "job_p3",
    purposes: tuple[RequestPurpose, ...] = (RequestPurpose.AUDIO_ASR,),
    categories: tuple[MarkCategory, ...] = (MarkCategory.AUDIO_ENTITY,),
    expires_in: timedelta = timedelta(hours=1),
) -> AuthorizationRecord:
    now = datetime.now(UTC)
    return AuthorizationRecord(
        authorization_id=f"auth_{job_id}",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=categories,
        allowed_purposes=purposes,
        allowed_destination_ids=("dest_local",),
        issued_at_utc=(now - timedelta(minutes=1)).isoformat(),
        expires_at_utc=(now + expires_in).isoformat(),
    )


def _standard_config() -> PrivacyConfig:
    return PrivacyConfig(enabled=True, mode=PrivacyMode.STANDARD)


# ---------------------------------------------------------------------------
# sanitize_subtitle_cues
# ---------------------------------------------------------------------------


def test_subtitle_sanitize_disabled_config_returns_original_cues() -> None:
    cues = [SubtitleCue(0.0, 1.5, "alice@example.com")]
    result = sanitize_subtitle_cues(
        cues,
        privacy_config=PrivacyConfig(enabled=False),
        job_id="job_p3",
        source_id="src_p3",
        source_classification=SourceClassification.UNKNOWN,
    )
    assert result.decision == PrivacyDecision.ALLOW
    assert result.cues == tuple(cues)
    assert result.redacted_count == 0


def test_subtitle_sanitize_retags_entity_and_preserves_spans() -> None:
    cues = [SubtitleCue(2.25, 4.75, "Contact alice@example.com today")]
    result = sanitize_subtitle_cues(
        cues,
        privacy_config=_standard_config(),
        job_id="job_p3",
        source_id="src_p3",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(),
    )
    assert result.decision == PrivacyDecision.ALLOW
    assert result.redacted_count >= 1
    assert len(result.cues) == 1
    assert result.cues[0].start_sec == 2.25
    assert result.cues[0].end_sec == 4.75
    assert "alice@example.com" not in result.cues[0].text
    assert "[REDACTED_AUDIO_ENTITY]" in result.cues[0].text
    assert {finding.category for finding in result.findings} <= {
        MarkCategory.AUDIO_ENTITY
    }


def test_subtitle_sanitize_uses_pseudonymizer_when_supplied() -> None:
    from video_scribe.privacy.pseudonymizer import Pseudonymizer

    result = sanitize_subtitle_cues(
        [SubtitleCue(0.0, 1.0, "Contact alice@example.com today")],
        privacy_config=_standard_config(),
        job_id="job_p3",
        source_id="src_p3",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        authorization=_auth(),
        pseudonymizer=Pseudonymizer(
            job_id="job_p3", reversible=True, allow_persistent=False
        ),
    )
    assert result.decision == PrivacyDecision.ALLOW
    assert "alice@example.com" not in result.cues[0].text
    assert "[EMAIL_" in result.cues[0].text


def test_subtitle_sanitize_never_leaks_cues_when_decision_blocks() -> None:
    result = sanitize_subtitle_cues(
        [SubtitleCue(0.0, 1.0, "key sk-proj-abc1234567890XYZ_12345")],
        privacy_config=_standard_config(),
        job_id="job_p3",
        source_id="src_p3",
        source_classification=SourceClassification.UNKNOWN,
    )
    assert result.decision in {PrivacyDecision.BLOCK, PrivacyDecision.LOCAL_ONLY}
    assert result.cues == ()
    assert result.redacted_count == 0


def test_subtitle_sanitize_protected_category_keeps_floor_severity() -> None:
    result = sanitize_subtitle_cues(
        [SubtitleCue(0.0, 1.0, "Customer record: alice@example.com")],
        privacy_config=_standard_config(),
        job_id="job_p3",
        source_id="src_p3",
        source_classification=SourceClassification.PROTECTED_THIRD_PARTY,
    )
    assert result.decision != PrivacyDecision.ALLOW
    assert result.cues == ()


# ---------------------------------------------------------------------------
# subtitles.transcribe_video_audio P0-6 ordering
# ---------------------------------------------------------------------------


def test_local_transcriber_runs_before_cloud_gate(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video-bytes" * 64)
    calls: list[str] = []

    def transcriber(path: Path, model: str) -> list[SubtitleCue]:
        calls.append(model)
        return [SubtitleCue(0.0, 1.0, "local cue")]

    cues, cached = transcribe_video_audio(
        video,
        cache_dir=tmp_path / "cache",
        base_url="",
        model="whisper-local",
        transcriber_fn=transcriber,
        privacy_config=_standard_config(),
        privacy_gateway=None,
    )
    assert cached is False
    assert calls == ["whisper-local"]
    assert [cue.text for cue in cues] == ["local cue"]


def test_local_transcriber_failure_never_falls_back_to_cloud(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video-bytes" * 64)

    def failing_transcriber(path: Path, model: str) -> list[SubtitleCue]:
        raise RuntimeError("local model crashed")

    with pytest.raises(PrivacyPolicyError) as excinfo:
        transcribe_video_audio(
            video,
            cache_dir=tmp_path / "cache",
            base_url="",
            model="whisper-local",
            transcriber_fn=failing_transcriber,
            privacy_config=_standard_config(),
            privacy_gateway=None,
        )
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes
    assert excinfo.value.decision == PrivacyDecision.LOCAL_ONLY


# ---------------------------------------------------------------------------
# batch_privacy
# ---------------------------------------------------------------------------


def _item(
    index: int,
    *,
    item_id: str = "item_001",
    rel_path: str = "secret/chapter_one.mp4",
    child_job_id: str = "batch_child_001",
    chapter_title: str = "Secret Chapter",
) -> SimpleNamespace:
    return SimpleNamespace(
        index=index,
        item_id=item_id,
        rel_path=rel_path,
        child_job_id=child_job_id,
        chapter_title=chapter_title,
        source_path=rel_path,
    )


def _view(
    view_kind: str = "sanitized",
    *,
    restored: bool = False,
    shareable: bool = True,
    scope: str | None = "collection:col_1",
    fingerprint: str = "fp_1",
    origin: str = "cloud_sanitized",
    unverified: tuple[str, ...] = (),
) -> PrivacyViewMetadata:
    if view_kind != "sanitized" or restored:
        shareable = False
    return PrivacyViewMetadata(
        view_kind=view_kind,
        policy_fingerprint=fingerprint,
        restored=restored,
        shareable_external=shareable,
        mapping_scope=scope,
        origin_kind=origin,
        unverified_block_ids=unverified,
    )


def _entry(item: SimpleNamespace, view: PrivacyViewMetadata | None) -> SimpleNamespace:
    document = MergedDocument(job_id=item.child_job_id, source_video="raw.mp4")
    document.privacy_view = view
    return SimpleNamespace(
        item=item,
        child_job_id=item.child_job_id,
        document=document,
    )


def test_resolve_child_authorization_matches_and_never_borrows() -> None:
    auth = _auth()
    item = _item(1)
    assert resolve_child_authorization(None, item, auth) is auth
    mapping = {"batch_child_001": auth}
    assert resolve_child_authorization(mapping, item) is auth
    assert resolve_child_authorization({}, item, auth) is None
    assert resolve_child_authorization({"other": auth}, item, auth) is None


def test_is_child_privacy_reuse_valid_requires_state_policy_and_auth(
    tmp_path: Path,
) -> None:
    job_id = "batch_child_001"
    child_dir = tmp_path / job_id
    store = JobStore(child_dir)
    config = _standard_config()
    fingerprint = PrivacyPolicyEngine(config).policy_fingerprint
    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    auth = _auth(job_id=job_id)
    store.save_privacy_authorization(auth)

    assert is_child_privacy_reuse_valid(child_dir, job_id, config, auth) is True
    assert is_child_privacy_reuse_valid(child_dir, job_id, config, None) is False

    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="BLOCKED",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint=fingerprint,
    )
    assert is_child_privacy_reuse_valid(child_dir, job_id, config, auth) is False

    store.upsert_privacy_job(
        job_id,
        privacy_mode=PrivacyMode.STANDARD,
        state="COMPLETE",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        policy_fingerprint="stale",
    )
    assert is_child_privacy_reuse_valid(child_dir, job_id, config, auth) is False


def test_merge_views_mixed_local_full_and_none_is_local_full() -> None:
    entries = [
        _entry(_item(0, child_job_id="child_a"), _view()),
        _entry(_item(1, child_job_id="child_b"), None),
    ]
    merged = merge_collection_privacy_views(
        entries, global_block_id_map={}, final_blocks=()
    )
    assert merged is not None
    assert merged.view_kind == "local_full"
    assert merged.shareable_external is False
    assert merged.restored is False


def test_merge_views_restored_forces_local_full() -> None:
    entries = [
        _entry(_item(0), _view(restored=True)),
        _entry(_item(1), _view()),
    ]
    merged = merge_collection_privacy_views(
        entries, global_block_id_map={}, final_blocks=()
    )
    assert merged is not None
    assert merged.view_kind == "local_full"
    assert merged.restored is True
    assert merged.shareable_external is False


def test_merge_views_keeps_scope_only_when_all_children_share_it() -> None:
    shared = merge_collection_privacy_views(
        [_entry(_item(0), _view()), _entry(_item(1), _view())],
        global_block_id_map={},
        final_blocks=(),
    )
    assert shared is not None and shared.mapping_scope == "collection:col_1"

    mixed = merge_collection_privacy_views(
        [
            _entry(_item(0), _view()),
            _entry(_item(1), _view(scope="collection:col_2")),
        ],
        global_block_id_map={},
        final_blocks=(),
    )
    assert mixed is not None and mixed.mapping_scope is None


def test_merge_views_remaps_unverified_ids_and_unions_final_blocks() -> None:
    entries = [
        _entry(_item(0), _view(unverified=("blk_local_1",))),
        _entry(_item(1), _view(unverified=())),
    ]
    final_blocks = [
        DocumentBlock(
            block_id="blk_00009",
            block_type=BlockType.PARAGRAPH,
            text="x",
            redaction_uncertain=True,
        )
    ]
    merged = merge_collection_privacy_views(
        entries,
        global_block_id_map={(0, "blk_local_1"): "blk_00003"},
        final_blocks=final_blocks,
    )
    assert merged is not None
    assert merged.unverified_block_ids == ("blk_00003", "blk_00009")


def test_merge_views_untrusted_origin_is_never_shareable() -> None:
    merged = merge_collection_privacy_views(
        [_entry(_item(0), _view(origin="untrusted_external_import"))],
        global_block_id_map={},
        final_blocks=(),
    )
    assert merged is not None
    assert merged.shareable_external is False
    assert merged.origin_kind == "untrusted_external_import"


def test_sanitize_collection_warnings_and_provenance_scrub_raw_values() -> None:
    root = Path("/private/root")
    item = _item(0, rel_path="secret/chapter_one.mp4", chapter_title="Secret Chapter")
    entries = [_entry(item, _view())]
    warnings = [
        f"[{item.chapter_title}] failed at {item.rel_path} in {root} ({item.child_job_id})"
    ]
    scrubbed = sanitize_collection_warnings(warnings, entries, root_dir=root)
    assert scrubbed
    assert "Secret Chapter" not in scrubbed[0]
    assert "secret/chapter_one.mp4" not in scrubbed[0]
    assert "/private/root" not in scrubbed[0]
    assert item.child_job_id not in scrubbed[0]

    provenance = {
        "root_dir": str(root),
        "sources": [{"rel_path": item.rel_path, "chapter_title": item.chapter_title}],
        "blocks": [{"global_block_id": "blk_00001", "source_path": item.rel_path}],
        "schema_version": "1",
    }
    sanitized, sanitized_warnings = sanitize_collection_provenance_and_warnings(
        provenance, warnings, entries, root_dir=root
    )
    dumped = str(sanitized)
    assert "Secret Chapter" not in dumped
    assert "secret/chapter_one.mp4" not in dumped
    assert sanitized["blocks"][0]["global_block_id"] == "blk_00001"
    assert sanitized["schema_version"] == "1"
    assert sanitized_warnings == scrubbed
    assert provenance["root_dir"] == str(root)  # input is not mutated


def test_opaque_collection_id_is_stable_and_non_reversible() -> None:
    first = opaque_collection_id("child", "raw_job_id")
    second = opaque_collection_id("child", "raw_job_id")
    assert first == second
    assert first.startswith("child_")
    assert "raw_job_id" not in first
