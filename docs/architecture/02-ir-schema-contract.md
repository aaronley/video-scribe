# 02 · Document Block IR Schema 与跨模块接口契约

> 文档状态：Contract Baseline (v1.1 — Post Hydrogen Red-Team Review)
> 单一事实源：`src/video_scribe/schemas/`
> 变更红线：修改本文件或 `src/video_scribe/schemas/` 必须经 Neon 发起并由 Hydrogen 独立红队审查锁定。

---

## 1. 数据模型单一事实源与核心约定

所有跨模块数据结构定义在 `src/video_scribe/schemas/`（Pydantic v2）：
- `video.py`：`MotionMode`, `FrameTriggerKind`, `ROIBox`, `DetectorCheckpoint`, `VideoMeta`, `MotionObservation`, `KeyframeRecord`
- `document_ir.py`：`BlockType`, `FigureType`, `DiagramMode`, `NormBBox`, `ProvenanceRef`, `DocumentBlock`, `BatchAnchorContext`, `BatchRecognitionResult`, `MergedDocument`
- `pipeline.py`：`StageName`, `JobStatus`, `StitchDecisionKind`, `StitchDecision`, `JobManifest`, `InspectReport`, `BenchmarkMetrics`
- `export.py`：`ExportFormat`, `ExportOptions`, `ExportArtifact`, `ExportResult`

### 1.1 关键不变量与字段规范
1. **ROI 坐标系约定**：
   - `JobManifest.roi` 与 `InspectReport.roi` 始终存储**全分辨率原始视频坐标** `(video_meta.width, video_meta.height)`。
   - `StreamKeyframeDetector` 显式接收 **`roi_scan: ROIBox`**（低分辨率扫描帧 `frame_gray` 坐标系，由调用方经 `roi_full.scale(scan_w / full_w, scan_h / full_h, scan_w, scan_h)` 换算），并在首帧校验不越界。
   - `SelectedKeyframeCandidate` 与 `KeyframeRecord` 中的 `scroll_dy_from_prev`、`virtual_y` 单位均为 **scan-resolution pixels**（`dy > 0` 表示页面向下滚动露出新底部内容，`dy < 0` 表示向上回滚）。
2. **`DocumentBlock.text` 原始定界符规范**：
   - `CODE`：`text` 存纯代码源码（**不含**三反引号围栏 `` ``` ``）；语言存于 `code_language`。
   - `EQUATION`：`text` 存纯 LaTeX 表达式（**不含**外层 `$` 或 `$$` 定界符）。
   - `LIST`：`text` 存标准 Markdown 列表文本（`- ` / `1. `）。
   - `TABLE`：`table_headers` 与 `table_rows` 为主事实源，`text` 可选存 GFM 表格文本（导出器优先按结构化字段或回退 `text` 渲染）。
   - `block_id` 归属：识别阶段可留空或赋批内临时 ID，由 `DocumentStitcher` 最终统一赋予规范顺序 ID（`blk_00001`...）。
3. **VLM 原始坐标边界安全**：
   - 解析 VLM 返回的 `figure_bbox` 时必须调用 `NormBBox.from_raw(x1, y1, x2, y2)` 裁剪至 `[0.0, 1.0]`，退化框返回 `None` 而不抛出验证异常。
4. **图表资产与 `diagram_mode` 归属**：
   - `DocumentStitcher.stitch(..., assets_dir=...)` 只要提供了 `assets_dir`，**无论 `diagram_mode` 为何值，均对所有合法 `figure_bbox` 裁剪保存高清 PNG**（`figure_frame_id` 缺失时回退至 `block.provenance.frame_ids[0]`），并将 **POSIX 相对路径** `"assets/fig_001.png"` 写入 `block.figure_asset_path`。
   - `stitch` 同时对 `mermaid_code` 做基础语法校验（无效时清空并记 warning）。
   - `export` 阶段负责将 `source_assets_dir` 拷贝到 `output_dir/assets/`，并按 `ExportOptions.diagram_mode`（`hybrid` / `crop` / `mermaid`）决定最终渲染形式，从而保证 `video-scribe export --diagram-mode ...` 在离线复导时始终可用。
5. **并发识别与 `BatchAnchorContext` 语义**：
   - 当 `recognition.use_sequential_anchor = True` 或 `concurrency == 1` 时，按顺序执行批次并将上一批 `BatchAnchorContext` 传入下一批；
   - 当 `use_sequential_anchor = False` 且 `concurrency > 1` 时，批次异步并发执行（`anchor = None`），由 Stage 4 三级拼接器与全局标题归一化保障连贯性。

---

## 2. 跨轨道冻结接口签名（Track A ↔ Track B 契约）

### 2.1 `video_scribe.ingest.roi`（Track A 提供，Track B 调用）
```python
def detect_content_roi(
    frames_gray: Sequence[np.ndarray],
    frame_width: int,
    frame_height: int,
    *,
    auto_roi: bool = True,
) -> ROIBox:
    """Detect active document content ROI and sticky header/footer/scrollbar margins
    from low-res grayscale sample frames, scaled back to full-res (frame_width, frame_height)."""

def compute_denoised_diff_ratio(
    prev_gray: np.ndarray,
    curr_gray: np.ndarray,
    *,
    pixel_diff_threshold: int = 18,
    cursor_blob_max_area_ratio: float = 0.0015,
) -> float:
    """Return fraction [0.0, 1.0] of changed pixels after morphological opening and
    small isolated cursor/caret blob suppression."""
```

### 2.2 `video_scribe.ingest.motion`（Track A 提供，Track B 调用）
```python
@dataclass(slots=True)
class SelectedKeyframeCandidate:
    frame_index: int
    timestamp_sec: float
    trigger_kind: FrameTriggerKind
    sharpness: float
    scroll_dy_from_prev: float   # scan-res pixels (dy > 0 = scrolled down)
    virtual_y: float             # scan-res cumulative coordinate
    overlap_ratio_est: float
    dhash_hex: str

def compute_dhash(gray_img: np.ndarray, hash_size: int = 8) -> int: ...
def dhash_to_hex(hash_val: int) -> str: ...
def hamming_distance(a: int, b: int) -> int: ...
def compute_sharpness(gray_img: np.ndarray) -> float: ...
def compute_ssim(img_a: np.ndarray, img_b: np.ndarray) -> float: ...
def estimate_vertical_scroll(
    prev_gray: np.ndarray,
    curr_gray: np.ndarray,
) -> tuple[float, float, float]:
    """Return (dx, dy, confidence) in scan-res pixels where dy > 0 means viewport
    scrolled downward (exposing new content at bottom)."""

class StreamKeyframeDetector:
    def __init__(
        self,
        *,
        roi_scan: ROIBox,
        mode: MotionMode = MotionMode.AUTO,
        config: IngestConfig | None = None,
        checkpoint: DetectorCheckpoint | None = None,
        min_emit_timestamp_sec: float = 0.0,
    ) -> None: ...

    def process_frame(
        self,
        frame_index: int,
        timestamp_sec: float,
        frame_gray: np.ndarray,
    ) -> list[SelectedKeyframeCandidate]:
        """Consume one low-res grayscale frame in O(1) memory; frames with
        timestamp_sec < min_emit_timestamp_sec warm up anchor state without emitting
        duplicate keyframes across segment boundaries."""

    def flush(self) -> list[SelectedKeyframeCandidate]:
        """Finalize stream at true video EOF ONLY (never at intermediate segments)
        and emit trailing unseen page/scroll frame if needed."""

    def export_checkpoint(self, *, segment_index: int = 0) -> DetectorCheckpoint:
        """Snapshot JSON-serializable state for SQLite segment checkpointing."""

    @property
    def detected_mode(self) -> MotionMode:
        """Dominant recording mode observed so far (PAGE_FLIP / SCROLL / AUTO)."""
```

### 2.3 `video_scribe.stitching.pipeline`（Track A 提供，Track B 调用）
```python
# Synchronous boundary arbiter (must be called outside any active asyncio event loop,
# or backed by a synchronous httpx.Client — never asyncio.run inside a running loop).
BoundaryArbiterFn = Callable[
    [list[DocumentBlock], list[DocumentBlock]],
    tuple[list[DocumentBlock], str],
]

class DocumentStitcher:
    def __init__(
        self,
        config: StitchingConfig | None = None,
        *,
        arbiter_fn: BoundaryArbiterFn | None = None,
    ) -> None: ...

    def stitch(
        self,
        batches: Sequence[BatchRecognitionResult],
        *,
        job_id: str,
        source_video: str,
        detected_mode: MotionMode = MotionMode.AUTO,
        keyframes_by_id: Mapping[str, KeyframeRecord] | None = None,
        assets_dir: Path | None = None,
        diagram_mode: DiagramMode = DiagramMode.HYBRID,
    ) -> tuple[MergedDocument, list[StitchDecision]]:
        """Run Level 1 Healing -> Level 2 Deterministic Suffix-Prefix Dedup ->
        Level 3 Optional Sync Arbiter -> Global Heading Normalization & Always-Crop Figures."""
```

### 2.4 `video_scribe.recognition.base`（Track B 提供）
```python
class RecognizerBackend(Protocol):
    async def recognize_batch(
        self,
        batch_id: str,
        batch_index: int,
        keyframes: Sequence[KeyframeRecord],
        anchor: BatchAnchorContext | None = None,
    ) -> BatchRecognitionResult: ...
```

### 2.5 `video_scribe.export`（Track B 提供）
```python
def export_markdown(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    source_assets_dir: Path | None = None,
) -> ExportArtifact: ...

def export_docx(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    markdown_path: Path | None = None,
    source_assets_dir: Path | None = None,
) -> ExportArtifact: ...

def export_json_ir(
    doc: MergedDocument,
    output_dir: Path,
) -> ExportArtifact: ...

def export_document(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    source_assets_dir: Path | None = None,
) -> ExportResult: ...
```
