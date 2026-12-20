"""Phase 4 offline revision loop: review intake, planning, and atomic patching.

This module is deliberately UI- and pipeline-agnostic: it validates review JSON,
builds a read-only revision plan, and applies whitelisted patches to a
``MergedDocument`` in two phases (in-memory validation/encoding, then atomic
writes).  ``VideoScribePipeline`` wires it to job storage and export.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from PIL import Image, UnidentifiedImageError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from video_scribe.config import PrivacyConfig, RecognitionConfig
from video_scribe.ingest.enhance import EnhanceMode, enhance_pil_image
from video_scribe.privacy.gateway import (
    PrivacyGateway,
    create_passthrough_sync_client,
)
from video_scribe.privacy.models import (
    PrivacyDecision,
    PrivacyError,
    PrivacyPolicyError,
)
from video_scribe.privacy.validator import PrivacyValidator
from video_scribe.recognition.openai_vlm import (
    VLMResponseError,
    _decode_json_object,
    build_auth_headers,
    canonical_json_bytes,
    dispatch_privacy_sync,
    encode_image_data_uri,
    frozen_bytes_to_data_uri,
    prepare_privacy_payload,
    recognition_is_configured,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
    NormBBox,
)
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
)
from video_scribe.schemas.video import KeyframeRecord
from video_scribe.stitching import validate_mermaid_syntax

REVIEW_SCHEMAS = ("video-scribe-review/1.0", "video-scribe-review/1.1")
DEFAULT_REVIEW_FILENAME = "review.json"
REVISION_PLAN_SCHEMA = "video-scribe-revision-plan/1.0"
REVISION_PATCH_SCHEMA = "video-scribe-revision-patch/1.0"
REVISION_HISTORY_SCHEMA = "video-scribe-revision-history/1.0"
REVISION_CACHE_SCHEMA = "video-scribe-revision-cache/1.0"
ACTIONABLE_STATUSES = ("verified", "flagged", "noted")

_STATUS_STRENGTH = {None: 0, "noted": 1, "verified": 2, "flagged": 3}

_IMAGE_ERRORS = (
    OSError,
    ValueError,
    UnidentifiedImageError,
    Image.DecompressionBombError,
)

_ASSET_RE = re.compile(r"^fig_(\d+)\.png$")

_NON_NULLABLE_FIELDS = frozenset(
    {
        "block_type",
        "text",
        "table_headers",
        "table_rows",
        "equation_display",
        "confidence",
    }
)


class RevisionError(RuntimeError):
    """Raised when a review item, revision plan, or patch is unsafe/invalid."""


class RevisionConflictError(RevisionError):
    """Raised when a stale revision patch targets an outdated document version."""


def compute_document_sha256(document: MergedDocument) -> str:
    """Return a canonical SHA-256 fingerprint for optimistic revision locking."""
    payload = {
        "job_id": document.job_id,
        "title": document.title,
        "blocks": [block.model_dump(mode="json") for block in document.blocks],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- models
class ReviewItem(BaseModel):
    """A single reviewed block as exported by the inspection report."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    block_id: str
    status: Literal["verified", "flagged", "noted"] | None = None
    note: str = ""
    batch_id: str | None = None
    frame_ids: list[str] = Field(default_factory=list)
    timestamp_label: str | None = None
    block_type: str | None = None
    risk_tags: list[str] = Field(default_factory=list)
    excerpt: str | None = None
    reviewed_at: str | None = None

    @field_validator("block_id")
    @classmethod
    def _require_block_id(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("block_id must be a non-empty string")
        return value


class ReviewDocument(BaseModel):
    """A ``video-scribe-review/1.0|1.1`` checklist."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_id: Literal["video-scribe-review/1.0", "video-scribe-review/1.1"] = Field(
        alias="schema"
    )
    job_id: str
    items: list[ReviewItem] = Field(default_factory=list)
    actionable_items: list[ReviewItem] = Field(default_factory=list)

    @field_validator("job_id")
    @classmethod
    def _require_job_id(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("job_id must be a non-empty string")
        return value


class RevisionContextPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    block_type: str
    excerpt: str = ""


class RevisionTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    order: int
    block_type: str
    status: str | None = None
    note: str = ""
    batch_id: str | None = None
    frame_ids: list[str] = Field(default_factory=list)
    timestamp_label: str | None = None
    keyframe_paths: list[str] = Field(default_factory=list)
    figure_frame_id: str | None = None
    figure_asset_path: str | None = None
    current_block: dict[str, Any]
    context_before: RevisionContextPreview | None = None
    context_after: RevisionContextPreview | None = None


class RevisionPlanSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_actionable: int
    matched_blocks: int
    missing_block_ids: list[str] = Field(default_factory=list)
    affected_batches: list[str] = Field(default_factory=list)


class RevisionPlan(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_id: Literal["video-scribe-revision-plan/1.0"] = Field(alias="schema")
    job_id: str
    work_dir: str
    review_path: str
    generated_at: str
    base_document_sha256: str | None = None
    summary: RevisionPlanSummary
    targets: list[RevisionTarget] = Field(default_factory=list)


class BlockPatchFields(BaseModel):
    """The 13 revision-editable block fields (nothing else is accepted)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    block_type: BlockType | None = None
    text: str | None = None
    table_headers: list[str] | None = None
    table_rows: list[list[str]] | None = None
    equation_display: bool | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    heading_level: int | None = Field(default=None, ge=1, le=6)
    heading_numbering: str | None = None
    code_language: str | None = None
    figure_type: FigureType | None = None
    figure_bbox: NormBBox | None = None
    figure_frame_id: str | None = None
    mermaid_code: str | None = None

    @model_validator(mode="after")
    def _reject_explicit_null(self) -> BlockPatchFields:
        for name in _NON_NULLABLE_FIELDS:
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self

    def provided(self) -> set[str]:
        return set(self.model_fields_set)


class BlockPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    action: Literal["update", "delete"] = "update"
    fields: BlockPatchFields | None = None
    reason: str = ""
    review_note: str = ""

    @field_validator("block_id")
    @classmethod
    def _require_block_id(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("block_id must be a non-empty string")
        return value


class RevisionPatch(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_id: Literal["video-scribe-revision-patch/1.0"] = Field(alias="schema")
    job_id: str | None = None
    review_path: str | None = None
    base_document_sha256: str | None = None
    base_revision_id: str | None = None
    edits: list[BlockPatch] = Field(min_length=1)


class RevisionHistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    action: str
    changed_fields: list[str] = Field(default_factory=list)
    reason: str = ""
    review_note: str = ""
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class RevisionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision_id: str
    applied_at: str
    source: Literal["patch", "vlm"]
    review_path: str | None = None
    entries: list[RevisionHistoryEntry] = Field(default_factory=list)


class RevisionHistory(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_id: Literal["video-scribe-revision-history/1.0"] = Field(alias="schema")
    job_id: str
    revisions: list[RevisionRecord] = Field(default_factory=list)


# --------------------------------------------------------------------- helpers
def _write_json_atomic(path: Path, payload: Any) -> None:
    """Write JSON through a unique temp file + ``os.replace`` (no torn files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{id(payload)}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        temporary.write_text(text, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path, *, what: str) -> Any:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise RevisionError(f"Could not read {what} {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RevisionError(f"Malformed JSON in {what} {path}: {exc}") from exc


def _validate_payload(model: type[BaseModel], raw: Any, what: str) -> Any:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise RevisionError(f"Invalid {what}: {exc}") from exc


#: Snapshot strings are capped so a pathological block cannot bloat history/HTML.
_SNAPSHOT_MAX_CHARS = 8000
_SNAPSHOT_TRUNCATED = "…[truncated]"
_SNAPSHOT_MAX_ITEMS = 50


def _snapshot_value(value: Any, max_chars: int = _SNAPSHOT_MAX_CHARS) -> Any:
    """Convert a value into a bounded, JSON-safe snapshot fragment.

    Pydantic models and enums are reduced to primitives, strings longer than
    ``max_chars`` are truncated, and oversized lists are capped.
    """
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        if len(value) > max_chars:
            keep = max(0, max_chars - len(_SNAPSHOT_TRUNCATED))
            return value[:keep] + _SNAPSHOT_TRUNCATED
        return value
    if isinstance(value, BaseModel):
        return _snapshot_value(value.model_dump(mode="json"), max_chars)
    if isinstance(value, Enum):
        return _snapshot_value(value.value, max_chars)
    if isinstance(value, Mapping):
        return {
            str(key): _snapshot_value(item, max_chars) for key, item in value.items()
        }
    if isinstance(value, (set, frozenset)):
        value = sorted(value, key=repr)
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [
            _snapshot_value(item, max_chars) for item in list(value)[:_SNAPSHOT_MAX_ITEMS]
        ]
        overflow = len(value) - len(items)
        if overflow > 0:
            items.append(f"…[{overflow} more items]")
        return items
    return _snapshot_value(str(value), max_chars)


def _block_snapshot(block: DocumentBlock) -> dict[str, Any]:
    """Compact, JSON-safe summary recorded when a block is deleted."""
    provenance = block.provenance
    return {
        "block_type": _snapshot_value(block.block_type),
        "text": _snapshot_value(block.text),
        "batch_id": _snapshot_value(provenance.batch_id if provenance else None),
        "frame_ids": _snapshot_value(
            list(provenance.frame_ids) if provenance else []
        ),
    }


def load_review_document(source: ReviewDocument | Mapping[str, Any] | str | Path) -> ReviewDocument:
    """Load and validate a review checklist from a path, mapping, or model."""
    if isinstance(source, ReviewDocument):
        return source
    raw = source if isinstance(source, Mapping) else _read_json(Path(source), what="review")
    return _validate_payload(ReviewDocument, raw, "review document")


def load_revision_patch(source: RevisionPatch | Mapping[str, Any] | str | Path) -> RevisionPatch:
    """Load and validate a revision patch from a path, mapping, or model."""
    if isinstance(source, RevisionPatch):
        return source
    raw = source if isinstance(source, Mapping) else _read_json(Path(source), what="patch")
    return _validate_payload(RevisionPatch, raw, "revision patch")


def extract_actionable_items(review: ReviewDocument | Mapping[str, Any]) -> list[ReviewItem]:
    """Merge ``actionable_items`` with flagged/noted ``items`` (deduped by block)."""
    document = (
        review
        if isinstance(review, ReviewDocument)
        else ReviewDocument.model_validate(review)
    )
    merged: dict[str, ReviewItem] = {}
    order: list[str] = []

    def merge(item: ReviewItem) -> None:
        current = merged.get(item.block_id)
        if current is None:
            merged[item.block_id] = item.model_copy(deep=True)
            order.append(item.block_id)
            return
        status = current.status
        if _STATUS_STRENGTH.get(item.status, 0) > _STATUS_STRENGTH.get(status, 0):
            status = item.status
        note = item.note if item.note.strip() else current.note
        merged[item.block_id] = current.model_copy(update={"status": status, "note": note})

    for item in document.actionable_items:
        merge(item)
    for item in document.items:
        if item.status == "flagged" or item.note.strip():
            merge(item)
    return [merged[block_id] for block_id in order]


def _excerpt(text: str, limit: int = 120) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def _frame_map(
    keyframes: Sequence[KeyframeRecord] | Mapping[str, KeyframeRecord],
) -> dict[str, KeyframeRecord]:
    if isinstance(keyframes, Mapping):
        return dict(keyframes)
    return {record.frame_id: record for record in keyframes}


def _block_frame_ids(block: DocumentBlock) -> list[str]:
    if block.provenance is None:
        return []
    return list(block.provenance.frame_ids)


def _batch_id(block: DocumentBlock) -> str | None:
    if block.provenance is None:
        return None
    return block.provenance.batch_id


def build_revision_plan(
    *,
    job_id: str,
    work_dir: Path,
    review_path: str,
    document: MergedDocument,
    review: ReviewDocument,
    keyframes: Sequence[KeyframeRecord] | Mapping[str, KeyframeRecord] = (),
    generated_at: str | None = None,
) -> RevisionPlan:
    """Build the read-only ``RevisionPlan`` for every actionable review item."""
    if review.job_id != job_id:
        raise RevisionError(
            f"Review job_id {review.job_id!r} does not match target job {job_id!r}"
        )
    work = Path(work_dir)
    keyframes_dir = (work / "keyframes").resolve()
    assets_dir = (work / "assets").resolve()
    kf_map = _frame_map(keyframes)
    positions = {block.block_id: index for index, block in enumerate(document.blocks)}
    actionable = extract_actionable_items(review)

    ordered: list[ReviewItem] = sorted(
        (item for item in actionable if item.block_id in positions),
        key=lambda item: positions[item.block_id],
    )
    missing = [item.block_id for item in actionable if item.block_id not in positions]

    targets: list[RevisionTarget] = []
    for item in ordered:
        index = positions[item.block_id]
        block = document.blocks[index]
        frames = list(item.frame_ids) or _block_frame_ids(block)
        timestamp_label = item.timestamp_label
        if timestamp_label is None and block.provenance is not None:
            timestamp_label = _timestamp_label(block.provenance.timestamp_start)

        ordered_frame_ids: list[str] = []
        if block.figure_frame_id:
            ordered_frame_ids.append(block.figure_frame_id)
        for frame_id in frames:
            if frame_id not in ordered_frame_ids:
                ordered_frame_ids.append(frame_id)
        keyframe_paths: list[str] = []
        for frame_id in ordered_frame_ids:
            record = kf_map.get(frame_id)
            if record is None:
                continue
            path = Path(record.image_path)
            if not path.is_file() or not _contained(path, keyframes_dir):
                continue
            keyframe_paths.append(str(path))

        figure_asset_path: str | None = None
        if block.figure_asset_path:
            candidate = Path(block.figure_asset_path)
            resolved = candidate if candidate.is_absolute() else work / candidate
            if resolved.is_file() and _contained(resolved, assets_dir):
                figure_asset_path = str(resolved)

        targets.append(
            RevisionTarget(
                block_id=block.block_id,
                order=index,
                block_type=block.block_type.value,
                status=item.status,
                note=item.note,
                batch_id=item.batch_id or _batch_id(block),
                frame_ids=frames,
                timestamp_label=timestamp_label,
                keyframe_paths=keyframe_paths,
                figure_frame_id=block.figure_frame_id,
                figure_asset_path=figure_asset_path,
                current_block=block.model_dump(mode="json"),
                context_before=_context_preview(document.blocks, index - 1),
                context_after=_context_preview(document.blocks, index + 1),
            )
        )

    affected = sorted({target.batch_id for target in targets if target.batch_id})
    return RevisionPlan(
        schema=REVISION_PLAN_SCHEMA,
        job_id=job_id,
        work_dir=str(work),
        review_path=str(review_path),
        generated_at=generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        base_document_sha256=compute_document_sha256(document),
        summary=RevisionPlanSummary(
            total_actionable=len(actionable),
            matched_blocks=len(ordered),
            missing_block_ids=missing,
            affected_batches=affected,
        ),
        targets=targets,
    )


def _context_preview(blocks: Sequence[DocumentBlock], index: int) -> RevisionContextPreview | None:
    if index < 0 or index >= len(blocks):
        return None
    block = blocks[index]
    return RevisionContextPreview(
        block_id=block.block_id,
        block_type=block.block_type.value,
        excerpt=_excerpt(block.text),
    )


def _timestamp_label(seconds: float) -> str:
    total = max(0.0, float(seconds))
    minutes = int(total // 60)
    remainder = total - minutes * 60
    return f"{minutes:02d}:{remainder:04.1f}"


# ------------------------------------------------------------------ patch apply
@dataclass(slots=True)
class PatchOutcome:
    document: MergedDocument
    applied_block_ids: list[str] = field(default_factory=list)
    deleted_block_ids: list[str] = field(default_factory=list)
    recropped_block_ids: list[str] = field(default_factory=list)
    changed_fields: dict[str, list[str]] = field(default_factory=dict)
    before_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    after_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _collect_asset_names(assets_dir: Path, blocks: Sequence[DocumentBlock]) -> Counter[str]:
    names: Counter[str] = Counter()
    for block in blocks:
        if block.figure_asset_path:
            names[Path(block.figure_asset_path).name] += 1
    if assets_dir.is_dir():
        for path in assets_dir.iterdir():
            if path.is_file():
                names[path.name] += 0
    return names


def _allocate_asset_name(
    *,
    block: DocumentBlock,
    blocks: Sequence[DocumentBlock],
    assets_dir: Path,
    name_counts: Counter[str],
    allocated: set[str],
) -> str:
    existing = block.figure_asset_path
    if existing:
        candidate = Path(existing)
        name = candidate.name
        resolved = assets_dir / name
        if (
            name.endswith(".png")
            and Path(existing).parts == ("assets", name)
            and name not in {"", ".", ".."}
            and "/" not in name
            and "\\" not in name
            and _contained(resolved, assets_dir)
            and name_counts.get(name, 0) <= 1
            and name not in allocated
        ):
            return name

    maximum = 0
    if assets_dir.is_dir():
        for path in assets_dir.iterdir():
            match = _ASSET_RE.match(path.name)
            if match:
                maximum = max(maximum, int(match.group(1)))
    for other in blocks:
        if other.figure_asset_path:
            match = _ASSET_RE.match(Path(other.figure_asset_path).name)
            if match:
                maximum = max(maximum, int(match.group(1)))
    for name in allocated:
        match = _ASSET_RE.match(name)
        if match:
            maximum = max(maximum, int(match.group(1)))
    index = maximum + 1
    while f"fig_{index:03d}.png" in allocated or f"fig_{index:03d}.png" in name_counts:
        index += 1
    return f"fig_{index:03d}.png"


def _crop_png(source: Path, bbox: NormBBox, *, photo_enhance: str = "auto") -> bytes:
    enhance_mode = EnhanceMode(photo_enhance)
    try:
        with Image.open(source) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            left = max(0, min(width - 1, int(round(bbox.x1 * width))))
            top = max(0, min(height - 1, int(round(bbox.y1 * height))))
            right = max(left + 1, min(width, int(round(bbox.x2 * width))))
            bottom = max(top + 1, min(height, int(round(bbox.y2 * height))))
            crop = image.crop((left, top, right, bottom))
            crop, _ = enhance_pil_image(crop, mode=enhance_mode)
            crop.info.clear()
            try:
                buffer = io.BytesIO()
                crop.save(buffer, format="PNG")
                return buffer.getvalue()
            finally:
                crop.close()
    except _IMAGE_ERRORS as exc:
        raise RevisionError(f"Could not crop figure from {source}: {exc}") from exc


def apply_patch_to_document(
    document: MergedDocument,
    patch: RevisionPatch,
    *,
    work_dir: Path,
    keyframes: Sequence[KeyframeRecord] | Mapping[str, KeyframeRecord] = (),
    dry_run: bool = False,
    photo_enhance: str = "auto",
    z1_frame_paths: Mapping[str, Path] | None = None,
    prefer_clean_z1: bool = True,
    expected_document_sha256: str | None = None,
    current_revision_id: str | None = None,
) -> PatchOutcome:
    """Validate every edit in memory, then atomically write recropped PNGs."""
    if patch.job_id is not None and patch.job_id != document.job_id:
        raise RevisionError(
            f"Patch job_id {patch.job_id!r} does not match document job {document.job_id!r}"
        )
    expected_sha = (
        expected_document_sha256
        if expected_document_sha256 is not None
        else patch.base_document_sha256
    )
    if expected_sha is not None and expected_sha.strip():
        actual_sha = compute_document_sha256(document)
        if actual_sha != expected_sha.strip().lower():
            raise RevisionConflictError(
                "Stale revision patch rejected: document digest changed "
                f"(expected {expected_sha.strip().lower()[:12]}, actual {actual_sha[:12]})"
            )
    if patch.base_revision_id is not None and patch.base_revision_id.strip():
        expected_rev = patch.base_revision_id.strip()
        actual_rev = (current_revision_id or "").strip()
        if expected_rev != actual_rev:
            raise RevisionConflictError(
                "Stale revision patch rejected: document revision changed "
                f"(expected {expected_rev!r}, actual {actual_rev or 'none'!r})"
            )
    if not patch.edits:
        raise RevisionError("Patch contains no edits")

    known = {block.block_id for block in document.blocks}
    seen: set[str] = set()
    for edit in patch.edits:
        if edit.block_id in seen:
            raise RevisionError(f"Duplicate block_id in patch: {edit.block_id}")
        seen.add(edit.block_id)
        if edit.block_id not in known:
            raise RevisionError(f"Unknown block_id in patch: {edit.block_id}")
        if edit.action == "update":
            if edit.fields is None or not edit.fields.model_fields_set:
                raise RevisionError(
                    f"Block {edit.block_id}: update requires non-empty fields"
                )
        elif edit.fields is not None and edit.fields.model_fields_set:
            raise RevisionError(
                f"Block {edit.block_id}: delete must not carry fields"
            )

    work = Path(work_dir)
    assets_dir = (work / "assets").resolve()
    keyframes_dir = (work / "keyframes").resolve()
    selected_frames_dir = (work / "selected_frames").resolve()
    kf_map = _frame_map(keyframes)
    name_counts = _collect_asset_names(assets_dir, document.blocks)
    allocated: set[str] = set()

    blocks = list(document.blocks)
    index_by_id = {block.block_id: position for position, block in enumerate(blocks)}
    replaced: dict[str, DocumentBlock] = {}
    removed: set[str] = set()
    applied: list[str] = []
    deleted: list[str] = []
    recropped: list[str] = []
    changed: dict[str, list[str]] = {}
    before_snapshots: dict[str, dict[str, Any]] = {}
    after_snapshots: dict[str, dict[str, Any]] = {}
    pending_images: list[tuple[Path, bytes]] = []
    warnings = list(document.warnings)

    for edit in patch.edits:
        current = blocks[index_by_id[edit.block_id]]
        if edit.action == "delete":
            deleted.append(edit.block_id)
            removed.add(edit.block_id)
            changed[edit.block_id] = []
            before_snapshots[edit.block_id] = _block_snapshot(current)
            after_snapshots[edit.block_id] = {}
            continue

        fields = edit.fields
        assert fields is not None  # validated above
        provided = fields.provided()
        data = current.model_dump()
        for name in provided:
            value = getattr(fields, name)
            data[name] = value.model_dump() if isinstance(value, NormBBox) else value

        previous_type = current.block_type
        target_type = data["block_type"]
        if previous_type == BlockType.FIGURE and target_type != BlockType.FIGURE:
            for stale in (
                "figure_type",
                "figure_bbox",
                "figure_frame_id",
                "figure_asset_path",
                "mermaid_code",
            ):
                if stale not in provided:
                    data[stale] = None
        if target_type != BlockType.FIGURE:
            for name in ("figure_bbox", "figure_frame_id", "mermaid_code"):
                if name in provided and getattr(fields, name) is not None:
                    raise RevisionError(
                        f"Block {edit.block_id}: {name} is not allowed on a "
                        f"{target_type.value} block"
                    )

        candidate = DocumentBlock.model_validate(data)

        mermaid = (candidate.mermaid_code or "").strip()
        if mermaid:
            valid, reason = validate_mermaid_syntax(mermaid)
            if not valid:
                raise RevisionError(
                    f"Invalid mermaid_code on {candidate.block_id}: {reason}"
                )
            if "mermaid_code" in provided:
                stale_warning = f"Cleared invalid mermaid_code on {candidate.block_id}:"
                warnings = [entry for entry in warnings if not entry.startswith(stale_warning)]

        needs_crop = candidate.block_type == BlockType.FIGURE and bool(
            {"figure_bbox", "figure_frame_id"} & provided
        )
        if needs_crop:
            bbox = candidate.figure_bbox
            if "figure_frame_id" in provided and candidate.figure_frame_id is None and bbox is None:
                raise RevisionError(
                    f"Block {candidate.block_id}: clearing figure_frame_id requires "
                    "a replacement figure_bbox"
                )
            if (
                "figure_frame_id" in provided
                and candidate.figure_frame_id is not None
                and bbox is None
            ):
                raise RevisionError(
                    "Updating figure_frame_id requires a non-null figure_bbox "
                    "for re-cropping"
                )
            if bbox is not None:
                frame_id = candidate.figure_frame_id
                if not frame_id and current.provenance and current.provenance.frame_ids:
                    frame_id = current.provenance.frame_ids[0]
                if not frame_id:
                    raise RevisionError(
                        f"Block {candidate.block_id}: cannot crop without a figure_frame_id"
                    )
                record = kf_map.get(frame_id)
                sanitized = (
                    document.privacy_view is not None
                    and document.privacy_view.view_kind == "sanitized"
                )
                if sanitized:
                    z1_source = (z1_frame_paths or {}).get(frame_id)
                    if z1_source is None:
                        raise RevisionError(
                            f"Block {candidate.block_id}: sanitized documents require "
                            f"a Z1 frame for {frame_id!r}; no Z0 fallback is permitted"
                        )
                    source = Path(z1_source)
                    if not _contained(source, work.resolve()) or _contained(
                        source, keyframes_dir
                    ) or _contained(source, selected_frames_dir):
                        raise RevisionError(
                            f"Block {candidate.block_id}: Z1 frame escapes privacy directory: "
                            f"{source}"
                        )
                else:
                    z1_source = (
                        (z1_frame_paths or {}).get(frame_id)
                        if prefer_clean_z1
                        else None
                    )
                    if (
                        z1_source is not None
                        and Path(z1_source).is_file()
                        and _contained(Path(z1_source), work.resolve())
                        and not _contained(Path(z1_source), keyframes_dir)
                        and not _contained(Path(z1_source), selected_frames_dir)
                    ):
                        source = Path(z1_source)
                    else:
                        if record is None:
                            raise RevisionError(
                                f"Block {candidate.block_id}: unknown keyframe {frame_id!r}"
                            )
                        source = Path(record.image_path)
                        if not _contained(source, keyframes_dir):
                            raise RevisionError(
                                f"Block {candidate.block_id}: keyframe escapes the "
                                f"keyframes directory: {source}"
                            )
                if not source.is_file():
                    raise RevisionError(
                        f"Block {candidate.block_id}: keyframe image missing: {source}"
                    )
                png = _crop_png(source, bbox, photo_enhance=photo_enhance)
                name = _allocate_asset_name(
                    block=current,
                    blocks=document.blocks,
                    assets_dir=assets_dir,
                    name_counts=name_counts,
                    allocated=allocated,
                )
                allocated.add(name)
                pending_images.append((assets_dir / name, png))
                candidate = candidate.model_copy(
                    update={"figure_asset_path": f"assets/{name}"}
                )
                if candidate.figure_asset_path != current.figure_asset_path:
                    provided.add("figure_asset_path")
                recropped.append(candidate.block_id)

        replaced[candidate.block_id] = candidate
        applied.append(candidate.block_id)
        changed[candidate.block_id] = sorted(provided)
        before_snapshots[candidate.block_id] = {
            name: _snapshot_value(getattr(current, name, None))
            for name in changed[candidate.block_id]
        }
        after_snapshots[candidate.block_id] = {
            name: _snapshot_value(getattr(candidate, name, None))
            for name in changed[candidate.block_id]
        }

    final_blocks: list[DocumentBlock] = []
    for block in blocks:
        if block.block_id in removed:
            continue
        final_blocks.append(replaced.get(block.block_id, block))

    title = ""
    for block in final_blocks:
        if block.block_type == BlockType.HEADING and block.text.strip():
            title = block.text.strip()
            break

    updated = MergedDocument.model_validate(
        document.model_copy(
            update={"blocks": final_blocks, "title": title, "warnings": warnings}
        ).model_dump()
    )

    if not dry_run and pending_images:
        assets_dir.mkdir(parents=True, exist_ok=True)
        for target, payload in pending_images:
            temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
            try:
                temporary.write_bytes(payload)
                for attempt in range(3):
                    try:
                        os.replace(temporary, target)
                        break
                    except PermissionError:
                        if attempt == 2:
                            raise
                        time.sleep(0.05)
            finally:
                temporary.unlink(missing_ok=True)

    return PatchOutcome(
        document=updated,
        applied_block_ids=applied,
        deleted_block_ids=deleted,
        recropped_block_ids=recropped,
        changed_fields=changed,
        before_snapshots=before_snapshots,
        after_snapshots=after_snapshots,
        warnings=warnings,
    )


# --------------------------------------------------------------------- history
def revision_history_path(work_dir: Path) -> Path:
    return Path(work_dir) / "revision_history.json"


def load_revision_history(work_dir: Path) -> RevisionHistory | None:
    """Load history; ``None`` when no file exists. Corrupt files raise."""
    path = revision_history_path(work_dir)
    if not path.is_file():
        return None
    raw = _read_json(path, what="revision history")
    return _validate_payload(RevisionHistory, raw, "revision history")


def save_revision_history(work_dir: Path, history: RevisionHistory) -> Path:
    path = revision_history_path(work_dir)
    _write_json_atomic(path, history.model_dump(mode="json", by_alias=True))
    return path


def record_revision(
    history: RevisionHistory | None,
    *,
    job_id: str,
    source: Literal["patch", "vlm"],
    review_path: str | None,
    entries: Sequence[RevisionHistoryEntry],
    applied_at: str | None = None,
    before_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    after_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
) -> RevisionHistory:
    """Append one revision record, allocating ``rev_000N`` ids.

    ``before_snapshots``/``after_snapshots`` are keyed by ``block_id`` and are
    copied onto the matching entries (legacy callers may omit them).
    """
    if history is None:
        history = RevisionHistory(schema=REVISION_HISTORY_SCHEMA, job_id=job_id, revisions=[])
    if history.job_id != job_id:
        raise RevisionError(
            f"Revision history belongs to job {history.job_id!r}, not {job_id!r}"
        )
    before = before_snapshots or {}
    after = after_snapshots or {}
    prepared = [
        entry.model_copy(
            update={
                "before": dict(before.get(entry.block_id, {})),
                "after": dict(after.get(entry.block_id, {})),
            }
        )
        for entry in entries
    ]
    record = RevisionRecord(
        revision_id=f"rev_{len(history.revisions) + 1:04d}",
        applied_at=applied_at or datetime.now(UTC).isoformat(timespec="seconds"),
        source=source,
        review_path=review_path,
        entries=prepared,
    )
    return history.model_copy(update={"revisions": [*history.revisions, record]})


# ------------------------------------------------------------------- VLM cache
def cache_key(
    *,
    job_id: str,
    block_id: str,
    status: str | None,
    review_note: str,
    model_name: str,
    current_block: Mapping[str, Any],
    frame_ids: Sequence[str],
    policy_fingerprint: str = "",
    privacy_mode: bool = False,
    frame_digest: str = "",
) -> str:
    canonical = json.dumps(
        current_block, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    material = "|".join(
        (
            job_id,
            block_id,
            str(status or ""),
            review_note,
            model_name,
            canonical,
            ",".join(frame_ids),
        )
    )
    if privacy_mode:
        material = "|".join(
            (material, str(policy_fingerprint), "privacy", frame_digest)
        )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class RevisionCache:
    """Per-job ``revision_cache.json`` with atomic entry persistence."""

    def __init__(
        self,
        work_dir: Path,
        *,
        job_id: str,
        policy_fingerprint: str = "",
        privacy_mode: bool = False,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.job_id = job_id
        self.path = self.work_dir / "revision_cache.json"
        self.policy_fingerprint = policy_fingerprint
        self.privacy_mode = privacy_mode
        self._entries: dict[str, Any] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict) or raw.get("job_id") != self.job_id:
            return
        if self.privacy_mode and (
            raw.get("privacy_mode") is not True
            or raw.get("policy_fingerprint") != self.policy_fingerprint
        ):
            return
        entries = raw.get("entries")
        if isinstance(entries, dict):
            self._entries = dict(entries)

    def get(self, key: str) -> BlockPatch | None:
        self._load()
        payload = self._entries.get(key)
        if payload is None:
            return None
        try:
            return BlockPatch.model_validate(payload)
        except ValidationError:
            self._entries.pop(key, None)
            return None

    def put(self, key: str, patch: BlockPatch) -> None:
        self._load()
        self._entries[key] = patch.model_dump(mode="json", exclude_unset=True)
        _write_json_atomic(
            self.path,
            {
                "schema": REVISION_CACHE_SCHEMA,
                "job_id": self.job_id,
                "privacy_mode": self.privacy_mode,
                "policy_fingerprint": self.policy_fingerprint,
                "entries": self._entries,
            },
        )


# ------------------------------------------------------------------- VLM plug
@dataclass(slots=True)
class RevisionRequest:
    """Everything one block reviser needs; no pipeline/state leakage."""

    job_id: str
    block_id: str
    status: str | None
    review_note: str
    block: DocumentBlock
    keyframe_paths: list[Path] = field(default_factory=list)
    keyframe_ids: list[str] = field(default_factory=list)
    context_before: str = ""
    context_after: str = ""
    model_name: str = ""


BlockReviserFn = Callable[[RevisionRequest], Any]

_SYSTEM_PROMPT = (
    "You repair ONE extracted document block from a screen recording. "
    "Use the keyframes as ground truth and the reviewer note as the requirement. "
    "Reply with a single JSON object, no markdown fences: "
    '{"action":"update","fields":{...},"reason":"..."}. '
    "Allowed fields: block_type, text, table_headers, table_rows, equation_display, "
    "confidence, heading_level, heading_numbering, code_language, figure_type, "
    "figure_bbox, figure_frame_id, mermaid_code. Never invent screen content."
)


def _parse_json_object(text: str) -> dict[str, Any]:
    try:
        return _decode_json_object(text, allow_list=False)
    except VLMResponseError as exc:
        raise RevisionError(f"Reviser response did not contain a valid JSON object: {exc}") from exc


_REVISION_FIELD_ALLOWLIST: tuple[str, ...] = (
    "block_type",
    "text",
    "table_headers",
    "table_rows",
    "equation_display",
    "confidence",
    "heading_level",
    "heading_numbering",
    "code_language",
    "figure_type",
    "figure_bbox",
    "figure_frame_id",
    "mermaid_code",
)


def _revision_block_dto(block: DocumentBlock) -> dict[str, Any]:
    """Return the minimal whitelisted block payload (never provenance/local paths)."""
    data = block.model_dump(mode="json")
    dto: dict[str, Any] = {}
    for field_name in _REVISION_FIELD_ALLOWLIST:
        value = data.get(field_name)
        if value in (None, "", [], {}):
            continue
        dto[field_name] = value
    return dto


class OpenAIBlockReviser:
    """Minimal vision chat block reviser (OpenAI-compatible endpoints)."""

    def __init__(
        self,
        config: RecognitionConfig,
        *,
        client: Any | None = None,
        transport: Any | None = None,
        privacy_gateway: PrivacyGateway | None = None,
        privacy_authorization: AuthorizationRecord | None = None,
        privacy_config: PrivacyConfig | None = None,
        privacy_validator: PrivacyValidator | None = None,
        source_classification: SourceClassification = SourceClassification.UNKNOWN,
        cancel_token: Any | None = None,
        z1_frame_bytes_by_id: Mapping[str, bytes] | None = None,
    ) -> None:
        self.privacy_gateway = privacy_gateway
        self.privacy_authorization = privacy_authorization
        self.privacy_config = privacy_config
        self.privacy_validator = privacy_validator
        self.source_classification = source_classification
        self.cancel_token = cancel_token
        self.z1_frame_bytes_by_id: dict[str, bytes] = dict(z1_frame_bytes_by_id or {})
        self._transport = transport
        self._privacy_enabled = bool(
            privacy_gateway is not None
            or (privacy_config is not None and privacy_config.enabled)
        )
        if not self._privacy_enabled and not recognition_is_configured(config):
            raise RevisionError("No VLM API key configured for block revision")
        self.config = config
        self._client = client

    @property
    def model_name(self) -> str:
        return self.config.model

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = create_passthrough_sync_client(
                timeout=self.config.request_timeout_sec,
                headers=build_auth_headers(self.config),
                transport=self._transport,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __call__(self, request: RevisionRequest) -> BlockPatch:
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": self._build_prompt_text(request),
            }
        ]
        content.extend(self._build_image_entries(request))
        payload = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        response = self._send(payload, request)
        status = response.status_code
        if status >= 400:
            raise RevisionError(
                f"Block reviser request failed with HTTP {status}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise RevisionError("Block reviser response was not valid JSON") from exc
        if not isinstance(body, dict):
            raise RevisionError("Block reviser response must be a JSON object")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise RevisionError("Block reviser response contained no choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(text, str):
            raise RevisionError("Block reviser response had no text content")
        parsed = _parse_json_object(text)
        parsed.setdefault("block_id", request.block_id)
        parsed["block_id"] = request.block_id
        try:
            return BlockPatch.model_validate(parsed)
        except ValidationError as exc:
            raise RevisionError(f"Reviser returned an invalid patch: {exc}") from exc

    def _build_prompt_text(self, request: RevisionRequest) -> str:
        if self._privacy_enabled:
            block_json = json.dumps(
                _revision_block_dto(request.block), ensure_ascii=False
            )
        else:
            block_json = json.dumps(
                request.block.model_dump(mode="json"), ensure_ascii=False
            )
        return (
            f"Block id: {request.block_id}\n"
            f"Current block JSON: {block_json}\n"
            f"Reviewer status: {request.status or 'none'}\n"
            f"Reviewer note: {request.review_note or '(none)'}\n"
            f"Previous block: {request.context_before or '(none)'}\n"
            f"Next block: {request.context_after or '(none)'}"
        )

    def _build_image_entries(self, request: RevisionRequest) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        if self._privacy_enabled:
            for frame_id in request.keyframe_ids[:4]:
                frozen = self.z1_frame_bytes_by_id.get(frame_id)
                if not frozen:
                    raise PrivacyPolicyError(
                        f"Missing frozen Z1 bytes for keyframe {frame_id}",
                        reason_codes=(ReasonCode.RESIDUAL_SENSITIVE_CONTENT,),
                        decision=PrivacyDecision.BLOCK,
                    )
                entries.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": frozen_bytes_to_data_uri(frozen)},
                    }
                )
            return entries
        for path in request.keyframe_paths[:4]:
            if path.is_file():
                image_url: dict[str, Any] = {
                    "url": encode_image_data_uri(path, self.config),
                }
                if self.config.image_detail != "omit":
                    image_url["detail"] = self.config.image_detail
                entries.append({"type": "image_url", "image_url": image_url})
        return entries

    def _send(self, payload: dict[str, Any], request: RevisionRequest) -> Any:
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"
        if not self._privacy_enabled:
            try:
                return self._get_client().post(endpoint, json=payload)
            except PrivacyError:
                raise
            except Exception as exc:
                raise RevisionError(
                    f"Block reviser request failed: {type(exc).__name__}"
                ) from exc
        gateway = self.privacy_gateway
        if gateway is None:
            raise PrivacyPolicyError(
                "Privacy mode requires a PrivacyGateway for block revision",
                reason_codes=(ReasonCode.UNVALIDATED_CONTEXT,),
                decision=PrivacyDecision.BLOCK,
            )
        outbound = prepare_privacy_payload(
            gateway=gateway,
            url=endpoint,
            model_id=self.config.model,
            purpose=RequestPurpose.BLOCK_REVISION,
            body_bytes=canonical_json_bytes(payload),
            content_type="application/json",
            api_key=(self.config.api_key or "").strip(),
            job_id=request.job_id,
        )
        return dispatch_privacy_sync(
            gateway=gateway,
            validator=self.privacy_validator,
            payload=outbound,
            authorization=self.privacy_authorization,
            source_classification=self.source_classification,
            cancel_token=self.cancel_token,
        )


def default_review_path(work_dir: str | Path) -> Path:
    """Return the canonical auto-synced review JSON path ``<work_dir>/review.json``."""
    return Path(work_dir) / DEFAULT_REVIEW_FILENAME


__all__ = [
    "ACTIONABLE_STATUSES",
    "BlockPatch",
    "BlockPatchFields",
    "BlockReviserFn",
    "DEFAULT_REVIEW_FILENAME",
    "OpenAIBlockReviser",
    "PatchOutcome",
    "REVIEW_SCHEMAS",
    "REVISION_CACHE_SCHEMA",
    "REVISION_HISTORY_SCHEMA",
    "REVISION_PATCH_SCHEMA",
    "REVISION_PLAN_SCHEMA",
    "ReviewDocument",
    "ReviewItem",
    "RevisionCache",
    "RevisionConflictError",
    "RevisionContextPreview",
    "RevisionError",
    "RevisionHistory",
    "RevisionHistoryEntry",
    "RevisionPatch",
    "RevisionPlan",
    "RevisionPlanSummary",
    "RevisionRecord",
    "RevisionRequest",
    "RevisionTarget",
    "apply_patch_to_document",
    "build_revision_plan",
    "cache_key",
    "compute_document_sha256",
    "default_review_path",
    "extract_actionable_items",
    "load_review_document",
    "load_revision_history",
    "load_revision_patch",
    "record_revision",
    "revision_history_path",
    "save_revision_history",
]
