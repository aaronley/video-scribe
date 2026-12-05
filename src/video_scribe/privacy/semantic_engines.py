"""Deterministic multi-engine semantic detection (PR-008 / Rev2.1 §2.3).

All engines are pure, offline, and zero-network. They operate on a shared
:class:`NormalizedTextView` so that zero-width/NFKC evasions are detected while
reported spans always point at the exact original codepoint range.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Protocol

from video_scribe.config import CustomSemanticRuleConfig, PrivacySemanticPolicyConfig
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import MarkCategory, PrivacyFinding, ReasonCode, SourceRef

__all__ = [
    "CompositeSemanticDetector",
    "CustomPrivacyDictionary",
    "MultilingualProtectedAndEntityEngine",
    "NormalizedTextView",
    "OcrDeepTextFusionEngine",
    "OrgCustomPolicyEngine",
    "RuleCredentialAndPiiEngine",
    "SemanticDetectionContext",
    "SemanticDetectorEngine",
    "normalize_text_for_detection",
]

_ENGINE_VERSION = "2.0.0"
_MAX_CHUNK_CHARS = 65536
_CHUNK_OVERLAP = 512
_DICT_COMPANY = "privacy.semantic.dict.company"
_DICT_PERSON = "privacy.semantic.dict.person"
_DICT_PROJECT = "privacy.semantic.dict.project"
_DICT_DOMAIN = "privacy.semantic.dict.domain"
_DICT_CUSTOM = "privacy.semantic.dict.custom"
_HIGH_RISK_MARKS = frozenset({MarkCategory.SECRET_BODY, MarkCategory.PROTECTED})
_LOW_CONFIDENCE_REASONS = frozenset(
    {
        ReasonCode.LOW_CONFIDENCE,
        ReasonCode.CONTENT_LOSS,
        ReasonCode.DETECTOR_UNAVAILABLE,
        ReasonCode.UNSUPPORTED_FORMAT,
    }
)


# --------------------------------------------------------------------------- normalization
@dataclass(frozen=True, slots=True)
class NormalizedTextView:
    """Original text plus a per-character NFKC/zero-width-free view and span map."""

    original: str
    normalized: str
    starts: tuple[int, ...]
    ends: tuple[int, ...]

    @property
    def text(self) -> str:
        return self.normalized

    def map_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        if not self.starts:
            return (0, 0)
        limit = len(self.starts)
        start = min(max(0, norm_start), limit)
        end = min(max(start, norm_end), limit)
        if start == end:
            pos = self.starts[start] if start < limit else len(self.original)
            return (pos, pos)
        return (min(self.starts[start:end]), max(self.ends[start:end]))


def normalize_text_for_detection(text: str) -> NormalizedTextView:
    """Build an NFKC per-codepoint view with Cf controls removed and exact span mapping."""
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for index, ch in enumerate(text):
        if unicodedata.category(ch) == "Cf":
            continue
        for out in unicodedata.normalize("NFKC", ch):
            chars.append(out)
            starts.append(index)
            ends.append(index + 1)
    return NormalizedTextView(
        original=text,
        normalized="".join(chars),
        starts=tuple(starts),
        ends=tuple(ends),
    )


# --------------------------------------------------------------------------- dictionary / context
@dataclass(frozen=True)
class CustomPrivacyDictionary:
    """User-configured custom sensitive terms for local semantic detection."""

    company_names: Sequence[str] = ()
    person_names: Sequence[str] = ()
    project_codes: Sequence[str] = ()
    internal_domains: Sequence[str] = ()
    custom_terms: Sequence[str] = ()

    def __post_init__(self) -> None:
        for attr in (
            "company_names",
            "person_names",
            "project_codes",
            "internal_domains",
            "custom_terms",
        ):
            raw = getattr(self, attr)
            cleaned = tuple(dict.fromkeys(str(v).strip() for v in raw if str(v).strip()))
            object.__setattr__(self, attr, cleaned)


@dataclass(slots=True)
class SemanticDetectionContext:
    semantic_policy: PrivacySemanticPolicyConfig | None = None
    dictionary: CustomPrivacyDictionary | None = None
    enabled_languages: tuple[str, ...] = ()
    multilingual_enabled: bool = True
    min_confidence_for_auto_redact: float = 0.75
    max_chunk_chars: int = _MAX_CHUNK_CHARS


class SemanticDetectorEngine(Protocol):
    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]: ...


# --------------------------------------------------------------------------- shared helpers
def _finding(
    *,
    index: int,
    source: SourceRef,
    category: MarkCategory,
    detector_id: str,
    span: tuple[int, int],
    confidence: float | None = 0.98,
    policy_reason: ReasonCode | None = None,
    bbox_norm: NormBBox | None = None,
) -> PrivacyFinding:
    raw = (
        f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|"
        f"{index}|{detector_id}|{span[0]}:{span[1]}|{category.value}"
    )
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return PrivacyFinding(
        finding_id=f"sem2_{digest[:12]}_{index:03d}",
        source=source,
        category=category,
        confidence=confidence,
        detector_id=detector_id,
        detector_version=_ENGINE_VERSION,
        bbox_norm=bbox_norm,
        text_span=span,
        policy_reason=policy_reason,
        evidence_ref_id=f"ev_sem2_{digest[12:28]}",
    )


def _dictionary_pattern(
    term: str, *, allow_underscore_boundary: bool = False
) -> re.Pattern[str]:
    escaped = re.escape(term)
    if term.isascii():
        if allow_underscore_boundary and len(term) >= 4:
            return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
        return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(escaped)


def _space_tolerant_pattern(term: str, *, ignore_case: bool) -> re.Pattern[str]:
    """Match a term even when an attacker spaces out every character."""
    compact = "".join(term.split())
    if not compact:
        return re.compile(r"(?!x)x")
    body = r"\s*".join(re.escape(ch) for ch in compact)
    prefix = r"(?<![A-Za-z0-9_])" if compact.isascii() else ""
    suffix = r"(?![A-Za-z0-9_])" if compact.isascii() else ""
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(f"{prefix}{body}{suffix}", flags)


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    total = len(value)
    return -sum((count / total) * math.log2(count / total) for count in Counter(value).values())


def _luhn_ok(digits: str) -> bool:
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, ch in enumerate(reversed(digits)):
        value = int(ch)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _iban_ok(candidate: str) -> bool:
    rearranged = candidate[4:] + candidate[:4]
    digits: list[str] = []
    for ch in rearranged:
        if ch.isdigit():
            digits.append(ch)
        elif ch.isalpha():
            digits.append(str(ord(ch) - ord("A") + 10))
        else:
            return False
    if not digits:
        return False
    remainder = 0
    for digit in "".join(digits):
        remainder = (remainder * 10 + int(digit)) % 97
    return remainder == 1


def _union_bbox(boxes: Sequence[NormBBox]) -> NormBBox:
    x1 = min(box.x1 for box in boxes)
    y1 = min(box.y1 for box in boxes)
    x2 = max(box.x2 for box in boxes)
    y2 = max(box.y2 for box in boxes)
    x2 = max(x2, min(1.0, x1 + 1e-6))
    y2 = max(y2, min(1.0, y1 + 1e-6))
    return NormBBox(x1=x1, y1=y1, x2=x2, y2=y2)


# --------------------------------------------------------------------------- multilingual marks
_ENGLISH_MARKS = (
    "STRICTLY CONFIDENTIAL", "CONFIDENTIAL", "INTERNAL ONLY", "DO NOT DISTRIBUTE",
    "ALL RIGHTS RESERVED", "PROPRIETARY", "RESTRICTED", "COPYRIGHT", "TOP SECRET",
)
_CHINESE_MARKS = (
    "社外秘", "極秘", "机密", "机 密", "機密", "取扱注意", "関係者外秘", "複製禁止", "著作権",
    "内部机密", "內部機密", "受版权保护", "受版權保護", "版权所有", "版權所有", "严禁外传",
    "嚴禁外傳", "禁止外发", "禁止外發", "仅供内部", "僅供內部", "绝密", "絕密", "秘密",
)
_JAPANESE_MARKS = ("社外秘", "極秘", "機密", "取扱注意", "関係者外秘", "複製禁止", "著作権")
_KOREAN_MARKS = ("대외비", "기밀", "극비", "비밀", "복제금지", "저작권")
_GERMAN_MARKS = (
    "streng geheim", "vertraulich", "geheim", "nur für den internen gebrauch", "urheberrecht",
)
_FRENCH_MARKS = (
    "strictement confidentiel", "confidentiel", "diffusion restreinte", "usage interne",
    "droits d'auteur",
)
_SPANISH_MARKS = (
    "estrictamente confidencial", "confidencial", "uso interno", "prohibida su distribución",
    "derechos de autor",
)

_MARK_GROUPS: dict[str, tuple[str, ...]] = {
    "en": tuple(dict.fromkeys(_ENGLISH_MARKS)),
    "zh": tuple(dict.fromkeys(_CHINESE_MARKS)),
    "ja": tuple(dict.fromkeys(_JAPANESE_MARKS)),
    "ko": tuple(dict.fromkeys(_KOREAN_MARKS)),
    "de": tuple(dict.fromkeys(_GERMAN_MARKS)),
    "fr": tuple(dict.fromkeys(_FRENCH_MARKS)),
    "es": tuple(dict.fromkeys(_SPANISH_MARKS)),
}

MULTILINGUAL_PROTECTED_TERMS: tuple[str, ...] = tuple(
    dict.fromkeys(term for terms in _MARK_GROUPS.values() for term in terms)
)
_MARK_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _space_tolerant_pattern(term, ignore_case=term.isascii())
    for term in MULTILINGUAL_PROTECTED_TERMS
)

_PERSON_LABELS = r"(?:担当者|氏名|담당자|성명|Verantwortlich|Responsable|Contacto)"
_PHONE_LABELS = r"(?:電話|전화)"
_EMP_LABELS = r"(?:社員番号|사번|Mitarbeiternummer)"
_MULTILINGUAL_PERSON_RE = re.compile(
    rf"{_PERSON_LABELS}\s*[:：]?\s*"
    r"([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ .'-]{1,40}|[\u4e00-\u9fff·]{2,6}|[\uac00-\ud7af]{2,6})"
)
_MULTILINGUAL_PHONE_RE = re.compile(
    rf"{_PHONE_LABELS}\s*[:：]?\s*(\+?\d[\d\s-]{{6,16}}\d)(?![0-9A-Za-z_.])"
)
_MULTILINGUAL_EMP_RE = re.compile(
    rf"{_EMP_LABELS}\s*[:：]?\s*([A-Za-z0-9_-]{{3,32}})(?![A-Za-z0-9_-])"
)


def iter_multilingual_mark_matches(text: str) -> Iterator[tuple[int, int]]:
    """Yield protected-mark spans; used by both the engine and the validator."""
    for pattern in _MARK_PATTERNS:
        for match in pattern.finditer(text):
            yield match.start(), match.end()


class MultilingualProtectedAndEntityEngine:
    """Seven-language protected marks, spaced-out evasion, and labeled PII."""

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        if not context.multilingual_enabled:
            return []
        enabled = context.enabled_languages or tuple(_MARK_GROUPS)
        text = view.normalized
        hits: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]] = []

        terms: list[str] = []
        for language in enabled:
            terms.extend(_MARK_GROUPS.get(language, ()))
        seen_terms: set[str] = set()
        for term in terms:
            if term in seen_terms:
                continue
            seen_terms.add(term)
            pattern = _space_tolerant_pattern(term, ignore_case=term.isascii())
            for match in pattern.finditer(text):
                hits.append(
                    (
                        match.start(),
                        match.end(),
                        MarkCategory.PROTECTED,
                        "privacy.semantic.ml.protected_mark",
                        0.97,
                        ReasonCode.PROTECTED_MARK,
                    )
                )

        for pattern, category, detector_id, confidence in (
            (_MULTILINGUAL_PERSON_RE, MarkCategory.TEXT_ENTITY, "privacy.semantic.ml.person", 0.93),
            (_MULTILINGUAL_PHONE_RE, MarkCategory.TEXT_ENTITY, "privacy.semantic.ml.phone", 0.95),
            (_MULTILINGUAL_EMP_RE, MarkCategory.CODE_ID, "privacy.semantic.ml.emp_id", 0.95),
        ):
            for match in pattern.finditer(text):
                hits.append(
                    (
                        match.start(1),
                        match.end(1),
                        category,
                        detector_id,
                        confidence,
                        None,
                    )
                )

        findings: list[PrivacyFinding] = []
        for index, (start, end, category, detector_id, confidence, reason) in enumerate(hits):
            span = view.map_span(start, end)
            findings.append(
                _finding(
                    index=index,
                    source=source,
                    category=category,
                    detector_id=detector_id,
                    span=span,
                    confidence=confidence,
                    policy_reason=reason,
                )
            )
        return findings


# --------------------------------------------------------------------------- credentials / PII
EXTRA_CREDENTIAL_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "privacy.semantic.cred.stripe",
        re.compile(r"(?<![A-Za-z0-9_])(?:sk|rk)_live_[A-Za-z0-9]{16,}(?![A-Za-z0-9_])"),
    ),
    (
        "privacy.semantic.cred.slack",
        re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9_-])"),
    ),
    (
        "privacy.semantic.cred.gitlab",
        re.compile(r"(?<![A-Za-z0-9_])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    ),
    (
        "privacy.semantic.cred.google_api",
        re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),
    ),
    (
        "privacy.semantic.cred.azure_account_key",
        re.compile(r"(?i)\bAccountKey\s*=\s*[A-Za-z0-9+/=]{20,}"),
    ),
)
_HIGH_ENTROPY_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?token)\b"
    r"\s*[:=]\s*[\"']?([A-Za-z0-9._+/=-]{20,})"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)\d(?:[ -]?\d){11,24}(?!\d)")
_CARD_CONTEXT_RE = re.compile(
    r"(?i)\b(?:card|credit|debit|visa|mastercard|amex|card\s*number|卡号|银行卡)\b"
)
_IBAN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2}\d{2}[A-Z0-9]{11,30})(?![A-Za-z0-9])")

_SPACED_SINGLE_LOCAL = (
    r"(?:[A-Za-z0-9_%+-](?![A-Za-z0-9_%+-])[ \t]+)+[A-Za-z0-9_%+-](?![A-Za-z0-9_%+-])"
)
_SPACED_LOCAL_RE = re.compile(
    rf"(?<![A-Za-z0-9_%+-])(?:{_SPACED_SINGLE_LOCAL}|[A-Za-z0-9_%+-]+)"
    rf"(?:[ \t]*\.[ \t]*(?:{_SPACED_SINGLE_LOCAL}|[A-Za-z0-9_%+-]+))*$"
)
_SPACED_SINGLE_HOST = r"(?:[A-Za-z0-9-](?![A-Za-z0-9-])[ \t]+)+[A-Za-z0-9-](?![A-Za-z0-9-])"
_SPACED_SINGLE_TLD = r"(?:[A-Za-z](?![A-Za-z0-9])[ \t]+){1,11}[A-Za-z](?![A-Za-z0-9])"
_SPACED_DOMAIN_RE = re.compile(
    rf"^(?:(?:{_SPACED_SINGLE_HOST}|[A-Za-z0-9-]+)[ \t]*\.[ \t]*)+"
    rf"(?:{_SPACED_SINGLE_TLD}|[A-Za-z]{{2,12}}(?![A-Za-z0-9]))"
)
_COMPACT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}$")

_SPACED_TOKEN_BODY = (
    r"[ \t]*(?:(?:[A-Za-z0-9_-](?![A-Za-z0-9_-])[ \t]+)*"
    r"[A-Za-z0-9_-](?![A-Za-z0-9_-])|[A-Za-z0-9_-]+)"
)
_SPACED_CRED_SPECS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    (
        "privacy.semantic.cred.spaced_openai",
        re.compile(
            r"(?<![A-Za-z0-9_-])"
            r"s[ \t]*k[ \t]*-[ \t]*"
            r"(?:(?:p[ \t]*r[ \t]*o[ \t]*j|a[ \t]*n[ \t]*t)[ \t]*-[ \t]*)?"
            + _SPACED_TOKEN_BODY
        ),
        11,
    ),
    (
        "privacy.semantic.cred.spaced_stripe",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:s|r)[ \t]*k[ \t]*_[ \t]*l[ \t]*i[ \t]*v[ \t]*e[ \t]*_"
            + _SPACED_TOKEN_BODY
        ),
        20,
    ),
    (
        "privacy.semantic.cred.spaced_github",
        re.compile(
            r"(?<![A-Za-z0-9_])"
            r"(?:g[ \t]*h[ \t]*[pousr][ \t]*_|"
            r"g[ \t]*i[ \t]*t[ \t]*h[ \t]*u[ \t]*b[ \t]*_[ \t]*p[ \t]*a[ \t]*t[ \t]*_)"
            + _SPACED_TOKEN_BODY
        ),
        20,
    ),
    (
        "privacy.semantic.cred.spaced_aws",
        re.compile(
            r"(?<![A-Za-z0-9_])A[ \t]*[KS][ \t]*I[ \t]*A"
            r"[ \t]*(?:(?:[0-9A-Z](?![0-9A-Z])[ \t]+)*[0-9A-Z](?![0-9A-Z])|[0-9A-Z]{16})"
        ),
        20,
    ),
    (
        "privacy.semantic.cred.spaced_slack",
        re.compile(
            r"(?<![A-Za-z0-9_])x[ \t]*o[ \t]*x[ \t]*[baprs][ \t]*-" + _SPACED_TOKEN_BODY
        ),
        15,
    ),
    (
        "privacy.semantic.cred.spaced_gitlab",
        re.compile(
            r"(?<![A-Za-z0-9_])g[ \t]*l[ \t]*p[ \t]*a[ \t]*t[ \t]*-" + _SPACED_TOKEN_BODY
        ),
        22,
    ),
    (
        "privacy.semantic.cred.spaced_google_api",
        re.compile(r"(?<![A-Za-z0-9_])A[ \t]*I[ \t]*z[ \t]*a" + _SPACED_TOKEN_BODY),
        34,
    ),
)

_SPACED_INTERNAL_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_])h[ \t]*t[ \t]*t[ \t]*p(?:[ \t]*s)?[ \t]*:[ \t]*/[ \t]*/[ \t]*"
    r"(?:[A-Za-z0-9._:/-](?![A-Za-z0-9._:/-])|[A-Za-z0-9._:/-]+)"
    r"(?:[ \t]*(?:[A-Za-z0-9._:/-](?![A-Za-z0-9._:/-])|[./:-][ \t]*[A-Za-z0-9._:/-]+))+",
    re.IGNORECASE,
)
_SPACED_INTERNAL_URL_STRICT_RE = re.compile(
    r"^https?://(?:"
    r"10(?:\.\d{1,3}){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|192\.168(?:\.\d{1,3}){2}"
    r"|intranet(?:\.[a-z0-9-]+)*"
    r"|(?:[a-z0-9-]+\.)*(?:internal|corp|local|invalid)"
    r")(?::\d{1,5})?(?:/[^\s)\]>'\"`<>]*)?$",
    re.IGNORECASE,
)
_SPACED_INTERNAL_DOMAIN_RE = re.compile(
    r"(?<![@A-Za-z0-9_./\\-])"
    r"(?:(?:[A-Za-z0-9-](?![A-Za-z0-9-])[ \t]+)*[A-Za-z0-9-]+[ \t]*\.[ \t]*)+"
    r"(?:i[ \t]*n[ \t]*t[ \t]*e[ \t]*r[ \t]*n[ \t]*a[ \t]*l|"
    r"c[ \t]*o[ \t]*r[ \t]*p|"
    r"l[ \t]*o[ \t]*c[ \t]*a[ \t]*l|"
    r"i[ \t]*n[ \t]*v[ \t]*a[ \t]*l[ \t]*i[ \t]*d)"
    r"(?![A-Za-z0-9_-]|[ \t]*\.[ \t]*[A-Za-z0-9_-])",
    re.IGNORECASE,
)


def _iter_spaced_email_spans(text: str) -> Iterator[tuple[int, int]]:
    """Find space-obfuscated email addresses without false positives on prose."""
    if "@" not in text:
        return
    for at_match in re.finditer(r"[ \t]*@[ \t]*", text):
        at_start, at_end = at_match.start(), at_match.end()
        line_start = max(text.rfind("\n", 0, at_start) + 1, at_start - 160)
        line_end_nl = text.find("\n", at_end)
        line_end = min(line_end_nl if line_end_nl != -1 else len(text), at_end + 160)
        left = text[line_start:at_start]
        right = text[at_end:line_end]
        left_m = _SPACED_LOCAL_RE.search(left)
        right_m = _SPACED_DOMAIN_RE.match(right)
        if left_m is None or right_m is None:
            continue
        span_start = line_start + left_m.start()
        span_end = at_end + right_m.end()
        raw = text[span_start:span_end]
        if " " not in raw and "\t" not in raw:
            continue
        compact = re.sub(r"[ \t]+", "", raw)
        if _COMPACT_EMAIL_RE.fullmatch(compact):
            yield span_start, span_end


def _append_spaced_obfuscation_hits(
    text: str,
    extra: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]],
) -> None:
    """Append findings for space-obfuscated emails, internal URLs/domains, and secrets."""
    for start, end in _iter_spaced_email_spans(text):
        extra.append(
            (
                start,
                end,
                MarkCategory.TEXT_ENTITY,
                "privacy.semantic.email.spaced",
                0.96,
                None,
            )
        )

    for detector_id, pattern, min_compact_len in _SPACED_CRED_SPECS:
        for match in pattern.finditer(text):
            raw = match.group(0)
            if " " not in raw and "\t" not in raw:
                continue
            compact = re.sub(r"[ \t]+", "", raw)
            if len(compact) >= min_compact_len:
                extra.append(
                    (
                        match.start(),
                        match.end(),
                        MarkCategory.SECRET_BODY,
                        detector_id,
                        0.98,
                        ReasonCode.CREDENTIAL_DETECTED,
                    )
                )

    if ":" in text and "/" in text:
        for match in _SPACED_INTERNAL_URL_RE.finditer(text):
            raw = match.group(0)
            if " " not in raw and "\t" not in raw:
                continue
            compact = re.sub(r"[ \t]+", "", raw)
            if _SPACED_INTERNAL_URL_STRICT_RE.fullmatch(compact):
                extra.append(
                    (
                        match.start(),
                        match.end(),
                        MarkCategory.CODE_ID,
                        "privacy.semantic.internal_url.spaced",
                        0.96,
                        None,
                    )
                )

    if "." in text:
        for match in _SPACED_INTERNAL_DOMAIN_RE.finditer(text):
            raw = match.group(0)
            if " " not in raw and "\t" not in raw:
                continue
            extra.append(
                (
                    match.start(),
                    match.end(),
                    MarkCategory.CODE_ID,
                    "privacy.semantic.internal_domain.spaced",
                    0.94,
                    None,
                )
            )


class RuleCredentialAndPiiEngine:
    """All P1 credential/PII rules plus expanded credential and numeric checks."""

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        # Lazy import keeps semantic_detector's public module free of an import cycle.
        from video_scribe.privacy.semantic_detector import _detect_p1_findings

        findings: list[PrivacyFinding] = []
        remap = view.normalized != view.original
        for _index, finding in enumerate(
            _detect_p1_findings(view.normalized, source=source)
        ):
            if remap and finding.text_span is not None:
                span = view.map_span(*finding.text_span)
                finding = finding.model_copy(update={"text_span": span})
            findings.append(finding)

        extra: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]] = []
        text = view.normalized
        for detector_id, pattern in EXTRA_CREDENTIAL_SPECS:
            for match in pattern.finditer(text):
                extra.append(
                    (
                        match.start(),
                        match.end(),
                        MarkCategory.SECRET_BODY,
                        detector_id,
                        1.0,
                        ReasonCode.CREDENTIAL_DETECTED,
                    )
                )

        for match in _HIGH_ENTROPY_RE.finditer(text):
            candidate = match.group(1)
            if _shannon_entropy(candidate) >= 3.5:
                extra.append(
                    (
                        match.start(1),
                        match.end(1),
                        MarkCategory.SECRET_BODY,
                        "privacy.semantic.cred.high_entropy",
                        0.97,
                        ReasonCode.CREDENTIAL_DETECTED,
                    )
                )

        for match in _CARD_CANDIDATE_RE.finditer(text):
            raw = match.group(0)
            if (match.start() > 0 and text[match.start() - 1].isalpha()) or (
                match.end() < len(text) and text[match.end()].isalpha()
            ):
                continue
            digits = re.sub(r"\D", "", raw)
            if not _luhn_ok(digits):
                continue
            has_space = " " in raw
            has_dash = "-" in raw
            has_separator = has_space or has_dash
            window = text[max(0, match.start() - 48) : min(len(text), match.end() + 48)]
            has_card_context = bool(_CARD_CONTEXT_RE.search(window))
            if not has_separator and not has_card_context:
                continue
            if has_space and has_dash and not has_card_context:
                continue
            extra.append(
                (
                    match.start(),
                    match.end(),
                    MarkCategory.SECRET_BODY,
                    "privacy.semantic.cred.card",
                    0.96,
                    ReasonCode.CREDENTIAL_DETECTED,
                )
            )

        for match in _IBAN_RE.finditer(text):
            candidate = match.group(1)
            if _iban_ok(candidate):
                extra.append(
                    (
                        match.start(1),
                        match.end(1),
                        MarkCategory.SECRET_BODY,
                        "privacy.semantic.cred.iban",
                        0.97,
                        ReasonCode.CREDENTIAL_DETECTED,
                    )
                )

        _append_spaced_obfuscation_hits(text, extra)

        for offset, (start, end, category, detector_id, confidence, reason) in enumerate(extra):
            span = view.map_span(start, end)
            findings.append(
                _finding(
                    index=len(findings) + offset,
                    source=source,
                    category=category,
                    detector_id=detector_id,
                    span=span,
                    confidence=confidence,
                    policy_reason=reason,
                )
            )
        return findings


# --------------------------------------------------------------------------- org custom policy
def iter_custom_rule_matches(
    rule: CustomSemanticRuleConfig,
    text: str,
    *,
    chunk_size: int = _MAX_CHUNK_CHARS,
    overlap: int = _CHUNK_OVERLAP,
) -> Iterator[tuple[int, int]]:
    """Yield ``rule`` matches with bounded chunking (no unbounded full-text regex)."""
    pattern = re.compile(rule.pattern, 0 if rule.case_sensitive else re.IGNORECASE)
    length = len(text)
    start = 0
    step = max(1, chunk_size - overlap)
    while start < length:
        end = min(length, start + chunk_size)
        for match in pattern.finditer(text, start, end):
            yield match.start(), match.end()
        if end >= length:
            break
        start += step


def _dictionary_term_groups(
    source: CustomPrivacyDictionary | PrivacySemanticPolicyConfig,
) -> list[tuple[Sequence[str], MarkCategory, str, ReasonCode | None]]:
    return [
        (source.company_names, MarkCategory.TEXT_ENTITY, _DICT_COMPANY, None),
        (source.person_names, MarkCategory.TEXT_ENTITY, _DICT_PERSON, None),
        (source.project_codes, MarkCategory.CODE_ID, _DICT_PROJECT, None),
        (source.internal_domains, MarkCategory.CODE_ID, _DICT_DOMAIN, None),
        (source.custom_terms, MarkCategory.TEXT_ENTITY, _DICT_CUSTOM, None),
    ]


class OrgCustomPolicyEngine:
    """High-sensitivity terms, org dictionary terms, and custom regex rules."""

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        policy = context.semantic_policy
        dictionary = context.dictionary
        text = view.normalized
        hits: list[tuple[int, int, MarkCategory, str, float, ReasonCode | None]] = []

        high_terms = tuple(policy.high_sensitivity_terms) if policy else ()
        for term in high_terms:
            for match in _dictionary_pattern(
                term, allow_underscore_boundary=True
            ).finditer(text):
                hits.append(
                    (
                        match.start(),
                        match.end(),
                        MarkCategory.SECRET_BODY,
                        "privacy.semantic.org.high_sensitivity",
                        0.99,
                        ReasonCode.SECRET_BODY,
                    )
                )

        term_groups: list[tuple[Sequence[str], MarkCategory, str, ReasonCode | None]] = []
        if dictionary is not None:
            term_groups.extend(_dictionary_term_groups(dictionary))
        if policy is not None:
            term_groups.extend(_dictionary_term_groups(policy))
        seen_terms: set[tuple[str, str]] = set()
        for terms, category, detector_id, reason in term_groups:
            allow_underscore = detector_id == _DICT_PROJECT
            for term in terms:
                key = (detector_id, term)
                if key in seen_terms:
                    continue
                seen_terms.add(key)
                for match in _dictionary_pattern(
                    term, allow_underscore_boundary=allow_underscore
                ).finditer(text):
                    hits.append(
                        (
                            match.start(),
                            match.end(),
                            category,
                            detector_id,
                            0.97,
                            reason,
                        )
                    )

        if policy is not None:
            for rule in policy.custom_rules:
                for start, end in iter_custom_rule_matches(rule, text):
                    hits.append(
                        (
                            start,
                            end,
                            rule.category,
                            f"privacy.semantic.org_rule.{rule.rule_id}",
                            rule.confidence,
                            rule.policy_reason,
                        )
                    )

        findings: list[PrivacyFinding] = []
        for index, (start, end, category, detector_id, confidence, reason) in enumerate(hits):
            span = view.map_span(start, end)
            findings.append(
                _finding(
                    index=index,
                    source=source,
                    category=category,
                    detector_id=detector_id,
                    span=span,
                    confidence=confidence,
                    policy_reason=reason,
                )
            )
        return findings


# --------------------------------------------------------------------------- OCR fusion
def _vertical_overlap(a: NormBBox, b: NormBBox) -> float:
    inter = min(a.y2, b.y2) - max(a.y1, b.y1)
    height = min(a.y2 - a.y1, b.y2 - b.y1)
    return inter / height if height > 0 else 0.0


def _line_key(box: OcrTextBox) -> float:
    return (box.bbox_norm.y1 + box.bbox_norm.y2) / 2.0


class OcrDeepTextFusionEngine:
    """Per-box OCR detection plus adjacent same-line cross-box stitching."""

    def __init__(self, text_engine: SemanticDetectorEngine) -> None:
        self._text_engine = text_engine

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        return self._text_engine.detect_text(view, source=source, context=context)

    def detect_ocr_boxes(
        self,
        boxes: Sequence[OcrTextBox],
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        findings: list[PrivacyFinding] = []
        for box_idx, box in enumerate(boxes):
            if not box.text:
                continue
            for item_idx, finding in enumerate(
                self._text_engine.detect_text(
                    normalize_text_for_detection(box.text), source=source, context=context
                )
            ):
                confidence = finding.confidence
                if box.confidence is not None:
                    box_conf = max(0.0, min(1.0, float(box.confidence)))
                    confidence = box_conf if confidence is None else min(confidence, box_conf)
                reason = finding.policy_reason
                if confidence is not None and confidence < context.min_confidence_for_auto_redact:
                    reason = ReasonCode.LOW_CONFIDENCE
                frame_tag = source.frame_id or "nf"
                findings.append(
                    finding.model_copy(
                        update={
                            "finding_id": (
                                f"ocr_{source.source_id}_{frame_tag}_{box_idx:03d}_{item_idx:02d}"
                            ),
                            "bbox_norm": box.bbox_norm,
                            "confidence": confidence,
                            "policy_reason": reason,
                        }
                    )
                )

        lines: list[list[OcrTextBox]] = []
        for box in sorted(boxes, key=lambda item: (item.bbox_norm.y1, item.bbox_norm.x1)):
            best: list[OcrTextBox] | None = None
            best_overlap = 0.0
            for line in lines:
                overlap = _vertical_overlap(box.bbox_norm, line[0].bbox_norm)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best = line
            if best is not None and best_overlap >= 0.45:
                best.append(box)
            else:
                lines.append([box])

        fused_keys: set[tuple[str, str, tuple[int, ...], str]] = set()
        fused_index = 0
        for line in lines:
            ordered = sorted(line, key=lambda item: item.bbox_norm.x1)
            run: list[OcrTextBox] = []
            for box in ordered:
                if not box.text:
                    if run:
                        fused_index = self._fuse_run(
                            run, source, context, findings, fused_keys, fused_index
                        )
                        run = []
                    continue
                if run:
                    gap = box.bbox_norm.x1 - run[-1].bbox_norm.x2
                    if -0.02 <= gap <= 0.08 and _vertical_overlap(
                        box.bbox_norm, run[-1].bbox_norm
                    ) >= 0.45:
                        run.append(box)
                        continue
                    fused_index = self._fuse_run(
                        run, source, context, findings, fused_keys, fused_index
                    )
                run = [box]
            if run:
                fused_index = self._fuse_run(
                    run, source, context, findings, fused_keys, fused_index
                )
        return findings

    def _fuse_run(
        self,
        run: Sequence[OcrTextBox],
        source: SourceRef,
        context: SemanticDetectionContext,
        findings: list[PrivacyFinding],
        fused_keys: set[tuple[str, str, tuple[int, ...], str]],
        fused_index: int,
    ) -> int:
        if len(run) < 2:
            return fused_index
        for separator in ("", " "):
            joined_parts: list[str] = []
            char_boxes: list[int | None] = []
            for position, box in enumerate(run):
                if position and separator:
                    joined_parts.append(separator)
                    char_boxes.append(None)
                joined_parts.append(box.text)
                char_boxes.extend([position] * len(box.text))
            joined = "".join(joined_parts)
            for finding in self._text_engine.detect_text(
                normalize_text_for_detection(joined), source=source, context=context
            ):
                if finding.text_span is None:
                    continue
                start, end = finding.text_span
                contributors = sorted(
                    {
                        index
                        for index in char_boxes[start:end]
                        if index is not None
                    }
                )
                if len(contributors) < 2:
                    continue
                key = (
                    finding.detector_id,
                    finding.category.value,
                    tuple(contributors),
                    joined[start:end],
                )
                if key in fused_keys:
                    continue
                fused_keys.add(key)
                confidences: list[float] = []
                for index in contributors:
                    value = run[index].confidence
                    if value is not None:
                        confidences.append(float(value))
                confidence = finding.confidence
                if confidences:
                    box_conf = min(confidences)
                    confidence = box_conf if confidence is None else min(confidence, box_conf)
                reason = finding.policy_reason
                if confidence is not None and confidence < context.min_confidence_for_auto_redact:
                    reason = ReasonCode.LOW_CONFIDENCE
                elif confidence is None and finding.category in _HIGH_RISK_MARKS:
                    reason = ReasonCode.LOW_CONFIDENCE
                findings.append(
                    _finding(
                        index=fused_index,
                        source=source,
                        category=finding.category,
                        detector_id=finding.detector_id,
                        span=(start, end),
                        confidence=confidence,
                        policy_reason=reason,
                        bbox_norm=_union_bbox([run[index].bbox_norm for index in contributors]),
                    )
                )
                fused_index += 1
        return fused_index


# --------------------------------------------------------------------------- composite
class _CompositeTextEngine:
    def __init__(self, engines: Sequence[SemanticDetectorEngine]) -> None:
        self.engines = tuple(engines)

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        findings: list[PrivacyFinding] = []
        for engine in self.engines:
            findings.extend(engine.detect_text(view, source=source, context=context))
        findings.sort(
            key=lambda item: (
                item.text_span[0] if item.text_span else 0,
                -(item.text_span[1] - item.text_span[0]) if item.text_span else 0,
                item.detector_id,
            )
        )
        deduped: list[PrivacyFinding] = []
        seen: set[tuple[tuple[int, int] | None, str, MarkCategory]] = set()
        for finding in findings:
            key = (finding.text_span, finding.detector_id, finding.category)
            if key not in seen:
                seen.add(key)
                deduped.append(finding)
        return deduped


class _CallableDetectorAdapter:
    """Adapter exposing a pluggable ``Callable[[str], Sequence[PrivacyFinding]]`` hook."""

    def __init__(self, fn: Callable[[str], Sequence[PrivacyFinding]]) -> None:
        self._fn = fn

    def detect_text(
        self,
        view: NormalizedTextView,
        *,
        source: SourceRef,
        context: SemanticDetectionContext,
    ) -> list[PrivacyFinding]:
        del source, context
        return list(self._fn(view.original))


class CompositeSemanticDetector:
    """Orchestrate the deterministic P2 engines plus optional pluggable detectors."""

    def __init__(
        self,
        engines: Sequence[SemanticDetectorEngine] | None = None,
        extra_detectors: Sequence[Callable[[str], Sequence[PrivacyFinding]]] = (),
    ) -> None:
        base_engines: tuple[SemanticDetectorEngine, ...] = (
            tuple(engines)
            if engines is not None
            else (
                RuleCredentialAndPiiEngine(),
                MultilingualProtectedAndEntityEngine(),
                OrgCustomPolicyEngine(),
            )
        )
        hook_engines: tuple[SemanticDetectorEngine, ...] = tuple(
            _CallableDetectorAdapter(fn) for fn in extra_detectors
        )
        text_engines = (*base_engines, *hook_engines)
        self._text_engine: SemanticDetectorEngine = (
            text_engines[0]
            if len(text_engines) == 1
            else _CompositeTextEngine(text_engines)
        )
        self._ocr_engine = OcrDeepTextFusionEngine(self._text_engine)

    def detect_text_findings(
        self,
        text: str,
        *,
        source: SourceRef,
        context: SemanticDetectionContext | None = None,
    ) -> list[PrivacyFinding]:
        if not text:
            return []
        ctx = context or SemanticDetectionContext()
        return self._text_engine.detect_text(
            normalize_text_for_detection(text), source=source, context=ctx
        )

    def detect_ocr_boxes(
        self,
        boxes: Sequence[OcrTextBox],
        *,
        source: SourceRef,
        context: SemanticDetectionContext | None = None,
    ) -> list[PrivacyFinding]:
        return self._ocr_engine.detect_ocr_boxes(
            boxes, source=source, context=context or SemanticDetectionContext()
        )
