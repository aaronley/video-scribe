# Video-Scribe 长期可维护性深度架构审计报告

> **跟踪状态**：已归档至 docs/governance/，用于驱动 Phase 14 长期可维护性优化与架构收敛。
> **审计模式**：严格只读静态审计（未修改仓库任何文件）
> **基线版本**：`v0.4.0`（`HEAD` = `389272a`，`src/video_scribe` 55 文件 / 44,092 行，`tests/` 46 文件 / 28,422 行，`docs/architecture` 14 份契约 / 3,124 行）
> **评估视角**：12–24 个月高密度多 Agent 持续演进 + 10x 输入规模压力

---

## 1. 总评结论

- **长期可维护性综合评级：`B-`（内核扎实、外壳开始发胖）**
  - **一句话定性**：核心流水线（流式 FFmpeg 扫描、Pydantic v2 JSON IR、三级确定性拼接、跨端安全护栏与测试覆盖）工程质量处于高水位，但在历经 13 个 Phase 快速叠加后，**适配层与交互层已演化出严重的单文件膨胀（God Files）、多入口配置/预设双轨漂移，以及缺乏协作式取消与 SQLite Schema 演进机制的结构债务**；若不先做接口收敛就继续叠加新特性，未来 6–12 个月改造成本将呈非线性攀升。

### 最值得保留的 3 个结构性优势

1. **清晰的 Pydantic v2 JSON IR 与三层解耦内核**：
   - [document_ir.py](../../src/video_scribe/schemas/document_ir.py#L12-L159) 定义了强类型的 `DocumentBlock`、`NormBBox`（带 `from_raw` 安全裁剪）、`ProvenanceRef`、`BatchRecognitionResult`、`MergedDocument`，贯穿识别、拼接（[aligner.py](../../src/video_scribe/stitching/aligner.py#L130-L246)）、修订（[revision.py](../../src/video_scribe/revision.py)）与 5 种导出器（[export/__init__.py](../../src/video_scribe/export/__init__.py#L43-L175)），实现了「一次识别、零 VLM 成本反复离线复导与按块回修」。
2. **克制的零重型依赖策略与强安全防线**：
   - 核心依赖仅 13 个包（[pyproject.toml](../../pyproject.toml#L40-L54)），无 Node.js / Playwright / PyTorch 重型依赖；FFmpeg 扫描采用独立 `stderr` 排空线程防止 Windows 管道死锁（[stream.py](../../src/video_scribe/ingest/stream.py#L61-L86)）；Web/MCP 均具备严密的 `X-VS-Token` + `Origin` + `Host` 校验、路径穿越拦截、符号目标映射与密钥脱敏。
3. **高密度的边界与对抗测试资产**：
   - 测试与源码行数比达 **0.64:1**（28,422 / 44,092 行），涵盖合成录屏零 API 回归（[benchmark.py](../../src/video_scribe/benchmark.py)）、多 Phase 异构对抗测试（`tests/adversarial/`）以及真实的无头 Edge/Chrome DOM 与 `%PDF-` 实盘冒烟。

### 最危险的 3 个长期结构隐患

1. **外壳上帝文件化 + 无静态检查的超大型单文件前端**（[server.py](../../src/video_scribe/web/server.py) 4,683 行、[studio.html](../../src/video_scribe/web/templates/studio.html) 4,539 行、[inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html) 3,280 行）：
   - 仅 `server.py` 中的 `_build_handler_class()` 嵌套闭包就达 **1,309 行**（[server.py](../../src/video_scribe/web/server.py#L3361-L4669)）；上述 3 个文件加 [pipeline.py](../../src/video_scribe/pipeline.py)（2,450 行）与 [cli.py](../../src/video_scribe/cli.py)（2,044 行）占了整个 `src/` 体积的 **38.5%**。前端 7,819 行内联 JS/CSS 没有任何 Lint 或类型检查，Phase 13 已接连出现 `f.id` `ReferenceError`、`hasComposeMaterial` 状态误判、重复 CSS 规则等静默缺陷——6–12 个月后任何 AI 会话单次修改都极易超出注意力窗口引发隐式回归。
2. **多入口配置与预设双轨漂移（`studio.env` 孤岛 + `STUDIO_PRESETS` 与 `PROVIDER_PRESETS` 割裂）**：
   - Web Studio 维护了一套 22 项的 `STUDIO_PRESETS`（[settings_store.py](../../src/video_scribe/web/settings_store.py#L62-L317)）并将用户密钥与目录持久化至 `studio_settings.json` + `studio.env`；但 [config.py](../../src/video_scribe/config.py#L29-L90) 的 `PROVIDER_PRESETS` 仅有 6 项，且 `load_config()` 只读工作目录 `.env`（[config.py](../../src/video_scribe/config.py#L229-L230)）。直接后果：**小白在 Web Studio 配好 API Key 后一键安装 MCP（`mcp/installer.py` 不嵌 Key），`video-scribe mcp` 与 CLI 运行时根本读不到 `studio.env` 里的密钥！**
3. **运行态缺乏协作式取消令牌（Cancellation Token）与 SQLite Schema 版本迁移机制**：
   - `StudioJobManager.pause_job()` / `cancel_job()` / `stop(timeout=5.0)`（[server.py](../../src/video_scribe/web/server.py#L510-L544)、[L2507-L2558](../../src/video_scribe/web/server.py#L2507-L2558)）只能拦截尚未出队的 `queued` 任务，**无法中断正在执行中的 FFmpeg 扫描、VLM 批次或 Chromium 渲染**；且单线程 FIFO `_worker_loop`（[server.py](../../src/video_scribe/web/server.py#L1991-L2030)）在长任务期间完全饿死后续请求。同时 SQLite 表结构无 `PRAGMA user_version` / 迁移器（[store.py](../../src/video_scribe/state/store.py#L18-L49)），一旦 IR 发生破坏性演进，历史 `state.db` 会直接触发 `StateStoreError`。

---

## 2. 仓库画像、热点与契约漂移扫描

### 2.1 模块分层全景图

| 层级 | 核心目录 / 文件 | 代码规模 | 核心职责与现状边界 |
| :--- | :--- | :---: | :--- |
| **契约与配置层** | `schemas/` (4), `config.py` | ~820 行 | Pydantic v2 IR/视频/导出/流水线契约；`PROVIDER_PRESETS` 与 Web 层 `STUDIO_PRESETS` 已分裂 |
| **采集与 CV 扫描层** | `ingest/` (10 文件) | ~3,900 行 | FFmpeg 流式灰度扫描、自动 ROI、翻页/滚动判定、图片序列/HEIC/连拍去重/透视纠偏/屏摄增强、字幕/ASR |
| **识别与批处理层** | `recognition/` (5 文件) | ~3,700 行 | OpenAI 兼容 VLM 异步批处理、预算控制、本地 GPU 适配、离线 OCR Sidecar（`sidecar.py` 1,742 行） |
| **缝合与校验层** | `stitching/` (5 文件) | ~1,400 行 | 后缀-前缀去重、跨页断裂/长表自愈、标题层级归一化、LaTeX/阅读顺序静态校验（结构最干净的一层） |
| **状态与编排层** | `state/store.py`, `pipeline.py`, `batch.py`, `revision.py` | ~5,523 行 | SQLite + JSON 镜像持久化、全链路编排、多源合集批处理、审阅回修级联重建 |
| **导出与离线报告层** | `export/` (7 Python + `inspection_report.html`) | ~7,500 行 | MD/DOCX/PDF/Obsidian/Notion 导出、离线 Mermaid 渲染、离线抽检报告与独立 `review_server.py` |
| **交互与外部入口层** | `web/` (4), `mcp/` (3), `cli.py` | ~15,700 行 | **占总源码 35.6%**；Web Studio v3 服务端+前端、配置存储、桌面快捷方式启动器、MCP Server+安装器、Typer CLI |
| **打包与交付层** | `packaging/` (2), `scripts/` (2), `Dockerfile` | ~300 行 | PyInstaller 6 Windows 便携包、双平台双击脚本、Docker 多阶段镜像 |

### 2.2 变更与复杂度热点 Top 10（结合体积 + 近 50 次 `git log` 共变分析）

| 排名 | 文件 | 行数 | 近 50 次提交频次 | 最长函数 / 复杂度特征 | 主要共变文件簇 |
| :---: | :--- | :---: | :---: | :--- | :--- |
| 1 | [src/video_scribe/web/server.py](../../src/video_scribe/web/server.py) | **4,683** | 5（近 2 Phase 激增） | `_build_handler_class` (**1,309L**), `do_POST` (427L), `_handle_get_or_head` (396L), `submit` (268L) | `studio.html`, `settings_store.py`, `pipeline.py` |
| 2 | [src/video_scribe/web/templates/studio.html](../../src/video_scribe/web/templates/studio.html) | **4,539** | 5 | 单文件混排 CSS + HTML + 双语字典 + 全量 vanilla JS（无任何 Lint/类型检查） | `web/server.py`, `settings_store.py` |
| 3 | [src/video_scribe/export/templates/inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html) | **3,280** | 12 | 单文件离线抽检工作台（与 `studio.html` 存在两套独立 UI/i18n/CSS 体系） | `export/report.py`, `cli.py`, `README.md` |
| 4 | [src/video_scribe/pipeline.py](../../src/video_scribe/pipeline.py) | **2,450** | **14** | `extract_from_scan` (222L)；集视频/照片/恢复/导入/选帧/回修/复导于一类 | `cli.py`（共变 **11 次**）, `docs/roadmap.md`（9 次） |
| 5 | [src/video_scribe/cli.py](../../src/video_scribe/cli.py) | **2,044** | **17** | `revise_command` (306L), `batch_extract_command` (206L)；含 **20 处** `except Exception` | `pipeline.py`（11 次）, `config.py`（6 次） |
| 6 | [src/video_scribe/recognition/sidecar.py](../../src/video_scribe/recognition/sidecar.py) | **1,742** | 2 | 融合 HTTP 客户端 + MinerU/PaddleOCR-VL 多协议适配器 + HTML 跨行跨列表格解析 | `config.py`, `pipeline.py` |
| 7 | [src/video_scribe/mcp/server.py](../../src/video_scribe/mcp/server.py) | **1,716** | 3 | `_build_tool_definitions` (287L)；手写 JSON-RPC 帧协议 + 8 工具 Schema + Resources | `mcp/installer.py`, `cli.py` |
| 8 | [src/video_scribe/web/settings_store.py](../../src/video_scribe/web/settings_store.py) | **1,701** | 4 | `diagnose_vlm_connection` (254L)；杂糅预设表、`.env` 存储、Win32 盘符探针与 VLM 诊断 | `web/server.py`, `studio.html` |
| 9 | [src/video_scribe/batch.py](../../src/video_scribe/batch.py) | **1,435** | 4 | `run_batch_collection` (**446L**), `merge_collection_documents` (320L) | `pipeline.py`, `cli.py` |
| 10 | [src/video_scribe/export/docx.py](../../src/video_scribe/export/docx.py) | **1,353** | 8 | Pandoc OMML 管线 + `python-docx` 回退双引擎 + 样式后处理 | `export/__init__.py`, `export/markdown.py` |

### 2.3 文档契约与实现一致性抽查

1. **`studio.env` 运行时读取断层（契约与实现矛盾）**：
   - Phase 13 蓝图与 [14-phase13-studio-v3-export-mcp-contract.md](../../docs/architecture/14-phase13-studio-v3-export-mcp-contract.md#L97) 约定 MCP 配置不嵌 API Key、由服务端运行时从本地配置读取；但实际 [config.py](../../src/video_scribe/config.py#L229) 仅从当前目录 `.env` 加载，[mcp/server.py](../../src/video_scribe/mcp/server.py) 未接入 `StudioSettingsStore`，导致 Web Studio 写入 `studio.env` 的密钥对 MCP / CLI 不可见。
2. **双轨 HTTP 审阅服务历史包袱**：
   - [docs/architecture/08-live-review-sync-contract.md](../../docs/architecture/08-live-review-sync-contract.md) 定义的独立 `ReviewSyncServer`（[review_server.py](../../src/video_scribe/export/review_server.py#L420-L775)）与 Phase 12/13 集成进 `WebStudioServer` 的 `/api/jobs/{id}/review` + `/report-status` 并存，形成两套独立的回环 HTTP/CSRF/注入管线。
3. **契约文档状态与现状滞后**：
   - [14-phase13-studio-v3-export-mcp-contract.md](../../docs/architecture/14-phase13-studio-v3-export-mcp-contract.md#L3) 顶部状态仍标注 `Rev 2 → Pending Hydrogen Contract Re-Check`（实际已在 `v0.4.0` 发布）；[02-ir-schema-contract.md](../../docs/architecture/02-ir-schema-contract.md#L12-L15) 未同步 `JobStatus.AWAITING_PICK`/`CANCELLED` 与 `ExportFormat.PDF`/`OBSIDIAN`/`NOTION`；[ci.yml](../../.github/workflows/ci.yml#L73) 仅执行 `ruff check src tests`，漏掉了 [AGENTS.md](../../AGENTS.md) 和 README 中要求的 `packaging/`。

---

## 3. 八维量化评估（1–5 分制）

### 汇总评分表

| 维度 | 评分 | 核心定性 |
| :--- | :---: | :--- |
| 1. 架构边界与多入口一致性 | **2.5 / 5** | 内核独立，但 CLI / Web / MCP 三入口参数、配置存储与预设已明显分叉 |
| 2. 状态管理、JSON IR 与数据契约 | **3.5 / 5** | JSON IR 是优秀 SSOT，但 SQLite 无版本迁移、缓存键过窄且多 JSON 副本文档分散 |
| 3. 变更护栏与验证闭环 | **3.5 / 5** | 单元测试与对抗测试扎实，但缺失静态类型检查、JS 语法检查与打包路径 CI 验证 |
| 4. 复杂度热点与多 Phase 技术负债 | **2.0 / 5** | `web/server.py`、`studio.html`、`pipeline.py`、`cli.py`、`batch.py` 出现显著上帝化膨胀 |
| 5. 依赖健康、外部二进制与跨平台可复现性 | **3.5 / 5** | 零重型依赖、安全原子写与 Windows 路径处理优良，但 PyInstaller 隐式依赖与非 C 盘配置孤岛存隐忧 |
| 6. 可观测性、子进程治理与排障成本 | **3.0 / 5** | FFmpeg 管道排空和离线排障报告优秀，但缺协作式取消、结构化日志与细粒度错误码分类 |
| 7. 认知负荷与多 Agent 可交接性 | **2.5 / 5** | `AGENTS.md` 治理严格，但 14 份历史 Phase 契约 + 4.5k 行单体文件推高新会话理解成本 |
| 8. 架构级性能与可扩展性 | **3.0 / 5** | 视频 Pass-1 扫描严格 $O(1)$ 内存，但 4K/多图落盘 PNG、单进程 Chromium 渲染与单线程 Web 队列在 10x 规模会触顶 |

---

### 逐项诊断与代码证据

#### 1. 架构边界与多入口一致性 — `2.5 / 5`
- **优点**：核心处理逻辑位于 `VideoScribePipeline`（[pipeline.py](../../src/video_scribe/pipeline.py)），未反向依赖 `typer` 或 `http.server`。
- **多入口分叉证据**：
  1. **Provider 预设分裂**：[config.py](../../src/video_scribe/config.py#L20-L90) 仅允许 6 个 `ProviderName`，而 [settings_store.py](../../src/video_scribe/web/settings_store.py#L62-L317) 独立维护 22 个 `STUDIO_PRESETS`（含 17 个云端预设）。在 CLI 或 MCP 中无法使用 `qwen` / `zhipu` / `opencode_zen` 等预设名。
  2. **配置持久化孤岛**：[server.py](../../src/video_scribe/web/server.py#L2601-L2617) 自动加载 `StudioSettingsStore`（`studio_settings.json` + `studio.env`），但 [cli.py](../../src/video_scribe/cli.py) 和 [mcp/server.py](../../src/video_scribe/mcp/server.py) 仅调用 `load_config()`（[config.py](../../src/video_scribe/config.py#L229)），完全绕过用户在 Web Studio 里保存的 API Key 与自定义盘符。
  3. **校验与枚举重复实现**：`enhance`/`dewarp`/`subtitles`/`sort`/`formats` 解析与 `_accepts_keyword()` 兼容探针分别在 [cli.py](../../src/video_scribe/cli.py)、[web/server.py](../../src/video_scribe/web/server.py#L55) 和 [mcp/server.py](../../src/video_scribe/mcp/server.py#L42-L53) 中各写一份。
  4. **重复的本地审阅服务器**：[review_server.py](../../src/video_scribe/export/review_server.py#L420-L775) 与 [web/server.py](../../src/video_scribe/web/server.py#L3361-L4669) 各自实现了一整套 `BaseHTTPRequestHandler` 路由与安全校验。

#### 2. 状态管理、JSON IR 与数据契约 — `3.5 / 5`
- **优势**：`MergedDocument` / `DocumentBlock`（[document_ir.py](../../src/video_scribe/schemas/document_ir.py#L87-L159)）是名副其实的 SSOT；5 种导出器与离线报告均消费同一模型。
- **结构弱点**：
  1. **SQLite 无版本演进机制**：[store.py](../../src/video_scribe/state/store.py#L18-L49) 直接将 Pydantic 模型序列化成 JSON 文本存入 `payload TEXT`，既无 `PRAGMA user_version` 也无表/载荷级迁移逻辑；一旦未来给 `DocumentBlock` 或 `JobManifest` 增删必填字段或改名，旧任务 `load_manifest()` / `load_batches()` 会直接抛出 `StateStoreError`（[store.py](../../src/video_scribe/state/store.py#L151-L154)）。
  2. **VLM 缓存命中键过窄**：[batcher.py](../../src/video_scribe/recognition/batcher.py#L88-L95) 的 `_cached()` 仅比对 `batch_id` 与 `frame_ids`，**不包含 `model`、`provider`、`photo_enhance` 或 Prompt 版本指纹**。用户切换更强模型（如 `qwen-vl-plus` → `gpt-4o`）并执行 `resume` 时，会静默命中旧弱模型的 SQLite 缓存而不重新识别。
  3. **多副本状态分散与裸 `dict` 透传**：单个任务目录除 `state.db` 外还散落 `manifest.json`、`merged_document.json`、`frame_selection.json`、`export_artifacts.json`、`review.json`、`revision_history.json`、`image_sources.json`，其中 `frame_selection.json`、`export_artifacts.json` 与 `web/server.py` 内部 `record.options: dict[str, Any]` 均为无 Pydantic 约束的裸 `dict`。

#### 3. 变更护栏与验证闭环 — `3.5 / 5`
- **优势**：`tests/adversarial/` 与 `tests/integration/test_e2e_pipeline.py` 真实护住了跨页缝合、XSS 防护、路径穿越、断点续传幂等性、以及无头浏览器真实渲染；CI 覆盖 Ubuntu/Windows × Python 3.11/3.12 四矩阵。
- **盲区**：
  1. **零静态类型检查**：[pyproject.toml](../../pyproject.toml#L60-L65) 未引入 `mypy` 或 `pyright`，[ci.yml](../../.github/workflows/ci.yml) 无类型门禁；导致如 `store.list_keyframes()`（实际为 `load_keyframes()`）这类低级属性错误只能靠运行时踩坑。
  2. **前端 7,819 行 JS 零静态语法检查**：`studio.html` 与 `inspection_report.html` 缺乏 AST / ESLint / `node --check` 校验，未定义变量（如 `f.id`）直到真人点击双击事件或人工红队读码才暴露。
  3. **CI 遗漏 `packaging/` 范围**：[ci.yml](../../.github/workflows/ci.yml#L73) 仅运行 `ruff check src tests`，未包含 `packaging/`，且未在常规 PR CI 中验证 PyInstaller `hiddenimports` 完整性。

#### 4. 复杂度热点与多 Phase 技术负债 — `2.0 / 5`
- **上帝文件与超长函数证据**（AST 实测）：
  - [web/server.py](../../src/video_scribe/web/server.py)：4,683 行，单函数 `_build_handler_class()` **1,309 行**，内部嵌套 `do_POST()` 427 行 + `_handle_get_or_head()` 396 行；`StudioJobManager` 自身承载上传、队列、历史扫描、缩略图、审阅、回修、导出 7 项职责。
  - [studio.html](../../src/video_scribe/web/templates/studio.html)：4,539 行单文件（CSS ~700L + HTML ~650L + i18n ~650L + JS ~2,500L），局部改一个样式（如 `.workspace`）曾触发误匹配替换。
  - [batch.py](../../src/video_scribe/batch.py)：`run_batch_collection()` 446 行 + `merge_collection_documents()` 320 行。
  - [pipeline.py](../../src/video_scribe/pipeline.py)：2,450 行，含 `extract`、`extract_images`、`scan`、`scan_images`、`extract_from_scan`、`resume`、`import_batches`、`export`、`reexport_job`、`generate_report`、`revise` 等十余个高重叠编排入口。
- **硬编码分发膨胀**：
  - Provider 特殊逻辑散落于 `pipeline.py:1369,1875`、`openai_vlm.py:1026,1173`、`settings_store.py:435,1500` 的 `if provider == "sidecar"` / `"ollama"` 判断中，缺乏统一的 `ProviderAdapter` 注册表。
  - 导出格式分发集中于 `export/__init__.py:43-175` 的 6 路 `if-elif` 及 `web/server.py` 的白名单/MIME/kind 三处映射表（新增格式极易漏改一处导致 403 下载拦截）。

#### 5. 依赖健康、外部二进制与跨平台可复现性 — `3.5 / 5`
- **优势**：FFmpeg/Pandoc/Chromium 均有探测与清晰降级提示；Windows `.lnk` 已升级纯 Unicode `IShellLinkW` COM（[launcher.py](../../src/video_scribe/web/launcher.py#L25-L75)）；`mcp/installer.py` 采用白名单客户端 + JSON 解析失败中止 + 时间戳备份 + 原子替换 + 零密钥嵌入；`.gitattributes` 锁定了 `.bat` CRLF / `.command` LF。
- **脆弱点**：
  1. **PyInstaller 隐式传递依赖风险**：[video_scribe_studio.spec](../../packaging/video_scribe_studio.spec#L29-L38) 的 `hiddenimports` 停留在 Phase 12.5，未显式声明 Phase 13 新增的 `video_scribe.web.settings_store`、`video_scribe.export.pdf`、`video_scribe.export.knowledge_base`、`video_scribe.mcp.installer`（当前全靠顶层导入间接带入，一旦某处改为延迟导入便携包就会在运行时 `ModuleNotFoundError`）。
  2. **非 C 盘策略未贯通默认临时目录**：`export/mermaid_render.py:641` 使用系统默认 `tempfile.TemporaryDirectory()`（在 Windows 上落入 `C:\Users\<user>\AppData\Local\Temp`），未优先跟随用户选择的 `output_dir` / `work_root`（对比 `export/pdf.py:791` 已优先放 `output` 目录，两者策略不统一）。
  3. **Docker 与原生差异**：Docker 容器内默认 `--host 0.0.0.0` 且无桌面文件管理器，`POST /api/storage/open` 在容器内调用 `xdg-open`（[settings_store.py](../../src/video_scribe/web/settings_store.py#L1125)）会静默失败或报错，但前端未按运行环境隐藏「打开目录」按钮。

#### 6. 可观测性、子进程治理与排障成本 — `3.0 / 5`
- **优势**：[stream.py](../../src/video_scribe/ingest/stream.py#L61-L202) 对 FFmpeg `Popen` 有独立 `stderr` 排空线程、`finally` 强制 `kill` + `wait` + 管道关闭；`inspection_report.html` 的 `ProvenanceRef` 与接缝标记让单页内容溯源极为高效。
- **结构隐患**：
  1. **无协作式取消与孤儿进程风险**：`StudioJobManager` 没有向下传递 `cancel_event`。[server.py](../../src/video_scribe/web/server.py#L536-L544) 的 `stop(timeout=5.0)` 等待 5 秒超时后直接返回，而后台 daemon 线程中正在执行的 `ffmpeg` / `pandoc` / `msedge`（`subprocess.run`）**不会被终止**，在 Windows 下极易留下僵尸子进程或持有 `state.db` 文件句柄。
  2. **无超时守护的 `Popen` 打开器**：[settings_store.py](../../src/video_scribe/web/settings_store.py#L1123-L1125) 调用 `subprocess.Popen(["open"/"xdg-open", ...])` 未回收句柄（Linux 上易产生短暂 zombie，且未设 `stdout=DEVNULL, stderr=DEVNULL`）。
  3. **75 处宽泛 `except Exception` 与非结构化日志**：[cli.py](../../src/video_scribe/cli.py) 占 20 处，[ingest/extractor.py](../../src/video_scribe/ingest/extractor.py#L133-L134) 对 ROI 检测异常直接 `except Exception: pass` 静默回退全屏；除 Web Studio 诊断外，核心流水线仅靠纯文本 `progress(str)` 回调，缺乏带 `job_id` / `stage` / `error_code` 的结构化日志（`logging` JSON），远程排障需靠用户截屏。

#### 7. 认知负荷与多 Agent 可交接性 — `2.5 / 5`
- **现状**：
  - [AGENTS.md](../../AGENTS.md) 与 [01-multi-agent-collaboration.md](../../docs/governance/01-multi-agent-collaboration.md) 提供了清晰的角色分工与红线。
  - **但架构文档已膨胀为 14 份按时间线追加的增量契约**（`docs/architecture/01..14`，3,124 行），没有一份「当前系统架构单一全景图（Current-State Architecture Index）」。新开发者或全新 AI 会话若想修改导出、选帧或 Web API，必须跨读 4–6 份历史文档再对照 4,683 行 `web/server.py` 与 4,539 行 `studio.html`，单次上下文消耗极大，极易遗漏早期隐含约定（例如 Phase 11 禁止 `studio.html` 出现 `http://` 字面量、Phase 8 保留 `X-VS-Token` 与 `report_vendor/` 约定）。

#### 8. 架构级性能与可扩展性 — `3.0 / 5`
- **已验证符合 $O(1)$ 内存的链路**：
  - 视频 Pass-1 灰度扫描（[stream.py](../../src/video_scribe/ingest/stream.py#L181-L189)）逐帧读取原始字节并 `yield`，内存恒定；
  - 拼接后缀-前缀对齐（[aligner.py](../../src/video_scribe/stitching/aligner.py#L145-L173)）受限于常数窗口 `cfg.window_size_blocks`，时间复杂度为 $O(B \cdot W^2)$ 而非全局 $O(N^2)$。
- **结构性瓶颈（随规模增长必现）**：
  1. **全分辨率无损 PNG 默认落盘造成磁盘放大 10–20×**：[config.py](../../src/video_scribe/config.py#L134) 默认 `keyframe_format = "png"`；[ingest/images.py](../../src/video_scribe/ingest/images.py#L820-L834) 将每张照片（含 2 MB 的 12MP HEIC）全部无损转码保存为 15–25 MB PNG；若用户在 Web Studio 框选 ROI，还会再写一份裁切 PNG 至 `selected_frames/`。
  2. **逐行开闭 SQLite 连接**：[store.py](../../src/video_scribe/state/store.py#L99-L113) 每次读写重新 `sqlite3.connect` + 执行 3 条 `PRAGMA` + `commit` + `close`；[ingest/images.py](../../src/video_scribe/ingest/images.py#L867) 在 `for` 循环内逐张调用 `store.upsert_keyframe(record)`，2,000 张图会产生 **2,000 次独立连接与事务落盘**（尽管 `store.py:267` 本身已提供批量 `upsert_keyframes()`！）。
  3. **单次 Chromium 进程承载整份文档的 Mermaid 与 PDF**：[mermaid_render.py](../../src/video_scribe/export/mermaid_render.py#L633-L638) 将整篇文档所有 Mermaid 图塞进单个 `harness.html`，且硬顶 `budget_ms = min(60000, ...)` 与 `effective_timeout = min(180.0, ...)`；[pdf.py](../../src/video_scribe/export/pdf.py#L36,L838) 硬编码 `_PDF_TIMEOUT_SEC = 60.0`。图表超百张或文档超千页时必然触发超时或 Chromium OOM。
  4. **单线程串行执行天花板**：Web Studio 的 `StudioJobManager._worker_loop`（[server.py](../../src/video_scribe/web/server.py#L1991-L2030)）全局仅 1 条工作线程，且 `batch.py:990-1435` 严格串行处理所有子项；一个大合集或 4 小时视频会让整个 Web Studio 排队数小时，连 2 秒的免费 `scan` 或 `revise` 都无法执行。
  5. **离线报告单体 JSON/DOM 无虚拟化**：[report.py](../../src/video_scribe/export/report.py#L770-L788,L847-L862) 将全部 `keyframes` 与全部 `blocks` 一次性注入单个 `<script>`，且 [inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html) 一次性渲染全量节点（当 `embed_keyframes=True` 时还会把所有缩略图 Base64 拼进内存字符串）。

---

## 4. 变更爆炸半径与 10x 规模压力推演

### 4.1 演进场景 A（横向扩展）：新增特殊鉴权/限流 VLM Provider + 全新知识库导出格式（如 `epub` 或 `anki`）

**是否符合开闭原则？否（高度违反 OCP，需散弹式修改 14–16 个文件）。**

| 变更目标 | 必须触达的文件清单 | 隐式耦合点与静默回归风险 |
| :--- | :--- | :--- |
| **新增外部 VLM Provider**（含特殊 Header/限流规则） | 1. [config.py](../../src/video_scribe/config.py#L16-L90)（`ProviderName` + `PROVIDER_PRESETS`）<br>2. [web/settings_store.py](../../src/video_scribe/web/settings_store.py#L62-L317,L435,L1500)（`STUDIO_PRESETS` + 诊断分支）<br>3. `src/video_scribe/recognition/<new>.py`（新适配器）<br>4. [pipeline.py](../../src/video_scribe/pipeline.py#L1369,L1875)（**两处**重复工厂分支！）<br>5. [recognition/openai_vlm.py](../../src/video_scribe/recognition/openai_vlm.py#L1026)（`check_vlm_endpoint` 分支）<br>6. [cli.py](../../src/video_scribe/cli.py)（help 文案与参数透传）<br>7. [packaging/video_scribe_studio.spec](../../packaging/video_scribe_studio.spec#L29-L38)（`hiddenimports`） | **高危静默回归**：`pipeline.py` 里 `extract` 和 `revise` 存在两处独立的 `if effective.provider == ...` 工厂逻辑，极易改漏 `revise`；且 `diagnose_vlm_connection` 与 `check_vlm_endpoint` 是两套独立探测代码，极易出现 CLI 测通但 Web Studio 报错（或反向）的分裂。 |
| **新增知识库导出格式**（含资源打包 + 三端暴露） | 1. [schemas/export.py](../../src/video_scribe/schemas/export.py#L12-L18)（`ExportFormat`）<br>2. `src/video_scribe/export/<new>.py`<br>3. [export/__init__.py](../../src/video_scribe/export/__init__.py#L43-L175)（`_FORMAT_ORDER`、`_MERMAID_PNG_FORMATS`、`if-elif` 分发）<br>4. [web/server.py](../../src/video_scribe/web/server.py#L108-L115,L230-L260,L2365,L3060)（`_is_allowlisted_artifact_name`、`_artifact_kind`、`_ARTIFACT_MIME_OVERRIDES`、`capabilities.formats`）<br>5. [web/templates/studio.html](../../src/video_scribe/web/templates/studio.html)（格式卡片 HTML + `zh`/`en` 双语键 + 下载卡片渲染）<br>6. [cli.py](../../src/video_scribe/cli.py)（4 处 `--format` help 文案）<br>7. [packaging/video_scribe_studio.spec](../../packaging/video_scribe_studio.spec#L29-L38) + 历史无效格式测试（如 `test_phase10_batch_collection.py`、`test_phase4_adversarial.py`） | **高危静默回归**：最隐蔽的雷区在 `web/server.py`——即使导出器生成了 `.anki.zip`，只要漏改 `_is_allowlisted_artifact_name`，前端点击下载会直接 **403 Forbidden**；同时 `studio.html` 漏加任意 `en` 键会导致 i18n 一致性测试红灯或 UI 回退显示裸 key。 |

### 4.2 演进场景 B（核心契约变更）：在 `DocumentBlock` 新增复杂跨页表格合并元数据 / 公式置信度字段

- **触达文件清单（约 12–15 个文件）**：
  - Schema：[schemas/document_ir.py](../../src/video_scribe/schemas/document_ir.py#L87-L115)
  - 识别与 Prompt：[recognition/prompts.py](../../src/video_scribe/recognition/prompts.py)、[recognition/openai_vlm.py](../../src/video_scribe/recognition/openai_vlm.py)、[recognition/sidecar.py](../../src/video_scribe/recognition/sidecar.py)
  - 缝合与合并：[stitching/healer.py](../../src/video_scribe/stitching/healer.py)、[stitching/aligner.py](../../src/video_scribe/stitching/aligner.py#L195-L201)、[batch.py](../../src/video_scribe/batch.py#L638-L957)
  - 审阅与回修：[export/report.py](../../src/video_scribe/export/report.py)、[export/templates/inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html)、[revision.py](../../src/video_scribe/revision.py#L650-L871)
  - 5 种导出器：[export/markdown.py](../../src/video_scribe/export/markdown.py)、[export/docx.py](../../src/video_scribe/export/docx.py)、[export/pdf.py](../../src/video_scribe/export/pdf.py)、[export/knowledge_base.py](../../src/video_scribe/export/knowledge_base.py)
- **连锁风险与隐式耦合点**：
  1. **SQLite 历史任务续传**：若新字段有安全默认值（如 `Field(default=None)`），Pydantic v2 反序列化旧 `state.db` 兼容；但若字段改名、收紧约束或改类型，因 [store.py](../../src/video_scribe/state/store.py#L18-L49) **无任何 Schema 迁移钩子**，所有历史断点任务立即报 `StateStoreError` 无法续传。
  2. **旧缓存静默缺失新元数据**：即使加了默认值，历史 `batches` 表中的旧记录仍会被 [batcher.py](../../src/video_scribe/recognition/batcher.py#L88-L95) 命中，导致同一份文档里旧批次块无新元数据、新批次块有新元数据。
  3. **`revise` 补丁应用丢字段风险**：[revision.py](../../src/video_scribe/revision.py#L650-L871) 的 `apply_patch_to_document()` 与 `BlockPatch` 模型若未显式同步新字段，定向修订合并跨页表格时可能静默清空或覆盖新元数据。
  4. **`inspection_report.html` 与 `docx.py` / `pdf.py` 渲染漂移**：5 个导出器中 Markdown/Obsidian/Notion 部分复用 `markdown.py`，但 `pdf.py`（[pdf.py](../../src/video_scribe/export/pdf.py)）与 `docx.py` 的 `python-docx` 回退分支各自手写块渲染逻辑，极易出现「Markdown 对了、PDF 和离线报告没渲染新字段」的静默漂移。

### 4.3 10x 规模压力推演（4 小时 4K 录屏 / 50 视频 + 2,000 张 HEIC 混合目录）

最先触发崩溃、卡死或爆盘的 **3 条具体链路**：

1. **链路 ① · 磁盘与 I/O 爆盘：`ingest/images.py` + `ingest/extractor.py` 无损 PNG 放大 + 逐帧 SQLite 连接**
   - **定位**：[config.py](../../src/video_scribe/config.py#L134)（默认 `keyframe_format="png"`）、[ingest/images.py](../../src/video_scribe/ingest/images.py#L818-L868)（`_atomic_save_png` + 循环内逐条 `store.upsert_keyframe`）、[pipeline.py](../../src/video_scribe/pipeline.py#L2109-L2330)（ROI 非全屏再写一份 `selected_frames/*.png`）。
   - **推演后果**：2,000 张 12MP HEIC（原图 ~4 GB）转存无损 PNG 膨胀至 **30–50 GB**，叠加 ROI 裁切副本再翻倍至 **60–100 GB**；同时 4 小时 4K 录屏（约 3,000 帧）同样落盘 15–30 GB PNG；2,000 次独立 `sqlite3.connect` + `PRAGMA` + `commit` 显著拖慢入库并在 Windows 杀毒软件扫描下易撞 `PermissionError` 锁竞争。
   - **修复性质**：**局部优化即可止血**（默认/大图自动切高质量 WebP/JPEG 92 + `images.py` 改用分批 `store.upsert_keyframes()` + 长连接复用）。

2. **链路 ② · 导出阶段 Chromium 超时/OOM 与离线报告浏览器卡死：`mermaid_render.py` + `pdf.py` + `report.py`**
   - **定位**：[mermaid_render.py](../../src/video_scribe/export/mermaid_render.py#L633-L674)（单次 `harness.html` 渲染整篇全部 Mermaid，硬上限 60s 虚拟时间 / 180s 超时）、[pdf.py](../../src/video_scribe/export/pdf.py#L36,L831-L843)（固定 `_PDF_TIMEOUT_SEC = 60.0` 单次打印整本巨型 HTML）、[report.py](../../src/video_scribe/export/report.py#L770-L788,L847-L862) + [inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html)（全量 JSON 内联 + 非虚拟化 DOM 渲染）。
   - **推演后果**：50 集课程合并文档（~5,000 帧、~15,000 块、~150 张 Mermaid 图）在导出时：(a) `mermaid_render.py` 单页渲染 150 张图击穿 60s `virtual-time-budget`，导致后半段全部图表降级失败；(b) `pdf.py` 打印上千页 A4 超过 60s 固定超时直接失败；(c) `inspection_report.html` 体积飙升至数十 MB 且浏览器一次性挂载 15,000 个 DOM 块 + 5,000 张缩略图标签导致标签页白屏卡死。
   - **修复性质**：Mermaid 分块批渲染（如每批 15–20 图）与 PDF 动态超时属**局部优化**；`inspection_report.html` 虚拟滚动 / 分章懒加载属**架构级改造**。

3. **链路 ③ · Web Studio 单线程队列饿死 + 无法取消 + 批量合集全量串行常驻内存：`web/server.py` + `batch.py`**
   - **定位**：[web/server.py](../../src/video_scribe/web/server.py#L510-L544,L1991-L2030)（单线程 `_worker_loop` + 无 `cancel_event`）、[batch.py](../../src/video_scribe/batch.py#L638-L735,L990-L1435)（`run_batch_collection` 50 项全串行，`merge_collection_documents` 全量加载 50 份 `MergedDocument` + 全部 `KeyframeRecord` 并全量拷贝资产）。
   - **推演后果**：提交一个 50 集混合合集或 4 小时 4K 视频后，整个 Web Studio 后台队列被独占数小时，点击「暂停 / 取消 / 关闭 Studio」均无法真正终止正在跑的 FFmpeg 或 VLM 批次，退出超时后遗留孤儿子进程继续占满 CPU/磁盘/API 额度。
   - **修复性质**：**架构级返工**（需引入贯通 `Pipeline` / `Stream` / `BatchRecognizer` 的协作式 `CancelToken`、将轻/重任务池分离，以及 `batch.py` 资产硬链接/流式合并）。

---

## 5. 分级风险台账

### P0（阻断长期演进 / 高危雷区）

| 编号 | 精准位置 | 结构性本质 | 12 个月后的失效模式 | 最小可行止血方案 |
| :--- | :--- | :--- | :--- | :--- |
| **P0-1** | [web/server.py](../../src/video_scribe/web/server.py#L510-L544)、[L1991-L2030](../../src/video_scribe/web/server.py#L1991-L2030)、[L2507-L2558](../../src/video_scribe/web/server.py#L2507-L2558) | 运行中任务无协作式取消令牌，停止/暂停/关闭仅改状态或踢出未启动队列 | 长视频或批处理期间用户点「暂停/关闭 Studio」后，FFmpeg 与 VLM 仍在后台偷偷扣费并留下僵尸进程锁死 SQLite 文件 | 引入 `CancelToken`（`threading.Event`）注入 `VideoScribePipeline`、每帧 `stream_gray_frames` 循环与 `BatchRecognizer` 批次边界，并在 `stop()` 触发时主动终止当前活跃子进程 |
| **P0-2** | [web/settings_store.py](../../src/video_scribe/web/settings_store.py#L62-L317) vs [config.py](../../src/video_scribe/config.py#L29-L90,L229) vs [mcp/server.py](../../src/video_scribe/mcp/server.py) | 配置存储与 Provider 预设双轨割裂（`studio.env` 对 CLI/MCP 不可见，`STUDIO_PRESETS` 与 `PROVIDER_PRESETS` 分裂） | 用户在 Web Studio 配完 Key 并一键安装 MCP 后，Cursor/Claude 调用 MCP 全报未配置 Key；新增厂商需双处维护持续漂移 | 在 `config.py:load_config()` 统一增加可选 `studio_settings.json` / `studio.env` 回退发现链（显式 env > `.env` > `studio.env`），并将预设元数据收拢为单一 `presets.py` 事实源 |
| **P0-3** | [web/server.py](../../src/video_scribe/web/server.py#L3361-L4669)（4,683L）、[studio.html](../../src/video_scribe/web/templates/studio.html)（4,539L） | 巨型单体路由闭包 + 4.5k 行零静态检查前端文件 | 新需求/新 AI 会话上下文过载，单次小改动频繁引发 `ReferenceError`、路由遗漏、CSS 误替换或破坏旧 Phase 兼容 | 拆解 `web/server.py` 为 `routes_*.py` + `job_manager.py`；为 `studio.html` / `inspection_report.html` 的 `<script>` 块在 CI 增加抽取式 JS 语法/未定义变量静态检查 |

### P1（显著拖慢迭代 / 高频回归源）

| 编号 | 精准位置 | 结构性本质 | 12 个月后的失效模式 | 最小可行止血方案 |
| :--- | :--- | :--- | :--- | :--- |
| **P1-1** | [state/store.py](../../src/video_scribe/state/store.py#L18-L49,L99-L113) + [recognition/batcher.py](../../src/video_scribe/recognition/batcher.py#L88-L95) | SQLite 无 `user_version` 迁移框架；VLM 缓存键仅含 `batch_id` + `frame_ids` | IR 结构演进导致老任务续传崩溃；用户换模型重跑静默复用旧弱模型缓存 | 为 `state.db` 增加 `PRAGMA user_version` 与表/载荷迁移钩子；在 `BatchRecognitionResult` 缓存校验中纳入 `model` + `prompt_hash` + `enhance` 指纹 |
| **P1-2** | [pyproject.toml](../../pyproject.toml#L60-L65)、[ci.yml](../../.github/workflows/ci.yml#L73)、[video_scribe_studio.spec](../../packaging/video_scribe_studio.spec#L29-L38) | 无静态类型检查（`mypy`/`pyright`）、CI 漏 lint `packaging/`、PyInstaller 隐式依赖未显式锁定 | 重构时属性名错误（如 `list_keyframes`）或延迟导入导致便携包发布后才崩溃 | 在 CI 加入 `ruff check src tests packaging`、`mypy` 渐进检查（先锁 `schemas/`、`export/`、`mcp/`、`web/`），补全 `spec` `hiddenimports` 并加导入完整性单测 |
| **P1-3** | [export/__init__.py](../../src/video_scribe/export/__init__.py#L43-L175)、[web/server.py](../../src/video_scribe/web/server.py#L108-L115,L230-L260) | 导出格式能力、顺序、下载白名单、MIME、前端能力位分散硬编码 | 每加一种导出格式需同步改 6+ 处，极易漏改白名单导致前端 403 或漏改 Mermaid PNG 触发集 | 引入统一 `ExporterSpec` 注册表（声明 `format`, `order`, `needs_mermaid_png`, `artifact_glob`, `mime_type`, `availability_fn`），`export/__init__.py` 与 `web/server.py` 均从注册表读取 |
| **P1-4** | [export/mermaid_render.py](../../src/video_scribe/export/mermaid_render.py#L633-L674)、[export/pdf.py](../../src/video_scribe/export/pdf.py#L36,L838)、[ingest/images.py](../../src/video_scribe/ingest/images.py#L818-L868) | 单次 Chromium 塞入全量图表/巨型文档无分片；2,000 张 HEIC 全转无损 PNG + 逐条提交 SQLite | 长视频与大照片集必现爆盘、Chromium 超时退化与入库耗时暴涨 | Mermaid 按 16 图分块调用 Chromium；PDF 超时按块/页数动态伸缩；`images.py` 改用分批 `upsert_keyframes()` 并提供默认高画质 JPEG/WebP 关键帧落盘策略 |

### P2（渐进式结构债务）

| 编号 | 精准位置 | 结构性本质 | 12 个月后的失效模式 | 最小可行止血方案 |
| :--- | :--- | :--- | :--- | :--- |
| **P2-1** | [export/review_server.py](../../src/video_scribe/export/review_server.py#L420-L775) vs [web/server.py](../../src/video_scribe/web/server.py) | 两套独立回环 HTTP 审阅服务并存 | 安全补丁（如 `Origin`、Windows 8.3 短路径解析）需双向同步，容易只修一边漏另一边 | 抽出公共 `web/http_security.py`（Host/Origin/Token/静态路径校验）供两者复用 |
| **P2-2** | [docs/architecture/01..14](../../docs/architecture/14-phase13-studio-v3-export-mcp-contract.md#L3) + [cli.py](../../src/video_scribe/cli.py)（20 处宽 `except Exception`） | 14 份按时间累加的契约缺乏当前态总览；异常分类不够结构化 | 新会话理解成本越来越高，排障日志缺少结构化上下文 | 新增一份 2 页内的 `docs/architecture/00-current-system-map.md`（标注现行事实源与废弃文档），收紧 `cli.py` 异常分类并补 `export/mermaid_render.py` 临时目录非 C 盘尊重 |
| **P2-3** | [export/report.py](../../src/video_scribe/export/report.py#L770-L788) + [inspection_report.html](../../src/video_scribe/export/templates/inspection_report.html) | 离线单文件报告无列表虚拟化 | 超 5,000 块合并合集在浏览器中首屏卡顿 | 块列表与左侧缩略图胶片条采用分段分页或 `IntersectionObserver` 懒渲染，对 `embed_keyframes=True` 在帧数 > 200 时强制警告或降级侧车目录 |

---

## 6. 分阶段改进路线图

### 阶段 1 · Quick Wins（1–2 天内可落地，低风险高回报）
1. **打通 `studio.env` 与 CLI / MCP 配置读取**（止血 P0-2）：让 `load_config()` 与 `mcp/server.py` 支持发现并加载用户 `studio_settings.json` / `studio.env`，确保 Web Studio 一键配置后 MCP 即刻可用。
2. **补全 CI 静态防线**（止血 P1-2）：
   - `ci.yml` 将 lint 改为 `ruff check src tests packaging`；
   - 补全 `packaging/video_scribe_studio.spec` 缺失的 4 个 Phase 13 `hiddenimports`；
   - 新增一个轻量单测脚本，用 `node --check`（或 Python 解析校验）验证 `studio.html` / `inspection_report.html` 内联 `<script>` 语法与核心函数符号引用。
3. **修复 10x 规模中最便宜的 3 个硬瓶颈**（止血 P1-4）：
   - `ingest/images.py` 循环内 `store.upsert_keyframe` 改为每 50 张批量 `store.upsert_keyframes()`；
   - `export/mermaid_render.py` 改为每批 16 张图分片调用无头浏览器，临时目录优先放到 `output_dir`（不落 C 盘）；
   - `export/pdf.py` 动态计算超时（`min(300, max(60, 30 + len(doc.blocks) * 0.05))`）。
4. **同步架构总览与契约状态**：更新 `14-phase13-*.md` 状态头为 `Approved / Shipped (v0.4.0)`，新增 `docs/architecture/00-current-system-map.md` 作为新开发者/新 Agent 首读导航页。

### 阶段 2 · 计划内结构重构（建议独立安排为 Phase 14-Refactor，分 3 个小里程碑）

| 里程碑 | 改造范围 | 验收标准（DoD） |
| :--- | :--- | :--- |
| **M1 · 统一注册表与取消令牌** | 合并 `PROVIDER_PRESETS` / `STUDIO_PRESETS` 为单一 `presets.py`；建立 `ExporterSpec` 注册表；引入 `CancelToken` 贯通 `Pipeline` / `Stream` / `BatchRecognizer` / `StudioJobManager` | ① 新增一个模拟导出器只需改注册表+新文件（≤ 2 文件），Web 下载自动放行；② 实测运行中点击「暂停/取消/关闭 Studio」在 2s 内终止 FFmpeg 子进程且无残留句柄 |
| **M2 · 拆解 `web/server.py` 与 `pipeline.py` 上帝文件** | 将 `web/server.py`（4,683L）按职责拆分为 `web/http_security.py`、`web/job_manager.py`、`web/routes_config.py`、`web/routes_jobs.py`、`web/routes_storage_mcp.py`、`web/server.py`（组装层 < 400L）；将 `pipeline.py` 的导入/复导/回修抽离为独立 coordinator | ① 单个 Python 文件 ≤ 900 行、单函数 ≤ 150 行；② `tests/unit/test_phase11/12/13*` 与 `tests/adversarial/` 100% 原样绿灯通过；③ 接入 `mypy` 检查核心包 0 错误 |
| **M3 · SQLite 迁移框架与缓存键加固** | `state/store.py` 增加 `PRAGMA user_version` 与表/载荷迁移入口；`BatchRecognizer._cached()` 增加 `(model, prompt_hash, enhance)` 校验并支持连接复用；`StudioJobManager` 拆出轻/重双队列（`scan`/`revise` 不被长任务阻塞） | ① 构造旧版 `state.db` 快照验证平滑迁移；② 切换模型后 `resume` 自动重跑不复用脏缓存；③ 长任务运行期间 1 秒级 `scan` 并发正常响应 |

### 阶段 3 · 当前明确不建议动的部分（防止过度重构）

1. **不要引入 React / Vite / TypeScript 前端构建链替换 `studio.html` / `inspection_report.html`**：
   - **理由**：零 Node.js、零前端构建工具、单 HTML 自包含离线打开（特别是 `inspection_report.html` 可直接发给同事双击打开）是 Video-Scribe 的核心产品护城河与 PyPI/PyInstaller 打包简洁性的根基。只需在现有体系下加**模块分段拼接或静态 JS 语法检查脚本**，不要为了“工程洁癖”引入 `package.json` + npm 供应链负担。
2. **不要重写核心 CV 算法层（`ingest/roi.py`、`ingest/motion.py`、`ingest/dewarp.py`、`ingest/enhance.py`）与三级拼接引擎（`stitching/`）**：
   - **理由**：这批模块内聚度高、单文件体量适中（200–600 行）、有严格的合成基准与对抗测试护栏，目前架构健康，改动收益远低于回归风险。
3. **不要引入 FastAPI / Uvicorn / Celery / Redis 等外部服务框架**：
   - **理由**：当前产品定位是单机本地桌面/Web 混合工具（含 224 MB Windows 便携包）；用标准库 `ThreadingHTTPServer` 拆分模块化路由处理器即可彻底消除 `web/server.py` 的复杂度，无需增加运行时重量与跨平台打包隐患。
