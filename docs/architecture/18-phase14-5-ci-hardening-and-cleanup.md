# 18 · Phase 14.5 架构与工程契约（CI 双根因根治、Phase 14 P2 清尾与 `v0.4.1` 发版收口）

> 状态：Approved / Shipped (`v0.4.1` · Rev 2 — 已完成三轨施工与 Hydrogen 冷上下文红队审查 P1 收口)
> 发起人：Neon（主控架构师）
> 契约复审：Hydrogen（`ctx_0bf864ccb303`，已吸收 P0-1/P0-2 及 P1-1~P1-3 全部条款）
> 审计依据：[docs/governance/03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)（P1-4 / P2-2 / P2-3）、[17-phase14-m3-sqlite-migration-and-dual-lane.md](17-phase14-m3-sqlite-migration-and-dual-lane.md)（§3.4 P1-4 已知边界）及 GitHub Actions Run `46637563117`（Windows / Python 3.11 CI 失败根因）
> 协同模式：契约先行（Neon 起草 → Hydrogen 独立复审锁定）→ 模式 C 三轨并行实现（DeepSeek #1 / #2 / #3 严格互不相交文件白名单）→ Hydrogen 冷上下文红队 Code Review → Neon 全量门禁验真 & `v0.4.1` 发版收口（推送前人工门禁）

---

## 1. 背景与目标

`v0.4.0` 之后的 Phase 14（Stage 1 + Stage 2 M1/M2/M3）已合入 `main`，但最新推送在 CI（`windows-latest / Python 3.11`）暴露了 2 个 Windows 并发竞态缺陷，同时审计报告中的部分 P2 架构清尾项与 M3 已知边界尚未收口。本里程碑目标如下：

1. **根治 2 个 Windows CI 并发竞态（P0）**：
   - `tests/unit/test_phase14_m3_store_and_cache.py::test_concurrent_first_open_is_serialized` 在 `store.py` 并发首次将 v0 回滚日志库切至 WAL 时触发 `sqlite3.OperationalError: database is locked`；
   - `tests/unit/test_phase13_studio_v3_backend.py::test_two_stage_scan_frame_picker_idempotency_and_reexport` 在 `job_models.py:resolve_job_dirs()` 因并发创建 `work_dir` 与 Windows 8.3 短路径（`RUNNER~1` vs `runneradmin`）TOCTOU 触发误报 `PipelineError` → HTTP 403 → `KeyError: 'status'`。
2. **完成 Phase 14 剩余 P2 与已知边界清尾**：
   - **P1-4 / 链路 ③ 尾项**：将 8 维确定性 VLM 缓存指纹接入 `batch.py` 的 `_compute_extract_options_fingerprint()`，并拆分 `batch.py`（1,494L → `≤ 900L`）与 `cli.py`（1,937L → 辅助抽取收敛）；
   - **P2-3**：为 `export/report.py` 与 `inspection_report.html` 增加大文档渐进分段渲染（`200` 块/帧分批挂载，大纲/筛选/定位自动展开目标块）及 `embed_keyframes=True` 超 `200` 帧自动降级侧车缩略图目录保护；
   - **Web Studio 前端对齐 M1/M3 与容器体验**：`GET /api/config` 增加 `capabilities.can_open_folder` 与 `capabilities.dual_lane_queue`，`studio.html` 呈现轻/重车道标识、协作取消/暂停反馈，并在 Docker/无桌面环境下隐藏无效的「打开目录」按钮。
3. **`v0.4.1` 发版收口**：清理根目录残留临时测试目录并更新 `.gitignore`，刷新 `CHANGELOG.md`、`docs/roadmap.md`、`docs/architecture/00-current-system-map.md` 与 `pyproject.toml`（`0.4.1`），全量门禁绿灯后等待人工确认推送 `main` 与 `v0.4.1` Tag。

---

## 2. 支柱零：CI 双根因修复契约（P0）

### 2.1 SQLite 并发首次建库 / 切换 WAL 锁冲突根治（`src/video_scribe/state/store.py`）

- **根因**：`JobStore._lock` 是实例级锁。多线程各自实例化 `JobStore(work_dir)` 打开同一个未切 WAL 的 v0 数据库时，多个连接同时执行 `PRAGMA journal_mode = WAL`（升级共享锁至独占锁）在 Windows SQLite 3.11 下会直接返回 `SQLITE_BUSY`（不等待完整 `busy_timeout`）。
- **契约要求**：
  1. **进程内按路径序列化初始化**：新增模块级锁注册表 `_INIT_LOCKS_GUARD = threading.Lock()` 与 `_INIT_LOCKS: dict[str, threading.RLock] = {}`（严禁使用 `WeakValueDictionary`，避免极端并发回收导致两线程拿到不同锁对象），按 `os.path.normcase(str(self.state_db_path.resolve()))` 获取锁（取锁后即释放 `_INIT_LOCKS_GUARD`）。锁序恒定：`_INIT_LOCKS_GUARD` → `path_lock` → `self._lock`，零死锁风险。
  2. **幂等 WAL 检测 + 跨进程短退避重试 + 句柄零泄漏**：
     - `_open_connection()` 在 `sqlite3.connect(...)` 之后，必须将全部 `PRAGMA`（`busy_timeout`、`_ensure_wal_mode`、`foreign_keys`、`synchronous`）包裹在 `try: ... except BaseException: connection.close(); raise` 中，确保任何 PRAGMA 或 WAL 重试失败都绝不泄漏 SQLite 文件句柄（Windows `WinError 32` 防护）；
     - 辅助函数 `_ensure_wal_mode(connection: sqlite3.Connection)`：先查询 `PRAGMA journal_mode`；若已为 `"wal"`（不区分大小写）则直接返回，不再写入 header；
     - 若需切换至 WAL，执行 `PRAGMA journal_mode = WAL` 并对 `sqlite3.OperationalError`（消息小写包含 `"locked"` 或 `"busy"`）进行有界指数+随机抖动退避重试（最多 8 次，退避 `0.02s * (1.6 ** attempt)`，上限约 2s）；
     - `_migrate()` 中 `BEGIN IMMEDIATE` 获取迁移写锁时亦采用同样的短退避重试，避免跨进程或杀软瞬态占用误报失败；
  3. **禁止破坏既有 M3 不变量**：`PRAGMA busy_timeout = 30000` 仍须最先执行；严禁使用 `executescript()`；裸调用返回前关闭连接；`PRAGMA user_version` 原子迁移语义不变。

### 2.2 Windows 8.3 短路径 TOCTOU 边界竞态根治（`src/video_scribe/web/job_models.py`）

- **根因**：`resolve_job_dirs(work_root, output_root, job_id)` 先执行 `resolved_work_root = work_root.resolve()`（此时 `work_root` 尚未创建，Python 3.11 在 Windows 上保留 8.3 短路径 `RUNNER~1`），随后并发工作线程在下一微秒创建了 `work_root/<job_id>`，紧接着 `(resolved_work_root / validated).resolve()` 经 `GetFinalPathNameByHandleW` 展开为长路径 `runneradmin`，导致 `work_dir.is_relative_to(resolved_work_root)` 误判 `False` 并抛出 `PipelineError`。
- **契约要求（含 P0-2 行数硬预算）**：
  1. **行数门禁硬约束**：`tests/unit/test_phase14_m2.py` 强制 `src/video_scribe/web/job_models.py <= 900` 行（当前 885 行，仅余 15 行预算！）。实现须紧凑精炼，确保改动后 **`job_models.py <= 898` 行** 且每个函数 `<= 150` 行。
  2. 新增紧凑辅助函数 `_resolve_contained_child(root: Path, child_name: str, label: str) -> Path`（约 10 行）：
     - 最多执行 2 遍解析：`for _ in range(2): resolved_root = root.resolve(); child = (resolved_root / child_name).resolve(); if child.is_relative_to(resolved_root): return child`；
     - 2 遍仍不满足则抛出 `PipelineError(f"Job {label} directory escapes {label}_root: {child_name!r}")`（既彻底吸收首次 `mkdir()` 导致的 Windows 8.3 短路径→长路径跃迁，又 100% 保持符号链接越界与路径穿越的 `403` 防护）。
  3. `resolve_job_dirs()` 对 `work_dir` 与 `studio_out` 均复用 `_resolve_contained_child()`，总体净增行数控制在 `<= 6` 行以内。

---

## 3. 支柱一：`batch.py` 指纹对齐与 `batch.py` / `cli.py` 模块化收敛

### 3.1 `batch_extract` 纳入 VLM 识别缓存指纹（`src/video_scribe/batch.py`）

- **契约要求**：
  1. `_compute_extract_options_fingerprint(kind, *, mode, sort_mode, child_config)` 将 `compute_recognition_cache_fingerprint(child_config.recognition)` 纳入哈希输入列表（复用 `video_scribe.recognition.batcher.compute_recognition_cache_fingerprint`，严格零密钥，仅涵盖 8 维确定性模型/Prompt/图像/锚点参数）。
  2. **效果**：批量合集首次以 `model-a` 跑完后，若切换至 `model-b`（或切换 `provider` / `photo_enhance` / `image_detail` / `temperature` / `anchor_mode`）再次执行 `batch_extract`，`extract_options_fingerprint` 自动变化，不再静默跳过 `done` 子项，而是重新运行子项流水线（子项内部继续受 M3 批次缓存指纹保护），刷新合并文档与导出产物；若参数与模型均未变，继续 100% 命中跳过、零重复 VLM 调用。
  3. **既有测试兼容**：不改变 `_compute_extract_options_fingerprint` 函数签名，不破坏现有 `tests/unit/test_phase10_batch_collection.py`、`tests/adversarial/` 中任何断点续传与插章重排断言。

### 3.2 `batch.py` 模块化拆分（`src/video_scribe/batch.py` + `src/video_scribe/batch_merge.py`）

- 将纯跨来源合并、脚注偏移、图资产无冲突复制与合集溯源构建（`merge_collection_documents`、`load_stitch_decisions`、`_shift_provenance`、`_offset_footnote_markers`、`_resolve_child_figure_asset` 及相关只读辅助）**连同**无状态发现/路径安全/指纹辅助（`discover_batch_items`、`_compute_source_fingerprint`、`_direct_images_in`、`_direct_videos_in`、`_is_excluded_dir`、`_is_safe_file_under`、`_derive_chapter_title`、`_ascii_slug`、`_make_child_job_id` 等，视行数按内聚边界划分）拆出至 `src/video_scribe/batch_merge.py`；
- `src/video_scribe/batch.py` 保留数据类、`_compute_extract_options_fingerprint` 与 `run_batch_collection` 编排，并 **100% re-export** 全部从 `batch_merge.py` 迁出的公开及测试引用符号（含 `merge_collection_documents`、`discover_batch_items`、`load_stitch_decisions`、`COLLECTION_PROVENANCE_SCHEMA` 等），确保零破坏任何导入与 monkeypatch；
- 收敛目标：**`batch.py <= 900L` 且 `batch_merge.py <= 900L`**，同步收紧可精准归类的 `except Exception`（如 Pydantic `ValidationError`）。

### 3.3 `cli.py` 辅助抽离与异常分类收紧（`src/video_scribe/cli.py` + `src/video_scribe/cli_helpers.py`）

- 将 `cli.py` 中的无状态格式化/打印表格辅助、参数解析器（`_parse_provider`、`_parse_sort_mode`、`_parse_dewarp`、`_parse_enhance`、`_recognition_overrides`、`_accepts_keyword`、`_artifact_table`、`_print_result`、`_print_inspect`、`_print_scan`、`_scan_payload`、`_print_benchmarks`、`_print_batch_result` 等）拆至 `src/video_scribe/cli_helpers.py`；
- `src/video_scribe/cli.py` **必须完整 re-export** 所有既有辅助符号，且严禁更改任何 Typer 命令名、CLI 参数名、退出码或既有 monkeypatch 锚点（如 `cli.VideoScribePipeline`、`cli.load_config`、`cli.WebStudioServer` 等）；
- 在 `cli.py` 中对可预期业务异常（`PipelineError`、`RevisionError`、`StateStoreError`、`FileNotFoundError`、`ValueError`、`OSError`、`JobCancelledError`）做显式分类，保留顶层兜底输出友好错误而非吞错；
- 注意 `packaging/video_scribe_studio.spec` 若需要显式 `hiddenimports`，由 Neon 在收口阶段统一核验（`batch_merge` 与 `cli_helpers` 均由顶层静态导入，打包自动可达）。

---

## 4. 支柱二：离线报告超大文档性能保护（P2-3）

### 4.1 后端缩略图内联体积保护（`src/video_scribe/export/report.py`）

- 新增模块常量 `EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD: int = 200`（并导出至 `__all__`）；
- 在 `export_inspection_report(..., embed_keyframes: bool = False, ...)` 中：
  - 当 `embed_keyframes is True` 且 `len(keyframe_list) > EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD` 时：
    - 自动将实际内联标志降级为 `effective_embed = False`（缩略图与图表改写侧车 `report_thumbs/` 与 `assets/` 目录，避免单个 HTML 膨胀至数十/数百 MB 导致浏览器白屏卡死）；
    - 追加一条明确告警至 `warnings`（包含实际帧数与阈值 `200`，提示已自动降级为侧车目录）；
    - 返回的 `ReportArtifact.embedded_keyframes` 反映真实的 `effective_embed`（即 `False`），`thumbs_dir` 反映真实写入的 `report_thumbs` 路径。
  - 当 `len(keyframe_list) <= 200` 时，`embed_keyframes=True` 行为 **100% 与既有契约一致**。

### 4.2 前端渐进分段渲染（`src/video_scribe/export/templates/inspection_report.html`）

- 严格遵守零 Node.js、零外部构建、100% 单文件离线 `file://` 可打开与实时审校模式兼容原则；
- 引入可控分批渲染常数（`const BLOCK_PAGE_SIZE = 200; const FILM_PAGE_SIZE = 200;`）：
  1. **`renderBlocks()` 与 `applyFilters()`（含 P1-3 防回归约束）**：
     - **全量数据索引**：筛选、搜索、计数、审校导出必须始终基于全量 `DATA.blocks` 计算匹配数组（不可依赖已挂载 DOM 节点作为搜索全集），避免未挂载块被跳过或空引用报错；
     - **审校状态无损**：在筛选条件变化或重新渲染列表前，若当前存在未刷入内存状态的活跃批注输入，须先安全落入内存审校映射，绝不因分批重绘丢失用户输入；
     - 过滤后的块列表 `list` 长度 `<= BLOCK_PAGE_SIZE` 时，一次性渲染全量块（与现行行为 100% 等价，零回归风险）；
     - 当 `list.length > BLOCK_PAGE_SIZE` 时，首屏仅挂载前 `visibleBlockLimit`（初始 `BLOCK_PAGE_SIZE`）个块，并在列表底部追加一个轻量加载哨兵（带「加载更多（已显示 X / Y）」双语按钮 + 可选 `IntersectionObserver` 自动增量追加下一批 200 块，降级无 `IntersectionObserver` 时点击按钮同样可用）；
     - 辅助函数 `ensureBlockVisible(blockId)`：须接入 `activateBlock(blockId)`、右侧大纲跳转、时间轴接缝跳转、左侧关键帧联动、以及「上一个/下一个待审块」导航；若目标块尚在匹配集中但未挂载，自动将 `visibleBlockLimit` 扩容覆盖目标块索引并追加渲染缺失切片，然后执行 `scrollIntoView` 与高亮，确保任何导航零失效。
  2. **`renderFilm()` 与 `activateFrame()`**：
     - 同理，当关键帧数量 `> FILM_PAGE_SIZE` 时，首屏挂载前 200 帧并附带「加载更多缩略图」哨兵，`activateFrame(fid)` / `ensureFrameVisible(fid)` 若命中未挂载帧则自动扩容并滚动定位；`<img loading="lazy" decoding="async">` 减少首屏解码压力。
  3. **i18n 与静态安全（含 P1-3 字面量禁令）**：所有新增 UI 文案须同时在 `zh` 与 `en` 字典中成对定义；严禁引入 `http://`、`eval`、`new Function` 或包含 `eval` 子串的标识符/文本（防触发静态安全子串断言），禁止未声明全局变量；必须通过 `tests/unit/test_phase14_quick_wins.py` 等全部前端静态语法与安全测试。

---

## 5. 支柱三：Web Studio 前端对齐 M1/M3 能力与容器目录保护

### 5.1 后端能力位暴露（`src/video_scribe/web/routes_config.py` + `src/video_scribe/web/server.py`）

- 新增纯辅助函数 `can_open_local_folder(*, has_custom_opener: bool = False) -> bool`：
  - 若 `has_custom_opener` 为 `True`（测试注入或自定义回调）：返回 `True`；
  - 若处于容器环境（`Path("/.dockerenv").exists()` 或环境变量 `VIDEO_SCRIBE_CONTAINER` 为真值 `"1"/"true"/"yes"`）：返回 `False`；
  - 在 Linux 非容器环境下，若 `DISPLAY` 与 `WAYLAND_DISPLAY` 均为空（纯无头 SSH/服务器）：返回 `False`；
  - 在 Windows / macOS 桌面环境返回 `True`。
- `build_config_payload(..., has_custom_opener: bool = False)`（保持默认 `False` 向后兼容直接调用方），由 `src/video_scribe/web/server.py` 中 `WebStudioServer._config_payload()` 传入 `has_custom_opener=(self._storage_opener is not None)`（`server.py` 严格保持 `< 400L` 门禁）；
- 在 `build_config_payload()` 的 `capabilities` 对象中增补只读能力位（不改动任何既有字段）：
  - `"can_open_folder": bool(can_open_local_folder(has_custom_opener=has_custom_opener))`
  - `"dual_lane_queue": True`
  - `"cooperative_cancel": True`

### 5.2 前端交互对齐（`src/video_scribe/web/templates/studio.html`）

1. **Docker / 无头环境自动隐藏「打开目录」按钮**：
   - 启动加载 `/api/config` 后，若 `capabilities.can_open_folder === false`，为所有 `[data-action="open-folder"]` / `[data-action="open-work-dir"]` / `[data-action="open-output-dir"]`（实际模板中调用 `/api/storage/open` 的按钮）设置 `hidden = true`（或给根容器加 `data-can-open-folder="false"` 由 CSS 隐藏），避免容器内点击触发无效 `xdg-open` 报错。
2. **轻/重双车道与协作取消视觉反馈**：
   - 在最近任务列表项及进行中任务状态区，当服务端返回 `job.lane`（`"light"` 或 `"heavy"`）时，展示克制的双语车道微标签（中文：`快车道 · 扫描/审校` / `主车道 · 识别导出`；英文：`Fast lane` / `Main lane`）；
   - 点击「暂停」或「取消扫描」后，按钮立即进入短暂禁用过渡态并显示「正在安全保存进度并终止当前步骤…」/「Saving checkpoint and stopping current step…」提示，收到轮询终态 `paused`/`cancelled` 后平滑恢复，体现 M1 协作取消令牌的即时响应。
3. **严格静态护栏**：
   - `zh` 与 `en` i18n 字典 1:1 键完全一致；
   - 严禁出现任何 `http://` 字面量；
   - 通过 `tests/unit/test_phase14_stage1*` / `test_phase13_studio_v3*` 全部静态 JS 语法、i18n 与无头浏览器断言。

---

## 6. 并行施工轨道与文件白名单（模式 C · 零重叠）

| 轨道 | 负责角色 | 严格文件所有权白名单 | 必跑定向测试 |
| :--- | :--- | :--- | :--- |
| **Track 1（CI 双修复 + `batch.py` 指纹与拆分）** | DeepSeek #1 | `src/video_scribe/state/store.py`、`src/video_scribe/web/job_models.py`、`src/video_scribe/batch.py`、`src/video_scribe/batch_merge.py`、`tests/unit/test_phase14_5_ci_and_batch.py` | `test_phase14_m3_store_and_cache.py`、`test_phase13_studio_v3_backend.py`、`test_phase10_batch_collection.py`、`test_phase14_5_ci_and_batch.py`、`ruff`、`mypy` |
| **Track 2（离线报告大文档性能保护 P2-3）** | DeepSeek #2 | `src/video_scribe/export/report.py`、`src/video_scribe/export/templates/inspection_report.html`、`tests/unit/test_phase14_5_report_perf.py` | `test_phase3_report.py`、`test_phase8_2_live_review.py`、`test_phase14_5_report_perf.py`、`ruff`、`mypy` |
| **Track 3（Web Studio 前端对齐 + `cli.py` 辅助拆离）** | DeepSeek #3 | `src/video_scribe/web/routes_config.py`、`src/video_scribe/web/server.py`、`src/video_scribe/web/templates/studio.html`、`src/video_scribe/cli.py`、`src/video_scribe/cli_helpers.py`、`tests/unit/test_phase14_5_studio_and_cli.py` | `test_phase13_studio_v3_backend.py`、`test_phase14_m1.py`、`test_phase14_m2.py`、`test_phase14_quick_wins.py`、`test_phase14_5_studio_and_cli.py`、所有 CLI 单测、`ruff`、`mypy` |

> **共享约束**：所有轨道均严禁触碰白名单外文件（如 `pyproject.toml`、`CHANGELOG.md`、`docs/`、`.gitignore` 统一留给 Neon 在验收后做 `v0.4.1` 发版收口）。

---

## 7. 验收门禁（DoD）

1. **Windows 并发回归高压验证**：
   - `test_concurrent_first_open_is_serialized` 连续压力循环（如 10 轮 × 6 并发线程打开 v0 旧库）0 失败；
   - `resolve_job_dirs()` 模拟首次不存在 `work_root` → 并发创建引发 Windows 8.3 短路径跃迁单测 100% 通过且符号链接越界仍严格 403；
2. **合集缓存指纹与拆分验证**：
   - `batch_extract` 切换模型重跑自动失效重新识别、同参数重跑零重复调用；`batch.py ≤ 900L`；
3. **离线报告与 Studio 前端验证**：
   - `embed_keyframes=True` 在 201 帧时自动降级侧车目录并写 warning；200 帧以内保持原行为；大报告（> 200 块）首屏分批挂载且 `ensureBlockVisible` / 筛选 / 审校无回归；
   - `capabilities.can_open_folder` 容器环境返回 `False`，`studio.html` 双语 1:1 对齐且无 JS 语法错误；
4. **全量 CI 等价门禁绿灯**：
   - `uv run ruff check src tests packaging` 0 错误；
   - `uv run mypy` 四矩阵（`win32`/`linux` × `3.11`/`3.12`）0 错误；
   - `uv run pytest tests/unit tests/adversarial tests/integration` 全量绿灯；
   - `uv run video-scribe benchmark --json` 与 `uv build --wheel` 模板检查通过。
