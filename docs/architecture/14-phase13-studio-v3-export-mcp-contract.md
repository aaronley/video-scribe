# 14 · Phase 13 架构与接口契约（Web Studio v3 零教程交互 + 多格式导出 + MCP 一键接入 + C 盘保护）

> 状态：Implemented & Shipped in `v0.4.0`（commit `9a8399d`..`389272a`，CI 4/4 全绿；后续演进见 [00-current-system-map.md](00-current-system-map.md) 与 [03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)）
> 发起人：Neon（Lead Orchestrator）
> UX 顾问：Opus 5.5 High（零教程交互与视觉蓝图）

---

## 1. 阶段目标与四大子系统

| 代号 | 能力模块 | 核心交付 |
| :--- | :--- | :--- |
| **A1** | Web Studio 可视化配置 & C 盘存储保护 | 浏览器内配置云端/本地/Sidecar AI 模型、15s 连通性通俗诊断（含 32×32 视觉探针）、盘符剩余空间检测与 C 盘温和提示、用户自选 `work_root` / `output_root` 持久化、安全缓存清理 |
| **A2** | 「先扫后认」可视化选帧与 ROI 框选工作台 | 零成本 `scan` → 关键帧缩略图网格（懒加载磁盘缓存、不常驻内存）→ 点击勾选/剔除废帧、批量操作、实时省额度估算条 → 原生 `<dialog>` ROI 拖拽框选（含 3 个小白预设）→ 幂等 `confirm-extract` 继续 SQLite 断点识别 |
| **B1** | 高保真 PDF / Obsidian / Notion 导出 | 扩展 `ExportFormat` 为 `md / docx / pdf / obsidian / notion / json`；PDF 复用现有离线 Chromium/Edge 无头打印（零额外体积依赖）；Obsidian 与 Notion 均生成结构化目录 + 一键可下载 `.zip` |
| **C1** | 主流 AI 客户端一键接入 & MCP 增强 | `video-scribe mcp install`（支持 Claude Desktop / Cursor / Windsurf / OpenCode，支持 `--data-root` 自选盘符、干跑预览、原子备份合并、零 API Key 嵌入、卸载）；MCP Server 新增 `resources/list`、`resources/read` 与 `notifications/progress` |

---

## 2. Schema 契约变更（Neon 锁定项）

### 2.1 `src/video_scribe/schemas/export.py`

```python
class ExportFormat(StrEnum):
    MARKDOWN = "md"
    DOCX = "docx"
    PDF = "pdf"
    OBSIDIAN = "obsidian"
    NOTION = "notion"
    JSON_IR = "json"
```

- **向后兼容**：既有 `md` / `docx` / `json` 枚举值与默认 `ExportOptions.formats = [ExportFormat.MARKDOWN]` 不变。
- `export_document()` 执行顺序：`MARKDOWN (0) → DOCX (1) → PDF (2) → OBSIDIAN (3) → NOTION (4) → JSON_IR (5)`。
- Mermaid PNG 物化触发条件：`{ExportFormat.DOCX, ExportFormat.PDF, ExportFormat.OBSIDIAN, ExportFormat.NOTION}` 任一被请求且 `diagram_mode != DiagramMode.CROP` 时自动物化高清 PNG（跨格式共享，零重复渲染）。
- **单格式错误隔离**：`export_document()` 新增可选参数 `isolate_format_errors: bool = False`（默认 `False` 保持既有 CLI/单测行为；Web Studio 传入 `True`）。当 `isolate_format_errors=True` 且某单个格式导出抛错时，捕获异常并在 `ExportResult.artifacts` 中记录 `ExportArtifact(format=fmt, path="", size_bytes=0, engine="failed", warnings=[scrubbed_reason])`，**继续完成其余格式导出**（仅当所有请求格式均失败时仍向上抛出或由调用方汇总）。

### 2.2 `src/video_scribe/schemas/pipeline.py`

```python
class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_PICK = "awaiting_pick"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"
```

- 统一全仓作业终态命名：`completed` / `cancelled` / `failed`（严禁混用 `done` / `canceled` 作为后端持久化状态；前端 `stageFromJob(job)` 将 `completed` 映射至 UI 阶段 `done`）。

---

## 3. 子系统 B1 契约：高保真 PDF / Obsidian / Notion 导出

### 3.1 `src/video_scribe/export/pdf.py`
- `pdf_engine_available() -> tuple[bool, str | None]`：复用 `video_scribe.export.mermaid_render.find_headless_browser` 探测可用 Chromium/Edge 可执行文件；找不到时返回 `(False, "cap.pdf.engine_missing")`（不抛异常）。
- `render_print_html(doc: MergedDocument, output_dir: Path, options: ExportOptions, *, mermaid_png_map: Mapping[int, str] | None = None, include_toc: bool = False) -> str`：
  - 将 `MergedDocument` 的所有块经严格 `html.escape` 渲染为离线自包含打印 HTML（绝不输出 `http://` / `https://` 外链）。
  - `@page` A4 排版、防截断（`break-inside: avoid` 应用于表格行、代码块、图表卡片）、中英文字体栈回退。
  - 图表优先引用本地 `file://` 高清 Mermaid PNG（来自 `mermaid_png_map`）或块上的 `block.figure_asset_path`（严格校验解析后位于 `output_dir` 内，防路径穿越）。
- `export_pdf(doc, output_dir, options, *, mermaid_png_map=None, include_toc=False, browser_executable=None) -> ExportArtifact`：
  - 复用 `find_headless_browser` 与容器沙箱判断（Linux `geteuid() == 0` 或容器环境自动附加 `--no-sandbox --disable-dev-shm-usage`），调用无头浏览器 `--headless --disable-gpu --print-to-pdf=<tmp_pdf> --no-pdf-header-footer`，原子替换落盘 `<output_dir>/<stem>.pdf`。
  - 校验产物非空且头部为 `b"%PDF-"`；失败抛出清晰 `RuntimeError`。
  - 临时打印 HTML 与浏览器临时配置目录创建于 `output_dir` 或受控临时目录并在 `finally` 中彻底清理。

### 3.2 `src/video_scribe/export/knowledge_base.py`
- `export_obsidian(doc, output_dir, options, *, mermaid_png_map=None, include_toc=False) -> ExportArtifact`：
  - 在 `output_dir / f"{stem}_obsidian"` 下生成：
    - YAML frontmatter（`title`, `created`, `source`, `tags: [video-scribe]`, `video_scribe_version`）
    - 主笔记 `<stem>.md`（Obsidian 兼容 `![[assets/<file>]]` 或相对图片链接、`> [!note]` callout、保留 `$$...$$` 数学公式、Mermaid 代码块或渲染图）
    - `assets/` 子目录（仅拷贝本文档实际引用且严格位于 `output_dir` 内的资产，含 `figure_asset_path` 与 `mermaid_png_map`）
  - 同步生成确定性 ZIP：`output_dir / f"{stem}_obsidian.zip"`，返回的 `ExportArtifact.path` 指向该 `.zip`。
- `export_notion(doc, output_dir, options, *, mermaid_png_map=None, include_toc=False) -> ExportArtifact`：
  - 在 `output_dir / f"{stem}_notion"` 下生成符合 Notion **Import → Markdown & CSV** 规范的导入包：
    - 标准 GFM `<stem>.md`（不含 Obsidian `![[...]]` wikilinks、使用 URL 编码的标准相对图片 `![](assets/...)`、将 Callout 转为标准 Markdown 引用块、保留 `$$...$$` 公式与代码围栏）
    - 扁平 `assets/` 目录
  - 同步生成确定性 ZIP：`output_dir / f"{stem}_notion.zip"`，返回的 `ExportArtifact.path` 指向该 `.zip`。

---

## 4. 子系统 C1 契约：MCP 客户端一键接入与 Resources/Progress

### 4.1 `src/video_scribe/mcp/installer.py`
- **白名单客户端**（严禁接受调用方传入任意配置文件路径）：
  - `claude_desktop`：Windows `%APPDATA%\Claude\claude_desktop_config.json` / macOS `~/Library/Application Support/Claude/claude_desktop_config.json` / Linux `~/.config/Claude/claude_desktop_config.json` → `mcpServers["video-scribe"]`
  - `cursor`：`~/.cursor/mcp.json` → `mcpServers["video-scribe"]`
  - `windsurf`：`~/.codeium/windsurf/mcp_config.json` → `mcpServers["video-scribe"]`
  - `opencode`：`~/.config/opencode/opencode.json` → `mcp["video-scribe"]`（格式 `{"type": "local", "command": ["video-scribe", "mcp", ...], "enabled": true}`）
- **核心契约**：
  - `detect_mcp_clients(*, platform_name=None, home_dir=None, appdata_dir=None) -> list[dict[str, Any]]`：返回 `id`, `label`, `status`（`configured` / `not_configured` / `not_installed` / `parse_error`）, `config_path_hint`（home 缩写为 `~`）, `exists`。
  - `install_mcp_client(client_id, *, data_root, work_root=None, output_root=None, allowed_roots=None, dry_run=False, uninstall=False, platform_name=None, home_dir=None, appdata_dir=None, executable=None) -> dict[str, Any]`：
    1. 校验 `client_id` 在白名单内；校验 `data_root`/`work_root`/`output_root` 为绝对路径（非 `dry_run` 且非 `uninstall` 时还须可写）。
    2. **零密钥铁律**：生成的配置条目**严禁包含任何 API Key / Token / Authorization**，仅传入 `--work-root`、`--output-root`、`--allowed-root`（指向用户自选数据盘，不强制占 C 盘）。
    3. `dry_run=True` 返回 `{ok, client_id, config_path_hint, snippet, diff_preview}`，不触碰任何文件。
    4. `dry_run=False`：原文件存在但 JSON 解析失败时**立即中止（`code="parse_error"`），绝不覆盖原文件**；仅合并/移除 `video-scribe` 单一条目，完整保留其余字段；先备份为 `<file>.bak-YYYYMMDD-HHMMSS`，再经同目录临时文件 `os.replace` 原子写入。

### 4.2 `src/video_scribe/mcp/server.py` 与 `tests/unit/test_phase12_mcp.py`
- `initialize` 返回的 `capabilities` 新增 `"resources": {"listChanged": false}`（同步更新 `tests/unit/test_phase12_mcp.py` 对应断言）。
- 工具 Schema 中 `formats` 的 `enum` 改为动态取 `[fmt.value for fmt in ExportFormat]`（自动支持 `md`, `docx`, `pdf`, `obsidian`, `notion`, `json`）。
- 新增 `resources/list` 与 `resources/read`：
  - `videoscribe://jobs`（JSON 任务摘要清单）
  - `videoscribe://jobs/{job_id}/document`（`text/markdown`，最大 2 MiB）
  - `videoscribe://jobs/{job_id}/provenance`（`application/json`）
  - `videoscribe://jobs/{job_id}/manifest`（`application/json`）
  - 严格通过 `_plain_job_dir_name` 校验 `job_id`，结果受限于 `work_root` / `output_root`，文本全部经过 `redact_secrets`。
- 进度通知：当 `tools/call` 携带 `params._meta.progressToken` 时，通过当前帧协议发送 `notifications/progress` 通知（`progressToken`, `progress`, `total`, `message`）。

---

## 5. 子系统 A1 + A2 契约：存储保护、配置持久化、两阶段选帧与 Web Studio v3

### 5.1 统一安全与 v2 向后兼容规则
- **CSRF Header（强制沿用既有名称）**：**`X-VS-Token`**（与 `web/server.py`、`inspection_report.html`、Phase 11/12 单测 100% 一致，**严禁改名**）。
- **Host + CSRF + Origin 三重防线**：
  - 变更请求（`POST` / `PUT` / `DELETE`）在校验 `Host` 与 `X-VS-Token` 之外，强化 `Origin` / `Referer` 校验：
    - 若存在**多个 `Origin` header** 或 **`Origin: null`**，直接 `403 {error: "invalid_origin", code: "origin"}` 拒绝；
    - 若存在单个 `Origin` header，必须与当前服务 `http://<host>` 精确一致；
    - 若无 `Origin` 但存在 `Referer`，必须解析出合法同源 `Referer`；
    - 仅当 `Origin` 与 `Referer` 均缺失且 `X-VS-Token` 合法时放行（兼容原生 CLI 与 Python `urllib` 单测）。
- **`GET /api/config` 严格向后兼容**：
  - 完整保留既有 `_config_payload()` 所有顶层键与嵌套键：`version`, `lang`, `work_root`, `output_root`, `defaults`（含 `provider`, `base_url`, `model`, `has_api_key`, `mode`, `formats`, `enhance`, `dewarp`, `dedup_burst`, `generate_report`）, `providers`, `limits`（含 `max_upload_bytes`, `max_files_per_upload`, `max_total_uploads`）, `recent_jobs`。
  - 在同一响应中**增量新增** v3 键：`vlm`（`group`, `preset`, `provider_label`, `base_url`, `model`, `has_key`, `key_hint`, `configured`, `fingerprint`, `last_test`）, `presets`, `storage`（`work_root`, `output_root`, `config_path`）, `capabilities`（`formats: {md, docx, pdf, obsidian, notion}`）, `batch_size`。
- **产物下载白名单扩展（`web/server.py`）**：
  - 扩展 `_is_allowlisted_artifact_name`、`_artifact_kind` 与 `_ARTIFACT_MIME_OVERRIDES`：
    - `.pdf` → kind `"pdf"`, MIME `"application/pdf"`
    - `*_obsidian.zip` → kind `"obsidian"`, MIME `"application/zip"`
    - `*_notion.zip` → kind `"notion"`, MIME `"application/zip"`
  - 继续拒绝 `_FORBIDDEN_JOB_FILES` 与任意未白名单文件名。
- **零密钥回流铁律**：
  - 所有响应、日志、错误详情、任务元数据与 MCP 配置中**严禁出现明文 API Key**。
  - `key_hint`：无 Key → `None`；`len(key) >= 12` → `f"{key[:3]}****{key[-4:]}"`；`0 < len(key) < 12` → `"saved"`。
  - `PUT /api/config` 缺失或空字符串 `api_key` 表示保留已存密钥；仅 `clear_key: true` 清空。

### 5.2 `src/video_scribe/web/settings_store.py`
- **用户设置与密钥持久化（不强占 C 盘）**：
  - 配置文件优先顺序：显式 `config_path` → 便携目录 `<data_root>/studio_settings.json` + `<data_root>/studio.env` → 当前 `work_root.parent / "studio_settings.json"`；原子写入（临时文件 + `os.replace`），密钥文件在 POSIX 上设为 `0o600`。
  - 修改 `work_root` / `output_root` 时持久化至 `studio_settings.json`，下次启动自动恢复用户所选盘符。
- **盘符探测与 C 盘保护**：
  - `list_storage_drives(work_root, output_root)`：Windows 通过 `ctypes` `GetLogicalDrives` + `GetDriveTypeW` 区分 `fixed` / `removable` / `network` + `shutil.disk_usage`；POSIX 枚举 `/` 与 `/Volumes/*` / `/mnt/*`。
  - `level`：`< 5 GB` 或 `< 5%` → `critical`；`< 20 GB` 或 `< 10%` → `low`；其余 `ok`。
  - `hint`：当前 `work_root` 或 `output_root` 位于系统盘且存在另一块可写 `fixed` 盘满足 `free >= 3 * sys_free` 且 `free - sys_free >= 50 GB` 时，返回 `hint="c_drive"` 及 `suggestion = {drive, work_root, output_root}`（可移动/网络盘永不推荐）。
- **安全目录打开 & 缓存清理**：
  - `POST /api/storage/open {target: "work"|"output"|"job_output", job_id?: str}`：仅接受符号枚举；当 `target == "job_output"` 时，严格校验 `job_id` 为 `_plain_job_dir_name` 且解析路径受限于 `output_root` 内部。
  - `GET /api/storage/cache` 与 `POST /api/storage/cache/clean {older_than_days}`：仅扫描/清理 `work_root` 中状态为 `completed` / `cancelled` 且修改时间超过 `older_than_days` 天的任务工作目录，**严禁触碰 `output_root` 或 `pending`/`queued`/`running`/`scanning`/`awaiting_pick`/`extracting`/`paused` 任务**。
- **VLM 连通性通俗诊断（`POST /api/config/test-vlm`）**：
  - 15s 硬超时，**强制 `follow_redirects=False`**（杜绝重定向泄露 `Authorization` 或 HTTPS 降级 HTTP）。
  - 支持草稿参数；省略 `api_key` 时复用已保存密钥。
  - `probe: "ping"` 仅测模型列表/健康端点；`probe: "vision"` 额外发送 32×32 PNG（`max_tokens: 1`）验证视觉能力。
  - 返回 HTTP 200 结构化诊断码（`ok`, `local_not_running`, `local_model_missing`, `ocr_not_running`, `auth_invalid`, `quota_exceeded`, `rate_limited`, `model_not_found`, `no_vision`, `bad_url`, `dns_failed`, `timeout`, `tls_error`, `server_error`, `unknown`）及 `message_key = f"diag.{code}"`；所有 `detail_safe` 经 `redact_secrets` 脱敏。

### 5.3 两阶段选帧、ROI 裁切与缓存一致性（`pipeline.py` + `web/server.py`）
- **阶段与状态**：
  - `POST /api/jobs` 支持 `action: "scan" | "direct"`（默认 `"direct"` 保持 v2 兼容）。`action="scan"` 永不校验 AI 配置，扫完进入 `JobStatus.AWAITING_PICK`（`awaiting_pick`）。
  - `GET /api/jobs/{id}/frames?offset=0&limit=500`：返回分页关键帧（`id`, `idx`, `t_ms`, `label`, `chapter`, `thumb_url`, `full_url`, `width`, `height`, `sharpness`, `motion`, `quality`, `recommended_keep`）、`summary`、`roi: {current, suggested_trim, representative_frame_id}`。
  - `GET /api/jobs/{id}/frames/{fid}/thumb?w=320` 与 `/full`：
    - `fid` 必须匹配当前作业已登记的关键帧 ID，图像路径受限于该作业目录内；
    - `?w=` 强制解析为整数并裁剪至 `[64, 640]`（非法值返回 `400`），缓存缩略图以原子方式（临时文件 + `os.replace`）写入 `job_dir/thumbs/`，绝不常驻 RAM。
- **ROI 裁切与 VLM 缓存/图表坐标一致性（关键不变量）**：
  - `POST /api/jobs/{id}/confirm-extract`：
    - 校验 `X-VS-Token` + `Origin`；处理 `Idempotency-Key`（长度须 `1..128` 否则 `400`；同一作业内相同 key + 相同规范化载荷 hash 复放 `202`；相同 key + 不同载荷 hash 返回 `409 {code: "idempotency_conflict"}`）。
    - 将 `roi_norm` 裁剪至 `[0.0, 1.0]` 并规范为 `x0 < x1, y0 < y1`；若 `x1 - x0 < 0.05` 或 `y1 - y0 < 0.05` 返回 `400 {code: "roi_too_small", message_key: "roi.toosmall"}`。
    - 未知 `frame_id` → `400 {code: "unknown_frames"}`；保留集为空 → `400 {code: "empty_selection", message_key: "fp.empty"}`；请求不可用格式 → `400 {code: "format_unavailable"}`；VLM 未配置 → `409 {code: "ai_not_ready", message_key: "cta.need.ai"}`（保持 `awaiting_pick` 与选帧不动）。
    - **非破坏性裁切 + 缓存一致性**：
      - 将 `{keep_frame_ids, roi_norm}` 原子写入 `job_dir/frame_selection.json`。
      - 若本次 `roi_norm` 与上一次识别时记录的 `recognized_roi_norm` 不一致（或首次切换为非全屏 ROI），**先清空 `JobStore` 中旧的 `batches` 缓存行**，杜绝 `BatchRecognizer._cached()` 因仅按 `frame_ids` 建键而复用旧视野结果；相同 `roi_norm` 断点续传时保留 SQLite 缓存实现零重复调用。
      - 当 `roi_norm != [0, 0, 1, 1]` 时，按像素边界裁切选中帧至 `job_dir/selected_frames/<frame_id>.png`（保留原始 `frames/` 不变），构造传入 `BatchRecognizer` 与 `_recrop_figures_for_export` 的 `KeyframeRecord` 副本并同步更新其 `image_path`、`width` 与 `height` 为裁切后尺寸，确保 VLM 返回的归一化 `figure_bbox` 与 `_recrop_figures_for_export` 坐标系 100% 对齐！
- **零 VLM 补导格式 & 路径预检**：
  - `POST /api/jobs/{id}/export {formats}`：调用 `pipeline.reexport_job(...)` 直接从已落盘的 `merged_document.json` 导出新格式，**零 VLM 调用**。
  - `POST /api/source/check {path | paths}`：校验本地文件/目录存在性、可读性、媒体类型与估算工作区空间 `estimated_work_bytes`。

### 5.4 Web Studio v3 前端（`studio.html`）强制红线
- **离线零外链红线（兼容 Phase 11 测试）**：`studio.html` 源码中**严禁出现任何字面 `http://` 或 `https://` 字符串**（包括 placeholder、注释与默认预设！所有 URL 均由 `GET /api/config` 运行时下发，placeholder 使用纯主机示例如 `api.openai.com/v1`）。
- 严格落地 Opus 5.5 High 蓝图：5 态 `#studio[data-stage]`、7 条反杂乱护栏、中英文 `zh`/`en` i18n 键 100% 对齐、WCAG AA ≥ 6:1 明暗对比度、`#aiKey` 永不填入掩码、原生 `<dialog>` ROI 编辑器与灯箱、选帧草稿按 `sessionStorage` 持久化。

---

## 6. 并行施工文件所有权白名单（严格互不相交）

| 轨道 | 负责模块 | 独占可写白名单 |
| :--- | :--- | :--- |
| **Schema（已锁）** | 导出枚举 & 作业状态枚举 | `src/video_scribe/schemas/export.py`, `src/video_scribe/schemas/pipeline.py`, `docs/architecture/14-phase13-studio-v3-export-mcp-contract.md` |
| **Track 1（B1）** | PDF / Obsidian / Notion 导出器 | `src/video_scribe/export/pdf.py`, `src/video_scribe/export/knowledge_base.py`, `src/video_scribe/export/__init__.py`, `tests/unit/test_phase13_exporters.py` |
| **Track 2（C1）** | MCP 一键安装器 & Resources/Progress | `src/video_scribe/mcp/installer.py`, `src/video_scribe/mcp/server.py`, `tests/unit/test_phase12_mcp.py`, `tests/unit/test_phase13_mcp_installer.py` |
| **Track 3（A1+A2 后端）** | 配置存储、盘符保护、两阶段流水线与 Studio v3 API | `src/video_scribe/web/settings_store.py`, `src/video_scribe/pipeline.py`, `src/video_scribe/web/server.py`, `tests/unit/test_phase13_studio_v3_backend.py` |
| **Track 4（A1+A2 前端）** | Web Studio v3 零教程交互界面（Opus 蓝图落地） | `src/video_scribe/web/templates/studio.html`, `tests/unit/test_phase13_studio_v3_ui.py` |
| **Track 5（Neon 收口）** | CLI 接线、便携启动器目录选择、双语文档与视觉验收 | `src/video_scribe/cli.py`, `src/video_scribe/web/launcher.py`, `scripts/launch-studio.bat`, `scripts/launch-studio.command`, `README.md`, `README.zh-CN.md` |
