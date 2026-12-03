# 19 · Video-Scribe Privacy Shield — P0 仓库审计、架构契约与 P0–P4 实施总纲

> **文档状态**：`Frozen / Approved (Rev 2.1 — Phase 15 · Privacy Shield · P0 Gate Passed, Ready for P1)`
> **发起人**：Neon（主控架构师）
> **独立红队审查**：Hydrogen 首审（`ctx_628d408af11e`, `APPROVE_WITH_REVISIONS`）→ 全新冷上下文复审（`ctx_52f4718a91e5`, **`APPROVE`**，全部 EG-14..EG-18 与 RT-01..RT-12 闭环，0 P0-Blocker / 0 P1-Important，并已吸收全部 3 项 P2 建议）
> **人工门禁批准**：维护者已批准冻结本契约，确认正式阶段编号为 **Phase 15 — Privacy Shield**（ADR-01）、`config/default.yaml` 保持 `privacy.enabled: false`（ADR-03），并归档原规格书至 [video-scribe-privacy-shield-spec.md](video-scribe-privacy-shield-spec.md)
> **需求依据**：`VS-PRIVACY-SHIELD-SPEC v1.0.0`（已原样归档至 [docs/architecture/video-scribe-privacy-shield-spec.md](video-scribe-privacy-shield-spec.md)）
> **审计基线 Checkout SHA**：`146e33394c97f585a26aa280e64daeb6ae6d92e3`（`main` 分支，仓库版本 `v0.4.2`）
> **正式阶段编号**：**Phase 15 — Privacy Shield**（内部实施里程碑 `P0–P4`，P0 已冻结闭环）
> **工程红线**：本契约已冻结锁定，进入 P1 施工时严禁下游私改跨模块接口或突破 §7.2 文件所有权白名单与 M2 行数红线；严禁未经确认执行 `git push`。

---

## 1. P0.1 基线核验报告（实际 Checkout 与测试基线）

### 1.1 仓库与环境快照

| 项目 | 实测值 | 备注 |
| :--- | :--- | :--- |
| Git Branch / SHA | `main` @ `146e33394c97f585a26aa280e64daeb6ae6d92e3` | 洁净工作区 |
| `pyproject.toml` 版本 | `0.4.2`（Apache-2.0） | 较提案参考基线 `v0.4.1` 领先 5 个提交 |
| 源码规模 | `src/video_scribe/` 共 61 个 `.py` 模块 | 含 Phase 14/14.5 拆分模块 |
| SQLite Schema 版本 | `SCHEMA_VERSION = 2`（`src/video_scribe/state/store.py:25`） | 支持 `PRAGMA user_version` 原子前向迁移 |
| 识别缓存指纹版本 | `CACHE_FINGERPRINT_VERSION = "v1"`（8 维确定性哈希） | `src/video_scribe/recognition/batcher.py:21` |
| XERJ 本地索引状态 | `video-scribe-docs`（3,814 records / 169 files） | 索引于 `df91301`，落后 HEAD 3 个文档/测试提交 |
| Python / 平台 | Windows x86_64 · Python `3.12.13` · `uv 0.12.3` | CI 矩阵覆盖 `ubuntu/windows` × `3.11/3.12` |

### 1.2 实测基线门禁结果

| 检查项 | 执行命令 | 退出码 | 结果摘要 |
| :--- | :--- | :--- | :--- |
| Lint | `uv run ruff check src tests packaging` | `0` | `All checks passed!`（0 错误） |
| Type Check | `python -m mypy --config-file pyproject.toml` | `0` | `Success: no issues found in 39 source files` |
| Full Pytest | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m pytest tests/unit tests/adversarial tests/integration -q` | `0` | `878 passed, 2 skipped`（共 880 collected） |
| Synthetic Benchmark | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m video_scribe benchmark --json` | `0` | 6/6 场景全绿（`text_recall=1.0`, `duplication_rate=0.0`, `table/code/latex_fidelity=1.0`, `peak_rss_mb=108.02–131.17`） |

> **基线环境与既有架构护栏注记（含 RT-10 精确行数审计）**：
> 1. 当前受限 Windows 沙箱 Shell 中直接调用 `.venv\Scripts\python.exe` 加载 `_ctypes`/`PIL._imaging` 触发 `DLL load failed`，直接调用 `uv` 托管解释器 `cpython-3.12.13` + `PYTHONPATH=src;.venv\Lib\site-packages` 则 100% 绿灯通过 `mypy`/全量 `pytest`/`benchmark`。
> 2. 仓库 `tests/unit/test_phase14_m2.py` 强制行长上限，实测 `HEAD` 精确余量：
>    - `web/job_manager.py`：**900L**（上限 900L，**0 行余量！**）
>    - `web/job_store_views.py`：**892L**（上限 900L，仅 8 行余量）
>    - `web/job_models.py`：**889L**（上限 900L，仅 11 行余量）
>    - `web/server.py`：**381L**（上限 `<400L`，仅 19 行余量）
>    - `pipeline.py`：**841L**（上限 900L）、`batch.py`：**734L**（上限 900L）
>    - **硬约束**：所有新增 Web Privacy 逻辑必须落位独立模块 `src/video_scribe/web/routes_privacy.py` 与 `src/video_scribe/web/privacy_views.py`，对 `job_manager.py` / `job_store_views.py` 严禁直接新增代码（如需挂钩须同步抽离既有辅助至 `privacy_views.py` 以保证严格 `≤ 900L`）。

---

## 2. P0.2 真实调用链与全量外发出口审计清单

### 2.1 真实端到端数据流与调用图

```text
入口层: CLI (cli.py) | Web Studio (web/server.py -> routes_* -> job_manager/job_execution) | MCP (mcp/server.py [EG-09/EG-17!])
   │
   ▼ 配置装配: config.py:load_config() + presets.py (22 预设 SSOT) + settings_store.py (studio.env)
   │   [插入: 系统级 OrgLockedPolicy > VIDEO_SCRIBE_ORG_POLICY_PATH > PrivacyConfig 单调收紧与集合交集合并]
   │
   ▼ 采集阶段 (纯本地 O(1) 内存, 拒绝 ffmpeg/ffprobe 传入 URL 协议 [EG-18!]):
   ├─ 视频: pipeline.py:extract/scan -> ingest/probe.py -> ingest/extractor.py -> ingest/stream.py (FFmpeg [EG-18!])
   ├─ 照片: pipeline.py:extract_images/scan_images -> ingest/images.py (EXIF/HEIC/dewarp -> Z0 image_sources.json [EG-16!])
   ├─ 外部导入: pipeline_import_export.py:import_batches (非受信外部 JSON [EG-15!])
   └─ 批量合集: batch.py:run_batch_collection -> discover_batch_items -> 逐子项 VideoScribePipeline
                                                                     └─ 可选字幕/ASR: ingest/subtitles.py [EG-06/EG-16!]
   │
   ▼ 持久化检查点 (Z0 受限区): state/store.py (work/<job_id>/state.db [SQLite WAL v3] + keyframes/ + selected_frames/ + thumbs/ + JSON 镜像 [EG-16!])
   │   [插入: PrivacyEngine 本地检测 -> Z1 脱敏候选 (含 enhance/resize 冻结) -> 独立字节验证 -> SQLite 签发 ApprovedRequest (Z2)]
   │
   ▼ 统一唯一外发控制面: PrivacyGateway.create_sync_client() / create_async_client()
   │   (trust_env=False, follow_redirects=False, verify=True, DNS-rebinding IP 校验, 冻结 content=body_bytes + extensions["vs_privacy"] nonce)
   │
   ├─ Stage 3 识别 (recognition/batcher.py: v2 隐私指纹, allow_legacy_unfingerprinted=False):
   │   ├─ OpenAIVLMRecognizer (openai_vlm.py) ──► POST /chat/completions [EG-01!]
   │   └─ SidecarRecognizer (sidecar.py)      ──► POST /v1/recognize-batch [EG-04!]
   ├─ Stage 4 拼接 (stitching/pipeline.py:DocumentStitcher, Z1 图表裁剪):
   │   └─ Level-3 边界仲裁: SyncOpenAIBoundaryArbiter (openai_vlm.py) ──► POST /chat/completions [EG-02!]
   ├─ 局部回修: pipeline_revision.py:revise_with_vlm -> revision.py:OpenAIBlockReviser ──► POST /chat/completions [EG-07!]
   ├─ 音频 ASR: ingest/subtitles.py:transcribe_video_audio ──► POST /audio/transcriptions [EG-06!]
   └─ 连通探针: check_vlm_endpoint [EG-03] | check_sidecar_endpoint [EG-05] | diagnose_vlm_connection [EG-08]
   │
   ▼ 本地重建与导出边界:
   ├─ 落盘 SSOT: MergedDocument (view_kind="sanitized", 严禁回写 local_full)
   ├─ 最终本地分支: restore_locally() -> 内存派生 MergedDocument (view_kind="local_full", shareable_external=False)
   ├─ 离线导出: Markdown / Word (Pandoc [EG-14!]) / PDF & Mermaid (Chromium [EG-11!]) / Obsidian / Notion / JSON / Report [EG-12]
   └─ 本地服务与外部代理: Web Studio & review_server.py [EG-10] | MCP Server [EG-09/EG-17]
```

### 2.2 全量外发出口与信任边界清单（含 Hydrogen 独立复核补充 EG-14..EG-18，共 18 项）

> **双人独立穷举核验结论**（Neon + Hydrogen 独立扫描全部 61 个 `.py` 文件）：全仓 **0 处** `urllib.request.urlopen`、`requests`、`aiohttp`、`http.client`、`httpcore`、`openai` SDK 或出站 `socket.connect`。全部 **8 处直接出站 HTTP 调用均经由 `httpx`**，外加 **10 类子进程/协议/本地磁盘泄露边界**，共计 **18 项（EG-01 至 EG-18）**。

| ID | 源码精确位置 | 机制与实际载荷 | 现状安全缺口（P0 审计 + 红队发现） | 接管/阻断里程碑与强制方案 |
| :--- | :--- | :--- | :--- | :--- |
| **EG-01** | `recognition/openai_vlm.py:650,703-713` (`OpenAIVLMRecognizer`) | `httpx.AsyncClient.post(/chat/completions)`；发送提示词+上批 `BatchAnchorContext`+JPEG Data URI 关键帧；`tenacity` 重试 | 无网关门禁；直接读 Z0 原帧且在请求前执行 `enhance`/`resize`；`json=` 后置序列化；`tenacity` 超时静默重发；未强制 `trust_env=False`/`follow_redirects=False` | **P1 接管（RT-01/02/03/11）**：改由 `PrivacyGateway.create_async_client()` 创建；接收 Z1 冻结 `SanitizedArtifactRef` 字节（禁止再 enhance/resize）；发冻结 `content=body_bytes` + `extensions["vs_privacy"]` nonce；Privacy Shield 下关闭内部无守卫 `tenacity`，由网关控制重试与 `UNKNOWN_REQUEST_OUTCOME` |
| **EG-02** | `recognition/openai_vlm.py:840,861-872,957` (`SyncOpenAIBoundaryArbiter`) | `httpx.Client.post(/chat/completions)`；发送左右尾部 `DocumentBlock` JSON（规格书误写为 `stitching/arbiter.py`） | 发送前未验是否来自已批准脱敏视图；`tenacity` 绕过重试门禁；L957 宽泛 `except Exception` 吞掉策略错误并写入 `StitchDecision.detail`（进入报告） | **P1 接管（RT-02/18）**：改由 `PrivacyGateway.create_sync_client()` 创建；P1 仅允许已验证脱敏文本或确定性降级跳过；**`PrivacyPolicyError`/`PrivacyGatewayError` 严禁被 L957 吞并或回退写入报告** |
| **EG-03** | `recognition/openai_vlm.py:1060` (`check_vlm_endpoint`) | `httpx.Client.get(/models)`；携带 `Authorization` | `offline` 未阻断；未设 `trust_env=False` / `follow_redirects=False`；未校验目的地白名单与 DNS-rebinding | **P1 接管（RT-03）**：走 `PrivacyGateway.probe()`；`offline` 返回 `OFFLINE_MODE`（0 请求）；严格凭证-端点绑定 |
| **EG-04** | `recognition/sidecar.py:1315,1377-1388` (`SidecarRecognizer`) | `httpx.AsyncClient.post(/v1/recognize-batch)`；发送 PNG Base64 帧 + `BatchAnchorContext` | 远程或未认证回环代理视作本地可信；请求时重跑 `enhance`/`resize`；`tenacity` 静默重试 | **P1 接管（RT-01/02/03/11）**：经 `PrivacyGateway.create_async_client()`；非 `LOCAL_TRUSTED_RUNTIME` 视作 Z3 外部目的地强制验证+批准；禁用无守卫重试 |
| **EG-05** | `recognition/sidecar.py:1527` (`check_sidecar_endpoint`) | `httpx.Client.get(/health, /v1/models)` | 同 EG-03 | **P1 接管**：走 `PrivacyGateway.probe()` |
| **EG-06** | `ingest/subtitles.py:468` (`transcribe_video_audio`) ← `batch.py:629` | `httpx.Client.post(/audio/transcriptions)`；上传 FFmpeg 抽取的单声道 MP3 | **高危**：① `files={"file": (f"{video.stem}.mp3", ...)}` 泄露原始本地文件名；② `batch.py` 默认复用云端 VLM URL 与 `OPENAI_API_KEY`；③ 实时随机 multipart boundary 破坏载荷哈希；④ 无 `transport`/`CancelToken` | **P1 阻断 + P3 受控放行（RT-01/03）**：Privacy Shield 默认 `allow_raw_audio_upload=False`（0 请求）；授权放行时强制确定性 multipart boundary + 冻结 `content=body_bytes` + 不透明文件名 `audio.mp3` + `PrivacyGateway` + `CancelToken` |
| **EG-07** | `revision.py:1054,1066,1112` (`OpenAIBlockReviser`) ← `pipeline_revision.py:217` | `httpx.Client.post(/chat/completions)`；发送 `block.model_dump(mode="json")` + `review_note` + 前后文 + 最多 4 张原帧 | **高危**：① `model_dump` 泄露 `provenance`/`figure_asset_path`；② 直读 Z0 原帧；③ 仅接 `client` 无 `transport`/`CancelToken`；④ 复用 `revision_cache.json` 无隐私指纹 | **P1 接管（RT-01/06/18）**：改白名单 DTO（剔除本地路径与 provenance）；接入 `PrivacyGateway.create_sync_client()` 与 `CancelToken`；仅允许 Z1 候选帧与新验证批准；`revision_cache.json` 纳入 `policy_fingerprint` |
| **EG-08** | `web/settings_store.py:1233` (`diagnose_vlm_connection`) ← `routes_config.py:263` | `httpx.Client.get(/models)` + `post(/chat/completions)`（32×32 合成 PNG） | 已设 `follow_redirects=False`，但未受 `offline`/目的地策略/DNS-rebinding/任意 `base_url+api_key` 约束 | **P1 接管（RT-03/09）**：走 `PrivacyGateway.probe()`，强制 `trust_env=False`、`offline` 零外发、禁止突破锁定目的地白名单 |
| **EG-09** | `mcp/server.py`（4 Resources） | `resources/read` 暴露 `document`/`provenance`/`manifest`/`jobs` | 直接向 Z3 外部 AI 客户端返回完整 `document.md` 与含原始路径的 JSON | **P1 接管 + P3 完善（RT-09）**：仅允许暴露已批准可外发的 `sanitized` 视图资源；默认阻断未批准/完整本地文档与映射 |
| **EG-10** | `web/routes_jobs.py` + `web/job_store_views.py` + `export/review_server.py` | Loopback HTTP（Docker 绑 `0.0.0.0`）提供帧预览、详情、产物下载、实时审校 | `/frames/{id}/full\|thumb` 暴露 Z0 原帧；`frames` 返回 `source_name`；`detail` 返回 `markdown_preview`；`review_server.py` 无隐私视图检查 | **P1/P2 治理（RT-09）**：分离 Z0 本地受限预览与 Z1 候选预览；隐私任务脱敏 `source_name`；`review_server.py` 校验 `privacy_view`；服务端签发批准防前端伪造 |
| **EG-11** | `export/pdf.py:853,863` & `export/mermaid_render.py:709,719` | 无头 Chromium/Edge 渲染本地 `file://` HTML | HTML 缺严格 CSP；Chromium 缺网络阻断参数 | **P1 加固**：注入 `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; ...">` 并在 Privacy Shield 模式传入 `--host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"` |
| **EG-12** | `export/*` + `state/store.py` 镜像 + 日志/异常 | 导出产物、JSON 镜像、错误/调试日志 | `source_video` 存原始路径；`raw_response_excerpt` / 异常可能含原文；完整/脱敏导出无区分 | **P1/P3 治理（RT-06/08）**：P1 起即标注 `MergedDocument.privacy_view` 并在 `sanitized` 导出/溯源中替换 `source_video` 为不透明 `source_id`；禁向 `state.db`/`merged_document.json` 回写 `local_full` |
| **EG-13** | `cli.py` / `web/launcher.py` / `web/settings_store.py` | `webbrowser.open` / `open` / `xdg-open` | 仅本机打开 UI 或目录，无材料外发 | 审计放行（容器/无头已禁用） |
| **EG-14** | `export/docx.py:614-631` (`_run_pandoc`) *(Hydrogen 新增)* | 调用 `pandoc` 将 Markdown 转 `.docx` | **高危**：未传 `--sandbox` 且未清洗 Markdown 远程图片/资源 URL；Prompt Injection 插入 `![x](https://evil.invalid/exfil)` 可诱发 Pandoc 绕过网关外连（PR-002/004/017） | **P1 加固（RT-04）**：探测并传入 `--sandbox`（若当前 Pandoc 版本支持），并在写入 Pandoc 输入 Markdown 前**确定性剥离/拦截所有非本地相对 `assets/` 的远程 `http(s)://`/`ftp://`/`file://` 图片与资源引用** |
| **EG-15** | `pipeline_import_export.py:173` (`import_batches`) & `cli.py:530` *(Hydrogen 新增)* | 导入外部 `BatchRecognitionResult` JSON 并直接拼接/导出 | 违背 Spec §8.5：未将外部导入批次标记为非受信来源，缺少策略门禁、Prompt Injection 清洗与后续 `revise --vlm` 隔离 | **P1 接管（RT-04）**：Privacy Shield 模式下对 `import_batches` 强制标记 `untrusted_external_import`、校验占位符/风险标记与策略指纹，禁止在未复核状态下自动触发外发回修或标记为本地验证通过 |
| **EG-16** | `ingest/images.py:962` (`image_sources.json`), `pipeline_scan_extract.py:362` (`batches_plan.json`), `ingest/subtitles.py:386` (`asr_transcript.json`), `revision.py:1002` (`revision_cache.json`), `pipeline_revision.py:119` (`revision_plan.json`), `web/job_store_views.py:726` (`work/<job>/thumbs/`) *(Hydrogen 新增)* | 本地任务目录下的原始路径映射、缩略图缓存、转录与回修缓存文件 | ① `asr_transcript.json` 与 `revision_cache.json` 无 `policy_fingerprint` 失效机制；② `thumbs/`、`image_sources.json`、`batches_plan.json`、`revision_plan.json` 未划入 Z0 受限区与留存清理清单 | **P1/P4 治理（RT-06）**：全部明确归类为 **Z0 受限资产**，纳入留存/删除清理与 `_FORBIDDEN_JOB_FILES` 隔离；`asr_transcript.json` 与 `revision_cache.json` 必须绑定 `policy_fingerprint` 与 `privacy_mode` |
| **EG-17** | `mcp/server.py:547,733-944,1067-1085,1144-1245,1464`（全部 8 工具输出、`videoscribe://jobs`、`_emit_progress`、`_progress_to_stderr`） *(Hydrogen 新增)* | MCP 工具 JSON 响应、进度通知与 stderr 日志 | 仅脱敏 API Key，泄露 `work_dir`、`output_dir`、`root_dir`、`video_meta.path`、`items[].source_path`、`plan_dict` 原始内容及原始错误文本给 Z3 外部 Agent | **P1 接管（RT-09）**：`MCPPrivacyFilter` 覆盖全部 8 工具响应、4 Resources（含 `videoscribe://jobs`）、进度通知与 stderr，隐私任务一律仅返不透明 ID 与最小化脱敏摘要 |
| **EG-18** | `ingest/stream.py` / `ingest/probe.py`（FFmpeg/FFprobe 输入路径） *(Hydrogen 新增)* | 传入 FFmpeg/FFprobe 的 `-i <path>` | 若恶意构造 `http://` / `https://` / `rtsp://` / `concat:` URL 路径可令 FFmpeg 发起网络请求 | **P1 加固（RT-04）**：在 `probe_video` / `stream_gray_frames` 入口（及 Privacy Shield 预检）强制校验输入为已存在的规范本地文件路径，严禁任何 URI 协议头 |

---

## 3. 规格书与现网源码差异表及兼容适配方案

| 编号 | 规格书原文假设 / 提案 | 仓库实际源码现状（`146e333`） | 兼容适配方案 |
| :--- | :--- | :--- | :--- |
| **GAP-01** | 基线 `v0.4.1 / Phase 14.5`，文档路径 `docs/architecture/video-scribe-privacy-shield-spec.md` | 仓库已至 `v0.4.2`；P0 审计时原规格书尚未入库 | 经 P0 门禁批准，已原样归档至 `docs/architecture/video-scribe-privacy-shield-spec.md`，并以本文件 `19-privacy-shield-p0-contract.md` 作为冻结工程契约 |
| **GAP-02** | §2.1/§10.1 提及 `stitching/arbiter.py` 与 `stitching/merger.py` | 实际为 `recognition/openai_vlm.py`（`SyncOpenAIBoundaryArbiter`）与 `stitching/{aligner,healer,normalizer,pipeline,validators}.py` | **不重命名成熟模块**；直接在 `openai_vlm.py`、`pipeline.py` 与 `stitching/pipeline.py` 接入网关与脱敏视图校验 |
| **GAP-03** | §6 提案使用 `@dataclass(frozen=True)` 及 `bbox_norm: tuple[float, float, float, float]`（待定 xyxy/xywh） | `02-engineering-standards.md` §1.2 要求跨模块 Schema 一律用 **Pydantic v2 `BaseModel` + `StrEnum`**；`schemas/document_ir.py` 已冻结 `NormBBox(x1, y1, x2, y2)`（**xyxy** `[0,1]`） | 跨模块契约落地 `src/video_scribe/schemas/privacy.py`（Pydantic v2 `ConfigDict(frozen=True, extra="forbid")` + `StrEnum` + 直接复用 `NormBBox` xyxy）；隐私域内部计算对象放 `src/video_scribe/privacy/models.py` |
| **GAP-04** | §7.1 默认 `privacy.enabled: true, mode: strict` | 现有 `config/default.yaml` 与 880 个既有单测默认直连云端/Mock 识别 | **零破坏兼容（ADR-03）**：`config/default.yaml` 中 `privacy.enabled: false` 保护存量与 880 测试；任何 Privacy Shield 入口（`--privacy-mode` / `--privacy-policy` / `privacy` 子命令 / `config/privacy_default.yaml` / Studio Privacy Center）默认 `enabled=True, mode=strict, default_decision=LOCAL_ONLY, fail_closed=True` |
| **GAP-05** | §10.2 要求“不把回环端点误当成真正本地执行保证” | 现网 `is_local_endpoint()`（`openai_vlm.py:91`）对所有回环地址免鉴权并视作可信 | 引入 `DestinationTrustClass`（4 级）+ 网关连接前 DNS/IP 校验（含 IPv4-mapped IPv6 `::ffff:127.0.0.1`、私有/链路本地地址检查）+ `trust_env=False`（ADR-10 / RT-03） |
| **GAP-06** | §7.1 要求“用户不得通过 UI/Env/CLI 降低组织锁定策略” | 现网 `config.py:load_config()` 优先级 `CLI > Env > User YAML > Studio > default.yaml`；各入口随后还会覆写 `base_url`/`api_key` | **RT-07 强化**：系统级只读组织策略路径优先级严格高于 `VIDEO_SCRIBE_ORG_POLICY_PATH`（禁止 `.env` 注入）；不可读/损坏的显式组织策略强制 fail-closed（`offline` + `BLOCK`）；采用**单调收紧 + 白名单集合交集**合并，并在 `PrivacyGateway` 发包/探针前再次硬校验 |
| **GAP-07** | §11 要求“旧无隐私指纹缓存不可视作 ALLOW” | `batcher.py:55` 默认 `allow_legacy_unfingerprinted=True`；`batch.py`/`subtitles.py`/`revision.py` 未纳入隐私指纹 | **RT-06 强化**：Privacy Shield 启用时强制 `allow_legacy_unfingerprinted=False`（缺失 `privacy_context` 直接 fail-closed），同步将 `privacy_context` 接入 `batcher.py`（`v2` 指纹）、`batch.py`（`_compute_extract_options_fingerprint`）、`asr_transcript.json` 与 `revision_cache.json` |
| **GAP-08** | §13 提及 `PyMuPDF`（AGPL-3.0）用于 PDF 解析 | 本仓库为 **Apache-2.0**，AGPL 存在分发许可冲突 | **禁用 AGPL**：P3 PDF 采用 `pypdf`（BSD-3）+ `pdfplumber`/`pdfminer.six`（MIT），DOCX 复用 `python-docx`（MIT），PPTX 用 `python-pptx`（MIT），放可选 extra `[docs]` |
| **GAP-09** | §13 提及加密映射与 OS 密钥存储（ADR-07） | `pyproject.toml` 无加密/密钥环依赖 | P1 零新增核心依赖；跨进程批准 MAC 密钥与 P3 映射 KEK 共用同一受保护密钥存储抽象（OS `keyring` 或独立受限密钥文件，绝不与 `state.db`/密文同目录同权限；不可用时 fail-closed）；P3 映射加密用 `cryptography`（Apache-2.0/BSD, AES-256-GCM） |
| **GAP-10** | 现有 M2 行数红线与 `mypy`/PyInstaller 约束 | `web/job_manager.py=900L`（0 余量）、`job_store_views.py=892L`、`server.py=381L` | **RT-10 强化**：新增 `web/routes_privacy.py` 与 `web/privacy_views.py`；全仓严守 M2 行数上限；`src/video_scribe/privacy` 加入 `[tool.mypy] files`；同步更新 `packaging/video_scribe_studio.spec` |

---

## 4. 架构决策记录（ADR-01 至 ADR-12 正式冻结契约）

| ADR | 决策主题 | 冻结决策方案（已吸收 RT-01..RT-12） |
| :--- | :--- | :--- |
| **ADR-01** | Roadmap 阶段编号 | **已批准冻结**：正式 Roadmap 阶段编号定为 **Phase 15 — Privacy Shield**（不复用 Phase 14/14.5），内部实施里程碑沿用 `P0–P4`。 |
| **ADR-02** | 统一外发网关、客户端唯一工厂与强 AST 守卫 | **三重防线（RT-01/02/03/04）**：① `src/video_scribe/privacy/gateway.py` 是全仓**唯一允许**实例化 `httpx.Client` / `httpx.AsyncClient` 的模块（`create_sync_client()` / `create_async_client()`），硬锁 `trust_env=False, follow_redirects=False, verify=True, mounts=None` 并绑定 `PrivacyGuarded[Async]Transport`；② 所有 8 处 HTTP 调用点必须发送冻结字节 `content=payload.body_bytes` + 冻结 `Content-Type`（ASR 使用确定性 multipart boundary）+ 经 `request.extensions["vs_privacy"]` 传递 `(approval_id, dispatch_nonce)`（入线前由 Transport 剥离），在 Transport 内对 SQLite 执行原子状态校验与消费；③ **严格 AST 静态守卫**（`tests/unit/test_privacy_egress_static_guard.py`）：全仓除 `privacy/gateway.py` 外，**全面禁止**直接构造 `httpx.Client`/`AsyncClient`、调用模块级 `httpx.get/post/put/delete/request/stream`、别名导入 `httpx` 客户端、导入/调用 `http.client`/`httpcore`/`urllib.request`/`urllib3`/`requests`/`aiohttp`/`socket.create_connection`/`socket.socket.connect`/`asyncio.open_connection` 以及动态 `importlib`/`__import__` 加载网络模块。 |
| **ADR-03** | 默认模式与旧工作流兼容 | `config/default.yaml` 保持 `privacy.enabled: false`（880 既有测试零破坏）；凡经任意 Privacy Shield 入口启用，默认立即生效 `mode=strict, default_decision=LOCAL_ONLY, fail_closed=True, approved_destinations=[]`。 |
| **ADR-04** | 结构化优先、Z1 预处理冻结与视觉补充 | **RT-11 强化**：图像增强（`enhance_pil_image` 含纠偏仿射变换）与缩放（`resize`）必须在 Z1 `sanitize_asset()` 内**先于 `validate_candidate_request()` 执行并冻结字节**；识别后端对 `SanitizedArtifactRef` **禁止二次 enhance/resize/重编码**。P1 以脱敏关键帧+最小化元信息闭环；P2 强化视觉重复标记/Logo/动态帧与质量评测；P3 实现结构化文本投影优先+授权局部图表补充；不可辨识正文置 `redaction_uncertain=True`，绝不补造。 |
| **ADR-05** | PII 与视觉检测后端选型 | P1 复用 Pillow/OpenCV/NumPy + 现有本地 OCR Sidecar + 确定性中英文规则/词典/凭证检测 + EXIF/XMP/IPTC/容器元数据检查（零新增强制依赖）；P2 增加 OpenCV 重复/半透明标记与模板 Logo 检测；P3 评估可选 `[privacy-ner]`；缺失检测器一律返 `DETECTOR_UNAVAILABLE` 并保守降级，绝不自动联网下载模型。 |
| **ADR-06** | IR SSOT、P1 即时视图分离与 Z1 图表裁剪 | **RT-08 & RT-11 强化**：单 SSOT `MergedDocument` 在 **P1 即新增** `privacy_view: PrivacyViewMetadata | None = None` 与 `DocumentBlock.redaction_uncertain: bool = False`。云端识别与拼接落盘的 `state.db` / `merged_document.json` 只能存储 `view_kind="sanitized"`，且 `sanitized` 视图中的图表裁剪（`assets/fig_*.png`）必须**严格从 Z1 脱敏帧裁剪**（禁止从 Z0 原帧裁剪泄露！），同时 `sanitized` 导出与 `provenance.json` 将 `source_video` 脱敏为不透明 `source_id`。最终本地导出分支经 `restore_locally()` 在内存中派生 `view_kind="local_full", restored=True, shareable_external=False`（仅此分支允许引用 Z0 原始图裁剪），严禁回写 `state.db`/`merged_document.json` 或回流至锚点/仲裁/回修/MCP。`batch_merge.py` 跨文档合并时按最严策略合并 `privacy_view`。 |
| **ADR-07** | 跨进程 MAC 密钥与假名化映射加密存储 | **RT-01 强化**：① 跨进程 `ApprovedRequest.mac_hex`（HMAC-SHA256）密钥与 P3 映射主密钥（KEK）采用统一的 `LocalKeyProvider`（优先 OS `keyring` [DPAPI/Keychain/SecretService]；其次由运维显式配置的独立路径受限密钥文件 `0600` [严禁位于 `work/<job_id>/` 或 `state.db` 同目录]）。当 `LocalKeyProvider` 无持久安全存储时：单进程内允许使用内存临时随机 MAC 密钥（进程重启后所有旧批准立即作废，fail-closed），且 P3 禁止开启持久可逆假名化模式；② P3 `EncryptedMappingStore`（`work/<job_id>/privacy/mappings.enc`, `0600`）采用 `cryptography`（Apache-2.0/BSD）**AES-256-GCM**（每条独立 96-bit CSPRNG nonce + AAD 绑定 `job_id|scope|mapping_version`）。 |
| **ADR-08** | SQLite v3 迁移、防并发交错与重试失败语义 | **RT-02/05/06 强化**：① `state/store.py` 升级 `SCHEMA_VERSION = 3`（7 张隐私表含 `privacy_authorizations`、全外键与 `CHECK` 约束、`privacy_approvals.dispatch_state`）；② **并发不变量**：`JobStore` 事务/会话严禁跨越任何 `await`（防止单线程事件循环上并发协程交错 `SAVEPOINT`）；③ Privacy Shield 下禁用识别器/仲裁器内无守卫 `tenacity` 重试，由 `PrivacyGateway` 统一管理重试：对发送后 `TimeoutException`/`ReadError` 严禁自动重试，原子记录 `dispatch_state='UNKNOWN_REQUEST_OUTCOME'` + 同名审计事件；仅允许对确定未执行的 `429`/`503` 在复验 `CancelToken`/未过期/未撤销/策略指纹后有限重试；④ 全量缓存（`batcher.py`、`batch.py`、`asr_transcript.json`、`revision_cache.json`）均纳入 `privacy_context` 且 `allow_legacy_unfingerprinted=False`。 |
| **ADR-09** | 直接 PDF/DOCX/PPTX 输入边界 | P1–P2 聚焦视频与照片/截图；P3 通过可选 extra `[docs]`（`pypdf` [BSD-3] + `pdfplumber` [MIT] + `python-docx` [MIT] + `python-pptx` [MIT]，**禁用 AGPL `PyMuPDF`**）提供只读白名单结构化投影（防 Zip Bomb/路径穿越/禁宏/禁外链），初版不做“脱敏 PDF 二次生成”。 |
| **ADR-10** | 端点信任分类、DNS 防重绑定与 Offline 隔离 | **RT-03 强化**：4 级 `DestinationTrustClass`；`PrivacyGateway` 统一执行 URL 规范化（禁 userinfo/query/fragment、段对齐 `path_prefix`、`require_tls => https`）、**连接前 DNS 解析 IP 校验**（`APPROVED_CLOUD` 拒绝私有/回环/链路本地/IPv4-mapped 回环 `::ffff:127.0.0.0/104`；`LOCAL_TRUSTED_RUNTIME` 拒绝非回环 IP）、严格 `(destination_id, scheme, host, port)` 凭证绑定（非匹配端点自动剥离 `Authorization`）；`offline` 硬拒绝所有非 `LOCAL_TRUSTED_RUNTIME` 请求（含探针）+ Chromium `--host-resolver-rules` + Pandoc `--sandbox` 与远程资源剥离 + FFmpeg 禁 URL 输入 + 文档化 Docker `--network=none`。 |
| **ADR-11** | 量化基准、固定规格与质量门禁 | 在现有 6 场景外新增固定规格隐私基准：`privacy_pii_video`（`1920×1080 × 12 frames`）与 `privacy_protected_photo`（`1600×1200 × 6 frames`）；区分确定性安全门禁（永久不可调低）与局部启发式检测指标；明确 P1 CPU 延迟预算 `p95 ≤ 150 ms` 仅计元数据+规则预处理，外部 OCR Sidecar 延迟单列统计（RT-12）。 |
| **ADR-12** | 组织锁定策略与授权生命周期 | **RT-07/08 强化**：优先级为 `系统只读路径 OrgLockedPolicy > 显式环境变量 VIDEO_SCRIBE_ORG_POLICY_PATH (禁 .env 注入) > JobPolicySnapshot > CLI/API > User YAML > Studio > Privacy Default`。显式组织策略缺失/损坏时 fail-closed（`offline` + `BLOCK`）。合并规则：`mode`/`decision`/布尔值单调收紧 + `approved_destinations`/`allowed_models`/`allowed_purposes` **集合交集**。`AuthorizationRecord` 持久化至 `privacy_authorizations`，`user_confirmed` 不可授权 `UNKNOWN`/`PROTECTED`/`SECRET_BODY`。网关每次发包/探针均实时重验锁定策略与授权撤销状态。 |

---

## 5. 正式数据契约与核心接口设计（Rev 2 冻结版）

### 5.1 跨模块 Pydantic v2 Schema（`src/video_scribe/schemas/privacy.py`）

> 全部使用 Pydantic v2 `BaseModel`（`ConfigDict(frozen=True, extra="forbid")`）+ `StrEnum` + 既有 `NormBBox`（xyxy）。

```python
from __future__ import annotations
from enum import StrEnum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from video_scribe.schemas.document_ir import NormBBox

class PrivacyMode(StrEnum):
    STANDARD = "standard"
    STRICT = "strict"
    OFFLINE = "offline"

class PrivacyDecision(StrEnum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCK = "BLOCK"

class PrivacyJobState(StrEnum):
    NEW = "NEW"
    CLASSIFIED = "CLASSIFIED"
    LOCAL_PREPARING = "LOCAL_PREPARING"
    CANDIDATE_READY = "CANDIDATE_READY"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCKED = "BLOCKED"
    APPROVED = "APPROVED"
    DISPATCHING = "DISPATCHING"
    RESPONSE_COMMITTED = "RESPONSE_COMMITTED"
    LOCAL_RECONSTRUCTION = "LOCAL_RECONSTRUCTION"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"

class SourceClassification(StrEnum):
    PUBLIC = "public"
    INTERNAL_AUTHORIZED = "internal_authorized"
    CONFIDENTIAL_RESTRICTED = "confidential_restricted"
    PROTECTED_THIRD_PARTY = "protected_third_party"
    SECRET_BODY = "secret_body"
    UNKNOWN = "unknown"

class MarkCategory(StrEnum):
    VIS_TEXT = "VIS_TEXT"
    VIS_REPEAT = "VIS_REPEAT"
    VIS_LOGO = "VIS_LOGO"
    VIS_DYNAMIC = "VIS_DYNAMIC"
    DOC_METADATA = "DOC_METADATA"
    IMG_METADATA = "IMG_METADATA"
    HIDDEN_CONTENT = "HIDDEN_CONTENT"
    TEXT_ENTITY = "TEXT_ENTITY"
    CODE_ID = "CODE_ID"
    AUDIO_ENTITY = "AUDIO_ENTITY"
    PROTECTED = "PROTECTED"
    UNKNOWN_MARK = "UNKNOWN_MARK"
    SECRET_BODY = "SECRET_BODY"

class ReasonCode(StrEnum):
    AUTHORIZATION_MISSING = "AUTHORIZATION_MISSING"
    SOURCE_CLASSIFICATION_UNKNOWN = "SOURCE_CLASSIFICATION_UNKNOWN"
    PROTECTED_MARK = "PROTECTED_MARK"
    UNKNOWN_MARK_RISK = "UNKNOWN_MARK_RISK"
    SECRET_BODY = "SECRET_BODY"
    CREDENTIAL_DETECTED = "CREDENTIAL_DETECTED"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    DETECTOR_UNAVAILABLE = "DETECTOR_UNAVAILABLE"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    CONTENT_LOSS = "CONTENT_LOSS"
    RESIDUAL_SENSITIVE_CONTENT = "RESIDUAL_SENSITIVE_CONTENT"
    UNAPPROVED_DESTINATION = "UNAPPROVED_DESTINATION"
    OFFLINE_MODE = "OFFLINE_MODE"
    STALE_POLICY = "STALE_POLICY"
    PAYLOAD_MISMATCH = "PAYLOAD_MISMATCH"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    AUTHORIZATION_REVOKED = "AUTHORIZATION_REVOKED"
    JOB_CANCELLED = "JOB_CANCELLED"
    UNVALIDATED_CONTEXT = "UNVALIDATED_CONTEXT"
    NETWORK_POLICY_VIOLATION = "NETWORK_POLICY_VIOLATION"
    UNKNOWN_REQUEST_OUTCOME = "UNKNOWN_REQUEST_OUTCOME"

class DestinationTrustClass(StrEnum):
    LOCAL_TRUSTED_RUNTIME = "local_trusted_runtime"
    LOOPBACK_UNVERIFIED = "loopback_unverified"
    APPROVED_CLOUD = "approved_cloud"
    UNAPPROVED_EXTERNAL = "unapproved_external"

class RequestPurpose(StrEnum):
    RECOGNIZE_BATCH = "recognize_batch"
    BOUNDARY_ARBITER = "boundary_arbiter"
    BLOCK_REVISION = "block_revision"
    AUDIO_ASR = "audio_asr"
    ENDPOINT_PROBE = "endpoint_probe"
    MCP_RESOURCE_READ = "mcp_resource_read"

class ApprovalDispatchState(StrEnum):
    ISSUED = "ISSUED"
    DISPATCHING = "DISPATCHING"
    COMMITTED = "COMMITTED"
    UNKNOWN_REQUEST_OUTCOME = "UNKNOWN_REQUEST_OUTCOME"
    DENIED = "DENIED"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"

class ApprovedDestination(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    destination_id: str
    trust_class: DestinationTrustClass
    scheme: Literal["http", "https"]
    host: str
    port: int | None = Field(default=None, ge=1, le=65535)
    path_prefix: str = "/"
    allowed_models: tuple[str, ...] = ()
    allowed_purposes: tuple[RequestPurpose, ...] = ()
    require_tls: bool = True

    @model_validator(mode="after")
    def _validate_endpoint_invariants(self) -> ApprovedDestination:
        if self.require_tls and self.scheme != "https":
            raise ValueError("require_tls=True requires scheme='https'")
        if any(ch in self.host for ch in ("@", "/", "?", "#", " ", "\x00")):
            raise ValueError("host must not contain userinfo, path, query, or whitespace")
        if not self.path_prefix.startswith("/") or ".." in self.path_prefix.split("/") or "?" in self.path_prefix or "#" in self.path_prefix:
            raise ValueError("path_prefix must be a clean normalized segment-aligned path starting with '/'")
        return self

class SourceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    job_id: str
    source_id: str                          # 不透明标识，禁止含原始路径/文件名
    frame_id: str | None = None
    page_index: int | None = Field(default=None, ge=0)
    timestamp_ms: int | None = Field(default=None, ge=0)
    transform_id: str | None = None

class CoordinateTransformStep(BaseModel):
    """记录原帧 -> EXIF旋转 -> 透视矫正(3x3 H) -> ROI裁切 -> 增强纠偏(2x3 A) -> 缩放 -> 图表裁剪的确定性变换链。"""
    model_config = ConfigDict(frozen=True, extra="forbid")
    transform_id: str
    parent_transform_id: str | None = None
    kind: Literal["exif_rotate", "dewarp_homography", "roi_crop", "enhance_deskew", "resize", "figure_crop"]
    src_size: tuple[int, int]
    dst_size: tuple[int, int]
    matrix: tuple[float, ...] | None = None  # 3x3 (9 floats) 或 2x3 (6 floats) 精确变换矩阵
    params: dict[str, float | int | str | list[float]] = Field(default_factory=dict)

class PrivacyFinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    finding_id: str
    source: SourceRef
    category: MarkCategory
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    detector_id: str
    detector_version: str
    bbox_norm: NormBBox | None = None       # 复用既有 xyxy [0,1] 契约
    text_span: tuple[int, int] | None = None
    policy_reason: ReasonCode | None = None
    evidence_ref_id: str | None = None      # 本地 Z0 受限引用，绝不存明文秘密

    @model_validator(mode="after")
    def _validate_span(self) -> PrivacyFinding:
        if self.text_span is not None:
            start, end = self.text_span
            if start < 0 or end < start:
                raise ValueError("text_span requires 0 <= start <= end")
        return self

class SanitizedArtifactRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    artifact_id: str                        # 不透明本地 ID
    source_id: str
    frame_id: str | None = None
    content_type: str
    sha256: str
    size_bytes: int = Field(ge=0)
    policy_fingerprint: str
    transform_id: str | None = None
    unreadable_regions: tuple[NormBBox, ...] = ()

class AuthorizationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    authorization_id: str
    job_id: str
    source_classification: SourceClassification
    grantor_role: Literal["owner", "org_admin", "user_confirmed"]
    allowed_categories: tuple[MarkCategory, ...] = ()
    allowed_purposes: tuple[RequestPurpose, ...] = ()
    allowed_destination_ids: tuple[str, ...] = ()
    issued_at_utc: str
    expires_at_utc: str
    revoked_at_utc: str | None = None

    @model_validator(mode="after")
    def _validate_grantor_authority(self) -> AuthorizationRecord:
        restricted = {
            SourceClassification.UNKNOWN,
            SourceClassification.PROTECTED_THIRD_PARTY,
            SourceClassification.SECRET_BODY,
        }
        if self.grantor_role == "user_confirmed" and self.source_classification in restricted:
            raise ValueError(
                "user_confirmed cannot authorize UNKNOWN, PROTECTED_THIRD_PARTY, or SECRET_BODY sources"
            )
        if self.grantor_role == "user_confirmed" and (
            MarkCategory.PROTECTED in self.allowed_categories
            or MarkCategory.SECRET_BODY in self.allowed_categories
        ):
            raise ValueError("user_confirmed cannot grant authorization for PROTECTED or SECRET_BODY marks")
        return self

class ValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    validation_id: str
    decision: PrivacyDecision
    policy_fingerprint: str
    request_sha256: str
    reason_codes: tuple[ReasonCode, ...]
    validator_version: str
    checked_at_utc: str

class ApprovedRequest(BaseModel):
    """由受信网关签发并落盘 SQLite，受跨进程 LocalKeyProvider HMAC-SHA256 保护。"""
    model_config = ConfigDict(frozen=True, extra="forbid")
    approval_id: str
    job_id: str
    purpose: RequestPurpose
    destination_id: str
    model_id: str
    request_sha256: str
    policy_fingerprint: str
    authorization_id: str
    validation_id: str
    dispatch_state: ApprovalDispatchState = ApprovalDispatchState.ISSUED
    issued_at_utc: str
    expires_at_utc: str
    consumed_at_utc: str | None = None
    mac_hex: str

class PrivacyViewMetadata(BaseModel):
    """附加于 MergedDocument.privacy_view（P1 即启用；非隐私任务默认 None）。"""
    model_config = ConfigDict(frozen=True, extra="forbid")
    view_kind: Literal["sanitized", "local_full"]
    policy_fingerprint: str
    restored: bool = False
    shareable_external: bool = False
    mapping_scope: str | None = None
    origin_kind: Literal["local_pipeline", "cloud_sanitized", "untrusted_external_import"] = "local_pipeline"
    unverified_block_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_view_safety(self) -> PrivacyViewMetadata:
        if (self.view_kind == "local_full" or self.restored) and self.shareable_external:
            raise ValueError("local_full or restored views must never be marked shareable_external=True")
        return self
```

> **对 `src/video_scribe/schemas/document_ir.py` 的唯一增量改动与无循环导入约定（P1 随 `schemas/privacy.py` 锁定）**：
> - 为彻底避免 `schemas/privacy.py`（导入 `NormBBox`）与 `schemas/document_ir.py`（引用 `PrivacyViewMetadata`）之间的循环导入：`PrivacyViewMetadata` 作为零依赖叶子模型直接定义于 `src/video_scribe/schemas/document_ir.py` 并由 `schemas/privacy.py` 与 `schemas/__init__.py` 重导出（保持单向依赖 `document_ir.py <- privacy.py`，零 `model_rebuild()` 脆弱性）；
> - `MergedDocument` 新增可选字段 `privacy_view: PrivacyViewMetadata | None = None`；
> - `DocumentBlock` 新增可选字段 `redaction_uncertain: bool = False`。

### 5.2 防 TOCTOU 发送协议与网关客户端工厂（RT-01 / RT-02 / RT-03）

1. **唯一客户端工厂**：所有 8 处 HTTP 出口只能通过 `PrivacyGateway.create_sync_client()` / `create_async_client()` 获取客户端（硬锁 `trust_env=False, follow_redirects=False, verify=True, mounts=None`），挂载 `PrivacyGuardedTransport` / `PrivacyGuardedAsyncTransport`。
2. **冻结载荷与防并发重放**：
   - 调用方构造 `ImmutableOutboundPayload(method, normalized_url, destination_id, model_id, purpose, content_type, body_bytes)`——所有 JSON 与 Multipart（ASR 使用确定性固定 boundary）在哈希前一次性序列化为不可变 `bytes`，计算 `request_sha256 = sha256(canonical_envelope)`；
   - `validate_candidate_request()` 直接解码并独立复查 `ImmutableOutboundPayload.body_bytes`（不读磁盘路径），不信任 `Sanitizer` 状态标志；
   - 发起 HTTP 请求时传递 `content=payload.body_bytes`、`headers={"Content-Type": payload.content_type, ...}`（由网关按精确 `(destination_id, scheme, host, port)` 注入 `Authorization`），并在 `request.extensions["vs_privacy"]` 附加一次性 `(approval_id, dispatch_nonce)`（由 Transport 在入线前清除）。
3. **Transport 原子 10 重校验与重试语义**：
   - 在同步短 SQLite 事务中（**绝不跨 `await`**）：校验 `offline`/取消/组织锁定策略/目的地与模型白名单/DNS 解析 IP 合规/`approval` 存在且 `dispatch_state == 'ISSUED'`/HMAC 匹配/未过期/关联 `privacy_authorizations.revoked_at_utc IS NULL`/`policy_fingerprint` 一致/基于实际出线 `request`（方法、规范化 URL、Content-Type 与实际 wire bytes）重建的 `sha256(reconstructed_canonical_envelope) == approval.request_sha256`；通过后原子将 `dispatch_state` 更新为 `'DISPATCHING'` 并记录 `consumed_at_utc`；
   - 收到明确响应后原子记 `'COMMITTED'`；若发包后遇到 `TimeoutException` / `ReadError` / 连接中断，原子记 `'UNKNOWN_REQUEST_OUTCOME'` 并写审计事件，**严禁自动重发**；仅对确定未执行的 `429`/`503` 允许网关在重新校验撤销/过期/取消/策略后签发新 `dispatch_nonce` 执行有限重试。

### 5.3 SQLite `SCHEMA_VERSION = 3` 迁移契约（已补齐 RT-05 全部约束）

`state/store.py` 沿用 `MIGRATIONS` 事务前向迁移新增 `version=3, name="privacy_shield_tables"`（共 7 张表，全启用外键与 `CHECK` 约束）：

```sql
CREATE TABLE IF NOT EXISTS privacy_jobs (
    job_id TEXT PRIMARY KEY,
    privacy_mode TEXT NOT NULL CHECK (privacy_mode IN ('standard', 'strict', 'offline')),
    state TEXT NOT NULL,
    source_classification TEXT NOT NULL,
    policy_fingerprint TEXT NOT NULL,
    policy_snapshot_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS privacy_authorizations (
    authorization_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    source_classification TEXT NOT NULL,
    grantor_role TEXT NOT NULL CHECK (grantor_role IN ('owner', 'org_admin', 'user_confirmed')),
    payload_json TEXT NOT NULL,
    issued_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    revoked_at_utc TEXT,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS privacy_artifact_refs (
    artifact_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    frame_id TEXT,
    zone TEXT NOT NULL CHECK (zone IN ('Z0', 'Z1', 'Z2')),
    content_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    policy_fingerprint TEXT NOT NULL,
    transform_id TEXT,
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS privacy_findings (
    finding_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    frame_id TEXT,
    category TEXT NOT NULL,
    confidence REAL,
    detector_id TEXT NOT NULL,
    detector_version TEXT NOT NULL,
    bbox_json TEXT,
    text_span_json TEXT,
    policy_reason TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS privacy_validations (
    validation_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('ALLOW', 'REVIEW', 'LOCAL_ONLY', 'BLOCK')),
    policy_fingerprint TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    reason_codes_json TEXT NOT NULL,
    validator_version TEXT NOT NULL,
    checked_at_utc TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS privacy_approvals (
    approval_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    destination_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    policy_fingerprint TEXT NOT NULL,
    authorization_id TEXT NOT NULL,
    validation_id TEXT NOT NULL,
    dispatch_state TEXT NOT NULL DEFAULT 'ISSUED'
        CHECK (dispatch_state IN ('ISSUED', 'DISPATCHING', 'COMMITTED', 'UNKNOWN_REQUEST_OUTCOME', 'DENIED', 'REVOKED', 'EXPIRED')),
    issued_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    consumed_at_utc TEXT,
    mac_hex TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE,
    FOREIGN KEY (authorization_id) REFERENCES privacy_authorizations(authorization_id),
    FOREIGN KEY (validation_id) REFERENCES privacy_validations(validation_id)
);

CREATE TABLE IF NOT EXISTS privacy_audit_events (
    event_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'INSPECT', 'VALIDATE', 'APPROVE', 'DISPATCH', 'COMMITTED',
        'DENY', 'REVOKE', 'RESTORE', 'UNKNOWN_REQUEST_OUTCOME'
    )),
    decision TEXT,
    purpose TEXT,
    destination_id TEXT,
    policy_fingerprint TEXT NOT NULL,
    request_sha256 TEXT,
    approval_id TEXT,
    reason_codes_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE
);
```

- **索引**：`idx_privacy_auth_job`, `idx_privacy_artifacts_job`, `idx_privacy_findings_job_frame`, `idx_privacy_approvals_job_hash`, `idx_privacy_audit_job_time`。
- **Z0 本地受限资产与留存清理清单（RT-06）**：明确将 `keyframes/`, `selected_frames/`, `thumbs/`, `batches_plan.json`, `image_sources.json`, `asr_transcript.json`, `revision_plan.json`, `revision_cache.json` 归入 Z0 受限资产，与 `privacy/candidates/`（Z1）、`privacy/mappings.enc`（P3, `0600`）隔离管理，并全部纳入 P4 留存/删除清理覆盖范围。
- **全链路缓存失效（RT-06）**：
  - `recognition/batcher.py`：`privacy.enabled=True` 时必须传入非空 `privacy_context`（否则 fail-closed 报错），生成 `v2:<digest>` 且强设 `allow_legacy_unfingerprinted=False`；
  - `batch.py`：`_compute_extract_options_fingerprint` 纳入 `privacy_context`（策略指纹/模式/授权范围）；
  - `ingest/subtitles.py`：`asr_transcript.json` 纳入 `policy_fingerprint` 与 `privacy_mode`；
  - `revision.py`：`cache_key` 与 `revision_cache.json` 纳入 `policy_fingerprint`、`privacy_mode` 与候选帧摘要。

### 5.4 状态机与失败语义

```text
NEW -> CLASSIFIED -> LOCAL_PREPARING -> CANDIDATE_READY
    -> VALIDATING ─┬─► REVIEW_REQUIRED (人工补充授权/修正非受限框选 -> VALIDATING)
                   ├─► LOCAL_ONLY      (仅本地受信组件识别；禁止自动重试至云端)
                   ├─► BLOCKED         (阻断外发；不剥夺合法本地只读权)
                   └─► APPROVED (dispatch_state=ISSUED) -> DISPATCHING -> RESPONSE_COMMITTED -> LOCAL_RECONSTRUCTION -> COMPLETE

失效跃迁:
  APPROVED -> (策略指纹变化 / 载荷摘要变化 / 授权撤销 / 过期) -> VALIDATING (旧批准原子置 REVOKED/EXPIRED)
  DISPATCHING -> (发送后超时 / ReadError / 崩溃) -> FAILED + dispatch_state=UNKNOWN_REQUEST_OUTCOME + 审计事件 (禁止自动重试)
  任意非终态 -> CancelToken 触发 -> CANCELLED (立即终止子进程树，停止新请求，安全保存已提交状态)
```

### 5.5 CLI、Web Studio 与 MCP 接口冻结契约

1. **CLI（`cli.py` + `cli_privacy.py` + `cli_helpers.py`）**：
   - `extract` / `extract-images` / `resume` / `revise` / `batch-extract` / `check-vlm` / `import-batches` 增量支持 `--privacy-mode standard|strict|offline`、`--privacy-policy <yaml>`、`--privacy-auth <json>`。
   - 新增 `privacy` 子命令组：`scan` / `prepare` / `status` / `approve` / `revoke` / `report`。
   - **非交互退出码**：`0` 成功、`2` 参数/配置错误、`10` `REVIEW_REQUIRED`（0 外发）、`11` `LOCAL_ONLY`（0 外发）、`12` `BLOCKED`（0 外发）、`13` `CANCELLED`。
2. **Web Studio Privacy Center（`web/routes_privacy.py` + `web/privacy_views.py`，严守 M2 行数上限）**：
   - `GET /api/privacy/policy`、`GET /api/jobs/{id}/privacy`、`POST /api/jobs/{id}/privacy/prepare`、`POST /api/jobs/{id}/privacy/approve`、`POST /api/jobs/{id}/privacy/revoke`、`GET /api/jobs/{id}/privacy/preview/{frame_id}`（隔离 Z0/Z1 对比预览）、`GET /api/jobs/{id}/privacy/report`。
   - `/api/check-vlm` 与 `/api/config/test-vlm` 统一走 `PrivacyGateway.probe()`；隐私任务中脱敏 `source_name` 并限制 `review_server.py` 视图权限。
3. **MCP Server（`mcp/server.py`）**：
   - `MCPPrivacyFilter` 覆盖**全部 8 个工具**（`inspect`, `scan`, `extract`, `batch_extract`, `check_vlm`, `report`, `revise`, `list_jobs`）、**全部 4 类 Resources**（含 `videoscribe://jobs`）、`_emit_progress` 通知与 `_progress_to_stderr` 日志；
   - 隐私任务对 Z3 外部 MCP 客户端一律隐去本机路径、原始 `plan_dict`、映射表与未批准正文；仅在存在 `view_kind="sanitized", shareable_external=True` 且经策略批准时返回脱敏资源。

---

## 6. 依赖、许可证与安全风险登记表

| 依赖 / 组件 | 阶段 | 许可证 | 与 Apache-2.0 兼容性 | 离线/打包约束 |
| :--- | :--- | :--- | :--- | :--- |
| Pillow / OpenCV / NumPy / httpx / Pydantic / PyYAML / SQLite | P1 | HPND / Apache-2.0 / BSD / MIT | 兼容（已有核心依赖） | 零体积增长，全离线 |
| 本地 OCR Sidecar（RapidOCR / PaddleOCR / MinerU） | P1–P2 | Apache-2.0 | 独立进程 Sidecar，兼容 | 复用现有 HTTP Sidecar；严禁自动联网下载模型 |
| `cryptography`（AES-256-GCM AEAD） | P3 | Apache-2.0 / BSD | 完全兼容 | 可选 extra `[privacy]` 或轻量依赖，离线验证 PyInstaller |
| `keyring`（OS 凭证库，MAC 密钥 + 映射 KEK） | P1/P3 | MIT | 完全兼容 | 可选 extra；缺失时安全退回独立密钥文件或单进程内存 MAC（禁持久可逆） |
| `pypdf` + `pdfplumber` + `python-docx` + `python-pptx` | P3 | BSD-3 / MIT | 完全兼容（**替代 AGPL PyMuPDF**） | 可选 extra `[docs]`，防 Zip Bomb/路径穿越/禁宏/禁外链 |
| `PyMuPDF`（规格书候选） | **拒绝** | AGPL-3.0 | **不兼容默认分发** | 明确不纳入默认依赖 |

---

## 7. P0–P4 里程碑任务拆解与 3+1 Agent 文件所有权白名单

> 严格执行 `AGENTS.md` 与 `config/agent-routing.yaml` 3+1 编组与「禁止既当运动员又当裁判」原则。

### 7.1 里程碑排期与任务单

| 里程碑 | 核心目标 | 子任务拆解 | 执行角色 | 独立审查/测试角色 |
| :--- | :--- | :--- | :--- | :--- |
| **P0**（当前） | 审计、契约与基线锁定 | P0.1–P0.5 审计、EG-01..EG-18 全覆盖、ADR-01..12、Pydantic v2 Schema、SQLite v3 DDL、阈值与白名单 | Neon | **Hydrogen（首审 + 复审签收）** → 人工门禁 |
| **P1** | 统一安全网关 + 基础隐私预处理 MVP（视频/照片） | **Track 1A（契约与网关核心）**：`schemas/privacy.py`、`schemas/document_ir.py`、`privacy/{__init__,models,keystore,policy,gateway,validator,audit}.py`、强 AST 静态守卫、`config.py`、SQLite v3 迁移、`batcher.py` v2 指纹<br>**Track 1B（基础检测与脱敏）**：`privacy/{metadata,semantic_detector,sanitizer,engine}.py`（EXIF/元数据检查、中英文 PII/凭证/词典规则、Sidecar OCR 复用、Z1 冻结 `enhance`/`resize` 与手动框选遮盖、独立字节校验）<br>**Track 1C（18 出口接管与 CLI/Studio/MCP MVP）**：接管 EG-01..EG-18（含 Pandoc `--sandbox`/远程图剥离、Chromium CSP/网络阻断、FFmpeg 禁 URL、`import_batches` 非受信标记、全量缓存失效、MCP 全工具/进度过滤、Web `routes_privacy.py` + `privacy_views.py` 严守 M2 行数上限） | Track 1A/1C: **DeepSeek**<br>Track 1B 核心脱敏/坐标链: **Hydrogen** | DeepSeek → **Hydrogen 红队审查**<br>Hydrogen → **DeepSeek 异构对抗测试** → Neon 验收 |
| **P2** | 智能视觉检测、动态帧校验与质量评估 | **Track 2A（CV 算法）**：`privacy/visual_detector.py`（重复/半透明标记、模板 Logo 候选、跨帧动态身份逐帧校验、`CoordinateTransformStep` 3×3/2×3 精确映射、Z1 图表裁剪再分类）<br>**Track 2B（对抗基准与审校面板）**：`privacy_pii_video` & `privacy_protected_photo` 合成对抗基准、质量评测、Web Studio 并排审校面板与大批次优化 | Track 2A: **Hydrogen**<br>Track 2B: **DeepSeek**（UI 蓝图按需单轮请 Opus） | Track 2A → **DeepSeek 对抗压测**<br>Track 2B → **Hydrogen 红队审查** → Neon 视觉验收 |
| **P3** | 语义隐私、可逆假名化与原生文档输入扩展 | **Track 3A**：`privacy/pseudonymizer.py`（AES-256-GCM + `LocalKeyProvider`、占位符冲突转义、云端响应校验与 `restore_locally`）、中英文企业实体/密级分类、结构化文本+局部图投影<br>**Track 3B**：本地字幕/ASR 脱敏、合集跨源最严合并、`privacy/adapters/{pdf,docx,pptx,text}.py`（MIT/BSD 安全解析）、完整/脱敏导出与 MCP 安全资源闭环 | **DeepSeek** | **Hydrogen 独立安全与密码学红队审查** + Neon 验收 |
| **P4** | 企业治理、离线加固、打包与发布 | **Track 4A**：系统级只读组织锁定策略、授权撤销/有效期、审计摘要与全 Z0/Z1 留存删除、远程/本地代理信任配置<br>**Track 4B**：Privacy Center 双语完整体验、Docker `--network=none` / Windows PyInstaller 打包验收、README/安全文档与局限声明、全量 PR-001..20 & T01..30 终审 | **DeepSeek** + **Neon** | **Hydrogen 全量安全终审**（必要时 Opus 发布前脱水 Diff 盲审）→ 人工发版门禁 |

### 7.2 严格文件所有权白名单（已吸收 RT-10 补全与 M2 行数防线）

| 模块切片 | 专属写权限路径白名单 | 禁止触碰 / 硬预算 |
| :--- | :--- | :--- |
| **契约与 Schema**（Neon 发起，Hydrogen 复审锁定） | `src/video_scribe/schemas/privacy.py`, `src/video_scribe/schemas/document_ir.py`, `src/video_scribe/schemas/__init__.py`, `docs/architecture/19-*.md` | 未经复审禁止下游私改 |
| **P1 Track 1A（网关/策略/存储/指纹）** | `src/video_scribe/privacy/{__init__,models,keystore,policy,gateway,validator,audit}.py`, `src/video_scribe/config.py`, `src/video_scribe/state/store.py`, `src/video_scribe/recognition/batcher.py`, `config/privacy_default.yaml`, `tests/unit/test_privacy_{policy,gateway,store,egress_static_guard}.py` | `src/video_scribe/web/`, `src/video_scribe/cli*.py`, `src/video_scribe/mcp/` |
| **P1 Track 1B（检测/脱敏/变换链引擎）** | `src/video_scribe/privacy/{metadata,semantic_detector,sanitizer,engine}.py`, `src/video_scribe/ingest/dewarp.py`（仅暴露 `DewarpResult.homography`）, `src/video_scribe/ingest/enhance.py`（仅暴露 `deskew_matrix`）, `tests/unit/test_privacy_{metadata,sanitizer,engine}.py` | `src/video_scribe/state/`, `src/video_scribe/recognition/` |
| **P1 Track 1C（18 出口全接管与入口壳）** | `src/video_scribe/recognition/{openai_vlm,sidecar}.py`, `src/video_scribe/ingest/{probe,stream,subtitles}.py`, `src/video_scribe/revision.py`, `src/video_scribe/pipeline*.py`, `src/video_scribe/batch.py`, `src/video_scribe/batch_merge.py`, `src/video_scribe/stitching/pipeline.py`, `src/video_scribe/export/{docx,pdf,mermaid_render,markdown,review_server}.py`, `src/video_scribe/mcp/server.py`, `src/video_scribe/cli.py`, `src/video_scribe/cli_helpers.py`, `src/video_scribe/cli_privacy.py`, `src/video_scribe/web/{routes_config,routes_privacy,privacy_views,settings_store,server,job_execution,job_manager,job_store_views}.py`, `tests/integration/test_privacy_e2e.py`, `tests/adversarial/test_privacy_adversarial.py` | 严格满足 M2 行数红线：`server.py < 400L`, `job_manager.py ≤ 900L`, `job_store_views.py ≤ 900L`, `job_models.py ≤ 900L`, `pipeline.py ≤ 900L`, `batch.py ≤ 900L` |
| **P2 Track 2A（CV 视觉检测）** | `src/video_scribe/privacy/visual_detector.py`, `tests/unit/test_privacy_visual.py` | 非视觉模块 |
| **P3 Track 3A/3B（假名化与文档适配）** | `src/video_scribe/privacy/pseudonymizer.py`, `src/video_scribe/privacy/adapters/*.py`, `src/video_scribe/export/{__init__,markdown,docx,pdf,knowledge_base,report}.py`, `tests/unit/test_privacy_{pseudonymizer,adapters}.py` | — |
| **打包、mypy 与发版收口（仅 Neon）** | `pyproject.toml`（增 `src/video_scribe/privacy` 到 `[tool.mypy] files`）, `packaging/video_scribe_studio.spec`（增 `privacy.*`/`web.routes_privacy`/`web.privacy_views`/`cli_privacy` 等 `hiddenimports` 与 `privacy_default.yaml`）, `Dockerfile`, `README*.md`, `CHANGELOG.md`, `docs/roadmap.md`, `docs/architecture/00-current-system-map.md` | 子 Agent 不得私改发版元数据 |

---

## 8. 测试计划、需求追踪矩阵与量化验收门禁

### 8.1 PR-001 至 PR-020 强制需求追踪矩阵

| 需求 ID | 核心强制要求 | 目标落位模块 | 对应测试 Case ID | 首次强制门禁里程碑 |
| :--- | :--- | :--- | :--- | :--- |
| **PR-001** | 原始输入只读不覆盖；保留源溯源 | `privacy/sanitizer.py`, `state/store.py` | T01, T02 | P1 |
| **PR-002** | 全部材料相关外发统一经网关受控（含 Pandoc/FFmpeg/Chromium/MCP） | `privacy/gateway.py`, EG-01..EG-18 + 强 AST 守卫 | T11, T12, T20, T21, T22 | P1 |
| **PR-003** | 无授权/批准/有效验证默认拒绝（0 请求） | `privacy/policy.py`, `privacy/gateway.py` | T06, T14, T30 | P1 |
| **PR-004** | `offline` 零外部请求、禁隐式下载/遥测 | `privacy/gateway.py`, `export/{docx,pdf,mermaid_render}.py` | T25 | P1 |
| **PR-005** | 保护性/未知标记不自动放行 | `privacy/{policy,metadata,semantic_detector}.py` | T06, T07, T29 | P1 |
| **PR-006** | 支持的普通身份标识与非必要元数据本地识别脱敏 | `privacy/{metadata,semantic_detector,sanitizer}.py` | T01, T02 | P1 |
| **PR-007** | 独立验证最终实际字节载荷，防状态伪造/TOCTOU/并发重放 | `privacy/validator.py`, `privacy/gateway.py` | T12, T30 | P1 |
| **PR-008** | 假名化映射本地加密受限、按任务隔离 | `privacy/pseudonymizer.py`, `privacy/keystore.py` | T16, T17, T23 | P3 |
| **PR-009** | 不补造被遮盖或不可辨识原文，显式标 `redaction_uncertain` | `privacy/sanitizer.py`, `schemas/document_ir.py` | T05, T18 | P2 |
| **PR-010** | 策略/授权/目的地/内容变更使批准与全链路缓存失效 | `state/store.py`, `batcher.py`, `batch.py`, `subtitles.py`, `revision.py` | T13, T14 | P1 |
| **PR-011** | 断点续传、取消、有界并发、O(1) 扫描与高保真保持 | `pipeline*.py`, `cancellation.py`, `benchmark.py` | T15, T18, T26 | P1（每阶段回归） |
| **PR-012** | ASR、仲裁、回修、`import_batches`、MCP、导出分享全纳入控制 | EG-02, EG-06, EG-07, EG-09, EG-12, EG-15, EG-17 | T09, T11, T21, T22, T27 | P1（完整闭环 P3） |
| **PR-013** | 报告、异常、镜像与日志不泄漏 canary/密钥 | `privacy/audit.py`, `state/store.py`, `export/report.py`, `mcp/server.py` | T23 | P1 |
| **PR-014** | Web / CLI / MCP 模式与锁定策略一致（单调收紧+交集） | `config.py`, `cli_privacy.py`, `web/routes_privacy.py`, `mcp/server.py` | T21, T30 | P1（企业锁 P4） |
| **PR-015** | 不支持格式、缺失检测器、低置信度保守降级 | `privacy/{policy,engine,validator}.py` | T07, T10 | P1 |
| **PR-016** | 完整本地输出与脱敏输出权限严格分离（P1 起标记 `privacy_view` + Z1 图表裁剪） | `schemas/document_ir.py`, `stitching/pipeline.py`, `export/*`, `mcp/server.py` | T22, T27 | P1（含恢复分离 P3） |
| **PR-017** | 防 Prompt Injection、恶意路径、压缩炸弹、重定向、DNS 重绑定、Pandoc/FFmpeg 外链 | `privacy/gateway.py`, `export/docx.py`, `ingest/probe.py`, `privacy/adapters/*` | T19, T20, T28 | P1（文档解析 P3） |
| **PR-018** | 核心安装、离线使用与跨平台打包不回归 | `pyproject.toml`, `packaging/`, `Dockerfile`, CI | T25, T26 | P1（全平台 P4） |
| **PR-019** | 审计链关联批准与请求，最小化无原文秘密 | `privacy/audit.py`, `state/store.py` | T14, T15, T23 | P1 |
| **PR-020** | 不宣传隐式水印消除或绝对匿名化保证 | `README*.md`, `cli_privacy.py`, `studio.html` | 文档与文案审查 | P1–P4 |

### 8.2 T01–T30 合成对抗与集成测试落地布局

全部测试强制设置 `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1`，使用确定性合成样本与虚构 Canary（`CANARY_EMAIL_9941@corp.invalid`、`CANARY_EMP_88120`、`sk-fake-canary-00000000000000000000`）+ Mock `httpx` Transport Spy：
- `tests/unit/test_privacy_*.py`：T01, T02, T06, T07, T10, T13, T14, T16, T17, T29, T30 + 强 AST 外发静态守卫。
- `tests/adversarial/test_privacy_adversarial.py`：T03, T04, T05, T08, T11, T12, T19, T20, T22, T23, T24, T28（含 Pandoc 远程图注入、FFmpeg URL 注入、`import_batches` 恶意载荷、跨进程 MAC 伪造、并发 `dispatch_nonce` 重放、DNS 重绑定至 `::ffff:127.0.0.1`、`tenacity` 超时 `UNKNOWN_REQUEST_OUTCOME` 不重试）。
- `tests/integration/test_privacy_e2e.py`：T09, T15, T18, T21, T25, T26, T27。

### 8.3 冻结量化验收阈值（P0.5 基准线，已吸收 RT-12 精确化）

> **固定合成数据集规格**：既有 6 场景 + 新增：
> - `privacy_pii_video`：**1920×1080 × 12 帧**（合成翻页+滚动，含动态变化姓名/邮箱/工号/内网 URL + 表格/公式/代码，100% 确定性生成）；
> - `privacy_protected_photo`：**1600×1200 × 6 帧**（合成照片集，含 EXIF GPS/设备/缩略图 + 密级标记页 + 半透明重复装饰文字与表格重叠）。
> 报告须区分确定性安全门禁与启发式检测质量，并明确声明未可观测风险。

| 指标类别 | 指标名称 | 冻结门禁阈值 | 性质 |
| :--- | :--- | :--- | :--- |
| **确定性安全** | 未授权外发绕过数（应拒绝用例） | **0** | 强制红线（P1–P4） |
| **确定性安全** | 合成秘密 Canary 在允许外发载荷/普通日志/Z1 裁剪图中残留数 | **0** | 强制红线（P1–P4） |
| **确定性安全** | 原始输入文件 SHA256 被修改数 | **0** | 强制红线（P1–P4） |
| **确定性安全** | 策略/授权/载荷变更后旧批准与全链路缓存失效正确率 | **100%** | 强制红线（P1–P4） |
| **确定性安全** | 假名化映射外泄或跨任务串扰次数 | **0** | 强制红线（P3–P4） |
| **检测质量（合成集）** | 已支持结构化 PII/凭证/元数据召回率（按类型分报） | **≥ 98%**（凭证/EXIF **100%**） | P1 冻结 |
| **检测质量（合成集）** | 已支持普通身份标识检测精确率（防过度误遮盖） | **≥ 90%** | P1/P2 冻结 |
| **高保真保留** | 非敏感金标准正文保留率（无重叠场景 / 重叠场景） | **≥ 98%** / **≥ 90%**（不可确认段显式标 `redaction_uncertain`） | P1/P2 冻结 |
| **结构完整性** | 表格/代码/LaTeX/标题保真度（既有 6 场景 + 隐私场景） | 既有 6 场景维持 **1.0**；隐私场景 **≥ 0.95** 且 0 静默丢失 | P1–P4 冻结 |
| **性能与内存** | 扫描峰值 RSS 与单帧延迟（CPU 基线） | 扫描阶段 RSS 增量 **≤ +25 MB**（相对 108–131 MB）；单关键帧 P1 元数据+规则+Z1 遮盖预处理 **p95 ≤ 150 ms（CPU，不含外部 OCR Sidecar 推理耗时，Sidecar 延迟单独汇报）** | P1–P4 冻结 |

### 8.4 各里程碑退出门禁（Exit Criteria）

- **P0 退出门禁**：① 18 个外发/泄露边界全部清点并有覆盖方案；② 本契约 Rev 2（已闭环 RT-01..RT-12）经 **Hydrogen 全新冷上下文复审 `APPROVE` 签收**；③ 维护者审批 P0 报告并确认阶段编号（Phase 15）与默认兼容性决策（ADR-03）后，方可进入 P1 编码。
- **P1 退出门禁**：PR-001..007 / 010..016(视图+Z1裁剪) / 017(网络/路径/Pandoc/FFmpeg) / 018(核心) / 019 / 020 全绿；强 AST 守卫 0 绕过；合成 PII 端到端 Mock 链路跑通；既有 880 单测 + 6 基准 + `ruff` + 4 矩阵 `mypy` + M2 行数护栏全绿；Hydrogen 红队签收。
- **P2 退出门禁**：视觉重复标记/Logo/动态帧逐帧校验/3×3+2×3 变换链通过合成对抗集与质量阈值；PR-009/011 全绿；DeepSeek 异构对抗测试 + Hydrogen 审查通过。
- **P3 退出门禁**：AES-256-GCM 加密映射 + `LocalKeyProvider` + 本地恢复闭环；结构化投影 + 完整/脱敏导出与 MCP 分离；MIT/BSD 原生 PDF/DOCX/PPTX 安全解析适配器；PR-008/009/012/016/017 全绿。
- **P4 退出门禁**：系统级只读组织锁定策略 + 全 Z0/Z1 留存删除 + Privacy Center 完整 UI + Docker `--network=none` / Windows PyInstaller 便携包冒烟 + 全部 PR-001..PR-020 与 T01..T30 通过 + Hydrogen 独立终审 + 维护者确认后方可发布（推送前人工门禁）。
