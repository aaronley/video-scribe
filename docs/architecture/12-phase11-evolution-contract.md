# 12 · Phase 11 演进架构契约（轻量 Web UI / HEIC 与 4K 批量抓帧 / 离线 Sidecar）

> 文档状态：Locked v1.1（Hydrogen Round-2 独立冷上下文审查 `APPROVE (0 P0, 0 P1)`）
> 维护责任人：Neon（主控架构师）
> 依赖基线：[01-pipeline-and-algorithms.md](01-pipeline-and-algorithms.md)、[02-ir-schema-contract.md](02-ir-schema-contract.md)、[06-local-vlm-contract.md](06-local-vlm-contract.md)、[08-live-review-sync-contract.md](08-live-review-sync-contract.md)

---

## 1. 总体红线与非目标

1. **零新增强制 Python 依赖**：核心安装包不得引入 FastAPI、Flask、Gradio、Streamlit、PyTorch、PaddlePaddle 或 CUDA 依赖；Web UI 复用 Python 标准库 `ThreadingHTTPServer`，Sidecar 复用现有 `httpx` 与已声明的 `lxml.html`，HEIC 通过可选 extra `video-scribe[heic]`（`pillow-heif>=0.18`）按需懒加载。
2. **O(1) 内存与断点续传不变量**：
   - Web UI 文件上传必须按 `64 KiB` 分块流式直写临时文件并原子替换，禁止将整段视频读入内存。
   - 4K 批量 FFmpeg 抓帧必须由 FFmpeg 流式直写磁盘并按块/跨度/相邻步长上限切片，失败时逐帧安全回退。
   - Sidecar 识别严格走现有 `BatchRecognizer` + SQLite 原子断点缓存。
3. **向后兼容**：现有 CLI 命令、YAML 配置、`DocumentBlock` / `BatchRecognitionResult` IR、以及 `openai_compatible` / `ollama` / `lmstudio` / `vllm` / `llama_cpp` 行为零破坏性变更。
4. **Windows / Linux / UTF-8 跨平台安全**：所有子进程 `shell=False`、显式 `utf-8` 编码、排空 `stderr`、`pathlib.Path` 路径拼接、严格回环绑定与路径穿越防护。

---

## 2. Phase 11.1 · 零命令行轻量 Web Studio（`video-scribe ui`）

### 2.1 模块与打包布局
- 新增包：`src/video_scribe/web/`
  - `src/video_scribe/web/__init__.py`
  - `src/video_scribe/web/server.py`（`WebStudioServer`、`StudioJobManager`）
  - `src/video_scribe/web/templates/studio.html`（单页中英双语 UI，零外网 CDN）
- CLI 入口：`video-scribe ui [--work-root work] [--output-root output] [--config -c] [--port 0] [--no-open] [--lang zh|en]`
- 打包清单：`pyproject.toml` 的 `[tool.hatch.build.targets.wheel].artifacts` 及 `.github/workflows/ci.yml` / `release.yml` 必须包含 `src/video_scribe/web/templates/studio.html`。

### 2.2 安全边界（继承 Phase 8.2 并补强隔离）
1. **严格回环绑定**：仅监听 `127.0.0.1`（禁止暴露 `0.0.0.0`）。
2. **DNS Rebinding 防护**：校验 `Host` 头仅允许 `127.0.0.1:<port>`、`localhost:<port>`、`[::1]:<port>`。
3. **仅请求头令牌鉴权与同源防护（禁止 `?token=` 查询参数泄露）**：
   - 启动时生成 256-bit 随机内存令牌，仅在 `GET /` 响应 HTML 中以 `<script id="vs-studio-config" type="application/json">` 注入。
   - **所有 `/api/*` 接口（含产物下载）必须仅通过 `X-VS-Token` 请求头校验**（`hmac.compare_digest`），**严禁接受 `?token=` 查询参数**（防止主会话令牌泄露到浏览器历史、日志或 `Referer`）。前端 `studio.html` 通过 `fetch(url, { headers: { "X-VS-Token": token } })` 拉取 `Blob` 并以 `URL.createObjectURL` 触发下载。
   - 不输出任何 `Access-Control-Allow-Origin` 头。
4. **路径隔离、`<job_id>` 校验与 `output_root == work_root` 安全**：
   - 所有 `<job_id>` 路径参数必须通过 `_plain_job_dir_name` 校验并验证解析后路径 `is_relative_to(work_root)` / `is_relative_to(output_root)`。
   - **任务输出目录确定性解析**：Web Studio 提交的新任务固定输出至 `job_output_dir = output_root / job_id`；查看已有历史任务时，若 `output_root / job_id` 存在且含导出产物或 `inspection_report.html` 则优先使用之，否则回退读取 `<work_root>/<job_id>/output`（兼容既有 CLI 历史目录）。
   - **`/reports/<job_id>/<relpath>` 严格白名单**：即使 `output_root == work_root`，该只读静态路由仅允许访问 `inspection_report.html` 与 `ALLOWED_STATIC_DIRS`（`report_thumbs`、`assets`、`report_vendor`，复用 `ReviewSyncServer._resolve_static_asset` 语义，严禁暴露 `state.db`、`manifest.json`、`review.json`、`merged_document.json`、`stitch_decisions.json`）。
   - **`/api/jobs/<job_id>/artifacts/<name>` 严格扩展名白名单**：仅允许扁平文件名（无目录分隔符）且匹配导出产物白名单（`*.md`、`*.docx`、`*.ir.json`、`provenance.json`），明确拒绝工作状态文件（`state.db`、`manifest.json`、`review.json`、`merged_document.json`、`stitch_decisions.json`）。
   - **历史任务只读扫描**：`/api/config` 与 `/api/jobs` 扫描 `<work_root>` 时跳过 `_uploads` 与所有 `.` 开头的隐藏目录，仅直接只读读取 `manifest.json`（**绝不实例化 `JobStore`**，避免误建子目录或触发 SQLite WAL 写锁）。
5. **O(1) 流式上传安全与重名消歧**：
   - `POST /api/uploads` 显式拒绝 `Transfer-Encoding`（返回 `400`/`501`），校验唯一 ASCII 纯数字 `Content-Length` 且 `0 < content_length <= 2 GiB`（否则返回 `411`/`413`）。
   - `X-VS-Upload-Id` 必须严格匹配 `^[A-Za-z0-9_-]{1,64}$`（为空时由服务端生成安全随机 ID），且 `(uploads_root / upload_id).resolve().is_relative_to(uploads_root.resolve())`。
   - `X-VS-Filename` 必须由前端按 UTF-8 百分号编码（`encodeURIComponent`，避免浏览器 `fetch` 拒绝非 ISO-8859-1 中文字符抛出 `TypeError`），服务端先 `urllib.parse.unquote()` 解码，再剥离路径分隔符/控制字符/Windows 保留设备名并校验后缀白名单（支持视频后缀与照片后缀含 `.heic`/`.heif`）。
   - 同一 `upload_id` 下如遇清洗后重名文件，自动追加确定性递增序号后缀消歧（如 `01_2.jpg`），绝不静默覆盖；单 `upload_id` 上限 `2000` 个文件，服务全生命周期累计上传上限 `10000` 个文件。
   - 使用 `64 KiB` 固定缓冲循环从 `rfile` 读入同目录 `.part` 临时文件，读完核验实际写入字节数严格等于 `Content-Length` 后原子 `os.replace`（带 Windows `PermissionError` 重试）；中途断连/截断/异常时 `finally` 必须删除 `.part` 临时文件。
   - 不得在 API 响应或日志中回显 `api_key`（使用已有脱敏工具）。

### 2.3 HTTP API 契约
| 路由 | 方法 | 鉴权 | 说明 |
| :--- | :--- | :--- | :--- |
| `/` | `GET` | Host 校验 | 返回注入 `#vs-studio-config` 的 `studio.html` |
| `/api/config` | `GET` | `X-VS-Token` | 返回脱敏默认配置、可用 provider 列表（含 `sidecar`）与近期历史任务只读摘要 |
| `/api/check-vlm` | `POST` | `X-VS-Token` | 按请求参数调用 `check_vlm_endpoint` 返回连通性 JSON |
| `/api/uploads` | `POST` | `X-VS-Token` | O(1) 流式接收单文件（头 `X-VS-Upload-Id`、`X-VS-Filename` 百分号编码、`Content-Length`），返回 `{upload_id, filename, size_bytes, kind}` |
| `/api/jobs` | `GET` | `X-VS-Token` | 列出当前会话与 `<work_root>` 只读历史任务状态 |
| `/api/jobs` | `POST` | `X-VS-Token` | 提交提取任务（二选一：`upload_id` 或 `source_path` 本地视频/照片目录）；后台工作线程按真实接口调用 `VideoScribePipeline.extract(..., output_dir=job_output_dir)` 或 `VideoScribePipeline.extract_images(..., output_dir=job_output_dir)`，并在 `generate_report=True`（默认）时追加调用 `VideoScribePipeline.generate_report(job_id, work_dir=work_dir, output_dir=job_output_dir, locale=lang)` |
| `/api/jobs/<job_id>` | `GET` | `X-VS-Token` | 返回 `{job_id, status, stage, logs[], error, artifacts[], report_url, markdown_preview}`（`markdown_preview` 上限 200 KiB） |
| `/api/jobs/<job_id>/artifacts/<name>` | `GET` | `X-VS-Token`（严禁 `?token=`） | 下载白名单导出产物（`.md` / `.docx` / `.ir.json` / `provenance.json`） |
| `/reports/<job_id>/<relpath>` | `GET` | Host 校验 | 只读访问白名单 `inspection_report.html` 与 `report_thumbs/` / `assets/` / `report_vendor/` |
| `/api/shutdown` | `POST` | `X-VS-Token` | 触发服务优雅停服 |

### 2.4 并发状态机与停服排空
- `StudioJobManager` 维护单后台工作线程串行消费队列（防多任务并发争抢 GPU/磁盘/VLM 限流），每个任务保存有界环形进度日志（`max_logs=300`），前端每 1.5s 轮询 `GET /api/jobs/<job_id>`。
- 调用 `POST /api/shutdown` 或 `StudioJobManager.stop(timeout=5.0)` 后：
  1. 置停服标记，后续 `POST /api/jobs` 立即返回 `503 Service Unavailable`。
  2. 将队列中尚未开始的 `queued` 任务标记为 `cancelled` 并清空队列。
  3. 唤醒工作线程并在有界超时内 `join`，随后优雅关闭 HTTP 服务器。
- `studio.html` 所有后端返回文本均经 `textContent` / `createTextNode` 写入，严禁 `innerHTML` 拼接未转义文本。

---

## 3. Phase 11.2 · iPhone `.heic`/`.heif` 懒加载完善 & 4K 批量 FFmpeg 抓帧加速

### 3.1 iPhone `.heic`/`.heif` 懒加载完善
1. `pyproject.toml` 新增可选依赖组，并同步执行 `uv lock` 保持 `uv.lock` 与 `uv sync --frozen --extra dev` 兼容：
   ```toml
   [project.optional-dependencies]
   heic = ["pillow-heif>=0.18"]
   ```
2. `src/video_scribe/ingest/images.py`：
   - `_register_heif_if_needed(paths)` 每次遇到 `.heic`/`.heif` 仍执行 O(1) 的 `import pillow_heif`（确保既有测试 `monkeypatch.setitem(sys.modules, "pillow_heif", None)` 继续精准生效），并在 `threading.Lock` 保护下缓存已注册模块身份 `_REGISTERED_HEIF_MODULE`（仅当 `_REGISTERED_HEIF_MODULE is not pillow_heif` 时调用 `pillow_heif.register_heif_opener()` 并更新缓存）。
   - 缺失 `pillow-heif` 时抛出明确可操作的 `RuntimeError`，同时给出 `pip install "video-scribe[heic]"` 与 `pip install pillow-heif` 安装指引。
   - 保持 `HEIF_EXTENSIONS = frozenset({".heic", ".heif"})` 与 `ALL_IMAGE_EXTENSIONS` 被 `ingest_image_sequence` 与 `batch.py` 统一识别。

### 3.2 4K 超长录屏 FFmpeg `select` 批量抓帧加速
1. `IngestConfig`（`src/video_scribe/config.py`）新增 2 个向后兼容配置项：
   - `batch_capture_min_frames: int = Field(default=6, ge=2, le=500)`：单段候选关键帧数达到该阈值时启用批量抓帧；低于阈值走单帧 `capture_full_res_frame`。
   - `batch_capture_chunk_size: int = Field(default=24, ge=2, le=64)`：单次 FFmpeg 进程最多抓取帧数。
2. `src/video_scribe/ingest/stream.py` 新增 `capture_full_res_frames_batch(...)`：
   - 函数签名：
     ```python
     def capture_full_res_frames_batch(
         video_path: Path,
         items: Sequence[tuple[float, Path]],
         *,
         roi_crop: ROIBox | None = None,
         image_format: str = "png",
         chunk_size: int = 24,
         max_chunk_span_sec: float = 120.0,
         max_avg_gap_sec: float = 15.0,
         max_step_gap_sec: float = 30.0,
     ) -> list[tuple[int, int]]:
     ```
   - **三重安全分块策略**：
     - 保留原始输入顺序索引；仅将时间戳严格递增（`t_i - t_{i-1} > 1e-4`）、相邻步长 `t_i - t_{i-1} <= max_step_gap_sec`、整块跨度 `t_{end} - t_{start} <= max_chunk_span_sec` 且平均间距 `<= max_avg_gap_sec` 的连续子序列按 `<= chunk_size` 合并为批量 FFmpeg 调用；孤立单帧、重复时间戳或大跨度跳跃点自动拆分，单帧 chunk 直接走 `capture_full_res_frame`。
   - **VFR 精确单次命中 `select` 滤镜与全异常回退**：
     - 设 chunk 起始快寻址点 `seek_start = max(0.0, t_0 - 0.5)`，裁剪时长 `clip_dur = (t_{k-1} - seek_start) + 1.0`，各目标相对时间戳 `r_i = max(0.0, t_i - seek_start)`。
     - 对第 0 个目标使用 `(isnan(prev_t)*gte(t, r_0)+lt(prev_t, r_0)*gte(t, r_0))`，对第 `i >= 1` 个目标使用 `(lt(prev_t, r_i)*gte(t, r_i))`，以 `+` 连接构成 `select='...'`（可选串联 `,crop=w:h:x:y`），配合 `-fps_mode vfr` 直接流式写出至同目录临时子目录 `%05d.<ext>`，全程 **O(1) 内存**。
     - **完整校验与无损逐帧回退**：
       - 捕获 `subprocess.TimeoutExpired`、`OSError` 及 Pillow 解码异常；
       - 仅当 FFmpeg 返回码为 0、写出文件数严格等于 `len(chunk)` 且每个文件经 `with Image.open(p) as im: im.load()` 验证有效像素完整时，才通过带 Windows `PermissionError` 重试的 `os.replace` 原子移入各自目标路径并返回 `(width, height)`；
       - 凡遇返回码非 0（含旧版 FFmpeg 不支持 `-fps_mode vfr`）、超时、帧数不齐（如接近视频末尾 EOF）或任何解码失败，立即清理临时子目录并对该 chunk 逐帧回退至 `capture_full_res_frame`（享有 `_TIMESTAMP_BACKOFFS_SEC` 末尾回退保障），确保 **零漏帧、零错帧**。
3. `src/video_scribe/ingest/extractor.py`：
   - 在 `extract_keyframes` 的 Pass-2 抓帧阶段，当 `len(candidates) >= config.batch_capture_min_frames` 时调用 `capture_full_res_frames_batch`，保持生成的 `KeyframeRecord` 序列、文件名、尺寸与顺序 100% 一致。

---

## 4. Phase 11.3 · 纯离线 OCR / 版面 Sidecar 适配器（`--provider sidecar`）

### 4.1 配置、凭据隔离与 Provider 扩展
- `src/video_scribe/config.py`：
  - `ProviderName` 新增 `"sidecar"`，`PROVIDER_NAMES` 与 `PROVIDER_PRESETS["sidecar"]`：
    ```python
    "sidecar": {
        "base_url": "http://127.0.0.1:8100",
        "model": "sidecar-ocr",
        "batch_size_scroll": 1,
        "batch_size_page": 2,
        "concurrency": 1,
        "use_sequential_anchor": True,
        "request_timeout_sec": 300.0,
        "image_detail": "omit",
    }
    ```
  - 仅当 `base_url` 为回环地址（`127.0.0.1` / `localhost` / `::1`）时允许免 `api_key`，非回环地址强制要求显式配置 `recognition.api_key` 或 `VIDEO_SCRIBE_VLM_API_KEY`；**`pipeline._effective_recognition_config()` 当 `config.provider == "sidecar"` 时明确跳过环境变量 `OPENAI_API_KEY` 兜底**，防止把 OpenAI 密钥误发给第三方远程 Sidecar。
- 新增配置模板：`config/local_sidecar.yaml`。

### 4.2 Sidecar HTTP 协议与确定性归一化适配器（`src/video_scribe/recognition/sidecar.py`）
1. **URL 规范化与请求协议**：
   - 将 `base_url` 归一化为去掉尾斜杠与可选尾 `/v1` 的 `root_url`（避免用户填 `http://127.0.0.1:8100/v1` 时拼出 `/v1/v1/recognize-batch` 或 `/v1/v1/models`）。
   - 请求目标：`POST <root_url>/v1/recognize-batch`。
   - 发送前遵守与 `OpenAIVLMRecognizer` 一致的 `max_image_long_edge` 缩放与 `photo_enhance` 内存增强策略（不改磁盘原帧）。
   - **编码尺寸一致性（解决 4K 缩放错位）**：请求 JSON 中每帧的 `width` / `height` 必须填写 **`image_base64` 实际编码后的像素宽高**（缩放后尺寸），同时可附带 `source_width` / `source_height` 供参考。
2. **多引擎响应归一化（支持 3 种标准格式，确定性转 `BatchRecognitionResult`）**：
   - **格式 A（原生 IR）**：顶层含 `"blocks": [...]` → 默认 `bbox_unit="norm"`，按既有 IR 规则校验构造 `DocumentBlock` 与 `ProvenanceRef`。
   - **格式 B（MinerU 风格）**：顶层含 `"pages": [{"frame_id"?, "page_size"?, "bbox_unit"?, "content_list": [...]}]` 或顶层直接 `"content_list": [...]`：
     - 字段映射：`type` 支持 `title`/`header`→`heading`（读取 `text_level` 钳位 `1..6`）、`text`/`paragraph`→`paragraph`、`table`→`table`（优先解析 `table_body` 或 `html`/`text` 中的 HTML `<table>`）、`equation`/`interline_equation`→`equation`、`code`→`code`、`image`/`figure`→`figure`（读取 `img_caption: list[str] | str` 与 `image_footnote` 拼接为图注）。
   - **格式 C（PaddleOCR-VL / 通用版面风格）**：顶层含 `"pages": [{"frame_id"?, "page_size"?, "bbox_unit"?, "elements": [...]}]`：
     - 类别映射：`doc_title`→`heading(level=1)`、`paragraph_title`/`title`/`section_title`→`heading(level=2)`、`text`/`paragraph`/`list`→`paragraph`、`table`→`table`、`display_formula`/`formula`/`equation`→`equation`、`code`→`code`、`figure`/`image`/`chart`/`diagram`→`figure`、`figure_title`/`table_title`→`paragraph`。
   - **消除歧义的 `bbox` 归一化规则**：
     - 响应块/页/顶层可显式声明 `"bbox_unit": "norm" | "norm1000" | "pixel"` 与 `"page_size": [w, h]`；
     - 若显式声明则严格按声明换算并 clamp 至 `[0.0, 1.0]`（无效退化框 `x2 <= x1` 或 `y2 <= y1` 丢弃并记 warning）；
     - 若省略 `"bbox_unit"` 且存在任意坐标 `> 1.0` 时，按确定性分格式默认规则换算：
       - 格式 A（`blocks`）：默认 `"norm"`（直接 clamp 到 `[0, 1]`）；
       - 格式 B（MinerU `content_list`）：默认 `"norm1000"`（除以 `1000.0` 再 clamp）；
       - 格式 C（PaddleOCR-VL `elements`）：默认 `"pixel"`（除以该页 `page_size` 或请求中对应帧的编码后 `(width, height)` 再 clamp）。
   - **HTML `<table>` 矩形化解析（基于 `lxml.html`）**：
     - 正确展开 `colspan` / `rowspan` 为二维矩形网格，转义单元格内管道符 `|` 为 `\|` 并规整换行；
     - 有 `<thead>` 或首行全 `<th>` 时取为 `table_headers`，无表头表格自动以首行填充 `table_headers`（满足下游 `DocumentBlock` 与 Markdown 导出要求），同时写入规范 GFM Markdown 到 `text` 并填充 `table_headers` 与 `table_rows`。
   - **多帧批次 `ProvenanceRef` 与 `figure_frame_id` 精确绑定**：
     - `pages[idx]` 若带 `frame_id` 必须校验属于本批 `keyframes`（未知 `frame_id` 报错或拒绝，防止越界溯源）；未带 `frame_id` 时按位置绑定 `keyframes[idx]`（超出帧数则回退末帧并记 warning），为每个块精确写入对应单帧的 `ProvenanceRef` 与（图片块的）`figure_frame_id`。
3. **健康探针（`check_sidecar_endpoint`）**：
   - 签名：`check_sidecar_endpoint(config: RecognitionConfig, *, timeout_sec: float = 10.0, transport: httpx.BaseTransport | None = None) -> VLMHealthCheck`。
   - 发起网络请求前必须先调用 `recognition_is_configured(config)`（未配置远程端点零网络 I/O）。
   - 探测 `GET <root_url>/health`：HTTP 200 且若为 JSON 含 `"status"` 字段时仅认可 `"ok"` / `"healthy"` / `"ready"`（如 `"status": "degraded"` / `"error"` 判为不可达 `reachable=False`）；仅当 `/health` 返回 `404` 时回退探测 `GET <root_url>/v1/models`。
   - `check_vlm_endpoint()` 当 `config.provider == "sidecar"` 时直接路由至 `check_sidecar_endpoint()`。
4. **流水线集成（`pipeline.py` & `cli.py`）**：
   - `pipeline._build_recognizer() -> RecognizerBackend`：返回类型放宽为 `RecognizerBackend` 协议；当 `effective.provider == "sidecar"` 时返回 `SidecarRecognizer(effective)`。
   - `pipeline._build_stitcher()`：当 `effective.provider == "sidecar"` 时不构造 `SyncOpenAIBoundaryArbiter`。
   - `pipeline.revise_with_vlm()`：当未传入自定义 `reviser` 且 `effective.provider == "sidecar"` 时，立即快速失败抛出明确 `RevisionError`（说明纯离线 OCR Sidecar 不支持 `--vlm` 对话修订，提示改用 `--apply-patch` 或切换 OpenAI/Ollama 等 VLM provider）。
   - `cli.py`：所有 `--provider` 帮助文案同步列出 `sidecar`，并新增 `video-scribe ui` 子命令。

---

## 5. 验收门禁

1. **三轨单元 + 异构对抗测试**：
   - Phase 11.1：Web Studio 安全边界（Host DNS rebinding 拒绝、无/错 `X-VS-Token` 403、`?token=` 明确拒绝、非 ASCII 中文 `X-VS-Filename` 百分号解码与重名消歧、路径穿越与 `output_root == work_root` 工作状态文件隔离、O(1) 流式上传截断清理、后台任务端到端 `extract`/`extract_images` + `generate_report` + 停服 `503`、无头浏览器 DOM 验证无 JS 报错与无 XSS）。
   - Phase 11.2：HEIC 模块身份缓存与 `sys.modules["pillow_heif"] = None` 兼容回归、`uv lock --check`、以及 `capture_full_res_frames_batch`（真实合成视频批量抓帧一致性、超 `max_step_gap_sec`/`max_chunk_span_sec`/`chunk_size` 切分、FFmpeg 异常/超时/帧数不齐回退单帧零漏帧）。
   - Phase 11.3：`SidecarRecognizer` 对原生 IR / MinerU（含 `table_body` `colspan`/`rowspan` + `img_caption` + `norm1000` bbox）/ PaddleOCR-VL（含 `doc_title`/`display_formula` + `pixel` bbox 与 4K 编码尺寸对齐）归一化测试、多帧 `pages[]` 溯源与未知 `frame_id` 拦截、`OPENAI_API_KEY` 隔离、`revise_with_vlm` 快速失败、`check-vlm --provider sidecar`（含 `/v1` 尾缀归一化与非 `"ok"` 状态拦截）及完整 `VideoScribePipeline` 端到端测试。
2. **全仓门禁**：`ruff check src tests` 0 告警、全量 `pytest` 100% 通过、`uv lock --check` 与 `uv build --wheel` 确认 `studio.html` 打入 wheel、`video-scribe benchmark --json` 6/6 全绿、Hydrogen 冷上下文红队终审 `APPROVE (0 P0, 0 P1)`。
