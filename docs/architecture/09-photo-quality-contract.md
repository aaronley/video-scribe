# 09. Photo Burst Deduplication, Perspective Dewarp & Prompt Enhancement Contract (Phase 8.3)

> Status: Locked v1.2 (Neon -> Hydrogen Round-2 red-team contract review: APPROVE 0 P0, 0 P1)
> Scope: Phase 8.3 — Upgrade the native document-photo pipeline (`extract-images`, `scan-images`) with O(1)-memory burst-duplicate/blurry-retake best-frame selection (`--dedup-burst`), safe 6-gate 4-point perspective rectification (`--dewarp auto|on|off`), and functional-spec document VLM prompt refinements.

---

## 1. Goals & Non-Goals

### Goals
1. **Burst-Duplicate & Blurry-Retake Best-Frame Selection (`--dedup-burst`)**:
   - Real-world phone shoots frequently include 2–3 back-to-back retakes of the same page (hand shake, autofocus miss, accidental double-tap).
   - Stream through ordered photos in **O(1) memory**, cluster consecutive near-duplicates using a conservative two-stage gate (**64-bit dHash** + **zero-mean Hann-windowed phase-correlation aligned grayscale SSIM**, with symmetric blur-equalized fallback for sharp-vs-blurry pairs), select the sharpest photo (highest Laplacian variance) per cluster, and record complete provenance of every dropped retake in `work/<job_id>/image_sources.json`.
   - Quantitative baseline on 45 real sequential document photos (`runs/input/lsc模块`): minimum consecutive dHash = `15`, maximum aligned SSIM = `0.639` — defaults (`dhash <= 10`, `aligned_ssim >= 0.80`, `max_shift <= 8%`) preserve **100% of distinct pages (0 false drops)** while pruning burst retakes.
2. **Safe 4-Point Document Perspective Rectification (`--dewarp auto|on|off`)**:
   - Detect tilted/trapezoidal paper sheets or angled monitors sitting on a contrasting desk/bezel and rectify them via `cv2.getPerspectiveTransform` + `cv2.warpPerspective` BEFORE writing `work/<job_id>/keyframes/kf_XXXXX.png`, ensuring VLM recognition, `bbox_norm` figure cropping, report thumbnails, and `revise` all share the **exact same rectified coordinate space**.
   - Enforce a **6-gate anti-false-crop invariant** so `dewarp="auto"` NEVER crops onto an inner table/shaded callout/dark code card inside a full-frame document photo and NEVER touches clean digital screenshots (`applied=False`).
3. **Functional-Spec Photo VLM Prompt Refinements**:
   - Incorporate real-world `lsc_module` reconstruction lessons into `SYSTEM_PROMPT`: recognize ordered photo sequences as well as screen recordings; ignore bezels/paper borders/desk shadows; preserve requirement IDs, signal/bus identifiers, and units verbatim; emit table captions (`表 X-Y` / `Table X-Y`) as preceding paragraph blocks (matching `markdown.py` / `healer.py`); avoid repeating continuation table headers; prefer Mermaid `stateDiagram-v2` for state machines / cyclic mode diagrams and `flowchart LR`/`TD` for architecture/pipelines.
4. **100% Phase 8.1 Backward Compatibility & Zero Frozen-Schema Changes**:
   - Zero edits to `src/video_scribe/schemas/*`, `src/video_scribe/state/store.py`, `src/video_scribe/ingest/enhance.py`, or `pyproject.toml`.
   - Zero new dependencies (uses existing OpenCV, NumPy, Pillow).
   - Default Phase 8.1 invocations (`dedup_burst=False`, `dewarp="auto"`) keep identical `sha256_head` fingerprints and never alter clean digital/synthetic images.

### Non-Goals
- Deep-learning page dewarping models (GeoTr/DewarpNet) or curved-book spine unwarping (out of scope for zero-new-dependency local CPU pipeline).
- Mutating original input photos on disk (input paths remain strictly read-only).

---

## 2. Frozen Invariants (Must NOT Change)

- `src/video_scribe/schemas/*` (untouched)
- `src/video_scribe/state/store.py` (untouched)
- `src/video_scribe/ingest/enhance.py` (untouched — Phase 6 Lab/FFT/deskew invariants remain intact)
- `pyproject.toml` (untouched — zero new dependencies)
- Input photos are strictly read-only; peak memory during photo ingestion stays O(1) (at most 1 full-resolution decoded image + 2 small `<= 480px` grayscale thumbnails in RAM).

---

## 3. Pillar 1: 4-Point Document Perspective Dewarp (`src/video_scribe/ingest/dewarp.py`)

### 3.1 Public API & Types
```python
DEWARP_MODES: tuple[str, ...] = ("auto", "on", "off")
DewarpMode = Literal["auto", "on", "off"]

@dataclass(frozen=True, slots=True)
class DewarpResult:
    image: np.ndarray
    applied: bool
    mode: DewarpMode
    corners: tuple[tuple[float, float], ...] | None  # ordered [TL, TR, BR, BL] in input pixel coords
    area_ratio: float
    max_edge_ratio: float
    max_tilt_deg: float
    reason: str

def detect_document_quad(
    image: np.ndarray,
    *,
    force: bool = False,
) -> tuple[np.ndarray | None, dict[str, Any]]: ...

def dewarp_document_image(
    image: np.ndarray,
    *,
    mode: DewarpMode | str = "auto",
) -> DewarpResult: ...

def dewarp_pil_image(
    img: Image.Image,
    *,
    mode: DewarpMode | str = "auto",
) -> tuple[Image.Image, DewarpResult]: ...
```

### 3.2 Detection & 6-Gate Anti-False-Crop Specification
1. **Mode parsing**: accepts `"auto"`, `"on"`, `"off"` (case-insensitive, stripped; raises `ValueError` otherwise). Mode `"off"` immediately returns a copy with `applied=False, reason="mode_off"`.
2. **Minimum size & clean-digital screenshot guard**:
   - Empty / non-2D/3D / `min(h, w) < 120` -> returns copy with `applied=False, reason="too_small"`.
   - Under `mode="auto"` (`force=False`): calls `detect_screen_photo(image)` from `video_scribe.ingest.enhance`. Guard clean digital screenshots via **exact reason check**:
     - If `"digital_discrete_background" in assessment.reasons` or any of `{"empty_or_invalid", "too_small", "constant_image"}` is in `assessment.reasons`: return copy immediately with `applied=False, reason="clean_digital"`.
     - Do **NOT** abort solely on `not assessment.is_screen_photo` — well-lit physical paper photos (lacking LCD moire) and denoised dark-theme desk photos have continuous camera histograms (`"digital_discrete_background"` absent) and proceed into Gates 1–5, where flat or full-frame images are cleanly rejected.
   - Under `mode="on"` (`force=True`): bypasses the `"digital_discrete_background"` pre-filter so synthetic/clean tilted scans can be rectified when explicitly requested (Gates 1–5 still enforce valid outer-sheet geometry).
3. **Working-resolution candidate extraction (O(1) memory)**:
   - Resize BGR copy to `max_side <= 640` (`scale_x = orig_w / work_w`, `scale_y = orig_h / work_h`).
   - Extract candidate 4-point polygons from TWO complementary paths:
     - **Path A (Luminance sheet segmentation)**: Gaussian blur on Lab `L*` -> Otsu threshold (testing both bright-on-dark and dark-on-bright polarities) -> morphological closing (`k = max(5, (min(wh, ww) // 40) | 1)`) to bridge text strokes -> external contours sorted by area (top 5) -> `cv2.approxPolyDP` across `eps_factor in (0.015, 0.02, 0.03, 0.04, 0.05)` collecting 4-vertex polygons.
     - **Path B (Edge quad segmentation)**: Gaussian blur on grayscale -> adaptive Canny (`0.5*med`, `1.5*med`, floored `(30, 100)`) -> dilate+close (`3x3` / `5x5`) -> external contours sorted by area (top 5) -> `cv2.approxPolyDP` across the same `eps_factor` sweep collecting 4-vertex polygons.
4. **Strict 6-Gate Verification (ALL 6 gates must pass)**:
   - **Gate 1 — Area Coverage**: `0.35 <= area_ratio <= 0.96` (never crops an inner table/diagram `< 35%`; never resamples an already full-frame sheet `> 96%`).
   - **Gate 2 — Convexity & Interior Angles**: `cv2.isContourConvex` is True, and all 4 interior angles lie in `[55.0°, 125.0°]`.
   - **Gate 3 — Collision-Free Centroid Clockwise Corner Ordering**:
     - Compute centroid `(cx, cy) = mean(pts, axis=0)`.
     - Sort the 4 vertices in **clockwise order in image coordinates (`y` downward)** by ascending `math.atan2(y - cy, x - cx)` (guarantees 4 distinct non-crossing vertices on any convex quad regardless of tilt or trapezoid skew).
     - Rotate the 4-vertex cycle so the vertex minimizing `(x + y, y, x)` is at index `0` (`TL`), yielding `[TL, TR, BR, BL]`.
     - Verify every edge length `>= 32.0` work pixels.
   - **Gate 4 — Measurable Perspective / Tilt & Working-Res Aspect Bounds**:
     - `top_len = dist(TL, TR)`, `bot_len = dist(BL, BR)`, `left_len = dist(TL, BL)`, `right_len = dist(TR, BR)`.
     - `est_w = max(top_len, bot_len)`, `est_h = max(left_len, right_len)`.
     - `max_edge_ratio = max(top_len / bot_len, bot_len / top_len, left_len / right_len, right_len / left_len)`.
     - Directed-edge angular tilt (no mod-90 folding bug):
       - For horizontal edges (`TL -> TR`, `BL -> BR`): `deg = abs(math.degrees(math.atan2(dy, dx)))`, `tilt = min(deg, abs(180.0 - deg))`.
       - For vertical edges (`TL -> BL`, `TR -> BR`): `deg = abs(math.degrees(math.atan2(dy, dx)))`, `tilt = abs(90.0 - deg)`.
       - `max_tilt_deg = max(top_tilt, bot_tilt, left_tilt, right_tilt)`.
     - Require `(max_edge_ratio >= 1.04) or (max_tilt_deg >= 2.0)` (if already flat/straight -> reject with `reason="already_flat"`).
     - Reject extreme/unphysical geometry: `max_edge_ratio > 2.2`, or working-res aspect `est_w / est_h` outside `[0.35, 3.0]`.
   - **Gate 5 — Exterior-vs-Interior Contrast & Anti-Table/Code-Card Guard**:
     - On the `<= 640px` Lab `L*` channel: build filled quad mask `M`.
     - Interior sample = `erode(M, 5x5)`; Exterior ring = `dilate(M, ring_k) & ~dilate(M, 5x5)` where `ring_k = max(13, (min(wh, ww) // 12) | 1)`. Require `>= 64` pixels in both interior and exterior ring (rejects quads hugging all 4 image borders).
     - Compute `int_med`, `int_p25`, `int_p75` over `L[interior]`, and `ext_med`, `ext_p15`, `ext_p85`, `ext_std` over `L[exterior]`.
     - Must satisfy one of two strictly separated polarities:
       - **Light document on darker desk/bezel**:
         - `int_p75 >= 145.0` AND `(int_p75 - ext_med >= 25.0)` AND `(int_p75 - ext_p85 >= 12.0)` (proves exterior is NOT uniform bright white paper surrounding a bordered table).
         - **Anti-vignette / anti-exterior-text guard (v1.2)**: compute illumination-invariant dark-stroke response ONCE per `detect_document_quad` call on working-resolution Lab `L*` via `l_smoothed = cv2.GaussianBlur(l_work, (5, 5), 1.5)` (averages out Floyd-Steinberg dither and bright salt speckles such as mode-`"1"` scans on dark desks while preserving multi-pixel text-stroke valleys) followed by `blackhat = cv2.morphologyEx(l_smoothed, cv2.MORPH_BLACKHAT, 15x15 rect)` (15×15 captures both normal body text and thick bold headings at 640px scale). Step the inner exclusion buffer out to `11x11` (`inner_text_guard = dilate(M, 11x11) > 0`, 5px border clearance so 3–7px drop-shadows or thin bezel valleys along a sheet sitting on a medium-tone desk never false-trigger). Evaluate two **bounded** local exterior regions (never unbounded `~dilate(M)` so distant cluttered desk corners/keyboards on 35%–50%-area sheets are ignored):
           - `exterior_text_ring = (dilate(M, text_ring_k) > 0) & (~inner_text_guard)` where `text_ring_k = max(21, (min(wh, ww) // 10) | 1)`
           - `exterior_text_band = (dilate(M, text_band_k) > 0) & (~inner_text_guard)` where `text_band_k = max(35, (min(wh, ww) // 4) | 1)`
           - For each region with `count_nonzero >= 64`, compute `float(np.mean(blackhat[region] >= 28))`. Reject with `reason="exterior_contains_text"` if EITHER `ext_ring_text_frac >= 0.015` OR `ext_band_text_frac >= 0.015`. (Quantitative validation post-smoothing: `IMG_20261128_213130.jpg` gives `r28=0.1115, b28=0.1047` -> rejected; synthetic 6px drop-shadow on medium desk `L=135` gives `0.0000/0.0000` -> allowed; cluttered far-corner sticky note on 45%–46%-area desk gives `0.0001/0.0000` -> allowed; mode-`"1"` dithered scan -> allowed; `photo_sequence_moire` gives `0.0000/0.0000` -> allowed.)
       - **Dark-theme screen/sheet on brighter desk/wall**:
         - Interior MUST genuinely be dark-themed (`int_med <= 115.0` AND `int_p75 <= 145.0`, matching `enhance.py`'s `_DARK_PAPER_L_THRESH = 115.0` so gray-shaded tables/callout cards inside light pages are rejected!).
         - Strong bright exterior contrast: `(ext_med - int_p25 >= 25.0)` AND `(ext_p15 - int_p25 >= 12.0)`.
         - Anti-embedded-dark-code-block guard: exterior surround MUST NOT contain dense dark document text strokes (`float(np.mean(L[exterior] < 105.0)) < 0.025` AND `ext_std < 35.0`), rejecting with `reason="exterior_contains_text"` otherwise.
     - When no candidate quad passes all 6 gates: `detect_document_quad` tracks `saw_exterior_text` across **both** the Light-Paper and Dark-Theme branches; if `saw_flat`, report `reason="already_flat"`; else if `saw_exterior_text`, report `reason="exterior_contains_text"`; else report `reason="no_valid_quad"`.
   - **Gate 6 — Coordinate Mapping & Clamped Rectification**:
     - Map winning candidate (largest `area_ratio` among quads passing Gates 1–5) back to original full-res coordinates (`x * scale_x`, `y * scale_y`), clamped to `[0, orig_w - 1]` and `[0, orig_h - 1]`.
     - Destination size: `dst_w = clamp(round(max(top_full, bot_full)), 64, max(orig_w, orig_h))`, `dst_h = clamp(round(max(left_full, right_full)), 64, max(orig_w, orig_h))`.
     - Perspective transform: `M = cv2.getPerspectiveTransform(src_quad, dst_quad)` + `cv2.warpPerspective(bgr, M, (dst_w, dst_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)` (and warp alpha channel with `INTER_LINEAR` if BGRA).
     - `dewarp_pil_image` aligns PIL mode preservation with `enhance_pil_image` (`L`, `RGBA`, `P` with/without `"transparency"` in `img.info`, `RGB`, `1`, `LA`), returning `(out_img, result)` with exact mode fidelity.

---

## 4. Pillar 2: Burst-Duplicate & Blurry-Retake Selection (`src/video_scribe/ingest/images.py`)

### 4.1 Constants & Data Types
- `DEFAULT_BURST_DHASH_THRESHOLD = 10`
- `DEFAULT_BURST_SSIM_THRESHOLD = 0.80`
- `DEFAULT_BURST_MAX_SHIFT_RATIO = 0.08`
- `_BURST_ALIGN_SIZE = 240`
- `DroppedDuplicateRecord` (dataclass):
  - `original_path: str`
  - `filename: str`
  - `kept_original_path: str`
  - `kept_frame_id: str`
  - `dhash_distance: int` (Hamming distance to the cluster anchor at clustering time)
  - `aligned_ssim: float` (effective aligned SSIM against the cluster anchor)
  - `sharpness: float`
  - `kept_sharpness: float` (sharpness of the cluster's winning photo)
  - `reason: str = "burst_duplicate"`
- `BurstFilterResult` (dataclass):
  - `kept_paths: list[Path]`
  - `dropped: list[DroppedDuplicateRecord]`
- `ImageSequenceIngestResult` (updated dataclass, backward-compatible defaults):
  - existing fields (`video_meta`, `keyframes`, `roi`, `detected_mode`, `sources_manifest_path`)
  - `dropped_duplicates: list[DroppedDuplicateRecord] = field(default_factory=list)`
  - `dewarped_count: int = 0`

### 4.2 Streaming O(1) Algorithm (`filter_burst_duplicates`)
```python
def filter_burst_duplicates(
    ordered_paths: Sequence[Path],
    *,
    dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD,
    ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD,
    max_shift_ratio: float = DEFAULT_BURST_MAX_SHIFT_RATIO,
    progress: Callable[[str], None] | None = None,
) -> BurstFilterResult:
```
Rules:
1. Validate `ordered_paths` non-empty (`ValueError`), `0 <= dhash_threshold <= 64`, `0.0 < ssim_threshold <= 1.0`, `0.0 <= max_shift_ratio <= 0.4`.
2. If `len(ordered_paths) == 1`: return `BurstFilterResult(kept_paths=[Path(ordered_paths[0]).resolve()], dropped=[])`.
3. Stream ONE image at a time (closing every PIL image in `try...finally`; wrapping `_DECODE_ERRORS` into `ValueError` naming the offending file):
   - `exif_transpose` -> `_to_clean_rgb` -> downscale `<= 480px` grayscale `g480` -> `sharpness = compute_sharpness(g480)`, `dhash_int = compute_dhash(g480)`, `g240 = cv2.resize(g480, (240, 240), interpolation=cv2.INTER_AREA)`.
4. **Anchor-based consecutive clustering (zero drift chaining, sign-corrected alignment & blurry-first-shot handling)**:
   - Maintain only the current open cluster: `anchor_dhash`, `anchor_sharpness`, `anchor_g240`, `best_path`, `best_sharpness`, and a tiny list of cluster member tuples `(path, sharpness, dhash_dist_to_anchor, ssim_to_anchor)`.
   - For each incoming photo `curr`:
     - `dist = hamming_distance(anchor_dhash, curr_dhash)`.
     - Match check (when `dist <= dhash_threshold`):
       - **Zero-mean Hann-windowed `phaseCorrelate` with sign correction & finite guard**:
         - If `float(np.std(anchor_g240)) < 1.0` or `float(np.std(curr_g240)) < 1.0`: short-circuit `dx, dy = 0.0, 0.0`.
         - Else subtract per-image mean (`a_zm = anchor_g240.astype(np.float32) - float(np.mean(anchor_g240))`, `c_zm = curr_g240.astype(np.float32) - float(np.mean(curr_g240))`), run `(raw_dx, raw_dy), _conf = cv2.phaseCorrelate(a_zm, c_zm, hann_window_240)`, and **negate** to match `_extract_aligned_overlap(prev, curr, dx, dy)` convention (`dx = -float(raw_dx)`, `dy = -float(raw_dy)`).
         - If `not (math.isfinite(dx) and math.isfinite(dy))`: treat as `is_dup = False`.
       - `max_shift_px = _BURST_ALIGN_SIZE * max_shift_ratio`.
       - If `abs(dx) <= max_shift_px and abs(dy) <= max_shift_px`:
         - `ov = _extract_aligned_overlap(anchor_g240, curr_g240, dx, dy)`
         - `patch_a, patch_b = ov if ov is not None else (anchor_g240, curr_g240)`
         - `ssim = compute_ssim(patch_a, patch_b)`
         - **Blurry-first / sharp-second equalization fallback**:
           - If `ssim < ssim_threshold` and `dist <= max(4, dhash_threshold // 2)` and `max(anchor_sharpness, curr_sharpness) > 0.0` and `min(anchor_sharpness, curr_sharpness) < 0.4 * max(anchor_sharpness, curr_sharpness)`:
             - Apply symmetric `cv2.GaussianBlur(..., (5, 5), 1.2)` to both `patch_a` and `patch_b` and compute `blurred_ssim = compute_ssim(blur_a, blur_b)`; set `ssim = max(ssim, blurred_ssim)`.
         - `is_dup = ssim >= ssim_threshold`.
       - Else: `is_dup = False` (large shift = user scrolled/panned to different content!).
     - If `is_dup`:
       - Append `(curr_path, curr_sharpness, dist, ssim)` to current cluster.
       - Update winner ONLY if `curr_sharpness > best_sharpness` (strict `>` guarantees deterministic earlier-photo tie-break).
     - Else:
       - Flush current cluster: append `best_path` to `kept_paths` (`kept_frame_id = f"kf_{len(kept_paths) - 1:05d}"`), emit a `DroppedDuplicateRecord` for every non-winning member in the cluster.
       - Start new cluster anchored at `curr`.
5. Flush final cluster at loop end. Guarantee `len(kept_paths) >= 1` and `len(kept_paths) + len(dropped) == len(ordered_paths)`.

### 4.3 Integration with `probe_image_sequence` & `ingest_image_sequence`
1. `probe_image_sequence(..., dedup_burst: bool = False, dewarp_mode: DewarpMode = "auto", burst_dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD, burst_ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD)`:
   - Validate `dewarp_mode in DEWARP_MODES` (`ValueError` otherwise).
   - Fingerprint backward compatibility:
     - If `not dedup_burst and dewarp_mode == "auto"`: serialize `[effective_sort, resolved_mode.value, entries]` (byte-identical to Phase 8.1!).
     - Otherwise build canonical options dict: `opts = {"dedup_burst": bool(dedup_burst), "dewarp": dewarp_mode}`; if `dedup_burst`, also include `"burst_dhash_threshold": int(burst_dhash_threshold)` and `"burst_ssim_threshold": round(float(burst_ssim_threshold), 4)` so any threshold or mode edit in YAML/CLI changes `sha256_head`.
2. `ingest_image_sequence(..., dedup_burst: bool = False, dewarp_mode: DewarpMode = "auto", burst_dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD, burst_ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD)`:
   - Validate `dewarp_mode in DEWARP_MODES`.
   - If `dedup_burst`: run `burst_res = filter_burst_duplicates(...)`, use `active_paths = burst_res.kept_paths`, `dropped = burst_res.dropped`.
   - For each `(idx, src_path)` in `enumerate(active_paths)`:
     - Open -> capture EXIF orientation & datetime -> `exif_transpose` -> `_to_clean_rgb` -> capture `(orig_w, orig_h)`.
     - Apply `dewarped_rgb, dewarp_res = dewarp_pil_image(rgb, mode=dewarp_mode)` (closing original `rgb` cleanly in `finally`).
     - Compute `(width, height) = dewarped_rgb.size`, `(sharpness, dhash_hex) = _compute_image_metrics(dewarped_rgb)`, save atomically to `kf_{idx:05d}.png`.
     - Build `KeyframeRecord` with post-dewarp `width`, `height`, `sharpness`, `dhash_hex`, contiguous `seq_index = idx`, `timestamp_sec = float(idx)`.
   - Construct updated `final_meta = meta.model_copy(update={"width": keyframes[0].width, "height": keyframes[0].height, "duration_sec": float(max(0, len(keyframes) - 1))})` and `roi = ROIBox(x=0, y=0, width=keyframes[0].width, height=keyframes[0].height, confidence=1.0)`.
   - Atomically write `work_dir / "image_sources.json"` retaining all Phase 8.1 fields (`schema_version`, `codec`, `source_path`, `total_images`, `images`) plus Phase 8.3 telemetry (`total_input_images`, `dedup_burst`, `dewarp_mode`, `dewarped_count`, `dropped_duplicates`, and per-image `original_width`, `original_height`, `dewarped`, `dewarp_corners`).

---

## 5. Pillar 3: Functional-Spec Photo VLM Prompt Refinements (`src/video_scribe/recognition/prompts.py`)

Update `SYSTEM_PROMPT` concisely (zero schema changes, zero token bloat):
- Opening sentence: acknowledge input keyframes may come from ONE screen recording **or an ordered sequence of document photos/screenshots**.
- Rule 2: explicitly include ignoring **camera bezels, paper borders, desk surfaces, and shadows** alongside browser chrome and repeated running headers/footers.
- Rule 6 (Tables): preserve requirement IDs, signal/bus/parameter identifiers, and units verbatim; emit table captions (e.g. `表 X-Y` / `Table X-Y`) as a **preceding paragraph block** rather than inside table `text`; when a table continues across pages with a repeated header row, set `"continued_from_prev": true` and do not duplicate the header row into `"rows"`.
- Rule 9 (Figures): for state machines or cyclic mode-transition diagrams, prefer Mermaid `stateDiagram-v2` (with `direction LR` when horizontal); for architecture/dataflow/pipelines, use `flowchart LR` or `flowchart TD`; preserve exact state, signal, and condition labels verbatim.

---

## 6. Config, Pipeline & CLI Contract

### 6.1 `IngestConfig` (`src/video_scribe/config.py`)
Add 4 fields with backward-compatible defaults:
- `photo_dewarp: Literal["auto", "on", "off"] = "auto"` (validated with `_normalize_photo_enhance` for YAML 1.1 bools)
- `photo_dedup_burst: bool = False`
- `photo_burst_dhash_threshold: int = Field(default=10, ge=0, le=24)`
- `photo_burst_ssim_threshold: float = Field(default=0.80, ge=0.50, le=0.99)`

### 6.2 `VideoScribePipeline` (`src/video_scribe/pipeline.py`)
- `extract_images(..., dedup_burst: bool | None = None, dewarp: str | None = None)`
- `scan_images(..., dedup_burst: bool | None = None, dewarp: str | None = None)`
- Resolve effective values from explicit argument or `self.config.ingest.*` (`photo_dedup_burst`, `photo_dewarp`, `photo_burst_dhash_threshold`, `photo_burst_ssim_threshold`). Validate `effective_dewarp in DEWARP_MODES` BEFORE touching `JobStore` (zero stray directories on invalid input!).
- Pass `dedup_burst`, `dewarp_mode`, `burst_dhash_threshold`, and `burst_ssim_threshold` to BOTH `probe_image_sequence(...)` and `ingest_image_sequence(...)`.
- **Idempotent re-run & resume invariants (`_prepare_image_sequence_job`) — strict ordering**:
  1. When `manifest` already exists (with matching `codec` and `sha256_head`), load `existing = store.load_keyframes()` and evaluate `needs_ingest` **BEFORE** mutating `manifest.video_meta`:
     - `count_ok = (len(existing) == len(ordered_paths))` when `not effective_dedup_burst`, else `(manifest.total_keyframes > 0 and len(existing) == manifest.total_keyframes and len(existing) <= len(ordered_paths))`.
     - `needs_ingest = (manifest.current_stage in _PRE_EXTRACT_STAGES) or (not count_ok) or (not self._image_keyframes_intact(existing, store.work_dir))`.
  2. When `not needs_ingest`: preserve existing `manifest.video_meta` intact (do NOT overwrite post-dedup `duration_sec` or post-dewarp `width/height` with pre-ingest `meta`!), only updating `requested_mode`, `status=JobStatus.RUNNING`, `error_message=None`, `updated_at`, saving manifest, and returning `(store, manifest, existing)`.
  3. When `needs_ingest`: update `manifest` with pre-ingest `meta`, wipe segment-0 keyframes/files, run `ingest_image_sequence(...)`, and ONLY AFTER it succeeds atomically update `manifest` with `video_meta=ingest_result.video_meta`, `current_stage=StageName.EXTRACT_FRAMES`, `detected_mode=ingest_result.detected_mode`, `total_keyframes=len(ingest_result.keyframes)`, `roi=ingest_result.roi`, `last_completed_segment=0`.

### 6.3 CLI (`src/video_scribe/cli.py`)
Add to BOTH `extract-images` and `scan-images`:
- `--dedup-burst / --no-dedup-burst` (`bool | None`, default `None` -> uses config `ingest.photo_dedup_burst`)
- `--dewarp` (`str | None`, default `None` -> uses config `ingest.photo_dewarp`; validated via `_parse_dewarp`, invalid value exits with code `2`).
- Forward `dedup_burst` and `dewarp` to `pipeline.extract_images` / `pipeline.scan_images` using `_accepts_keyword` (matching `photo_enhance` in `cli.py`) so monkeypatched CLI unit-test stubs remain 100% compatible.

---

## 7. File Ownership Whitelist (Phase 8.3)

Implementation may touch ONLY:
- `docs/architecture/09-photo-quality-contract.md`
- `docs/roadmap.md`
- `src/video_scribe/ingest/dewarp.py` (new)
- `src/video_scribe/ingest/images.py`
- `src/video_scribe/ingest/__init__.py`
- `src/video_scribe/config.py`
- `src/video_scribe/recognition/prompts.py`
- `src/video_scribe/pipeline.py`
- `src/video_scribe/cli.py`
- `tests/unit/test_photo_quality.py` (new)
- `tests/adversarial/test_phase83_adversarial.py` (new)

---

## 8. Acceptance Criteria (Definition of Done)

1. **Perspective Dewarp**:
   - Rectifies synthetic tilted paper/screen photos (10–25° trapezoidal perspective on dark desk, including well-lit paper without LCD moire and >30° rotated trapezoids) to clean rectangular sheets (`applied=True`, collision-free `[TL, TR, BR, BL]` corners).
   - Returns `applied=False` (byte-identical copy) on clean digital screenshots under `dewarp="auto"`, on full-frame document photos containing prominent bordered tables, gray-shaded callout boxes, dark code blocks, or strong lens/screen vignetting with readable margin text (including real `runs/input/lsc模块/IMG_20261128_213130.jpg` when present, plus full 45-photo `lsc模块` zero-text-crop verification), and on already-flat photos; still rectifies tilted light sheets with a 5–6px drop-shadow on medium-tone desks and 40%–50%-area sheets on cluttered far-corner desks (`applied=True`).
   - Preserves `RGB`, `RGBA`, `L`, `P` (with/without transparency), `LA`, and `1` PIL modes cleanly without crashes on tiny/degenerate inputs.
2. **Burst-Duplicate Selection**:
   - Clusters consecutive identical, hand-shake shifted (sign-corrected zero-mean `phaseCorrelate`), blurry-first + sharp-second (blur-equalized SSIM fallback), and sharp-first + blurry-second retakes; selects the sharpest frame (`max sharpness`, deterministic earlier tie-break), recording full `dropped_duplicates` provenance in `image_sources.json`.
   - Zero false drops on distinct pages (including synthetic distinct pages and quantitative verification on real sequential photos in `runs/input/lsc模块` when present).
   - No drift chaining across long sequences; constant/solid-black frames never produce NaN/inf.
   - Idempotent re-run and `resume()` preserve post-dedup `duration_sec` and post-dewarp `width/height` without re-ingesting.
3. **CLI & Config**:
   - `extract-images` and `scan-images` wire `--dedup-burst/--no-dedup-burst` and `--dewarp auto|on|off` (exit code `2` on invalid `--dewarp`), plus YAML `photo_burst_dhash_threshold` / `photo_burst_ssim_threshold` end-to-end into `probe_image_sequence` and `ingest_image_sequence`.
   - Phase 8.1 default fingerprints and all existing Phase 8.1 tests pass 100% with zero regressions.
4. **Quality Gates**:
   - `ruff check src tests` passes with 0 errors.
   - Full `pytest tests/unit tests/adversarial tests/integration` passes 100%.
   - Hydrogen independent cold-context code review returns `APPROVE (0 P0, 0 P1)`.
