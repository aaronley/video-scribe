# 07. Native Image-Sequence / Document Photo Reconstruction Contract (Phase 8.1)

> Status: Locked v1.1 (Approved by Hydrogen cold-context red-team review: 0 P0, 0 P1)
> Scope: Phase 8.1 — Native multi-photo document ingestion (`extract-images`, `scan-images`) reusing Stage 3–6 recognition, SQLite checkpointing, 3-level stitching, Markdown/Docx/Mermaid export, inspection report, and revision workflows.

---

## 1. Goals & Non-Goals

### Goals
1. Allow users to reconstruct a structured Markdown / Word `.docx` document directly from a sequence of document photos or screenshots (a directory, recursive directory, or explicit list of image paths) **without transcoding to video first**.
2. Preserve **zero frozen-schema changes**: `src/video_scribe/schemas/` and `src/video_scribe/state/store.py` remain untouched.
3. Maintain **O(1) peak memory** during photo ingestion (process one image at a time; never load an entire photo set into memory simultaneously).
4. Guarantee **photo-specific correctness**:
   - Deterministic, intuitive page ordering (`--sort auto|natural|input|mtime|exif`).
   - Automatic EXIF orientation normalization (`ImageOps.exif_transpose`) before dimension capture, sharpness/dHash calculation, VLM recognition, or figure cropping.
   - Safe alpha-channel flattening onto white `(255, 255, 255)` for all alpha-bearing modes (`RGBA`, `LA`, `PA`, `RGBa`, `La`, `"A" in img.getbands()`, and `P` with `"transparency"` in `img.info`), plus safe 16-bit scaling (`I;16*`/`I`) before RGB conversion.
   - Pristine lossless keyframe storage (`work/<job_id>/keyframes/kf_00000.png ...`), leaving Phase 6 screen-photo enhancement (`--enhance auto|on|off`) strictly in-memory for VLM input and figure cropping so `export --enhance` and `revise` remain lossless.
   - Full source-photo provenance sidecar (`work/<job_id>/image_sources.json`) mapping every `kf_00000` back to the exact original photo path and metadata.
5. Guarantee **full resumability & downstream compatibility**:
   - Deterministic manifest fingerprint (`video_meta.sha256_head`) prevents accidentally mixing different photo sets, modes, or sort orders in the same `--work-dir`, while allowing idempotent re-runs and `video-scribe resume` on interrupted jobs without invoking `probe_video()` or `extract_keyframes()`.
   - Existing `export`, `report`, `revise`, and `import-batches` commands work out of the box on image-sequence jobs.

### Non-Goals (Deferred to Phase 8.2+)
- Automatic 4-point perspective dewarp / deskew of heavily angled paper photos (Phase 8.2).
- Automatic burst-duplicate or severe-blur photo pruning (Phase 8.2).
- Bundling heavy native HEIC decoders as hard dependencies (`pillow-heif` is optional lazy-loaded if present).

---

## 2. Frozen Invariants (Must NOT Change)

The following files MUST NOT be modified in Phase 8.1:
- `src/video_scribe/schemas/document_ir.py`
- `src/video_scribe/schemas/export.py`
- `src/video_scribe/schemas/pipeline.py`
- `src/video_scribe/schemas/video.py`
- `src/video_scribe/state/store.py`
- `src/video_scribe/ingest/enhance.py`

Image-sequence jobs are represented cleanly inside the existing `JobManifest` / `VideoMeta` / `KeyframeRecord` contract:
- `VideoMeta.codec = "image_sequence"` (constant `IMAGE_SEQUENCE_CODEC = "image_sequence"`).
- `VideoMeta.path`: canonical display path of the input source:
  - Single directory input -> `str(dir_path.resolve())`.
  - Single explicit image file -> `str(file_path.resolve())`.
  - Multiple inputs -> `os.path.commonpath([str(p.resolve()) for p in ordered_paths])`, guarded by `except ValueError` (Windows cross-drive paths such as `C:\...` and `D:\...`) falling back to `str(ordered_paths[0].resolve().parent)`.
- `VideoMeta.width`, `VideoMeta.height`: post-EXIF-transpose pixel dimensions of the first image (`kf_00000`). Individual `KeyframeRecord` entries record each image's own exact post-transpose `width` and `height`.
- `VideoMeta.fps = 1.0`, `VideoMeta.avg_fps = 1.0`, `VideoMeta.is_vfr = False`.
- `VideoMeta.duration_sec = float(max(0, len(images) - 1))` (aligned with `timestamp_sec = float(seq_index)`).
- `VideoMeta.file_size_bytes`: sum of original byte sizes of all resolved input images.
- `VideoMeta.sha256_head`: 16-char lowercase hex digest of a canonical JSON payload encoding `(effective_sort, resolved_mode.value, [(index, filename, file_size_bytes, file_sha256_head), ...])` where:
  - `effective_sort` is the resolved sort mode (`"natural"`, `"input"`, `"mtime"`, or `"exif"` — never `"auto"`), so `--sort auto` and `--sort natural` on a directory produce identical fingerprints;
  - `resolved_mode` is `MotionMode.SCROLL` if requested `SCROLL` else `MotionMode.PAGE_FLIP` (so `--mode auto` and `--mode page` produce identical fingerprints);
  - `file_sha256_head` hashes the first 64 KiB + last 64 KiB + total byte size of each photo (O(1) per photo, detects reordering, insertions, deletions, and content edits).

---

## 3. New Module Contract: `src/video_scribe/ingest/images.py`

### 3.1 Constants & Types
- `IMAGE_SEQUENCE_CODEC = "image_sequence"`
- `SUPPORTED_IMAGE_EXTENSIONS`: `frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"})`
- `HEIF_EXTENSIONS`: `frozenset({".heic", ".heif"})`
- `ImageSortMode = Literal["auto", "natural", "input", "mtime", "exif"]`
- `ImageSequenceIngestResult` (dataclass):
  - `video_meta: VideoMeta`
  - `keyframes: list[KeyframeRecord]`
  - `roi: ROIBox` (full-frame ROI matching `kf_00000` dimensions, `confidence=1.0`)
  - `detected_mode: MotionMode` (`PAGE_FLIP` or `SCROLL`)
  - `sources_manifest_path: Path` (`work_dir / "image_sources.json"`)

### 3.2 Input Discovery & Validation (`discover_images`)
Signature:
```python
def discover_images(
    inputs: Sequence[Path],
    *,
    sort_mode: ImageSortMode = "auto",
    recursive: bool = False,
) -> tuple[list[Path], str]:
    """Resolve image files from paths/directories and return ``(ordered_paths, effective_sort)``."""
```

Rules:
1. **Non-empty & path safety**:
   - `inputs` must be non-empty (`ValueError` if empty).
   - Reject any input path string containing `"\x00"` with `ValueError`.
   - Every entry must exist (`FileNotFoundError` if missing).
2. **Directory expansion (safe against loops & escapes)**:
   - Resolve `dir_root = entry.resolve()`.
   - Non-recursive (`recursive=False`): inspect direct children via `entry.iterdir()`.
   - Recursive (`recursive=True`): walk with `os.walk(dir_root, followlinks=False)` so symlinked subdirectories are NEVER followed (eliminating directory symlink loops).
   - Ignore hidden files/dirs and macOS AppleDouble resource forks: skip any entry whose relative path components include a segment starting with `"."` (e.g. `.DS_Store`, `._IMG_001.jpg`, `.git`).
   - For symlinked files encountered inside a directory scan: resolve target and skip if `not target.is_file()` or `not target.is_relative_to(dir_root)` (prevents escaping the scanned directory).
   - Keep only files whose lowercased suffix is in `SUPPORTED_IMAGE_EXTENSIONS | HEIF_EXTENSIONS`.
3. **Explicit file arguments**:
   - Must be an existing regular file whose lowercased suffix is in `SUPPORTED_IMAGE_EXTENSIONS | HEIF_EXTENSIONS` (otherwise raise `ValueError` naming the unsupported path).
   - Explicit user-provided file symlinks are allowed (e.g. temp/workspace symlinks) and resolved to their real path.
4. **Cross-platform deduplication**:
   - Deduplicate discovered paths preserving first appearance using `(st.st_dev, st.st_ino)` when `st_ino != 0`, plus `os.path.normcase(str(resolved))` fallback so Windows mixed-case paths (`Page1.JPG` vs `page1.jpg`) never duplicate.
5. **HEIF/HEIC handling**:
   - If any discovered file has suffix in `HEIF_EXTENSIONS`, attempt a lazy `import pillow_heif; pillow_heif.register_heif_opener()`.
   - If `pillow_heif` is unavailable, raise a clear `RuntimeError` explaining how to install `pillow-heif` or convert `.heic`/`.heif` photos to `.jpg`/`.png` before creating any `work_dir`.
6. **Empty result**:
   - If zero supported images are discovered, raise `ValueError` with a clear message.
7. **Effective sort resolution**:
   - `sort_mode == "auto"`:
     - If all inputs are explicit files (no directories expanded): `effective_sort = "input"`.
     - If any input is a directory: `effective_sort = "natural"`.
   - Otherwise validate `sort_mode in {"natural", "input", "mtime", "exif"}` (`ValueError` otherwise) and set `effective_sort = sort_mode`.
8. **Deterministic ordering semantics**:
   - `natural_key(text)`: splits `text.casefold()` on `(\d+)` into `(0, int(tok))` for digit runs and `(1, tok)` for non-digit runs so `"page_2.jpg"` < `"page_10.jpg"`.
   - Tie-breaker for duplicate basenames across multiple directories: `(natural_key(path.name), natural_key(os.path.normcase(str(path))))`.
   - `"input"`: preserves caller order; files inside an expanded directory use natural order within that directory.
   - `"natural"`: sorts globally by `(natural_key(path.name), natural_key(os.path.normcase(str(path))))` (or relative POSIX path when scanning a single recursive directory so subdirectories stay grouped naturally).
   - `"mtime"`: sorts by `(st_mtime_ns, natural_key(path.name), natural_key(os.path.normcase(str(path))))`.
   - `"exif"`: reads EXIF timestamps header-only (without decoding full pixel buffers) using Pillow's Exif sub-IFD:
     ```python
     exif = img.getexif()
     exif_ifd = exif.get_ifd(0x8769)
     ```
     Lookup priority: `exif_ifd.get(36867)` (`DateTimeOriginal`) -> `exif_ifd.get(36868)` (`DateTimeDigitized`) -> `exif.get(36867)` -> `exif.get(36868)` -> `exif.get(306)` (`DateTime`).
     Optional sub-second tie-breaker: `exif_ifd.get(37521)` (`SubSecTimeOriginal`, `0x9291`) stripped of `\x00`/whitespace.
     Strip `\x00` and whitespace; parse `"%Y:%m:%d %H:%M:%S"` (with ISO-8601 fallback); reject invalid/zero placeholders (`"0000:00:00 00:00:00"` or year < 1900).
     Valid timestamps sort by `(0, parsed_epoch_or_tuple, subsec_str, natural_tie_key)`; missing/unparseable timestamps fall back cleanly to `(1, st_mtime_ns, "", natural_tie_key)`.

### 3.3 Fingerprinting & Metadata (`probe_image_sequence`)
Signature:
```python
def resolve_image_motion_mode(requested_mode: MotionMode) -> MotionMode:
    """Resolve AUTO -> PAGE_FLIP while preserving explicit PAGE_FLIP or SCROLL."""


def probe_image_sequence(
    image_paths: Sequence[Path],
    *,
    source_display_path: Path,
    effective_sort: str,
    requested_mode: MotionMode = MotionMode.PAGE_FLIP,
) -> VideoMeta:
```
Rules:
1. Validates `image_paths` is non-empty.
2. Opens the first image inside a `with` block, applies `ImageOps.exif_transpose` (closing intermediate copy if `transposed is not raw`), and captures `(width, height)`. Wraps `(OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError, EOFError, ValueError)` into a descriptive `ValueError` naming the offending file.
3. Computes `sha256_head` over `(effective_sort, resolve_image_motion_mode(requested_mode).value, [(index, path.name, size, partial_sha256), ...])`.
4. Never writes to disk.

### 3.4 Lossless Keyframe Materialization (`ingest_image_sequence`)
Signature:
```python
def ingest_image_sequence(
    image_paths: Sequence[Path],
    work_dir: Path,
    store: JobStore,
    *,
    meta: VideoMeta,
    requested_mode: MotionMode = MotionMode.PAGE_FLIP,
    progress: Callable[[str], None] | None = None,
) -> ImageSequenceIngestResult:
```
Rules:
1. Resolves `detected_mode = resolve_image_motion_mode(requested_mode)`:
   - `MotionMode.SCROLL` -> `trigger_kind = INITIAL` (`idx == 0`) else `SCROLL_STRIDE`.
   - `MotionMode.PAGE_FLIP` -> `trigger_kind = INITIAL` (`idx == 0`) else `PAGE_FLIP`.
2. Creates `work_dir / "keyframes"`.
3. Iterates `image_paths` **one image at a time** (O(1) memory):
   - Opens inside `with Image.open(src_path) as raw:` wrapping decode failures `(OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError, EOFError)` into a descriptive `ValueError` naming `src_path`.
   - Captures raw EXIF orientation tag `exif.get(274)` and EXIF datetime via the same `exif.get_ifd(0x8769)` helper.
   - Applies `transposed = ImageOps.exif_transpose(raw)` and converts safely to `RGB`:
     - If `transposed.mode in {"RGBA", "LA", "PA", "RGBa", "La"}` or `"A" in transposed.getbands()` or `(transposed.mode == "P" and "transparency" in transposed.info)`: convert to `"RGBA"`, composite onto solid white `Image.new("RGB", transposed.size, (255, 255, 255))` via alpha mask.
     - Else if `transposed.mode.startswith("I;16")` or `transposed.mode == "I"`: scale 16-bit/integer channel values cleanly (`arr >> 8` clipped to `uint8`) into `"RGB"` so bright values are not clamped to solid white.
     - Else: `transposed.convert("RGB")`.
   - Computes sharpness and 64-bit `dhash_hex` by reusing `compute_sharpness`, `compute_dhash`, and `dhash_to_hex` from `video_scribe.ingest.motion` on a downscaled grayscale copy (max side 480 px).
   - Saves atomically to `work_dir / "keyframes" / f"kf_{idx:05d}.png"` (`format="PNG"`): writes to sibling `.kf_{idx:05d}.{pid}.tmp.png`, replaces via `os.replace` with brief `PermissionError` retry (3 attempts, 50 ms backoff for Windows indexers), and unlinks the `.tmp.png` in `finally`.
   - Closes every newly created intermediate `PIL.Image` (`if transposed is not raw`, `rgba`, `rgb`, etc.) in `try...finally` before advancing.
   - Builds `KeyframeRecord(frame_id=f"kf_{idx:05d}", seq_index=idx, timestamp_sec=float(idx), trigger_kind=..., image_path=str(dest_path), width=w, height=h, sharpness=..., dhash_hex=..., segment_index=0)` and persists via frozen **`store.upsert_keyframe(record)`** (or batch **`store.upsert_keyframes(records)`**).
4. Atomically writes `work_dir / "image_sources.json"` (only after all images succeed) containing:
   ```json
   {
     "schema_version": "video-scribe-image-sources/1.0",
     "codec": "image_sequence",
     "source_path": "...",
     "total_images": 12,
     "images": [
       {
         "frame_id": "kf_00000",
         "seq_index": 0,
         "original_path": "...",
         "filename": "page_01.jpg",
         "file_size_bytes": 1234567,
         "width": 2000,
         "height": 2800,
         "exif_orientation": 6,
         "exif_datetime": "2026:11:28 10:12:03"
       }
     ]
   }
   ```
5. Input photos are strictly read-only and never modified.

---

## 4. Pipeline & Resume Contract (`src/video_scribe/pipeline.py`)

### 4.1 New Public Methods on `VideoScribePipeline`
1. `extract_images(...) -> PipelineResult`:
   ```python
   def extract_images(
       self,
       inputs: Sequence[Path],
       *,
       job_id: str | None = None,
       mode: MotionMode = MotionMode.PAGE_FLIP,
       sort_mode: ImageSortMode = "auto",
       recursive: bool = False,
       work_dir: Path | None = None,
       output_dir: Path | None = None,
       photo_enhance: str | None = None,
   ) -> PipelineResult:
   ```
2. `scan_images(...) -> ScanResult`:
   ```python
   def scan_images(
       self,
       inputs: Sequence[Path],
       *,
       job_id: str | None = None,
       mode: MotionMode = MotionMode.PAGE_FLIP,
       sort_mode: ImageSortMode = "auto",
       recursive: bool = False,
       work_dir: Path | None = None,
   ) -> ScanResult:
   ```

Shared lifecycle & safety invariants for BOTH `extract_images` and `scan_images`:
1. **Pre-store validation (zero stray directories on bad input)**:
   - If `job_id is not None`: validate `job_id = _plain_job_dir_name(job_id)` BEFORE opening `JobStore`.
   - Call `discover_images(inputs, sort_mode=sort_mode, recursive=recursive)` and `probe_image_sequence(...)` BEFORE opening `JobStore`.
2. **Existing manifest verification (no cross-job corruption)**:
   - When `store.load_manifest()` is not `None`:
     - Verify `manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC` (else raise `PipelineError`: work dir belongs to a video job, not an image sequence).
     - Verify `manifest.video_meta.sha256_head == meta.sha256_head` (else raise `PipelineError`: photo set/order changed; choose a new `--job-id`/`--work-dir`).
3. **Atomic ingestion & mid-ingestion crash recovery (ZERO silent truncation)**:
   - Never compare `StageName` with `<` / `>` (it is a `StrEnum`!). Always use explicit stage-set membership:
     `_PRE_EXTRACT_STAGES = frozenset({StageName.INIT, StageName.PROBE, StageName.SCAN})`.
   - Determine whether ingestion is needed:
     - `needs_ingest = (manifest.current_stage in _PRE_EXTRACT_STAGES) or (len(existing_keyframes) != len(image_paths)) or (not all_keyframes_contained_and_present(existing_keyframes, store.work_dir))`.
   - If `needs_ingest`:
     - Set `manifest.current_stage = StageName.SCAN`, `total_keyframes = 0`, `status = JobStatus.RUNNING`.
     - Call `store.delete_keyframes_for_segment(0)` and clean any stale `kf_*.png` inside `store.keyframes_dir` so partial files/rows from an earlier crashed ingestion cannot survive.
     - Run `ingest_image_sequence(...)`.
     - ONLY AFTER all `len(image_paths)` photos succeed and `image_sources.json` is written, atomically update manifest to `current_stage = StageName.EXTRACT_FRAMES`, `detected_mode = result.detected_mode`, `total_keyframes = len(result.keyframes)`, `roi = result.roi`, `last_completed_segment = 0`.
4. **Downstream delegation**:
   - `extract_images` passes `Path(manifest.video_meta.path)` to `self._continue(store, manifest, Path(manifest.video_meta.path), output_dir=output_dir, photo_enhance=photo_enhance)`.
   - `scan_images` writes `batches_plan.json` (using `batch_size_scroll` if `SCROLL` else `batch_size_page`) and updates manifest to `StageName.EXTRACT_FRAMES` / `JobStatus.PAUSED`.

### 4.2 `_needs_scan()`, `_ensure_keyframes()`, and `resume()` Compatibility for `image_sequence`
1. **`_needs_scan(manifest, keyframes)`**:
   - MUST branch FIRST on `if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC: return False` (image sequences are NEVER scanned via FFmpeg `plan_segments`/`extract_keyframes`!).
2. **`_ensure_keyframes(store, manifest, video_path)`**:
   - MUST branch FIRST on `if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC:`:
     - Never call `extract_keyframes()`.
     - Validate `manifest.current_stage not in _PRE_EXTRACT_STAGES`, `manifest.total_keyframes > 0`, `len(keyframes) == manifest.total_keyframes`, and every `kf.image_path` resolves inside `(store.work_dir / "keyframes").resolve()` and exists on disk.
     - If any check fails, raise `PipelineError` instructing the user to re-run `extract-images` or `scan-images`.
     - Return `(keyframes, manifest)`.
3. **`resume(job_id, *, work_dir=None, video_path=None, output_dir=None)`**:
   - Branch FIRST on `if manifest.video_meta.codec == IMAGE_SEQUENCE_CODEC:` BEFORE `path.is_file()` and `probe_video()`!
   - If `video_path is not None`: raise `PipelineError("Cannot pass --video when resuming an image_sequence job")`.
   - Validate completeness via the same `_ensure_keyframes` invariant (`manifest.current_stage not in _PRE_EXTRACT_STAGES`, `len(keyframes) == manifest.total_keyframes > 0`, every file present inside `work_dir/keyframes/`).
   - Update manifest (`status = JobStatus.RUNNING`, `error_message = None`, `updated_at = utc_now_iso()`) and delegate to `self._continue(store, manifest, Path(manifest.video_meta.path), output_dir=output_dir)` so unfinished SQLite VLM batches resume with zero duplicate API calls.

---

## 5. CLI Contract (`src/video_scribe/cli.py`)

### 5.1 `video-scribe extract-images`
```text
video-scribe extract-images <INPUT>... [OPTIONS]
```
Options:
- `inputs`: `Annotated[list[Path], typer.Argument(help="Image files or directories")]` — **do NOT put `exists=True`** on the Typer argument so missing paths are handled by `_fail()` with exit code `1` (not Click's exit code `2`).
- `--config / -c <path>`
- `--provider <str>` (`openai_compatible|ollama|lmstudio|vllm|llama_cpp`)
- `--base-url <str>`
- `--model <str>`
- `--mode <str>` (`page|scroll|auto`, default `page`; `auto` maps cleanly to `page`)
- `--sort <str>` (`auto|natural|input|mtime|exif`, default `auto`)
- `--recursive / -r` (`bool`, default `False`)
- `--job-id <str>`
- `--work-dir <path>`
- `--output / -o <path>`
- `--enhance <str>` (`auto|on|off`) — MUST wire BOTH `_recognition_overrides(photo_enhance=enhance_value)` (for VLM input) AND `pipeline.extract_images(..., photo_enhance=enhance_value)` (for Stage 4 figure cropping & export), matching `extract` in `cli.py`.

Exit codes:
- `0`: completed successfully.
- `1`: runtime/input error (missing file/dir, empty dir, corrupt image, unconfigured VLM, missing `pillow-heif`, fingerprint mismatch, etc.).
- `2`: invalid CLI option value (`--provider`, `--mode`, `--sort`, `--enhance`).

### 5.2 `video-scribe scan-images`
```text
video-scribe scan-images <INPUT>... [OPTIONS]
```
Options:
- `inputs`: `Annotated[list[Path], typer.Argument(help="Image files or directories")]` (no `exists=True`; missing path exits `1`).
- `--config / -c <path>`
- `--mode <str>` (`page|scroll|auto`, default `page`; `auto` maps cleanly to `page`, full parity with `extract-images`)
- `--sort <str>` (`auto|natural|input|mtime|exif`, default `auto`)
- `--recursive / -r` (`bool`, default `False`)
- `--job-id <str>`
- `--work-dir <path>`
- `--json` (prints standard `_scan_payload` JSON to stdout, progress to stderr).

---

## 6. File Ownership Whitelist (Phase 8.1)

Implementation may touch ONLY:
- `src/video_scribe/ingest/images.py` (new)
- `src/video_scribe/ingest/__init__.py` (export new symbols)
- `src/video_scribe/pipeline.py` (`extract_images`, `scan_images`, `_needs_scan`, `_ensure_keyframes`, `resume` branch for `image_sequence`)
- `src/video_scribe/cli.py` (`extract-images`, `scan-images`, `_parse_sort_mode`)
- `tests/unit/test_image_sequence.py` (new)
- `tests/adversarial/test_phase81_adversarial.py` (new)

---

## 7. Acceptance Criteria (Definition of Done)

1. `discover_images` handles single dir, recursive dir (no symlink loops, no symlink escape), explicit file list, mixed args, hidden/AppleDouble skipping, case-insensitive/inode deduplication, natural sort (`2` before `10`, multi-dir tie-break), EXIF `get_ifd(0x8769)` `DateTimeOriginal` sort with `SubSecTimeOriginal` & fallback, and clear HEIC error when `pillow-heif` is absent.
2. `ingest_image_sequence` applies EXIF transpose (`Orientation=6/3/8`), flattens all alpha modes (`RGBA`/`LA`/`PA`/`RGBa`/`La`/`P+transparency`) onto white, scales 16-bit TIFFs safely, reuses `motion.py` dHash/sharpness helpers, writes pristine PNGs atomically into `work_dir/keyframes/kf_NNNNN.png` with guaranteed PIL/temp cleanup, preserves source photos byte-for-byte untouched, and emits `image_sources.json`.
3. Full offline E2E (`extract-images` with stub recognizer -> `export` md/docx/json -> `report --lang zh` -> `revise --apply-patch`) succeeds cleanly on `>= 2` images (verifying `_needs_scan` NEVER invokes FFmpeg).
4. Resumability & crash safety:
   - Interrupting mid-VLM and calling `video-scribe resume` (or re-running `extract-images` with same `--work-dir`) produces **zero duplicate VLM batch calls** and never invokes `probe_video()`.
   - Simulating a mid-ingestion crash (partial keyframes in `state.db` while stage is `SCAN`) causes `resume()` to refuse silent truncation and causes re-running `extract-images` to cleanly replace partial rows/files.
   - Reusing `--work-dir` with reordered/altered photos or a video job fails fast with `PipelineError`.
5. CLI exit codes verified (`0` ok, `1` missing path / empty dir / corrupt image, `2` invalid `--sort`/`--mode`/`--enhance`/`--provider`), and `--enhance` dual wiring verified for both VLM input and figure cropping.
6. `ruff check src tests` passes and full `pytest tests/unit tests/adversarial tests/integration` passes with zero regressions.
7. Hydrogen independent cold-context code review returns `APPROVE (0 P0, 0 P1)`.
