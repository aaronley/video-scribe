"""Local subtitle/ASR cue sanitization for Privacy Shield P3 (Track 3C).

The helper runs entirely on the local machine: every cue is scanned by the
deterministic composite semantic detector, findings are re-tagged as
``AUDIO_ENTITY`` (while preserving hard-block / credential / org-rule severity),
and the aggregated decision is evaluated by :class:`PrivacyPolicyEngine`.

When the decision is anything other than ``ALLOW`` the raw cues are *never*
returned: callers receive an empty tuple instead of leaking unsanitized text.
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from video_scribe.privacy.detectors.asr_local import LocalAsrResult
from video_scribe.privacy.models import SubtitleSanitizationResult
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    DetectionEvidence,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
    SupportStatus,
)

AUDIO_REDACTION_LABEL = "[REDACTED_AUDIO_ENTITY]"

# Categories whose original severity must survive the AUDIO_ENTITY re-tag.
_PRESERVED_CATEGORIES = frozenset(
    {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}
)


class _PseudonymizerLike(Protocol):
    def pseudonymize_text(
        self,
        text: str,
        findings: Sequence[PrivacyFinding],
        *,
        preserve_syntax: bool = True,
    ) -> str: ...


def _finding_id(
    job_id: str, source_id: str, cue_index: int, span: tuple[int, int], category: str
) -> str:
    payload = f"{job_id}|{source_id}|{cue_index}|{span[0]}:{span[1]}|{category}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"sub_{digest}"


def _retag_audio_finding(
    finding: PrivacyFinding,
    *,
    job_id: str,
    source_id: str,
    cue_index: int,
) -> PrivacyFinding:
    """Return an AUDIO_ENTITY finding while preserving hard-block severity."""

    category = finding.category
    if category not in _PRESERVED_CATEGORIES:
        if finding.policy_reason != ReasonCode.CREDENTIAL_DETECTED and not (
            finding.detector_id.startswith("privacy.semantic.org_rule.")
        ):
            category = MarkCategory.AUDIO_ENTITY
    if category is finding.category:
        return finding
    span = finding.text_span or (0, 0)
    return finding.model_copy(
        update={
            "category": category,
            "finding_id": _finding_id(
                job_id, source_id, cue_index, span, category.value
            ),
        }
    )


def _cue_text(cue: Any) -> str:
    text = getattr(cue, "text", None)
    if isinstance(text, str):
        return text
    if isinstance(cue, dict) and isinstance(cue.get("text"), str):
        return str(cue["text"])
    return ""


def _replace_cue_text(cue: Any, new_text: str) -> Any:
    if isinstance(cue, type):
        return cue
    if dataclasses.is_dataclass(cue) and hasattr(cue, "text"):
        return dataclasses.replace(cue, text=new_text)  # type: ignore[type-var]
    if isinstance(cue, dict):
        updated = dict(cue)
        updated["text"] = new_text
        return updated
    return cue


def _merge_spans(spans: Iterable[tuple[int, int]], length: int) -> list[tuple[int, int]]:
    normalized: list[tuple[int, int]] = []
    for start, end in spans:
        start = max(0, min(int(start), length))
        end = max(start, min(int(end), length))
        if end > start:
            normalized.append((start, end))
    normalized.sort()
    merged: list[tuple[int, int]] = []
    for start, end in normalized:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _apply_label_redaction(text: str, findings: Sequence[PrivacyFinding]) -> str:
    spans = _merge_spans(
        (finding.text_span for finding in findings if finding.text_span is not None),
        len(text),
    )
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append(AUDIO_REDACTION_LABEL)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def sanitize_subtitle_cues(
    cues: Sequence[Any],
    *,
    privacy_config: Any,
    job_id: str,
    source_id: str,
    source_classification: SourceClassification,
    authorization: AuthorizationRecord | None = None,
    pseudonymizer: _PseudonymizerLike | None = None,
) -> SubtitleSanitizationResult:
    """Scan and sanitize local subtitle/ASR cues before they reach the IR.

    Returns ``cues=()`` for any non-``ALLOW`` decision so raw transcript text can
    never leak downstream. Timestamps and cue identity are preserved verbatim.
    """

    if privacy_config is not None and not bool(
        getattr(privacy_config, "enabled", True)
    ):
        return SubtitleSanitizationResult(
            decision=PrivacyDecision.ALLOW,
            reason_codes=(),
            cues=tuple(cues),
            findings=(),
            redacted_count=0,
        )

    detector = CompositeSemanticDetector()
    semantic = getattr(privacy_config, "semantic", None)
    checks = getattr(privacy_config, "checks", None)
    multilingual = bool(getattr(checks, "multilingual_semantic", True))
    languages = (
        tuple(getattr(semantic, "enabled_languages", ()) or ()) if multilingual else ()
    )
    raw_conf = getattr(semantic, "min_confidence_for_auto_redact", 0.75)
    context = SemanticDetectionContext(
        semantic_policy=semantic,
        dictionary=None,
        enabled_languages=languages,
        multilingual_enabled=multilingual,
        min_confidence_for_auto_redact=float(0.75 if raw_conf is None else raw_conf),
    )

    per_cue_findings: list[list[PrivacyFinding]] = []
    all_findings: list[PrivacyFinding] = []
    for cue_index, cue in enumerate(cues):
        text = _cue_text(cue)
        if not text:
            per_cue_findings.append([])
            continue
        source = SourceRef(
            job_id=job_id,
            source_id=source_id,
            timestamp_ms=_cue_start_ms(cue),
        )
        raw_findings = detector.detect_text_findings(
            text, source=source, context=context
        )
        retagged = [
            _retag_audio_finding(
                finding,
                job_id=job_id,
                source_id=source_id,
                cue_index=cue_index,
            )
            for finding in raw_findings
        ]
        per_cue_findings.append(retagged)
        all_findings.extend(retagged)

    engine = PrivacyPolicyEngine(
        privacy_config if _looks_like_privacy_config(privacy_config) else None
    )
    evaluation = engine.evaluate_findings(
        all_findings,
        source_classification=source_classification,
        authorization=authorization,
        purpose=RequestPurpose.AUDIO_ASR,
        destination_id=None,
    )

    if evaluation.decision != PrivacyDecision.ALLOW:
        return SubtitleSanitizationResult(
            decision=evaluation.decision,
            reason_codes=tuple(evaluation.reason_codes),
            cues=(),
            findings=tuple(all_findings),
            redacted_count=0,
        )

    sanitized_cues: list[Any] = []
    redacted_count = 0
    for cue, cue_findings in zip(cues, per_cue_findings, strict=False):
        text = _cue_text(cue)
        if not cue_findings:
            sanitized_cues.append(cue)
            continue
        if pseudonymizer is not None:
            new_text = pseudonymizer.pseudonymize_text(
                text, cue_findings, preserve_syntax=True
            )
        else:
            new_text = _apply_label_redaction(text, cue_findings)
        if new_text != text:
            redacted_count += 1
        sanitized_cues.append(_replace_cue_text(cue, new_text))

    return SubtitleSanitizationResult(
        decision=PrivacyDecision.ALLOW,
        reason_codes=tuple(evaluation.reason_codes),
        cues=tuple(sanitized_cues),
        findings=tuple(all_findings),
        redacted_count=redacted_count,
    )


@dataclasses.dataclass(frozen=True, slots=True)
class LocalAudioSanitizationResult:
    """Sanitization outcome plus the provenance evidence of the local ASR pass."""

    result: SubtitleSanitizationResult
    evidence: tuple[DetectionEvidence, ...] = ()
    support_status: SupportStatus = SupportStatus.UNAVAILABLE


class _LocalAsrBackendLike(Protocol):
    def transcribe_offline(
        self,
        audio_path: Path | str,
        *,
        job_id: str,
        source_id: str,
        policy_fingerprint: str = ...,
        language: str | None = None,
        beam_size: int = 5,
    ) -> LocalAsrResult: ...


def transcribe_and_sanitize_audio_local(
    audio_path: Path | str,
    *,
    backend: _LocalAsrBackendLike,
    privacy_config: Any,
    job_id: str,
    source_id: str,
    source_classification: SourceClassification,
    authorization: AuthorizationRecord | None = None,
    pseudonymizer: _PseudonymizerLike | None = None,
    language: str | None = None,
) -> LocalAudioSanitizationResult:
    """Run offline ASR and sanitize its cues; fail closed if ASR is unavailable.

    Raw audio is never uploaded and no remote fallback exists.  When the local
    backend is unavailable the transcript is empty and the decision is
    ``BLOCK`` unless the policy explicitly allows raw audio upload (in which
    case the document is still confined to ``LOCAL_ONLY``).
    """

    engine = PrivacyPolicyEngine(
        privacy_config if _looks_like_privacy_config(privacy_config) else None
    )
    asr_result = backend.transcribe_offline(
        audio_path,
        job_id=job_id,
        source_id=source_id,
        policy_fingerprint=engine.policy_fingerprint,
        language=language,
    )

    if asr_result.support_status != SupportStatus.SUPPORTED:
        allow_raw_upload = bool(
            getattr(privacy_config, "allow_raw_audio_upload", False)
        )
        decision = (
            PrivacyDecision.LOCAL_ONLY
            if allow_raw_upload
            else PrivacyDecision.BLOCK
        )
        return LocalAudioSanitizationResult(
            result=SubtitleSanitizationResult(
                decision=decision,
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
                cues=(),
                findings=asr_result.findings,
                redacted_count=0,
            ),
            evidence=asr_result.evidence,
            support_status=asr_result.support_status,
        )

    sanitized = sanitize_subtitle_cues(
        asr_result.cues,
        privacy_config=privacy_config,
        job_id=job_id,
        source_id=source_id,
        source_classification=source_classification,
        authorization=authorization,
        pseudonymizer=pseudonymizer,
    )
    return LocalAudioSanitizationResult(
        result=sanitized,
        evidence=asr_result.evidence,
        support_status=asr_result.support_status,
    )


def _cue_start_ms(cue: Any) -> int | None:
    start = getattr(cue, "start_sec", None)
    if start is None and isinstance(cue, dict):
        start = cue.get("start_sec")
    if start is None:
        return None
    try:
        return max(0, int(float(start) * 1000))
    except (TypeError, ValueError):
        return None


def _looks_like_privacy_config(value: Any) -> bool:
    return value is not None and hasattr(value, "approved_destinations")


__all__ = [
    "AUDIO_REDACTION_LABEL",
    "LocalAudioSanitizationResult",
    "sanitize_subtitle_cues",
    "transcribe_and_sanitize_audio_local",
]
