# 13 · Phase 12 架构契约（内置 MCP Server / Docker 全栈镜像 / Web Studio v2 批量与回修闭环 / CI Node 24 升级）

> 文档状态：Locked v1.1（Hydrogen Round-2 独立冷上下文审查 `APPROVE (0 P0, 0 P1)`）
> 维护责任人：Neon（主控架构师）
> 依赖基线：[02-ir-schema-contract.md](02-ir-schema-contract.md)、[03-revision-loop-contract.md](03-revision-loop-contract.md)、[08-live-review-sync-contract.md](08-live-review-sync-contract.md)、[11-batch-collection-contract.md](11-batch-collection-contract.md)、[12-phase11-evolution-contract.md](12-phase11-evolution-contract.md)

---

## 1. 总体红线与非目标

1. **零新增强制 Python 依赖**：内置 MCP Server 使用纯 Python 标准库实现 MCP JSON-RPC 2.0 over stdio（不引入重型第三方 `mcp` SDK 依赖）；Web Studio v2 继续零新增依赖。
2. **协议与路径安全**：
   - MCP stdio 通道中 **`stdout` 仅允许输出合法的 JSON-RPC 2.0 响应帧**；每个 `tools/call` 执行期间必须通过 `contextlib.redirect_stdout(sys.stderr)` 隔离意外标准输出，且任何 Rich 进度/日志均定向至 `sys.stderr`。
   - MCP 支持可选 `--allowed-root <dir>`（可重复）沙箱边界，开启时所有输入/输出/工作目录路径经 `resolve()` 后必须位于允许根目录内；所有 `job_id` 参数必须通过 `_plain_job_dir_name` 校验防目录穿越。
   - Docker 容器默认仅映射宿主机回环 `127.0.0.1:8765:8765`；`video-scribe ui` 默认仍严格监听 `127.0.0.1`，仅在显式传入 `--host` 时允许绑定其他地址（如容器内 `--host 0.0.0.0`），且仍强制校验 `Host` 头与 `X-VS-Token`。
3. **向后兼容**：现有 CLI 命令、YAML 配置、IR Schema、`ReviewSyncServer`（`report --serve`）、Web Studio v1 API 及 `v0.2.0` 全部行为保持 100% 兼容。

---

## 2. Phase 12.1 (B1) · 内置零依赖 MCP Server（`video-scribe mcp`）

### 2.1 模块与 CLI 入口
- 新增包：`src/video_scribe/mcp/`
  - `src/video_scribe/mcp/__init__.py`
  - `src/video_scribe/mcp/server.py`（`VideoScribeMCPServer`, `MCPToolError`, `SUPPORTED_PROTOCOL_VERSIONS`）
- CLI 子命令：`video-scribe mcp [--config -c] [--work-root work] [--output-root output] [--allowed-root <dir>]...`

### 2.2 MCP 协议规范（JSON-RPC 2.0 over binary stdio）
- 在二进制流（`stdin.buffer` / `stdout.buffer`）上自动识别并**原样匹配客户端帧格式**：
  - 换行分隔 JSON-RPC 2.0（`ndjson`）→ 以 `\n` 结尾单行 UTF-8 JSON 回复；
  - `Content-Length: <N>\r\n\r\n` LSP 头帧 → 以同等 `Content-Length` 头帧回复；
  - 单消息硬上限 `16 MiB`（超限返回 JSON-RPC `-32600` 错误或安全拒绝）。
- 协议版本协商：`SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")`（客户端请求已知版本原样回传，否则回传 `"2024-11-05"`）。
- 支持方法：`initialize`、`notifications/initialized`（无 `id` 通知绝不回包）、`ping`、`tools/list`、`tools/call`。
- 错误处理：`tools/call` 业务/参数异常统一脱敏（`redact_secrets`）并返回 `{"content": [{"type": "text", "text": json_err}], "isError": True}`，绝不崩溃主循环；未知方法返回 `-32601`；非法 JSON 返回 `-32700`。

### 2.3 暴露的 8 个核心 MCP 工具（与真实 `VideoScribePipeline` 签名严格对齐）
所有路径参数均受 `--allowed-root`（若启用）约束，所有 `job_id` 经 `_plain_job_dir_name` 校验：

1. **`video_scribe_inspect`**：调用 `pipeline.inspect(video_path, roi_preview_path=...)`（注意真实签名无 `mode` 参数）。参数：`video_path`（必填）、`roi_preview_path`（可选）。
2. **`video_scribe_scan`**：零 VLM 离线扫描，视频调用 `pipeline.scan(...)`，照片调用 `pipeline.scan_images(...)`。参数：`source_path`（必填）、`source_kind`（`auto|video|images`）、`job_id`、`mode`、`sort`（映射 `sort_mode`）、`recursive`、`dedup_burst`、`dewarp`。
3. **`video_scribe_extract`**：视频调用 `pipeline.extract(...)`，照片调用 `pipeline.extract_images(...)`，并在 `generate_report=True`（默认）时追加调用 `pipeline.generate_report(..., locale=lang)`。参数：`source_path`（必填）、`source_kind`（`auto|video|images`）、`job_id`、`output_dir`、`mode`、`sort`、`recursive`、`formats`、`enhance`、`dewarp`、`dedup_burst`、`provider`、`base_url`、`model`、`generate_report`、`lang`。
4. **`video_scribe_batch_extract`**：调用 `pipeline.batch_extract(input_dir, ..., sort_mode=sort, report_locale=lang)`。参数：`input_dir`（必填）、`job_id`、`title`、`output_dir`、`recursive`、`mode`、`sort`、`formats`、`enhance`、`dewarp`、`dedup_burst`、`subtitles`、`asr_model`、`include_toc`、`generate_report`、`lang`、`continue_on_error`、`provider`、`base_url`、`model`。
5. **`video_scribe_check_vlm`**：调用 `check_vlm_endpoint(...)`（自动支持 `sidecar` 及全部云端/本地预设，不暴露 `api_key`）。参数：`provider`、`base_url`、`model`、`timeout_sec`。
6. **`video_scribe_report`**：先只读验证目标 `work_dir`（及 `manifest.json` 或 `merged_document.json`）确实存在（避免对不存在的 `job_id` 意外创建空 `JobStore` 目录），再调用 `pipeline.generate_report(...)`。参数：`job_id`、`work_dir`（二选一）、`output_dir`、`embed_keyframes`、`lang`。
7. **`video_scribe_revise`**：先校验任务存在且非 `batch_collection`，再按 `mode` 调用 `pipeline.plan_revision` / `pipeline.apply_revision_patch` / `pipeline.revise_with_vlm`。参数：`mode`（`plan_only | apply_patch | vlm`）、`job_id`、`work_dir`、`review_path`、`patch_path`、`output_dir`、`formats`、`no_export`、`no_report`、`lang`、`provider`、`base_url`、`model`。
8. **`video_scribe_list_jobs`**：只读扫描 `work_root`（跳过 `_uploads` 与隐藏目录，同时识别 `manifest.json` 与 `batch_manifest.json`，绝不实例化 `JobStore`）。参数：`work_root`（可选）。

---

## 3. Phase 12.2 (C1) · 开箱即用 `Dockerfile` + `docker-compose.yml` + 容器无头渲染兼容

### 3.1 容器 Chromium 沙箱兼容（`src/video_scribe/export/mermaid_render.py`）
- 新增 `_should_disable_browser_sandbox() -> bool`：
  - 若 `VIDEO_SCRIBE_BROWSER_NO_SANDBOX` 显式设为 `1|true|yes` 返回 `True`；显式设为 `0|false|no` 返回 `False`；
  - 未显式设置时，仅在 Linux 容器环境（`sys.platform.startswith("linux")` 且 `Path("/.dockerenv").exists()` 或 `os.environ.get("container")` 非空）返回 `True`，仅在此时向浏览器命令追加 `--no-sandbox` 与 `--disable-dev-shm-usage`；
  - 普通桌面 Linux / Windows / macOS 保持零行为变化。

### 3.2 `video-scribe ui` 容器绑定选项（`src/video_scribe/web/server.py` & `cli.py`）
- `WebStudioServer.__init__` 新增可选参数 `host: str = "127.0.0.1"`、`extra_allowed_hosts: Sequence[str] = ()`；CLI `video-scribe ui` 新增 `--host`（默认 `127.0.0.1`），支持环境变量 `VIDEO_SCRIBE_UI_ALLOWED_HOSTS` 追加允许的 `Host` 头（逗号分隔）。
- `Host` 校验与仅请求头 `X-VS-Token` 鉴权、无 CORS 策略保持不变。

### 3.3 镜像与编排文件
- 新增 `.dockerignore`（排除 `.git`、`.venv`、`work/`、`output/`、`runs/`、`tests/`、`.env`、`dist/` 等）。
- 新增 `Dockerfile`：
  - 基于 `python:3.12-slim-bookworm`，安装 `ffmpeg`、`pandoc`、`chromium`、`fonts-noto-cjk`；
  - 使用 `useradd -m -u 10001 -s /bin/bash scribe`（确保 `/home/scribe` 可写，供 Chromium/uv 缓存使用），创建 `/data/input`、`/data/work`、`/data/output` 并赋权 `scribe:scribe`；
  - 设置 `HOME=/home/scribe`、`VIDEO_SCRIBE_BROWSER=/usr/bin/chromium`、`VIDEO_SCRIBE_BROWSER_NO_SANDBOX=1`、`PYTHONIOENCODING=utf-8`；
  - 安装 `.[heic]`，默认 `CMD ["video-scribe", "ui", "--host", "0.0.0.0", "--port", "8765", "--no-open", "--work-root", "/data/work", "--output-root", "/data/output"]`。
- 新增 `docker-compose.yml`：
  - 仅映射宿主机回环 `127.0.0.1:8765:8765`；
  - 挂载 `./data/input:/data/input:ro`、`./data/work:/data/work`、`./data/output:/data/output`，并注释说明 Linux 宿主机如遇绑定目录 UID 权限差异可通过 `user: "${UID:-10001}:${GID:-10001}"` 或预先 `mkdir -p data/input data/work data/output` 适配；
  - 读取可选 `.env`（`env_file: [{path: .env, required: false}]`），配置 `extra_hosts: ["host.docker.internal:host-gateway"]`。

---

## 4. Phase 12.3 (C2) · Web Studio v2：批量合集 + 实时审阅写回与一键回修闭环

### 4.1 批量合集提交（`POST /api/jobs` 与产物白名单扩展）
- `POST /api/jobs` 支持 `source_kind: "batch_collection"`（需传入本地混合目录 `source_path`），接受可选参数：`recursive`、`sort`（映射到 `batch_extract(..., sort_mode=...)`）、`title`、`subtitles`（`off|auto`）、`asr_model`、`include_toc`、`continue_on_error`。
- `_execute_job` 在 `source_kind == "batch_collection"` 时直接调用 `pipeline.batch_extract(source_path, collection_id=job_id, work_dir=job_work_dir, output_dir=job_output_dir, report_locale=lang, generate_report=generate_report, ...)`，**不再额外调用 `pipeline.generate_report(...)`**（避免因合集根目录无 `state.db`/`merged_document.json` 报错）。
- `_is_allowlisted_artifact_name` 增补 `"collection_provenance.json"` 白名单；只读历史扫描同步识别 `batch_manifest.json` 并标注 `source_kind: "batch_collection"`。

### 4.2 `inspection_report.html` 可配置实时同步 URL + Studio 内存注入（100% 兼容 `ReviewSyncServer`）
- 升级 `src/video_scribe/export/templates/inspection_report.html` 的 `#vs-live-config` 读取逻辑（完全向后兼容既有 `ReviewSyncServer` 默认值）：
  - `review_url = cfg.review_url || "/api/review"`
  - `status_url = cfg.status_url || "/api/status"`
  - `shutdown_url = (typeof cfg.shutdown_url === "string") ? cfg.shutdown_url : "/api/shutdown"`
  - 当 `shutdown_url === ""` 时隐藏 `#stopServeBtn`（不渲染“结束审阅/停服”按钮），避免从 Web Studio 打开报告标签页时误关闭整个 Web Studio 主进程！
  - `ReviewSyncServer`（`report --serve`）不传这些字段时 100% 沿用原默认行为，既有 Phase 8.2 测试零回归。
- Web Studio 在响应 `GET /reports/<job_id>/inspection_report.html` 时（当对应 `job_work_dir` 存在），在内存中通过 `_inject_live_config` 注入完整且兼容的 `#vs-live-config`（绝不修改磁盘上的 HTML 文件）：
  ```json
  {
    "job_id": "<job_id>",
    "token": "<studio_session_token>",
    "poll_ms": 2500,
    "report_mtime_ns": 123456789,
    "review_url": "/api/jobs/<encoded_job_id>/review",
    "status_url": "/api/jobs/<encoded_job_id>/report-status",
    "shutdown_url": ""
  }
  ```
- Web Studio 新增 3 个严格 `X-VS-Token` 鉴权端点：
  - `GET /api/jobs/<job_id>/review`：只读返回 `<job_work_dir>/review.json`（含 `exists`, `mtime_ns`, `review`）。
  - `POST /api/jobs/<job_id>/review` **与** `PUT /api/jobs/<job_id>/review`（兼容 `inspection_report.html` 默认 `POST` 与 REST `PUT`！）：使用 `max_bytes = 16 * 1024 * 1024`（16 MiB），按 `ReviewDocument` 严格校验 `schema` / `job_id` / 原型污染键后原子写盘 `<job_work_dir>/review.json`（同时支持普通任务与合集任务的审阅记录落盘）。
  - `GET /api/jobs/<job_id>/report-status`：返回 `report_mtime_ns`、`review_mtime_ns`、`latest_revision_id`（与 `ReviewSyncServer` `/api/status` 响应结构一致，确保报告页修订刷新横幅原生工作）。

### 4.3 一键回修闭环（`POST /api/jobs/<job_id>/revise` 与冲突保护）
- 鉴权：严格 `X-VS-Token` 请求头。
- 任务边界校验：
  - 若目标任务正在 `queued` 或 `running` 中，立即返回 `409 Conflict`（防并发写同一 `work_dir`）。
  - 若目标任务为 `batch_collection`（无 `merged_document.json`，存在 `batch_manifest.json`），返回 `400 Bad Request`（`error: "batch_collection_revision_unsupported"`，提示对 `items/<child_job_id>` 单章任务执行修订）。
  - 若任务不存在或无 `merged_document.json`，返回 `404 Not Found`。
- 重复修订与就地输出：
  - 同一已完成任务允许反复提交修订（复用同一 `job_id`，更新其任务状态记录并重新入队单工作线程串行执行），`output_dir` 统一解析为 `eff_out or studio_out`（修改历史 CLI 任务时就地更新其输出目录与报告）。
- 三种模式：
  - `plan_only`：同步调用 `pipeline.plan_revision(None, job_id=job_id, work_dir=job_work_dir)` 返回 `{mode, targets_count, plan}`。
  - `apply_patch`：校验 `patch` JSON（上限 `16 MiB`）原子写盘至 `<job_work_dir>/.studio_patch_<ts>.json` 后入队执行 `pipeline.apply_revision_patch(...)`（执行完 `finally` 删除临时补丁文件），级联重导出文档与 `inspection_report.html`。
  - `vlm`：入队执行 `pipeline.revise_with_vlm(None, job_id=job_id, work_dir=job_work_dir, output_dir=target_out, ...)` 级联重导出文档与报告（`provider == "sidecar"` 按 Phase 11 契约清晰报错）。
- **`studio.html` 前端增强**：
  - 输入源区新增第 3 标签页：**「批量合集 / Batch Collection」**（目录路径 + 递归、统一目录 TOC、字幕旁注 `off/auto`、单项失败继续）。
  - 右侧产物区新增 **「审阅与回修闭环 / Review & Revision」** 面板：展示 `review.json` 可操作批注数，提供「生成修订计划」、「粘贴/应用补丁 JSON」、「一键 VLM 回修」与「打开实时同步抽检报告」按钮（合集任务自动禁用回修按钮并展示友好说明）；全部动态文本走 `textContent`，严禁 `innerHTML`。

---

## 5. Phase 12.4 (C3) · GitHub Actions Node 24 不可变精确标签升级

- 将 `.github/workflows/ci.yml` 与 `.github/workflows/release.yml` 升级至经 GitHub API 实测存在的精确发布标签（规避 `astral-sh/setup-uv` 自 v8.0.0 起不再发布浮动主标签的坑）：
  - `actions/checkout@v4` → `actions/checkout@v7.0.1`
  - `actions/upload-artifact@v4` → `actions/upload-artifact@v7.0.2`
  - `actions/download-artifact@v4` → `actions/download-artifact@v8.0.2`
  - `astral-sh/setup-uv@v5` → `astral-sh/setup-uv@v10.4.0`

---

## 6. 验收门禁

1. **单元与异构对抗测试**：
   - `tests/unit/test_phase12_mcp.py`：MCP binary stdio JSON-RPC 2.0（newline 与 `Content-Length` 双帧、`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call` 全 8 工具与真实签名对齐、`--allowed-root` 路径拦截、`_plain_job_dir_name` 校验、`report` 不为不存在 `job_id` 建 `JobStore`、`redirect_stdout` 零污染、错误脱敏不崩溃）。
   - `tests/unit/test_phase12_docker_and_studio_v2.py`：容器 Chromium `--no-sandbox` 开关、`WebStudioServer(host=...)`、`batch_collection` 提交 + `collection_provenance.json` 下载 + 不误调 `generate_report`、`/reports/<id>/inspection_report.html` 内存注入 `#vs-live-config`（`shutdown_url=""` 隐藏 `#stopServeBtn` 且不改磁盘文件）、`GET/POST/PUT /api/jobs/<id>/review`（16 MiB 上限 + 校验 + 原子写盘）、`POST /api/jobs/<id>/revise`（`plan_only`/`apply_patch`/`vlm`、`409` 并发冲突、`400` 合集拒绝、反复修订）、无头浏览器 DOM 验证 Studio v2 与注入后的 `inspection_report.html` 无 JS 报错无 XSS。
   - `Dockerfile` / `docker-compose.yml` / `.github/workflows/*.yml` 语法与精确标签校验。
2. **全仓门禁**：`ruff check src tests` 0 告警、全量 `pytest`（含全部既有 Phase 8.2 报告测试）100% 通过、`uv lock --check` & `uv build --wheel` 验证通过、6/6 `benchmark` 全绿、Studio v2 实机截图目视核验、Hydrogen 冷上下文红队终审 `APPROVE (0 P0, 0 P1)`。
