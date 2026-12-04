"""Cross-process secure key material for Privacy Shield approval MACs (ADR-07).

Priority order:

1. Optional OS ``keyring`` backend (DPAPI / Keychain / SecretService) when installed.
2. An operator-provided restricted key file (``0600``) that must live outside the
   job work directory and outside the ``state.db`` directory.
3. A per-process random in-memory key. Approvals signed with it stop verifying
   after the process exits, which is the required fail-closed behaviour.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from video_scribe.privacy.models import PrivacyKeystoreError
from video_scribe.schemas.privacy import ApprovedRequest, RequestPurpose

KEY_FILE_ENV_VAR = "VIDEO_SCRIBE_PRIVACY_KEY_FILE"
_KEYRING_SERVICE = "video-scribe.privacy"
_KEYRING_USERNAME = "approval-mac"
_KEY_BYTES = 32

APPROVAL_MAC_FIELDS: tuple[str, ...] = (
    "approval_id",
    "job_id",
    "purpose",
    "destination_id",
    "model_id",
    "request_sha256",
    "policy_fingerprint",
    "authorization_id",
    "validation_id",
    "issued_at_utc",
    "expires_at_utc",
)

_PROCESS_MEMORY_KEY: bytes | None = None
_PROCESS_MEMORY_LOCK = threading.Lock()


def _process_memory_key() -> bytes:
    global _PROCESS_MEMORY_KEY
    with _PROCESS_MEMORY_LOCK:
        if _PROCESS_MEMORY_KEY is None:
            _PROCESS_MEMORY_KEY = os.urandom(_KEY_BYTES)
        return _PROCESS_MEMORY_KEY


def _approval_value_map(approval_fields: Any) -> dict[str, str]:
    if isinstance(approval_fields, ApprovedRequest):
        raw: Mapping[str, Any] = approval_fields.model_dump(mode="json")
    elif isinstance(approval_fields, Mapping):
        raw = approval_fields
    else:
        raise PrivacyKeystoreError(
            f"approval fields must be an ApprovedRequest or mapping, got "
            f"{type(approval_fields).__name__}"
        )
    values: dict[str, str] = {}
    for name in APPROVAL_MAC_FIELDS:
        if name not in raw:
            raise PrivacyKeystoreError(f"approval MAC field {name!r} is missing")
        value = raw[name]
        if isinstance(value, RequestPurpose):
            value = value.value
        values[name] = "" if value is None else str(value)
    return values


def encode_length_prefixed(*parts: str) -> bytes:
    """Unambiguously frame UTF-8 fields as ``<byte_len>:<bytes>;`` for HKDF/AAD."""
    chunks: list[bytes] = []
    for part in parts:
        encoded = part.encode("utf-8")
        chunks.append(f"{len(encoded)}:".encode("ascii") + encoded + b";")
    return b"".join(chunks)


def _hkdf_sha256_32(ikm: bytes, *, salt: bytes, info: bytes) -> bytes:
    """Standard RFC 5869 HKDF-SHA256 returning a 32-byte (256-bit) key."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def canonical_approval_mac_message(approval_fields: Any) -> bytes:
    """Serialize the eleven HMAC-bound approval fields deterministically."""
    values = _approval_value_map(approval_fields)
    return "\x1f".join(f"{name}={values[name]}" for name in APPROVAL_MAC_FIELDS).encode(
        "utf-8"
    )


class LocalKeyProvider:
    """Resolve and use a local HMAC key without ever putting it in ``state.db``."""

    def __init__(
        self,
        *,
        key_file_path: Path | str | None = None,
        work_dir: Path | str | None = None,
        state_db_path: Path | str | None = None,
        require_persistent: bool = False,
        prefer_keyring: bool = True,
        env: Mapping[str, str] | None = None,
        allow_memory_fallback: bool = True,
    ) -> None:
        self.work_dir = Path(work_dir).resolve() if work_dir is not None else None
        self.state_db_path = (
            Path(state_db_path).resolve() if state_db_path is not None else None
        )
        self.require_persistent = require_persistent
        environ = os.environ if env is None else env
        configured = key_file_path or environ.get(KEY_FILE_ENV_VAR, "").strip()
        self.key_file_path = Path(configured).expanduser() if configured else None

        self._is_persistent = False
        self._source = ""
        self._key: bytes | None = None

        if prefer_keyring and self._try_keyring():
            return
        if self.key_file_path is not None:
            self._validate_key_file_location(self.key_file_path)
            self._key = self._load_or_create_key_file(self.key_file_path)
            self._is_persistent = True
            self._source = "file"
            return
        if require_persistent or not allow_memory_fallback:
            raise PrivacyKeystoreError(
                "no persistent secure key storage is available; approvals would not "
                "survive a process restart (set VIDEO_SCRIBE_PRIVACY_KEY_FILE or install "
                "install the optional keyring backend)"
            )
        self._key = _process_memory_key()
        self._source = "memory"
        self._is_persistent = False

    # ------------------------------------------------------------------ sources
    @property
    def is_persistent(self) -> bool:
        return self._is_persistent

    @property
    def source(self) -> str:
        return self._source

    @property
    def key_bytes(self) -> bytes:
        if self._key is None:  # pragma: no cover - defensive invariant
            raise PrivacyKeystoreError("key material is not initialized")
        return self._key

    def _try_keyring(self) -> bool:
        try:
            import keyring  # type: ignore[import-not-found]
        except Exception:
            return False
        try:
            secret = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
            if not secret:
                secret = os.urandom(_KEY_BYTES).hex()
                keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, secret)
            self._key = self._decode_key_material(str(secret))
        except Exception:
            return False
        self._is_persistent = True
        self._source = "keyring"
        return True

    def _validate_key_file_location(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        if self.work_dir is not None and _is_within(resolved, self.work_dir):
            raise PrivacyKeystoreError(
                "privacy key file must not be inside the job work directory"
            )
        if self.state_db_path is not None and resolved.parent == self.state_db_path.parent:
            raise PrivacyKeystoreError(
                "privacy key file must not share a directory with state.db"
            )
        self.key_file_path = resolved

    def _load_or_create_key_file(self, path: Path) -> bytes:
        if path.exists():
            self._enforce_restrictive_permissions(path)
            try:
                return self._decode_key_material(path.read_text(encoding="ascii").strip())
            except (OSError, ValueError) as exc:
                raise PrivacyKeystoreError(f"unreadable privacy key file: {path}") from exc
        return self._create_key_file(path)

    def _create_key_file(self, path: Path) -> bytes:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PrivacyKeystoreError(
                f"cannot create privacy key directory: {path.parent}"
            ) from exc
        if not _is_within(path, path.parent):
            raise PrivacyKeystoreError("privacy key file path is not normalized")
        material = os.urandom(_KEY_BYTES)
        temporary: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
            )
            temporary = Path(name)
            with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
                handle.write(material.hex())
                handle.flush()
                os.fsync(handle.fileno())
            _restrict_permissions(temporary)
            os.replace(temporary, path)
            _restrict_permissions(path)
        except OSError as exc:
            raise PrivacyKeystoreError(f"cannot write privacy key file: {path}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return material

    @staticmethod
    def _decode_key_material(secret: str) -> bytes:
        text = secret.strip()
        if not text:
            raise ValueError("empty key material")
        try:
            if len(text) == _KEY_BYTES * 2:
                decoded = bytes.fromhex(text)
            else:
                decoded = text.encode("utf-8")
        except ValueError as exc:
            raise ValueError("key material is not valid hex") from exc
        if len(decoded) < _KEY_BYTES:
            raise ValueError("key material must be at least 32 bytes")
        return decoded[:_KEY_BYTES]

    @staticmethod
    def _enforce_restrictive_permissions(path: Path) -> None:
        if os.name != "posix":
            return
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise PrivacyKeystoreError(
                f"privacy key file {path} must not be readable by group/other "
                f"(mode={oct(mode)}); run chmod 600"
            )

    # ------------------------------------------------------------------ Mapping KEK / DEK
    def derive_mapping_key(self, job_id: str, scope: str, *, salt: bytes) -> bytes:
        """Derive a domain-separated 256-bit AES-GCM key via RFC 5869 HKDF-SHA256."""
        clean_job = str(job_id or "").strip()
        clean_scope = str(scope or "").strip()
        if not clean_job or any(ch in clean_job for ch in ("\x00", "\r", "\n")):
            raise PrivacyKeystoreError("job_id must be a non-empty single-line identifier")
        if not clean_scope or any(ch in clean_scope for ch in ("\x00", "\r", "\n")):
            raise PrivacyKeystoreError("scope must be a non-empty single-line identifier")
        if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
            raise PrivacyKeystoreError("salt must be at least 16 random bytes")
        info = encode_length_prefixed("video-scribe:privacy-mapping-v1", clean_job, clean_scope)
        return _hkdf_sha256_32(self.key_bytes, salt=bytes(salt), info=info)

    def require_persistent_storage_for_path(self, target_path: Path | str) -> None:
        """Fail closed unless a persistent key backend lives strictly outside ``target_path``."""
        if not self.is_persistent:
            raise PrivacyKeystoreError(
                "persistent reversible pseudonymization requires OS keyring or an external "
                "restricted key file (in-memory ephemeral keys cannot persist mappings)"
            )
        if self.source != "file" or self.key_file_path is None:
            return
        resolved_key = self.key_file_path.expanduser().resolve()
        resolved_target = Path(target_path).expanduser().resolve()
        forbidden_roots: list[Path] = [resolved_target.parent]
        if resolved_target.parent.parent != resolved_target.parent:
            # Also forbid the job root directory (e.g. work/<job_id>/ when target is
            # work/<job_id>/privacy/mappings.enc).
            forbidden_roots.append(resolved_target.parent.parent)
        if self.work_dir is not None:
            forbidden_roots.append(self.work_dir)
        if self.state_db_path is not None:
            forbidden_roots.append(self.state_db_path.parent)
        for root in forbidden_roots:
            if _is_within(resolved_key, root):
                raise PrivacyKeystoreError(
                    "privacy key file must not be co-located with mappings.enc, state.db, "
                    "or the job work directory"
                )

    # ------------------------------------------------------------------ MAC
    def compute_approval_mac(self, approval_fields: Any) -> str:
        """Return the lowercase hex HMAC-SHA256 over the canonical approval envelope."""
        message = canonical_approval_mac_message(approval_fields)
        return hmac.new(self.key_bytes, message, hashlib.sha256).hexdigest()

    def verify_approval_mac(self, approval: ApprovedRequest | Mapping[str, Any]) -> bool:
        """Constant-time verification of an approval's stored ``mac_hex``."""
        if isinstance(approval, ApprovedRequest):
            supplied = approval.mac_hex
        else:
            supplied = str(approval.get("mac_hex") or "")
        if not supplied:
            return False
        try:
            expected = self.compute_approval_mac(approval)
        except PrivacyKeystoreError:
            return False
        return hmac.compare_digest(expected, supplied.strip().lower())


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _restrict_permissions(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        return


__all__ = [
    "APPROVAL_MAC_FIELDS",
    "KEY_FILE_ENV_VAR",
    "LocalKeyProvider",
    "canonical_approval_mac_message",
    "encode_length_prefixed",
]
