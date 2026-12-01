# 17 · Phase 14 · M3 架构与接口契约（SQLite 迁移框架、VLM 缓存指纹与 Web Studio 轻/重双车道队列）

> 状态：Approved / Shipped（Stage 2 · M3 · Rev 3 — Hydrogen 冷上下文红队 Code Review APPROVED）
> 发起人：Neon（主控架构师）
> 审计依据：[docs/governance/03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)（P1-1 / 链路 ③）
> 协同模式：契约先行（Neon 起草 → Hydrogen 独立复审锁定）→ 模式 C 并行双轨实现（DeepSeek Track 1 / Track 2 严格互不相交文件白名单）→ Hydrogen 冷上下文红队 Code Review → Neon 全量门禁验真

---

## 1. 里程碑目标（Stage 2 · M3）

在不破坏历史 `state.db` 续传兼容、既有公开 API、测试 Monkeypatch 锚点、Windows SQLite 文件句柄安全与 M2 体量红线（单文件 `≤ 900L`、单函数 `≤ 150L`、`mypy` 四矩阵 0 错误）的前提下，完成三项核心演进能力：

1. **SQLite `PRAGMA user_version` 版本迁移框架与线程隔离可重入连接复用**（`src/video_scribe/state/store.py`）：
   - 建立前向有序、幂等且事务原子化的 Schema 迁移框架与 `schema_migrations` 审计表，严禁在迁移内调用 `executescript()`，采用 `BEGIN IMMEDIATE` + 事务内复读 `PRAGMA user_version` 防止并发首次建库/升级撞 `SQLITE_BUSY` 或重复迁移，拦截不兼容的新版本库（`user_version > SCHEMA_VERSION`），并预留载荷级（Payload-level）迁移钩子。
   - 引入基于 `threading.local()` 的 Windows 句柄安全可重入 `store.session()` / `with store:` 连接复用机制，使 `JobStore(dir).load_keyframes()` 一次性调用零句柄泄漏，同时收敛复合写操作的多次连接开销。
2. **VLM 批次缓存指纹加固**（`src/video_scribe/schemas/document_ir.py`、`src/video_scribe/recognition/batcher.py`、`src/video_scribe/pipeline_scan_extract.py`、`src/video_scribe/pipeline.py`、`src/video_scribe/pipeline_common.py`）：
   - 在 `BatchRecognitionResult` 上新增可选字段 `cache_fingerprint: str | None = None`（零破坏兼容旧 JSON 与旧库），同步写入 SQLite `batches.cache_fingerprint` 列与 `batches/batch_XXXX.json` 镜像。
   - 指纹由确定性规范哈希计算，覆盖 `(provider, model, photo_enhance, prompt_hash, image_detail, max_image_long_edge, temperature, anchor_mode)`，严禁包含任何密钥或临时并发/超时调参。
   - **向后兼容策略**：旧无指纹缓存（`cache_fingerprint is None`，含 pre-M3 付费缓存与 `import_batches` 离线导入批次）默认视为兼容命中；有指纹缓存必须精确匹配，切换模型 / Provider / `photo_enhance` / `SYSTEM_PROMPT` / 锚点模式时自动失效重跑，且预算基线不双计即将被覆盖的过期批次；在 `continue_job` 中结合 `prior_stage` 与 Stage 3 复用状态严格门控 `reuse_stored_document`，彻底杜绝跨中断复用陈旧 `merged_document`。
3. **Web Studio 轻/重双车道队列与同 `job_id` 互斥**（`src/video_scribe/web/job_models.py`、`src/video_scribe/web/job_manager.py`）：
   - 将 `StudioJobManager` 单线程 FIFO 拆分为 **轻车道（`light`）**（`scan` / `scan_images`、`revise_patch`、`revise_vlm`）与 **重车道（`heavy`）**（`direct` 全量提取、`extract_from_scan` / `resume`、`batch_collection` 批量合集），采用非队头阻塞（non-HOL）扫描调度，确保长视频/批量合集执行期间秒级扫描与审校回修不被饿死。
   - 严格保证同一 `job_id` 永不在两个车道（或与同步 `export_more`）并发写同一个 `work_dir` / `state.db`，同时 100% 保留 M1 冻结的 `paused` 退避期 `resume_job` 排队续跑语义与内部测试锚点（`_queue`、`_worker` `@property`、`_ensure_worker_locked`、`_active_tokens`）。

---

## 2. 支柱一：SQLite Schema 迁移框架与连接复用契约

### 2.1 版本演进与原子迁移注册表（`src/video_scribe/state/store.py`）

- 常量与类型：
  ```python
  SCHEMA_VERSION: int = 2

  @dataclass(frozen=True, slots=True)
  class SchemaMigration:
      version: int
      name: str
      apply: Callable[[sqlite3.Connection], None]
  ```
- **版本定义**：
  - `v0`（历史 pre-M3 数据库）：`PRAGMA user_version == 0`，包含 5 张基础表（`job_manifest`、`detector_checkpoint`、`keyframes`、`batches`、`merged_document`），不含 `batches.cache_fingerprint` 与 `schema_migrations`。
  - `v1`（`baseline_core_tables`）：逐条执行 `conn.execute(...)` 幂等创建 5 张基础表及基础索引 + `schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)`。
  - `v2`（`batches_cache_fingerprint`）：通过 `PRAGMA table_info(batches)` 幂等检查，若缺失 `cache_fingerprint` 列则执行 `ALTER TABLE batches ADD COLUMN cache_fingerprint TEXT`；创建索引 `CREATE INDEX IF NOT EXISTS idx_batches_fingerprint ON batches (cache_fingerprint)`。
- **迁移执行铁律（解决 P0-1）**：
  1. **严禁 `executescript()`**：所有迁移函数 `SchemaMigration.apply(conn)` 必须使用逐条 `conn.execute(...)`，严禁调用 `conn.executescript(...)`（防止 Python `sqlite3` 隐式 `COMMIT` 破坏 DDL 回滚语义）。
  2. **PRAGMA 顺序与连接配置**：打开初始化连接时显式设置 `isolation_level=None`（手动控制事务边界），**必须先执行 `PRAGMA busy_timeout = 30000`**，再依次执行 `PRAGMA journal_mode = WAL`、`PRAGMA foreign_keys = ON`、`PRAGMA synchronous = NORMAL`。
  3. **并发安全的两阶段版本号校验**：
     - 快速路径：读取 `current = int(conn.execute("PRAGMA user_version").fetchone()[0])`。
     - 若 `current > SCHEMA_VERSION` 或 `current < 0`：立即抛出 `StateStoreError`（明确提示库版本高于当前支持的 `SCHEMA_VERSION` 或非法，需升级 `video-scribe`），严禁写入或降级。
     - 若 `current == SCHEMA_VERSION`：直接完成初始化返回（无写锁开销）。
     - 若 `current < SCHEMA_VERSION`：在显式 `BEGIN IMMEDIATE` 获取写锁后，**二次复读 `current = int(conn.execute("PRAGMA user_version").fetchone()[0])`**（防止并发打开同一 `state.db` 时重复迁移或读后升锁撞 `SQLITE_BUSY`）；再次校验 `current > SCHEMA_VERSION` / `current < 0`；随后对 `MIGRATIONS` 中每个 `m.version > current` 按序执行：
       - `m.apply(conn)`；
       - `INSERT OR REPLACE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)`；
       - `conn.execute(f"PRAGMA user_version = {int(m.version)}")`；
       - 单事务 `COMMIT`（若任意迁移失败立即 `ROLLBACK` 并包装为 `StateStoreError` 抛出，保证 `user_version` 与全部 DDL 原子回滚，不留半迁移态）。
  4. 暴露只读辅助方法 `store.schema_version() -> int`，返回当前数据库的 `PRAGMA user_version`。
- **载荷级迁移钩子（Payload Migrator Hook）**：
  - 定义 `PayloadMigrator = Callable[[dict[str, Any]], dict[str, Any]]` 与表级注册表 `_PAYLOAD_MIGRATORS: dict[str, tuple[PayloadMigrator, ...]]`（默认各表为空元组，提供 `migrate_table_payload(table_name, payload_json)` 辅助函数）。
  - 仅在对应表注册了非空迁移器时解析 dict → 顺序应用 → `model_validate`；空注册表走零开销 `model_validate_json` fast-path。

### 2.2 线程隔离、Windows 句柄安全的可重入连接复用（解决 P0-2 & P1-2）

- **每线程隔离状态**：
  - 使用 `self._thread_local = threading.local()` 维护每个线程独立的会话状态（`conn: sqlite3.Connection | None`、`depth: int`、`savepoint_seq: int`、`in_tx: bool`），彻底消除多线程共享同一 `JobStore` 实例（含无锁只读方法与并发 `save_batch`）时的跨线程连接冲突。
- **`store.session()` 与 `with store:` 生命周期**：
  1. `JobStore.__enter__` / `__exit__` 内部复用 `store.session()` 的进入/退出逻辑，支持同线程嵌套重入（`depth` 递增/递减）。
  2. **最外层 `session()` 进入时**：以 `isolation_level=None` 打开连接，先设 `PRAGMA busy_timeout = 30000`、`PRAGMA foreign_keys = ON`、`PRAGMA synchronous = NORMAL`，并显式执行 `BEGIN` 开启外层根事务（保证内层 `RELEASE SAVEPOINT` 不会提前 `COMMIT`）。
  3. **内层 `_connect()` 复用路径**：当当前线程处于活跃 `session()` 内时，生成唯一保存点名 `sp = f"vs_sp_{state.savepoint_seq}"`（单调递增），执行 `SAVEPOINT {sp}` 后 yield 该连接：
     - 正常退出：执行 `RELEASE SAVEPOINT {sp}`；
     - 异常退出：**必须依次执行 `ROLLBACK TO SAVEPOINT {sp}` 与 `RELEASE SAVEPOINT {sp}`**（从 SQLite 保存点栈中弹出，防止泄漏），再重抛异常。
  4. **最外层 `session()` 退出时**：
     - 无异常：执行 `COMMIT`；
     - 有异常：执行 `ROLLBACK`；
     - `finally`：始终 `conn.close()` 并清空当前线程 `_thread_local` 状态，保证零句柄驻留。
  5. **裸调用路径（不在 `session()` 内）**：如 `JobStore(work_dir).load_keyframes()` / `summary()`，`_connect()` 单次打开连接（同样遵循 `busy_timeout` 先行）、事务提交/回滚，并在 `finally` 中**立即 `conn.close()`**，保证 Windows 下紧接 `shutil.rmtree` 零 `WinError 32`。
  6. **JSON 镜像一致性（P1-2 + 嵌套会话延迟落盘）**：在 `_thread_local` 会话状态中维护 `post_commit: list[Callable[[], None]]` 回调队列。`save_batch`、`save_manifest`、`save_merged_document`、`delete_batches_from_index` 等写操作在 `self._lock` 内执行 SQLite 写操作后，将原子写入/删除 JSON 镜像（`batches/batch_XXXX.json`、`manifest.json`、`merged_document.json`）注册到当前会话的 `post_commit` 队列中；**仅在最外层事务 `COMMIT` 成功后**按序刷盘/清理镜像（若外层事务 `ROLLBACK`，直接丢弃 `post_commit` 队列），彻底杜绝嵌套 `session()` 回滚导致的镜像文件撕裂。
  7. `store.close()` 幂等关闭当前线程若仍持有的会话连接（正常上下文退出已自动关闭）。

### 2.3 `batches` 表的 `cache_fingerprint` 列同步

- `save_batch(result: BatchRecognitionResult)` 同时写入 `payload = result.model_dump_json()` 与 `cache_fingerprint = result.cache_fingerprint`（允许 `NULL`）。
- `load_batch(batch_id)` / `load_batches()` 反序列化后，若 JSON payload 中 `cache_fingerprint` 为 `None` 但 SQLite 表列 `cache_fingerprint` 非空，则以表列值补全。

---

## 3. 支柱二：VLM 批次缓存指纹契约

### 3.1 Schema 扩展（`src/video_scribe/schemas/document_ir.py`）

在 `BatchRecognitionResult` 新增 1 个向后兼容字段：

```python
class BatchRecognitionResult(BaseModel):
    ...
    cache_fingerprint: str | None = None
```

- 默认值 `None`：100% 兼容历史 `state.db`、历史 `batches/batch_*.json`、`import_batches` 外部导入与全部既有单测。

### 3.2 指纹计算与匹配规则（`src/video_scribe/recognition/batcher.py`）

新增两个模块级纯函数：

```python
CACHE_FINGERPRINT_VERSION = "v1"

def compute_recognition_cache_fingerprint(
    config: RecognitionConfig,
    *,
    prompt_text: str | None = None,
    photo_enhance: str | None = None,
) -> str:
    """Compute a deterministic, secret-free fingerprint for VLM batch cache keys."""
```

- **参与规范哈希的字段**（`json.dumps(..., sort_keys=True, separators=(",", ":"))` → SHA-256 前 32 hex，前缀 `f"{CACHE_FINGERPRINT_VERSION}:"`）：
  1. `"provider"`: `str(config.provider).strip().lower()`
  2. `"model"`: `str(config.model or "").strip()`
  3. `"photo_enhance"`: `str(photo_enhance if photo_enhance is not None else config.photo_enhance).strip().lower()`
  4. `"prompt_hash"`: `hashlib.sha256((SYSTEM_PROMPT if prompt_text is None else prompt_text).encode("utf-8")).hexdigest()[:16]`
  5. `"image_detail"`: `str(config.image_detail).strip().lower()`
  6. `"max_image_long_edge"`: `int(config.max_image_long_edge)`
  7. `"temperature"`: `round(float(config.temperature), 4)`
  8. `"anchor_mode"`: `bool(config.use_sequential_anchor or config.concurrency == 1)`（纳入锚点模式，因 `batcher.py` 据此向 `batch_0001+` 注入 `ANCHOR CONTEXT`）
- **明确排除项**：`api_key`（严禁任何密钥派生进入持久文件/DB）、`base_url`、`request_timeout_sec`、`max_retries`、`max_cost_usd`、`batch_size_*`（分批边界由 `frame_ids` 精确覆盖）。

```python
def cache_fingerprint_matches(
    cached_fingerprint: str | None,
    expected_fingerprint: str,
    *,
    allow_legacy_unfingerprinted: bool = True,
) -> bool:
    if cached_fingerprint is None or not cached_fingerprint.strip():
        return allow_legacy_unfingerprinted
    return cached_fingerprint == expected_fingerprint
```

### 3.3 `BatchRecognizer` 预算口径与打标不变量（解决 P0-3）

1. **`BatchRecognizer.__init__`**：
   - 计算 `self.cache_fingerprint: str = cache_fingerprint or compute_recognition_cache_fingerprint(config)`。
2. **`BatchRecognizer._cached(plan)`**：
   - 命中条件：`cached is not None` AND `cached.frame_ids == expected_frames` AND `cache_fingerprint_matches(cached.cache_fingerprint, self.cache_fingerprint)`。
   - 若命中旧无指纹缓存（`cached.cache_fingerprint is None`），复用并记录 `cached (legacy)`；若指纹非空且不匹配，视为缓存未命中（返回 `None`）并在 progress 报告指纹变更触发重跑（绝不含密钥）。
3. **预算基线防双计（解决 P0-3）**：
   - 在 `run_async()` 中完成 `plans` 规划并清理 superseded 批次后，预算基线 `spent` **不再**无条件求和 `store.load_batches()` 全量旧表，而是仅统计**本轮 `plans` 中实际命中 `_cached(plan)` 的复用批次费用之和**（`round(sum(b.cost_usd for b in matched_cached_batches), 6)`）。
   - 含义说明：
     - 同一指纹中途打断再续传：已完成的同指纹批次全部命中复用，其 `cost_usd` 计入 `spent`，新批次继续累加并受 `max_cost_usd` 严格保护；
     - 切换模型/参数导致指纹失效重跑：即将被覆盖重跑的旧模型批次不计入本轮 `spent`，杜绝旧/新模型成本双计误触 `BudgetExceededError`；
     - 落盘后 SQLite 中同 `batch_id` 行被新结果原子覆写，`store._refresh_batch_aggregates()` 汇总当前 `batches` 表实际留存批次的真实花费（中途打断时，已重跑批次按新指纹记账，尚未覆盖批次按库内留存记账，续跑覆盖后自动收敛为新模型总花费）。
4. **落盘自动打标**：
   - 每次 `backend.recognize_batch(...)` 返回后、调用 `self.store.save_batch(...)` 前，统一打标 `cache_fingerprint=self.cache_fingerprint`（若尚未一致），零侵入 `RecognizerBackend` Protocol。

### 3.4 `pipeline_scan_extract.py` / `pipeline.py` 集成不变量（解决 P0-4 & P1-1）

1. **`photo_enhance` 端到端透传（解决 P0-4 漏洞 B）**：
   - `VideoScribePipeline._build_recognizer(self, *, photo_enhance: str | None = None) -> RecognizerBackend`（及 `PipelineHost._build_recognizer` 协议）新增可选 keyword `photo_enhance: str | None = None`；非 `None` 时基于 `effective.model_copy(update={"photo_enhance": photo_enhance})` 构造 `OpenAIVLMRecognizer` / `SidecarRecognizer`（零参调用 100% 兼容既有单测）。
   - `run_recognition_stage`（以及内部辅助 `run_recognition_stage_with_reuse_flag`）新增可选 keyword `photo_enhance: str | None = None`；构造有效配置 `effective_rec = host.config.recognition.model_copy(update={"photo_enhance": photo_enhance})`（若非 `None`），并同时用于 `compute_recognition_cache_fingerprint(effective_rec)`、`BatchRecognizer(..., effective_rec)` 与调用 `host._build_recognizer(photo_enhance=photo_enhance)`（通过 `_accepts_keyword` 兼容自定义 host mock）。
   - `continue_job` 与 `extract_from_scan` 均将**原始入参 `photo_enhance=photo_enhance`**（而非回落到 `ingest.photo_enhance` 的 `enhance_mode`）传给 `run_recognition_stage`，确保调用方未显式覆写时完整保留 `host.config.recognition.photo_enhance`；仅向 `run_stitching_stage` 继续传入 `enhance_mode`。
2. **精确分批边界 + 指纹 fast-path 校验（解决 P1-1）**：
   - `run_recognition_stage` 的 `fully_cached` 检查改用 `planned = plan_batches(keyframes, batch_size=...)` 逐批比对：`len(cached_batches) == len(planned)` 且每批 `batch.batch_id == plan.batch_id`、`batch.batch_index == plan.batch_index`、`batch.frame_ids == [kf.frame_id for kf in plan.keyframes]`、`cache_fingerprint_matches(batch.cache_fingerprint, expected_fp)`。防止仅改 `batch_size_*` 时误走 fast-path。
3. **跨中断防陈旧 `merged_document` 复用（解决 P0-4 漏洞 A）**：
   - `continue_job` 在调用 `run_recognition_stage` **之前**先记录 `prior_stage = manifest.current_stage`。
   - Stage 4 仅在满足 `prior_stage in _REVISABLE_STAGES`（即 `{StageName.STITCH, StageName.EXPORT, StageName.DONE}`）**AND** Stage 3 本轮 `reused_all_cached is True` 时，才传递 `reuse_stored_document=True`；其余任何情况（含“切模型跑完 Stage 3 后在 Stage 4 前中断再 resume”、`import_batches(..., run_stitch_export=False)` 后 resume、部分重跑、全量重跑）一律传递 `reuse_stored_document=False`，强制使用最新批次重新缝合并更新 `merged_document.json`。
4. **已知边界声明（P1-4）**：
   - `src/video_scribe/batch.py`（`batch_extract` 合集编排）中的 `_compute_extract_options_fingerprint` 尚未纳入 VLM 模型指纹，属 M3 白名单外已知范围边界，不在此里程碑修改。

---

## 4. 支柱三：Web Studio 轻/重双车道队列与同 `job_id` 互斥契约

### 4.1 车道分类与纯辅助函数（`src/video_scribe/web/job_models.py`，解决 P0-5 行数与方法名）

```python
JobLane = Literal["light", "heavy"]

def classify_job_lane(source_kind: str, options: Mapping[str, Any]) -> JobLane:
    """Route fast interactive work to the light lane and heavy extractions to the heavy lane."""
    if source_kind == "batch_collection":
        return "heavy"
    operation = str(options.get("operation") or "extract")
    if operation in {"revise_patch", "revise_vlm"}:
        return "light"
    if operation == "extract" and options.get("action") == "scan":
        return "light"
    return "heavy"
```

- `StudioJobRecord` 新增带默认值的字段 `lane: JobLane = "heavy"`；`to_summary_dict()` 与 `to_detail_snapshot()` 增补只读字段 `"lane": self.lane`（不破坏任何既有字段）。
- 将纯队列操作辅助函数（如 `pop_next_runnable_job_id(queue, jobs, running_job_ids)`、`remove_all_from_queue(queue, job_id)`、`drain_queued_jobs_for_shutdown(queues, jobs)`）下沉到 `src/video_scribe/web/job_models.py`（当前 746L），确保 `src/video_scribe/web/job_manager.py`（当前 882L）改造后仍严格保持 **`≤ 900` 行**、单函数 **`≤ 150` 行**！

### 4.2 双车道调度、非队头阻塞与同 `job_id` 互斥（`src/video_scribe/web/job_manager.py`，解决 P0-5 & P1-3）

1. **双队列与双工作线程**：
   - `self._heavy_queue: deque[str] = deque()`，并保持 `self._queue = self._heavy_queue`（同一 `deque` 对象引用）。
   - `self._light_queue: deque[str] = deque()`。
   - `self._heavy_worker: threading.Thread | None = None`、`self._light_worker: threading.Thread | None = None`。
   - **`_worker` 只读/可写 `@property`**：`@property def _worker(self) -> threading.Thread | None: return self._heavy_worker`（及对应 `@_worker.setter`），确保线程重建后 `manager._worker` 永不与 `_heavy_worker` 失步！
   - `self._running_job_ids: set[str] = set()`：在 `self._cond`（共享 `self._lock`）保护下追踪两个车道当前正在执行的 `job_id` 以及同步 `export_more` 正在导出的 `job_id`。
   - `active_job_ids()` 返回 `status in {"queued", "running", "scanning", "extracting"}` 的集合并与 `self._running_job_ids` 取并集（P1-3）。
2. **入队路由**：
   - `submit()` 与 `_enqueue_existing_or_new_record_locked()` 通过 `lane = classify_job_lane(record.source_kind, record.options)` 设置 `record.lane = lane`，入队对应队列，调用 `self._ensure_worker_locked(lane)`。
   - `_ensure_worker_locked(self, lane: JobLane = "heavy") -> None`：无参调用拉起 `_heavy_worker`（命名 `vs-studio-worker-heavy`）；`lane == "light"` 拉起 `_light_worker`（命名 `vs-studio-worker-light`）。100% 兼容 `test_phase14_m1.py` 中 `manager._queue.append(job_id); manager._ensure_worker_locked()` 写法。
3. **非队头阻塞（Non-HOL）出队与同 `job_id` 互斥（解决 P0-5）**：
   - 在 `_worker_loop(lane)` 持 `self._cond` 锁内调用 `pop_next_runnable_job_id(queue, self._jobs, self._running_job_ids)`：
     - 顺次扫描 `queue`：
       - 若条目对应的 `record is None` 或 `record.status != "queued"`：直接从 `queue` 剔除（清理过期条目）；
       - 若 `job_id in self._running_job_ids`：保留在 `queue` 中跳过，继续检查队内后续其他 `job_id`（彻底消除同车道 HOL 队头阻塞！）；
       - 找到首个不在 `_running_job_ids` 中的 `queued` 条目：将其从 `queue` 移除并返回。
     - 若返回 `None`：
       - 若 `self._stopping` 且 `queue` 为空：退出工作线程；
       - 否则 `self._cond.wait(timeout=0.5)`（彻底消除忙等空转，当占用的 `job_id` 退出或新任务入队时由 `notify_all()` 立即唤醒）。
   - 拿到可执行 `job_id` 后（仍在 `self._cond` 锁内）：将 `job_id` 加入 `self._running_job_ids`，置 `record.status = "running"`、`record.stage = "init"`、`record.active_run_id = run_id`，登记 `self._active_tokens[job_id] = (run_id, cancel_token)`。
   - 任务结束后在 `finally`（持 `self._cond` 锁内）：从 `self._running_job_ids` 移除 `job_id`，按代际守卫清理 `_active_tokens` 与 `record.active_run_id`，并调用 `self._cond.notify_all()` 立即唤醒可能在等待该 `job_id` 退避结束的下一代任务！
4. **M1 `paused` 退避期 `resume_job` 兼容性与入口互斥边界（解决 P0-5 & P1-3）**：
   - **保留 M1 语义**：`resume_job()` 仅在 `record.status in {"queued", "running"}` 时报 `409 already_running`；当 `record.status == "paused"` 即使前一代 `run1` 仍在退避（`job_id in _active_tokens` / `_running_job_ids`），仍允许返回 `202` 并入队，待 `run1` 退出释放 `_running_job_ids` 后由工作线程无缝拉起 `run2`（100% 保持 `test_web_resume_during_unwind_runs_second_generation` 绿灯）。
   - **严格互斥入口**：`submit`、`confirm_extract`、`rescan_job`、`revise_job`、`export_more` 均拒绝 `record.status in {"queued", "running"}` OR `validated_id in self._active_tokens` OR `validated_id in self._running_job_ids`。**异常类型对齐**：`submit()` 命中 `_jobs` / `_active_tokens` / `_running_job_ids` 冲突时必须抛出 `FileExistsError`（与 `routes_jobs.py` 映射 `409 Conflict` 对齐，避免抛 `JobBusyError(RuntimeError)` 被误映射为 `503 server_shutting_down`）。
   - **`export_more` 完整保护（P1-3）**：在 `self._cond` 锁内同时检查 `self._stopping or self._stopped`（若正在停服抛 `RuntimeError("Server is shutting down")`）及上述占用状态；通过后立即 `self._running_job_ids.add(validated_id)`，将后续文件存在性校验、`reexport_job` 与产物收集包裹在 `try ... finally` 中（确保任何异常路径都能在 `self._cond` 锁内 `discard(validated_id)` 并 `notify_all()`）。
5. **控制操作与有界优雅停服**：
   - `_interrupt_job()` 调用 `remove_all_from_queue()` 清除 `self._heavy_queue` 与 `self._light_queue` 中所有匹配的 `validated_id`（防重复项残留），并触发 `self._active_tokens.get(validated_id)` 的取消令牌。
   - `begin_shutdown()` 排空 `self._heavy_queue` 与 `self._light_queue` 中全部未启动 `queued` 任务（置 `cancelled`、清理暂存 `patch_path`），并向所有活跃令牌广播 `reason="shutdown"` 取消。
   - `stop(timeout: float = 5.0)` 使用统一截止时间 `deadline = time.monotonic() + max(0.0, float(timeout))`，依次 `join` `_heavy_worker` 与 `_light_worker`（均跳过当前线程本身，每次传入 `max(0.0, deadline - time.monotonic())`），总等待时间严格有界。

---

## 5. 并行施工切片与文件所有权白名单（模式 C）

| 轨道 | 负责角色 | 允许修改文件白名单（严格互不相交） | 核心验收单测 |
| :--- | :--- | :--- | :--- |
| **Track 1（SQLite 迁移 + VLM 缓存指纹）** | DeepSeek #1 | `src/video_scribe/schemas/document_ir.py`、`src/video_scribe/state/store.py`、`src/video_scribe/recognition/batcher.py`、`src/video_scribe/pipeline_common.py`、`src/video_scribe/pipeline.py`、`src/video_scribe/pipeline_scan_extract.py`、`tests/unit/test_phase14_m3_store_and_cache.py` | 真实 v0 旧库快照升 v2 + 幂等重开 + 并发首次打开 + 未来版本拦截 + 迁移失败回滚；`session()` 连接复用 + 内层 SAVEPOINT 回滚 + 多线程并发 `save_batch` + 裸调用后立即 `shutil.rmtree` 零句柄泄漏；切模型/`photo_enhance`/Prompt/锚点模式缓存失效重跑、不双计预算、跨中断强制重缝合；旧无指纹缓存兼容命中 |
| **Track 2（Web Studio 轻/重双车道队列）** | DeepSeek #2 | `src/video_scribe/web/job_models.py`、`src/video_scribe/web/job_manager.py`、`tests/unit/test_phase14_m3_dual_lane.py` | 重车道阻塞期间轻车道 `scan` / `revise_patch` `< 1s` 并发完成；非队头阻塞验证（A 任务占锁时同车道 B 任务不被卡住）；同 `job_id` 跨车道与 `export_more` 严格互斥；`paused` 退避期 `resume_job` 兼容；双车道 `cancel`/`pause`/`stop(timeout)` 有界收敛与 `_queue`/`_worker` 锚点兼容 |

---

## 6. M3 完成验收标准（DoD）

1. **旧库平滑迁移与 Windows 句柄安全**：手工构造 `PRAGMA user_version = 0` 且无 `cache_fingerprint` 列的 legacy `state.db` 快照，经 `JobStore(work_dir)` 打开后平滑迁移至 `user_version == 2`，历史数据 100% 无损读回；高于 `SCHEMA_VERSION` 的库明确抛出 `StateStoreError`；裸调用 `JobStore(dir).load_keyframes()` / `summary()` 后立即 `shutil.rmtree` 在 Windows 下零 `WinError 32`。
2. **缓存指纹防脏复用、预算准确且兼容旧缓存**：
   - Model A 跑通后切 Model B（或改 `photo_enhance` / `provider` / `anchor_mode`）执行 `resume`，自动缓存未命中、不双计旧模型费用误触 `BudgetExceededError`、重跑 VLM 并重新缝合出 Model B 新文档（即使 Stage 3 后中断再续跑也不复用 Model A 旧 `merged_document`）；
   - 未带 `cache_fingerprint` 的 legacy / imported 缓存仍可零 VLM 成本复用。
3. **双车道防饿死、非 HOL 阻塞与同 Job 互斥**：
   - 重车道被长耗时任务占据时，轻车道 `scan` 与 `revise_patch` 并发入队并在 `< 1s` 内完成返回；
   - 同 `job_id` 不允许在双车道或 `export_more` 中并发执行，同时保持 `paused` 退避期 `resume_job` 202 排队续跑兼容；
   - `stop(timeout=...)` 总耗时严格受 `timeout` 约束且无遗留活跃线程。
4. **全量质量门禁绿灯**：
   - `uv run pytest` 全量通过（含 M1/M2/M3 及全部 adversarial/integration 测试）；
   - `uv run ruff check src tests packaging` 0 错误；
   - `uv run mypy` 四矩阵（`win32`/`linux` × `3.11`/`3.12`）0 错误；
   - 所有改动模块维持 `≤ 900L`、单函数 `≤ 150L`。
