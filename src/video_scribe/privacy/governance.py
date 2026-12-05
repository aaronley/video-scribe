"""Organization policy governance: one hardened, pinned trust anchor for all entry points.

The organization policy is the highest-precedence privacy layer. Every entry
point (config loading, policy engine, gateway, MCP server) must resolve it here
so that a single hardened code path governs precedence, integrity checks and
fail-closed behaviour.

Security properties:
- The system read-only path is detected with ``os.path.lexists`` so a dangling
  symlink or an unreadable entry still locks the runtime instead of silently
  falling back to a weaker source.
- Every candidate path rejects symlinks and NTFS reparse points; the direct
  parent of the system path is additionally rejected when it is a symlink, a
  reparse point or (POSIX) world-writable.
- The file is opened exactly once with ``O_NOFOLLOW`` and validated with
  ``fstat``: regular file, bounded size (1 MiB), and a single read whose raw
  bytes feed both the SHA-256 pin and the YAML parser.
- Error codes are category codes only. Real filesystem paths are never exposed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from video_scribe import config as config_module
from video_scribe.config import (
    ORG_POLICY_ENV_VAR,
    PrivacyConfig,
    tighten_with_org_policy,
)
from video_scribe.schemas.privacy import IdentityTrustTier

__all__ = [
    "IDENTITY_TRUST_NOTE",
    "MAX_ORG_POLICY_BYTES",
    "OrgPolicySource",
    "OrgPolicyStatus",
    "load_active_org_policy_with_status",
    "resolve_identity_trust_tier",
    "verify_runtime_org_policy",
]

MAX_ORG_POLICY_BYTES = 1024 * 1024
ORG_POLICY_SHA256_ENV_VAR = "VIDEO_SCRIBE_ORG_POLICY_SHA256"
IDENTITY_TRUST_NOTE = (
    "Local self-attested roles (owner/user_confirmed) are workflow confirmations only "
    "and do not constitute enterprise IdP authentication unless backed by a read-only, "
    "SHA-256-pinned organization policy."
)
_REPARSE_POINT_ATTRIBUTE = 0x0400
_SYSTEM_MOUNT_ALLOWLIST = frozenset(
    {
        "/",
        "/var",
        "/tmp",
        "/etc",
        "/private",
        "/private/var",
        "/private/tmp",
        "/private/etc",
    }
)


class OrgPolicySource(StrEnum):
    NONE = "none"
    SYSTEM_READONLY = "system_readonly"
    ENV = "env"
    EXPLICIT = "explicit"


class OrgPolicyStatus(BaseModel):
    """Path-free description of the active organization policy and its integrity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: OrgPolicySource = OrgPolicySource.NONE
    locked: bool = False
    locked_failure: bool = False
    sha256: str | None = None
    policy_fingerprint: str | None = None
    integrity_pinned: bool = False
    error_code: str | None = None


def resolve_identity_trust_tier(
    status: OrgPolicyStatus | None = None,
) -> IdentityTrustTier:
    """Derive whether identity claims are org-locked or merely self-attested."""
    if (
        status is not None
        and status.locked
        and not status.locked_failure
        and not status.error_code
        and status.source
        in (
            OrgPolicySource.SYSTEM_READONLY,
            OrgPolicySource.ENV,
            OrgPolicySource.EXPLICIT,
        )
    ):
        return IdentityTrustTier.ORG_POLICY_LOCKED
    return IdentityTrustTier.LOCAL_SELF_ATTESTED


def _policy_fingerprint(policy: PrivacyConfig) -> str:
    payload = policy.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _failure(
    source: OrgPolicySource,
    error_code: str,
    *,
    sha256: str | None = None,
    integrity_pinned: bool = False,
) -> OrgPolicyStatus:
    return OrgPolicyStatus(
        source=source,
        locked=True,
        locked_failure=True,
        sha256=sha256,
        integrity_pinned=integrity_pinned,
        error_code=error_code,
    )


def _has_reparse_point(st: os.stat_result) -> bool:
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_POINT_ATTRIBUTE)


def _reject_unsafe_path(path: Path, source: OrgPolicySource) -> str | None:
    """Return an error code when *path*, its parent, or an ancestor is unsafe.

    Direct target and parent hazards are always fatal (``symlink_rejected`` /
    ``parent_dir_unsafe``). Higher ancestors are reported as
    ``ancestor_dir_unsafe`` so a SHA-256 pin can still authenticate the exact
    bytes when an otherwise unsafe ancestor is present outside the operator's
    control (F-11).
    """
    # Anchor relative candidates against the real CWD so ancestor traversal does
    # not stop early at ``Path('.')``.
    path = Path(os.path.abspath(str(path)))
    try:
        parent = os.lstat(path.parent)
    except OSError:
        return "parent_dir_unsafe"
    if stat.S_ISLNK(parent.st_mode) or _has_reparse_point(parent):
        return "parent_dir_unsafe"
    if source is OrgPolicySource.SYSTEM_READONLY:
        if os.name != "nt" and (parent.st_mode & 0o002):
            return "parent_dir_unsafe"
    try:
        target = os.lstat(path)
    except OSError:
        return "symlink_rejected"
    if stat.S_ISLNK(target.st_mode) or _has_reparse_point(target):
        return "symlink_rejected"

    ancestor = path.parent.parent
    while ancestor != ancestor.parent:
        if os.name == "posix" and str(ancestor) in _SYSTEM_MOUNT_ALLOWLIST:
            break
        try:
            st = os.lstat(ancestor)
        except OSError:
            return "ancestor_dir_unsafe"
        if stat.S_ISLNK(st.st_mode) or _has_reparse_point(st):
            return "ancestor_dir_unsafe"
        if source is OrgPolicySource.SYSTEM_READONLY and os.name != "nt":
            if st.st_mode & 0o002:
                return "ancestor_dir_unsafe"
        ancestor = ancestor.parent
    return None


def _parse_pin() -> tuple[str | None, str | None]:
    raw = os.environ.get(ORG_POLICY_SHA256_ENV_VAR, "").strip().lower()
    if not raw:
        return None, None
    if len(raw) != 64 or any(char not in "0123456789abcdef" for char in raw):
        return None, "invalid_sha256_pin"
    return raw, None


def _load_policy_bytes(path: Path, source: OrgPolicySource) -> tuple[bytes, os.stat_result]:
    """Open once with ``O_NOFOLLOW`` and read at most ``MAX + 1`` bytes."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | nofollow)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _OrgPolicyError("non_regular_file")
        if source is OrgPolicySource.SYSTEM_READONLY and os.name != "nt":
            if st.st_mode & 0o002:
                raise _OrgPolicyError("world_writable_rejected")
        if st.st_size > MAX_ORG_POLICY_BYTES:
            raise _OrgPolicyError("policy_too_large")
        raw = os.read(fd, MAX_ORG_POLICY_BYTES + 1)
        if len(raw) > MAX_ORG_POLICY_BYTES:
            raise _OrgPolicyError("policy_too_large")
        # A short read on a regular file leaves bytes unread; top up so the pin
        # and the parser always see exactly one consistent snapshot.
        while len(raw) < st.st_size:
            chunk = os.read(fd, st.st_size - len(raw))
            if not chunk:
                break
            raw += chunk
        return raw, st
    finally:
        os.close(fd)


class _OrgPolicyError(Exception):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


def _parse_policy(raw: bytes) -> PrivacyConfig:
    loaded = yaml.safe_load(raw.decode("utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError("org policy must be a mapping")
    payload: Any = loaded.get("privacy", loaded)
    if not isinstance(payload, dict):
        raise ValueError("org policy 'privacy' key must be a mapping")
    return PrivacyConfig.model_validate(payload)


def _resolve_candidate(
    org_policy_path: Path | None,
) -> tuple[Path | None, OrgPolicySource]:
    if org_policy_path is not None:
        return Path(org_policy_path), OrgPolicySource.EXPLICIT
    system_path = Path(config_module.org_policy_readonly_path())
    if os.path.lexists(system_path):
        return system_path, OrgPolicySource.SYSTEM_READONLY
    env_value = os.environ.get(ORG_POLICY_ENV_VAR, "").strip()
    if env_value:
        return Path(env_value).expanduser(), OrgPolicySource.ENV
    return None, OrgPolicySource.NONE


def load_active_org_policy_with_status(
    org_policy_path: Path | None = None,
) -> tuple[PrivacyConfig | None, OrgPolicyStatus]:
    """Load the active organization policy and a path-free integrity status."""
    path, source = _resolve_candidate(org_policy_path)
    pin, pin_error = _parse_pin()
    if path is None:
        if pin_error is not None:
            return None, _failure(OrgPolicySource.NONE, pin_error)
        if pin is not None:
            return None, _failure(
                OrgPolicySource.NONE, "missing_pinned_policy", integrity_pinned=True
            )
        return None, OrgPolicyStatus()

    unsafe = _reject_unsafe_path(path, source)
    if unsafe == "ancestor_dir_unsafe" and pin is None:
        return None, _failure(source, unsafe)
    if unsafe is not None and unsafe != "ancestor_dir_unsafe":
        return None, _failure(source, unsafe)
    # An ancestor hazard combined with an explicit pin falls through: the pin
    # authenticates the exact bytes, so a mismatch below becomes sha256_mismatch.
    try:
        raw, _st = _load_policy_bytes(path, source)
    except _OrgPolicyError as exc:
        return None, _failure(source, exc.error_code)
    except OSError:
        return None, _failure(source, "unreadable_or_corrupt")

    digest = hashlib.sha256(raw).hexdigest()
    if pin_error is not None:
        return None, _failure(source, pin_error, sha256=digest)
    if pin is not None:
        if not hmac.compare_digest(digest, pin):
            return None, _failure(
                source, "sha256_mismatch", sha256=digest, integrity_pinned=True
            )

    try:
        policy = _parse_policy(raw)
    except Exception:
        return None, _failure(
            source,
            "unreadable_or_corrupt",
            sha256=digest,
            integrity_pinned=pin is not None,
        )

    return policy, OrgPolicyStatus(
        source=source,
        locked=True,
        locked_failure=False,
        sha256=digest,
        policy_fingerprint=_policy_fingerprint(policy),
        integrity_pinned=pin is not None,
    )


def verify_runtime_org_policy(
    effective: PrivacyConfig,
    *,
    org_policy_path: Path | None = None,
) -> OrgPolicyStatus:
    """Re-verify the organization policy against *effective* at request time."""
    active, status = load_active_org_policy_with_status(org_policy_path)
    if status.locked_failure or active is None:
        return status
    tightened = tighten_with_org_policy(effective, active)
    if tightened.model_dump(mode="json") != effective.model_dump(mode="json"):
        return status.model_copy(
            update={"locked": True, "error_code": "runtime_policy_mismatch"}
        )
    return status
