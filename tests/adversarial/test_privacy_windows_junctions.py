"""Real NTFS directory-junction traversal tests (H-T11, non-admin coverage).

Directory junctions (``mklink /J``, ``IO_REPARSE_TAG_MOUNT_POINT``) can be
created without ``SeCreateSymbolicLinkPrivilege`` on Windows, so they exercise
the reparse-point boundary that symlink-only tests skip. Every test here runs
for real on Windows; there are no skips on ``win32``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from video_scribe import config as config_module
from video_scribe.privacy.governance import load_active_org_policy_with_status
from video_scribe.privacy.keystore import LocalKeyProvider
from video_scribe.privacy.models import PrivacyKeystoreError
from video_scribe.privacy.pseudonymizer import EncryptedMappingStore
from video_scribe.privacy.retention import (
    run_job_retention_cleanup,
    run_work_root_retention_cleanup,
    secure_delete_file,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows NTFS junction tests"
)

_POLICY_YAML = """privacy:
  mode: offline
  default_decision: BLOCK
  fail_closed: true
  enabled: true
"""


def _create_junction(link: Path, target: Path) -> None:
    """Create an NTFS directory junction at ``link`` pointing to ``target``."""
    link.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "mklink /J failed "
            f"(rc={completed.returncode}, out={completed.stdout!r}, "
            f"err={completed.stderr!r})"
        )
    assert link.is_dir()


def _remove_junction(link: Path) -> None:
    """Remove the junction itself without touching the target's contents."""
    if not (link.exists() or link.is_symlink()):
        return
    try:
        os.rmdir(link)
    except OSError:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(link)],
            capture_output=True,
            check=False,
        )


@pytest.fixture
def make_junction(tmp_path: Path) -> Iterator[object]:
    created: list[Path] = []

    def factory(link: Path, target: Path) -> Path:
        _create_junction(link, target)
        created.append(link)
        return link

    yield factory
    for link in reversed(created):
        _remove_junction(link)


@pytest.fixture(autouse=True)
def _isolate_org_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", raising=False)
    monkeypatch.setattr(
        config_module,
        "org_policy_readonly_path",
        lambda: Path("__absent_org_policy__"),
    )


# ---------------------------------------------------------------------------
# governance.py
# ---------------------------------------------------------------------------


def test_org_policy_direct_parent_junction_is_rejected(
    tmp_path: Path, make_junction: object
) -> None:
    real = tmp_path / "outside"
    real.mkdir()
    (real / "policy.yaml").write_text(_POLICY_YAML, encoding="utf-8")
    link = make_junction(tmp_path / "linked", real)  # type: ignore[operator]

    policy, status = load_active_org_policy_with_status(link / "policy.yaml")

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "parent_dir_unsafe"


def test_org_policy_nested_junction_ancestor_still_enforces_sha256_pin(
    tmp_path: Path, make_junction: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct parent & target junctions are rejected; higher OS mounts stay pinned by SHA-256."""
    real = tmp_path / "outside"
    (real / "sub").mkdir(parents=True)
    policy_file = real / "sub" / "policy.yaml"
    policy_file.write_text(_POLICY_YAML, encoding="utf-8")
    link = make_junction(tmp_path / "linked", real)  # type: ignore[operator]

    # Wrong SHA-256 pin MUST fail-closed even when traversed through an ancestor volume junction.
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "0" * 64)
    policy, status = load_active_org_policy_with_status(link / "sub" / "policy.yaml")

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "sha256_mismatch"


# ---------------------------------------------------------------------------
# retention.py
# ---------------------------------------------------------------------------


def test_retention_never_follows_a_junction_zone_directory(
    tmp_path: Path, make_junction: object
) -> None:
    job = tmp_path / "work" / "job1"
    job.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret.png").write_bytes(b"victim-secret")
    make_junction(job / "keyframes", victim)  # type: ignore[operator]

    report = run_job_retention_cleanup(job, zone="z0", force=True)

    assert report.z0.file_count == 0
    assert (victim / "secret.png").read_bytes() == b"victim-secret"


def test_secure_delete_refuses_a_junction_parent_and_spares_victim(
    tmp_path: Path, make_junction: object
) -> None:
    job = tmp_path / "work" / "job1"
    job.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.mkdir()
    secret = victim / "secret.png"
    secret.write_bytes(b"victim-secret")
    make_junction(job / "keyframes", victim)  # type: ignore[operator]

    with pytest.raises(ValueError, match="reparse point"):
        secure_delete_file(job / "keyframes" / "secret.png", root=job)

    assert secret.read_bytes() == b"victim-secret"


def test_work_root_cleanup_skips_a_junction_job_directory(
    tmp_path: Path, make_junction: object
) -> None:
    work_root = tmp_path / "work"
    work_root.mkdir()
    victim_job = tmp_path / "victim_job"
    (victim_job / "keyframes").mkdir(parents=True)
    (victim_job / "privacy").mkdir()
    (victim_job / "keyframes" / "secret.png").write_bytes(b"victim-secret")
    make_junction(work_root / "job1", victim_job)  # type: ignore[operator]

    report = run_work_root_retention_cleanup(work_root, zone="z0", force=True)

    assert report.jobs == ()
    assert "job1" in report.skipped
    assert (victim_job / "keyframes" / "secret.png").read_bytes() == b"victim-secret"


def test_direct_cleanup_of_a_junction_job_root_spares_victim(
    tmp_path: Path, make_junction: object
) -> None:
    victim_job = tmp_path / "victim_job"
    (victim_job / "keyframes").mkdir(parents=True)
    secret = victim_job / "keyframes" / "secret.png"
    secret.write_bytes(b"victim-secret")
    link = make_junction(tmp_path / "joblink", victim_job)  # type: ignore[operator]

    report = run_job_retention_cleanup(link, zone="z0", force=True)

    assert report.z0.file_count == 0
    assert any("reparse point" in err for err in report.z0.errors)
    assert secret.read_bytes() == b"victim-secret"


# ---------------------------------------------------------------------------
# keystore.py
# ---------------------------------------------------------------------------


def test_keystore_rejects_key_whose_junction_resolves_inside_work_dir(
    tmp_path: Path, make_junction: object
) -> None:
    work_dir = tmp_path / "work" / "job1"
    work_dir.mkdir(parents=True)
    link = make_junction(tmp_path / "link", work_dir)  # type: ignore[operator]

    with pytest.raises(PrivacyKeystoreError, match="must not be inside"):
        LocalKeyProvider(
            key_file_path=link / "master.key",
            work_dir=work_dir,
            prefer_keyring=False,
            allow_memory_fallback=False,
        )


def test_keystore_resolves_junction_parent_outside_work_dir(
    tmp_path: Path, make_junction: object
) -> None:
    work_dir = tmp_path / "work" / "job1"
    work_dir.mkdir(parents=True)
    external = tmp_path / "external_keys"
    external.mkdir()
    link = make_junction(work_dir / "keys", external)  # type: ignore[operator]

    provider = LocalKeyProvider(
        key_file_path=link / "master.key",
        work_dir=work_dir,
        prefer_keyring=False,
        allow_memory_fallback=False,
    )

    assert provider.source == "file"
    assert provider.is_persistent is True
    assert len(provider.key_bytes) == 32
    assert provider.key_file_path == (external / "master.key").resolve()
    assert (external / "master.key").is_file()


# ---------------------------------------------------------------------------
# pseudonymizer.py (in whitelist: hardened here)
# ---------------------------------------------------------------------------


def _key(tmp_path: Path) -> LocalKeyProvider:
    return LocalKeyProvider(
        key_file_path=tmp_path / "keys" / "master.key",
        prefer_keyring=False,
        allow_memory_fallback=False,
    )


def test_mapping_save_rejects_junction_parent_and_spares_victim(
    tmp_path: Path, make_junction: object
) -> None:
    job = tmp_path / "work" / "job1"
    job.mkdir(parents=True)
    victim = tmp_path / "outside" / "victim"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_bytes(b"victim-data")
    link = make_junction(job / "privacy", victim)  # type: ignore[operator]
    store = EncryptedMappingStore(
        link / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )

    with pytest.raises(PrivacyKeystoreError, match="reparse point"):
        store.save({"[NAME]": {"plaintext": "Alice", "tag": "NAME"}})

    assert not (victim / "mappings.enc").exists()
    assert not list(victim.glob(".*.tmp"))
    assert (victim / "keep.txt").read_bytes() == b"victim-data"


def test_mapping_load_rejects_junction_parent(
    tmp_path: Path, make_junction: object
) -> None:
    job = tmp_path / "work" / "job1"
    job.mkdir(parents=True)
    victim = tmp_path / "outside" / "victim"
    victim.mkdir(parents=True)
    (victim / "mappings.enc").write_text("{}", encoding="utf-8")
    link = make_junction(job / "privacy", victim)  # type: ignore[operator]
    store = EncryptedMappingStore(
        link / "mappings.enc", job_id="job1", key_provider=_key(tmp_path)
    )

    with pytest.raises(PrivacyKeystoreError, match="reparse point"):
        store.load()


def test_mapping_save_still_works_without_a_junction(tmp_path: Path) -> None:
    store = EncryptedMappingStore(
        tmp_path / "work" / "job1" / "privacy" / "mappings.enc",
        job_id="job1",
        key_provider=_key(tmp_path),
    )

    assert store.save({"[NAME]": {"plaintext": "Alice", "tag": "NAME"}}) == 1
    entries, version = store.load()
    assert version == 1
    assert entries["[NAME]"]["plaintext"] == "Alice"
