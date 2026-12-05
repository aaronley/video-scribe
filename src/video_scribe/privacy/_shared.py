"""Leaf-only helpers shared across privacy modules (H1-01).

This module is deliberately dependency-light: it imports only the standard
library and :mod:`video_scribe.schemas.privacy`. Nothing in the privacy package
may import it in a way that creates a cycle, and it never imports network
libraries.

The ``*_optional`` suffix names exist to preserve the exact legacy semantics of
call sites that accepted ``str | None`` and did not normalize aware timestamps
to UTC; callers that require the stricter normalized form use the non-optional
helper.
"""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from video_scribe.schemas.privacy import PrivacyDecision

__all__ = [
    "DECISION_ORDER",
    "count_property_elements",
    "is_link_or_reparse",
    "parse_utc_timestamp",
    "parse_utc_timestamp_optional",
    "tighten_decision",
]

_REPARSE_POINT_ATTRIBUTE = 0x0400

#: Monotonic strictness ordering for privacy decisions; higher wins.
DECISION_ORDER: dict[PrivacyDecision, int] = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}


def tighten_decision(
    current: PrivacyDecision, candidate: PrivacyDecision
) -> PrivacyDecision:
    """Return the stricter of two decisions (order-preserving, never relaxes)."""
    return candidate if DECISION_ORDER[candidate] > DECISION_ORDER[current] else current


def parse_utc_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime.

    Legacy behaviour preserved from ``gateway``/``policy``/``pseudonymizer``/
    ``validator``: surrounding whitespace is stripped, a trailing ``Z`` is
    accepted, and aware inputs are normalized to UTC. Empty or malformed input
    returns ``None`` instead of raising.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_utc_timestamp_optional(value: str | None) -> datetime | None:
    """Parse ``str | None`` preserving the legacy ``batch_privacy`` semantics.

    Unlike :func:`parse_utc_timestamp`, this variant does not strip surrounding
    whitespace, replaces every ``Z`` (not just the suffix), and keeps an aware
    input's original offset instead of converting it to UTC. Only naive inputs
    are tagged as UTC. The sole historical caller compares the result with
    ``datetime.now(UTC)``, for which aware comparison is offset-independent, so
    behaviour is unchanged while the exact original return value is preserved.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def count_property_elements(root: Any) -> int:
    """Count leaf elements that carry non-whitespace text in a docProps tree.

    The caller supplies an already hardened XML root (``parse_hardened_xml``),
    keeping this module free of XML/third-party imports while centralizing the
    counting logic shared by the DOCX and PPTX adapters.
    """
    count = 0
    for element in root.iter():
        if element is root or len(element):
            continue
        if (element.text or "").strip():
            count += 1
    return count


def is_link_or_reparse(path: Path) -> bool:
    """Return ``True`` for a symlink or an NTFS reparse point (e.g. a junction).

    Uses ``os.lstat`` so the link itself is inspected, never its target.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & _REPARSE_POINT_ATTRIBUTE
    )
