"""Cross-process secure key material for Privacy Shield approval MACs (ADR-07).

Priority order:

1. Optional OS ``keyring`` backend (DPAPI / Keychain / SecretService) when installed.
2. An operator-provided restricted key file (``0600``) that must live outside the
   job work directory and outside the ``state.db`` directory.
3. A per-process random in-memory key. Approvals signed with it stop verifying
   after the process exits, which is the required fail-closed behaviour.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import re
import stat
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from video_scribe.privacy._shared import is_link_or_reparse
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
        self._previous_key: bytes | None = None
        self._raw_key_file_path: Path | None = None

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

    @property
    def key_id(self) -> str:
        """Return a stable, non-secret fingerprint of the active key material."""
        return hashlib.sha256(b"vs-key-id-v1:" + self.key_bytes).hexdigest()[:16]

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
        # Anchor the raw absolute path *before* resolving so a symlink/junction in
        # the key file's parent is detected instead of silently followed.
        raw = Path(os.path.abspath(os.path.expanduser(str(path))))
        if is_link_or_reparse(raw):
            raise PrivacyKeystoreError(
                "privacy key file must not be a symlink or reparse point"
            )
        if is_link_or_reparse(raw.parent):
            raise PrivacyKeystoreError(
                "privacy key parent directory must not be a symlink or reparse point"
            )
        self._raw_key_file_path = raw
        resolved = raw.resolve()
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
        self._write_key_file_atomic(path, material)
        return material

    def _write_key_file_atomic(self, path: Path, material: bytes) -> None:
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
        if os.name == "posix":
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise PrivacyKeystoreError(
                    f"privacy key file {path} must not be readable by group/other "
                    f"(mode={oct(mode)}); run chmod 600"
                )
            return
        if os.name == "nt":
            if not _windows_dacl_is_restrictive(path):
                raise PrivacyKeystoreError(
                    f"privacy key file {path} has overly permissive Windows NTFS DACL; "
                    "restrict access to the owner/SYSTEM/Administrators only"
                )

    # ------------------------------------------------------------------ Mapping KEK / DEK
    def derive_mapping_key(self, job_id: str, scope: str, *, salt: bytes) -> bytes:
        """Derive a domain-separated 256-bit AES-GCM key via RFC 5869 HKDF-SHA256."""
        return self.derive_mapping_key_with(self.key_bytes, job_id, scope, salt=salt)

    @staticmethod
    def derive_mapping_key_with(
        raw_key: bytes, job_id: str, scope: str, *, salt: bytes
    ) -> bytes:
        """Derive a mapping key from explicit raw key material using RFC 5869 HKDF-SHA256.

        This shares the exact HKDF implementation used by :meth:`derive_mapping_key`
        so rotation can decrypt with the old key and re-encrypt with the new one.
        """
        if not isinstance(raw_key, (bytes, bytearray)) or len(raw_key) < _KEY_BYTES:
            raise PrivacyKeystoreError("raw key material must be at least 32 bytes")
        clean_job = str(job_id or "").strip()
        clean_scope = str(scope or "").strip()
        if not clean_job or any(ch in clean_job for ch in ("\x00", "\r", "\n")):
            raise PrivacyKeystoreError("job_id must be a non-empty single-line identifier")
        if not clean_scope or any(ch in clean_scope for ch in ("\x00", "\r", "\n")):
            raise PrivacyKeystoreError("scope must be a non-empty single-line identifier")
        if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
            raise PrivacyKeystoreError("salt must be at least 16 random bytes")
        info = encode_length_prefixed("video-scribe:privacy-mapping-v1", clean_job, clean_scope)
        return _hkdf_sha256_32(bytes(raw_key[:_KEY_BYTES]), salt=bytes(salt), info=info)

    def rotate_key(self, *, new_key_material: bytes | None = None) -> tuple[str, bytes]:
        """Replace the active key, returning ``(new_key_id, previous_key_bytes)``.

        Rotation never weakens persistence: file-backed providers rewrite the key
        file atomically and keyring-backed providers rewrite the OS secret. The
        caller is responsible for re-encrypting any dependent mapping store with
        the returned previous key before relying on the new key.
        """
        if new_key_material is None:
            material = os.urandom(_KEY_BYTES)
        else:
            if (
                not isinstance(new_key_material, (bytes, bytearray))
                or len(new_key_material) < _KEY_BYTES
            ):
                raise PrivacyKeystoreError("new key material must be at least 32 bytes")
            material = bytes(new_key_material[:_KEY_BYTES])
        old_key = self.key_bytes
        if self._source == "file":
            if self.key_file_path is None:  # pragma: no cover - defensive invariant
                raise PrivacyKeystoreError("privacy key file path is unavailable")
            raw_path = self._raw_key_file_path or self.key_file_path
            self._validate_key_file_location(raw_path)
            checked_raw = self._raw_key_file_path
            if checked_raw is None:  # pragma: no cover - defensive invariant
                raise PrivacyKeystoreError("privacy key file path is unavailable")
            if is_link_or_reparse(checked_raw.parent):
                raise PrivacyKeystoreError(
                    "privacy key parent directory must not be a symlink or reparse point"
                )
            if is_link_or_reparse(checked_raw):
                raise PrivacyKeystoreError(
                    "privacy key file must not be a symlink or reparse point"
                )
            self._write_key_file_atomic(self.key_file_path, material)
        elif self._source == "keyring":
            try:
                import keyring
            except Exception as exc:
                raise PrivacyKeystoreError("OS keyring backend is unavailable") from exc
            try:
                keyring.set_password(
                    _KEYRING_SERVICE, _KEYRING_USERNAME, material.hex()
                )
            except Exception as exc:
                raise PrivacyKeystoreError("cannot write rotated key to OS keyring") from exc
        self._previous_key = old_key
        self._key = material
        return self.key_id, old_key

    def inspect_key_security(self) -> dict[str, Any]:
        """Return a path-safe, secret-free description of the active key backend."""
        permissions_enforced = self._source == "keyring"
        if self._source == "file" and self.key_file_path is not None:
            try:
                if os.name == "posix":
                    mode = stat.S_IMODE(self.key_file_path.stat().st_mode)
                    permissions_enforced = not bool(mode & 0o077)
                elif os.name == "nt":
                    permissions_enforced = _windows_dacl_is_restrictive(self.key_file_path)
                else:
                    permissions_enforced = False
            except OSError:
                permissions_enforced = False
        return {
            "source": self._source,
            "is_persistent": self._is_persistent,
            "key_id": self.key_id,
            "permissions_enforced": permissions_enforced,
            "platform": os.name,
            "acl_note": (
                "POSIX key files enforce mode 0600; Windows key files enforce and verify "
                "owner-only NTFS DACL (owner/SYSTEM/Administrators; rejecting Everyone/"
                "Users/Authenticated Users), or use OS keyring (DPAPI) when installed. "
                "Does not claim HSM-grade key isolation."
            ),
        }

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


_SDDL_OWNER_RE = re.compile(r"O:(.*?)(?=(?:G:|D:|S:|$))")
_SDDL_DACL_RE = re.compile(r"D:(.*?)(?=(?:S:|$))")
_SDDL_ACE_RE = re.compile(r"\(([^()]+)\)")
_WIN_SAFE_TRUSTEES = frozenset({"SY", "BA", "OW", "CO", "PS"})
_WIN_ALLOW_ACE_TYPES = frozenset({"A", "OA", "XA", "ZA"})


def _windows_sddl_is_restrictive(sddl: str) -> bool:
    """Return True iff a Windows SDDL string grants access only to owner/SY/BA."""
    dacl_match = _SDDL_DACL_RE.search(sddl or "")
    if not dacl_match:
        return False
    dacl_body = dacl_match.group(1)
    if not dacl_body or "NO_ACCESS_CONTROL" in dacl_body:
        return False
    owner_match = _SDDL_OWNER_RE.search(sddl or "")
    owner_sid = owner_match.group(1).strip() if owner_match else ""
    allowed_trustees = set(_WIN_SAFE_TRUSTEES)
    if owner_sid:
        allowed_trustees.add(owner_sid)
    allow_count = 0
    for ace in _SDDL_ACE_RE.findall(dacl_body):
        parts = ace.split(";")
        if len(parts) < 6:
            return False
        ace_type = parts[0].strip().upper()
        trustee = parts[5].strip()
        if ace_type in _WIN_ALLOW_ACE_TYPES:
            allow_count += 1
            if trustee not in allowed_trustees:
                return False
    return allow_count > 0


def _windows_get_sddl(path: Path) -> str:
    if sys.platform != "win32":  # pragma: no cover - Windows only
        return ""
    import ctypes.wintypes as wt

    advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wt.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        ctypes.POINTER(wt.LPWSTR),
        ctypes.POINTER(wt.ULONG),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wt.BOOL

    sd = ctypes.c_void_p()
    sec_info = 0x00000001 | 0x00000004  # OWNER | DACL
    rc = advapi32.GetNamedSecurityInfoW(
        str(path), 1, sec_info, None, None, None, None, ctypes.byref(sd)
    )
    if rc != 0 or not sd.value:
        raise OSError(f"GetNamedSecurityInfoW failed with error {rc}")
    try:
        out = wt.LPWSTR()
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, 1, sec_info, ctypes.byref(out), None
        )
        if not ok or not out.value:
            raise OSError(
                f"ConvertSecurityDescriptorToStringSecurityDescriptorW failed "
                f"with error {ctypes.get_last_error()}"
            )
        try:
            return str(out.value)
        finally:
            kernel32.LocalFree(out)
    finally:
        kernel32.LocalFree(sd)


def _windows_dacl_is_restrictive(path: Path) -> bool:
    if os.name != "nt":  # pragma: no cover - Windows only
        return False
    try:
        sddl = _windows_get_sddl(path)
    except OSError:
        return False
    return _windows_sddl_is_restrictive(sddl)


def _windows_restrict_dacl(path: Path) -> None:
    if sys.platform != "win32":  # pragma: no cover - Windows only
        return
    import ctypes.wintypes as wt

    owner_match = _SDDL_OWNER_RE.search(_windows_get_sddl(path))
    owner_sid = owner_match.group(1).strip() if owner_match else "OW"
    sddl = f"D:P(A;;FA;;;{owner_sid})(A;;FA;;;SY)"

    advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wt.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wt.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wt.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wt.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wt.DWORD

    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sd), None
    ):
        raise OSError(
            f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed "
            f"with error {ctypes.get_last_error()}"
        )
    try:
        dacl_present = wt.BOOL()
        dacl_ptr = ctypes.c_void_p()
        dacl_defaulted = wt.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
            sd,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl_ptr),
            ctypes.byref(dacl_defaulted),
        ) or not dacl_present.value:
            raise OSError("failed to extract DACL from protected security descriptor")
        sec_info = 0x00000004 | 0x80000000  # DACL | PROTECTED_DACL
        rc = advapi32.SetNamedSecurityInfoW(
            str(path), 1, sec_info, None, None, dacl_ptr, None
        )
        if rc != 0:
            raise OSError(f"SetNamedSecurityInfoW failed with error {rc}")
    finally:
        kernel32.LocalFree(sd)


def _restrict_permissions(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            return
        return
    if os.name == "nt":
        try:
            _windows_restrict_dacl(path)
        except OSError:
            return


__all__ = [
    "APPROVAL_MAC_FIELDS",
    "KEY_FILE_ENV_VAR",
    "LocalKeyProvider",
    "canonical_approval_mac_message",
    "encode_length_prefixed",
]
