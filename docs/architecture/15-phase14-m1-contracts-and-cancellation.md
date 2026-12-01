# 15 · Phase 14 · M1 架构与接口契约（统一预设 SSOT + 导出注册表 + 协作式 CancelToken）

> 状态：Implemented & Verified（Hydrogen High 独立冷上下文红队审查 `APPROVE`，全量回归 821 passed / 1 skipped / 0 failed）
> 发起人：Neon（主控架构师）
> 审计依据：[docs/governance/03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)（P0-1 / P0-2 / P1-3）

---

## 1. 里程碑目标（Stage 2 · M1）

在不破坏既有公开 API、CLI 参数、MCP 协议与全部既有单测（含 `subprocess.run` / `video_scribe.export.export_pdf` monkeypatch）的前提下，完成三项核心结构收敛：
1. **M1-A · `src/video_scribe/presets.py`（统一预设 SSOT）**：消除 `config.py`（6 个运行时 Provider）与 `web/settings_store.py`（22 个 Studio 预设）的双轨割裂，让 CLI / MCP / Web Studio 共享同一份预设真源，CLI 与 MCP 直接支持云端预设别名（如 `qwen`、`zhipu`、`opencode_zen`、`opencode_go`、`gemini`）。
2. **M1-B · `src/video_scribe/export/registry.py`（声明式 `ExporterSpec` 注册表）**：消除 `export/__init__.py` 与 `web/server.py` 散落的 6 分支导出分发与 MIME 硬编码，新增导出格式符合开闭原则（OCP）。
3. **M1-C · `src/video_scribe/cancellation.py`（协作式 `CancelToken` + 活跃子进程树注册表）**：彻底修复 Web Studio `pause_job` / `cancel_job` / `Close Studio` (`begin_shutdown` / `stop`) 无法中止在途 FFmpeg / VLM Batch / Pandoc / Chromium / Batch Collection 的 P0 缺陷。

---

## 2. M1-A 契约：`src/video_scribe/presets.py`

### 2.1 模块分层红线
- `src/video_scribe/presets.py` 是**纯叶子数据模块**，仅依赖 Python 标准库（`collections.abc`, `dataclasses`, `typing`），**严禁**导入 `config`、`web`、`recognition`、`pipeline` 等任何内部模块，彻底杜绝循环依赖。

### 2.2 公开符号与数据结构

```python
ProviderName = Literal[
    "openai_compatible", "ollama", "lmstudio", "vllm", "llama_cpp", "sidecar"
]

PROVIDER_NAMES: tuple[str, ...] = (
    "openai_compatible", "ollama", "lmstudio", "vllm", "llama_cpp", "sidecar",
)

PROVIDER_PRESETS: dict[str, dict[str, Any]] = { ... }  # 原 config.py 中的 6 套运行时默认参数
STUDIO_PRESETS: tuple[dict[str, Any], ...] = ( ... )   # 原 settings_store.py 中的全部 22 套预设（17 云端 + 4 本地 + 1 Sidecar）
PRESETS_BY_ID: dict[str, dict[str, Any]] = {entry["id"]: entry for entry in STUDIO_PRESETS}
PROVIDER_OR_PRESET_NAMES: tuple[str, ...] = tuple(dict.fromkeys((*PROVIDER_NAMES, *PRESETS_BY_ID.keys())))

@dataclass(frozen=True)
class PresetResolution:
    provider: ProviderName              # 规范运行时 provider（6 选 1）
    preset_id: str | None               # 命中预设 ID（如 "qwen" / "ollama"），直接传 "openai_compatible" 时为 None
    base_url: str | None                # 预设默认 base_url（"custom" 时为 None）
    model: str | None                   # 预设默认首个 model（"custom" 时为 None）
    runtime_defaults: Mapping[str, Any] # PROVIDER_PRESETS[provider]
```

- **向后兼容硬要求**：`PROVIDER_NAMES` 严格保持原 6 个规范运行时名称不变（确保断言 `len(PROVIDER_NAMES) == 6` 的既有单测不受影响）；所有扩展列表统一使用 `PROVIDER_OR_PRESET_NAMES`。

### 2.3 解析规则 `resolve_provider_or_preset(raw: str) -> PresetResolution`
1. 校验 `isinstance(raw, str)`，否则抛 `ValueError`。
2. 规范化输入：`key = raw.strip().lower().replace("-", "_")`。
3. 若 `key in PROVIDER_PRESETS`：
   - 返回 `PresetResolution(provider=key, preset_id=(key if key in PRESETS_BY_ID else None), base_url=PROVIDER_PRESETS[key]["base_url"], model=PROVIDER_PRESETS[key]["model"], runtime_defaults=PROVIDER_PRESETS[key])`。
4. 否则若 `key in PRESETS_BY_ID`：
   - `entry = PRESETS_BY_ID[key]`，`provider = entry["provider"]`（云端预设均为 `"openai_compatible"`）；
   - `base_url = str(entry.get("base_url") or "").strip() or None`；
   - `models = entry.get("models") or []` → `model = str(models[0]).strip() if models else None`；
   - 返回 `PresetResolution(provider=provider, preset_id=entry["id"], base_url=base_url, model=model, runtime_defaults=PROVIDER_PRESETS[provider])`。
5. 否则抛出 `ValueError`，列出支持的运行时 provider 与预设别名。

### 2.4 跨入口集成、默认值覆盖与密钥隔离（修订 P0-3 / P1-4 / P1-5）
1. **`config.py` 重导出与 `RecognitionConfig` 校验**：
   - `config.py` 从 `presets.py` 重导出 `ProviderName`、`PROVIDER_NAMES`、`PROVIDER_PRESETS`、`PROVIDER_OR_PRESET_NAMES`、`PresetResolution`、`resolve_provider_or_preset`。
   - `RecognitionConfig` 添加 `@model_validator(mode="before")`：
     - 首行保护 `if not isinstance(data, Mapping): return data`。
     - 若 `data` 含 `"provider"` 且为 `str`，调用 `res = resolve_provider_or_preset(data["provider"])`（无效值保持抛出 `ValueError` → Pydantic `ValidationError`）；复制为可变 `dict`，将 `data["provider"] = res.provider`。
     - 若 `res.preset_id is not None` 且 `res.preset_id not in PROVIDER_PRESETS`（即云端预设别名，如 `"qwen"`、`"custom"`）：
       - 仅当 `res.base_url` 非空且输入未提供非空 `base_url` 时回填 `data["base_url"] = res.base_url`；
       - 仅当 `res.model` 非空且输入未提供非空 `model` 时回填 `data["model"] = res.model`；
       - 对 `"custom"`（`res.base_url is None`, `res.model is None`）不做盲目覆盖。
2. **`load_config()` 默认值覆写与 Studio 密钥隔离（解决 P0-3）**：
   - **不修改 `load_studio_recognition_defaults()` 的返回键集合**（保持既有 `test_phase14_quick_wins.py:265` 精确相等断言 100% 兼容）。
   - 解析 `candidate_provider`（优先级 `cli_rec.get("provider") > env.vlm_provider > user_rec.get("provider") > studio_rec.get("provider") > default_rec.get("provider") > "openai_compatible"`）得到 `resolved = resolve_provider_or_preset(candidate_provider)`，`final_provider = resolved.provider`。
   - **判断 Studio 是否与当前目标同源**：
     - 区分「显式高层 provider 选择」`explicit_provider_raw = cli_rec.get("provider") or env.vlm_provider or user_rec.get("provider")`。
     - 先由 `default_rec` 初始化 `recognition`，若 `final_provider != "openai_compatible"` 则覆盖 `PROVIDER_PRESETS[final_provider]`；若 `resolved.preset_id` 为云端预设别名（且 `resolved.base_url`/`resolved.model` 非空），**先于 `user_rec`/`env_rec`/`cli_rec` 覆盖 `default.yaml` 自带的 `api.openai.com`/`gpt-4o-mini`**！
     - 计算 `studio_base = str(studio_rec.get("base_url") or "").strip().rstrip("/").lower()`、`resolved_base = (resolved.base_url or "").strip().rstrip("/").lower()`、`studio_provider = str(studio_rec.get("provider") or "openai_compatible")`。
     - 是否允许应用 `studio_rec`（非 `api_key` 字段）：仅当 `studio_rec` 非空、`studio_provider == final_provider`，且**没有高层显式切换到不同云端预设**（即 `explicit_provider_raw is None`，或 `resolved.preset_id is None`（显式传了 `"openai_compatible"`），或 `studio_base` 非空且与 `resolved_base` 相同）！
     - **密钥继承硬红线**：仅当 `final_provider == "openai_compatible"`、`studio_provider == "openai_compatible"`、无更高优先级显式 `api_key`，且**最终生效的 `effective_base_url`** 与 `studio_base` 一致（若 `studio_base` 为空，则仅在未指定任何 `base_url` 覆盖且未显式切换云端预设别名时允许继承，绝不将 Studio 的 OpenAI Key 泄露给 `--provider qwen` 或其它端点）！
3. **`cli.py`**：
   - `_parse_provider` 使用 `resolve_provider_or_preset(raw)` 校验合法性，**返回规范化后的原始标识**（例如 `"qwen"` 返回 `"qwen"`，`"opencode-zen"` 返回 `"opencode_zen"`，`"ollama"` 返回 `"ollama"`），而非提前折叠成 `"openai_compatible"`，以确保 `_load_config()` 完整执行预设 `base_url`/`model` 填充与密钥隔离。
4. **`mcp/server.py`**：
   - 4 处工具定义 schema（`video_scribe_extract`、`video_scribe_batch_extract`、`video_scribe_check_vlm`、`video_scribe_revise`）中 `provider` 的 `enum` 更新为 `[*PROVIDER_OR_PRESET_NAMES, None]`。
   - `_build_job_config(provider=..., base_url=..., model=...)`：使用 `resolve_provider_or_preset` 解析 `provider`；比较目标 `(resolved.provider, effective_base_url)` 与 `base_rec.(provider, base_url)`：
     - 同 provider 且同 `base_url`（含重复指定同一云端预设）→ 保留 `base_rec.api_key`；
     - 切换至不同 provider、不同云端预设、或不同 `base_url` → 清空 `api_key = ""`，绝不跨端点泄露凭证。
5. **`web/settings_store.py` & `web/server.py`**：
   - `web/settings_store.py` 直接从 `video_scribe.presets` 导入并重导出 `STUDIO_PRESETS`、`PRESETS_BY_ID`（删除原 ~250 行重复定义）。
   - `web/server.py` 的任务提交 / `check-vlm` 路径支持解析预设别名，并遵循与 MCP 一致的跨端点密钥隔离规则。

---

## 3. M1-B 契约：`src/video_scribe/export/registry.py`

### 3.1 数据结构（修订 P1-1 / P1-3 / P2-1）

```python
@dataclass
class ExporterContext:
    doc: MergedDocument
    output_dir: Path
    options: ExportOptions
    markdown_artifact: ExportArtifact | None = None
    mermaid_png_map: Mapping[int, str] = field(default_factory=dict)
    mermaid_svg_map: Mapping[int, str] = field(default_factory=dict)
    render_mermaid: bool | None = None
    render_mermaid_svg: bool | None = None
    mermaid_renderer: MermaidRendererFn | None = None
    include_toc: bool = False
    cancel_token: CancelToken | None = None

@dataclass(frozen=True)
class ExporterSpec:
    format: ExportFormat
    order: int
    requires_mermaid_png: bool
    requires_mermaid_svg: bool
    include_shared_warnings: bool
    artifact_kind: str                  # 严格对齐 ExportFormat.value: "md" / "docx" / "pdf" / "obsidian" / "notion" / "json"
    file_extensions: tuple[str, ...]
    mime_types: Mapping[str, str]
    exporter: Callable[[ExporterContext], ExportArtifact]
```

### 3.2 注册表 API 与向后兼容红线
- 内置 6 个标准格式严格保持顺序与 `artifact_kind == fmt.value`：
  1. `MARKDOWN` (`order=0`, `requires_mermaid_png=False`, `requires_mermaid_svg=True`, `include_shared_warnings=True`, `artifact_kind="md"`, `(".md",)`, `text/markdown; charset=utf-8`)
  2. `DOCX` (`order=1`, `requires_mermaid_png=True`, `requires_mermaid_svg=False`, `include_shared_warnings=True`, `artifact_kind="docx"`, `(".docx",)`, docx MIME)
  3. `PDF` (`order=2`, `requires_mermaid_png=True`, `requires_mermaid_svg=False`, `include_shared_warnings=True`, `artifact_kind="pdf"`, `(".pdf",)`, `application/pdf`)
  4. `OBSIDIAN` (`order=3`, `requires_mermaid_png=True`, `requires_mermaid_svg=False`, `include_shared_warnings=True`, `artifact_kind="obsidian"`, `(".zip",)`, `application/zip`)
  5. `NOTION` (`order=4`, `requires_mermaid_png=True`, `requires_mermaid_svg=False`, `include_shared_warnings=True`, `artifact_kind="notion"`, `(".zip",)`, `application/zip`)
  6. `JSON_IR` (`order=5`, `requires_mermaid_png=False`, `requires_mermaid_svg=False`, `include_shared_warnings=False`, `artifact_kind="json"`, `(".json",)`, `application/json; charset=utf-8`)
- **Monkeypatch 兼容（修复 P1-1）**：内置 `ExporterSpec.exporter` 适配器在调用时**动态解析 `video_scribe.export` 包级属性**（如 `getattr(export_pkg, "export_pdf")`），并仅在目标函数接受 `cancel_token` 参数（`_accepts_keyword`）时才传入 `cancel_token=ctx.cancel_token`，确保 `test_phase13_exporters.py:527` 等 monkeypatch `video_scribe.export.export_pdf` 的测试 100% 兼容。
- **共享告警不可变性**：`artifact.warnings = list(shared_warnings) + list(artifact.warnings)`，不原地修改 `shared_warnings`。
- `MARKDOWN` 执行完成后回填 `ctx.markdown_artifact = artifact`，供后续 `DOCX` 复用 `markdown_path`。
- 提供公开函数：`get_exporter_spec(fmt)`、`ordered_exporter_specs(formats)`、`register_exporter(spec, *, replace=False)`、`registered_exporters()`、`artifact_mime_map() -> dict[str, str]`。
- `web/server.py` 使用 `artifact_mime_map()` 替代硬编码 `_ARTIFACT_MIME_OVERRIDES`，并**保持 `_is_allowlisted_artifact_name` 严格限定 `_obsidian.zip` / `_notion.zip` / `.ir.json`**（绝不放宽为任意 `.zip`/`.json`）。
- `export_document(..., cancel_token: CancelToken | None = None)`：
  - Mermaid 物化前及每个格式执行前检查 `cancel_token.raise_if_cancelled()`；
  - **`except JobCancelledError: raise` 必须置于 `except Exception` 之前**，在 `isolate_format_errors=True` 下绝不将取消伪装成失败产物。

---

## 4. M1-C 契约：`src/video_scribe/cancellation.py`

### 4.1 异常、进程树终止与 `asyncio` 跨线程唤醒（修订 P0-2 / P0-4）

```python
CancelReason = Literal["cancelled", "paused", "shutdown"]

class JobCancelledError(RuntimeError):
    def __init__(self, reason: CancelReason = "cancelled", message: str = "") -> None:
        self.reason: CancelReason = reason
        self.detail: str = message or f"Job {reason}"
        super().__init__(self.detail)
```

`CancelToken` 核心契约（线程安全）：
- 状态：`_event = threading.Event()`、`_lock = threading.RLock()`、`_reason: CancelReason | None = None`、`_message: str = ""`、`_shutdown_requested: bool = False`、`_processes: set[subprocess.Popen[Any]] = set()`、`_async_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []`、`_grace_sec: float = 5.0`、`_shutdown_grace_sec: float = 3.0`。
- **`asyncio` 跨线程唤醒桥（修复 P0-4）**：
  - 提供 `@contextmanager async_waiter() -> Iterator[asyncio.Event]`（在运行中的 event loop 内调用）：创建 `ev = asyncio.Event()`，在锁内检查若 `self._event.is_set()` 则立即 `ev.set()`，否则注册 `(loop, ev)`；退出上下文时从 `_async_waiters` 注销。
  - `cancel(...)` 在锁内设置状态并快照 `_processes` 和 `_async_waiters`，**释放锁后**：
    1. 遍历每个 `(loop, ev)`，调用 `loop.call_soon_threadsafe(ev.set)`（包裹 `except RuntimeError:` 容忍已关闭的 loop）；
    2. 若 `terminate_processes=True`，调用 `terminate_active_processes(grace_sec=1.0)`。
- **Windows / POSIX 进程树彻底回收（修复 P0-2）**：
  - 辅助函数 `_terminate_process_tree(proc: subprocess.Popen[Any], *, force: bool = False) -> None`：
    - 若 `proc.poll() is not None`，直接返回。
    - **Windows (`os.name == "nt"`)**：调用 `taskkill /F /T /PID <proc.pid>`（`creationflags=subprocess.CREATE_NO_WINDOW`, `stdin=DEVNULL`, `stdout=DEVNULL`, `stderr=DEVNULL`, `timeout=5.0`），确保 `msedge.exe` / `chrome.exe` 的子渲染进程与 GPU 进程同步终止、释放继承的 stdout/stderr 管道与 profile 目录锁；若 `taskkill` 不可用或报错则回退 `proc.kill()`。
    - **POSIX (`os.name != "nt"`)**：若进程以 `start_new_session=True` 启动（新进程组），优先 `os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)`，回退 `proc.kill()` / `proc.terminate()`。
  - `terminate_active_processes(grace_sec: float = 1.0) -> int`：快照当前进程集合，先终止（POSIX 先 `SIGTERM` 进程组、等待共享截止时间 `grace_sec` 后 `SIGKILL`；Windows 对普通进程先 `terminate()`、`grace_sec` 内未退出或对浏览器进程直接 `taskkill /F /T /PID`），最终 `proc.wait(timeout=...)` 防止僵尸进程。
- **零 TOCTOU 竞态 `register_process(proc)` / `track_process(proc)`**：
  - 在锁内若 `self._event.is_set()`，释放锁后立即 `_terminate_process_tree(proc, force=True)` 并抛出 `JobCancelledError`。
- **`run_cancellable_subprocess(...)`（修复 P0-2）**：
  - 仅在 `cancel_token is not None` 时供 `export/mermaid_render.py`、`export/pdf.py`、`export/docx.py` 调用（`cancel_token is None` 时保持原 `subprocess.run(...)` 路径，确保既有单测 monkeypatch 100% 兼容）。
  - POSIX 传 `start_new_session=True`；Windows 传 `creationflags=subprocess.CREATE_NO_WINDOW`（可选，防闪黑框）。
  - 使用 `with cancel_token.track_process(proc): stdout, stderr = proc.communicate(timeout=timeout_sec)`：
    - 若 `subprocess.TimeoutExpired`：先 `_terminate_process_tree(proc, force=True)`，再短暂 `proc.communicate(timeout=5.0)` 排空管道回收句柄，最后向上抛出 `TimeoutExpired`（若此时 `cancel_token.is_cancelled` 则转抛 `JobCancelledError`）。
    - 正常返回后立即检查 `cancel_token.raise_if_cancelled()`。

### 4.2 全链路透传与并发安全不变量（修订 P0-1 / P0-4 / P0-5 / P1-2 / P1-3 / P2-2 / P2-3）

| 模块 | 透传点（精确符号名） | 取消与并发语义 |
| :--- | :--- | :--- |
| `ingest/stream.py` | `stream_gray_frames`、`_grab_gray_frame`、`sample_gray_frames`、`capture_full_res_frame`、`capture_full_res_frames_batch` | 启动前与循环每步检查；`track_process(proc)` 追踪每个 FFmpeg；`stream_gray_frames` 在 `_read_exact` 循环结束后**无论退出码是否为 0** 均先检查 `cancel_token.raise_if_cancelled()`，绝不把取消误报为 `FFmpegStreamError` 或静默截断 |
| `ingest/extractor.py` | `extract_keyframes` | 分段/逐帧/批抓帧边界检查并向下透传 `cancel_token`（含 `sample_gray_frames` Auto-ROI） |
| `ingest/images.py` | `ingest_image_sequence` | 连拍去重前与逐张处理检查；取消前先 `store.upsert_keyframes(pending)` 落盘已完成批次再抛 `JobCancelledError` |
| `recognition/batcher.py` | `BatchRecognizer(..., cancel_token=None)` | **双路径统一优雅取消窗口（修复 P0-4）**：无论**串行路径**（`use_sequential_anchor or concurrency == 1`，覆盖全部 4 个本地 GPU / Sidecar 预设！）还是**并发路径**，均通过 `with cancel_token.async_waiter() as cancel_ev:` 零轮询监听取消：<br>1. 派发任何新 `recognize_batch` 前检查取消；<br>2. 若取消时已有在途 `recognize_batch` 任务（仅限已获取 semaphore 正在执行 HTTP 的任务，**不含**排队等待 semaphore 的任务），立即停止派发其余批次，等待在途任务最多 `cancel_token.grace_sec`（默认 5s，shutdown 3s）；<br>3. 窗口内完成的任务正常原子写入 `self.store.save_batch(result)` 保住已扣费缓存；<br>4. 窗口到期仍未完成的任务调用 `task.cancel()` 并 `await asyncio.gather(*tasks, return_exceptions=True)` 彻底清理后，再由外层 `finally` 执行 `await self._close_backend()` 并抛出 `JobCancelledError` |
| `recognition/openai_vlm.py` | `SyncOpenAIBoundaryArbiter(..., cancel_token=None)` | 每次边界仲裁调用前检查 `cancel_token.raise_if_cancelled()`（P2-2） |
| `export/mermaid_render.py`、`export/pdf.py`、`export/docx.py` | `render_mermaid_batch`、`materialize_mermaid_assets`、`export_pdf`、`export_docx` (`_run_pandoc`) | 分块/步骤间检查取消；`cancel_token is not None` 时经 `run_cancellable_subprocess` 立即终止 Chromium / Pandoc 进程树 |
| `pipeline.py` | `VideoScribePipeline(..., cancel_token=None)` 及 `scan` / `scan_images` / `extract_from_scan` / `extract` / `revise` / `export_only` | 阶段间检查并向下透传；提交最终 `JobStatus.COMPLETED` 前做最后一次 `cancel_token.raise_if_cancelled()`；捕获 `JobCancelledError` 时写入 `JobStatus.PAUSED`（`reason=="paused"`）或 `JobStatus.CANCELLED`（`cancelled`/`shutdown`），绝不标为 `FAILED`，并重新抛出 |
| `batch.py` | `run_batch_collection(..., cancel_token=None)` | 向下透传 `cancel_token` 至子 `VideoScribePipeline` 与 `export_document`；在每个子素材处理前检查取消；`except JobCancelledError:` 置于 `except Exception:` 之前，更新 `batch_manifest.json` 状态为 `paused`/`cancelled` 并立即重新抛出（无视 `continue_on_error`）（修复 P0-5） |
| `web/server.py` | `StudioJobManager`（修复 P0-1 / P2-3） | 1. **代际隔离（`active_run_id`）**：`StudioJobRecord` 新增 `active_run_id: str | None`；`_worker_loop` 启动某次运行时生成唯一 `run_id` 与 `token = CancelToken()` 并记录 `_active_tokens[job_id] = (run_id, token)`；`resume_job` / `confirm_extract` 轮换/清空 `active_run_id`；`_worker_loop` 的 `finally` 与异常处理**仅在 `record.active_run_id == run_id` 时**清理 `_active_tokens[job_id]` 并更新 `record.status`，且**永不将已被 `cancel_job` 标为 `cancelled` 的任务回退为 `paused`**。<br>2. **`rescan_job` 并发保护**：若 `job_id` 在 `_active_tokens` 中仍有在途/退场中的运行令牌，返回 `409 already_running`，防止并发写 `state.db`。<br>3. **零持锁取消（防死锁与阻塞 HTTP）**：`pause_job`、`cancel_job`、`begin_shutdown` 均在 `self._lock` / `self._cond` 内**仅快照目标 token**，**释放锁之后**再调用 `token.cancel(...)`！<br>4. **自定义 `pipeline_factory` 兼容（P2-3）**：`_instantiate_pipeline` 注入 `cancel_token` 前用 `_accepts_keyword(factory, "cancel_token")` 检测，保证既有测试桩 100% 兼容。 |

### 4.3 打包清单同步
- `packaging/video_scribe_studio.spec` 的 `hiddenimports` 新增：
  - `"video_scribe.presets"`
  - `"video_scribe.cancellation"`
  - `"video_scribe.export.registry"`

---

## 5. 验收门禁（M1 完成标准）
1. `ruff check src tests packaging` 零告警。
2. 新增 `tests/unit/test_phase14_m1.py` 全面覆盖：
   - 22 预设解析、CLI/MCP 别名解析、`default.yaml` 覆盖顺序、跨云端预设/端点防密钥泄露；
   - `ExporterSpec` 注册表顺序、自定义扩展注册、`artifact_kind == fmt.value`、`video_scribe.export.export_pdf` monkeypatch 兼容、`isolate_format_errors=True` 下 `JobCancelledError` 绝不被吞；
   - `CancelToken` TOCTOU 并发注册竞态、真实子进程树立即终止（零残留进程/零管道死锁）、`BatchRecognizer` 串行+并发双路径在途优雅落盘与超时清理、`batch.py` 批量取消不吞错、Web Studio `pause → resume` 代际隔离、`pause → cancel` 不回退、`rescan` 409 冲突保护、`stop()` 无死锁停机。
3. 全量 `pytest tests/unit tests/adversarial tests/integration` 100% 通过。
4. 经 **Hydrogen High** 独立冷上下文红队审查 `APPROVE`。
