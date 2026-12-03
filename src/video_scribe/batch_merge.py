"""Cross-source merging, provenance, and discovery helpers for batch collections.

Split out of :mod:`video_scribe.batch` (Phase 14.5) so the orchestration module
stays under its 900-line budget; every public symbol here is re-exported there.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from video_scribe.ingest.images import ALL_IMAGE_EXTENSIONS, _natural_key
from video_scribe.ingest.probe import compute_partial_sha256
from video_scribe.ingest.subtitles import discover_sidecar_subtitles
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    PrivacyViewMetadata,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import StitchDecision
from video_scribe.schemas.video import KeyframeRecord, MotionMode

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
class CompletedSourceEntry:
    """Loaded or freshly extracted child chapter ready for collection merging."""

    item: BatchSourceItem
    child_job_id: str
    document: MergedDocument
    keyframes: list[KeyframeRecord]
    decisions: list[StitchDecision]
    child_assets_dir: Path | None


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
        except ValidationError:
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


def _opaque_path_id(prefix: str, value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:16]}"


def _merge_privacy_views(
    entries: Sequence[CompletedSourceEntry],
) -> PrivacyViewMetadata | None:
    """Merge child privacy views using the strictest policy (never escalate)."""
    views = [entry.document.privacy_view for entry in entries]
    present = [view for view in views if view is not None]
    if not present:
        return None
    fingerprints = {view.policy_fingerprint for view in present}
    force_sanitized = len(present) != len(views) or len(fingerprints) > 1
    has_local_full = any(view.view_kind == "local_full" for view in present)
    view_kind = "sanitized" if len(present) != len(views) or not has_local_full else "local_full"
    restored = any(view.restored for view in present)
    origin_kind: Any = "local_pipeline"
    if any(view.origin_kind == "untrusted_external_import" for view in present):
        origin_kind = "untrusted_external_import"
    elif any(view.origin_kind == "cloud_sanitized" for view in present):
        origin_kind = "cloud_sanitized"
    shareable = not force_sanitized and view_kind != "local_full" and not restored
    shareable = shareable and all(v.shareable_external for v in present)
    unverified = tuple(dict.fromkeys(b for v in present for b in v.unverified_block_ids))
    fingerprint = present[0].policy_fingerprint
    if force_sanitized:
        joined = "|".join(sorted(fingerprints))
        fingerprint = f"agg_{hashlib.sha256(joined.encode('utf-8')).hexdigest()}"
    return PrivacyViewMetadata(
        view_kind=view_kind,
        policy_fingerprint=fingerprint,
        restored=restored,
        shareable_external=shareable,
        mapping_scope=next(
            (view.mapping_scope for view in present if view.mapping_scope), None
        ),
        origin_kind=origin_kind,
        unverified_block_ids=unverified,
    )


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

    merged_view = _merge_privacy_views(entries)
    sanitized_merge = merged_view is not None and merged_view.view_kind == "sanitized"
    root_source_id = _opaque_path_id("col", str(root_dir)) if sanitized_merge else str(root_dir)

    def _source_path_id(value: Path) -> str:
        return _opaque_path_id("src", str(value)) if sanitized_merge else str(value)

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
            "source_path": root_source_id,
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
                    "source_path": _source_path_id(entry.item.source_path),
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
                    "source_path": _source_path_id(entry.item.source_path),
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
        source_video=_source_path_id(root_dir),
        detected_mode=detected_mode,
        blocks=merged_blocks,
        total_keyframes=len(merged_keyframes),
        total_batches=sum(e.document.total_batches for e in entries),
        deduplicated_blocks=sum(e.document.deduplicated_blocks for e in entries),
        healed_boundaries=sum(e.document.healed_boundaries for e in entries),
        llm_arbitrated_boundaries=sum(e.document.llm_arbitrated_boundaries for e in entries),
        warnings=warnings,
        privacy_view=merged_view,
    )

    collection_provenance = {
        "schema_version": COLLECTION_PROVENANCE_SCHEMA,
        "collection_id": collection_id,
        "title": title,
        "root_dir": root_source_id,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sources": [
            {
                "source_index": i,
                "prefix": f"s{i + 1:03d}",
                "item_id": e.item.item_id,
                "child_job_id": e.child_job_id,
                "kind": e.item.kind,
                "rel_path": e.item.rel_path,
                "source_path": _source_path_id(e.item.source_path),
                "chapter_title": e.item.chapter_title,
                "keyframe_count": len(e.keyframes),
                "block_count": len(e.document.blocks),
            }
            for i, e in enumerate(entries)
        ],
        "blocks": provenance_records,
    }
    return merged_doc, merged_keyframes, merged_decisions, collection_provenance

__all__ = [
    "COLLECTION_PROVENANCE_SCHEMA",
    "SUPPORTED_VIDEO_EXTENSIONS",
    "BatchSourceItem",
    "BatchSourceKind",
    "CompletedSourceEntry",
    "discover_batch_items",
    "load_stitch_decisions",
    "merge_collection_documents",
]
