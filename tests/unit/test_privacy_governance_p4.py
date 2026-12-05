"""P4 governance tests: org policy discovery, integrity pinning and runtime re-verification."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from video_scribe import config as config_module
from video_scribe.config import PrivacyConfig, load_config, tighten_with_org_policy
from video_scribe.privacy.governance import (
    MAX_ORG_POLICY_BYTES,
    OrgPolicySource,
    OrgPolicyStatus,
    load_active_org_policy_with_status,
    verify_runtime_org_policy,
)
from video_scribe.schemas.privacy import PrivacyMode

ORG_POLICY = """privacy:
  mode: offline
  default_decision: BLOCK
  fail_closed: true
  enabled: true
"""


@pytest.fixture(autouse=True)
def _clean_org_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_PATH", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", raising=False)
    monkeypatch.setattr(
        config_module, "org_policy_readonly_path", lambda: Path("__absent_org_policy__")
    )


def _write_policy(tmp_path: Path, text: str = ORG_POLICY, name: str = "org_policy.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expected_fingerprint(policy: PrivacyConfig) -> str:
    payload = json.dumps(
        policy.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def test_no_policy_source_is_unlocked() -> None:
    policy, status = load_active_org_policy_with_status()

    assert policy is None
    assert status.source is OrgPolicySource.NONE
    assert status.locked is False
    assert status.locked_failure is False
    assert status.sha256 is None
    assert status.error_code is None


def test_explicit_policy_loads_with_fingerprint(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)

    policy, status = load_active_org_policy_with_status(path)

    assert policy is not None
    assert policy.mode.value == "offline"
    assert status.source is OrgPolicySource.EXPLICIT
    assert status.locked is True
    assert status.locked_failure is False
    assert status.sha256 == _sha256(path)
    assert status.policy_fingerprint == _expected_fingerprint(policy)


def test_explicit_policy_can_use_bare_policy_document(tmp_path: Path) -> None:
    path = _write_policy(tmp_path, "mode: strict\nenabled: true\n")

    policy, status = load_active_org_policy_with_status(path)

    assert policy is not None
    assert policy.mode is PrivacyMode.STRICT
    assert status.locked is True


def test_system_readonly_path_wins_over_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_path = _write_policy(tmp_path, name="system_org_policy.yaml")
    env_path = _write_policy(tmp_path, "privacy:\n  mode: strict\n", name="env.yaml")
    monkeypatch.setattr(config_module, "org_policy_readonly_path", lambda: system_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(env_path))

    policy, status = load_active_org_policy_with_status()

    assert policy is not None
    assert policy.mode is PrivacyMode.OFFLINE
    assert status.source is OrgPolicySource.SYSTEM_READONLY


def test_dangling_system_symlink_locks_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_path = tmp_path / "org_policy.yaml"
    try:
        system_path.symlink_to(tmp_path / "missing_target.yaml")
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation is not permitted on this platform")
    env_path = _write_policy(tmp_path, "privacy:\n  mode: strict\n", name="env.yaml")
    monkeypatch.setattr(config_module, "org_policy_readonly_path", lambda: system_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(env_path))

    policy, status = load_active_org_policy_with_status()

    assert policy is None
    assert status.source is OrgPolicySource.SYSTEM_READONLY
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code in {"symlink_rejected", "unreadable_or_corrupt"}


def test_env_policy_used_when_system_path_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_policy(tmp_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(path))

    policy, status = load_active_org_policy_with_status()

    assert policy is not None
    assert status.source is OrgPolicySource.ENV
    assert status.locked is True


def test_explicit_path_beats_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = _write_policy(tmp_path, name="explicit.yaml")
    env_path = _write_policy(tmp_path, "privacy:\n  mode: strict\n", name="env.yaml")
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_PATH", str(env_path))

    _, status = load_active_org_policy_with_status(explicit)

    assert status.source is OrgPolicySource.EXPLICIT


def test_missing_explicit_policy_fails_closed(tmp_path: Path) -> None:
    _, status = load_active_org_policy_with_status(tmp_path / "absent.yaml")

    assert status.locked is True
    assert status.locked_failure is True
    assert status.source is OrgPolicySource.EXPLICIT
    assert status.error_code == "symlink_rejected"


def test_sha256_pin_accepts_matching_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_policy(tmp_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", _sha256(path))

    policy, status = load_active_org_policy_with_status(path)

    assert policy is not None
    assert status.integrity_pinned is True
    assert status.locked_failure is False


def test_sha256_pin_mismatch_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_policy(tmp_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "0" * 64)

    policy, status = load_active_org_policy_with_status(path)

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "sha256_mismatch"
    assert status.sha256 == _sha256(path)


def test_invalid_sha256_pin_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write_policy(tmp_path)
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "not-a-digest")

    _, status = load_active_org_policy_with_status(path)

    assert status.locked_failure is True
    assert status.error_code == "invalid_sha256_pin"


def test_pin_without_policy_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_ORG_POLICY_SHA256", "a" * 64)

    policy, status = load_active_org_policy_with_status()

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "missing_pinned_policy"
    assert status.integrity_pinned is True


def test_oversized_policy_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "org_policy.yaml"
    path.write_text("#" * (MAX_ORG_POLICY_BYTES + 32), encoding="utf-8")

    _, status = load_active_org_policy_with_status(path)

    assert status.locked_failure is True
    assert status.error_code == "policy_too_large"


def test_corrupt_yaml_blocks(tmp_path: Path) -> None:
    path = _write_policy(tmp_path, "privacy: [unclosed\n")

    policy, status = load_active_org_policy_with_status(path)

    assert policy is None
    assert status.locked is True
    assert status.locked_failure is True
    assert status.error_code == "unreadable_or_corrupt"


def test_invalid_policy_shape_blocks(tmp_path: Path) -> None:
    path = _write_policy(tmp_path, yaml.safe_dump({"privacy": {"mode": "unknown-mode"}}))

    _, status = load_active_org_policy_with_status(path)

    assert status.locked_failure is True
    assert status.error_code == "unreadable_or_corrupt"


def test_target_symlink_is_rejected(tmp_path: Path) -> None:
    real = _write_policy(tmp_path, name="real.yaml")
    link = tmp_path / "link.yaml"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError) as exc:
        if (
            sys.platform == "win32"
            and os.environ.get("VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS") == "1"
        ):
            pytest.fail(
                "H-T11 requires Windows symlink privilege when "
                f"VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1: {exc}"
            )
        pytest.skip("symlink creation is not permitted on this platform")

    _, status = load_active_org_policy_with_status(link)

    assert status.locked_failure is True
    assert status.error_code == "symlink_rejected"


def test_status_never_exposes_local_path(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)

    _, status = load_active_org_policy_with_status(path)

    rendered = status.model_dump_json()
    assert str(tmp_path) not in rendered
    assert path.name not in rendered


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission semantics")
def test_world_writable_policy_is_rejected_for_system_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_policy(tmp_path)
    path.chmod(0o666)
    monkeypatch.setattr(config_module, "org_policy_readonly_path", lambda: path)

    _, status = load_active_org_policy_with_status()

    assert status.locked_failure is True
    assert status.error_code in {"world_writable_rejected", "parent_dir_unsafe"}


def test_verify_runtime_policy_detects_downgrade(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)
    locked, _ = load_active_org_policy_with_status(path)
    assert locked is not None
    permissive = PrivacyConfig()

    status = verify_runtime_org_policy(permissive, org_policy_path=path)

    assert status.locked is True
    assert status.error_code == "runtime_policy_mismatch"


def test_verify_runtime_policy_accepts_tightened_config(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)
    locked, _ = load_active_org_policy_with_status(path)
    assert locked is not None
    tightened = tighten_with_org_policy(PrivacyConfig(), locked)

    status = verify_runtime_org_policy(tightened, org_policy_path=path)

    assert status.locked_failure is False
    assert status.error_code is None


def test_verify_runtime_policy_propagates_locked_failure(tmp_path: Path) -> None:
    status = verify_runtime_org_policy(PrivacyConfig(), org_policy_path=tmp_path / "absent.yaml")

    assert status.locked is True
    assert status.locked_failure is True


def test_load_config_uses_governance_and_preserves_privacy_instance(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)

    loaded = load_config(privacy_overrides={"mode": "strict"}, org_policy_path=path)

    assert isinstance(loaded.privacy, PrivacyConfig)
    assert loaded.privacy.mode is PrivacyMode.OFFLINE
    assert "proxy" in loaded.privacy.model_fields_set
    assert loaded.privacy.proxy.mode == "direct_only"


def test_load_config_fails_closed_on_corrupt_org_policy(tmp_path: Path) -> None:
    path = tmp_path / "org_policy.yaml"
    path.write_text("privacy: [unclosed\n", encoding="utf-8")

    loaded = load_config(org_policy_path=path)

    assert loaded.privacy.mode is PrivacyMode.OFFLINE
    assert loaded.privacy.org_policy_locked_failure is True


def test_org_policy_status_model_is_frozen() -> None:
    status = OrgPolicyStatus()

    with pytest.raises(ValidationError):
        status.locked = True  # type: ignore[misc]
