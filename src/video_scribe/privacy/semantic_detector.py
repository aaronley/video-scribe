"""Deterministic bilingual (CN/EN) PII, credential, protected-mark, and dictionary detector."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from video_scribe.config import PrivacySemanticPolicyConfig
from video_scribe.privacy.models import TextRedactionOp
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    CustomPrivacyDictionary,
    SemanticDetectionContext,
)
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
)

__all__ = [
    "CustomPrivacyDictionary",
    "build_text_redactions",
    "detect_text_findings",
]

_DETECTOR_VERSION = "1.0.0"

_CN_ID_WEIGHTS: tuple[int, ...] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CN_ID_CHECK_CHARS = "10X98765432"

# 1. Credentials (100% recall, SECRET_BODY + CREDENTIAL_DETECTED)
_CREDENTIAL_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "privacy.semantic.cred.pem",
        re.compile(
            r"-----BEGIN\s+(?:[A-Z0-9]+\s+)*PRIVATE\s+KEY-----"
            r"(?:[\s\S]*?-----END\s+(?:[A-Z0-9]+\s+)*PRIVATE\s+KEY-----)?"
        ),
    ),
    (
        "privacy.semantic.cred.openai_anthropic",
        re.compile(
            r"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-|fake-canary-)?[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "privacy.semantic.cred.github",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_])"
        ),
    ),
    (
        "privacy.semantic.cred.aws",
        re.compile(r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])"),
    ),
    (
        "privacy.semantic.cred.jwt",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]+)?(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "privacy.semantic.cred.conn_string",
        re.compile(
            r"\b[a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^\s:@/'\"<>]*:[^\s@/'\"<>]{1,128}@[^\s/'\"<>]+(?:/[^\s'\"<>]*)?"
        ),
    ),
    (
        "privacy.semantic.cred.bearer",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}(?![A-Za-z0-9._~+/=-])"),
    ),
)

# 2. Protected / Classification marks (PROTECTED + PROTECTED_MARK)
_PROTECTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bTOP\s+SECRET\b", re.IGNORECASE),
    re.compile(r"\bINTERNAL\s+ONLY\b", re.IGNORECASE),
    re.compile(r"\bDO\s+NOT\s+DISTRIBUTE\b", re.IGNORECASE),
    re.compile(r"\bALL\s+RIGHTS\s+RESERVED\b", re.IGNORECASE),
    re.compile(r"\bCONFIDENTIAL\b", re.IGNORECASE),
    re.compile(r"\bRESTRICTED\b", re.IGNORECASE),
    re.compile(r"\bPROPRIETARY\b", re.IGNORECASE),
    re.compile(r"\bCOPYRIGHT\b", re.IGNORECASE),
    re.compile(r"\bDRM\b", re.IGNORECASE),
    re.compile(r"©"),
    re.compile(
        r"内部机密|內部機密|受版权保护|受版權保護|版权所有|版權所有"
        r"|严禁外传|嚴禁外傳|禁止外发|禁止外發|仅供内部|僅供內部|绝密|絕密|机密|機密|秘密"
    ),
)

# 3. Structured PII & Internal Identifiers
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-/])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])"
)

_CN_MOBILE_RE = re.compile(
    r"(?<![0-9A-Za-z_.\\])(?:\+?86[-\s]?)?(1[3-9]\d{9})(?![0-9A-Za-z_.])"
)
_INTL_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z_.\\])(?:\+\d{1,3}[-\s.]?\(?\d{2,4}\)?[-\s.]?\d{3,4}[-\s.]?\d{3,4}|\(\d{3}\)\s*\d{3}[-.\s]\d{4})(?![0-9A-Za-z_.])"
)
_LABELED_PHONE_RE = re.compile(
    r"(?:电话|手机|联系电话|Tel|Phone|Mobile)\s*[:：]\s*(\+?\d[\d\s-]{6,16}\d)(?![0-9A-Za-z_.])",
    re.IGNORECASE,
)

_CN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z_.\\])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?![0-9A-Za-z_.])"
)

_EMP_ID_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9_\\])(?:EMP-\d+|CANARY_EMP_\d+)(?![A-Za-z0-9_])"
)
_EMP_ID_LABELED_RE = re.compile(
    r"(?:工号|员工编号|员工工号|Employee\s*ID)\s*[:：#]?\s*([A-Za-z0-9_-]{3,32})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_INTERNAL_URL_RE = re.compile(
    r"https?://(?:"
    r"10(?:\.\d{1,3}){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|192\.168(?:\.\d{1,3}){2}"
    r"|intranet(?:\.[a-z0-9-]+)*"
    r"|(?:[a-z0-9-]+\.)*(?:internal|corp|local|invalid)"
    r")(?::\d{1,5})?(?:/[^\s)\]>'\"`<>]*)?",
    re.IGNORECASE,
)
_INTERNAL_DOMAIN_RE = re.compile(
    r"(?<![@A-Za-z0-9_./\\-])(?:"
    r"intranet\.[a-z0-9-]+(?:\.[a-z0-9-]+)*"
    r"|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|corp|local|invalid)"
    r")(?::\d{1,5})?(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)

_PERSON_LABEL_CN_RE = re.compile(
    r"(?:项目负责人|负责人|联系人|讲师|姓名|作者)\s*[:：]\s*"
    r"([A-Za-z][A-Za-z .'-]{1,40}|[\u4e00-\u9fff·]{2,6})"
    r"(?=$|[\s,，;；。|()\[\]<>\"'])"
)
_PERSON_LABEL_EN_RE = re.compile(
    r"\b(?:Owner|Author|Contact|Presenter)\s*[:：]\s*"
    r"([A-Z][A-Za-z.'-]{1,24}(?:\s+[A-Z][A-Za-z.'-]{1,24}){0,2}|[\u4e00-\u9fff·]{2,6})"
    r"(?=$|[\s,，;；。|()\[\]<>\"'])"
)

_CATEGORY_PRIORITY: dict[MarkCategory, int] = {
    MarkCategory.SECRET_BODY: 100,
    MarkCategory.PROTECTED: 90,
    MarkCategory.CODE_ID: 60,
    MarkCategory.TEXT_ENTITY: 50,
}

def _is_valid_cn_national_id(candidate: str) -> bool:
    if len(candidate) != 18 or not candidate[:17].isdigit():
        return False
    total = sum(int(candidate[i]) * _CN_ID_WEIGHTS[i] for i in range(17))
    expected = _CN_ID_CHECK_CHARS[total % 11]
    return candidate[17].upper() == expected


def _is_inside_latex_command(text: str, start: int) -> bool:
    if start > 0 and text[start - 1] == "\\":
        return True
    return False


def _make_finding(
    *,
    index: int,
    source: SourceRef,
    category: MarkCategory,
    detector_id: str,
    span: tuple[int, int],
    confidence: float = 0.98,
    policy_reason: ReasonCode | None = None,
) -> PrivacyFinding:
    raw = (
        f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|"
        f"{index}|{detector_id}|{span[0]}:{span[1]}"
    )
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return PrivacyFinding(
        finding_id=f"sem_{digest[:12]}_{index:03d}",
        source=source,
        category=category,
        confidence=confidence,
        detector_id=detector_id,
        detector_version=_DETECTOR_VERSION,
        text_span=span,
        policy_reason=policy_reason,
        evidence_ref_id=f"ev_sem_{digest[12:28]}",
    )


def _compile_dictionary_pattern(
    term: str, *, allow_underscore_boundary: bool = False
) -> re.Pattern[str]:
    escaped = re.escape(term)
    if term.isascii():
        if allow_underscore_boundary and len(term) >= 4:
            return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
        return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(escaped)


def _detect_p1_findings(
    text: str,
    *,
    source: SourceRef,
    dictionary: CustomPrivacyDictionary | None = None,
) -> list[PrivacyFinding]:
    """Detect credentials, protected marks, PII, internal IDs, and custom dictionary hits.

    Never writes matched plaintext secret values into returned ``PrivacyFinding`` objects.
    """
    if not text:
        return []

    raw_hits: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]] = []

    def _add_hit(
        start: int,
        end: int,
        category: MarkCategory,
        detector_id: str,
        confidence: float = 0.98,
        reason: ReasonCode | None = None,
    ) -> None:
        if 0 <= start < end <= len(text):
            raw_hits.append((start, end, category, detector_id, confidence, reason))

    # 1. Credentials (SECRET_BODY)
    for detector_id, pattern in _CREDENTIAL_SPECS:
        for match in pattern.finditer(text):
            _add_hit(
                match.start(),
                match.end(),
                MarkCategory.SECRET_BODY,
                detector_id,
                1.0,
                ReasonCode.CREDENTIAL_DETECTED,
            )

    # 2. Protected / Classification marks (PROTECTED)
    for pattern in _PROTECTED_PATTERNS:
        for match in pattern.finditer(text):
            if _is_inside_latex_command(text, match.start()):
                continue
            _add_hit(
                match.start(),
                match.end(),
                MarkCategory.PROTECTED,
                "privacy.semantic.protected_mark",
                0.99,
                ReasonCode.PROTECTED_MARK,
            )

    cred_spans = [
        (h[0], h[1]) for h in raw_hits if h[2] == MarkCategory.SECRET_BODY
    ]

    def _inside_cred(start: int, end: int) -> bool:
        return any(cs <= start and end <= ce for cs, ce in cred_spans)

    # 3. Emails (TEXT_ENTITY)
    for match in _EMAIL_RE.finditer(text):
        if _inside_cred(match.start(), match.end()):
            continue
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.TEXT_ENTITY,
            "privacy.semantic.email",
            0.99,
        )

    # 4. Chinese 18-digit National ID with ISO 7064 MOD 11-2 checksum (TEXT_ENTITY)
    for match in _CN_ID_RE.finditer(text):
        candidate = match.group(1)
        if _is_valid_cn_national_id(candidate):
            _add_hit(
                match.start(1),
                match.end(1),
                MarkCategory.TEXT_ENTITY,
                "privacy.semantic.cn_id",
                0.99,
            )

    # 5. Phone numbers (TEXT_ENTITY)
    for match in _CN_MOBILE_RE.finditer(text):
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.TEXT_ENTITY,
            "privacy.semantic.phone",
            0.97,
        )
    for match in _INTL_PHONE_RE.finditer(text):
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.TEXT_ENTITY,
            "privacy.semantic.phone",
            0.95,
        )
    for match in _LABELED_PHONE_RE.finditer(text):
        _add_hit(
            match.start(1),
            match.end(1),
            MarkCategory.TEXT_ENTITY,
            "privacy.semantic.phone",
            0.96,
        )

    # 6. Employee IDs (CODE_ID)
    for match in _EMP_ID_CODE_RE.finditer(text):
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.CODE_ID,
            "privacy.semantic.emp_id",
            0.99,
        )
    for match in _EMP_ID_LABELED_RE.finditer(text):
        _add_hit(
            match.start(1),
            match.end(1),
            MarkCategory.CODE_ID,
            "privacy.semantic.emp_id",
            0.97,
        )

    # 7. Intranet URLs & private domains (CODE_ID)
    for match in _INTERNAL_URL_RE.finditer(text):
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.CODE_ID,
            "privacy.semantic.internal_url",
            0.98,
        )
    for match in _INTERNAL_DOMAIN_RE.finditer(text):
        _add_hit(
            match.start(),
            match.end(),
            MarkCategory.CODE_ID,
            "privacy.semantic.internal_domain",
            0.95,
        )

    # 8. Labeled CN/EN person names (TEXT_ENTITY)
    for pattern in (_PERSON_LABEL_CN_RE, _PERSON_LABEL_EN_RE):
        for match in pattern.finditer(text):
            _add_hit(
                match.start(1),
                match.end(1),
                MarkCategory.TEXT_ENTITY,
                "privacy.semantic.person_name",
                0.93,
            )

    # 9. Custom privacy dictionary
    if dictionary is not None:
        dict_groups: tuple[tuple[Sequence[str], MarkCategory, str], ...] = (
            (dictionary.company_names, MarkCategory.TEXT_ENTITY, "privacy.semantic.dict.company"),
            (dictionary.person_names, MarkCategory.TEXT_ENTITY, "privacy.semantic.dict.person"),
            (dictionary.project_codes, MarkCategory.CODE_ID, "privacy.semantic.dict.project"),
            (dictionary.internal_domains, MarkCategory.CODE_ID, "privacy.semantic.dict.domain"),
            (dictionary.custom_terms, MarkCategory.TEXT_ENTITY, "privacy.semantic.dict.custom"),
        )
        for terms, category, detector_id in dict_groups:
            allow_underscore = detector_id == "privacy.semantic.dict.project"
            for term in terms:
                pat = _compile_dictionary_pattern(
                    term, allow_underscore_boundary=allow_underscore
                )
                for match in pat.finditer(text):
                    if _is_inside_latex_command(text, match.start()):
                        continue
                    _add_hit(
                        match.start(),
                        match.end(),
                        category,
                        detector_id,
                        0.97,
                    )

    # Deterministic deduplication and ordering
    raw_hits.sort(
        key=lambda item: (
            item[0],
            -item[1],
            -_CATEGORY_PRIORITY.get(item[2], 0),
            item[3],
        )
    )
    deduped: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]] = []
    seen_exact: set[tuple[int, int, MarkCategory, str]] = set()
    for item in raw_hits:
        key = (item[0], item[1], item[2], item[3])
        if key not in seen_exact:
            seen_exact.add(key)
            deduped.append(item)

    return [
        _make_finding(
            index=idx,
            source=source,
            category=cat,
            detector_id=det_id,
            span=(start, end),
            confidence=conf,
            policy_reason=reason,
        )
        for idx, (start, end, cat, det_id, conf, reason) in enumerate(deduped)
    ]


def detect_text_findings(
    text: str,
    *,
    source: SourceRef,
    dictionary: CustomPrivacyDictionary | None = None,
    semantic_policy: PrivacySemanticPolicyConfig | None = None,
) -> list[PrivacyFinding]:
    """Run the deterministic P2 multi-engine detector (100% backward compatible)."""
    if not text:
        return []
    enabled = tuple(semantic_policy.enabled_languages) if semantic_policy else ()
    context = SemanticDetectionContext(
        semantic_policy=semantic_policy,
        dictionary=dictionary,
        enabled_languages=enabled,
        min_confidence_for_auto_redact=(
            semantic_policy.min_confidence_for_auto_redact if semantic_policy else 0.75
        ),
    )
    return CompositeSemanticDetector().detect_text_findings(
        text, source=source, context=context
    )


def _placeholder_for_finding(finding: PrivacyFinding) -> str:
    if finding.category == MarkCategory.SECRET_BODY:
        return "[REDACTED_CREDENTIAL]"
    if finding.category == MarkCategory.PROTECTED:
        return "[REDACTED_PROTECTED]"
    det = finding.detector_id
    if "email" in det:
        return "[REDACTED_EMAIL]"
    if "emp_id" in det:
        return "[REDACTED_EMP_ID]"
    if "phone" in det:
        return "[REDACTED_PHONE]"
    if "cn_id" in det or "national_id" in det:
        return "[REDACTED_ID]"
    if "url" in det or "domain" in det:
        return "[REDACTED_URL]"
    if "person" in det:
        return "[REDACTED_PERSON]"
    if "company" in det:
        return "[REDACTED_COMPANY]"
    if "project" in det:
        return "[REDACTED_PROJECT]"
    if finding.category == MarkCategory.CODE_ID:
        return "[REDACTED_CODE_ID]"
    return "[REDACTED_ENTITY]"


def build_text_redactions(
    text: str,
    findings: Sequence[PrivacyFinding],
) -> list[TextRedactionOp]:
    """Merge overlapping finding spans into deterministic non-overlapping redaction ops."""
    text_len = len(text)
    candidates: list[tuple[int, int, int, MarkCategory, str]] = []
    for finding in findings:
        if finding.text_span is None:
            continue
        start, end = finding.text_span
        if start < 0 or end <= start or end > text_len:
            continue
        prio = _CATEGORY_PRIORITY.get(finding.category, 10)
        candidates.append(
            (start, end, prio, finding.category, _placeholder_for_finding(finding))
        )

    if not candidates:
        return []

    candidates.sort(key=lambda c: (c[0], -(c[1] - c[0]), -c[2], c[4]))
    merged: list[tuple[int, int, int, MarkCategory, str]] = []
    for cand in candidates:
        c_start, c_end, c_prio, c_cat, c_rep = cand
        if not merged:
            merged.append(cand)
            continue
        p_start, p_end, p_prio, p_cat, p_rep = merged[-1]
        if c_start < p_end:
            # Overlapping spans: merge bounds and keep higher-priority classification/placeholder.
            new_start = min(p_start, c_start)
            new_end = max(p_end, c_end)
            if c_prio > p_prio or (c_prio == p_prio and (c_end - c_start) > (p_end - p_start)):
                merged[-1] = (new_start, new_end, c_prio, c_cat, c_rep)
            else:
                merged[-1] = (new_start, new_end, p_prio, p_cat, p_rep)
        else:
            merged.append(cand)

    return [
        TextRedactionOp(start=s, end=e, category=cat, replacement=rep)
        for s, e, _prio, cat, rep in merged
    ]
