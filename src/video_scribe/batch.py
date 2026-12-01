"""Multi-video and multi-photo collection batch extraction, merging, and provenance."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from video_scribe.cancellation import CancelToken, JobCancelledError, raise_if_cancelled
from video_scribe.config import AppConfig
from video_scribe.export import ReportArtifact, export_document, export_inspection_report
from video_scribe.ingest.images import (
    ALL_IMAGE_EXTENSIONS,
    IMAGE_SEQUENCE_CODEC,
    ImageSortMode,
    _natural_key,
    resolve_image_motion_mode,
)
from video_scribe.ingest.probe import compute_partial_sha256
from video_scribe.ingest.subtitles import (
    AudioTranscriberFn,
    align_subtitles_to_document,
    discover_sidecar_subtitles,
    load_subtitles,
    redact_secrets,
    transcribe_video_audio,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat, ExportOptions, ExportResult
from video_scribe.schemas.pipeline import JobStatus, StitchDecision
from video_scribe.schemas.video import KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore

if TYPE_CHECKING:
    from video_scribe.pipeline import VideoScribePipeline

COLLECTION_MANIFEST_SCHEMA = "video-scribe-collection-manifest/1.0"
COLLECTION_PROVENANCE_SCHEMA = "video-scribe-collection-provenance/1.0"
SUPPORTED_VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".flv", ".wmv"}
)
_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        "work",
        "output",
        "assets",
        "report_thumbs",
        "report_vendor",
        "items",
        "keyframes",
        "batches",
    }
)
BatchSourceKind = Literal["video", "image_dir", "image_files"]
BatchItemStatus = Literal["pending", "running", "done", "failed"]

_FOOTNOTE_REF_RE = re.compile(r"\[\^(\d+)\](?!:)")
_SUPERSCRIPT_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_SUPERSCRIPT_TO_DIGIT = str.maketrans(_SUPERSCRIPT_CHARS, "0123456789")
_DIGIT_TO_SUPERSCRIPT = str.maketrans("0123456789", _SUPERSCRIPT_CHARS)
_SUPERSCRIPT_RUN_RE = re.compile(
    rf"(?<![{_SUPERSCRIPT_CHARS}])([{_SUPERSCRIPT_CHARS}]+)(?![{_SUPERSCRIPT_CHARS}])"
)
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9_-]+")
_SEP_RE = re.compile(r"[_\-]+")


@dataclass(slots=True)
class BatchSourceItem:
    """Single discovered video or photo-group chapter inside a collection."""

    index: int
    item_id: str
    child_job_id: str
    kind: BatchSourceKind
    source_path: Path
    input_paths: list[Path]
    rel_path: str
    chapter_title: str
    source_fingerprint: str
    subtitle_path: Path | None = None


@dataclass(slots=True)
class BatchItemState:
    """Persisted queue state for one item in ``batch_manifest.json``."""

    item_id: str
    child_job_id: str
    index: int
    kind: BatchSourceKind
    rel_path: str
    source_path: str
    chapter_title: str
    source_fingerprint: str
    extract_options_fingerprint: str
    status: BatchItemStatus = "pending"
    keyframe_count: int = 0
    block_count: int = 0
    warning_count: int = 0
    subtitle_footnotes_added: int = 0
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "child_job_id": self.child_job_id,
            "index": self.index,
            "kind": self.kind,
            "rel_path": self.rel_path,
            "source_path": self.source_path,
            "chapter_title": self.chapter_title,
            "source_fingerprint": self.source_fingerprint,
            "extract_options_fingerprint": self.extract_options_fingerprint,
            "status": self.status,
            "keyframe_count": self.keyframe_count,
            "block_count": self.block_count,
            "warning_count": self.warning_count,
            "subtitle_footnotes_added": self.subtitle_footnotes_added,
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BatchItemState:
        status_raw = str(raw.get("status") or "pending")
        status: BatchItemStatus = (
            status_raw if status_raw in {"pending", "running", "done", "failed"} else "pending"  # type: ignore[assignment]
        )
        kind_raw = str(raw.get("kind") or "video")
        kind: BatchSourceKind = (
            kind_raw if kind_raw in {"video", "image_dir", "image_files"} else "video"  # type: ignore[assignment]
        )
        return cls(
            item_id=str(raw.get("item_id") or ""),
            child_job_id=str(raw.get("child_job_id") or ""),
            index=int(raw.get("index") or 0),
            kind=kind,
            rel_path=str(raw.get("rel_path") or ""),
            source_path=str(raw.get("source_path") or ""),
            chapter_title=str(raw.get("chapter_title") or ""),
            source_fingerprint=str(raw.get("source_fingerprint") or ""),
            extract_options_fingerprint=str(raw.get("extract_options_fingerprint") or ""),
            status=status,
            keyframe_count=int(raw.get("keyframe_count") or 0),
            block_count=int(raw.get("block_count") or 0),
            warning_count=int(raw.get("warning_count") or 0),
            subtitle_footnotes_added=int(raw.get("subtitle_footnotes_added") or 0),
            error_message=str(raw.get("error_message") or ""),
        )


@dataclass(slots=True)
class CompletedSourceEntry:
    """Loaded or freshly extracted child chapter ready for collection merging."""

    item: BatchSourceItem
    child_job_id: str
    document: MergedDocument
    keyframes: list[KeyframeRecord]
    decisions: list[StitchDecision]
    child_assets_dir: Path | None


@dataclass(slots=True)
class BatchCollectionResult:
    """Aggregate outcome of ``VideoScribePipeline.batch_extract``."""

    collection_id: str
    title: str
    root_dir: Path
    work_dir: Path
    output_dir: Path
    manifest_path: Path
    provenance_path: Path
    items: list[BatchItemState]
    document: MergedDocument
    export_result: ExportResult
    report_artifact: ReportArtifact | None = None
    warnings: list[str] = field(default_factory=list)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{id(payload)}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def _derive_chapter_title(raw_name: str) -> str:
    cleaned = _SEP_RE.sub(" ", raw_name).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned or raw_name or "Untitled"


def _ascii_slug(name: str, *, max_len: int = 28) -> str:
    slug = _SLUG_INVALID_RE.sub("_", name.casefold()).strip("_-")[:max_len]
    return slug or "src"


def _make_child_job_id(kind: BatchSourceKind, rel_path: str) -> str:
    base_name = "root" if rel_path in {"", "."} else Path(rel_path).stem
    slug = _ascii_slug(base_name, max_len=28)
    rel_hash = hashlib.sha256(f"{kind}:{rel_path}".encode()).hexdigest()[:8]
    return f"{slug}_{rel_hash}"


def _dir_visit_token(resolved: Path) -> tuple[str, Any]:
    try:
        st = resolved.stat()
    except OSError:
        return ("path", os.path.normcase(str(resolved)))
    if st.st_ino:
        return ("ino", (st.st_dev, st.st_ino))
    return ("path", os.path.normcase(str(resolved)))


def _is_within_any(resolved: Path, bases: Sequence[Path]) -> bool:
    for base in bases:
        try:
            if resolved == base or resolved.is_relative_to(base):
                return True
        except (OSError, ValueError):
            continue
    return False


def _is_safe_file_under(path: Path, root: Path, excluded: Sequence[Path]) -> Path | None:
    try:
        if not path.exists() or not path.is_file():
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return None
        if _is_within_any(resolved, excluded):
            return None
        return resolved
    except OSError:
        return None


def _is_excluded_dir(
    path: Path,
    *,
    root: Path,
    excluded: Sequence[Path],
    is_root: bool = False,
) -> bool:
    try:
        if not path.exists() or not path.is_dir():
            return True
        resolved = path.resolve()
    except OSError:
        return True
    if not is_root:
        if path.name.startswith("."):
            return True
        if path.name.lower() in _IGNORED_DIR_NAMES:
            return True
        if not resolved.is_relative_to(root):
            return True
        if (resolved / "state.db").is_file() or (resolved / "batch_manifest.json").is_file():
            return True
    if _is_within_any(resolved, excluded):
        return True
    return False


def _direct_images_in(directory: Path, *, root: Path, excluded: Sequence[Path]) -> list[Path]:
    images: list[Path] = []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    for child in children:
        if child.name.startswith("."):
            continue
        if child.suffix.lower() not in ALL_IMAGE_EXTENSIONS:
            continue
        if _is_safe_file_under(child, root, excluded) is not None:
            images.append(child)
    images.sort(key=lambda p: _natural_key(p.name))
    return images


def _direct_videos_in(directory: Path, *, root: Path, excluded: Sequence[Path]) -> list[Path]:
    videos: list[Path] = []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    for child in children:
        if child.name.startswith("."):
            continue
        if child.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
            continue
        if _is_safe_file_under(child, root, excluded) is not None:
            videos.append(child)
    videos.sort(key=lambda p: _natural_key(p.name))
    return videos


def _compute_source_fingerprint(
    kind: BatchSourceKind,
    rel_path: str,
    source_path: Path,
    input_paths: Sequence[Path],
    *,
    root: Path,
    excluded: Sequence[Path],
) -> str:
    h = hashlib.sha256()
    if kind == "video":
        size = source_path.stat().st_size
        head_hash = compute_partial_sha256(source_path)
        payload = json.dumps(["video", rel_path, size, head_hash], ensure_ascii=False)
    else:
        imgs = (
            _direct_images_in(source_path, root=root, excluded=excluded)
            if kind == "image_dir"
            else sorted(input_paths, key=lambda p: _natural_key(p.name))
        )
        entries = [[img.name, img.stat().st_size] for img in imgs]
        payload = json.dumps([kind, rel_path, entries], ensure_ascii=False)
    h.update(payload.encode("utf-8"))
    return h.hexdigest()


def discover_batch_items(
    input_dir: Path,
    *,
    recursive: bool = False,
    exclude_dirs: Sequence[Path] = (),
) -> list[BatchSourceItem]:
    """Discover mixed videos and photo directories under ``input_dir`` in natural order."""
    target = Path(input_dir)
    if not target.exists():
        raise FileNotFoundError(f"Batch input directory not found: {target}")
    if not target.is_dir():
        raise ValueError(f"Batch input path must be a directory: {target}")

    root = target.resolve()
    excluded: list[Path] = []
    for ex in exclude_dirs:
        try:
            excluded.append(Path(ex).resolve())
        except OSError:
            continue

    # Tuple: (kind, source_path, input_paths, rel_path, sort_key_text, chapter_title)
    candidates: list[tuple[BatchSourceKind, Path, list[Path], str, str, str]] = []

    if not recursive:
        root_videos = _direct_videos_in(root, root=root, excluded=excluded)
        for vf in root_videos:
            candidates.append(
                ("video", vf, [vf], vf.name, vf.name, _derive_chapter_title(vf.stem))
            )

        for child in sorted(root.iterdir(), key=lambda p: _natural_key(p.name)):
            if not child.is_dir():
                continue
            if _is_excluded_dir(child, root=root, excluded=excluded):
                continue
            sub_images = _direct_images_in(child, root=root, excluded=excluded)
            if sub_images:
                candidates.append(
                    (
                        "image_dir",
                        child,
                        [child],
                        child.name,
                        child.name,
                        _derive_chapter_title(child.name),
                    )
                )

        loose_images = _direct_images_in(root, root=root, excluded=excluded)
        if loose_images:
            if not candidates:
                candidates.append(
                    (
                        "image_dir",
                        root,
                        [root],
                        ".",
                        root.name,
                        _derive_chapter_title(root.name),
                    )
                )
            else:
                candidates.append(
                    (
                        "image_files",
                        root,
                        loose_images,
                        ".",
                        loose_images[0].name,
                        _derive_chapter_title(root.name),
                    )
                )
    else:
        visited: set[tuple[str, Any]] = set()
        # Walk tree collecting dirs first so we know whether a dir has descendant media.
        walked_dirs: list[Path] = []

        def _walk(cur: Path, *, is_root: bool = False) -> None:
            if _is_excluded_dir(cur, root=root, excluded=excluded, is_root=is_root):
                return
            token = _dir_visit_token(cur.resolve())
            if token in visited:
                return
            visited.add(token)
            walked_dirs.append(cur)
            try:
                subdirs = [p for p in cur.iterdir() if p.is_dir()]
            except OSError:
                return
            for sub in sorted(subdirs, key=lambda p: _natural_key(p.name)):
                _walk(sub, is_root=False)

        _walk(root, is_root=True)

        dir_videos: dict[Path, list[Path]] = {}
        dir_images: dict[Path, list[Path]] = {}
        for d in walked_dirs:
            dir_videos[d] = _direct_videos_in(d, root=root, excluded=excluded)
            dir_images[d] = _direct_images_in(d, root=root, excluded=excluded)

        def _has_child_media(parent_dir: Path) -> bool:
            parent_res = parent_dir.resolve()
            for other in walked_dirs:
                if other == parent_dir:
                    continue
                other_res = other.resolve()
                try:
                    if not other_res.is_relative_to(parent_res):
                        continue
                except ValueError:
                    continue
                if dir_videos.get(other) or dir_images.get(other):
                    return True
            return False

        for d in walked_dirs:
            d_res = d.resolve()
            rel_dir = "." if d_res == root else d_res.relative_to(root).as_posix()
            for vf in dir_videos[d]:
                vf_rel = vf.resolve().relative_to(root).as_posix()
                candidates.append(
                    (
                        "video",
                        vf,
                        [vf],
                        vf_rel,
                        vf_rel,
                        _derive_chapter_title(vf.stem),
                    )
                )
            imgs = dir_images[d]
            if imgs:
                is_leaf_photo_dir = not dir_videos[d] and not _has_child_media(d)
                if is_leaf_photo_dir:
                    sort_key = d.name if rel_dir == "." else rel_dir
                    candidates.append(
                        (
                            "image_dir",
                            d,
                            [d],
                            rel_dir,
                            sort_key,
                            _derive_chapter_title(d.name),
                        )
                    )
                else:
                    first_rel = imgs[0].resolve().relative_to(root).as_posix()
                    candidates.append(
                        (
                            "image_files",
                            d,
                            imgs,
                            rel_dir,
                            first_rel,
                            _derive_chapter_title(d.name),
                        )
                    )

    if not candidates:
        raise ValueError(f"No supported videos or image directories found under {target}")

    candidates.sort(key=lambda c: _natural_key(c[4]))
    items: list[BatchSourceItem] = []
    for idx, (kind, src_path, input_paths, rel_path, _sort_key, chapter_title) in enumerate(
        candidates
    ):
        base_name = "root" if rel_path == "." else Path(rel_path).stem
        slug = _ascii_slug(base_name, max_len=28)
        child_job_id = _make_child_job_id(kind, rel_path)
        fp = _compute_source_fingerprint(
            kind,
            rel_path,
            src_path,
            input_paths,
            root=root,
            excluded=excluded,
        )
        sidecar = discover_sidecar_subtitles(src_path) if kind == "video" else None
        items.append(
            BatchSourceItem(
                index=idx,
                item_id=f"item_{idx + 1:03d}_{slug}",
                child_job_id=child_job_id,
                kind=kind,
                source_path=src_path,
                input_paths=input_paths,
                rel_path=rel_path,
                chapter_title=chapter_title,
                source_fingerprint=fp,
                subtitle_path=sidecar,
            )
        )
    return items


def load_stitch_decisions(work_dir: Path) -> list[StitchDecision]:
    """Load persisted ``stitch_decisions.json`` from a child work dir without touching store.py."""
    path = Path(work_dir) / "stitch_decisions.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    decisions: list[StitchDecision] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            decisions.append(StitchDecision.model_validate(entry))
        except Exception:
            continue
    return decisions


def _shift_provenance(
    prov: ProvenanceRef | None,
    *,
    prefix: str,
    ts_offset: float,
) -> ProvenanceRef | None:
    if prov is None:
        return None
    start = round(ts_offset + float(prov.timestamp_start), 4)
    end = round(ts_offset + float(prov.timestamp_end), 4)
    return ProvenanceRef(
        frame_ids=[f"{prefix}_{fid}" for fid in prov.frame_ids],
        timestamp_start=start,
        timestamp_end=max(start, end),
        batch_id=f"{prefix}_{prov.batch_id}" if prov.batch_id else None,
    )


def _offset_footnote_markers(text: str, *, offset: int, local_count: int) -> str:
    if offset <= 0 or local_count <= 0 or not text:
        return text

    def _repl_bracket(match: re.Match[str]) -> str:
        n = int(match.group(1))
        if 1 <= n <= local_count:
            return f"[^{n + offset}]"
        return match.group(0)

    def _repl_super(match: re.Match[str]) -> str:
        run = match.group(1)
        digits = run.translate(_SUPERSCRIPT_TO_DIGIT)
        if digits.isdigit():
            n = int(digits)
            if 1 <= n <= local_count:
                return str(n + offset).translate(_DIGIT_TO_SUPERSCRIPT)
        return run

    updated = _FOOTNOTE_REF_RE.sub(_repl_bracket, text)
    return _SUPERSCRIPT_RUN_RE.sub(_repl_super, updated)


def _resolve_child_figure_asset(
    figure_asset_path: str,
    child_assets_dir: Path | None,
) -> Path | None:
    if child_assets_dir is None or not child_assets_dir.is_dir():
        return None
    normalized = figure_asset_path.strip().replace("\\", "/")
    if not normalized or "\x00" in normalized:
        return None
    raw_path = Path(normalized)
    if raw_path.is_absolute() or raw_path.drive or raw_path.anchor or ".." in raw_path.parts:
        return None
    rel_sub = normalized[7:] if normalized.startswith("assets/") else normalized
    if not rel_sub:
        return None
    assets_root = child_assets_dir.resolve()
    candidates = [assets_root / rel_sub, assets_root / Path(rel_sub).name]
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_relative_to(assets_root) and resolved.is_file():
                return resolved
        except OSError:
            continue
    return None


def merge_collection_documents(
    *,
    collection_id: str,
    title: str,
    root_dir: Path,
    entries: Sequence[CompletedSourceEntry],
    merged_assets_dir: Path,
) -> tuple[MergedDocument, list[KeyframeRecord], list[StitchDecision], dict[str, Any]]:
    """Merge per-source documents into one collision-free collection IR + provenance."""
    # Clean stale assets from any prior run in merged_assets_dir.
    if merged_assets_dir.exists():
        for stale in list(merged_assets_dir.iterdir()):
            try:
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
                else:
                    stale.unlink(missing_ok=True)
            except OSError:
                continue
    merged_assets_dir.mkdir(parents=True, exist_ok=True)

    merged_blocks: list[DocumentBlock] = []
    merged_keyframes: list[KeyframeRecord] = []
    merged_decisions: list[StitchDecision] = []
    provenance_records: list[dict[str, Any]] = []
    warnings: list[str] = []

    cumulative_ts = 0.0
    global_seq = 0
    cumulative_footnotes = 0
    first_collection_prov: ProvenanceRef | None = None

    # Insert placeholder H1 title at index 0; fill provenance once first source is processed.
    title_block = DocumentBlock(
        block_type=BlockType.HEADING,
        heading_level=1,
        text=title,
        provenance=None,
        confidence=1.0,
    )
    merged_blocks.append(title_block)
    provenance_records.append(
        {
            "global_block_id": "",
            "source_index": -1,
            "item_id": "__collection_title__",
            "source_kind": "collection",
            "source_path": str(root_dir),
            "chapter_title": title,
            "child_job_id": collection_id,
            "local_block_id": "",
            "local_frame_ids": [],
            "local_timestamp_start": 0.0,
            "local_timestamp_end": 0.0,
            "global_timestamp_start": 0.0,
            "global_timestamp_end": 0.0,
        }
    )

    source_modes: set[MotionMode] = set()
    for source_idx, entry in enumerate(entries):
        prefix = f"s{source_idx + 1:03d}"
        source_modes.add(entry.document.detected_mode)
        for w in entry.document.warnings:
            warnings.append(f"[{entry.item.chapter_title}] {w}")

        ordered_kfs = sorted(entry.keyframes, key=lambda kf: (kf.seq_index, kf.timestamp_sec))
        local_max_ts = max(
            [
                *(float(kf.timestamp_sec) for kf in ordered_kfs),
                *(
                    float(b.provenance.timestamp_end)
                    for b in entry.document.blocks
                    if b.provenance is not None
                ),
            ],
            default=0.0,
        )

        shifted_kfs: list[KeyframeRecord] = []
        for kf in ordered_kfs:
            shifted_kf = kf.model_copy(
                deep=True,
                update={
                    "frame_id": f"{prefix}_{kf.frame_id}",
                    "seq_index": global_seq,
                    "timestamp_sec": round(cumulative_ts + float(kf.timestamp_sec), 4),
                },
            )
            shifted_kfs.append(shifted_kf)
            merged_keyframes.append(shifted_kf)
            global_seq += 1

        for dec in entry.decisions:
            merged_decisions.append(
                dec.model_copy(
                    deep=True,
                    update={
                        "left_batch_id": f"{prefix}_{dec.left_batch_id}",
                        "right_batch_id": f"{prefix}_{dec.right_batch_id}",
                    },
                )
            )

        # Compute valid provenance fallback for chapter divider heading.
        first_prov_shifted: ProvenanceRef | None = None
        for b in entry.document.blocks:
            if b.provenance is not None:
                first_prov_shifted = _shift_provenance(
                    b.provenance, prefix=prefix, ts_offset=cumulative_ts
                )
                break
        if first_prov_shifted is None and shifted_kfs:
            first_prov_shifted = ProvenanceRef(
                frame_ids=[shifted_kfs[0].frame_id],
                timestamp_start=shifted_kfs[0].timestamp_sec,
                timestamp_end=shifted_kfs[0].timestamp_sec,
            )
        if first_collection_prov is None and first_prov_shifted is not None:
            first_collection_prov = first_prov_shifted.model_copy(deep=True)

        # Guard empty source documents cleanly.
        src_blocks = entry.document.blocks
        first_matches_chapter = (
            bool(src_blocks)
            and src_blocks[0].block_type == BlockType.HEADING
            and " ".join(src_blocks[0].text.split()).casefold()
            == entry.item.chapter_title.casefold()
        )

        if not first_matches_chapter:
            chapter_block = DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=2,
                text=entry.item.chapter_title,
                provenance=first_prov_shifted.model_copy(deep=True)
                if first_prov_shifted is not None
                else None,
                confidence=1.0,
            )
            merged_blocks.append(chapter_block)
            provenance_records.append(
                {
                    "global_block_id": "",
                    "source_index": source_idx,
                    "item_id": entry.item.item_id,
                    "source_kind": entry.item.kind,
                    "source_path": str(entry.item.source_path),
                    "chapter_title": entry.item.chapter_title,
                    "child_job_id": entry.child_job_id,
                    "local_block_id": "__chapter_divider__",
                    "local_frame_ids": [ordered_kfs[0].frame_id] if ordered_kfs else [],
                    "local_timestamp_start": 0.0,
                    "local_timestamp_end": 0.0,
                    "global_timestamp_start": first_prov_shifted.timestamp_start
                    if first_prov_shifted
                    else round(cumulative_ts, 4),
                    "global_timestamp_end": first_prov_shifted.timestamp_end
                    if first_prov_shifted
                    else round(cumulative_ts, 4),
                }
            )
            min_lvl = min(
                (b.heading_level or 2 for b in src_blocks if b.block_type == BlockType.HEADING),
                default=2,
            )
            level_shift = max(0, 3 - min_lvl)
        else:
            first_lvl = src_blocks[0].heading_level or 2
            level_shift = 2 - first_lvl

        local_footnote_count = sum(1 for b in src_blocks if b.block_type == BlockType.FOOTNOTE)

        for b_idx, orig_block in enumerate(src_blocks):
            blk = orig_block.model_copy(deep=True)
            local_prov = orig_block.provenance
            shifted_prov = _shift_provenance(
                local_prov, prefix=prefix, ts_offset=cumulative_ts
            )
            blk.provenance = shifted_prov

            if blk.block_type == BlockType.HEADING:
                raw_lvl = blk.heading_level or 2
                if first_matches_chapter and b_idx == 0:
                    blk.heading_level = 2
                elif first_matches_chapter:
                    blk.heading_level = max(3, min(6, raw_lvl + level_shift))
                else:
                    blk.heading_level = max(3, min(6, raw_lvl + level_shift))

            if (
                cumulative_footnotes > 0
                and local_footnote_count > 0
                and blk.block_type
                not in {BlockType.CODE, BlockType.EQUATION, BlockType.FOOTNOTE}
            ):
                blk.text = _offset_footnote_markers(
                    blk.text, offset=cumulative_footnotes, local_count=local_footnote_count
                )
                if blk.block_type == BlockType.TABLE:
                    blk.table_headers = [
                        _offset_footnote_markers(
                            c, offset=cumulative_footnotes, local_count=local_footnote_count
                        )
                        for c in blk.table_headers
                    ]
                    blk.table_rows = [
                        [
                            _offset_footnote_markers(
                                c,
                                offset=cumulative_footnotes,
                                local_count=local_footnote_count,
                            )
                            for c in row
                        ]
                        for row in blk.table_rows
                    ]

            if blk.block_type == BlockType.FIGURE:
                if blk.figure_frame_id:
                    blk.figure_frame_id = f"{prefix}_{blk.figure_frame_id}"
                if blk.figure_asset_path:
                    resolved_asset = _resolve_child_figure_asset(
                        blk.figure_asset_path, entry.child_assets_dir
                    )
                    if resolved_asset is not None:
                        dest_name = f"{prefix}_{resolved_asset.name}"
                        dest_path = merged_assets_dir / dest_name
                        shutil.copy2(resolved_asset, dest_path)
                        blk.figure_asset_path = f"assets/{dest_name}"
                    else:
                        warnings.append(
                            f"[{entry.item.chapter_title}] Figure asset missing or rejected "
                            f"for {orig_block.block_id}: {blk.figure_asset_path}"
                        )
                        blk.figure_asset_path = None

            merged_blocks.append(blk)
            provenance_records.append(
                {
                    "global_block_id": "",
                    "source_index": source_idx,
                    "item_id": entry.item.item_id,
                    "source_kind": entry.item.kind,
                    "source_path": str(entry.item.source_path),
                    "chapter_title": entry.item.chapter_title,
                    "child_job_id": entry.child_job_id,
                    "local_block_id": orig_block.block_id,
                    "local_frame_ids": list(local_prov.frame_ids) if local_prov else [],
                    "local_timestamp_start": float(local_prov.timestamp_start)
                    if local_prov
                    else 0.0,
                    "local_timestamp_end": float(local_prov.timestamp_end)
                    if local_prov
                    else 0.0,
                    "global_timestamp_start": float(shifted_prov.timestamp_start)
                    if shifted_prov
                    else round(cumulative_ts, 4),
                    "global_timestamp_end": float(shifted_prov.timestamp_end)
                    if shifted_prov
                    else round(cumulative_ts, 4),
                }
            )

        cumulative_footnotes += local_footnote_count
        cumulative_ts += max(local_max_ts, 1.0) + 1.0

    if first_collection_prov is not None:
        merged_blocks[0].provenance = first_collection_prov

    for seq, blk in enumerate(merged_blocks, start=1):
        gid = f"blk_{seq:05d}"
        blk.block_id = gid
        provenance_records[seq - 1]["global_block_id"] = gid

    if source_modes == {MotionMode.PAGE_FLIP}:
        detected_mode = MotionMode.PAGE_FLIP
    elif source_modes == {MotionMode.SCROLL}:
        detected_mode = MotionMode.SCROLL
    else:
        detected_mode = MotionMode.AUTO

    merged_doc = MergedDocument(
        job_id=collection_id,
        title=title,
        source_video=str(root_dir),
        detected_mode=detected_mode,
        blocks=merged_blocks,
        total_keyframes=len(merged_keyframes),
        total_batches=sum(e.document.total_batches for e in entries),
        deduplicated_blocks=sum(e.document.deduplicated_blocks for e in entries),
        healed_boundaries=sum(e.document.healed_boundaries for e in entries),
        llm_arbitrated_boundaries=sum(e.document.llm_arbitrated_boundaries for e in entries),
        warnings=warnings,
    )

    collection_provenance = {
        "schema_version": COLLECTION_PROVENANCE_SCHEMA,
        "collection_id": collection_id,
        "title": title,
        "root_dir": str(root_dir),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sources": [
            {
                "source_index": i,
                "prefix": f"s{i + 1:03d}",
                "item_id": e.item.item_id,
                "child_job_id": e.child_job_id,
                "kind": e.item.kind,
                "rel_path": e.item.rel_path,
                "source_path": str(e.item.source_path),
                "chapter_title": e.item.chapter_title,
                "keyframe_count": len(e.keyframes),
                "block_count": len(e.document.blocks),
            }
            for i, e in enumerate(entries)
        ],
        "blocks": provenance_records,
    }
    return merged_doc, merged_keyframes, merged_decisions, collection_provenance


def _compute_extract_options_fingerprint(
    kind: BatchSourceKind,
    *,
    mode: MotionMode,
    sort_mode: ImageSortMode,
    child_config: AppConfig,
) -> str:
    if kind == "video":
        payload = ["video", mode.value, child_config.ingest.photo_enhance]
    else:
        payload = [
            kind,
            resolve_image_motion_mode(mode).value,
            sort_mode,
            bool(child_config.ingest.photo_dedup_burst),
            child_config.ingest.photo_dewarp,
            child_config.ingest.photo_enhance,
        ]
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def _plain_collection_id(value: str) -> str:
    name = value.strip()
    if not name or name in {".", ".."} or any(c in name for c in ("/", "\\", "\x00")):
        raise ValueError(f"Unsafe collection id {value!r}: must be a plain directory name")
    if Path(name).anchor or Path(name).is_absolute():
        raise ValueError(f"Unsafe collection id {value!r}: must be a plain directory name")
    return name


def run_batch_collection(
    parent_pipeline: VideoScribePipeline,
    input_dir: Path,
    *,
    collection_id: str | None = None,
    title: str | None = None,
    recursive: bool = False,
    mode: MotionMode = MotionMode.AUTO,
    sort_mode: ImageSortMode = "auto",
    work_dir: Path | None = None,
    output_dir: Path | None = None,
    export_options: ExportOptions | None = None,
    photo_enhance: str | None = None,
    dedup_burst: bool | None = None,
    dewarp: str | None = None,
    subtitles: str = "off",
    asr_model: str | None = None,
    asr_base_url: str | None = None,
    asr_api_key: str | None = None,
    asr_language: str | None = None,
    asr_force: bool = False,
    include_toc: bool = True,
    generate_report: bool = True,
    report_locale: str = "zh",
    continue_on_error: bool = False,
    transcriber_fn: AudioTranscriberFn | None = None,
    progress: Callable[[str], None] | None = None,
    cancel_token: CancelToken | None = None,
) -> BatchCollectionResult:
    """Execute resumable mixed-source batch extraction, merging, and unified export."""
    from video_scribe.pipeline import PipelineError, VideoScribePipeline, _accepts_keyword

    notify = progress or (lambda _msg: None)
    sub_mode = subtitles.strip().lower()
    if sub_mode not in {"off", "auto"}:
        raise PipelineError(f"Invalid subtitles mode {subtitles!r}; expected 'off' or 'auto'")
    subtitles_enabled = sub_mode == "auto" or bool(asr_model) or transcriber_fn is not None

    root_path = Path(input_dir)
    if not root_path.exists():
        raise PipelineError(f"Batch input directory not found: {root_path}")
    if not root_path.is_dir():
        raise PipelineError(f"Batch input path must be a directory: {root_path}")
    root_resolved = root_path.resolve()

    resolved_title = (title or "").strip() or _derive_chapter_title(root_resolved.name)
    if collection_id is not None:
        try:
            resolved_collection_id = _plain_collection_id(collection_id)
        except ValueError as exc:
            raise PipelineError(str(exc)) from exc
    elif work_dir is not None:
        try:
            resolved_collection_id = _plain_collection_id(Path(work_dir).name)
        except ValueError as exc:
            raise PipelineError(str(exc)) from exc
    else:
        slug = _ascii_slug(root_resolved.name, max_len=24)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        resolved_collection_id = f"batch_{slug}_{stamp}"

    collection_work_dir = (
        Path(work_dir)
        if work_dir is not None
        else parent_pipeline.work_root / resolved_collection_id
    )
    collection_output_dir = (
        Path(output_dir) if output_dir is not None else collection_work_dir / "output"
    )
    manifest_path = collection_work_dir / "batch_manifest.json"
    child_work_root = collection_work_dir / "items"

    # Load and validate existing batch manifest on resume.
    prior_by_child_id: dict[str, BatchItemState] = {}
    prior_by_rel_kind: dict[tuple[str, str], BatchItemState] = {}
    if manifest_path.is_file():
        try:
            existing_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PipelineError(f"Corrupt batch manifest {manifest_path}: {exc}") from exc
        if isinstance(existing_raw, dict):
            existing_root = existing_raw.get("root_dir")
            if existing_root:
                try:
                    existing_resolved = Path(str(existing_root)).resolve()
                except OSError:
                    existing_resolved = Path(str(existing_root))
                if os.path.normcase(str(existing_resolved)) != os.path.normcase(
                    str(root_resolved)
                ):
                    raise PipelineError(
                        f"Work directory {collection_work_dir} belongs to a different "
                        f"collection root ({existing_root}); choose a new --job-id/--work-dir"
                    )
            for raw_item in existing_raw.get("items", []):
                if isinstance(raw_item, dict):
                    st = BatchItemState.from_dict(raw_item)
                    if st.child_job_id:
                        prior_by_child_id[st.child_job_id] = st
                    if st.rel_path:
                        prior_by_rel_kind[(st.rel_path, st.kind)] = st

    try:
        items = discover_batch_items(
            root_resolved,
            recursive=recursive,
            exclude_dirs=[collection_work_dir, collection_output_dir],
        )
    except (FileNotFoundError, ValueError) as exc:
        raise PipelineError(str(exc)) from exc

    # Build child pipeline config propagating overrides without redundant child exports.
    child_config = parent_pipeline.config.model_copy(deep=True)
    if photo_enhance is not None:
        child_config.ingest.photo_enhance = photo_enhance  # type: ignore[assignment]
        child_config.recognition.photo_enhance = photo_enhance  # type: ignore[assignment]
        child_config.export.photo_enhance = photo_enhance  # type: ignore[assignment]
    if dedup_burst is not None:
        child_config.ingest.photo_dedup_burst = bool(dedup_burst)
    if dewarp is not None:
        child_config.ingest.photo_dewarp = dewarp  # type: ignore[assignment]
    child_config.export.formats = [ExportFormat.JSON_IR]
    child_config.export.include_provenance_json = False

    child_pipeline = VideoScribePipeline(
        child_config,
        work_root=child_work_root,
        recognizer=parent_pipeline.recognizer,
        detector_factory=parent_pipeline.detector_factory,
        stitcher_factory=parent_pipeline.stitcher_factory,
        progress=notify,
    )

    effective_rec = parent_pipeline._effective_recognition_config()
    effective_asr_base_url = (asr_base_url or effective_rec.base_url).strip()
    effective_asr_key = (
        asr_api_key
        if asr_api_key is not None
        else (
            effective_rec.api_key
            or os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", "")
            or os.environ.get("OPENAI_API_KEY", "")
        )
    ).strip()
    secrets_to_redact = [
        effective_rec.api_key,
        effective_asr_key,
        os.environ.get("VIDEO_SCRIBE_VLM_API_KEY", ""),
        os.environ.get("OPENAI_API_KEY", ""),
    ]

    item_states: list[BatchItemState] = []
    for item in items:
        opts_fp = _compute_extract_options_fingerprint(
            item.kind, mode=mode, sort_mode=sort_mode, child_config=child_config
        )
        prior = prior_by_child_id.get(item.child_job_id) or prior_by_rel_kind.get(
            (item.rel_path, item.kind)
        )
        reuse_done = (
            prior is not None
            and prior.status == "done"
            and prior.source_fingerprint == item.source_fingerprint
            and prior.extract_options_fingerprint == opts_fp
        )
        state = BatchItemState(
            item_id=item.item_id,
            child_job_id=item.child_job_id,
            index=item.index,
            kind=item.kind,
            rel_path=item.rel_path,
            source_path=str(item.source_path),
            chapter_title=item.chapter_title,
            source_fingerprint=item.source_fingerprint,
            extract_options_fingerprint=opts_fp,
            status="done" if reuse_done else "pending",
            keyframe_count=prior.keyframe_count if reuse_done and prior else 0,
            block_count=prior.block_count if reuse_done and prior else 0,
            warning_count=prior.warning_count if reuse_done and prior else 0,
        )
        item_states.append(state)

    def _save_manifest(collection_status: str = "running") -> None:
        _atomic_write_json(
            manifest_path,
            {
                "schema_version": COLLECTION_MANIFEST_SCHEMA,
                "collection_id": resolved_collection_id,
                "title": resolved_title,
                "root_dir": str(root_resolved),
                "output_dir": str(collection_output_dir),
                "status": collection_status,
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "items": [st.to_dict() for st in item_states],
            },
        )

    def _check_cancel() -> None:
        try:
            raise_if_cancelled(cancel_token)
        except JobCancelledError as exc:
            _save_manifest("paused" if exc.reason == "paused" else "cancelled")
            raise

    collection_work_dir.mkdir(parents=True, exist_ok=True)
    child_work_root.mkdir(parents=True, exist_ok=True)
    _save_manifest("running")

    completed_entries: list[CompletedSourceEntry] = []
    collection_warnings: list[str] = []

    for item, state in zip(items, item_states, strict=True):
        try:
            raise_if_cancelled(cancel_token)
        except JobCancelledError as exc:
            _save_manifest("paused" if exc.reason == "paused" else "cancelled")
            raise
        child_dir = child_work_root / item.child_job_id
        child_db = child_dir / "state.db"
        child_out = child_dir / "output"
        prior = prior_by_child_id.get(item.child_job_id) or prior_by_rel_kind.get(
            (item.rel_path, item.kind)
        )

        doc: MergedDocument | None = None
        keyframes: list[KeyframeRecord] = []
        decisions: list[StitchDecision] = []
        child_assets_dir: Path | None = None
        video_duration_sec: float | None = None

        # Fast-path resume skip: reload already completed item without re-calling VLM/FFmpeg.
        if state.status == "done" and child_db.is_file():
            store = JobStore(child_dir)
            child_manifest = store.load_manifest()
            cached_doc = store.load_merged_document()
            if (
                child_manifest is not None
                and child_manifest.status == JobStatus.COMPLETED
                and cached_doc is not None
            ):
                notify(
                    f"[batch {item.index + 1}/{len(items)}] Skipping completed "
                    f"{item.chapter_title} ({item.child_job_id})"
                )
                doc = cached_doc
                keyframes = store.load_keyframes()
                decisions = load_stitch_decisions(child_dir)
                child_assets_dir = store.assets_dir if store.assets_dir.is_dir() else None
                video_duration_sec = float(child_manifest.video_meta.duration_sec)

        if doc is None:
            # Check stale child directory before running extraction/resume.
            if child_dir.exists():
                stale = False
                if prior is not None and (
                    prior.source_fingerprint != item.source_fingerprint
                    or prior.extract_options_fingerprint != state.extract_options_fingerprint
                ):
                    stale = True
                elif child_db.is_file():
                    existing_store = JobStore(child_dir)
                    cm = existing_store.load_manifest()
                    if cm is None:
                        stale = True
                    elif item.kind == "video" and cm.video_meta.codec == IMAGE_SEQUENCE_CODEC:
                        stale = True
                    elif item.kind != "video" and cm.video_meta.codec != IMAGE_SEQUENCE_CODEC:
                        stale = True
                if stale:
                    shutil.rmtree(child_dir)

            state.status = "running"
            state.error_message = ""
            _save_manifest("running")
            notify(
                f"[batch {item.index + 1}/{len(items)}] Extracting {item.kind}: "
                f"{item.chapter_title} ({item.rel_path})"
            )
            try:
                if item.kind == "video":
                    try:
                        res = child_pipeline.extract(
                            item.source_path,
                            job_id=item.child_job_id,
                            mode=mode,
                            output_dir=child_out,
                            photo_enhance=photo_enhance,
                            **(
                                {"cancel_token": cancel_token}
                                if _accepts_keyword(
                                    child_pipeline.extract, "cancel_token"
                                )
                                else {}
                            ),
                        )
                    except PipelineError as exc:
                        if "sha256_head" in str(exc) or "different video" in str(exc):
                            shutil.rmtree(child_dir, ignore_errors=True)
                            res = child_pipeline.extract(
                                item.source_path,
                                job_id=item.child_job_id,
                                mode=mode,
                                output_dir=child_out,
                                photo_enhance=photo_enhance,
                                **(
                                    {"cancel_token": cancel_token}
                                    if _accepts_keyword(
                                        child_pipeline.extract, "cancel_token"
                                    )
                                    else {}
                                ),
                            )
                        else:
                            raise
                else:
                    try:
                        res = child_pipeline.extract_images(
                            item.input_paths,
                            job_id=item.child_job_id,
                            mode=mode,
                            sort_mode=sort_mode,
                            recursive=False,
                            output_dir=child_out,
                            photo_enhance=photo_enhance,
                            dedup_burst=dedup_burst,
                            dewarp=dewarp,
                            **(
                                {"cancel_token": cancel_token}
                                if _accepts_keyword(
                                    child_pipeline.extract_images, "cancel_token"
                                )
                                else {}
                            ),
                        )
                    except PipelineError as exc:
                        if "sha256_head" in str(exc) or "different image" in str(exc):
                            shutil.rmtree(child_dir, ignore_errors=True)
                            res = child_pipeline.extract_images(
                                item.input_paths,
                                job_id=item.child_job_id,
                                mode=mode,
                                sort_mode=sort_mode,
                                recursive=False,
                                output_dir=child_out,
                                photo_enhance=photo_enhance,
                                dedup_burst=dedup_burst,
                                dewarp=dewarp,
                                **(
                                    {"cancel_token": cancel_token}
                                    if _accepts_keyword(
                                        child_pipeline.extract_images, "cancel_token"
                                    )
                                    else {}
                                ),
                            )
                        else:
                            raise

                doc = res.document
                keyframes = list(res.keyframes)
                decisions = load_stitch_decisions(res.work_dir)
                assets_candidate = res.work_dir / "assets"
                child_assets_dir = assets_candidate if assets_candidate.is_dir() else None
                video_duration_sec = float(res.manifest.video_meta.duration_sec)
                state.status = "done"
                state.keyframe_count = len(keyframes)
                state.block_count = len(doc.blocks)
                state.warning_count = len(doc.warnings)
                _save_manifest("running")
            except JobCancelledError as exc:
                state.status = "paused" if exc.reason == "paused" else "cancelled"
                state.error_message = f"{exc.__class__.__name__}: {exc}"[:2000]
                _save_manifest("paused" if exc.reason == "paused" else "cancelled")
                raise
            except Exception as exc:
                safe_err = redact_secrets(f"{exc.__class__.__name__}: {exc}", secrets_to_redact)[
                    :2000
                ]
                state.status = "failed"
                state.error_message = safe_err
                _save_manifest("failed" if not continue_on_error else "running")
                if not continue_on_error:
                    raise
                collection_warnings.append(
                    f"[{item.chapter_title}] Failed ({item.rel_path}): {safe_err}"
                )
                continue

        # Optional in-memory subtitle/ASR footnote alignment for video sources ONLY.
        aligned_doc = doc
        state.subtitle_footnotes_added = 0
        if item.kind == "video" and subtitles_enabled:
            try:
                cues = []
                sidecar = discover_sidecar_subtitles(item.source_path)
                if sidecar is not None and not asr_force:
                    cues = load_subtitles(sidecar)
                elif asr_model or transcriber_fn is not None:
                    cues, _cached = transcribe_video_audio(
                        item.source_path,
                        cache_dir=child_dir,
                        base_url=effective_asr_base_url,
                        api_key=effective_asr_key,
                        model=asr_model or "whisper-1",
                        language=asr_language,
                        timeout_sec=parent_pipeline.config.recognition.request_timeout_sec,
                        transcriber_fn=transcriber_fn,
                    )
                if cues:
                    aligned_doc, added = align_subtitles_to_document(
                        doc,
                        cues,
                        video_duration_sec=video_duration_sec,
                    )
                    state.subtitle_footnotes_added = added
                    state.block_count = len(aligned_doc.blocks)
            except JobCancelledError:
                raise
            except Exception as exc:
                safe_warn = redact_secrets(f"{exc.__class__.__name__}: {exc}", secrets_to_redact)
                collection_warnings.append(
                    f"[{item.chapter_title}] Subtitle/ASR alignment skipped: {safe_warn}"
                )

        completed_entries.append(
            CompletedSourceEntry(
                item=item,
                child_job_id=item.child_job_id,
                document=aligned_doc,
                keyframes=keyframes,
                decisions=decisions,
                child_assets_dir=child_assets_dir,
            )
        )

    if not completed_entries:
        _save_manifest("failed")
        raise PipelineError(
            f"All {len(items)} items in collection {resolved_collection_id!r} failed"
        )

    try:
        _check_cancel()
        merged_assets_dir = collection_work_dir / "assets"
        merged_doc, merged_keyframes, merged_decisions, provenance_payload = (
            merge_collection_documents(
                collection_id=resolved_collection_id,
                title=resolved_title,
                root_dir=root_resolved,
                entries=completed_entries,
                merged_assets_dir=merged_assets_dir,
            )
        )
        if collection_warnings:
            merged_doc.warnings.extend(collection_warnings)

        effective_export = (
            export_options if export_options is not None else parent_pipeline.config.export
        )
        _check_cancel()
        export_result = export_document(
            merged_doc,
            collection_output_dir,
            effective_export,
            source_assets_dir=merged_assets_dir,
            include_toc=include_toc,
            cancel_token=cancel_token,
        )
    except JobCancelledError as exc:
        _save_manifest("paused" if exc.reason == "paused" else "cancelled")
        raise

    _check_cancel()
    provenance_path = collection_output_dir / "collection_provenance.json"
    _atomic_write_json(provenance_path, provenance_payload)

    report_artifact: ReportArtifact | None = None
    if generate_report:
        _check_cancel()
        report_artifact = export_inspection_report(
            merged_doc,
            collection_output_dir,
            keyframes=merged_keyframes,
            stitch_decisions=merged_decisions,
            source_assets_dir=merged_assets_dir,
            locale=report_locale,
        )

    _check_cancel()
    _save_manifest("completed")
    return BatchCollectionResult(
        collection_id=resolved_collection_id,
        title=resolved_title,
        root_dir=root_resolved,
        work_dir=collection_work_dir,
        output_dir=collection_output_dir,
        manifest_path=manifest_path,
        provenance_path=provenance_path,
        items=item_states,
        document=merged_doc,
        export_result=export_result,
        report_artifact=report_artifact,
        warnings=list(merged_doc.warnings),
    )
