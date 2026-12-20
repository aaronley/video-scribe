"""Tests for D4 engineering invariants (stale patch, confidence, budget, job lock, keystore)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

from video_scribe.config import RecognitionConfig
from video_scribe.export.report import build_report_payload
from video_scribe.privacy.keystore import (
    LocalKeyProvider,
    _windows_dacl_is_restrictive,
    _windows_get_sddl,
    _windows_sddl_is_restrictive,
)
from video_scribe.privacy.models import PrivacyKeystoreError
from video_scribe.recognition.base import MockRecognizer
from video_scribe.recognition.batcher import BatchRecognizer, BudgetExceededError
from video_scribe.recognition.openai_vlm import parse_blocks_payload
from video_scribe.recognition.sidecar import _clamp_confidence
from video_scribe.revision import (
    BlockPatch,
    BlockPatchFields,
    ReviewDocument,
    ReviewItem,
    RevisionConflictError,
    RevisionPatch,
    apply_patch_to_document,
    build_revision_plan,
    compute_document_sha256,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode
from video_scribe.state.job_lock import JOB_LOCK_FILENAME, JobLockedError, acquire_job_lock
from video_scribe.state.store import JobStore
from video_scribe.stitching.healer import _combine_confidence

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_doc(text: str = "Original text") -> MergedDocument:
    return MergedDocument(
        job_id="job_d4",
        title="D4 Test",
        source_video="sample.mp4",
        blocks=[
            DocumentBlock(
                block_id="blk_0001",
                block_type=BlockType.PARAGRAPH,
                text=text,
                provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
            )
        ],
    )


def _make_keyframes(count: int, img_dir: Path) -> list[KeyframeRecord]:
    img_dir.mkdir(parents=True, exist_ok=True)
    records: list[KeyframeRecord] = []
    for idx in range(count):
        path = img_dir / f"kf_{idx:05d}.png"
        path.write_bytes(b"fake-png")
        records.append(
            KeyframeRecord(
                frame_id=f"kf_{idx:05d}",
                seq_index=idx,
                timestamp_sec=float(idx),
                trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
                image_path=str(path),
                width=64,
                height=64,
            )
        )
    return records


# ------------------------------------------------------- 1. Stale revision patch conflict


def test_revision_plan_stamps_document_sha256_and_rejects_stale_patch(tmp_path: Path) -> None:
    doc_v1 = _make_doc("Version 1")
    review = ReviewDocument(
        schema="video-scribe-review/1.1",
        job_id="job_d4",
        items=[ReviewItem(block_id="blk_0001", status="flagged", note="Fix wording")],
    )
    plan = build_revision_plan(
        job_id="job_d4",
        work_dir=tmp_path,
        review_path=str(tmp_path / "review.json"),
        document=doc_v1,
        review=review,
    )
    assert plan.base_document_sha256 == compute_document_sha256(doc_v1)

    patch = RevisionPatch(
        schema="video-scribe-revision-patch/1.0",
        job_id="job_d4",
        base_document_sha256=plan.base_document_sha256,
        edits=[
            BlockPatch(
                block_id="blk_0001",
                action="update",
                fields=BlockPatchFields(text="Version 2"),
            )
        ],
    )
    outcome = apply_patch_to_document(doc_v1, patch, work_dir=tmp_path)
    assert outcome.document.blocks[0].text == "Version 2"

    # Re-applying the stale patch built against v1 onto v2 must fail closed.
    with pytest.raises(RevisionConflictError, match="Stale revision patch"):
        apply_patch_to_document(outcome.document, patch, work_dir=tmp_path)


def test_revision_patch_rejects_mismatched_base_revision_id(tmp_path: Path) -> None:
    doc = _make_doc("Body")
    patch = RevisionPatch(
        schema="video-scribe-revision-patch/1.0",
        job_id="job_d4",
        base_revision_id="rev_0001",
        edits=[
            BlockPatch(
                block_id="blk_0001",
                action="update",
                fields=BlockPatchFields(text="Updated"),
            )
        ],
    )
    with pytest.raises(RevisionConflictError, match="document revision changed"):
        apply_patch_to_document(doc, patch, work_dir=tmp_path, current_revision_id="rev_0002")


# ------------------------------------------------------- 2. DocumentBlock.confidence unknown


def test_document_block_confidence_defaults_to_unknown_none() -> None:
    block = DocumentBlock(block_type=BlockType.PARAGRAPH, text="Hello")
    assert block.confidence is None

    parsed = parse_blocks_payload(
        {"blocks": [{"type": "paragraph", "text": "No confidence key"}]},
        batch_id="batch_0000",
        keyframes=[],
    )
    assert len(parsed) == 1
    assert parsed[0].confidence is None

    parsed_explicit = parse_blocks_payload(
        {"blocks": [{"type": "paragraph", "text": "With confidence", "confidence": 0.42}]},
        batch_id="batch_0000",
        keyframes=[],
    )
    assert parsed_explicit[0].confidence == pytest.approx(0.42)

    assert _clamp_confidence(None) is None
    assert _clamp_confidence("not-a-number") is None
    assert _clamp_confidence(float("nan")) is None
    assert _clamp_confidence(0.75) == pytest.approx(0.75)

    assert _combine_confidence(None, None) is None
    assert _combine_confidence(0.4, None) == pytest.approx(0.4)
    assert _combine_confidence(None, 0.8) == pytest.approx(0.8)
    assert _combine_confidence(0.9, 0.35) == pytest.approx(0.35)


def test_report_payload_handles_unknown_confidence_without_false_warning() -> None:
    doc = MergedDocument(
        job_id="job_conf",
        source_video="sample.mp4",
        blocks=[
            DocumentBlock(
                block_id="blk_unknown",
                block_type=BlockType.PARAGRAPH,
                text="Unknown confidence block",
                provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
            ),
            DocumentBlock(
                block_id="blk_low",
                block_type=BlockType.PARAGRAPH,
                text="Low confidence block",
                confidence=0.35,
                provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
            ),
        ],
    )
    payload = build_report_payload(
        doc,
        keyframes=[],
        stitch_decisions=[],
    )
    by_id = {b["block_id"]: b for b in payload["blocks"]}
    assert by_id["blk_unknown"]["confidence"] is None
    assert "low_confidence" not in by_id["blk_unknown"]["risk_tags"]
    assert by_id["blk_low"]["confidence"] == pytest.approx(0.35)
    assert "low_confidence" in by_id["blk_low"]["risk_tags"]


# ------------------------------------------------------- 3. Concurrent budget pre-reservation


def test_concurrent_batcher_pre_reserves_budget_without_burst_overshoot(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "budget_concurrent")
    records = _make_keyframes(6, tmp_path / "kf")
    cfg = RecognitionConfig(
        batch_size_scroll=1,
        batch_size_page=1,
        concurrency=4,
        use_sequential_anchor=False,
        max_cost_usd=0.05,
    )
    backend = MockRecognizer(blocks_per_frame=0, cost_per_batch=0.02, delay_sec=0.02)
    with pytest.raises(BudgetExceededError):
        BatchRecognizer(backend, store, cfg, detected_mode=MotionMode.SCROLL).run(records)

    saved = store.load_batches()
    total_spent = sum(item.cost_usd for item in saved)
    assert len(saved) <= 2
    assert total_spent <= 0.05


def test_concurrent_batcher_rejects_oversized_estimated_batch_before_dispatch(
    tmp_path: Path,
) -> None:
    class _PricedMock(MockRecognizer):
        def __init__(self) -> None:
            super().__init__(blocks_per_frame=0, cost_per_batch=0.5)
            self.calls = 0

        def estimate_batch_cost_usd(self, keyframes: object) -> float:
            return 0.5

        async def recognize_batch(self, *args, **kwargs):  # type: ignore[override]
            self.calls += 1
            return await super().recognize_batch(*args, **kwargs)

    store = JobStore(tmp_path / "budget_est")
    records = _make_keyframes(2, tmp_path / "kf_est")
    cfg = RecognitionConfig(
        batch_size_scroll=1,
        batch_size_page=1,
        concurrency=2,
        use_sequential_anchor=False,
        max_cost_usd=0.10,
    )
    backend = _PricedMock()
    with pytest.raises(BudgetExceededError):
        BatchRecognizer(backend, store, cfg, detected_mode=MotionMode.SCROLL).run(records)
    assert backend.calls == 0


# ------------------------------------------------------- 4. Cross-process & cross-thread .job.lock


def test_job_lock_reentrant_same_thread_and_blocks_other_thread(tmp_path: Path) -> None:
    work_dir = tmp_path / "job_lock_thread"
    other_error: list[Exception] = []

    with acquire_job_lock(work_dir, operation="outer") as lock_path:
        assert lock_path == work_dir / JOB_LOCK_FILENAME
        # Re-entrant within the same thread must succeed.
        with acquire_job_lock(work_dir, operation="inner"):
            pass

        def _contend() -> None:
            try:
                with acquire_job_lock(work_dir, operation="other_thread"):
                    pass
            except Exception as exc:  # pragma: no cover - captured for assertion
                other_error.append(exc)

        thread = threading.Thread(target=_contend)
        thread.start()
        thread.join(timeout=5.0)

    assert len(other_error) == 1
    assert isinstance(other_error[0], JobLockedError)

    # Lock is released cleanly after outer context exits.
    with acquire_job_lock(work_dir, operation="after_release"):
        pass


def test_job_lock_blocks_concurrent_os_process(tmp_path: Path) -> None:
    work_dir = tmp_path / "job_lock_proc"
    probe = (
        "import sys; from pathlib import Path; "
        "from video_scribe.state.job_lock import JobLockedError, acquire_job_lock\n"
        "try:\n"
        "    with acquire_job_lock(Path(sys.argv[1]), operation='child'):\n"
        "        sys.exit(0)\n"
        "except JobLockedError:\n"
        "    sys.exit(42)\n"
    )
    with acquire_job_lock(work_dir, operation="parent"):
        proc = subprocess.run(
            [sys.executable, "-c", probe, str(work_dir)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 42, (
            f"expected 42 (JobLockedError), got {proc.returncode}: {proc.stderr}"
        )

    proc_after = subprocess.run(
        [sys.executable, "-c", probe, str(work_dir)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_after.returncode == 0, proc_after.stderr


# ------------------------------------------------------- 5. Keystore Windows DACL & extra


def test_windows_sddl_restrictiveness_parser() -> None:
    assert _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FA;;;SY)"
    )
    assert _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;FA;;;OW)"
    )
    # Reject Everyone (WD) even after SY, Authenticated Users (AU), Built-in Users (BU), null DACL.
    assert not _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:(A;;FA;;;SY)(A;;FR;;;WD)"
    )
    assert not _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:(A;;FR;;;WD)(A;;FA;;;SY)"
    )
    assert not _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:(A;;FR;;;BU)(A;;FA;;;SY)"
    )
    assert not _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:(A;;FR;;;AU)(A;;FA;;;SY)"
    )
    assert not _windows_sddl_is_restrictive(
        "O:S-1-5-21-1-2-3-1001D:NO_ACCESS_CONTROL"
    )
    assert not _windows_sddl_is_restrictive("O:S-1-5-21-1-2-3-1001")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS DACL check only")
def test_windows_keystore_enforces_and_rejects_world_readable_dacl(tmp_path: Path) -> None:
    import ctypes
    import ctypes.wintypes as wt

    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    key_file = key_dir / "privacy.key"

    provider = LocalKeyProvider(key_file_path=key_file, prefer_keyring=False)
    assert provider.source == "file"
    sddl = _windows_get_sddl(key_file)
    assert "D:P" in sddl
    assert _windows_dacl_is_restrictive(key_file) is True
    assert provider.inspect_key_security()["permissions_enforced"] is True

    # Explicitly widen DACL to Everyone (WD) via Win32 API and assert fail-closed rejection.
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wt.LPCWSTR, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.ULONG)
    ]
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wt.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.BOOL),
    ]
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    sd = ctypes.c_void_p()
    assert advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:P(A;;FA;;;WD)(A;;FA;;;SY)", 1, ctypes.byref(sd), None
    )
    try:
        present, dacl_ptr, defaulted = wt.BOOL(), ctypes.c_void_p(), wt.BOOL()
        assert advapi32.GetSecurityDescriptorDacl(
            sd, ctypes.byref(present), ctypes.byref(dacl_ptr), ctypes.byref(defaulted)
        )
        rc = advapi32.SetNamedSecurityInfoW(
            str(key_file), 1, 0x00000004 | 0x80000000, None, None, dacl_ptr, None
        )
        assert rc == 0
    finally:
        kernel32.LocalFree(sd)

    assert _windows_dacl_is_restrictive(key_file) is False
    assert provider.inspect_key_security()["permissions_enforced"] is False
    with pytest.raises(PrivacyKeystoreError, match="NTFS DACL"):
        LocalKeyProvider(key_file_path=key_file, prefer_keyring=False)


def test_pyproject_declares_privacy_keyring_extra_and_v2_standard_checksum() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert "privacy-keyring" in extras
    assert any(dep.startswith("keyring") for dep in extras["privacy-keyring"])

    std_path = REPO_ROOT / "docs" / "UNIVERSAL_DEVELOPMENT_STANDARD.md"
    digest = hashlib.sha256(std_path.read_bytes()).hexdigest()
    assert digest == "1034dfa9b52dd115f9b01928276185df68db6010f96d58544359019a365e1004"
