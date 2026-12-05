"""Phase 15.5 H5 unit tests: key lifecycle, governance, retention and assurance."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.config import PrivacyConfig, _tighten_vendor_governance
from video_scribe.privacy import PrivacyKeystoreError
from video_scribe.privacy import governance as governance_module
from video_scribe.privacy import keystore as keystore_module
from video_scribe.privacy import retention as retention_module
from video_scribe.privacy.audit import (
    _disclosure_budget_summary,
    build_job_audit_summary,
    export_job_audit_summary,
)
from video_scribe.privacy.governance import (
    IDENTITY_TRUST_NOTE,
    OrgPolicySource,
    OrgPolicyStatus,
    _reject_unsafe_path,
    resolve_identity_trust_tier,
)
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.pseudonymizer import EncryptedMappingStore
from video_scribe.privacy.retention import (
    STORAGE_ERASURE_DISCLAIMER,
    cleanup_crash_residual_temp_files,
)
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    DestinationTrustClass,
    IdentityTrustTier,
    VendorGovernanceMetadata,
)
from video_scribe.state.store import JobStore
from video_scribe.web import privacy_views
from video_scribe.web.privacy_views import get_effective_privacy_policy_payload

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRIES = {"[NAME]": {"plaintext": "Alice", "tag": "NAME"}}


def _provider(
    tmp_path: Path,
    *,
    name: str = "master.key",
    work_dir: Path | None = None,
    state_db: Path | None = None,
) -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / "keys" / name,
        work_dir=work_dir,
        state_db_path=state_db,
        prefer_keyring=False,
        allow_memory_fallback=False,
    )


def _mapping(tmp_path: Path, provider: LocalKeyProvider) -> EncryptedMappingStore:
    job_dir = tmp_path / "work" / "job-h5"
    return EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job-h5",
        key_provider=provider,
        state_store=None,
    )


def test_key_id_is_stable_and_rotation_advances_it(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    original_id = provider.key_id

    assert provider.key_id == provider.key_id
    assert len(original_id) == 16
    assert all(char in "0123456789abcdef" for char in original_id)

    new_id, previous_key = provider.rotate_key()
    assert len(previous_key) == 32
    assert new_id != original_id
    assert provider.key_id == new_id

    reloaded = _provider(tmp_path)
    assert reloaded.key_id == new_id


def test_rotate_key_rejects_short_material_and_symlinked_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider(tmp_path)
    with pytest.raises(Exception, match="at least 32 bytes"):
        provider.rotate_key(new_key_material=b"short")

    monkeypatch.setattr(
        "video_scribe.privacy.keystore.is_link_or_reparse",
        lambda candidate: Path(candidate) == (tmp_path / "keys"),
    )
    with pytest.raises(Exception, match="symlink or reparse point"):
        provider.rotate_key()


def test_inspect_key_security_is_secret_free(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    payload = provider.inspect_key_security()

    assert payload["source"] == "file"
    assert payload["is_persistent"] is True
    assert payload["key_id"] == provider.key_id
    assert payload["permissions_enforced"] is True
    assert payload["platform"]
    assert "NTFS" in payload["acl_note"]

    encoded = json.dumps(payload)
    assert str(provider.key_file_path) not in encoded
    assert provider.key_bytes.hex() not in encoded


def test_reencrypt_mapping_round_trip_and_old_key_rejected(tmp_path: Path) -> None:
    job_dir = tmp_path / "work" / "job-h5"
    old_provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    new_provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    store = _mapping(tmp_path, old_provider)
    assert store.save(ENTRIES) == 1

    new_key_id, _old_key = new_provider.rotate_key()
    assert new_provider.key_id == new_key_id
    assert store.key_provider is old_provider

    assert store.reencrypt_mapping_store(
        old_key_provider=old_provider, new_key_provider=new_provider
    ) == 2
    assert store.key_provider is new_provider

    entries, version = store.load()
    assert entries == ENTRIES
    assert version == 2

    stale_store = EncryptedMappingStore(
        store.path,
        job_id="job-h5",
        key_provider=old_provider,
    )
    with pytest.raises(Exception, match="authentication failed"):
        stale_store.load()


def test_reencrypt_wrong_old_key_leaves_envelope_untouched(tmp_path: Path) -> None:
    job_dir = tmp_path / "work" / "job-h5"
    old_provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    new_provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    store = _mapping(tmp_path, old_provider)
    store.save(ENTRIES)
    original = store.path.read_bytes()

    wrong_provider = _provider(
        tmp_path,
        name="wrong.key",
        work_dir=job_dir,
        state_db=job_dir / "state.db",
    )
    with pytest.raises(Exception, match="authentication failed"):
        store.reencrypt_mapping_store(
            old_key_provider=wrong_provider, new_key_provider=new_provider
        )

    assert store.path.read_bytes() == original
    assert store.load()[1] == 1


def test_reencrypt_rejects_ephemeral_key_and_rollback(tmp_path: Path) -> None:
    job_dir = tmp_path / "work" / "job-h5"
    provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    store = _mapping(tmp_path, provider)
    store.save(ENTRIES)
    original = store.path.read_bytes()

    ephemeral = LocalKeyProvider(
        prefer_keyring=False,
        allow_memory_fallback=True,
    )
    assert ephemeral.is_persistent is False
    with pytest.raises(Exception, match="persistent"):
        store.reencrypt_mapping_store(
            old_key_provider=provider, new_key_provider=ephemeral
        )

    new_provider = _provider(
        tmp_path, work_dir=job_dir, state_db=job_dir / "state.db"
    )
    new_provider.rotate_key()
    store.reencrypt_mapping_store(
        old_key_provider=provider, new_key_provider=new_provider
    )
    store.path.write_bytes(original)
    with pytest.raises(Exception, match="older than the required minimum"):
        store.load(min_mapping_version=2)


def test_vendor_governance_defaults_are_unknown_and_unverified() -> None:
    governance = VendorGovernanceMetadata()

    assert governance.runtime_location == "unknown"
    assert governance.data_retention_policy == "UNKNOWN"
    assert governance.training_opt_out == "unknown"
    assert governance.data_residency_region == "UNKNOWN"
    assert governance.contract_reviewed_at_utc is None
    assert governance.is_verified is False

    verified = governance.model_copy(
        update={
            "runtime_location": "cloud",
            "data_retention_policy": "30 days",
            "training_opt_out": "no",
            "data_residency_region": "EU",
            "contract_reviewed_at_utc": "2026-01-01T00:00:00Z",
        }
    )
    assert verified.is_verified is True


def test_tighten_vendor_governance_normalizes_utc_offsets() -> None:
    first = VendorGovernanceMetadata(
        runtime_location="cloud",
        data_retention_policy="30 days",
        training_opt_out="yes",
        data_residency_region="EU",
        contract_reviewed_at_utc="2026-01-01T00:00:00Z",
    )
    second = VendorGovernanceMetadata(
        runtime_location="cloud",
        data_retention_policy="30 days",
        training_opt_out="yes",
        data_residency_region="EU",
        contract_reviewed_at_utc="2026-01-01T08:00:00+08:00",
    )

    tightened = _tighten_vendor_governance(first, second)
    assert tightened.contract_reviewed_at_utc == "2026-01-01T00:00:00Z"

    later = VendorGovernanceMetadata(
        runtime_location="self_hosted",
        data_retention_policy="30 Days",
        training_opt_out="no",
        data_residency_region="eu",
        contract_reviewed_at_utc="2026-01-02T00:00:00Z",
    )
    tightened = _tighten_vendor_governance(second, later)
    assert tightened.runtime_location == "unknown"
    assert tightened.training_opt_out == "no"
    assert tightened.data_retention_policy == "30 days"
    assert tightened.data_residency_region == "EU"
    assert tightened.contract_reviewed_at_utc == "2026-01-01T00:00:00Z"
    assert tightened.is_verified is False


def test_policy_payload_exposes_vendor_governance_and_h7_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = ApprovedDestination(
        destination_id="dest1",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host="api.example.com",
        path_prefix="/v1",
    )
    config = PrivacyConfig.strict_default().model_copy(
        update={
            "enabled": True,
            "approved_destinations": (destination,),
        }
    )
    monkeypatch.setattr(
        privacy_views,
        "load_config",
        lambda **_kwargs: SimpleNamespace(privacy=config),
    )

    payload = get_effective_privacy_policy_payload(tmp_path)

    governance = payload["approved_destinations"][0]["vendor_governance"]
    assert governance["runtime_location"] == "unknown"
    assert governance["is_verified"] is False
    assert payload["h7_boundary_statement"]
    assert "clean-room" in payload["h7_boundary_statement"].lower()


def test_identity_trust_tier_local_vs_org_locked() -> None:
    assert resolve_identity_trust_tier(None) is IdentityTrustTier.LOCAL_SELF_ATTESTED
    assert (
        resolve_identity_trust_tier(OrgPolicyStatus())
        is IdentityTrustTier.LOCAL_SELF_ATTESTED
    )

    locked = OrgPolicyStatus(source=OrgPolicySource.SYSTEM_READONLY, locked=True)
    assert resolve_identity_trust_tier(locked) is IdentityTrustTier.ORG_POLICY_LOCKED

    failed = OrgPolicyStatus(
        source=OrgPolicySource.SYSTEM_READONLY,
        locked=True,
        locked_failure=True,
    )
    assert resolve_identity_trust_tier(failed) is IdentityTrustTier.LOCAL_SELF_ATTESTED
    assert "do not constitute enterprise IdP authentication" in IDENTITY_TRUST_NOTE


def test_f11_ancestor_reparse_returns_ancestor_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ancestor = tmp_path / "linked"
    parent = ancestor / "sub"
    parent.mkdir(parents=True)
    policy = parent / "policy.yaml"
    policy.write_text("schema_version: 1\n", encoding="utf-8")

    real_lstat = governance_module.os.lstat

    def fake_lstat(candidate: object) -> object:
        if Path(candidate) == ancestor:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK,
                st_file_attributes=0,
                st_size=0,
            )
        return real_lstat(candidate)

    monkeypatch.setattr(governance_module.os, "lstat", fake_lstat)
    assert (
        _reject_unsafe_path(policy, OrgPolicySource.SYSTEM_READONLY)
        == "ancestor_dir_unsafe"
    )


def test_cleanup_crash_residual_temp_files_only_removes_whitelist(
    tmp_path: Path,
) -> None:
    job_dir = tmp_path / "job"
    privacy = job_dir / "privacy"
    keyframes = job_dir / "keyframes"
    privacy.mkdir(parents=True)
    keyframes.mkdir(parents=True)
    for relative in (
        ".leftover.tmp",
        ".studio_patch_abc.json",
        ".patch123.tmp",
        "privacy/.secret.tmp",
    ):
        (job_dir / relative).write_text("residual", encoding="utf-8")
    protected = (
        "state.db",
        "manifest.json",
        "merged_document.json",
        "keyframes/frame.jpg",
        "privacy/mappings.enc",
    )
    for relative in protected:
        (job_dir / relative).write_text("keep", encoding="utf-8")
    nested = job_dir / "nested"
    nested.mkdir()
    (nested / ".nested.tmp").write_text("keep", encoding="utf-8")

    preview = cleanup_crash_residual_temp_files(job_dir, dry_run=True)
    assert preview == [
        ".leftover.tmp",
        ".patch123.tmp",
        ".studio_patch_abc.json",
        "privacy/.secret.tmp",
    ]
    assert (job_dir / ".leftover.tmp").exists()

    assert cleanup_crash_residual_temp_files(job_dir) == preview
    for relative in protected:
        assert (job_dir / relative).exists()
    assert (nested / ".nested.tmp").exists()
    assert not (job_dir / ".leftover.tmp").exists()


def test_cleanup_rejects_symlink_job_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    monkeypatch.setattr(
        retention_module,
        "_is_link_or_reparse",
        lambda candidate: Path(candidate) == job_dir,
    )
    with pytest.raises(ValueError, match="symlink or reparse point"):
        cleanup_crash_residual_temp_files(job_dir)


def _insert_disclosure_row(
    store: JobStore,
    *,
    task_id: str,
    requests: int,
    blocks: int,
    chars: int,
    tokens: int,
    block_ids: list[str] | None,
    reserved: int,
) -> None:
    connection = sqlite3.connect(store.state_db_path)
    try:
        connection.execute(
            "INSERT INTO privacy_disclosure_state "
            "(job_id, task_id, processing_profile, payload_profile, "
            "policy_fingerprint, requests_sent, blocks_sent, chars_sent, "
            "tokens_est_sent, disclosed_block_ids_json, reserved_requests, "
            "reserved_blocks, reserved_chars, reserved_tokens_est, "
            "reserved_block_ids_json, updated_at_utc) "
            "VALUES (?, ?, 'structured_only', 'structured_only', 'fp', "
            "?, ?, ?, ?, ?, ?, 0, 0, 0, '[]', '2026-01-01T00:00:00Z')",
            (
                "job-a",
                task_id,
                requests,
                blocks,
                chars,
                tokens,
                json.dumps(block_ids) if block_ids is not None else "",
                reserved,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_audit_summary_aggregates_disclosure_budget_and_notes(
    tmp_path: Path,
) -> None:
    store = JobStore(tmp_path / "job")
    _insert_disclosure_row(
        store,
        task_id="task-1",
        requests=2,
        blocks=1,
        chars=10,
        tokens=6,
        block_ids=["block-1"],
        reserved=1,
    )
    _insert_disclosure_row(
        store,
        task_id="task-2",
        requests=1,
        blocks=1,
        chars=5,
        tokens=3,
        block_ids=["block-2"],
        reserved=0,
    )

    summary = build_job_audit_summary(store, "job-a")
    budget = summary["disclosure_budget_summary"]
    assert budget == {
        "disclosed_requests": 3,
        "disclosed_blocks": 2,
        "disclosed_chars": 15,
        "disclosed_tokens_est": 9,
        "reserved_requests": 1,
        "task_count": 2,
    }
    assert summary["identity_trust_tier"] == "local_self_attested"
    assert summary["storage_erasure_note"] == STORAGE_ERASURE_DISCLAIMER
    assert "SSD" in summary["storage_erasure_note"]

    exported, rendered = export_job_audit_summary(
        store, "job-a", format="json", include_events=False
    )
    assert exported["disclosure_budget_summary"] == budget
    assert exported["storage_erasure_note"] == STORAGE_ERASURE_DISCLAIMER
    assert "disclosure_budget_summary" in rendered
    assert "block-1" not in rendered


def test_audit_summary_handles_missing_disclosure_table(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "plain-job")
    summary = build_job_audit_summary(store, "job-a")
    assert summary["disclosure_budget_summary"] == {
        "disclosed_requests": 0,
        "disclosed_blocks": 0,
        "disclosed_chars": 0,
        "disclosed_tokens_est": 0,
        "reserved_requests": 0,
        "task_count": 0,
    }


def test_cli_key_status_and_rotate_key_never_leak_raw_key(tmp_path: Path) -> None:
    runner = CliRunner()
    key_file = tmp_path / "keys" / "master.key"
    status = runner.invoke(
        app,
        ["privacy", "key-status", "--key-file", str(key_file), "--json"],
    )
    assert status.exit_code == 0, status.output
    status_payload = json.loads(status.stdout)
    assert status_payload["source"] == "file"
    assert len(status_payload["key_id"]) == 16
    raw_key = key_file.read_text(encoding="utf-8").strip()
    assert raw_key not in status.stdout

    job_dir = tmp_path / "work" / "job-cli"
    provider = LocalKeyProvider(
        key_file_path=key_file,
        work_dir=job_dir,
        state_db_path=job_dir / "state.db",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    store = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id=job_dir.name,
        key_provider=provider,
    )
    store.save(ENTRIES)
    old_key = raw_key

    rotated = runner.invoke(
        app,
        [
            "privacy",
            "rotate-key",
            "--key-file",
            str(key_file),
            "--work-dir",
            str(job_dir),
            "--json",
        ],
    )
    assert rotated.exit_code == 0, rotated.output
    rotated_payload = json.loads(rotated.stdout)
    assert rotated_payload["old_key_id"] != rotated_payload["new_key_id"]
    assert rotated_payload["reencrypted_version"] == 2
    assert rotated_payload["mapping_reencrypted"] is True

    new_raw_key = key_file.read_text(encoding="utf-8").strip()
    assert new_raw_key != old_key
    assert old_key not in rotated.stdout
    assert new_raw_key not in rotated.stdout


def test_studio_and_readmes_are_bilingual_and_pr020_honest() -> None:
    studio = (REPO_ROOT / "src/video_scribe/web/templates/studio.html").read_text(
        encoding="utf-8"
    )
    for marker in (
        'id="stepPrivacyProfile"',
        'id="privacyProfileSelect"',
        'id="stepPrivacyEgressBanner"',
        'id="stepPrivacyVendorWarn"',
        "privacy.profile.structured_only",
        "privacy.profile.task_minimal",
        "privacy.profile.local_only",
        "privacy.egress.title",
        "privacy.vendor.warning",
        "privacy.boundary.title",
    ):
        assert marker in studio
    assert studio.count("privacy.profile.structured_only") >= 2
    assert "Processing profile" in studio
    assert "处理配置" in studio
    assert "Local risk pre-scan" in studio
    assert "本地风险预检" in studio
    assert "H6/H7 boundaries." in studio
    assert "H6/H7 边界。" in studio

    forbidden = ("100% anonymous", "all watermarks removed")
    for relative in ("README.md", "README.zh-CN.md"):
        text = (REPO_ROOT / relative).read_text(encoding="utf-8").lower()
        for phrase in forbidden:
            assert phrase not in text
    for phrase in forbidden:
        assert phrase not in studio.lower()


# ---------------------------------------------------------------------------
# H5 regression tests for the remaining Hydrogen R1 findings (P1-1, P1-2,
# P2-1, P2-2, P2-3 plus the already-fixed P1-3).
# ---------------------------------------------------------------------------


def test_keystore_init_rejects_raw_symlink_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir(parents=True)
    monkeypatch.setattr(
        keystore_module,
        "is_link_or_reparse",
        lambda candidate: Path(candidate) == keys_dir,
    )
    with pytest.raises(PrivacyKeystoreError, match="parent directory"):
        LocalKeyProvider(
            key_file_path=keys_dir / "master.key",
            prefer_keyring=False,
            allow_memory_fallback=False,
        )


def test_keystore_init_rejects_real_junction_parent(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("NTFS junction test is Windows-only")
    external = tmp_path / "external"
    external.mkdir()
    link = tmp_path / "linked"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(external)],
        check=False,
        capture_output=True,
    )
    assert created.returncode == 0, created.stderr
    try:
        with pytest.raises(PrivacyKeystoreError, match="parent directory"):
            LocalKeyProvider(
                key_file_path=link / "master.key",
                prefer_keyring=False,
                allow_memory_fallback=False,
            )
    finally:
        os.rmdir(link)


def test_rotate_key_rechecks_raw_parent_for_late_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider(tmp_path)
    key_path = tmp_path / "keys" / "master.key"
    before = key_path.read_bytes()
    before_id = provider.key_id

    monkeypatch.setattr(
        keystore_module,
        "is_link_or_reparse",
        lambda candidate: Path(candidate) == tmp_path / "keys",
    )
    with pytest.raises(PrivacyKeystoreError, match="parent directory"):
        provider.rotate_key()

    assert key_path.read_bytes() == before
    assert provider.key_id == before_id


def test_reencrypt_refuses_missing_privacy_job_row(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    store = _mapping(tmp_path, provider)
    store.save(ENTRIES)
    before = store.path.read_bytes()

    job_store = JobStore(tmp_path / "work" / "job-h5")
    assert job_store.load_privacy_job("job-h5") is None
    store.state_store = job_store

    with pytest.raises(PrivacyKeystoreError, match="privacy job row is missing"):
        store.reencrypt_mapping_store(
            old_key_provider=provider,
            new_key_provider=provider,
        )
    assert store.path.read_bytes() == before


def test_rotate_key_rolls_back_key_when_reencrypt_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    key_file = tmp_path / "keys" / "master.key"
    work_root = tmp_path / "work"
    job_dir = work_root / "job-a"
    provider = LocalKeyProvider(
        key_file_path=key_file,
        work_dir=job_dir,
        state_db_path=job_dir / "state.db",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    store = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job-a",
        key_provider=provider,
    )
    store.save(ENTRIES)
    old_key = key_file.read_bytes()

    def fail_reencrypt(self, **_kwargs: object) -> int:
        raise RuntimeError("simulated re-encrypt failure")

    monkeypatch.setattr(
        EncryptedMappingStore, "reencrypt_mapping_store", fail_reencrypt
    )
    result = runner.invoke(
        app,
        [
            "privacy",
            "rotate-key",
            "--key-file",
            str(key_file),
            "--work-dir",
            str(work_root),
            "--job-id",
            "job-a",
            "--json",
        ],
    )
    assert result.exit_code == 2, result.output
    assert key_file.read_bytes() == old_key

    restored = LocalKeyProvider(
        key_file_path=key_file,
        work_dir=job_dir,
        state_db_path=job_dir / "state.db",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    entries, _version = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job-a",
        key_provider=restored,
    ).load()
    assert entries == ENTRIES


def test_rotate_key_discovers_child_job_without_job_id(tmp_path: Path) -> None:
    runner = CliRunner()
    key_file = tmp_path / "keys" / "master.key"
    work_root = tmp_path / "work"
    job_dir = work_root / "job-child"
    provider = LocalKeyProvider(
        key_file_path=key_file,
        work_dir=work_root,
        state_db_path=work_root / "state.db",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    store = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job-child",
        key_provider=provider,
    )
    store.save(ENTRIES)

    result = runner.invoke(
        app,
        [
            "privacy",
            "rotate-key",
            "--key-file",
            str(key_file),
            "--work-dir",
            str(work_root),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["reencrypted_version"] == 2
    assert payload["mapping_reencrypted"] is True

    rotated = LocalKeyProvider(
        key_file_path=key_file,
        work_dir=work_root,
        state_db_path=work_root / "state.db",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    entries, _version = EncryptedMappingStore(
        job_dir / "privacy" / "mappings.enc",
        job_id="job-child",
        key_provider=rotated,
    ).load()
    assert entries == ENTRIES


def test_vendor_governance_unknown_region_is_never_verified() -> None:
    governance = VendorGovernanceMetadata(
        runtime_location="cloud",
        data_retention_policy="30 days",
        training_opt_out="no",
        data_residency_region="UNKNOWN",
        contract_reviewed_at_utc="2026-01-01T00:00:00Z",
    )
    assert governance.is_verified is False
    for region in ("  unknown  ", "UnKnOwN"):
        updated = governance.model_copy(update={"data_residency_region": region})
        assert updated.is_verified is False


def test_system_mount_allowlist_includes_etc() -> None:
    assert "/etc" in governance_module._SYSTEM_MOUNT_ALLOWLIST
    assert "/private/etc" in governance_module._SYSTEM_MOUNT_ALLOWLIST


def test_reject_unsafe_path_anchors_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_dir = tmp_path / "policy-dir"
    policy_dir.mkdir()
    policy = policy_dir / "policy.yaml"
    policy.write_text("schema_version: 1\n", encoding="utf-8")

    real_lstat = governance_module.os.lstat

    def fake_lstat(candidate: object) -> object:
        if Path(candidate) == tmp_path:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK,
                st_file_attributes=0,
                st_size=0,
            )
        return real_lstat(candidate)

    monkeypatch.setattr(governance_module.os, "lstat", fake_lstat)
    monkeypatch.chdir(tmp_path)
    assert (
        _reject_unsafe_path(
            Path("policy-dir") / "policy.yaml", OrgPolicySource.EXPLICIT
        )
        == "ancestor_dir_unsafe"
    )


def test_identity_trust_tier_error_code_is_never_org_locked() -> None:
    mismatch = OrgPolicyStatus(
        source=OrgPolicySource.EXPLICIT,
        locked=True,
        error_code="runtime_policy_mismatch",
    )
    assert (
        resolve_identity_trust_tier(mismatch)
        is IdentityTrustTier.LOCAL_SELF_ATTESTED
    )


def test_disclosure_budget_accumulates_mixed_rows_and_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "job")
    _insert_disclosure_row(
        store,
        task_id="json-ids",
        requests=1,
        blocks=2,
        chars=4,
        tokens=2,
        block_ids=["block-1", "block-2"],
        reserved=0,
    )
    _insert_disclosure_row(
        store,
        task_id="fallback-count",
        requests=1,
        blocks=3,
        chars=6,
        tokens=3,
        block_ids=None,
        reserved=0,
    )

    monkeypatch.chdir(tmp_path)
    relative_store = SimpleNamespace(state_db_path=Path("job") / "state.db")
    budget = _disclosure_budget_summary(relative_store, "job-a")
    assert budget["disclosed_blocks"] == 5
    assert budget["task_count"] == 2
    assert budget["disclosed_requests"] == 2

