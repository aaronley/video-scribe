# 03 · Phase 4 审阅回修闭环契约（Revision Loop Contract）

> 文档状态：Locked v1.1 (Hydrogen APPROVED, 0 P0 / 0 P1)
> 发起人：Neon（主控架构师）
> 审查人：Hydrogen（独立冷上下文契约审查）

---

## 1. 目标与边界

打通 **离线审阅 → 精准定位 → 原子回修 → 一键级联重导出 → 报告复核** 闭环，覆盖三种使用路径：
1. **离线规划（`--plan-only`，零 VLM）**：读取 `video-scribe-review/1.0|1.1` JSON，解析全部待处理项（`flagged` 或非空 `note`），输出结构化脱水 `revision_plan.json`（含目标块完整 IR、邻近上下文、对应源关键帧路径与图资产路径），可直接交给 AI Agent 精准修订。当 `actionable_items` 为空时，输出 `targets: []` 并以退出码 `0` 正常结束。
2. **原子补丁回修（`--apply-patch <patch.json>`，零 VLM）**：对已存储的 `MergedDocument` 执行**两阶段全量预校验与内存准备**后原子落盘（支持修改块字段、删除误识别块、自动重新裁剪修改过 `figure_bbox` / `figure_frame_id` 的图表 PNG），追加审计历史 `revision_history.json`，并默认一键级联重导出文档与交互式 HTML 报告。
3. **可选局部 VLM 返工（`--vlm`，显式启用）**：仅将 `actionable_items` 涉及的少数块 + 审阅批注 + 对应源关键帧发送给 VLM（或注入的 `BlockReviserFn`）生成 `BlockPatch`，**每块通过完整干跑校验后才原子落盘至 `revision_cache.json`**（防止坏结果污染缓存并保证断点续传零重复消耗），全部生成后复用同一条原子补丁路径落盘重导出。当 `actionable_items` 为空时，执行零 VLM 调用的干净空操作（不写历史、不报错、退出码 `0`）。

### 严格不变量（非破坏性约束）
- **零改动冻结核心契约**：不修改 `src/video_scribe/schemas/` 与 `src/video_scribe/state/store.py` 现有表结构与模型字段。
- **稳定 `block_id`**：补丁更新与删除操作**不重排其他块的 `block_id`**，防止浏览器 `localStorage` 中其他块的审阅进度错位。
- **路径 containment 与禁止副作用建库**：
  - 凡从外部 JSON（`review.job_id` / `patch.job_id`）推断 `work_root / job_id` 时，必须先校验 `job_id` 为纯目录名（非空、不含 `/`、`\`、`..`、`\x00`、盘符/根路径），且 `(work_root / job_id).resolve().is_relative_to(work_root.resolve())`。
  - 在实例化 `JobStore(work_dir)` **之前**，必须先检查 `work_dir.is_dir()` 且 `(work_dir / "state.db").is_file()`，防止错误 `job_id` 或误路径触发 `JobStore.__init__` 提前创建空 `keyframes/`/`batches/`/`assets/`/`state.db` 目录污染。
  - 加载 `manifest` 后必须校验 `manifest.current_stage in {StageName.STITCH, StageName.EXPORT, StageName.DONE}`（与 `re_export`/`generate_report` 保持一致），拒绝在未完成拼接的陈旧状态上修订。
- **两阶段全有或全无（True Atomicity）**：
  - Phase 1（纯内存校验与图像编码）：完成全部 `BlockPatch` 校验、关键帧路径 containment 校验、图像解码与内存 PNG 字节缓冲区裁剪、整篇 `MergedDocument.model_validate(...)` 校验；任意一步失败立即抛出 `RevisionError`，**磁盘零写入**。
  - Phase 2（原子提交）：依次原子替换所有新裁剪 PNG（临时文件 + `os.replace`）、`store.save_merged_document(updated_doc)`、原子写入 `revision_history.json`。
- **严格零 XSS / 零外网**：HTML 报告新增的导入审阅 JSON、修订徽章与筛选器严禁 `innerHTML`/`insertAdjacentHTML`/`outerHTML`/`eval` 或任何外部请求。

---

## 2. 数据契约（`src/video_scribe/revision.py`）

新增独立模块 `src/video_scribe/revision.py`，使用 Pydantic v2 定义以下版本化契约与异常 `RevisionError(PipelineError)`：

### 2.1 输入审阅文档：`ReviewDocument`（兼容 `video-scribe-review/1.0` & `1.1`）
- `schema_id: Literal["video-scribe-review/1.0", "video-scribe-review/1.1"]`（JSON 键名 `"schema"`，`model_config = ConfigDict(extra="ignore", populate_by_name=True)`）。
- `job_id: str`：非空字符串；加载时必须与目标任务 `manifest.job_id`（或 `document.job_id`）严格相等，否则抛出 `RevisionError`。
- `ReviewItem`：
  - `block_id: str`（非空）
  - `status: Literal["verified", "flagged", "noted"] | None = None`（显式兼容 v1.1 的 `"noted"`）
  - `note: str = ""`
  - 可选元数据：`batch_id`, `frame_ids`, `timestamp_label`, `block_type`, `risk_tags`, `excerpt`, `reviewed_at`
- `items: list[ReviewItem] = []`、`actionable_items: list[ReviewItem] = []`。
- 提取待修项规则 `extract_actionable_items(review)`：
  - 先读取 `actionable_items`（若存在），再合并 `items` 中满足 `status == "flagged"` 或 `note.strip() != ""` 的项；
  - 按 `block_id` 去重（同名项优先保留非空 `note` 与更明确的 `status`：`"flagged"` > `"verified"` > `"noted"` > `None`），并按当前 `MergedDocument.blocks` 顺序排序（缺失块排在末尾并记入 `missing_block_ids`）。

### 2.2 修订计划：`RevisionPlan`（`video-scribe-revision-plan/1.0`）
```json
{
  "schema": "video-scribe-revision-plan/1.0",
  "job_id": "phase3_sample",
  "work_dir": "work/phase3_sample",
  "review_path": "review.json",
  "generated_at": "2026-11-28T04:30:00+00:00",
  "summary": {
    "total_actionable": 1,
    "matched_blocks": 1,
    "missing_block_ids": [],
    "affected_batches": ["batch_0004"]
  },
  "targets": [
    {
      "block_id": "blk_00044",
      "order": 43,
      "block_type": "figure",
      "status": "flagged",
      "note": "未能完全还原原图",
      "batch_id": "batch_0004",
      "frame_ids": ["kf_00016", "kf_00017", "kf_00018"],
      "timestamp_label": "01:00.5",
      "keyframe_paths": ["work/phase3_sample/keyframes/kf_00016.png"],
      "figure_frame_id": "kf_00017",
      "figure_asset_path": "work/phase3_sample/assets/fig_002.png",
      "current_block": { "...完整 DocumentBlock 字典..." },
      "context_before": {"block_id": "blk_00043", "block_type": "paragraph", "excerpt": "..."},
      "context_after": {"block_id": "blk_00045", "block_type": "paragraph", "excerpt": "..."}
    }
  ]
}
```
- `keyframe_paths` 仅收录同时满足 `path.is_file()` 且 `path.resolve().is_relative_to((work_dir / "keyframes").resolve())` 的源帧文件（若存在 `figure_frame_id` 则优先置于首位并去重）。
- `figure_asset_path` 仅在解析结果严格位于 `(work_dir / "assets").resolve()` 内且文件存在时返回，否则为 `None`。

### 2.3 修订补丁：`RevisionPatch`（`video-scribe-revision-patch/1.0`）
```json
{
  "schema": "video-scribe-revision-patch/1.0",
  "job_id": "phase3_sample",
  "review_path": "review.json",
  "edits": [
    {
      "block_id": "blk_00044",
      "action": "update",
      "fields": {
        "mermaid_code": "flowchart LR\n...",
        "figure_bbox": {"x1": 0.24, "y1": 0.27, "x2": 0.78, "y2": 0.91},
        "text": "..."
      },
      "reason": "补齐右侧说明与 3 轮子图",
      "review_note": "未能完全还原原图"
    }
  ]
}
```
- **`job_id` 强制校验**：若 `patch.job_id` 存在，必须与目标任务 `manifest.job_id`（或 `document.job_id`）一致；若缺失则必须由显式 CLI `job_id` 或 `--work-dir` 指定目标任务。
- **`patch.review_path` 仅为只读审计元数据**（绝不自动将其当作文件路径打开读取）；若同时通过 `--review <path>` 传入审阅文件，则校验 `review.job_id == manifest.job_id` 且审计记录优先记录 `--review` 路径（并自动回填未手写 `review_note` 的对应批注文本）。
- **严格字段白名单 `BlockPatchFields`（`ConfigDict(extra="forbid")`）**：
  - 允许字段（共 13 项）：
    - 非空字段（拒绝显式传 `null`）：`block_type: BlockType`、`text: str`、`table_headers: list[str]`、`table_rows: list[list[str]]`、`equation_display: bool`、`confidence: float`（`[0.0, 1.0]`）
    - 可空字段（通过 `model_fields_set` 区分“未提供”与“显式设为 `null` 清空”）：`heading_level: int | None`（`1..6`）、`heading_numbering: str | None`、`code_language: str | None`、`figure_type: FigureType | None`、`figure_bbox: NormBBox | None`、`figure_frame_id: str | None`、`mermaid_code: str | None`
  - **显式禁止字段**：`block_id`、`figure_asset_path`、`provenance`（被 `extra="forbid"` 直接拒绝）。
- **单块与整篇语义校验规则**：
  - `edits` 非空；`block_id` 不可重复；每个 `block_id` 必须存在于当前 `MergedDocument.blocks`。
  - `action == "update"` 时 `fields.model_fields_set` 必须非空；`action == "delete"` 时 `fields` 必须为空（`None` 或空 `model_fields_set`）。
  - **跨 `block_type` 转换清理**：当 `block_type` 从 `figure` 改为非 `figure` 时，若未显式提供，自动清空陈旧的 `figure_type`、`figure_bbox`、`figure_frame_id`、`figure_asset_path`、`mermaid_code`；改为 `heading` 时确保 `heading_level` 有效（默认 `2`）；非 `figure` 块禁止设置非空 `figure_bbox`/`figure_frame_id`/`mermaid_code`（抛出 `RevisionError`）。
  - **Mermaid 语法校验**：若最终块存在非空 `mermaid_code`，必须通过 `validate_mermaid_syntax()`，失败抛出 `RevisionError`；若之前 `doc.warnings` 中存在针对该 `block_id` 的 `"Cleared invalid mermaid_code on <block_id>:"` 告警且本次已提供合法 `mermaid_code`，则清理该条过期告警（其余历史拼接告警保留）。
  - **两阶段原子图表重裁剪**：
    - 触发条件：最终 `block_type == BlockType.FIGURE` 且 `figure_bbox` 或 `figure_frame_id` 在 `fields.model_fields_set` 中且变更后需要裁剪：
      - 若更新了 `figure_frame_id` 且有效 `figure_bbox` 为 `None`，抛出 `RevisionError`（无法在无框情况下裁剪）；
      - 若仅清除了 `figure_bbox: null`（无新裁剪），保留现有 `figure_asset_path` 或允许降级；若提供了有效 `figure_bbox`，按 `effective_frame_id = block.figure_frame_id or (block.provenance.frame_ids[0] if block.provenance and block.provenance.frame_ids else None)` 解析源帧，必须存在于已扫描 `keyframes`，且 `Path(kf.image_path)` 必须存在并严格满足 `resolve().is_relative_to((work_dir / "keyframes").resolve())`。
      - **阶段 1（内存裁剪）**：用 Pillow 打开源图、按 `[0, 1]` 像素坐标裁剪并编码 PNG 字节到 `io.BytesIO()`，**不写盘**。
      - **目标文件名安全分配**：
        - 若当前块已有 `figure_asset_path` 且为单文件名 `assets/<name>.png`（满足 `Path(name).name == name`、`(assets_dir / name).resolve().is_relative_to(assets_dir.resolve())`）且**未被文档中其他块共享引用**，则复用该文件名；
        - 否则扫描 `work_dir/assets/` 已有文件与 `doc.blocks` 中所有 `figure_asset_path` 的最大 `fig_NNN.png` 序号并分配 `fig_{max+1:03d}.png`（并在本批次多个新图间递增防碰撞）。
      - **阶段 2（原子写盘）**：仅在全部编辑的 `DocumentBlock.model_validate` 与整篇 `MergedDocument.model_validate` 通过后，将内存 PNG 字节通过临时文件 + `os.replace` 写入目标路径。
  - **标题同步（P1-4）**：无论修改、改类型还是删除，每次补丁后一律从最终 `doc.blocks` 中第一个非空 `BlockType.HEADING` 块重算 `doc.title`（若无标题块则置为 `""`），确保 `export/markdown.py` 不会回注已删除的陈旧标题。（注：文档标题变更会相应更新导出文件前缀 `output_stem(doc)`，并在 `RevisionApplyResult.export_result` 中返回最新产物路径。）

### 2.4 修订历史：`RevisionHistory`（`<work_dir>/revision_history.json`）
```json
{
  "schema": "video-scribe-revision-history/1.0",
  "job_id": "phase3_sample",
  "revisions": [
    {
      "revision_id": "rev_0001",
      "applied_at": "2026-11-28T04:35:00+00:00",
      "source": "patch",
      "review_path": "review.json",
      "entries": [
        {
          "block_id": "blk_00044",
          "action": "update",
          "changed_fields": ["figure_bbox", "mermaid_code", "text"],
          "reason": "补齐右侧说明与 3 轮子图",
          "review_note": "未能完全还原原图"
        }
      ]
    }
  ]
}
```
- `source`: `"patch" | "vlm"`。
- 原子写入 `<work_dir>/revision_history.json`（`_write_json_atomic`），绝不写入 API Key 或整图 base64。

### 2.5 `--vlm` 局部返工断点缓存（`<work_dir>/revision_cache.json`）
- **快速失败预检**：在发起任何 VLM 请求前，先校验全部目标 `block_id` 存在于当前 `MergedDocument`（若有未知 `block_id`，立即抛出 `RevisionError`，零 API 消耗）；若 `actionable_items` 为空，直接返回 `RevisionApplyResult(revision_id=None, source="noop", applied_block_ids=[], ...)` 空操作结果（零 VLM 调用、不写 `revision_history.json`）。
- **缓存键**：`sha256(job_id | block_id | status | review_note | model_name | canonical_json(current_block) | frame_ids)`。
- **防投毒单块干跑校验**：VLM（或注入 `BlockReviserFn`）返回的每一条 `BlockPatch` 在写入 `revision_cache.json` **之前**，必须通过完整单块干跑校验（`BlockPatchFields` 白名单、`validate_mermaid_syntax`、`figure_frame_id` 存在于 `keyframes` 且源图可读并通过 containment 校验、`NormBBox` 裁剪干跑、`DocumentBlock.model_validate`）。校验不通过直接抛错且**严禁写入缓存**。
- **断点续传**：每块干跑通过后立即原子写入 `revision_cache.json`；中途失败重跑时命中缓存的块直接跳过网络请求。全部完成后汇总构造 `RevisionPatch` 走同一条两阶段原子提交路径（`source="vlm"`）。

---

## 3. Pipeline & CLI 契约

### 3.1 `RevisionApplyResult` 与 `VideoScribePipeline` 方法（`src/video_scribe/pipeline.py`）
```python
@dataclass(slots=True)
class RevisionApplyResult:
    job_id: str
    work_dir: Path
    revision_id: str | None          # 无变更空操作时为 None
    source: str                      # "patch" | "vlm" | "noop"
    applied_block_ids: list[str]
    deleted_block_ids: list[str]
    recropped_block_ids: list[str]
    cached_block_ids: list[str]      # --vlm 命中断点缓存的块
    warnings: list[str]
    document: MergedDocument
    history_path: Path | None
    export_result: ExportResult | None
    report_artifact: ReportArtifact | None
```
`VideoScribePipeline` 新增三个公开方法：
- `plan_revision(review_path, job_id=None, *, work_dir=None, plan_output_path=None) -> RevisionPlan`
- `apply_revision_patch(patch_source, job_id=None, *, work_dir=None, output_dir=None, review_path=None, export_options=None, run_export=True, generate_report=True, report_locale="zh", embed_keyframes=False) -> RevisionApplyResult`
- `revise_with_vlm(review_path, job_id=None, *, work_dir=None, output_dir=None, reviser=None, export_options=None, run_export=True, generate_report=True, report_locale="zh", embed_keyframes=False) -> RevisionApplyResult`
- `generate_report(...)` 增强：自动读取 `<work_dir>/revision_history.json`（若存在）；若 JSON 损坏或 schema 非法，附加告警继续渲染而不崩溃。

### 3.2 新增 CLI 命令：`video-scribe revise`（`src/video_scribe/cli.py`）
采用**唯一可选位置参数 `[JOB_ID]`**（与 `resume` / `export` / `report` 100% 一致，彻底消除 Typer 双位置参数错绑）：
```text
video-scribe revise [JOB_ID] [OPTIONS]
```
核心选项与互斥矩阵：
- `job_id`: 可选位置参数；省略时优先用 `--work-dir`，二者皆省略时从 `--review` 或 `--apply-patch` 的 `job_id` 经 containment 校验推断 `work/<job_id>`。
- 模式选项（**三选一，互斥**；多选或全未选均退出码 `2`）：
  - `--plan-only`：仅生成修订计划（必须同时传 `--review <path>`；可配 `--plan-out <path>`，默认写入 `<work_dir>/revision_plan.json`）。
  - `--apply-patch <path>`：应用补丁 JSON（可选同时传 `--review <path>` 关联原始审阅记录）。
  - `--vlm`：局部 VLM 返工（必须同时传 `--review <path>`）。
- 关联与导出选项：
  - `--review / -r <path>`：审阅 JSON 路径（`video-scribe-review/1.0|1.1`）。
  - `--plan-out <path>`：仅允许与 `--plan-only` 搭配使用；否则退出码 `2`。
  - `--work-dir <path>`、`--config / -c <path>`、`--output / -o <path>`
  - `--format / -f <md|docx|json>`（可重复）、`--diagram-mode <hybrid|crop|mermaid>`（非法枚举退出码 `2`）
  - `--no-export`、`--no-report`、`--lang / -l <zh|en>`（非法语言退出码 `2`）、`--embed-keyframes`
  - 若 `--plan-only` 同时传入 `--no-export` / `--no-report` / `--format` / `--diagram-mode` / `--embed-keyframes` 均直接报参数冲突（退出码 `2`），避免静默忽略。
  - `--json`：stdout 仅输出纯 JSON（进度信息全部走 `stderr_console`）；`--plan-only --json` 输出完整 `RevisionPlan` JSON，`--apply-patch/--vlm --json` 输出包含 `job_id / revision_id / source / applied_block_ids / deleted_block_ids / recropped_block_ids / cached_block_ids / warnings / export_artifacts / report_path` 的纯 JSON 摘要。

---

## 4. 离线 HTML 报告扩展契约（`report.py` & `inspection_report.html`）

### 4.1 报告 JSON 负载扩展（完全向后兼容 `schema_version: "1.0"`）
- `stats.revised_count: int`：当前文档中存在修订记录的块数（默认为 `0`）。
- `revisions: list[dict]`：历史修订摘要列表（默认 `[]`）。
- 每个 `block` 新增可选字段 `revision: dict | null`（该块最近一次修订记录：`{ revision_id, applied_at, changed_fields, reason, review_note }`；无修订时为 `null`）。

### 4.2 前端交互新增（`inspection_report.html`）
1. **“导入审阅 JSON”按钮（`导入审阅` / `Import`）**：
   - 位于顶栏导出按钮旁（紧凑图标+短标签，1440px 下无折行/裁切），点击触发隐藏 `<input type="file" accept=".json,application/json">`，每次 `change` 后立即重置 `fileInput.value = ""`（允许重复选择同名文件）。
   - **大小上限保护**：文件读取前检查 `file.size <= 16 * 1024 * 1024`（16 MB），超限直接拒绝并弹错误 Toast。
   - **安全解析与状态标准化**：
     - 校验 `schema` 为 `"video-scribe-review/1.0"` 或 `"video-scribe-review/1.1"`，且 `job_id === jobId`（不匹配拒绝导入并弹中英双语错误 Toast）。
     - `review` 状态对象改用 `Object.create(null)`（启动加载与导入均过滤 `__proto__` / `constructor` / `prototype` / 非 `blockById.has(id)` 键，杜绝原型链污染）。
     - **完整导入合并规则**：主源读取 `payload.items`（保留全部 `verified`、`flagged`、`noted` 块），再补充 `payload.actionable_items` 中尚未出现的 `block_id`。
     - **状态归一化（P0-3）**：`status === "verified"` -> `s: "verified"`；`status === "flagged"` -> `s: "flagged"`；`"noted"` 或其他值 -> `s: null`；`note = String(item.note || "").trim()`；若 `s === null && note === ""` 则跳过不写入。
     - 替换 `review` 前先 `clearTimeout` 清空全部 `noteTimers` 并 `noteOpen.clear()`；写入 `localStorage` 时捕获配额/隐私模式异常并通过错误 Toast 明确提示（而非静默吞掉）；刷新全部块 UI、缩略图标记、筛选计数、进度条与筛选列表，弹出汇总 Toast。
   - **测试钩子契约**：暴露 `window.__VIDEO_SCRIBE_IMPORT_REVIEW__(payloadOrJson)`，返回结构化结果对象 `{ ok: boolean, error?: string, verified: number, flagged: number, noted: number, ignored: number }`（绝不抛出未捕获异常，错误时 `ok: false` 并保留原 `review` 状态不变）。
2. **“刚修订”徽章、筛选器与搜索支持**：
   - 仅当 `stats.revised_count > 0` 时在筛选条显示 **`刚修订 N`** / **`Revised N`** 胶囊按钮（无修订的报告保持原样不增加视觉噪音）。
   - 被修订的块在溯源栏显示青绿色 **`刚修订`** / **`Revised`** 徽章，并在卡片内以紧凑只读提示条展示 `reason` 与 `changed_fields`（纯 `textContent` 构建，支持 `中/EN` 实时切换）。
   - `haystack` 搜索索引纳入 `b.revision.reason` 与 `b.revision.review_note`，支持按修订原因快速检索。
3. **清理 Phase 3.3 遗留 P2 nit**：
   - `#resetBtn` 重置审阅状态时同步 `clearTimeout` 并清空 `noteTimers`。


---

## 5. Phase 4.1 增量扩展：块内修订前后 Diff 对比与左侧修订历史面板

> 状态：Active Extension (v1.2，完全向后兼容 `video-scribe-revision-history/1.0`)

### 5.1 `RevisionHistoryEntry` 修订前后字段快照（`src/video_scribe/revision.py`）
- 向 `RevisionHistoryEntry` 增加两个默认值为 `{}` 的向后兼容可选字段（旧版不含这两键的 `revision_history.json` 无缝加载）：
  - `before: dict[str, Any] = Field(default_factory=dict)`
  - `after: dict[str, Any] = Field(default_factory=dict)`
- 记录规则：
  - `action == "update"`：仅记录 `changed_fields` 中字段在修改前（`before`）与修改后（`after`）的 JSON 安全快照（`NormBBox` 序列化为 `{x1, y1, x2, y2}`，`BlockType`/`FigureType` 为字符串）；单字段字符串上限 `8000` 字符（超出截断并附 `"…[truncated]"`），防止超大字段撑爆历史文件与报告体积。
  - `action == "delete"`：在 `before` 中记录被删块摘要（`block_type`、截断 `text`、`batch_id`、`frame_ids`），`after` 为 `{}`，使已删块在左侧修订历史面板仍可审计追溯。
- **Phase 1 预检补全**（关闭 Phase 4 遗留非阻塞 nit）：`pipeline.py` 在 Phase 2 写盘前预检 `revision_history.json` 时，同步校验 `existing_history.job_id == document.job_id`，不匹配立即抛 `RevisionError` 且磁盘零写入。

### 5.2 报告负载扩展（`src/video_scribe/export/report.py`）
- `revisions` 列表中每条 entry 透传 `before` / `after` 字段快照。
- 每个块的 `revision` 摘要补充 `source`、`before`、`after` 与 `history_count`（该块累计修订次数）。

### 5.3 报告交互 UI（`src/video_scribe/export/templates/inspection_report.html`）
1. **块内可折叠修订前后 Diff 视图（`.rev-banner`）**：
   - 当 `b.revision` 含有非空 `before` 或 `after` 时，横幅右侧显示 **`查看改动`** / **`View Diff`** 折叠按钮（`aria-expanded`，状态保存在 `revDiffOpen` Set 中，切 `中/EN` 保持展开状态）。
   - 展开后按字段逐项展示 **修订前 (`Before`) vs 修订后 (`After`)**：
     - 多行文本与 `mermaid_code` 使用**有界纯 JS 行级 LCS Diff**（单侧超过 250 行自动降级为整段红/绿对比，防止卡死主线程），通过纯 `textContent` 渲染 `-` 删除行（淡红底）、`+` 新增行（淡绿底）与不变上下文行。
     - 结构化字段（`figure_bbox`、`table_headers`、`table_rows`、`heading_level`、`figure_frame_id` 等）以清晰紧凑的 Before → After 对比块展示。
2. **左侧可折叠“修订历史”抽屉面板（`#revDrawer`）**：
   - 位于左侧 `#drawer`（接缝与告警）下方；仅当 `REVS.length > 0` 时显示（无修订报告完全隐藏，零视觉噪音）。
   - 按最新在前列出每次 `revision_id`、时间、来源徽章（`补丁`/`Patch` 或 `VLM`）及全部修订条目：
     - `update` 条目：点击直接跳转到目标块并自动展开该块的修订前后 Diff 视图。
     - `delete` 条目：展示 `已删除` / `Deleted` 徽章与原块摘录预览，保留完整可追溯审计轨迹。
3. **严格安全不变量**：全部 Diff 行与历史条目均通过 `h(...)` + `textContent` 构建，严禁 `innerHTML`/`insertAdjacentHTML`/`outerHTML`/`eval`。
