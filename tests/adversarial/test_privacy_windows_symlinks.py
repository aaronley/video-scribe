"""Windows H-T11 native symlink, F-11 ancestor, SHGetFolderPathW & msvcrt adversarial suite.

Covers all three H-T11 pillars on ``win32``:
1. Windows native file symlinks (``target_is_directory=False``) across governance,
   keystore, pseudonymizer, retention, gateway CA bundle, and CLI audit-export.
2. Windows native directory symlinks (``target_is_directory=True``) — including
   ``F-11`` higher-ancestor checks (governance) and direct-parent / containment
   checks across keystore, pseudonymizer, retention, ``resolve_job_dirs``, and
   ``resolve_allowlisted_static_path``.
3. Windows non-symlink security mechanisms that MUST run unconditionally on
   ``win32`` without symlink privilege: ``SHGetFolderPathW(CSIDL_COMMON_APPDATA)``
   anti-``PROGRAMDATA`` spoofing, ``stat.S_IREAD`` read-only org policy loading,
   and cross-process ``msvcrt.locking`` serialization (``F-07``).
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import certifi
import pytest
from typer.testing import CliRunner

from video_scribe import config as config_module
from video_scribe.cli import app
from video_scribe.config import PrivacyConfig, PrivacyProxyTrustConfig
from video_scribe.pipeline import PipelineError
from video_scribe.privacy.gateway import PrivacyGateway
from video_scribe.privacy.governance import (
    OrgPolicySource,
    load_active_org_policy_with_status,
)
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import PrivacyGatewayError, PrivacyKeystoreError
from video_scribe.privacy.pseudonymizer import EncryptedMappingStore
from video_scribe.privacy.retention import (
    run_job_retention_cleanup,
    run_work_root_retention_cleanup,
    secure_delete_file,
)
from video_scribe.schemas.privacy import (
    DestinationTrustClass,
    PrivacyJobState,
    PrivacyMode,
    SourceClassification,
)
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord
from video_scribe.state.store import JobStore
from video_scribe.web.http_security import resolve_allowlisted_static_path
from video_scribe.web.job_models import resolve_job_dirs

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows H-T11 native symlink & permission tests",
)

_REAL_ORG_POLICY_READONLY_PATH = config_module.org_policy_readonly_path

_POLICY_YAML = """privacy:
  mode: offline
  default_decision: BLOCK
  fail_closed: true
  enabled: true
"""


def _make_symlink(
    link: Path,
    target: Path,
    *,
    target_is_directory: bool = False,
) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        if os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1":
            pytest.fail(f"H-T11 requires Windows symlink privilege: {exc}")
        pytest.skip(f"Windows symlink privilege unavailable: {exc}")
    return link


@pytest.fixture(autouse=True)
def _isolate_org_policy(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", raising=False)
    monkeypatch.setattr(
        config_module,
        "org_policy_readonly_path",
        lambda: Path("__absent_org_policy__"),
    )
    yield


def _key(
    tmp_path: Path,
    *,
    name: str = "master.key",
    work_dir: Path | None = None,
) -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / "keys" / name,
        work_dir=work_dir,
        prefer_keyring=False,
        allow_memory_fallback=False,
    )


# ---------------------------------------------------------------------------
# Pillar 1 — Windows Native File Symlinks (target_is_directory=False)
# ---------------------------------------------------------------------------


def test_org_policy_file_symlink_explicit_and_env_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real_policy.yaml"
    real.write_text(_POLICY_YAML, encoding="utf-8")
    link = _make_symlink(tmp_path / "policy_link.yaml", real)

    policy, status = load_active_org_policy_with_status(link)
    assert policy is None
    assert status.source is OrgPolicySource.EXPLICIT
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "symlink_rejected"

    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(link))
    env_policy, env_status = load_active_org_policy_with_status()
    assert env_policy is None
    assert env_status.source is OrgPolicySource.ENV
    assert env_status.locked is True
    assert env_status.locked_failure is True
    assert env_status.error_code == "symlink_rejected"


def test_org_policy_dangling_system_symlink_locks_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_path = _make_symlink(
        tmp_path / "system" / "org_policy.yaml",
        tmp_path / "missing_target.yaml",
    )
    env_path = tmp_path / "env_policy.yaml"
    env_path.write_text(_POLICY_YAML, encoding="utf-8")
    monkeypatch.setattr(config_module, "org_policy_readonly_path", lambda: system_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(env_path))

    policy, status = load_active_org_policy_with_status()

    assert policy is None
    assert status.source is OrgPolicySource.SYSTEM_READONLY
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "symlink_rejected"


def test_keystore_rejects_symlinked_master_key_file(tmp_path: Path) -> None:
    victim = tmp_path / "victim.key"
    victim.write_bytes(b"victim-key-sentinel")
    link = _make_symlink(tmp_path / "keys" / "master.key", victim)

    with pytest.raises(PrivacyKeystoreError, match="symlink or reparse point"):
        LocalKeyProvider(
            key_file_path=link,
            work_dir=tmp_path / "work",
            prefer_keyring=False,
            allow_memory_fallback=False,
        )

    assert victim.read_bytes() == b"victim-key-sentinel"


def test_pseudonymizer_rejects_symlinked_mappings_enc_on_save_load_reencrypt(
    tmp_path: Path,
) -> None:
    old_key = _key(tmp_path, name="old.key")
    new_key = _key(tmp_path, name="new.key")

    real_store = EncryptedMappingStore(
        tmp_path / "real_work" / "job_real" / "privacy" / "mappings.enc",
        job_id="job1",
        key_provider=old_key,
    )
    assert real_store.save({"[PERSON_001]": {"plaintext": "Alice", "tag": "PERSON"}}) == 1
    real_bytes = real_store.path.read_bytes()

    link_path = _make_symlink(
        tmp_path / "work" / "job1" / "privacy" / "mappings.enc",
        real_store.path,
    )
    symlink_store = EncryptedMappingStore(
        link_path,
        job_id="job1",
        key_provider=old_key,
    )

    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        symlink_store.save({"[PERSON_002]": {"plaintext": "Bob", "tag": "PERSON"}})
    assert real_store.path.read_bytes() == real_bytes

    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        symlink_store.load()

    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        symlink_store.reencrypt_mapping_store(
            old_key_provider=old_key,
            new_key_provider=new_key,
        )
    assert real_store.path.read_bytes() == real_bytes


def test_pseudonymizer_rejects_symlinked_lock_file_on_save_and_reencrypt(
    tmp_path: Path,
) -> None:
    old_key = _key(tmp_path, name="old.key")
    new_key = _key(tmp_path, name="new.key")
    store = EncryptedMappingStore(
        tmp_path / "work" / "job1" / "privacy" / "mappings.enc",
        job_id="job1",
        key_provider=old_key,
    )
    victim = tmp_path / "victim_lock.bin"
    victim.write_bytes(b"victim-lock-bytes")
    lock_path = store.path.parent / f".{store.path.name}.lock"
    _make_symlink(lock_path, victim)

    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        store.save({"[PERSON_001]": {"plaintext": "Alice", "tag": "PERSON"}})
    assert victim.read_bytes() == b"victim-lock-bytes"

    # Replace symlinked lock temporarily to create a legitimate v1 envelope, then
    # restore the symlinked lock before re-encryption.
    lock_path.unlink()
    assert store.save({"[PERSON_001]": {"plaintext": "Alice", "tag": "PERSON"}}) == 1
    original_envelope = store.path.read_bytes()
    lock_path.unlink()
    _make_symlink(lock_path, victim)

    with pytest.raises(PrivacyKeystoreError, match="symlink"):
        store.reencrypt_mapping_store(
            old_key_provider=old_key,
            new_key_provider=new_key,
        )
    assert victim.read_bytes() == b"victim-lock-bytes"
    assert store.path.read_bytes() == original_envelope


def test_retention_secure_delete_file_unlinks_symlink_only(tmp_path: Path) -> None:
    job = tmp_path / "job"
    (job / "keyframes").mkdir(parents=True)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"victim-secret-bytes")
    link = _make_symlink(job / "keyframes" / "frame.png", victim)

    assert secure_delete_file(link, root=job) == 0
    assert not link.exists()
    assert not link.is_symlink()
    assert victim.read_bytes() == b"victim-secret-bytes"


def test_gateway_symlinked_ca_bundle_blocks_egress(tmp_path: Path) -> None:
    real_ca = tmp_path / "real_ca.pem"
    real_ca.write_bytes(Path(certifi.where()).read_bytes())
    ca_link = _make_symlink(tmp_path / "ca-bundle.pem", real_ca)

    gateway = PrivacyGateway(
        store=JobStore(tmp_path / "job"),
        config=PrivacyConfig(
            proxy=PrivacyProxyTrustConfig(
                mode="corporate_explicit",
                proxy_url="https://proxy.example.com:8443",
                allowed_proxy_hosts=["proxy.example.com"],
                ca_bundle_path=str(ca_link),
            )
        ),
        dns_resolver=lambda host, port: ["8.8.8.8"],  # type: ignore[arg-type]
    )

    with pytest.raises(PrivacyGatewayError):
        gateway._resolve_proxy_spec(
            SimpleNamespace(trust_class=DestinationTrustClass.APPROVED_CLOUD)  # type: ignore[arg-type]
        )


def test_cli_privacy_audit_export_rejects_symlink_and_preserves_victim(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    job_id = "job_ht11_cli"
    job_dir = work_root / job_id
    store = JobStore(job_dir)
    frame_path = job_dir / "keyframes" / "kf_000001.png"
    frame_path.parent.mkdir(parents=True, exist_ok=True)
    frame_path.write_bytes(b"png")
    store.upsert_keyframe(
        KeyframeRecord(
            frame_id="kf_000001",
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
        policy_fingerprint="fp-ht11",
    )

    victim = tmp_path / "victim.json"
    victim.write_bytes(b'{"keep":"victim"}')
    link = _make_symlink(tmp_path / "export.json", victim)

    result = CliRunner().invoke(
        app,
        [
            "privacy",
            "audit-export",
            "--job-id",
            job_id,
            "--work-root",
            str(work_root),
            "--output",
            str(link),
        ],
    )

    assert result.exit_code == 2
    combined_output = (result.output or "").lower()
    assert "symlink" in combined_output or "reparse" in combined_output
    assert victim.read_bytes() == b'{"keep":"victim"}'


# ---------------------------------------------------------------------------
# Pillar 2 — Windows Native Directory Symlinks & F-11 Ancestor Symlinks
# ---------------------------------------------------------------------------


def test_org_policy_direct_parent_dir_symlink_rejected(tmp_path: Path) -> None:
    real = tmp_path / "outside"
    real.mkdir()
    (real / "policy.yaml").write_text(_POLICY_YAML, encoding="utf-8")
    link = _make_symlink(tmp_path / "linked", real, target_is_directory=True)

    policy, status = load_active_org_policy_with_status(link / "policy.yaml")

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "parent_dir_unsafe"


def test_org_policy_f11_ancestor_dir_symlink_requires_matching_sha256_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "outside"
    (real / "sub").mkdir(parents=True)
    policy_file = real / "sub" / "policy.yaml"
    policy_file.write_text(_POLICY_YAML, encoding="utf-8")
    expected_sha = hashlib.sha256(policy_file.read_bytes()).hexdigest()
    link = _make_symlink(tmp_path / "linked", real, target_is_directory=True)
    candidate = link / "sub" / "policy.yaml"

    policy, status = load_active_org_policy_with_status(candidate)
    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "ancestor_dir_unsafe"

    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "0" * 64)
    bad_policy, bad_status = load_active_org_policy_with_status(candidate)
    assert bad_policy is None
    assert bad_status.locked is True
    assert bad_status.locked_failure is True
    assert bad_status.error_code == "sha256_mismatch"

    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", expected_sha)
    ok_policy, ok_status = load_active_org_policy_with_status(candidate)
    assert ok_policy is not None
    assert ok_policy.mode is PrivacyMode.OFFLINE
    assert ok_status.locked is True
    assert ok_status.locked_failure is False
    assert ok_status.integrity_pinned is True
    assert ok_status.sha256 == expected_sha


def test_keystore_rejects_dir_symlink_parent_inside_and_outside_work_dir(
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "work" / "job1"
    work_dir.mkdir(parents=True)
    inside_link = _make_symlink(
        tmp_path / "link_in",
        work_dir,
        target_is_directory=True,
    )

    with pytest.raises(PrivacyKeystoreError, match="symlink or reparse point"):
        LocalKeyProvider(
            key_file_path=inside_link / "master.key",
            work_dir=work_dir,
            prefer_keyring=False,
            allow_memory_fallback=False,
        )
    assert not (work_dir / "master.key").exists()

    external = tmp_path / "external_keys"
    external.mkdir()
    outside_link = _make_symlink(
        work_dir / "keys",
        external,
        target_is_directory=True,
    )

    with pytest.raises(PrivacyKeystoreError, match="symlink or reparse point"):
        LocalKeyProvider(
            key_file_path=outside_link / "master.key",
            work_dir=work_dir,
            prefer_keyring=False,
            allow_memory_fallback=False,
        )
    assert not (external / "master.key").exists()


def test_pseudonymizer_rejects_dir_symlink_parent_on_save_load_reencrypt(
    tmp_path: Path,
) -> None:
    old_key = _key(tmp_path, name="old.key")
    new_key = _key(tmp_path, name="new.key")
    victim = tmp_path / "outside" / "victim"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_bytes(b"victim-data")

    real_store = EncryptedMappingStore(
        victim / "mappings.enc",
        job_id="job1",
        key_provider=old_key,
    )
    assert real_store.save({"[PERSON_001]": {"plaintext": "Alice", "tag": "PERSON"}}) == 1
    real_bytes = real_store.path.read_bytes()

    job_dir = tmp_path / "work" / "job1"
    job_dir.mkdir(parents=True)
    link = _make_symlink(job_dir / "privacy", victim, target_is_directory=True)
    symlink_store = EncryptedMappingStore(
        link / "mappings.enc",
        job_id="job1",
        key_provider=old_key,
    )

    with pytest.raises(PrivacyKeystoreError, match="reparse point"):
        symlink_store.save({"[PERSON_002]": {"plaintext": "Bob", "tag": "PERSON"}})

    with pytest.raises(PrivacyKeystoreError, match="reparse point"):
        symlink_store.load()

    with pytest.raises(PrivacyKeystoreError, match="reparse point"):
        symlink_store.reencrypt_mapping_store(
            old_key_provider=old_key,
            new_key_provider=new_key,
        )

    assert not list(victim.glob(".*.tmp"))
    assert real_store.path.read_bytes() == real_bytes
    assert (victim / "keep.txt").read_bytes() == b"victim-data"


def test_retention_refuses_dir_symlinks_for_zone_job_and_secure_delete(
    tmp_path: Path,
) -> None:
    job = tmp_path / "work" / "job_zone"
    (job / "privacy").mkdir(parents=True)
    victim_z0 = tmp_path / "victim_z0"
    victim_z0.mkdir()
    (victim_z0 / "secret.png").write_bytes(b"victim-z0")
    victim_z1 = tmp_path / "victim_z1"
    victim_z1.mkdir()
    (victim_z1 / "cand.png").write_bytes(b"victim-z1")

    kf_link = _make_symlink(job / "keyframes", victim_z0, target_is_directory=True)
    _make_symlink(job / "privacy" / "candidates", victim_z1, target_is_directory=True)

    report = run_job_retention_cleanup(job, zone="all", force=True)
    assert report.z0.file_count == 0
    assert report.z1.file_count == 0
    assert (victim_z0 / "secret.png").read_bytes() == b"victim-z0"
    assert (victim_z1 / "cand.png").read_bytes() == b"victim-z1"

    with pytest.raises(ValueError, match="symlink or reparse point"):
        secure_delete_file(kf_link / "secret.png", root=job)
    assert (victim_z0 / "secret.png").read_bytes() == b"victim-z0"

    work_root = tmp_path / "work_root"
    work_root.mkdir()
    victim_job = tmp_path / "victim_job"
    (victim_job / "keyframes").mkdir(parents=True)
    (victim_job / "privacy").mkdir()
    (victim_job / "keyframes" / "keep.png").write_bytes(b"victim-job-file")
    _make_symlink(work_root / "job_sym", victim_job, target_is_directory=True)

    root_report = run_work_root_retention_cleanup(work_root, zone="z0", force=True)
    assert root_report.jobs == ()
    assert "job_sym" in root_report.skipped
    assert (victim_job / "keyframes" / "keep.png").read_bytes() == b"victim-job-file"


def test_web_resolve_job_dirs_rejects_symlinked_job_directory(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "out"
    work_root.mkdir()
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _make_symlink(work_root / "job_link", outside, target_is_directory=True)

    with pytest.raises(PipelineError, match="escapes work_root"):
        resolve_job_dirs(work_root, output_root, "job_link")


def test_web_resolve_allowlisted_static_path_rejects_symlink_escapes(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "static"
    (base_dir / "assets").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    _make_symlink(base_dir / "assets" / "leak.txt", secret)
    file_status, file_path = resolve_allowlisted_static_path(base_dir, "/assets/leak.txt")
    assert file_status is HTTPStatus.FORBIDDEN
    assert file_path is None

    _make_symlink(base_dir / "report_thumbs", outside, target_is_directory=True)
    dir_status, dir_path = resolve_allowlisted_static_path(
        base_dir,
        "/report_thumbs/secret.txt",
    )
    assert dir_status is HTTPStatus.FORBIDDEN
    assert dir_path is None


# ---------------------------------------------------------------------------
# Pillar 3 — Windows Non-Symlink Security Mechanisms (0 skips on win32)
# ---------------------------------------------------------------------------


def test_shgetfolderpathw_ignores_spoofed_programdata_and_systemdrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = ctypes.create_unicode_buffer(260)
    rc = ctypes.windll.shell32.SHGetFolderPathW(0, 0x0023, 0, 0, buffer)
    assert rc == 0
    assert buffer.value

    spoofed = tmp_path / "spoofed_programdata"
    monkeypatch.setenv("PROGRAMDATA", str(spoofed))
    monkeypatch.setenv("SystemDrive", "Z:")

    resolved = _REAL_ORG_POLICY_READONLY_PATH()

    assert not resolved.is_relative_to(spoofed)
    assert "spoofed_programdata" not in str(resolved)
    assert resolved == Path(buffer.value) / "VideoScribe" / "org_policy.yaml"


def test_readonly_attribute_org_policy_loads_and_verifies_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_file = tmp_path / "org_policy.yaml"
    policy_file.write_text(_POLICY_YAML, encoding="utf-8")
    expected_sha = hashlib.sha256(policy_file.read_bytes()).hexdigest()

    os.chmod(policy_file, stat.S_IREAD)
    try:
        attrs = os.stat(policy_file).st_file_attributes
        assert bool(attrs & stat.FILE_ATTRIBUTE_READONLY)

        monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", expected_sha)
        policy, status = load_active_org_policy_with_status(policy_file)
        assert policy is not None
        assert policy.mode is PrivacyMode.OFFLINE
        assert status.locked is True
        assert status.locked_failure is False
        assert status.integrity_pinned is True
        assert status.sha256 == expected_sha

        monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "0" * 64)
        bad_policy, bad_status = load_active_org_policy_with_status(policy_file)
        assert bad_policy is None
        assert bad_status.locked is True
        assert bad_status.locked_failure is True
        assert bad_status.error_code == "sha256_mismatch"
    finally:
        os.chmod(policy_file, stat.S_IREAD | stat.S_IWRITE)


def test_msvcrt_lock_contention_serializes_save_without_error(
    tmp_path: Path,
) -> None:
    key = _key(tmp_path)
    store = EncryptedMappingStore(
        tmp_path / "work" / "job_lock" / "privacy" / "mappings.enc",
        job_id="job_lock",
        key_provider=key,
    )
    lock_path = store.path.parent / f".{store.path.name}.lock"
    child_script = (
        "import msvcrt, os, sys, time; "
        "from pathlib import Path; "
        "lp = Path(sys.argv[1]); "
        "lp.parent.mkdir(parents=True, exist_ok=True); "
        "fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o600); "
        "os.write(fd, b'\\0') if os.fstat(fd).st_size == 0 else None; "
        "os.lseek(fd, 0, os.SEEK_SET); "
        "msvcrt.locking(fd, msvcrt.LK_NBLCK, 1); "
        "print('LOCKED', flush=True); "
        "time.sleep(0.25); "
        "os.lseek(fd, 0, os.SEEK_SET); "
        "msvcrt.locking(fd, msvcrt.LK_UNLCK, 1); "
        "os.close(fd)"
    )
    env = {**os.environ, "VIDEO_SCRIBE_NO_STUDIO_FALLBACK": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", f"child stderr={proc.stderr.read() if proc.stderr else ''}"

        version = store.save({"[PERSON_001]": {"plaintext": "Alice", "tag": "PERSON"}})
        stdout_rest, stderr_text = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"child failed: {stdout_rest} {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert version == 1
    entries, loaded_version = store.load()
    assert loaded_version == 1
    assert entries["[PERSON_001]"]["plaintext"] == "Alice"


def test_msvcrt_cross_process_concurrent_saves_monotonic_versions(
    tmp_path: Path,
) -> None:
    key_path = tmp_path / "keys" / "master.key"
    mapping_path = tmp_path / "work" / "job_race" / "privacy" / "mappings.enc"
    key = LocalKeyProvider(
        key_file_path=key_path,
        prefer_keyring=False,
        allow_memory_fallback=False,
    )
    store = EncryptedMappingStore(
        mapping_path,
        job_id="job_race",
        key_provider=key,
    )
    assert store.save({"[PERSON_000]": {"plaintext": "Seed", "tag": "PERSON"}}) == 1

    child_script = (
        "import json, sys; "
        "from pathlib import Path; "
        "from video_scribe.privacy.keystore import LocalKeyProvider; "
        "from video_scribe.privacy.pseudonymizer import EncryptedMappingStore; "
        "kp = LocalKeyProvider(key_file_path=Path(sys.argv[1]), "
        "prefer_keyring=False, allow_memory_fallback=False); "
        "st = EncryptedMappingStore(Path(sys.argv[2]), job_id='job_race', key_provider=kp); "
        "versions = [st.save({f'[PERSON_{i:03d}]': {'plaintext': f'Child{i}', 'tag': 'PERSON'}}) "
        "for i in range(1, 4)]; "
        "print(json.dumps(versions), flush=True)"
    )
    env = {**os.environ, "VIDEO_SCRIBE_NO_STUDIO_FALLBACK": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script, str(key_path), str(mapping_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        parent_versions = [
            store.save({f"[PERSON_{i:03d}]": {"plaintext": f"Parent{i}", "tag": "PERSON"}})
            for i in range(10, 13)
        ]
        stdout_text, stderr_text = proc.communicate(timeout=10)
        assert proc.returncode == 0, f"child failed: {stdout_text} {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    child_versions = json.loads(stdout_text.strip())
    all_versions = parent_versions + child_versions
    assert sorted(all_versions) == [2, 3, 4, 5, 6, 7]
    _entries, final_version = store.load()
    assert final_version == 7
