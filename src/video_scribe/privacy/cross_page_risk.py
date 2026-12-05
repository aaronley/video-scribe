"""Cross-page risk analysis for privacy findings (H3-03).

The analyzer works on already-projected :class:`DocumentBlock` objects and the
findings collected by document adapters.  It never returns raw secret text:
audit records only carry category, page index, and count metadata.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from video_scribe.privacy._shared import tighten_decision
from video_scribe.schemas.document_ir import DocumentBlock
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = [
    "CrossPageRiskReport",
    "analyze_cross_page_risk",
]

_DETECTOR_ID = "privacy.cross_page"
_DETECTOR_VERSION = "1.0.0"
_DEFAULT_FINGERPRINT = "cross-page-risk-v1"
_BOUNDARY_WINDOW = 48
_MIN_REPEAT_PAGES = 3

_API_KEY_RE = re.compile(
    r"(?:AKIA[0-9A-Z]{16}"
    r"|sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{8,}"
    r"|xox[baprs]-[A-Za-z0-9-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:bearer)\s+[A-Za-z0-9._\-]{8,})"
)
_JWT_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CONFIDENTIAL_RE = re.compile(
    r"\b(?:confidential|internal only|do not distribute|trade secret|top secret|"
    r"secret|protected)\b|绝密|机密|受保护|保密|内部",
    re.IGNORECASE,
)

_SPLIT_PATTERNS: tuple[tuple[str, re.Pattern[str], MarkCategory], ...] = (
    ("split_api_key", _API_KEY_RE, MarkCategory.CODE_ID),
    ("split_jwt", _JWT_RE, MarkCategory.CODE_ID),
    ("split_email", _EMAIL_RE, MarkCategory.TEXT_ENTITY),
    ("split_confidential_phrase", _CONFIDENTIAL_RE, MarkCategory.TEXT_ENTITY),
)

_CONTAMINATION_REASONS: dict[MarkCategory, ReasonCode] = {
    MarkCategory.HIDDEN_CONTENT: ReasonCode.RESIDUAL_SENSITIVE_CONTENT,
    MarkCategory.PROTECTED: ReasonCode.PROTECTED_MARK,
    MarkCategory.SECRET_BODY: ReasonCode.SECRET_BODY,
}


@dataclass(frozen=True, slots=True)
class CrossPageRiskReport:
    """Document-level cross-page risk summary with provenance evidence."""

    decision: PrivacyDecision
    reason_codes: tuple[ReasonCode, ...]
    findings: tuple[PrivacyFinding, ...]
    evidence: tuple[DetectionEvidence, ...]
    split_findings: tuple[PrivacyFinding, ...]
    repeated_headers: tuple[str, ...]
    contaminated_pages: tuple[int, ...]
    policy_fingerprint: str
    artifact_sha256: str
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def has_risk(self) -> bool:
        return bool(self.repeated_headers or self.split_findings or self.contaminated_pages)


def _normalize_sha256(value: str) -> str:
    candidate = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", candidate):
        return candidate
    return hashlib.sha256(candidate.encode("utf-8", "replace")).hexdigest()


def _identity(
    blocks: Sequence[DocumentBlock],
    findings: Sequence[PrivacyFinding],
    *,
    job_id: str | None = None,
    source_id: str | None = None,
) -> tuple[str, str]:
    for finding in findings:
        return (
            job_id or finding.source.job_id,
            source_id or finding.source.source_id,
        )
    return job_id or "job_cross_page", source_id or "document_cross_page"


def _finding_id(prefix: str, *parts: object) -> str:
    payload = "|".join(str(part) for part in parts)
    return prefix + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _evidence(
    finding: PrivacyFinding,
    *,
    artifact_sha256: str,
    policy_fingerprint: str,
    reason_codes: tuple[ReasonCode, ...] = (),
    confidence: float | None = None,
) -> DetectionEvidence:
    evidence_id = _finding_id(
        "xp_ev_",
        finding.source.job_id,
        finding.source.source_id,
        finding.source.page_index,
        finding.category.value,
        finding.detector_id,
    )
    return DetectionEvidence(
        evidence_id=evidence_id,
        source_ref=finding.source,
        artifact_sha256=artifact_sha256,
        detector_id=_DETECTOR_ID,
        detector_version=_DETECTOR_VERSION,
        policy_fingerprint=policy_fingerprint,
        mark_category=finding.category,
        support_status=SupportStatus.SUPPORTED,
        observation=ObservationStatus.DETECTED,
        confidence=confidence,
        reason_codes=reason_codes,
    )


def _block_text(block: DocumentBlock) -> str:
    if block.text:
        return block.text
    parts = list(block.table_headers)
    for row in block.table_rows:
        parts.extend(row)
    return "\n".join(part for part in parts if part)


def _split_findings(
    blocks: Sequence[DocumentBlock],
    *,
    job_id: str,
    source_id: str,
) -> list[PrivacyFinding]:
    findings: list[PrivacyFinding] = []
    for index in range(len(blocks) - 1):
        left = _block_text(blocks[index])
        right = _block_text(blocks[index + 1])
        if not left or not right:
            continue
        boundary = min(_BOUNDARY_WINDOW, len(left))
        tail = left[-boundary:]
        head = right[:_BOUNDARY_WINDOW]
        combined = tail + head
        for pattern_name, pattern, category in _SPLIT_PATTERNS:
            for match in pattern.finditer(combined):
                straddles = match.start() < len(tail) < match.end()
                if not straddles:
                    continue
                source = SourceRef(
                    job_id=job_id,
                    source_id=source_id,
                    page_index=index + 1,
                )
                findings.append(
                    PrivacyFinding(
                        finding_id=_finding_id(
                            "xp_", job_id, source_id, index, pattern_name
                        ),
                        source=source,
                        category=category,
                        confidence=0.95,
                        detector_id=_DETECTOR_ID,
                        detector_version=_DETECTOR_VERSION,
                        policy_reason=(
                            ReasonCode.CREDENTIAL_DETECTED
                            if category is MarkCategory.CODE_ID
                            else ReasonCode.RESIDUAL_SENSITIVE_CONTENT
                        ),
                    )
                )
                break
    return findings


def _normalized_line(line: str) -> str:
    normalized = re.sub(
        r"(?i)\bpage\s+\d+(?:\s*(?:of|/)\s*\d+)?", " ", line
    )
    normalized = re.sub(r"第\s*\d+\s*页", " ", normalized)
    normalized = re.sub(r"\b\d+\s*/\s*\d+\b", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip().casefold()


def _candidate_lines(block: DocumentBlock) -> list[str]:
    lines = [line for line in _block_text(block).splitlines() if line.strip()]
    if not lines:
        return []
    candidates = {lines[0], lines[-1]}
    return [line for line in candidates if 4 <= len(line.strip()) <= 120]


def _repeated_header_findings(
    blocks: Sequence[DocumentBlock],
    *,
    job_id: str,
    source_id: str,
) -> tuple[list[PrivacyFinding], tuple[str, ...]]:
    pages_by_line: dict[str, set[int]] = {}
    for page_index, block in enumerate(blocks):
        for line in _candidate_lines(block):
            normalized = _normalized_line(line)
            if not normalized:
                continue
            pages_by_line.setdefault(normalized, set()).add(page_index)

    findings: list[PrivacyFinding] = []
    audit_labels: list[str] = []
    for normalized, pages in pages_by_line.items():
        if len(pages) < _MIN_REPEAT_PAGES:
            continue
        label = "header_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        audit_labels.append(label)
        identity_like = bool(
            _EMAIL_RE.search(normalized) or re.search(r"\b\d{3,}\b", normalized)
        )
        for page_index in sorted(pages):
            findings.append(
                PrivacyFinding(
                    finding_id=_finding_id(
                        "xp_", job_id, source_id, page_index, label, "repeat"
                    ),
                    source=SourceRef(
                        job_id=job_id,
                        source_id=source_id,
                        page_index=page_index,
                    ),
                    category=(
                        MarkCategory.TEXT_ENTITY
                        if identity_like
                        else MarkCategory.VIS_REPEAT
                    ),
                    confidence=0.9,
                    detector_id=_DETECTOR_ID,
                    detector_version=_DETECTOR_VERSION,
                )
            )
    return findings, tuple(sorted(audit_labels))


def _contamination(
    findings: Sequence[PrivacyFinding],
) -> tuple[set[int], list[tuple[PrivacyFinding, ReasonCode]]]:
    pages: set[int] = set()
    flagged: list[tuple[PrivacyFinding, ReasonCode]] = []
    for finding in findings:
        reason = _CONTAMINATION_REASONS.get(finding.category)
        if reason is None:
            continue
        if finding.source.page_index is not None:
            pages.add(finding.source.page_index)
        flagged.append((finding, reason))
    return pages, flagged


def _split_decision(
    split_findings: Sequence[PrivacyFinding],
    repeated: Sequence[PrivacyFinding],
    contamination: Sequence[tuple[PrivacyFinding, ReasonCode]],
) -> tuple[PrivacyDecision, tuple[ReasonCode, ...]]:
    decision = PrivacyDecision.ALLOW
    reasons: list[ReasonCode] = []

    def raise_to(candidate: PrivacyDecision, code: ReasonCode) -> None:
        nonlocal decision
        decision = tighten_decision(decision, candidate)
        if code not in reasons:
            reasons.append(code)

    for finding in split_findings:
        if finding.category is MarkCategory.CODE_ID:
            raise_to(PrivacyDecision.BLOCK, ReasonCode.CREDENTIAL_DETECTED)
        else:
            raise_to(PrivacyDecision.LOCAL_ONLY, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
    for _finding in repeated:
        raise_to(PrivacyDecision.REVIEW, ReasonCode.RESIDUAL_SENSITIVE_CONTENT)
    for _finding, reason in contamination:
        floor = (
            PrivacyDecision.BLOCK
            if reason in {ReasonCode.PROTECTED_MARK, ReasonCode.SECRET_BODY}
            else PrivacyDecision.LOCAL_ONLY
        )
        raise_to(floor, reason)
    return decision, tuple(reasons)


def analyze_cross_page_risk(
    blocks: Iterable[DocumentBlock],
    findings: Iterable[PrivacyFinding],
    *,
    policy_fingerprint: str,
    artifact_sha256: str,
    job_id: str | None = None,
    source_id: str | None = None,
) -> CrossPageRiskReport:
    """Detect split secrets, repeated templates, and contamination floors."""
    block_list = tuple(blocks)
    finding_list = tuple(findings)
    job_id, source_id = _identity(
        block_list, finding_list, job_id=job_id, source_id=source_id
    )
    artifact = _normalize_sha256(artifact_sha256)
    fingerprint = str(policy_fingerprint or "").strip() or _DEFAULT_FINGERPRINT

    splits = _split_findings(block_list, job_id=job_id, source_id=source_id)
    repeats, repeated_labels = _repeated_header_findings(
        block_list, job_id=job_id, source_id=source_id
    )
    contaminated_pages, contamination = _contamination(finding_list)
    decision, reasons = _split_decision(splits, repeats, contamination)

    evidence: list[DetectionEvidence] = [
        _evidence(
            finding,
            artifact_sha256=artifact,
            policy_fingerprint=fingerprint,
            reason_codes=(
                (ReasonCode.CREDENTIAL_DETECTED,)
                if finding.category is MarkCategory.CODE_ID
                else (ReasonCode.RESIDUAL_SENSITIVE_CONTENT,)
            ),
        )
        for finding in splits
    ]
    evidence.extend(
        _evidence(finding, artifact_sha256=artifact, policy_fingerprint=fingerprint)
        for finding in repeats
    )
    evidence.extend(
        _evidence(
            finding,
            artifact_sha256=artifact,
            policy_fingerprint=fingerprint,
            reason_codes=(reason,),
            confidence=finding.confidence,
        )
        for finding, reason in contamination
    )

    metadata = {
        "cross_page_split_count": str(len(splits)),
        "cross_page_repeat_template_count": str(len(repeated_labels)),
        "cross_page_contaminated_page_count": str(len(contaminated_pages)),
    }
    return CrossPageRiskReport(
        decision=decision,
        reason_codes=reasons,
        findings=tuple((*splits, *repeats, *finding_list)),
        evidence=tuple(evidence),
        split_findings=tuple(splits),
        repeated_headers=repeated_labels,
        contaminated_pages=tuple(sorted(contaminated_pages)),
        policy_fingerprint=fingerprint,
        artifact_sha256=artifact,
        metadata=metadata,
    )
