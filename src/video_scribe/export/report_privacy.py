"""Privacy-specific risk-tag helpers shared with the offline inspection report."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from video_scribe.schemas.document_ir import DocumentBlock
from video_scribe.schemas.pipeline import StitchDecisionKind

#: Risk tags in the order the blueprint renders them (privacy tag last).
RISK_TAG_ORDER: tuple[str, ...] = (
    "healed_split",
    "fuzzy_dedup",
    "llm_arbitrated",
    "low_confidence",
    "figure_fallback",
    "empty_provenance",
    "latex_syntax",
    "reading_order",
    "redaction_uncertain",
)
REDACTION_UNCERTAIN_TAG = "redaction_uncertain"
RISK_KINDS = {
    StitchDecisionKind.HEALED_SPLIT,
    StitchDecisionKind.FUZZY_DEDUP,
    StitchDecisionKind.LLM_ARBITRATED,
}
SEAM_RISK_TAGS = {
    StitchDecisionKind.HEALED_SPLIT.value,
    StitchDecisionKind.FUZZY_DEDUP.value,
    StitchDecisionKind.LLM_ARBITRATED.value,
}


def redaction_risk_tags(block: DocumentBlock) -> list[str]:
    """Return the privacy risk tags implied by one merged document block."""
    return [REDACTION_UNCERTAIN_TAG] if block.redaction_uncertain else []


def order_risk_tags(tags: Iterable[str], order: Sequence[str]) -> list[str]:
    """Keep only known tags and render them in the canonical UI order."""
    seen = set(tags)
    ordered = [tag for tag in order if tag in seen]
    ordered.extend(sorted(seen.difference(order)))
    return ordered
