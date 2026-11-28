# 11. Multi-Video & Multi-Photo Collection Batch Extraction, Unified Export & ASR Subtitle Footnotes Contract (Phase 10)

> Status: Locked v1.1 (Neon -> Hydrogen Round-2 red-team contract review: APPROVE 0 P0, 0 P1)
> Scope: Phase 10 — (1) `video-scribe batch-extract <dir>` mixed-source (videos + photo subdirectories) resumable queue extraction with zero duplicate VLM/ASR calls on restart; (2) collision-free chapter/section merging into a unified TOC-enabled Markdown / `.docx`, global cross-source provenance manifest, and unified offline `inspection_report.html`; (3) optional deterministic video subtitle / audio ASR timestamp alignment into lecturer supplementary footnotes (`BlockType.FOOTNOTE`).

---

## 1. Goals & Non-Goals

### Goals
1. **Mixed-Source Collection Discovery & Deterministic Ordering (`src/video_scribe/batch.py`)**:
   - Discover videos (`SUPPORTED_VIDEO_EXTENSIONS`) and photo directories / loose photo groups (`ALL_IMAGE_EXTENSIONS`) under an input directory (with optional `--recursive`), skipping hidden entries, internal artifact directories (`__pycache__`, `work`, `output`, `assets`, `report_thumbs`, `report_vendor`, `items`, `keyframes`, `batches`), any directory containing `state.db` or `batch_manifest.json`, and explicit `exclude_dirs` (resolved `work_dir` & `output_dir`).
   - Sort items deterministically by natural chapter/section order (`2_xxx` before `10_xxx`).
2. **Resumable Queue Checkpointing (Red Line #2)**:
   - Persist collection queue state atomically to `<collection_work_dir>/batch_manifest.json` after every item state transition (`pending` -> `running` -> `done` / `failed`).
   - Decouple each child item's `child_job_id` from positional list index (`f"{slug}_{sha256(rel_path)[:8]}"`) so inserting or reordering chapters NEVER overwrites or collides with prior child work directories!
   - Run each source item in an isolated child `JobStore` under `<collection_work_dir>/items/<child_job_id>` (always checking `(child_work_dir / "state.db").is_file()` before instantiating `JobStore`).
   - On restart/resume with matching `collection_id` (and verified `root_dir`):
     - Completed items whose `(rel_path, source_fingerprint, extract_options_fingerprint)` match and whose child `merged_document.json` exists with `JobStatus.COMPLETED` are **skipped with 0 VLM/FFmpeg/ASR calls** and reloaded from disk.
     - Partially failed/interrupted items resume cleanly from cached SQLite batches when child manifest matches, or cleanly reset stale `child_work_dir` on source/codec/fingerprint mismatch (for BOTH video and image items).
   - Keep `store.load_merged_document()` un-aligned on disk and run subtitle/ASR alignment purely in memory at merge time so toggling `--subtitles` / `--asr-model` on resume never serves stale aligned footnotes.
   - Support `--continue-on-error` so a single broken file does not abort the rest of a multi-chapter batch (failing only if all items fail).
3. **Collision-Free Cross-Source Merge, TOC & Global Provenance**:
   - Merge all completed child documents in chapter order into a single unified `MergedDocument` with:
     - Namespaced `frame_id` (`s001_kf_0001`), `batch_id` (`s001_batch_0000`), and `StitchDecision` batch references;
     - Monotonically shifted global timestamps (`cumulative_offset`) for unified inspection timeline rendering while preserving exact per-source local timestamps in `collection_provenance.json`;
     - Clean stale-file wipe of `merged_assets_dir` before containment-checked, collision-free figure asset remapping (`assets/s001_<name>`, stripping leading `assets/` when resolving inside `child_assets_dir`, clearing `figure_asset_path = None` + warning if missing/escaped);
     - Explicit H1 collection title block (`merged_blocks[0]`) -> H2 chapter dividers (with valid `first_prov_shifted` provenance fallback so dividers never emit false `empty_provenance`) -> shifted H3..H6 internal headings, safely handling empty child documents (`len(blocks) == 0`);
     - Chapter-local footnote reference offsetting (`[^n]` and matching superscript digits `1..local_footnote_count` in non-`CODE`/non-`EQUATION`/non-`FOOTNOTE` blocks shifted by cumulative prior `FOOTNOTE` count when `> 0`);
     - Unified Table of Contents (`include_toc=True` for collection exports; default `False` on existing single-job exports for 100% backward compatibility) in both Markdown (GFM Unicode-preserving slugs + bracket escaping) and `.docx` (dedicated Pandoc input with `include_toc=False` + `--toc --toc-depth=3` so Pandoc NEVER duplicates the Markdown TOC, plus `python-docx` fallback TOC section);
     - Global cross-source `collection_provenance.json` (`video-scribe-collection-provenance/1.0`) mapping every global `block_id` & `frame_id` back to exact `source_path`, `source_kind`, `chapter_title`, `child_job_id`, `local_block_id`, and local/global timestamps;
     - Unified offline `inspection_report.html` generated via existing `export_inspection_report(...)`.
4. **Optional Video Subtitle / Audio ASR Footnote Alignment (`src/video_scribe/ingest/subtitles.py`)**:
   - Applies strictly to `"video"` items; sidecar subtitles take precedence over ASR unless `asr_force=True`.
   - Zero-new-dependency parsers for `.srt`, `.vtt` (WebVTT, stripping UTF-8 BOM, `STYLE`/`REGION`/`NOTE` blocks, and ONLY known HTML/WebVTT tags + inline timestamps so math `x < y and y > z` survives untouched), and Whisper verbose JSON (`.json`).
   - Optional OpenAI-compatible audio transcription (`--asr-model <model>`) checking audio stream presence via `ffprobe` (with multi-pattern FFmpeg stderr fallback), extracting mono 16 kHz MP3 with bounded `stderr` drain & `finally:` cleanup, posting multipart upload WITHOUT `Content-Type: application/json`, checking `is_local_endpoint(effective_asr_base_url)` independently of VLM `base_url`, redacting both VLM and ASR keys from error messages/warnings, and atomically caching transcripts to `<child_work_dir>/asr_transcript.json` keyed by `(video_sha256_head, model, language)`.
   - Deterministic timestamp alignment (`align_subtitles_to_document`) checking redundancy against ALL anchorable blocks in the slot, attaching trailing cues to the final slot, and emitting `BlockType.FOOTNOTE` blocks with `[讲师补充 <MM:SS.d>–<MM:SS.d>]` prefix and exact `ProvenanceRef`.
5. **Zero Frozen-Schema & Zero Dependency Changes**:
   - `src/video_scribe/schemas/*`, `src/video_scribe/state/store.py`, and `pyproject.toml` remain completely untouched.

### Non-Goals
- Running local Whisper CUDA models inside the Python process (local ASR works cleanly via any OpenAI-compatible HTTP endpoint using `--asr-base-url` + `--asr-model`).
- Parallel multi-video GPU contention inside a single batch queue (items execute sequentially in chapter order to preserve O(1) memory and deterministic checkpointing).

---

## 2. Frozen Invariants (Must NOT Change)

- `src/video_scribe/schemas/*` (untouched)
- `src/video_scribe/state/store.py` (untouched)
- `pyproject.toml` (untouched)
- `should_prepend_title()` in `src/video_scribe/export/markdown.py` remains untouched (preserving all existing unit/adversarial tests).
- Default behavior of `render_markdown`, `export_markdown`, `export_docx`, `export_document`, `extract`, and `extract-images` when `include_toc=False` (default): byte-for-byte backward compatible!
- Security invariants:
  - Strict containment checks (`is_relative_to`) on symlinked directories, asset copies, subtitle sidecar reads, and `collection_id` validation (`_plain_job_dir_name`).
  - Never log or serialize real VLM or ASR API keys in `batch_manifest.json`, `collection_provenance.json`, warnings, or error messages.
  - FFmpeg audio extraction always drains `stderr` with bounded cap and cleans temporary audio files in `finally:`.

---

## 3. Pillar 1: Mixed Collection Discovery & Queue State Machine (`src/video_scribe/batch.py`)

### 3.1 Constants & Data Types
```python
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
```

```python
@dataclass(slots=True)
class BatchSourceItem:
    index: int
    item_id: str                 # e.g. "item_001_01_intro" (display/order id)
    child_job_id: str            # position-independent: f"{slug}_{sha256(rel_path)[:8]}"
    kind: BatchSourceKind
    source_path: Path            # video file, image directory, or root dir (for image_files)
    input_paths: list[Path]      # [video] or [image_dir] or sorted loose image files
    rel_path: str                # POSIX path relative to collection root ("." if root itself)
    chapter_title: str           # human-readable chapter heading
    source_fingerprint: str      # deterministic SHA-256 over kind + rel_path + sizes/head
    subtitle_path: Path | None = None
```

```python
@dataclass(slots=True)
class BatchItemState:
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
```

```python
@dataclass(slots=True)
class BatchCollectionResult:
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
```

### 3.2 Discovery Rules (`discover_batch_items`)
Signature:
```python
def discover_batch_items(
    input_dir: Path,
    *,
    recursive: bool = False,
    exclude_dirs: Sequence[Path] = (),
) -> list[BatchSourceItem]:
```
Rules:
1. Require `input_dir.exists() and input_dir.is_dir()` (else raise `ValueError` / `FileNotFoundError`).
2. Resolve `root = input_dir.resolve()`. Normalize `excluded = [p.resolve() for p in exclude_dirs]`.
3. Helper `_is_excluded_dir(path: Path) -> bool`:
   - Returns `True` if `path.name.startswith(".")` (for `path != root`), `path.name.lower() in _IGNORED_DIR_NAMES` (for `path != root`), `path` contains `(path / "state.db").is_file()` or `(path / "batch_manifest.json").is_file()` (self-ingestion guard!), OR resolved path equals / is inside any directory in `excluded`, OR resolved path is NOT `is_relative_to(root)` (symlink escape guard!).
4. Helper `_dir_visit_token(resolved: Path) -> tuple[str, Any]`:
   - Uses `("ino", (st.st_dev, st.st_ino))` when `st.st_ino != 0`, else falls back to `("path", os.path.normcase(str(resolved)))` (safe on Windows FAT/exFAT/network shares).
5. Skip broken symlinks and any file whose resolved path is NOT `is_relative_to(root)`.
6. **Non-recursive (`recursive=False`)**:
   - Inspect direct children of `root`:
     - Regular file with `suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS` -> candidate `("video", child, [child], child.name, child.name)`.
     - Direct subdirectory `sub` (not excluded) containing `>= 1` direct regular file with `suffix.lower() in ALL_IMAGE_EXTENSIONS` (whose resolved path is inside `root`) -> candidate `("image_dir", sub, [sub], sub.name, sub.name)`.
     - Loose regular image files directly in `root` (naturally sorted):
       - If NO other candidates exist: emit single `("image_dir", root, [root], ".", root.name)` with `chapter_title = _derive_chapter_title(root.name)`.
       - If other videos/subdirs exist: emit single `("image_files", root, loose_images, ".", loose_images[0].name)` with `chapter_title = _derive_chapter_title(root.name)`.
7. **Recursive (`recursive=True`)**:
   - Walk directories starting from `root`, tracking visited `_dir_visit_token(resolved)` to prevent symlink cycles and skipping any directory failing `_is_excluded_dir` (except `root` itself, though if `root` contains `state.db`/`batch_manifest.json`, still skip child work dirs; `exclude_dirs` handles explicit output/work inside `root`).
   - For each visited directory `d`:
     - `rel_dir = "." if d.resolve() == root else d.relative_to(root).as_posix()`.
     - Every direct regular video file `vf` -> `("video", vf, [vf], vf.relative_to(root).as_posix(), vf.relative_to(root).as_posix())`.
     - Collect direct regular image files `imgs` (naturally sorted) and check whether `d` has direct videos or non-excluded child subdirs containing images/videos:
       - If `imgs` is non-empty:
         - If `d` has NO direct videos and NO child subdirs containing videos/images (a leaf photo folder): emit `("image_dir", d, [d], rel_dir, rel_dir if rel_dir != "." else d.name)`.
         - Else (mixed directory, including `d == root` with loose images + subdirs/videos): emit `("image_files", d, imgs, rel_dir, imgs[0].relative_to(root).as_posix())` with `chapter_title = _derive_chapter_title(d.name)`.
8. Sort all candidates by `_natural_key(sort_key_text)`.
9. Derive `chapter_title`: strip file extension (for videos), replace `_` / `-` with spaces, collapse whitespace, preserving leading chapter numbers (`01 Architecture`, `第1章 架构设计`).
10. Compute stable position-independent `child_job_id`:
    - `base_name = "root" if rel_path == "." else Path(rel_path).stem`
    - `slug = re.sub(r"[^a-z0-9_-]+", "_", base_name.casefold()).strip("_-")[:28] or "src"`
    - `rel_hash = hashlib.sha256(f"{kind}:{rel_path}".encode("utf-8")).hexdigest()[:8]`
    - `child_job_id = f"{slug}_{rel_hash}"` (guaranteed unique across distinct `(kind, rel_path)`, ASCII/Windows-safe, `_plain_job_dir_name`-safe, and **immune to chapter insertion/reordering**!).
    - Display `item_id = f"item_{idx + 1:03d}_{slug}"`.
11. Compute `source_fingerprint`:
    - `"video"`: SHA-256 of `("video", rel_path, file_size, first_64KB_sha256)`.
    - `"image_dir"` / `"image_files"`: SHA-256 of `(kind, rel_path, [(img.name, img.stat().st_size) for img in sorted_direct_images])`.
    - Does NOT depend on `mtime`.
12. Raise `ValueError` (mapped to `PipelineError` by `VideoScribePipeline`) if 0 items are found.

### 3.3 Queue Persistence, Collection Identity & Resume Protocol (`batch_manifest.json`)
- **Collection ID & Work Dir Resolution**:
  - If `collection_id` is provided: validate via `_plain_job_dir_name(collection_id)`.
  - Else if `work_dir` is provided: derive `collection_id = _plain_job_dir_name(Path(work_dir).name)`.
  - Else (both `collection_id` and `work_dir` omitted): generate timestamped `collection_id = f"batch_{slug}_{YYYYMMDD_HHMMSS}"` (fresh collection run, matching `VideoScribePipeline.extract()` default behavior!). To resume a batch collection, pass the same `--job-id <collection_id>` or `--work-dir <collection_work_dir>`.
  - `collection_work_dir = Path(work_dir) if work_dir is not None else self.work_root / collection_id`.
  - `collection_output_dir = Path(output_dir) if output_dir is not None else collection_work_dir / "output"`.
  - Pass `exclude_dirs=[collection_work_dir, collection_output_dir]` into `discover_batch_items(...)` so placing `--work-dir` or `--output` inside `input_dir` can NEVER self-ingest generated artifacts!
- **Root-Dir Safety Guard on Existing `batch_manifest.json`**:
  - If `<collection_work_dir>/batch_manifest.json` already exists, verify `os.path.normcase(str(Path(existing["root_dir"]).resolve())) == os.path.normcase(str(root.resolve()))`; on mismatch, raise `PipelineError` telling the user to choose a new `--job-id` / `--work-dir`.
- **Child Config & Options Fingerprint**:
  - Build `child_config = self.config.model_copy(deep=True)`:
    - Propagate explicit `photo_enhance` into `child_config.ingest.photo_enhance`, `child_config.recognition.photo_enhance`, `child_config.export.photo_enhance` when provided.
    - Propagate explicit `dedup_burst` / `dewarp` into `child_config.ingest` when provided.
    - Set `child_config.export.formats = [ExportFormat.JSON_IR]` and `child_config.export.include_provenance_json = False` so child items keep full SQLite checkpoints + cropped `assets/` without redundant per-chapter Pandoc/Edge renders!
  - Compute `extract_options_fingerprint` per item kind:
    - For `"video"`: SHA-256 of `("video", mode.value, child_config.ingest.photo_enhance)`.
    - For `"image_dir"` / `"image_files"`: SHA-256 of `(kind, resolve_image_motion_mode(mode).value, sort_mode, child_config.ingest.photo_dedup_burst, child_config.ingest.photo_dewarp, child_config.ingest.photo_enhance)`.
- **Resume / Skip / Stale-Reset Logic per Item**:
  - `child_work_root = collection_work_dir / "items"`
  - `child_work_dir = child_work_root / item.child_job_id`
  - `child_db = child_work_dir / "state.db"`
  - Index prior `batch_manifest.json` entries by `child_job_id` (and fallback `(rel_path, kind)`).
  - **Skip-completed fast path (0 VLM / 0 FFmpeg / 0 ASR calls)**:
    - If `prior` exists with `status == "done"` AND `prior.source_fingerprint == item.source_fingerprint` AND `prior.extract_options_fingerprint == extract_options_fingerprint` AND `child_db.is_file()`:
      - Open `store = JobStore(child_work_dir)`, check `manifest = store.load_manifest()` has `status == JobStatus.COMPLETED`, and `doc = store.load_merged_document()` is not None.
      - Reload `keyframes = store.load_keyframes()`, `decisions = store.load_stitch_decisions()`, and skip child extraction completely!
  - **Partial-item resume / stale cleanup**:
    - Else if `child_db.is_file()`:
      - Inspect `store = JobStore(child_work_dir)` and `manifest = store.load_manifest()`.
      - Verify whether the existing child work dir is compatible with the current source and options:
        - If `prior` exists and `(prior.source_fingerprint != item.source_fingerprint or prior.extract_options_fingerprint != extract_options_fingerprint)`: wipe `child_work_dir` (`shutil.rmtree(child_work_dir)`) cleanly before extracting!
        - For `"video"`: if `manifest is None` or `manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC`: wipe `child_work_dir`. Else try `child_pipeline.extract(item.source_path, job_id=item.child_job_id, mode=mode, output_dir=child_output_dir, photo_enhance=photo_enhance)` — note: check `VideoScribePipeline.extract()`! Since `extract()` automatically resumes an existing matching `work_dir` (and raises `PipelineError` on `sha256_head` mismatch), checking `probe_video` or catching `sha256_head` mismatch to wipe stale `child_work_dir` ensures clean recovery!
        - For `"image_dir"` / `"image_files"`: if `manifest is None` or `manifest.video_meta.codec != IMAGE_SEQUENCE_CODEC`: wipe `child_work_dir`. Always pass **`recursive=False`** into `child_pipeline.extract_images(item.input_paths, job_id=item.child_job_id, mode=mode, sort_mode=sort_mode, recursive=False, output_dir=child_output_dir, photo_enhance=photo_enhance, dedup_burst=dedup_burst, dewarp=dewarp)` (and if `sha256_head` changed despite prior missing manifest, wipe stale `child_work_dir` and retry once cleanly!).
  - **Subtitle / ASR Alignment (Always Purely In-Memory)**:
    - NEVER overwrite `store.save_merged_document(...)` with aligned footnotes!
    - After obtaining un-aligned `doc` for a `"video"` item, if subtitle alignment is active (`subtitles == "auto"` or `asr_model` is set or `transcriber_fn` is set):
      - Resolve cues (sidecar takes precedence over ASR unless `asr_force=True`; ASR caches atomically to `child_work_dir / "asr_transcript.json"`).
      - Run `doc, added = align_subtitles_to_document(doc, cues, video_duration_sec=...)` in memory and record `subtitle_footnotes_added = added` in `BatchItemState`.

---

## 4. Pillar 2: Collision-Free Cross-Source Merge, TOC & Global Provenance

### 4.1 `merge_collection_documents` (`src/video_scribe/batch.py`)
Inputs:
- `collection_id: str`
- `title: str`
- `root_dir: Path`
- `entries: Sequence[CompletedSourceEntry]` (carrying `item`, `child_job_id`, `document`, `keyframes`, `decisions`, `child_assets_dir`)
- `merged_assets_dir: Path`

Algorithm:
1. **Clean `merged_assets_dir`**: if `merged_assets_dir` exists, remove stale files inside it before copying current collection assets so deleted/renamed sources never leave orphan PNGs. Create `merged_assets_dir.mkdir(parents=True, exist_ok=True)`.
2. Pre-build shifted keyframes per entry (or build on the fly), tracking `cumulative_ts = 0.0`, `global_seq = 0`, `cumulative_footnotes = 0`.
3. Insert explicit H1 collection title block at `merged_blocks[0]` once first entry provenance is known (or at the end right before block ID assignment using the first shifted block/keyframe provenance, so `should_prepend_title(merged_doc)` is cleanly `False` even if `chapter_title == title`, AND H1 has valid provenance when any source has keyframes!).
4. For each `source_idx, entry` in `enumerate(entries)`:
   - `prefix = f"s{source_idx + 1:03d}"`
   - Prefix `entry.document.warnings` with `f"[{entry.item.chapter_title}] "`.
   - **Keyframes**:
     - Sort `entry.keyframes` by `(kf.seq_index, kf.timestamp_sec)`.
     - `local_max_ts = max([*(kf.timestamp_sec for kf in ordered_kfs), *(b.provenance.timestamp_end for b in entry.document.blocks if b.provenance)], default=0.0)`.
     - Namespace every `kf`: `frame_id = f"{prefix}_{kf.frame_id}"`, `seq_index = global_seq`, `timestamp_sec = round(cumulative_ts + kf.timestamp_sec, 4)`, keeping `kf.image_path`.
   - **Decisions**:
     - Namespace every `dec`: `left_batch_id = f"{prefix}_{dec.left_batch_id}"`, `right_batch_id = f"{prefix}_{dec.right_batch_id}"`.
   - **Provenance helper for chapter divider (`first_prov_shifted`)**:
     - First block in `entry.document.blocks` with `b.provenance is not None` (shifted by `cumulative_ts` and namespaced with `prefix`),
     - Else if `shifted_kfs` is non-empty: `ProvenanceRef(frame_ids=[shifted_kfs[0].frame_id], timestamp_start=shifted_kfs[0].timestamp_sec, timestamp_end=shifted_kfs[0].timestamp_sec)`,
     - Else `None`.
   - **Chapter Heading & Level Shifting (safe on empty `entry.document.blocks`!)**:
     - Always emit H2 chapter divider unless `entry.document.blocks` is non-empty AND `entry.document.blocks[0].block_type == BlockType.HEADING` AND `" ".join(entry.document.blocks[0].text.split()).casefold() == entry.item.chapter_title.casefold()`.
     - If divider emitted:
       - `min_lvl = min((b.heading_level or 2 for b in entry.document.blocks if b.block_type == BlockType.HEADING), default=2)`
       - `level_shift = max(0, 3 - min_lvl)` -> internal headings shifted to `[3, 6]`.
     - Else (first block already matches chapter title):
       - `first_lvl = entry.document.blocks[0].heading_level or 2`
       - `level_shift = 2 - first_lvl` -> first heading becomes H2, internal headings clamped to `[2, 6]` (with subsequent headings shifted to `>= 3` if they were deeper than `first_lvl`).
   - **Chapter-Local Footnote Reference Offsetting**:
     - Count `local_footnote_count = sum(1 for b in entry.document.blocks if b.block_type == BlockType.FOOTNOTE)`.
     - When `cumulative_footnotes > 0` and `local_footnote_count > 0`:
       - In every non-`CODE`, non-`EQUATION`, non-`FOOTNOTE` block of this entry:
         - Offset `\[\^(\d+)\]` where `1 <= int(m) <= local_footnote_count` -> `f"[^{int(m) + cumulative_footnotes}]"`.
         - Offset matching Unicode superscript footnote markers (from `export/docx.py` `_SUPERSCRIPT_RUN_RE`) whose parsed integer `n` satisfies `1 <= n <= local_footnote_count` -> superscript of `n + cumulative_footnotes`.
         - Apply the same `[^n]` offset inside table cells (`table_headers`, `table_rows`) as well!
   - **Figure Asset Remapping (with `assets/` stripping & containment check)**:
     - For `BlockType.FIGURE`:
       - Namespace `figure_frame_id` if present.
       - If `block.figure_asset_path`:
         - Normalize separators (`replace("\\", "/")`), reject `..` / drive / anchor, strip leading `"assets/"` prefix (if present) to get relative asset subpath, resolve inside `entry.child_assets_dir.resolve()`, verify `resolved.is_relative_to(child_assets_root)` and `resolved.is_file()`.
         - On valid file: copy to `merged_assets_dir / f"{prefix}_{resolved.name}"` and set `block.figure_asset_path = f"assets/{prefix}_{resolved.name}"`.
         - On missing/rejected file: set `block.figure_asset_path = None` and append warning!
   - Accumulate `cumulative_footnotes += local_footnote_count`.
   - Advance `cumulative_ts += max(local_max_ts, 1.0) + 1.0`.
5. **Summary Fields on Unified `MergedDocument`**:
   - `job_id = collection_id`
   - `title = title`
   - `source_video = str(root_dir)`
   - `detected_mode`: `MotionMode.PAGE_FLIP` if all sources are `PAGE_FLIP`, `MotionMode.SCROLL` if all sources are `SCROLL`, else `MotionMode.AUTO` (mixed collection).
   - `total_keyframes = len(merged_keyframes)`
   - `total_batches = sum(e.document.total_batches for e in entries)`
   - `deduplicated_blocks = sum(e.document.deduplicated_blocks for e in entries)`
   - `healed_boundaries = sum(e.document.healed_boundaries for e in entries)`
   - `llm_arbitrated_boundaries = sum(e.document.llm_arbitrated_boundaries for e in entries)`
   - `warnings = warnings`
6. Assign final sequential `block_id = f"blk_{idx:05d}"` across `merged_blocks` and synchronize into `collection_provenance_payload` (schema `"video-scribe-collection-provenance/1.0"`).

### 4.2 Unified Table of Contents (`include_toc: bool = False`)
- **`src/video_scribe/export/markdown.py`**:
  - Add optional `include_toc: bool = False` to `render_markdown(...)` and `export_markdown(...)`.
  - `_github_heading_slug(text: str) -> str`:
    - `unicodedata.normalize("NFKC", text).strip().casefold()`
    - Strip punctuation except word chars (Unicode letters/digits/CJK `_`), whitespace, and `-`: `re.sub(r"[^\w\s-]", "", folded, flags=re.UNICODE)`
    - Replace whitespace runs with `-` (matching GitHub anchor convention; fallback `"section"` if empty).
  - Deduplicate slugs with a `while candidate in seen:` loop (`slug`, `slug-1`, `slug-2`, ...).
  - Escape `[` and `]` inside TOC link label text (`label.replace("[", "\\[").replace("]", "\\]")`).
  - **TOC Placement & Entries**:
    - Skip the opening H1 document title (whether prepended via `should_prepend_title()` or present as `blocks[0]` with `heading_level == 1` and text matching `document.title`) when collecting TOC items; include headings with `heading_level <= 4`.
    - If `should_prepend_title(document)` is `True`: insert TOC section right after prepended `# <title>`.
    - Else if `sections` starts with an opening H1 heading (`blocks[0].block_type == BlockType.HEADING and (blocks[0].heading_level or 2) == 1`): insert TOC right after that opening H1 section (index 1).
    - Else: insert TOC at index 0.
    - TOC heading: `"## 目录"` if title or any TOC heading contains CJK (`\u4e00-\u9fff`), else `"## Table of Contents"`.
- **`src/video_scribe/export/__init__.py`**:
  - Forward `include_toc: bool = False` in `export_document(...)` to BOTH `export_markdown(...)` AND `export_docx(...)`.
- **`src/video_scribe/export/docx.py`**:
  - Add optional `include_toc: bool = False` to `export_docx(...)`.
  - In `_needs_dedicated_pandoc_input(...)`: return `True` whenever `include_toc=True`!
  - In `_write_pandoc_input(...)`: ALWAYS render intermediate Pandoc Markdown with `include_toc=False` so Pandoc NEVER gets both a static Markdown TOC bullet list AND a native Word TOC!
  - In `_run_pandoc(...)`: when `include_toc=True`, append `["--toc", "--toc-depth=3"]` to the Pandoc argv!
  - In `python-docx` fallback (`_export_docx_python_docx`): when `include_toc=True`, emit a clean `"目录"` / `"Table of Contents"` heading + indented heading-outline paragraphs right after the H1 document title!

---

## 5. Pillar 3: Optional Video Subtitle & Audio ASR Alignment (`src/video_scribe/ingest/subtitles.py`)

### 5.1 Parsers & Sidecar Discovery
- `SubtitleCue(start_sec: float, end_sec: float, text: str)` (frozen dataclass, `slots=True`).
- Strip UTF-8 BOM (`content.lstrip("\ufeff")`) in all parsers.
- **Safe tag stripping (`_strip_cue_markup`)**:
  - Strip ONLY VTT inline cue timestamps (`<\d{2}:\d{2}(?::\d{2})?\.\d{3}>`) and known HTML/WebVTT formatting tags (`</?(?:i|b|u|c|v|ruby|rt|lang|font|span|div|br)(?:\.[^>\s]*|\s[^>]*)?>`, case-insensitive).
  - Preserves math/code comparisons such as `x < y and y > z` completely intact!
- `parse_srt(content: str) -> list[SubtitleCue]`: parses `HH:MM:SS,mmm --> HH:MM:SS,mmm` (tolerating `.` ms and optional trailing coordinates), joins multiline cues with spaces, clamps `end_sec = max(start_sec, end_sec)`, skips empty cues.
- `parse_vtt(content: str) -> list[SubtitleCue]`: strips `WEBVTT` preamble, `NOTE` blocks, `STYLE` blocks, and `REGION` blocks; parses `MM:SS.mmm` and `HH:MM:SS.mmm` timestamps ignoring trailing cue settings; strips known tags.
- `parse_whisper_json(content: str) -> list[SubtitleCue]`: accepts `{"segments": [...]}` or top-level list of dicts; skips non-dict items or missing numeric `start`/`end` safely.
- `load_subtitles(path: Path) -> list[SubtitleCue]`: reads with `encoding="utf-8-sig"`, dispatches by `.srt`, `.vtt`, `.json`.
- `discover_sidecar_subtitles(video_path: Path) -> Path | None`: checks strictly within `video_path.parent.resolve()` (`is_relative_to`) in priority order:
  `<stem>.srt`, `<stem>.vtt`, `<stem>.asr.json`, `<stem>.zh.srt`, `<stem>.zh-CN.srt`, `<stem>.en.srt`, `<stem>.zh.vtt`, `<stem>.en.vtt`.

### 5.2 Optional OpenAI-Compatible Audio ASR (`transcribe_video_audio`)
```python
AudioTranscriberFn = Callable[[Path, str], list[SubtitleCue]]
```
```python
def transcribe_video_audio(
    video_path: Path,
    *,
    cache_dir: Path,
    base_url: str,
    api_key: str = "",
    model: str = "whisper-1",
    language: str | None = None,
    timeout_sec: float = 300.0,
    transcriber_fn: AudioTranscriberFn | None = None,
) -> tuple[list[SubtitleCue], bool]:
```
Rules:
1. Compute `video_sha256_head` (first 64 KB + file size) and `norm_lang = (language or "").strip()`.
2. Check `<cache_dir>/asr_transcript.json`: if valid JSON matching `video_sha256_head`, `model`, AND `language == norm_lang`, return `(cached_cues, True)` with **0 FFmpeg and 0 HTTP calls**!
3. If `transcriber_fn` is provided: invoke `transcriber_fn(video_path, model)`, atomically write cache JSON, return `(cues, False)`.
4. Otherwise:
   - Check audio stream presence via `ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 <video>` (if `ffprobe` returns empty stdout with exit 0 -> video is silent; cache `segments: []` and return `([], False)` gracefully!).
   - Extract mono 16 kHz MP3 to a temp file via FFmpeg (`ffmpeg -y -i <video> -vn -ac 1 -ar 16000 -b:a 48k <tmp.mp3>`) with bounded `stderr` drain (`64 KB`) and `finally:` cleanup. Also handle multi-pattern FFmpeg silent-stream stderr (`does not contain any stream`, `matches no streams`, `output file #0 does not contain any stream`) gracefully.
   - Check `is_local_endpoint(base_url)` independently of VLM `base_url`: require non-empty `api_key` only when NOT local!
   - Build headers with ONLY `{"Authorization": f"Bearer {api_key}"}` when `api_key` is set (**NEVER** include `Content-Type: application/json` on multipart upload!).
   - `POST {base_url.rstrip('/')}/audio/transcriptions` via `httpx.Client` with `files={"file": (audio_name, fh, "audio/mpeg")}`, `data={"model": model, "response_format": "verbose_json", ...}`.
   - Sanitize any exception message via secret-redaction helper (redacting `api_key` and bearer tokens!) so keys NEVER leak into logs or `batch_manifest.json`.
   - Parse via `parse_whisper_json`, atomically cache to `<cache_dir>/asr_transcript.json`, return `(cues, False)`.

### 5.3 Timestamp Alignment (`align_subtitles_to_document`)
- Filters empty cues and clamps `end_sec = max(start_sec, end_sec)`.
- Identifies anchorable blocks (`block_type != BlockType.FOOTNOTE` and `provenance is not None`). If none exist, returns `(document.model_copy(deep=True), 0)`.
- Groups anchorable blocks into contiguous time-window slots by distinct `provenance.timestamp_start`:
  - For each slot `k`: records all anchorable block indices in slot `k`, selects the anchor block index (last non-heading block in slot `k`, else last block in slot `k`).
  - Effective window: slot `0` covers `[0.0, slot_start[1])`; intermediate slot `k` covers `[slot_start[k], slot_start[k + 1])`; final slot covers `[slot_start[-1], +inf)` so trailing lecturer cues are ALWAYS preserved and never silently dropped!
- Assigns each cue by midpoint `mid = 0.5 * (cue.start_sec + cue.end_sec)` to its owning slot.
- **Slot-wide redundancy filter**: skips any cue whose normalized text is a substring of ANY anchorable block in that slot (normalized text / table cells) OR has `SequenceMatcher.ratio() >= dedup_similarity_threshold` (0.85) against any anchorable block in that slot!
- Groups consecutive non-redundant cues on the same anchor block (splitting cleanly whenever accumulated length exceeds `max_chars_per_footnote = 500`), emits `BlockType.FOOTNOTE` block(s) immediately after the anchor block:
  - `text = f"[{footnote_prefix} {format_timestamp_label(start)}–{format_timestamp_label(end)}] {merged_text}"` (using `export/report.py:format_timestamp_label`, i.e. `MM:SS.d` or `H:MM:SS.d`)
  - `provenance = ProvenanceRef(frame_ids=list(anchor.provenance.frame_ids), timestamp_start=start, timestamp_end=end, batch_id=anchor.provenance.batch_id)`
- Re-assigns `blk_00001..blk_NNNNN` sequentially on the returned copy of `MergedDocument`.

---

## 6. Pillar 4: Pipeline & CLI Interface (`pipeline.py` & `cli.py`)

### 6.1 `VideoScribePipeline.batch_extract(...)`
```python
def batch_extract(
    self,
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
    subtitles: str = "off",            # "off" | "auto"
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
) -> BatchCollectionResult:
```

### 6.2 CLI Command: `video-scribe batch-extract <dir>`
```text
video-scribe batch-extract <INPUT_DIR>
  [-c/--config PATH]
  [--provider NAME] [--base-url URL] [--model MODEL]
  [--mode auto|page|scroll]
  [--sort auto|natural|input|mtime|exif]
  [-r/--recursive]
  [--job-id ID] [--title TITLE]
  [--work-dir DIR] [-o/--output DIR]
  [-f/--format md|docx|json] (repeatable)
  [--enhance auto|on|off]
  [--dedup-burst/--no-dedup-burst]
  [--dewarp auto|on|off]
  [--subtitles off|auto]
  [--asr-model MODEL] [--asr-base-url URL] [--asr-language LANG] [--asr-force]
  [--toc/--no-toc]
  [--report/--no-report] [--locale zh|en]
  [--continue-on-error]
```
Validation:
- Invalid `--mode`, `--provider`, `--sort`, `--enhance`, `--dewarp`, `--subtitles`, `--locale`, `--format` -> exit code `2` with clear message.
- If `--asr-model` is provided with `--subtitles off`, automatically treat subtitle alignment as enabled (`"auto"` + ASR fallback).

---

## 7. File Ownership Whitelist (Phase 10)

Implementation may touch ONLY:
- `docs/architecture/11-batch-collection-contract.md`
- `docs/roadmap.md`
- `src/video_scribe/ingest/subtitles.py` (new)
- `src/video_scribe/ingest/__init__.py`
- `src/video_scribe/batch.py` (new)
- `src/video_scribe/export/markdown.py`
- `src/video_scribe/export/docx.py`
- `src/video_scribe/export/__init__.py`
- `src/video_scribe/pipeline.py`
- `src/video_scribe/cli.py`
- `tests/unit/test_phase10_batch_collection.py` (new)
- `tests/adversarial/test_phase10_adversarial.py` (new)

---

## 8. Acceptance Criteria (Definition of Done)

1. `discover_batch_items` cleanly discovers mixed video files and photo subdirectories (including `d == root` recursive cases) in natural chapter order (`2_` before `10_`), ignores hidden & artifact directories (`items`, `keyframes`, `batches`, `state.db`, `batch_manifest.json`, explicit `exclude_dirs`), enforces `is_relative_to(root)` + `st_ino == 0` fallback, and assigns position-independent `child_job_id`s immune to chapter insertion/reordering.
2. `batch-extract` persists `batch_manifest.json` atomically after every item, validates `root_dir` on resume, checks `(child_work_dir / "state.db").is_file()` before opening `JobStore`, wipes stale child dirs on source/options mismatch (for both videos and images), passes `recursive=False` into child `extract_images`, skips completed items with **0 duplicate VLM/FFmpeg/ASR calls**, and isolates failures under `--continue-on-error`.
3. Merged collection output cleans stale `merged_assets_dir` files, prevents `frame_id` / `batch_id` / `assets/` filename collisions (stripping leading `assets/` + containment check), handles empty child documents safely, preserves valid H1 -> H2 -> H3+ hierarchy without mutating `should_prepend_title()`, offsets chapter-local `[^n]` & superscript footnote references across chapters, renders unified TOC in Markdown and `.docx` without Pandoc TOC duplication (while default `include_toc=False` preserves 100% backward compatibility), writes `collection_provenance.json`, and generates unified offline `inspection_report.html`.
4. `subtitles.py` accurately parses `.srt`, `.vtt` (stripping BOM, `STYLE`/`REGION`/`NOTE`, and ONLY known markup tags so math `x < y and y > z` survives), and Whisper JSON; discovers sidecar subtitles (taking precedence over ASR unless `asr_force=True`); supports cached OpenAI-compatible ASR (keyed by `sha256_head` + `model` + `language`, independent `is_local_endpoint(asr_base_url)`, no JSON `Content-Type` on multipart upload, safe silent-video handling, dual VLM/ASR key redaction); and aligns non-redundant lecturer speech in memory across video timestamp slots.
5. `ruff check src tests` and full `pytest tests/unit tests/adversarial tests/integration` pass 100% with zero edits to frozen `schemas/*`, `state/store.py`, or `pyproject.toml`.
6. Hydrogen independent cold-context contract review AND code review both return `APPROVE (0 P0, 0 P1)`.
