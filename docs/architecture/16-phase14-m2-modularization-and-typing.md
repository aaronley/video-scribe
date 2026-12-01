# 16 · Phase 14 · M2 架构与接口契约（`web/server.py` 与 `pipeline.py` 模块化拆分 + `web/http_security.py` + 核心包 `mypy`）

> 状态：Approved / Shipped（Stage 2 · M2）
> 发起人：Neon（主控架构师）
> 审计依据：[docs/governance/03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)（P0-3 / P1-2 / P2-1）

---

## 1. 里程碑目标（Stage 2 · M2）

在不破坏既有公开 API、HTTP 状态码/错误码、CLI 参数、MCP 协议、Monkeypatch 锚点、私有测试钩子与 PyInstaller 打包完整性的前提下，完成四项结构收敛：

1. **提取共用 `src/video_scribe/web/http_security.py`**：消除 `web/server.py` 与 `export/review_server.py` 两套重复的回环 HTTP 安全防线（Host 白名单、恒定时间 `X-VS-Token`、Origin/Referer 校验、JSON 原型污染拦截、Content-Length/Transfer-Encoding 校验、静态路径穿越防护、MIME 猜测、安全 `<script type="application/json">` 注入、原子 JSON 写入与公共请求处理基类 `SecureLoopbackRequestHandler`）。
2. **拆分 `src/video_scribe/web/server.py`（4,922L → `< 400L` 组装层）**：按职责拆分为 `job_models.py`、`job_store_views.py`、`job_execution.py`、`job_manager.py`、`routes_config.py`、`routes_storage_mcp.py`、`routes_jobs.py` 与薄组装层 `server.py`，同步抽取统一的 `apply_recognition_overrides()` 消除跨端点密钥隔离逻辑的三重复制。
3. **拆分 `src/video_scribe/pipeline.py`（2,552L → `≤ 900L` 外观层）**：按阶段拆分为 `pipeline_common.py`、`pipeline_import_export.py`、`pipeline_revision.py`、`pipeline_scan_extract.py` 与 `pipeline.py`，抽离公共扫描计划持久化与 Stage 3/4 识别拼接执行器。
4. **核心包 `mypy` 纳入 CI 门禁**：覆盖 `schemas`、`presets.py`、`cancellation.py`、`config.py`、`state`、`export`、`mcp`、`web` 与 `pipeline*.py`，通过 `win32`/`linux` × Python `3.11`/`3.12` 四矩阵 `0` 错误检查。

---

## 2. 严格无环依赖拓扑（Module Dependency DAG）

### 2.1 Web 与 Review Server 依赖图

```text
stdlib only
  └──▶ video_scribe.web.http_security (纯标准库叶子模块，严禁导入任何 video_scribe.*)
          ├──▶ video_scribe.export.review_server
          ├──▶ video_scribe.web.job_store_views
          ├──▶ video_scribe.web.routes_config / routes_storage_mcp / routes_jobs
          └──▶ video_scribe.web.server (薄组装层 < 400L)

video_scribe.web.__init__ (PEP 562 惰性 __getattr__，绝不在导入 web.* 时提前加载 web.server)

video_scribe.web.job_models
  ├──▶ video_scribe.web.job_store_views
  ├──▶ video_scribe.web.job_execution
  └──▶ video_scribe.web.job_manager
          └──▶ video_scribe.web.server

video_scribe.web.routes_config / routes_storage_mcp / routes_jobs
  └──▶ video_scribe.web.server (路由层仅依赖 http_security 与 Protocol/TYPE_CHECKING 契约，不反向导入 server)
```

### 2.2 Pipeline 依赖图

```text
video_scribe.pipeline_common (异常、数据结构、ROI/路径/原子写/Stage3-4 基础工具)
  ├──▶ video_scribe.pipeline_import_export (import_batches / re_export / recrop / generate_report / reexport_job)
  ├──▶ video_scribe.pipeline_revision (resolve_review_input / plan_revision / apply_revision_patch / revise_with_vlm)
  ├──▶ video_scribe.pipeline_scan_extract (image_sequence / scan plan / ROI crops / Stage 3-4 / extract_from_scan)
  └──▶ video_scribe.pipeline (VideoScribePipeline 外观类与公开/测试锚点)
```

---

## 3. 文件所有权与体量红线

- `src/video_scribe/web/server.py`：**`< 400` 行**。
- 所有 M2 新建与重构模块（`web/http_security.py`、`web/job_models.py`、`web/job_store_views.py`、`web/job_execution.py`、`web/job_manager.py`、`web/routes_config.py`、`web/routes_storage_mcp.py`、`web/routes_jobs.py`、`web/server.py`、`export/review_server.py`、`pipeline.py`、`pipeline_common.py`、`pipeline_import_export.py`、`pipeline_revision.py`、`pipeline_scan_extract.py`）：
  - **单文件行数 `≤ 900` 行**
  - **单函数 / 单方法行数 `≤ 150` 行**

---

## 4. 向后兼容与 Monkeypatch 契约（冻结）

1. **`video_scribe.web.__init__`**：通过 PEP 562 `__getattr__` 保持 `STUDIO_TEMPLATE_PATH`、`StudioJobManager`、`StudioJobRecord`、`WebStudioServer` 导出不变；先导入 `video_scribe.export.review_server` 或 `video_scribe.web.http_security` 时，`video_scribe.web.server` **不得**出现在 `sys.modules` 中。
2. **`video_scribe.web.server`**：
   - 保持全部公开及测试引用符号导出（`STUDIO_TEMPLATE_PATH`、`MAX_*`、`UPLOAD_CHUNK_SIZE`、`StudioJobRecord`、`StudioJobManager`、`WebStudioServer`、`JobBusyError`、`UnsupportedRevisionTargetError`、`RevisionNotFoundError`、`AINotReadyError`、`IdempotencyConflictError`、`FormatUnavailableError`、`_ARTIFACT_MIME_OVERRIDES`、`_is_allowlisted_artifact_name`、`check_vlm_endpoint`）。
   - `WebStudioServer._check_vlm_payload` 在调用时动态读取 `video_scribe.web.server` 模块级 `check_vlm_endpoint` 传入 `routes_config.check_vlm_payload(..., check_vlm_fn=...)`，确保 `monkeypatch.setattr("video_scribe.web.server.check_vlm_endpoint", ...)` 100% 生效。
   - `StudioJobManager` 保持既有测试访问的内部字段与方法名不变（`_work_root`、`_output_root`、`_jobs`、`_queue`、`_cond`、`_lock`、`_active_tokens`、`_worker`、`_ensure_worker_locked`、`_effective_recognition_config_for_check`、`_build_job_config`）。
3. **`video_scribe.export.review_server`**：
   - 保持 `ALLOWED_STATIC_DIRS`、`DEFAULT_POLL_MS`、`MAX_REVIEW_BYTES`、`_safe_json_for_script`、`_inject_live_config`、`_atomic_write_json`、`_guess_mime_type`、`_LoopbackThreadingHTTPServer`、`ReviewSyncServer` 原有行为与 HTTP 状态/错误码（含 `token` 校验失败不带 `code: "csrf"` 且不强制 `close`、`POST` 不校验 `Origin`、非 dict 请求体返回 `invalid_review_payload`）。
4. **`video_scribe.pipeline`**：
   - 重导出 `pipeline_common.py` 全部公开与兼容符号（`PipelineError`、`RecognitionNotConfiguredError`、`SelectionValidationError`、`PipelineResult`、`ScanResult`、`RevisionApplyResult`、`normalize_roi_norm`、`_is_full_roi`、`_roi_equal`、`_plain_job_dir_name`、`_accepts_keyword`、`_write_json_atomic`、`_coerce_batch_entries`、`make_job_id`）。
   - `probe_video` 与 `extract_keyframes` 在 `pipeline.py` 中直接导入并由 `VideoScribePipeline.extract` / `scan` / `resume` / `_ensure_keyframes` 直接调用，保证 `monkeypatch.setattr("video_scribe.pipeline.probe_video", ...)` 与 `"video_scribe.pipeline.extract_keyframes"` 100% 生效。
   - `VideoScribePipeline` 保持全部既有方法与测试访问内部钩子（`_effective_recognition_config`、`_build_recognizer`、`_build_stitcher`、`_active_arbiter` 等）。
5. **PyInstaller `packaging/video_scribe_studio.spec`**：将全部 12 个新增子模块纳入 `hiddenimports`，并将 `mypy` 纳入 `excludes`。

---

## 5. 静态类型检查（`mypy`）覆盖范围与验收门禁

- 检查范围：`schemas/`、`presets.py`、`cancellation.py`、`config.py`、`state/`、`export/`、`mcp/`、`web/`、`pipeline*.py`。
- 配置要求：`python_version = "3.11"`、`warn_unused_ignores = true`、`warn_redundant_casts = true`、`check_untyped_defs = true`、`no_implicit_optional = true`。
- 门禁要求：`uv run mypy` 及 `--platform win32`/`linux` × `--python-version 3.11`/`3.12` 四组合均返回 `0` 错误，并接入 `.github/workflows/ci.yml`。

---

## 6. M2 实测体量与验收指标（Verified）

| 模块文件 | 总行数（上限 900；`web/server.py` < 400） | 最大函数/方法行数（上限 150） |
| :--- | :---: | :---: |
| `src/video_scribe/web/__init__.py` | 36 | 8 (`__getattr__`) |
| `src/video_scribe/web/http_security.py` | 662 | 58 (`resolve_allowlisted_static_path`) |
| `src/video_scribe/export/review_server.py` | 415 | 42 (`_read_review_payload`) |
| `src/video_scribe/web/job_models.py` | 746 | 80 (`apply_recognition_overrides`) |
| `src/video_scribe/web/job_store_views.py` | 892 | 72 (`resolve_frame_image_path`) |
| `src/video_scribe/web/job_execution.py` | 817 | 111 (`build_submission_record`) |
| `src/video_scribe/web/job_manager.py` | 882 | 69 (`confirm_extract`) |
| `src/video_scribe/web/routes_config.py` | 393 | 71 (`build_config_payload`) |
| `src/video_scribe/web/routes_storage_mcp.py` | 327 | 60 (`mcp_install_payload`) |
| `src/video_scribe/web/routes_jobs.py` | 807 | 115 (`handle_upload`) |
| `src/video_scribe/web/server.py` | **380** | 71 (`__init__`) |
| `src/video_scribe/pipeline_common.py` | 425 | 36 (`resolve_existing_job_dir`) |
| `src/video_scribe/pipeline_import_export.py` | 611 | 87 (`import_batches`) |
| `src/video_scribe/pipeline_revision.py` | 495 | 94 (`revise_with_vlm`) |
| `src/video_scribe/pipeline_scan_extract.py` | 783 | 121 (`extract_from_scan`) |
| `src/video_scribe/pipeline.py` | **835** | 53 (`resume`) |
