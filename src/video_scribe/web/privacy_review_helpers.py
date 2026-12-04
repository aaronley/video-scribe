"""Pure helpers for the interactive privacy review UI.

The functions here deliberately avoid any I/O so that the review payload can be
composed deterministically from SQLite rows and privacy findings.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from video_scribe.privacy import PrivacyPolicyEngine, redact_secrets_from_mapping
from video_scribe.privacy.models import ManualRedactionBox, compute_manual_boxes_sha256
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyFinding,
    ReasonCode,
    RequestPurpose,
)

MANUAL_BOX_LIMIT = 256
MANUAL_BOX_LABEL_LIMIT = 120

FORBIDDEN_MANUAL_CATEGORIES = frozenset(
    {MarkCategory.PROTECTED, MarkCategory.SECRET_BODY}
)
_METADATA_CATEGORIES = frozenset(
    {MarkCategory.DOC_METADATA, MarkCategory.IMG_METADATA}
)
_PII_CATEGORIES = frozenset(
    {MarkCategory.TEXT_ENTITY, MarkCategory.CODE_ID, MarkCategory.AUDIO_ENTITY}
)
_HIGH_REASON_CODES = frozenset(
    {
        ReasonCode.PROTECTED_MARK,
        ReasonCode.SECRET_BODY,
        ReasonCode.CREDENTIAL_DETECTED,
        ReasonCode.NETWORK_POLICY_VIOLATION,
    }
)
_MEDIUM_REASON_CODES = frozenset(
    {
        ReasonCode.UNKNOWN_MARK_RISK,
        ReasonCode.UNSUPPORTED_FORMAT,
        ReasonCode.DETECTOR_UNAVAILABLE,
        ReasonCode.LOW_CONFIDENCE,
        ReasonCode.CONTENT_LOSS,
        ReasonCode.RESIDUAL_SENSITIVE_CONTENT,
        ReasonCode.STALE_POLICY,
        ReasonCode.PAYLOAD_MISMATCH,
        ReasonCode.UNVALIDATED_CONTEXT,
        ReasonCode.UNKNOWN_REQUEST_OUTCOME,
    }
)


def coerce_manual_boxes(
    manual_boxes: Sequence[ManualRedactionBox | Mapping[str, Any]] | None,
) -> tuple[ManualRedactionBox, ...]:
    """Validate and canonicalize manual redaction boxes from untrusted JSON."""
    if manual_boxes is None:
        return ()
    if isinstance(manual_boxes, (str, bytes, bytearray)) or not isinstance(
        manual_boxes, Sequence
    ):
        raise ValueError("manual_boxes must be a list of box objects")
    if len(manual_boxes) > MANUAL_BOX_LIMIT:
        raise ValueError(f"manual_boxes cannot exceed {MANUAL_BOX_LIMIT} entries per job")

    boxes: list[ManualRedactionBox] = []
    for item in manual_boxes:
        if isinstance(item, ManualRedactionBox):
            if item.category in FORBIDDEN_MANUAL_CATEGORIES:
                raise ValueError(
                    "manual_boxes cannot contain protected or secret-body categories"
                )
            if len(item.label) > MANUAL_BOX_LABEL_LIMIT:
                raise ValueError(
                    f"manual box label cannot exceed {MANUAL_BOX_LABEL_LIMIT} characters"
                )
            boxes.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ValueError(
                "manual_boxes items must be objects or ManualRedactionBox, "
                f"got {type(item).__name__}"
            )
        raw_bbox = item.get("bbox_norm") or item.get("bbox")
        if raw_bbox is None and all(key in item for key in ("x1", "y1", "x2", "y2")):
            raw_bbox = {key: item[key] for key in ("x1", "y1", "x2", "y2")}
        if raw_bbox is None:
            raise ValueError("manual redaction box requires bbox_norm")
        if isinstance(raw_bbox, NormBBox):
            bbox = raw_bbox
        elif isinstance(raw_bbox, Mapping):
            bbox = NormBBox.model_validate(dict(raw_bbox))
        elif isinstance(raw_bbox, Sequence) and not isinstance(
            raw_bbox, (str, bytes, bytearray)
        ):
            coords = [float(value) for value in raw_bbox]
            if len(coords) != 4:
                raise ValueError("bbox_norm sequence must have 4 coordinates")
            bbox = NormBBox(x1=coords[0], y1=coords[1], x2=coords[2], y2=coords[3])
        else:
            raise ValueError("bbox_norm must be an object or a 4-coordinate sequence")

        try:
            category = MarkCategory(str(item.get("category") or MarkCategory.VIS_TEXT))
        except ValueError as exc:
            raise ValueError(f"invalid manual box category: {item.get('category')!r}") from exc
        if category in FORBIDDEN_MANUAL_CATEGORIES:
            raise ValueError(
                "manual_boxes cannot contain protected or secret-body categories"
            )
        raw_label = item.get("label")
        label = "" if raw_label is None else str(raw_label)
        if len(label) > MANUAL_BOX_LABEL_LIMIT:
            raise ValueError(
                f"manual box label cannot exceed {MANUAL_BOX_LABEL_LIMIT} characters"
            )
        raw_frame_id = item.get("frame_id")
        frame_id = (
            str(raw_frame_id).strip()
            if raw_frame_id is not None and str(raw_frame_id).strip()
            else None
        )
        boxes.append(
            ManualRedactionBox(
                bbox_norm=bbox,
                category=category,
                frame_id=frame_id,
                label=label,
            )
        )
    return tuple(boxes)


def manual_boxes_payload(
    boxes: Sequence[ManualRedactionBox],
) -> list[dict[str, Any]]:
    return [
        {
            "bbox_norm": [
                float(box.bbox_norm.x1),
                float(box.bbox_norm.y1),
                float(box.bbox_norm.x2),
                float(box.bbox_norm.y2),
            ],
            "category": box.category.value,
            "frame_id": box.frame_id,
            "label": box.label,
        }
        for box in boxes
    ]


def manual_boxes_sha256(boxes: Sequence[ManualRedactionBox]) -> str:
    return compute_manual_boxes_sha256(boxes)


def finding_reason_codes(finding: PrivacyFinding) -> list[str]:
    codes: list[str] = []
    if finding.policy_reason is not None:
        codes.append(finding.policy_reason.value)
    if finding.category == MarkCategory.PROTECTED:
        codes.append(ReasonCode.PROTECTED_MARK.value)
    elif finding.category == MarkCategory.SECRET_BODY:
        codes.append(ReasonCode.SECRET_BODY.value)
    return list(dict.fromkeys(codes))


def finding_source(finding: PrivacyFinding) -> str:
    if finding.category in _METADATA_CATEGORIES:
        return "metadata"
    if finding.category in _PII_CATEGORIES:
        return "pii"
    return "visual"


def finding_severity(finding: PrivacyFinding) -> str:
    codes = set(finding_reason_codes(finding))
    if finding.category in FORBIDDEN_MANUAL_CATEGORIES:
        return "high"
    if codes & {code.value for code in _HIGH_REASON_CODES}:
        return "high"
    if codes & {code.value for code in _MEDIUM_REASON_CODES}:
        return "medium"
    if finding.confidence is not None and finding.confidence < 0.65:
        return "medium"
    return "low"


def finding_payload(finding: PrivacyFinding) -> dict[str, Any]:
    bbox = finding.bbox_norm
    return {
        "finding_id": finding.finding_id,
        "source_id": finding.source.source_id,
        "frame_id": finding.source.frame_id,
        "page_index": finding.source.page_index,
        "category": finding.category.value,
        "confidence": finding.confidence,
        "bbox_norm": list(bbox) if bbox is not None else None,
        "detector_id": finding.detector_id,
        "detector_version": finding.detector_version,
        "reason": finding.policy_reason.value if finding.policy_reason else None,
        "severity": finding_severity(finding),
        "reason_codes": finding_reason_codes(finding),
        "source": finding_source(finding),
    }


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _authorization_effective_state(
    data: Mapping[str, Any], now: datetime
) -> tuple[str, int]:
    if data.get("revoked_at_utc"):
        return "revoked", 0
    issued = _parse_utc(data.get("issued_at_utc"))
    expires = _parse_utc(data.get("expires_at_utc"))
    if expires is None or (issued is not None and issued > now) or expires <= now:
        return "expired", 0
    return "active", max(1, int((expires - now).total_seconds()))


def load_authorization_rows(
    store: Any,
    job_id: str,
    *,
    clock: Callable[[], datetime] | None = None,
) -> list[dict[str, Any]]:
    with store.session() as connection:
        rows = connection.execute(
            "SELECT * FROM privacy_authorizations WHERE job_id = ? "
            "ORDER BY issued_at_utc ASC, authorization_id ASC",
            (job_id,),
        ).fetchall()
    now = clock() if clock is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    payloads: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        authoritative = {
            key: data.get(key)
            for key in ("issued_at_utc", "expires_at_utc", "revoked_at_utc")
        }
        try:
            raw = json.loads(str(data.pop("payload_json", "{}") or "{}"))
        except ValueError:
            raw = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key in authoritative and authoritative[key] is not None:
                    continue
                data[key] = value
        for key, value in authoritative.items():
            if value is not None:
                data[key] = value
        status, remaining = _authorization_effective_state(data, now)
        data["effective_status"] = status
        data["remaining_ttl_sec"] = remaining
        payloads.append(redact_secrets_from_mapping(data))
    return payloads


def load_approval_rows(store: Any, job_id: str) -> list[dict[str, Any]]:
    with store.session() as connection:
        rows = connection.execute(
            "SELECT approval_id, purpose, destination_id, model_id, request_sha256, "
            "policy_fingerprint, authorization_id, validation_id, dispatch_state, "
            "issued_at_utc, expires_at_utc, consumed_at_utc "
            "FROM privacy_approvals WHERE job_id = ? "
            "ORDER BY issued_at_utc ASC, approval_id ASC",
            (job_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def load_validation_rows(store: Any, job_id: str) -> list[dict[str, Any]]:
    with store.session() as connection:
        rows = connection.execute(
            "SELECT * FROM privacy_validations WHERE job_id = ? "
            "ORDER BY checked_at_utc ASC, validation_id ASC",
            (job_id,),
        ).fetchall()
    payloads: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        raw_codes = data.pop("reason_codes_json", "[]")
        try:
            codes = json.loads(str(raw_codes))
        except ValueError:
            codes = []
        data["reason_codes"] = codes if isinstance(codes, list) else []
        payloads.append(data)
    return payloads


def max_severity(values: Sequence[str]) -> str:
    order = {"high": 3, "medium": 2, "low": 1}
    return max(values, key=lambda value: order.get(value, 0), default="none")


def boxes_overlap(first: NormBBox | None, second: NormBBox | None) -> bool:
    if first is None or second is None:
        return False
    width = min(first.x2, second.x2) - max(first.x1, second.x1)
    height = min(first.y2, second.y2) - max(first.y1, second.y1)
    return width > 0.001 and height > 0.001


def _frame_refs(refs: Sequence[Mapping[str, Any]], frame_id: str) -> list[Mapping[str, Any]]:
    return [
        row
        for row in refs
        if str(row.get("zone") or "").upper() == "Z1"
        and str(row.get("frame_id") or "") == frame_id
    ]


def _select_ref(
    frame_refs: Sequence[Mapping[str, Any]],
    policy_fingerprint: str,
    manual_sha: str,
) -> Mapping[str, Any] | None:
    matching = [
        row
        for row in frame_refs
        if str(row.get("policy_fingerprint") or "") == policy_fingerprint
        and str(row.get("manual_boxes_sha256") or "") == manual_sha
    ]
    if matching:
        return matching[-1]
    return frame_refs[-1] if frame_refs else None


def stale_z1(
    keyframes: Sequence[Any],
    refs: Sequence[Mapping[str, Any]],
    *,
    policy_fingerprint: str,
    manual_sha: str,
) -> bool:
    """True when any keyframe lacks a Z1 artifact for the current inputs."""
    if not keyframes:
        return False
    if not policy_fingerprint:
        return True
    for index, record in enumerate(keyframes):
        frame_id = str(getattr(record, "frame_id", "") or f"frame-{index:04d}")
        valid = [
            row
            for row in _frame_refs(refs, frame_id)
            if str(row.get("policy_fingerprint") or "") == policy_fingerprint
            and str(row.get("manual_boxes_sha256") or "") == manual_sha
        ]
        if not valid:
            return True
    return False


def build_frame_entries(
    keyframes: Sequence[Any],
    refs: Sequence[Mapping[str, Any]],
    findings: Sequence[Mapping[str, Any]],
    manual_boxes: Sequence[dict[str, Any]],
    *,
    job_id: str,
    policy_fingerprint: str,
    manual_sha: str,
) -> list[dict[str, Any]]:
    quoted_job = quote(job_id, safe="")
    entries: list[dict[str, Any]] = []
    for index, record in enumerate(keyframes):
        frame_id = str(getattr(record, "frame_id", "") or f"frame-{index:04d}")
        frame_refs = _frame_refs(refs, frame_id)
        selected = _select_ref(frame_refs, policy_fingerprint, manual_sha)
        frame_findings = [
            finding for finding in findings if str(finding.get("frame_id") or "") == frame_id
        ]
        categories = sorted(
            {
                str(finding.get("category"))
                for finding in frame_findings
                if finding.get("category")
            }
        )
        severities = [
            str(finding.get("severity") or "low") for finding in frame_findings
        ]
        timestamp_ms = getattr(record, "timestamp_ms", None)
        quoted_frame = quote(frame_id, safe="")
        base = f"/api/jobs/{quoted_job}/privacy/preview/{quoted_frame}"
        entries.append(
            {
                "frame_id": frame_id,
                "page_index": index,
                "timestamp_sec": (
                    round(float(timestamp_ms) / 1000.0, 3)
                    if timestamp_ms is not None
                    else None
                ),
                "has_z1": bool(frame_refs),
                "finding_count": len(frame_findings),
                "categories": categories,
                "max_severity": max_severity(severities),
                "unreadable_regions": list(
                    (selected or {}).get("unreadable_regions") or []
                ),
                "manual_boxes": [
                    box
                    for box in manual_boxes
                    if box.get("frame_id") in (None, frame_id)
                ],
                "z0_preview_url": f"{base}?zone=z0",
                "z1_preview_url": f"{base}?zone=z1",
            }
        )
    return entries


def build_quality_summary(
    keyframes: Sequence[Any],
    refs: Sequence[Mapping[str, Any]],
    findings: Sequence[Mapping[str, Any]],
    frames: Sequence[Mapping[str, Any]],
    *,
    policy_fingerprint: str,
    manual_sha: str,
) -> dict[str, Any]:
    prepared = 0
    for index, record in enumerate(keyframes):
        frame_id = str(getattr(record, "frame_id", "") or f"frame-{index:04d}")
        if any(
            str(row.get("policy_fingerprint") or "") == policy_fingerprint
            and str(row.get("manual_boxes_sha256") or "") == manual_sha
            for row in _frame_refs(refs, frame_id)
        ):
            prepared += 1

    overlap_frames: list[str] = []
    for entry in frames:
        frame_id = str(entry.get("frame_id") or "")
        bbox_findings = [
            finding
            for finding in findings
            if str(finding.get("frame_id") or "") == frame_id
            and finding.get("bbox_norm")
        ]
        warning = False
        for left in range(len(bbox_findings)):
            for right in range(left + 1, len(bbox_findings)):
                first = bbox_findings[left].get("bbox_norm")
                second = bbox_findings[right].get("bbox_norm")
                if not isinstance(first, (list, tuple)) or len(first) < 4:
                    continue
                if not isinstance(second, (list, tuple)) or len(second) < 4:
                    continue
                try:
                    first_box = NormBBox(
                        x1=float(first[0]),
                        y1=float(first[1]),
                        x2=float(first[2]),
                        y2=float(first[3]),
                    )
                    second_box = NormBBox(
                        x1=float(second[0]),
                        y1=float(second[1]),
                        x2=float(second[2]),
                        y2=float(second[3]),
                    )
                except (TypeError, ValueError, IndexError):
                    continue
                if boxes_overlap(first_box, second_box):
                    warning = True
                    break
            if warning:
                break
        if warning:
            overlap_frames.append(frame_id)

    uncertain_reasons = {
        ReasonCode.LOW_CONFIDENCE.value,
        ReasonCode.DETECTOR_UNAVAILABLE.value,
        ReasonCode.UNSUPPORTED_FORMAT.value,
        ReasonCode.UNKNOWN_MARK_RISK.value,
        ReasonCode.CONTENT_LOSS.value,
    }
    uncertain = 0
    category_counts: Counter[str] = Counter()
    for finding in findings:
        category = str(finding.get("category") or "")
        if category:
            category_counts[category] += 1
        reasons = {str(code) for code in finding.get("reason_codes") or []}
        confidence = finding.get("confidence")
        if reasons & uncertain_reasons or (
            isinstance(confidence, (int, float)) and confidence < 0.65
        ):
            uncertain += 1

    return {
        "total_frames": len(keyframes),
        "prepared_frames": prepared,
        "unreadable_region_count": sum(
            len(entry.get("unreadable_regions") or []) for entry in frames
        ),
        "uncertain_block_count": uncertain,
        "overlap_warning_frames": overlap_frames,
        "findings_by_category": dict(sorted(category_counts.items())),
    }


def view_payload(store: Any) -> dict[str, Any] | None:
    try:
        document = store.load_merged_document()
    except Exception:
        return None
    if document is None or document.privacy_view is None:
        return None
    return document.privacy_view.model_dump(mode="json")


def parse_enum_list(
    values: Sequence[str] | str | None, enum_type: type[Any], *, field: str
) -> tuple[Any, ...]:
    if values is None:
        return ()
    raw_values = [values] if isinstance(values, str) else list(values)
    parsed: list[Any] = []
    for value in raw_values:
        try:
            parsed.append(enum_type(str(value)))
        except ValueError as exc:
            raise ValueError(f"invalid {field}: {value!r}") from exc
    return tuple(dict.fromkeys(parsed))


def validate_destinations_and_purposes(
    policy_engine: PrivacyPolicyEngine,
    destination_ids: Sequence[str],
    purposes: Sequence[RequestPurpose],
) -> None:
    if not destination_ids:
        raise ValueError("at least one allowed destination id is required")
    if not purposes:
        raise ValueError("at least one allowed purpose is required")
    destinations = {
        destination.destination_id: destination
        for destination in policy_engine.approved_destinations
    }
    for destination_id in destination_ids:
        destination = destinations.get(destination_id)
        if destination is None:
            raise ValueError(f"destination {destination_id!r} is not approved by policy")
        allowed = set(destination.allowed_purposes)
        if allowed and any(purpose not in allowed for purpose in purposes):
            raise ValueError(
                f"destination {destination_id!r} does not allow every requested purpose"
            )


def semantic_policy_summary(semantic: Any) -> dict[str, Any]:
    """Expose counts only; raw sensitive terms never leave the process."""
    term_lists = (
        "company_names",
        "person_names",
        "project_codes",
        "internal_domains",
        "custom_terms",
        "high_sensitivity_terms",
    )
    summary: dict[str, Any] = {}
    total = 0
    for name in term_lists:
        values = list(getattr(semantic, name, ()) or ())
        summary[f"{name}_count"] = len(values)
        total += len(values)
    summary["term_count"] = total
    summary["enabled_languages"] = list(getattr(semantic, "enabled_languages", ()) or ())
    summary["custom_rule_count"] = len(list(getattr(semantic, "custom_rules", ()) or ()))
    summary["logo_template_count"] = len(
        list(getattr(semantic, "logo_template_paths", ()) or ())
    )
    summary["min_confidence_for_auto_redact"] = float(
        getattr(semantic, "min_confidence_for_auto_redact", 0.0)
    )
    summary["max_body_overlap_ratio"] = float(
        getattr(semantic, "max_body_overlap_ratio", 0.0)
    )
    return summary


__all__ = [
    "MANUAL_BOX_LABEL_LIMIT",
    "MANUAL_BOX_LIMIT",
    "build_frame_entries",
    "build_quality_summary",
    "coerce_manual_boxes",
    "finding_payload",
    "finding_reason_codes",
    "finding_severity",
    "finding_source",
    "load_approval_rows",
    "load_authorization_rows",
    "load_validation_rows",
    "manual_boxes_payload",
    "manual_boxes_sha256",
    "parse_enum_list",
    "semantic_policy_summary",
    "stale_z1",
    "validate_destinations_and_purposes",
    "view_payload",
]
