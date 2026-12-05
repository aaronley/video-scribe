"""Reversible AES-256-GCM pseudonymization, placeholder validation, and local restore.

The mapping envelope is authenticated with an HKDF-derived per-job/per-scope key and
an AAD that binds ``job_id``, ``scope`` and ``mapping_version``. Placeholder encoding
is a strict bijection over the original text so a cloud rewrite can be decoded
locally without ever guessing unknown or mutated tokens.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.privacy._shared import parse_utc_timestamp as _parse_utc
from video_scribe.privacy.keystore import LocalKeyProvider, encode_length_prefixed
from video_scribe.privacy.models import (
    AuditSinkProtocol,
    PlaceholderValidationReport,
    PrivacyKeystoreError,
    PrivacyPolicyError,
)
from video_scribe.privacy.semantic_engines import normalize_text_for_detection
from video_scribe.schemas.document_ir import (
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
)

MAPPING_MAGIC = "VSMP1"
MAPPING_FORMAT_VERSION = 1
MAPPING_AAD_DOMAIN = "vs-privacy-map-v1"

_LOCKS_GUARD = threading.Lock()
_SAVE_LOCKS: dict[str, threading.Lock] = {}
_LOCK_RETRIES = 3000
_LOCK_RETRY_SECONDS = 0.01


def _save_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve(strict=False)))
    with _LOCKS_GUARD:
        lock = _SAVE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SAVE_LOCKS[key] = lock
        return lock


@contextmanager
def _mapping_save_lock(lock_path: Path) -> Iterator[None]:
    """Serialize version allocation + encryption + atomic replace per mapping file.

    The in-process lock is crossed with an OS byte-range lock so a second process
    cannot reuse a version either.
    """
    lock = _save_lock_for(lock_path)
    with lock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        if lock_path.is_symlink():
            raise PrivacyKeystoreError(
                f"mapping lock file must not be a symlink: {lock_path}"
            )
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(str(lock_path), flags, 0o600)
        except OSError as exc:
            raise PrivacyKeystoreError(
                f"cannot open mapping lock file: {lock_path}"
            ) from exc
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise PrivacyKeystoreError(
                    f"mapping lock file is not a regular file: {lock_path}"
                )
            if os.name == "nt":
                import msvcrt

                msvcrt_api: Any = msvcrt
                if os.fstat(descriptor).st_size == 0:
                    for attempt in range(_LOCK_RETRIES):
                        try:
                            os.write(descriptor, b"\0")
                            break
                        except PermissionError:
                            # Another process may already hold/lock byte 0. That
                            # is fine once the lock byte exists; otherwise retry.
                            if os.fstat(descriptor).st_size > 0:
                                break
                            if attempt == _LOCK_RETRIES - 1:
                                raise
                            time.sleep(_LOCK_RETRY_SECONDS)
                os.lseek(descriptor, 0, os.SEEK_SET)
                for attempt in range(_LOCK_RETRIES):
                    try:
                        msvcrt_api.locking(descriptor, msvcrt_api.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if attempt == _LOCK_RETRIES - 1:
                            raise PrivacyKeystoreError(
                                f"cannot lock mapping file: {lock_path}"
                            ) from exc
                        time.sleep(_LOCK_RETRY_SECONDS)
            else:
                import fcntl

                fcntl_api: Any = fcntl
                fcntl_api.flock(descriptor, fcntl_api.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt_api = msvcrt
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt_api.locking(descriptor, msvcrt_api.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl_api = fcntl
                    fcntl_api.flock(descriptor, fcntl_api.LOCK_UN)
            except OSError:
                pass
            os.close(descriptor)

_PLACEHOLDER_TAGS: tuple[str, ...] = (
    "COMPANY",
    "PERSON",
    "EMAIL",
    "PHONE",
    "EMPLOYEE",
    "INTERNAL_URL",
    "PROJECT",
    "ACCOUNT",
    "ADDRESS",
    "CODE_ID",
    "AUDIO_ENTITY",
    "ENTITY",
)
_PLACEHOLDER_TAG_SET = frozenset(_PLACEHOLDER_TAGS)

_VALID_PLACEHOLDER_RE = re.compile(r"\[([A-Z][A-Z0-9_]*_\d{3,})\]")
_LITERAL_PLACEHOLDER_RE = re.compile(r"\[([A-Z][A-Z0-9_]*_\d{3,})\]")
_ESCAPE_PREFIX_RE = re.compile(r"\[\[VS_ESC:")
_VALID_ESCAPE_RE = re.compile(r"\[\[VS_ESC:(?:ESC|[A-Z][A-Z0-9_]*_\d{3,})\]\]")
_BRACKET_RE = re.compile(r"\[([^\[\]\n]{1,80})\]")
_UNCLOSED_PLACEHOLDER_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9_]*_\d{3,})(?![^\[\]]*\])")
_DECODE_RE = re.compile(
    r"\[\[VS_ESC:(ESC|[A-Z][A-Z0-9_]*_\d{3,})\]\]|\[([A-Z][A-Z0-9_]*_\d{3,})\]"
)
_COUNTER_RE = re.compile(r"^\[([A-Z][A-Z0-9_]*)_(\d{3,})\]$")
_FENCE_RE = re.compile(r"```|~~~")
_LATEX_COMMAND_RE = re.compile(r"\\[A-Za-z]+")

_TAG_HINTS: tuple[tuple[str, str], ...] = (
    ("email", "EMAIL"),
    ("mail", "EMAIL"),
    ("phone", "PHONE"),
    ("mobile", "PHONE"),
    ("person", "PERSON"),
    ("name", "PERSON"),
    ("company", "COMPANY"),
    ("organization", "COMPANY"),
    ("emp", "EMPLOYEE"),
    ("staff", "EMPLOYEE"),
    ("project", "PROJECT"),
    ("domain", "INTERNAL_URL"),
    ("url", "INTERNAL_URL"),
    ("account", "ACCOUNT"),
    ("address", "ADDRESS"),
    ("code", "CODE_ID"),
    ("audio", "AUDIO_ENTITY"),
)

_TAG_CATEGORY: dict[str, MarkCategory] = {
    "COMPANY": MarkCategory.TEXT_ENTITY,
    "PERSON": MarkCategory.TEXT_ENTITY,
    "EMAIL": MarkCategory.TEXT_ENTITY,
    "PHONE": MarkCategory.TEXT_ENTITY,
    "EMPLOYEE": MarkCategory.CODE_ID,
    "INTERNAL_URL": MarkCategory.CODE_ID,
    "PROJECT": MarkCategory.CODE_ID,
    "ACCOUNT": MarkCategory.CODE_ID,
    "ADDRESS": MarkCategory.TEXT_ENTITY,
    "CODE_ID": MarkCategory.CODE_ID,
    "AUDIO_ENTITY": MarkCategory.AUDIO_ENTITY,
    "ENTITY": MarkCategory.TEXT_ENTITY,
}


def _load_crypto() -> tuple[Any, Any]:
    """Import ``cryptography`` lazily so a missing wheel fails closed at use time."""
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:  # pragma: no cover - exercised only without the optional wheel
        return None, None
    return AESGCM, InvalidTag


_AESGCM, _INVALID_TAG = _load_crypto()


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _normalize_entries(
    entries: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    for placeholder, entry in entries.items():
        key = str(placeholder)
        if not isinstance(entry, Mapping):
            raise PrivacyKeystoreError("mapping entry must be a string mapping")
        normalized[key] = {str(name): str(value) for name, value in entry.items()}
    return normalized


class EncryptedMappingStore:
    """Authenticated, atomically written placeholder->plaintext mapping envelope."""

    def __init__(
        self,
        path: Path,
        *,
        job_id: str,
        scope: str = "job",
        key_provider: LocalKeyProvider,
        allow_persistent: bool = True,
        encrypt_at_rest: bool = True,
        state_store: Any | None = None,
    ) -> None:
        self.path = Path(path)
        self.job_id = _require_scope_identifier(job_id, "job_id")
        self.scope = _require_scope_identifier(scope, "scope")
        self.key_provider = key_provider
        self.allow_persistent = allow_persistent
        self.encrypt_at_rest = encrypt_at_rest
        self.state_store = state_store
        self._mapping_version = 0

    # ------------------------------------------------------------------ public API
    def save(
        self,
        entries: Mapping[str, Mapping[str, str]],
        *,
        mapping_version: int | None = None,
    ) -> int:
        if self.path.is_symlink():
            raise PrivacyKeystoreError("mapping envelope must not be a symlink")
        self._require_writable()
        lock_path = self.path.parent / f".{self.path.name}.lock"
        with _mapping_save_lock(lock_path):
            version = self._next_version(mapping_version)
            inner_entries = _normalize_entries(entries)
            salt = os.urandom(32)
            nonce = os.urandom(12)
            inner = {
                "job_id": self.job_id,
                "scope": self.scope,
                "mapping_version": version,
                "entries": inner_entries,
            }
            aad = encode_length_prefixed(
                MAPPING_AAD_DOMAIN, self.job_id, self.scope, str(version)
            )
            key = self.key_provider.derive_mapping_key(
                self.job_id, self.scope, salt=salt
            )
            ciphertext = _AESGCM(key).encrypt(
                nonce, _canonical_json_bytes(inner), aad
            )
            envelope = {
                "magic": MAPPING_MAGIC,
                "format_version": MAPPING_FORMAT_VERSION,
                "job_id": self.job_id,
                "scope": self.scope,
                "mapping_version": version,
                "salt_b64": base64.b64encode(salt).decode("ascii"),
                "nonce_b64": base64.b64encode(nonce).decode("ascii"),
                "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
            }
            self._atomic_write(_canonical_json_bytes(envelope))
            self._mapping_version = version
            if self.state_store is not None:
                self.state_store.advance_privacy_mapping_version(self.job_id, version)
        return version

    def load(
        self,
        *,
        expected_job_id: str | None = None,
        expected_scope: str | None = None,
        min_mapping_version: int = 1,
    ) -> tuple[dict[str, dict[str, str]], int]:
        self._require_readable()
        expected_job = _require_scope_identifier(
            expected_job_id if expected_job_id is not None else self.job_id, "job_id"
        )
        expected_scope = _require_scope_identifier(
            expected_scope if expected_scope is not None else self.scope, "scope"
        )
        if expected_job != self.job_id or expected_scope != self.scope:
            raise PrivacyKeystoreError("mapping scope does not match the requested scope")
        envelope = self._read_envelope()
        version = self._validate_envelope(envelope, min_mapping_version)
        salt = base64.b64decode(envelope["salt_b64"], validate=True)
        nonce = base64.b64decode(envelope["nonce_b64"], validate=True)
        ciphertext = base64.b64decode(envelope["ciphertext_b64"], validate=True)
        aad = encode_length_prefixed(
            MAPPING_AAD_DOMAIN, self.job_id, self.scope, str(version)
        )
        key = self.key_provider.derive_mapping_key(self.job_id, self.scope, salt=salt)
        try:
            plaintext = _AESGCM(key).decrypt(nonce, ciphertext, aad)
        except Exception as exc:  # InvalidTag / backend errors are indistinguishable here
            raise PrivacyKeystoreError(
                "mapping envelope authentication failed"
            ) from exc
        try:
            inner = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PrivacyKeystoreError("mapping envelope plaintext is not valid JSON") from exc
        if not isinstance(inner, dict):
            raise PrivacyKeystoreError("mapping envelope plaintext must be an object")
        if (
            inner.get("job_id") != self.job_id
            or inner.get("scope") != self.scope
            or inner.get("mapping_version") != version
        ):
            raise PrivacyKeystoreError(
                "mapping envelope header does not match its authenticated plaintext"
            )
        raw_entries = inner.get("entries")
        if not isinstance(raw_entries, dict):
            raise PrivacyKeystoreError("mapping envelope entries must be an object")
        self._mapping_version = version
        return _normalize_entries(raw_entries), version

    def exists(self) -> bool:
        return self.path.is_file() and not self.path.is_symlink()

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    def reencrypt_mapping_store(
        self,
        *,
        old_key_provider: LocalKeyProvider,
        new_key_provider: LocalKeyProvider,
    ) -> int:
        """Re-encrypt the envelope from the old key to the new key atomically.

        The existing file is only replaced after the old key authenticates the
        envelope and the fresh ciphertext is fully written to a temporary file.
        A missing or wrong old key therefore leaves the original envelope intact.
        """
        if not self.allow_persistent:
            raise PrivacyKeystoreError("persistent mapping storage is not allowed")
        if not self.encrypt_at_rest:
            raise PrivacyKeystoreError(
                "refusing to persist a reversible mapping without encryption at rest"
            )
        if _AESGCM is None:
            raise PrivacyKeystoreError(
                "cryptography is unavailable; encrypted mapping storage is disabled",
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
            )
        new_key_provider.require_persistent_storage_for_path(self.path)
        self._reject_reparse_parent()
        if self.path.is_symlink():
            raise PrivacyKeystoreError("mapping envelope must not be a symlink")
        lock_path = self.path.parent / f".{self.path.name}.lock"
        with _mapping_save_lock(lock_path):
            if self.state_store is not None and hasattr(
                self.state_store, "load_privacy_job"
            ):
                if self.state_store.load_privacy_job(self.job_id) is None:
                    raise PrivacyKeystoreError(
                        "privacy job row is missing; refusing to re-encrypt mapping store"
                    )
            if not self.exists():
                raise PrivacyKeystoreError("mapping envelope does not exist")
            envelope = self._read_envelope()
            current_version = self._validate_envelope(envelope, 1)
            salt = base64.b64decode(envelope["salt_b64"], validate=True)
            nonce = base64.b64decode(envelope["nonce_b64"], validate=True)
            ciphertext = base64.b64decode(envelope["ciphertext_b64"], validate=True)
            aad = encode_length_prefixed(
                MAPPING_AAD_DOMAIN, self.job_id, self.scope, str(current_version)
            )
            old_key = old_key_provider.derive_mapping_key(
                self.job_id, self.scope, salt=salt
            )
            try:
                plaintext = _AESGCM(old_key).decrypt(nonce, ciphertext, aad)
            except Exception as exc:
                raise PrivacyKeystoreError(
                    "mapping envelope authentication failed with the previous key"
                ) from exc
            try:
                inner = json.loads(plaintext.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise PrivacyKeystoreError(
                    "mapping envelope plaintext is not valid JSON"
                ) from exc
            if not isinstance(inner, dict):
                raise PrivacyKeystoreError("mapping envelope plaintext must be an object")
            if (
                inner.get("job_id") != self.job_id
                or inner.get("scope") != self.scope
                or inner.get("mapping_version") != current_version
            ):
                raise PrivacyKeystoreError(
                    "mapping envelope header does not match its authenticated plaintext"
                )
            raw_entries = inner.get("entries")
            if not isinstance(raw_entries, dict):
                raise PrivacyKeystoreError("mapping envelope entries must be an object")
            next_version = self._next_version(None)
            new_salt = os.urandom(32)
            new_nonce = os.urandom(12)
            new_inner = {
                "job_id": self.job_id,
                "scope": self.scope,
                "mapping_version": next_version,
                "entries": _normalize_entries(raw_entries),
            }
            new_aad = encode_length_prefixed(
                MAPPING_AAD_DOMAIN, self.job_id, self.scope, str(next_version)
            )
            new_key = new_key_provider.derive_mapping_key(
                self.job_id, self.scope, salt=new_salt
            )
            new_ciphertext = _AESGCM(new_key).encrypt(
                new_nonce, _canonical_json_bytes(new_inner), new_aad
            )
            new_envelope = {
                "magic": MAPPING_MAGIC,
                "format_version": MAPPING_FORMAT_VERSION,
                "job_id": self.job_id,
                "scope": self.scope,
                "mapping_version": next_version,
                "salt_b64": base64.b64encode(new_salt).decode("ascii"),
                "nonce_b64": base64.b64encode(new_nonce).decode("ascii"),
                "ciphertext_b64": base64.b64encode(new_ciphertext).decode("ascii"),
            }
            self._atomic_write(_canonical_json_bytes(new_envelope))
            self._mapping_version = next_version
            self.key_provider = new_key_provider
            if self.state_store is not None:
                self.state_store.advance_privacy_mapping_version(
                    self.job_id, next_version
                )
            return next_version

    # ------------------------------------------------------------------ internals
    def _reject_reparse_parent(self) -> None:
        """Fail closed when the mapping directory itself redirects via a link.

        A symlink or NTFS junction at the envelope's parent directory would make
        the atomic replace land in an attacker-selected location outside the
        intended zone; the envelope path is already link-checked, so the parent
        is the remaining redirect surface.
        """
        if is_link_or_reparse(self.path.parent):
            raise PrivacyKeystoreError(
                "mapping parent directory must not be a symlink or reparse point"
            )

    def _require_writable(self) -> None:
        if not self.allow_persistent:
            raise PrivacyKeystoreError("persistent mapping storage is not allowed")
        if not self.encrypt_at_rest:
            raise PrivacyKeystoreError(
                "refusing to persist a reversible mapping without encryption at rest"
            )
        if _AESGCM is None:
            raise PrivacyKeystoreError(
                "cryptography is unavailable; encrypted mapping storage is disabled",
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
            )
        if not self.key_provider.is_persistent:
            raise PrivacyKeystoreError(
                "persistent reversible pseudonymization requires a persistent key backend"
            )
        self.key_provider.require_persistent_storage_for_path(self.path)
        self._reject_reparse_parent()

    def _require_readable(self) -> None:
        if _AESGCM is None:
            raise PrivacyKeystoreError(
                "cryptography is unavailable; encrypted mapping storage is disabled",
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
            )
        self.key_provider.require_persistent_storage_for_path(self.path)
        self._reject_reparse_parent()
        if self.path.is_symlink():
            raise PrivacyKeystoreError("mapping envelope must not be a symlink")
        if os.name == "posix":
            mode = stat.S_IMODE(self.path.stat().st_mode)
            if mode & 0o077:
                raise PrivacyKeystoreError(
                    f"mapping envelope {self.path} must not be group/other accessible "
                    f"(mode={oct(mode)})"
                )

    def _next_version(self, mapping_version: int | None) -> int:
        state_version = 0
        if self.state_store is not None:
            state_version = int(self.state_store.get_privacy_mapping_version(self.job_id))
        floor = max(self._mapping_version, state_version)
        if self.exists():
            # A crash between the atomic write and the SQLite advance must not
            # allow the on-disk version to be reused.
            floor = max(floor, self._validate_envelope(self._read_envelope(), 1))
        if mapping_version is None:
            return floor + 1
        if isinstance(mapping_version, bool) or not isinstance(mapping_version, int) or (
            mapping_version < 1
        ):
            raise PrivacyKeystoreError("mapping_version must be a positive integer")
        if mapping_version <= floor:
            raise PrivacyKeystoreError(
                "mapping_version must advance beyond the last stored version"
            )
        return mapping_version

    def _read_envelope(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise PrivacyKeystoreError(f"cannot read mapping envelope: {self.path}") from exc
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PrivacyKeystoreError("mapping envelope is not valid JSON") from exc
        if not isinstance(envelope, dict):
            raise PrivacyKeystoreError("mapping envelope must be a JSON object")
        return envelope

    def _validate_envelope(self, envelope: Mapping[str, Any], min_version: int) -> int:
        if envelope.get("magic") != MAPPING_MAGIC:
            raise PrivacyKeystoreError("mapping envelope magic mismatch")
        if envelope.get("format_version") != MAPPING_FORMAT_VERSION:
            raise PrivacyKeystoreError("mapping envelope format_version is unsupported")
        if envelope.get("job_id") != self.job_id or envelope.get("scope") != self.scope:
            raise PrivacyKeystoreError("mapping envelope header scope mismatch")
        version = envelope.get("mapping_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise PrivacyKeystoreError("mapping envelope version is invalid")
        if version < int(min_version):
            raise PrivacyKeystoreError(
                "mapping envelope version is older than the required minimum"
            )
        if self.state_store is not None:
            state_version = int(
                self.state_store.get_privacy_mapping_version(self.job_id)
            )
            if version < state_version:
                raise PrivacyKeystoreError(
                    "mapping envelope version is older than the recorded state version"
                )
        try:
            salt = base64.b64decode(str(envelope.get("salt_b64", "")), validate=True)
            nonce = base64.b64decode(str(envelope.get("nonce_b64", "")), validate=True)
            base64.b64decode(str(envelope.get("ciphertext_b64", "")), validate=True)
        except (ValueError, TypeError) as exc:
            raise PrivacyKeystoreError("mapping envelope base64 fields are invalid") from exc
        if len(salt) < 16:
            raise PrivacyKeystoreError("mapping envelope salt must be at least 16 bytes")
        if len(nonce) != 12:
            raise PrivacyKeystoreError("mapping envelope nonce must be exactly 12 bytes")
        return version

    def _atomic_write(self, data: bytes) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent)
            )
            temporary = Path(name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name == "posix":
                os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            if os.name == "posix":
                os.chmod(self.path, 0o600)
            try:
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
            except OSError:
                directory_fd = -1
            if directory_fd >= 0:
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except OSError as exc:
            raise PrivacyKeystoreError(f"cannot write mapping envelope: {self.path}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _require_scope_identifier(value: str, name: str) -> str:
    text = str(value or "").strip()
    if not text or any(ch in text for ch in ("\x00", "\r", "\n")):
        raise PrivacyKeystoreError(f"{name} must be a non-empty single-line identifier")
    return text


def _tag_for_finding(finding: PrivacyFinding) -> str:
    detector = finding.detector_id.lower()
    for hint, tag in _TAG_HINTS:
        if hint in detector:
            return tag
    if finding.category == MarkCategory.CODE_ID:
        return "CODE_ID"
    if finding.category == MarkCategory.AUDIO_ENTITY:
        return "AUDIO_ENTITY"
    return "ENTITY"


def _hits_preserved_syntax(text: str, start: int, end: int) -> bool:
    for match in _FENCE_RE.finditer(text):
        if start < match.end() and end > match.start():
            return True
    for match in _LATEX_COMMAND_RE.finditer(text):
        if start < match.end() and end > match.start():
            return True
    return False


class Pseudonymizer:
    """Assign stable ``[TAG_NNN]`` placeholders scoped to one ``(job_id, scope)`` pair."""

    def __init__(
        self,
        *,
        job_id: str,
        scope: str = "job",
        reversible: bool = True,
        allow_persistent: bool = False,
        store: EncryptedMappingStore | None = None,
    ) -> None:
        self.job_id = _require_scope_identifier(job_id, "job_id")
        self.scope = _require_scope_identifier(scope, "scope")
        self.reversible = reversible
        self.allow_persistent = allow_persistent
        self.store = store
        self._mapping: dict[str, dict[str, str]] = {}
        self._counters: dict[str, int] = {}
        self._mapping_version = 0
        self._instance_epoch = "" if allow_persistent else secrets.token_hex(16)
        if allow_persistent and store is not None:
            if store.path.is_symlink():
                raise PrivacyKeystoreError("mapping envelope must not be a symlink")
            if store.exists():
                entries, version = store.load(
                    expected_job_id=self.job_id, expected_scope=self.scope
                )
                self._mapping = entries
                self._mapping_version = version
                self._seed_counters()

    # ------------------------------------------------------------------ construction
    @classmethod
    def load_from_store(
        cls,
        store: EncryptedMappingStore,
        *,
        expected_job_id: str,
        expected_scope: str = "job",
        min_mapping_version: int = 1,
    ) -> Pseudonymizer:
        entries, version = store.load(
            expected_job_id=expected_job_id,
            expected_scope=expected_scope,
            min_mapping_version=min_mapping_version,
        )
        instance = cls(
            job_id=expected_job_id,
            scope=expected_scope,
            reversible=True,
            allow_persistent=True,
            store=None,
        )
        instance.store = store
        instance._mapping = entries
        instance._mapping_version = version
        instance._instance_epoch = ""
        instance._seed_counters()
        return instance

    # ------------------------------------------------------------------ escaping
    @staticmethod
    def escape_literal_placeholders(text: str) -> str:
        escaped = _ESCAPE_PREFIX_RE.sub("[[VS_ESC:ESC]]", text)
        return _LITERAL_PLACEHOLDER_RE.sub(
            lambda match: f"[[VS_ESC:{match.group(1)}]]", escaped
        )

    # ------------------------------------------------------------------ encode
    def pseudonymize_text(
        self,
        text: str,
        findings: Sequence[PrivacyFinding],
        *,
        preserve_syntax: bool = True,
    ) -> str:
        for finding in findings:
            if finding.policy_reason == ReasonCode.CREDENTIAL_DETECTED:
                raise PrivacyPolicyError(
                    "pseudonymization cannot process credential findings",
                    reason_codes=(ReasonCode.CREDENTIAL_DETECTED,),
                    decision=PrivacyDecision.BLOCK,
                )
            if finding.category == MarkCategory.SECRET_BODY:
                raise PrivacyPolicyError(
                    "pseudonymization cannot process secret-body findings",
                    reason_codes=(ReasonCode.SECRET_BODY,),
                    decision=PrivacyDecision.BLOCK,
                )
            if finding.category == MarkCategory.PROTECTED:
                raise PrivacyPolicyError(
                    "pseudonymization cannot process protected findings",
                    reason_codes=(ReasonCode.PROTECTED_MARK,),
                    decision=PrivacyDecision.BLOCK,
                )
        spans: list[tuple[int, int]] = []
        for finding in findings:
            span = finding.text_span
            if span is None:
                continue
            start, end = span
            if start < 0 or end <= start or end > len(text):
                continue
            if preserve_syntax and _hits_preserved_syntax(text, start, end):
                continue
            spans.append((start, end))
        spans.sort(key=lambda item: (item[0], -item[1]))
        selected: list[tuple[int, int]] = []
        last_end = -1
        for start, end in spans:
            if start < last_end:
                continue
            selected.append((start, end))
            last_end = end

        chunks: list[str] = []
        cursor = 0
        for start, end in selected:
            chunks.append(self.escape_literal_placeholders(text[cursor:start]))
            chunks.append(self._placeholder_for(text[start:end], findings, start))
            cursor = end
        chunks.append(self.escape_literal_placeholders(text[cursor:]))
        return "".join(chunks)

    def _placeholder_for(
        self, plaintext: str, findings: Sequence[PrivacyFinding], start: int
    ) -> str:
        finding = next(
            (
                item
                for item in findings
                if item.text_span is not None and item.text_span[0] == start
            ),
            findings[0] if findings else None,
        )
        tag = _tag_for_finding(finding) if finding is not None else "ENTITY"
        if not self.reversible:
            return f"[REDACTED_{tag}]"
        for placeholder, entry in self._mapping.items():
            if entry.get("plaintext") == plaintext and entry.get("tag") == tag:
                return placeholder
        counter = self._counters.get(tag, 0) + 1
        self._counters[tag] = counter
        placeholder = f"[{tag}_{counter:03d}]"
        self._mapping[placeholder] = {"plaintext": plaintext, "tag": tag}
        return placeholder

    # ------------------------------------------------------------------ persistence
    def persist(self) -> int:
        if not self.allow_persistent or self.store is None:
            raise PrivacyPolicyError(
                "persistent pseudonymization is not enabled for this instance",
                reason_codes=(ReasonCode.AUTHORIZATION_MISSING,),
            )
        version = self.store.save(self.mapping_snapshot())
        self._mapping_version = version
        return version

    def known_placeholders(self) -> frozenset[str]:
        return frozenset(self._mapping)

    def mapping_snapshot(self) -> dict[str, dict[str, str]]:
        return {placeholder: dict(entry) for placeholder, entry in self._mapping.items()}

    def mapping_epoch(self) -> str:
        if self.allow_persistent:
            return f"v{self._mapping_version}"
        return self._instance_epoch

    def _seed_counters(self) -> None:
        self._counters = {}
        for placeholder in self._mapping:
            match = _COUNTER_RE.match(placeholder)
            if match is None:
                continue
            tag, digits = match.group(1), match.group(2)
            self._counters[tag] = max(self._counters.get(tag, 0), int(digits))


# ---------------------------------------------------------------------- validation
def _lenient_placeholder(inner: str) -> bool:
    lowered = inner.lower()
    if not any(tag.lower() in lowered for tag in _PLACEHOLDER_TAG_SET):
        return False
    if _VALID_PLACEHOLDER_RE.fullmatch(f"[{inner}]"):
        return False
    return bool(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*_\d+.*", inner)
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*_\d{1,2}", inner)
    )


def _scan_text_anomalies(text: str) -> tuple[list[str], list[str], list[str]]:
    """Return ``(valid_placeholders, malformed, malformed_escapes)`` for one text."""
    valid: list[str] = []
    malformed: list[str] = []
    malformed_escapes: list[str] = []
    seen_valid: set[str] = set()

    for match in _VALID_PLACEHOLDER_RE.finditer(text):
        token = match.group(0)
        if token not in seen_valid:
            seen_valid.add(token)
            valid.append(token)
    for match in _BRACKET_RE.finditer(text):
        inner = match.group(1)
        if _lenient_placeholder(inner):
            malformed.append(match.group(0))
    for match in _UNCLOSED_PLACEHOLDER_RE.finditer(text):
        token = text[match.start() : match.end()]
        if token not in malformed:
            malformed.append(token)

    norm_view = normalize_text_for_detection(text)
    normalized = norm_view.normalized
    if normalized != text:
        for match in _VALID_PLACEHOLDER_RE.finditer(normalized):
            token = match.group(0)
            orig_start, orig_end = norm_view.map_span(match.start(), match.end())
            if text[orig_start:orig_end] != token and token not in malformed:
                malformed.append(token)
        for match in _BRACKET_RE.finditer(normalized):
            inner = match.group(1)
            token = match.group(0)
            if _lenient_placeholder(inner):
                orig_start, orig_end = norm_view.map_span(match.start(), match.end())
                if text[orig_start:orig_end] != token and token not in malformed:
                    malformed.append(token)
        for match in _VALID_ESCAPE_RE.finditer(normalized):
            token = match.group(0)
            orig_start, orig_end = norm_view.map_span(match.start(), match.end())
            if text[orig_start:orig_end] != token and token not in malformed_escapes:
                malformed_escapes.append(token)

    for match in _ESCAPE_PREFIX_RE.finditer(text):
        candidate = text[match.start() : match.start() + 120]
        if _VALID_ESCAPE_RE.match(candidate) is None:
            malformed_escapes.append(candidate)
    if normalized != text:
        for match in _ESCAPE_PREFIX_RE.finditer(normalized):
            candidate = normalized[match.start() : match.start() + 120]
            if _VALID_ESCAPE_RE.match(candidate) is None and candidate not in malformed_escapes:
                malformed_escapes.append(candidate)
    return valid, malformed, malformed_escapes


def _block_field_texts(block: DocumentBlock) -> list[str]:
    texts = [block.text]
    texts.extend(block.table_headers)
    for row in block.table_rows:
        texts.extend(row)
    if block.mermaid_code is not None:
        texts.append(block.mermaid_code)
    if block.heading_numbering is not None:
        texts.append(block.heading_numbering)
    return [text for text in texts if text]


def _block_report_id(block: DocumentBlock, index: int) -> str:
    return block.block_id or f"block-{index}"


def validate_cloud_placeholders(
    document: MergedDocument,
    known_placeholders: Set[str],
    *,
    expected_placeholders: Set[str] = frozenset(),
) -> PlaceholderValidationReport:
    known = set(known_placeholders)
    expected = set(expected_placeholders)
    unknown: list[str] = []
    malformed: list[str] = []
    malformed_escapes: list[str] = []
    ambiguous: list[str] = []
    title_anomalies: list[str] = []
    found_valid: set[str] = set()

    def collect(text: str) -> tuple[list[str], list[str], list[str]]:
        valid, bad, bad_escapes = _scan_text_anomalies(text)
        found_valid.update(valid)
        return valid, bad, bad_escapes

    def absorb(tokens: list[str], target: list[str]) -> None:
        for token in tokens:
            if token not in target:
                target.append(token)

    title_valid, title_bad, title_escapes = collect(document.title)
    title_unknown = [
        token for token in title_valid if token not in known and token not in expected
    ]
    absorb(title_unknown, unknown)
    absorb(title_bad, malformed)
    absorb(title_escapes, malformed_escapes)
    for token in title_unknown + title_bad + title_escapes:
        if token not in title_anomalies:
            title_anomalies.append(token)

    for index, block in enumerate(document.blocks):
        block_bad: list[str] = []
        block_escapes: list[str] = []
        block_unknown: list[str] = []
        for text in _block_field_texts(block):
            block_valid, bad, bad_escapes = collect(text)
            block_bad.extend(bad)
            block_escapes.extend(bad_escapes)
            block_unknown.extend(
                token
                for token in block_valid
                if token not in known and token not in expected
            )
        if block_bad or block_escapes or block_unknown:
            absorb(block_bad, malformed)
            absorb(block_escapes, malformed_escapes)
            block_id = _block_report_id(block, index)
            if block_id not in ambiguous:
                ambiguous.append(block_id)

    for token in found_valid:
        if token not in known and token not in expected:
            if token not in unknown:
                unknown.append(token)

    missing = [
        token for token in sorted(expected) if token not in found_valid
    ]
    valid = not (unknown or malformed or malformed_escapes or missing)
    return PlaceholderValidationReport(
        valid=valid,
        unknown_placeholders=tuple(unknown),
        malformed_placeholders=tuple(malformed),
        malformed_escapes=tuple(malformed_escapes),
        missing_placeholders=tuple(missing),
        ambiguous_block_ids=tuple(ambiguous),
        title_anomalies=tuple(title_anomalies),
    )


# ---------------------------------------------------------------------- restore
def _decode_text(text: str, mapping: Mapping[str, Mapping[str, str]]) -> str:
    def replace(match: re.Match[str]) -> str:
        escape_group = match.group(1)
        if escape_group is not None:
            if escape_group == "ESC":
                return "[[VS_ESC:"
            return f"[{escape_group}]"
        placeholder = f"[{match.group(2)}]"
        entry = mapping.get(placeholder)
        if entry is None:
            return placeholder
        return entry.get("plaintext", placeholder)

    return _DECODE_RE.sub(replace, text)


def _rewrite_block_text(
    block: DocumentBlock, mapping: Mapping[str, Mapping[str, str]]
) -> None:
    block.text = _decode_text(block.text, mapping)
    block.table_headers = [_decode_text(cell, mapping) for cell in block.table_headers]
    block.table_rows = [
        [_decode_text(cell, mapping) for cell in row] for row in block.table_rows
    ]
    if block.mermaid_code is not None:
        block.mermaid_code = _decode_text(block.mermaid_code, mapping)
    if block.heading_numbering is not None:
        block.heading_numbering = _decode_text(block.heading_numbering, mapping)


def _authorization_error(message: str, *codes: ReasonCode) -> PrivacyPolicyError:
    return PrivacyPolicyError(
        message, reason_codes=codes, decision=PrivacyDecision.BLOCK
    )


def _check_restore_authorization(
    sanitized_doc: MergedDocument,
    authorization: AuthorizationRecord,
    *,
    mapping_job_id: str,
    scope: str,
    privacy_scope: str | None,
    expected_job_id: str | None,
    expected_scope: str | None,
    mapping: Mapping[str, Mapping[str, str]],
) -> None:
    if expected_job_id is not None and expected_job_id != sanitized_doc.job_id:
        raise _authorization_error(
            "restore job scope mismatch", ReasonCode.AUTHORIZATION_MISSING
        )
    if authorization.revoked_at_utc:
        raise _authorization_error(
            "restore authorization has been revoked", ReasonCode.AUTHORIZATION_REVOKED
        )
    expires = _parse_utc(authorization.expires_at_utc)
    issued = _parse_utc(authorization.issued_at_utc)
    now = datetime.now(UTC)
    if expires is None or expires <= now:
        raise _authorization_error(
            "restore authorization is expired or not timezone-aware",
            ReasonCode.APPROVAL_EXPIRED,
        )
    if issued is not None and issued > now:
        raise _authorization_error(
            "restore authorization is not yet valid", ReasonCode.APPROVAL_EXPIRED
        )
    if strength_scope(scope):
        collection_id = scope.split(":", 1)[1]
        if mapping_job_id not in {sanitized_doc.job_id, collection_id}:
            raise _authorization_error(
                "restore mapping job_id does not match this collection",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if authorization.job_id not in {sanitized_doc.job_id, collection_id}:
            raise _authorization_error(
                "restore authorization does not cover this collection",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if privacy_scope is not None and privacy_scope != scope:
            raise _authorization_error(
                "restore mapping scope does not match the document view",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if expected_scope is not None and expected_scope != scope:
            raise _authorization_error(
                "restore expected scope does not match the mapping scope",
                ReasonCode.AUTHORIZATION_MISSING,
            )
    else:
        if mapping_job_id != sanitized_doc.job_id:
            raise _authorization_error(
                "restore mapping job_id does not match the document job",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if authorization.job_id != sanitized_doc.job_id:
            raise _authorization_error(
                "restore authorization does not cover this job",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if privacy_scope is not None and privacy_scope != scope:
            raise _authorization_error(
                "restore mapping scope does not match the document view",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        if expected_scope is not None and expected_scope != scope:
            raise _authorization_error(
                "restore expected scope does not match the mapping scope",
                ReasonCode.AUTHORIZATION_MISSING,
            )
    if authorization.allowed_categories:
        allowed = set(authorization.allowed_categories)
        for placeholder, entry in mapping.items():
            tag_match = _COUNTER_RE.match(placeholder)
            tag = tag_match.group(1) if tag_match else str(entry.get("tag", "ENTITY"))
            category = _TAG_CATEGORY.get(tag, MarkCategory.TEXT_ENTITY)
            if category in {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}:
                raise _authorization_error(
                    "restore mapping contains protected categories",
                    ReasonCode.PROTECTED_MARK,
                )
            if category not in allowed:
                raise _authorization_error(
                    "restore authorization does not allow this entity category",
                    ReasonCode.AUTHORIZATION_MISSING,
                )


def strength_scope(scope: str) -> bool:
    """Return True for ``collection:<id>`` scopes."""
    return scope.startswith("collection:")


def restore_locally(
    sanitized_doc: MergedDocument,
    *,
    pseudonymizer: Pseudonymizer | None = None,
    mapping_store: EncryptedMappingStore | None = None,
    authorization: AuthorizationRecord,
    audit_sink: AuditSinkProtocol | None = None,
    expected_job_id: str | None = None,
    expected_scope: str | None = None,
    min_mapping_version: int = 1,
) -> tuple[MergedDocument, PlaceholderValidationReport]:
    privacy_view = sanitized_doc.privacy_view
    if privacy_view is None or privacy_view.view_kind != "sanitized":
        raise _authorization_error(
            "restore requires a sanitized privacy view", ReasonCode.PAYLOAD_MISMATCH
        )
    if privacy_view.restored:
        raise _authorization_error(
            "restore requires a non-restored sanitized view", ReasonCode.PAYLOAD_MISMATCH
        )
    if expected_job_id is not None and expected_job_id != sanitized_doc.job_id:
        raise _authorization_error(
            "restore job scope mismatch", ReasonCode.AUTHORIZATION_MISSING
        )

    active = pseudonymizer
    if active is None:
        if mapping_store is None:
            raise _authorization_error(
                "restore requires a pseudonymizer or mapping store",
                ReasonCode.AUTHORIZATION_MISSING,
            )
        active = Pseudonymizer.load_from_store(
            mapping_store,
            expected_job_id=expected_job_id or sanitized_doc.job_id,
            expected_scope=expected_scope or privacy_view.mapping_scope or "job",
            min_mapping_version=min_mapping_version,
        )
    mapping = active.mapping_snapshot()
    _check_restore_authorization(
        sanitized_doc,
        authorization,
        mapping_job_id=active.job_id,
        scope=active.scope,
        privacy_scope=privacy_view.mapping_scope,
        expected_job_id=expected_job_id,
        expected_scope=expected_scope,
        mapping=mapping,
    )

    report = validate_cloud_placeholders(sanitized_doc, active.known_placeholders())
    restored_doc = sanitized_doc.model_copy(deep=True)
    restored_doc.title = _decode_text(restored_doc.title, mapping)
    ambiguous = set(report.ambiguous_block_ids)
    for index, block in enumerate(restored_doc.blocks):
        _rewrite_block_text(block, mapping)
        if _block_report_id(block, index) in ambiguous:
            block.redaction_uncertain = True

    unverified = set(privacy_view.unverified_block_ids) | ambiguous
    report_codes: tuple[ReasonCode, ...] = ()
    if unverified:
        report_codes = (ReasonCode.CONTENT_LOSS,)
    restored_doc.privacy_view = PrivacyViewMetadata(
        view_kind="local_full",
        policy_fingerprint=privacy_view.policy_fingerprint,
        restored=True,
        shareable_external=False,
        mapping_scope=privacy_view.mapping_scope or active.scope,
        origin_kind=privacy_view.origin_kind,
        unverified_block_ids=tuple(sorted(unverified)),
    )
    if audit_sink is not None:
        audit_sink.record(
            job_id=sanitized_doc.job_id,
            event_type="RESTORE",
            policy_fingerprint=privacy_view.policy_fingerprint,
            decision=None,
            reason_codes=report_codes,
        )
    return restored_doc, report


__all__ = [
    "MAPPING_AAD_DOMAIN",
    "MAPPING_FORMAT_VERSION",
    "MAPPING_MAGIC",
    "EncryptedMappingStore",
    "Pseudonymizer",
    "restore_locally",
    "validate_cloud_placeholders",
]
