"""Collection-level Privacy Shield helpers for batch merges (Track 3C / P0-5).

All cross-source privacy logic lives here so :mod:`video_scribe.batch_merge`
stays inside its 900-line budget. The helpers are pure, deterministic and never
mutate their inputs.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.document_ir import PrivacyViewMetadata
from video_scribe.schemas.privacy import AuthorizationRecord, PrivacyJobState

_REUSABLE_STATES: frozenset[str] = frozenset(
    {
        PrivacyJobState.COMPLETE.value,
        PrivacyJobState.RESPONSE_COMMITTED.value,
        PrivacyJobState.APPROVED.value,
        PrivacyJobState.CANDIDATE_READY.value,
    }
)
_STRICT_ORIGIN_ORDER = {
    "local_pipeline": 0,
    "cloud_sanitized": 1,
    "untrusted_external_import": 2,
}


def opaque_collection_id(prefix: str, value: str) -> str:
    """Return a stable, non-reversible opaque identifier for ``value``."""

    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:16]}"


def resolve_child_authorization(
    source_authorizations: Mapping[str, AuthorizationRecord] | None,
    item: Any,
    fallback_auth: AuthorizationRecord | None = None,
) -> AuthorizationRecord | None:
    """Return the authorization bound to one child source.

    When a per-source mapping is supplied, an unmatched item never borrows the
    shared fallback authorization (which could silently escalate privileges).
    """

    if source_authorizations is None:
        return fallback_auth
    candidates = (
        getattr(item, "item_id", None),
        getattr(item, "rel_path", None),
        getattr(item, "child_job_id", None),
    )
    for key in candidates:
        if key is None:
            continue
        auth = source_authorizations.get(str(key))
        if auth is not None:
            return auth
    return None


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def is_child_privacy_reuse_valid(
    child_dir: Path,
    child_job_id: str,
    effective_privacy: PrivacyConfig,
    expected_auth: AuthorizationRecord | None,
) -> bool:
    """True only when a cached child result is safe to reuse under the current policy."""

    if effective_privacy is None or not bool(getattr(effective_privacy, "enabled", False)):
        return True
    if expected_auth is None:
        return False
    job_dir = Path(child_dir)
    if not (job_dir / "state.db").is_file():
        return False
    try:
        from video_scribe.state.store import JobStore

        store = JobStore(job_dir)
        job = store.load_privacy_job(child_job_id)
        if job is None:
            return False
        if str(job.get("state")) not in _REUSABLE_STATES:
            return False
        fingerprint = PrivacyPolicyEngine(effective_privacy).policy_fingerprint
        if str(job.get("policy_fingerprint")) != fingerprint:
            return False
        record = store.load_privacy_authorization(expected_auth.authorization_id)
        if record is None:
            return False
        if record.revoked_at_utc:
            return False
        expires = _parse_utc(record.expires_at_utc)
        if expires is None or expires <= datetime.now(UTC):
            return False
        return True
    except Exception:
        return False


def merge_collection_privacy_views(
    entries: Sequence[Any],
    *,
    global_block_id_map: Mapping[tuple[int, str], str] | None = None,
    final_blocks: Sequence[Any] = (),
) -> PrivacyViewMetadata | None:
    """Merge child privacy views using the strictest possible policy."""

    id_map = global_block_id_map or {}
    views = [entry.document.privacy_view for entry in entries]
    present = [view for view in views if view is not None]
    if not present:
        return None

    any_missing = len(present) != len(views)
    any_local_full = any(view.view_kind == "local_full" for view in present)
    any_restored = any(view.restored for view in present)

    if any_missing or any_local_full or any_restored:
        view_kind = "local_full"
        shareable_external = False
    else:
        view_kind = "sanitized"
        shareable_external = all(view.shareable_external for view in present)

    restored = any_restored

    origin_kind = "local_pipeline"
    for view in present:
        if _STRICT_ORIGIN_ORDER.get(view.origin_kind, 0) > _STRICT_ORIGIN_ORDER.get(
            origin_kind, 0
        ):
            origin_kind = view.origin_kind
    if origin_kind == "untrusted_external_import":
        shareable_external = False

    prefixes = [
        view.mapping_scope for view in present if view.mapping_scope is not None
    ]
    mapping_scope: str | None = None
    if len(prefixes) == len(present) and prefixes:
        unique = set(prefixes)
        if len(unique) == 1:
            candidate = next(iter(unique))
            if candidate.startswith("collection:"):
                mapping_scope = candidate

    unverified: list[str] = []
    for source_idx, view in enumerate(views):
        if view is None:
            continue
        for local_id in view.unverified_block_ids:
            gid = id_map.get((source_idx, local_id))
            if gid and gid not in unverified:
                unverified.append(gid)
    for block in final_blocks:
        if bool(getattr(block, "redaction_uncertain", False)):
            block_id = getattr(block, "block_id", None)
            if block_id and block_id not in unverified:
                unverified.append(str(block_id))

    fingerprints = {view.policy_fingerprint for view in present}
    fingerprint = present[0].policy_fingerprint
    if len(fingerprints) > 1:
        joined = "|".join(sorted(fingerprints))
        fingerprint = f"agg_{hashlib.sha256(joined.encode('utf-8')).hexdigest()}"

    return PrivacyViewMetadata(
        view_kind=view_kind,  # type: ignore[arg-type]
        policy_fingerprint=fingerprint,
        restored=restored,
        shareable_external=shareable_external,
        mapping_scope=mapping_scope,
        origin_kind=origin_kind,  # type: ignore[arg-type]
        unverified_block_ids=tuple(unverified),
    )


def _replacement_map(
    entries: Sequence[Any],
    root_dir: Path | str | None,
) -> dict[str, str]:
    replacements: dict[str, str] = {}
    if root_dir is not None:
        raw_root = str(root_dir)
        replacements[raw_root] = opaque_collection_id("root", raw_root)
    for index, entry in enumerate(entries):
        item = getattr(entry, "item", entry)
        pairs = (
            ("chapter", getattr(item, "chapter_title", None)),
            ("rel", getattr(item, "rel_path", None)),
            ("src", getattr(item, "source_path", None)),
            ("child", getattr(item, "child_job_id", None)),
            ("item", getattr(item, "item_id", None)),
        )
        for prefix, value in pairs:
            if not value:
                continue
            raw = str(value)
            replacements.setdefault(
                raw, opaque_collection_id(f"{prefix}{index + 1:03d}", raw)
            )
    return replacements


def _scrub_text(text: str, replacements: Mapping[str, str]) -> str:
    for raw in sorted(replacements, key=len, reverse=True):
        if raw and raw in text:
            text = text.replace(raw, replacements[raw])
    return text


def sanitize_collection_warnings(
    warnings: Sequence[str],
    entries: Sequence[Any],
    *,
    root_dir: Path | str | None = None,
) -> list[str]:
    """Scrub paths, chapter titles and raw child job ids from collection warnings."""

    replacements = _replacement_map(entries, root_dir)
    return [_scrub_text(str(item), replacements) for item in warnings]


def sanitize_collection_provenance_and_warnings(
    provenance: Mapping[str, Any],
    warnings: Sequence[str],
    entries: Sequence[Any],
    *,
    root_dir: Path | str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Return an opaque provenance copy plus scrubbed collection warnings."""

    replacements = _replacement_map(entries, root_dir)

    def _scrub_value(value: Any, *, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {k: _scrub_value(v, key=str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [_scrub_value(v, key=key) for v in value]
        if isinstance(value, str):
            if key in {"global_block_id", "block_id", "schema_version"}:
                return value
            return _scrub_text(value, replacements)
        return value

    sanitized = copy.deepcopy(dict(provenance))
    sanitized = _scrub_value(sanitized)
    scrubbed_warnings = [
        _scrub_text(str(item), replacements) for item in warnings
    ]
    return sanitized, scrubbed_warnings


__all__ = [
    "is_child_privacy_reuse_valid",
    "merge_collection_privacy_views",
    "opaque_collection_id",
    "resolve_child_authorization",
    "sanitize_collection_provenance_and_warnings",
    "sanitize_collection_warnings",
]
