# 21 · Phase 15 — Privacy Shield · Milestone P2 架构契约与 3+1 施工总纲

> **文档状态**：`Frozen / Approved (Rev 2.1 — Hydrogen ctx_5e1f87113a69 APPROVE, 0 P0 / 0 P1)`
> **基线提交**：`main @ ec0ada8`（P0 & P1 已 `CLOSED / ACCEPTED`，全量测试 `1,105 passed, 2 skipped, 0 failed`，4 矩阵 `mypy` 53 文件 0 错误，`ruff` 0 错误）
> **发起人**：Neon（主控架构师）
> **独立冷上下文红队审查**：Hydrogen 首审（`ctx_d4e78438971e`, `APPROVE_WITH_REVISIONS`, 4 P0 / 6 P1 / 4 P2）→ 二审（`ctx_bce2cd8ba5aa`, `APPROVE_WITH_REVISIONS`, 1 P0 / 1 P1 + 2 细项）→ 终审签收（`ctx_5e1f87113a69`, **`APPROVE`**, `0 P0 / 0 P1`）
> **前置权威契约**：[19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [20-privacy-shield-p1-closure-report.md](20-privacy-shield-p1-closure-report.md) / [00-current-system-map.md](00-current-system-map.md)
> **工程红线**：零破坏 P0/P1 既有冻结接口（`schemas/privacy.py`、`schemas/document_ir.py`、`schemas/pipeline.py` 保持冻结）；全仓仅 `privacy/gateway.py` 允许导入/构造 `httpx`（AST 守卫 0 违例）；零新增重依赖或 AGPL 依赖；严格满足 M2 行数红线（`server.py < 400L`，`M2_MODULES ≤ 900L`，函数 `≤ 150L`）；严禁未经维护者确认执行 `git push`。

---

## 0. Rev 2.0 红队闭环台账（Hydrogen `ctx_d4e78438971e` 全部 4 P0 + 6 P1 + 4 P2）

| 编号 | 级别 | 闭环方案（精准落位于下文章节） |
| :--- | :---: | :--- |
| **P0-1** | P0 | `manual_boxes_sha256` 同步绑定 `privacy_jobs` 与 `privacy_artifact_refs`；`save_privacy_manual_boxes` 自动 upsert `privacy_jobs`（缺失时以 `strict_default()` 初始化）、校验 `frame_id ∈ store.load_keyframes()`、原子清空过期 Z1 引用、撤销 `ISSUED`/`DISPATCHING` 批准并将状态降级为 `LOCAL_PREPARING`；`approve_job_privacy` 在 `stale_z1 == True` 时硬拒绝；`load_verified_z1_artifacts` 拒绝 `manual_boxes_sha256` 不一致的 Z1；`_prepare_privacy_stage` 复用 Z1 时**强制**加载 `store.list_privacy_findings(job_id)`（含 `DETECTOR_UNAVAILABLE`/`UNSUPPORTED_FORMAT`/`LOW_CONFIDENCE`/`CONTENT_LOSS` 及定制规则底线）送入 `policy.evaluate_findings`，彻底根除空 findings 绕过（§2.2, §2.5） |
| **P0-2** | P0 | `CustomSemanticRuleConfig.decision_floor` 仅允许 `{REVIEW, LOCAL_ONLY, BLOCK}`（禁止 `ALLOW`）；`PrivacyPolicyEngine.evaluate_findings` 与 `PrivacyValidator` 双向将 `custom_rule` 的 `detector_id` 映射回其 `decision_floor` 并对 `LOW_CONFIDENCE`/`CONTENT_LOSS` 强制升级至至少 `REVIEW`；`tighten_with_org_policy` 对冲突 `rule_id` **无条件保留组织锁定版本**，`merge_privacy_configs` 禁止高优先级用户层覆盖同名规则的不同 `pattern`（冲突直接按独立规则同时保留而非覆盖）；正则校验升级为 `re._parser` / `sre_parse` **AST 级 ReDoS 校验**（拒绝一切嵌套量词含 `{m,n}`/非捕获/命名/环视组、重叠量词分支与反向引用）；`logo_template_paths` 拒绝 URI 协议头、Windows UNC (`\\host\share`/`//host/share`) 与空字节，且 **禁止** Web Studio `policy_overrides` 注入 `logo_template_paths`（§2.1） |
| **P0-3** | P0 | 修正 §2.5(2) 鉴权头为 **`X-VS-Token`**（与 `http_security.py:555` / `studio.html:2168` 一致）；Z0/Z1 预览图一律经 `fetch(..., { headers: { "X-VS-Token": TOKEN } })` + `URL.createObjectURL(blob)` 加载并在切帧/关闭模态框时调用 `URL.revokeObjectURL` 释放；显式禁止在 `studio.html` 任何位置（含注释）出现字面量 `innerHTML` 或 `eval(`（§2.5） |
| **P0-4** | P0 | `privacy/benchmark_privacy.py` **100% 禁止导入 `httpx`**；由 `privacy/gateway.py` 暴露网关自有 `create_mock_async_transport()` / `create_mock_sync_transport()` 工厂，并为 `VideoScribePipeline` / `_prepare_privacy_stage` 提供受控 `privacy_gateway_transport` 注入钩子，保持强 AST 外发守卫 0 例外（§2.6, §3） |
| **P1-1** | P1 | 补全 §3 白名单：`pipeline_scan_extract.py`（仅 1–2 行薄调用，具体辅助抽至 `pipeline_common.py` 保 `≤ 900L`）、`stitching/aligner.py`、`export/report_privacy.py`（新模块保 `export/report.py ≤ 900L`）、`export/templates/inspection_report.html`、`privacy/gateway.py`（仅增 mock transport 工厂）；`schemas/pipeline.py` 保持冻结不修改；`packaging/video_scribe_studio.spec` 纳入新增 5 个隐藏导入模块（§3） |
| **P1-2** | P1 | 所有语义引擎（规则/多语种/组织定制）及 `PrivacyValidator._scan_text` 共享同一 Unicode `Cf` 剥离 + `NFKC` 归一化检测视图，并维护精确的 1-to-N 码点边界回映射（含组合字符）；`PrivacyValidator._check_json_body` 对已通过 `_check_data_image` 校验的图像 Base64 字符串跳过 `_scan_text` 以保障 `p95 ≤ 150ms` 预算与零 Base64 误报（§2.3） |
| **P1-3** | P1 | `PRIVACY REDACTION NOTICE` 提示词采用中性术语（`redacted` / `masked` / `occluded`），严禁出现 `\b(TOP SECRET|SECRET|PROTECTED|CONFIDENTIAL)\b` 等触发 `PrivacyValidator._PROTECTED_PATTERNS` 自阻断的词汇（§2.4.B） |
| **P1-4** | P1 | `PrivacyEngine.inspect_frame` 在 `ImageOps.exif_transpose` 摆正后的图像上运行 `detect_repeated_visual_marks` 与 `detect_logo_candidates`（携带 `ocr_boxes`），并通过 `_INVERSE_EXIF_ORIENTATION` 回投至原帧坐标；每帧正文重叠结果以 `ReasonCode.CONTENT_LOSS` finding 持久化至 `privacy_findings` 表确保 Z1 复用后 PR-009 传播依然生效；`stitching/pipeline.py` 在 `inspect_cropped_figure_z1` 返回 `safe_to_emit=False` 时显式 `unlink` `assets/fig_*.png` 并置空 `block.figure_asset_path`（§2.4） |
| **P1-5** | P1 | OCR 跨框行拼接显式按 `x1` 排序，纵向重叠率定义为 `inter_y / min(h_a, h_b) >= 0.45`，允许轻微负水平间距 `-0.02 <= next.x1 - prev.x2 <= 0.08`（§2.3） |
| **P1-6** | P1 | `PrivacySemanticPolicyConfig` 全部列表字段在验证期规范化去重排序（稳定 `policy_fingerprint`）；明确 `enabled_languages` 采用**默认全 7 语种 + 组织锁保底（不可缩减为更少语种）**的防绕过语义；`routes_privacy.py` 将 `"boxes"` 纳入 `handle_privacy_post` 白名单；`_coerce_manual_boxes` 防非 `Mapping` 输入触发 `AttributeError` 500、限制单任务最大框数（`≤ 256`）与 `label` 长度（`≤ 120`）；`resolve_privacy_preview_image` 在 Z1 分支显式过滤 `str(row.get("zone") or "").upper() == "Z1"`（§2.1, §2.5） |
| **P2-1..4** | P2 | ① `config/privacy_default.yaml` 显式落地默认 `semantic:` 与 P2 `checks:` 字段；② `inspect_cropped_figure_z1` 对边界相交引入 `1 px` 舍入容差避免零面积贴边误报 `redaction_uncertain`；③ `studio.html` 切帧/关闭模态框自动 `URL.revokeObjectURL`；④ `custom_rules` 在引擎与验证器中按单块/分片长度上限（`65,536` 字符）安全执行 |

---

## 1. P2 既定范围与目标映射

| 支柱 | 目标范围 | 核心产出模块 | 需求与测试映射 |
| :--- | :--- | :--- | :--- |
| **支柱 1 · 多引擎语义检测增强** | 高敏感/组织定制策略规则（AST ReDoS 校验、`decision_floor` 全链路生效、无覆盖冲突）、7 语种保护标记与实体（简/繁中、英、日、韩、德、法、西）、全引擎共享 `Cf`+`NFKC` 抗混淆与精确 1-to-N 跨度回映射、OCR 跨框行融合深度检测、低置信度保守降级 | `config.py`, `config/privacy_default.yaml`, `privacy/policy.py`, `privacy/semantic_engines.py`, `privacy/semantic_detector.py`, `privacy/validator.py`, `privacy/engine.py` | PR-005, PR-006, PR-014, PR-015, T01, T06, T10, T29 |
| **支柱 2 · 高级图像视觉匿名化与 PR-009 落地** | `privacy/visual_detector.py`（`VIS_REPEAT`、`VIS_LOGO`、`VIS_DYNAMIC`、EXIF 摆正检测与逆投影、前景正文重叠损伤评估、Z1 图表裁剪二次分类与不安全图 unlink 隔离）；SQLite v4 持久化 `unreadable_regions_json`、`manual_boxes_json` 与 `manual_boxes_sha256`；PR-009 `redaction_uncertain` 从 Z1 → 中性 Prompt 禁补造 → IR 解析 → 跨页对齐/缝合保留 → Markdown/Report 显式告警全链路闭环 | `privacy/visual_detector.py`, `privacy/sanitizer.py`, `privacy/engine.py`, `state/store.py`, `recognition/prompts.py`, `recognition/openai_vlm.py`, `stitching/pipeline.py`, `stitching/aligner.py`, `stitching/healer.py`, `pipeline_common.py`, `pipeline_scan_extract.py`, `pipeline.py`, `export/markdown.py`, `export/report.py`, `export/report_privacy.py`, `export/templates/inspection_report.html` | PR-009, PR-011, PR-015, PR-016, T05, T08, T18 |
| **支柱 3 · 交互式隐私预览与框选审阅体验增强** | Web Studio Privacy Center 后端 API 增强（`POST /boxes` 防 TOCTOU、帧级状态清单、质量/重叠/不确定性摘要、预览 `Cache-Control: no-store` 与 `zone == 'Z1'` 过滤）+ `studio.html`（Opus 蓝图落地：Topbar 胶囊、Compose 模式与组织锁横幅、3 栏交互式并排/滑块 Z0/Z1 预览与画框工作台、`X-VS-Token` Blob 加载与防 XSS） | `web/privacy_review_helpers.py`, `web/privacy_views.py`, `web/routes_privacy.py`, `web/templates/studio.html` | PR-003, PR-014, PR-019, PR-020, T21, T30 |
| **支柱 4 · P2 合成对抗基准与质量评测** | P0.5 冻结规格 `privacy_pii_video`（1920×1080 × 12 帧）与 `privacy_protected_photo`（1600×1200 × 6 帧）零 `httpx` 导入合成基准（复用 `privacy/gateway.py` Mock Transport 工厂），完整覆盖安全红线与质量/性能门禁 | `privacy/gateway.py`, `privacy/benchmark_privacy.py`, `benchmark.py`, `tests/adversarial/test_privacy_p2_adversarial.py`, `tests/integration/test_privacy_p2_e2e.py` | PR-009, PR-011, ADR-11, T05, T08, T18, T26 |

---

## 2. 增量契约与安全不变量（Rev 2.1 锁定规格）

### 2.1 `PrivacyConfig` 增量配置与 `OrgLockedPolicy` 单调收紧（`src/video_scribe/config.py`）

1. **`PrivacyChecksConfig` 新增开关**（全部默认 `True`，`tighten_with_org_policy` 按逻辑 `OR` 收紧）：
   - `visual_repeat: bool = True`
   - `visual_logo: bool = True`
   - `visual_dynamic: bool = True`
   - `multilingual_semantic: bool = True`
   - `ocr_deep_scan: bool = True`

2. **`CustomSemanticRuleConfig(BaseModel)`**（`ConfigDict(frozen=True, extra="forbid")`）：
   - `rule_id: str`（匹配 `^[A-Za-z0-9._-]{1,64}$`）
   - `pattern: str`（`1 <= len <= 256`）：模型验证阶段调用基于标准库 `re._parser`（兼容回退 `sre_parse`）的 **AST 级 ReDoS 安全校验器 `validate_safe_regex_pattern(pattern)`**：
     - 递归遍历正则语法树，记录嵌套量词深度 `quantifier_depth`；
     - **硬拒绝**：① 任何嵌套量词（包括 `*`/`+`/`?`/`{m,n}` 嵌套于任意捕获组、非捕获组 `(?:...)`、命名组 `(?P<x>...)`、环视 `(?=...)`/`(?!...)`/`(?<=...)`/`(?<!...)` 内部，如 `(?:[a-z]+){2,}`、`(?P<x>a+)+`）；② 量词化的含重叠/空可匹配分支（如 `(a|aa)+`、`(\w|\d)+`）；③ 任意反向引用 `GROUPREF`（`\1`..`\9`）；④ 连续无界通配符量词序列（如 `.*.*`、`.+.+`）；⑤ 非法正则语法。校验失败立即抛 `ValueError`（fail-closed）。
   - `category: MarkCategory`
   - `decision_floor: Literal[PrivacyDecision.REVIEW, PrivacyDecision.LOCAL_ONLY, PrivacyDecision.BLOCK] | None = None`（**严禁 `ALLOW`**，防止降级语义误解）
   - `policy_reason: ReasonCode | None = None`
   - `case_sensitive: bool = False`
   - `confidence: float = Field(default=0.96, ge=0.0, le=1.0)`

3. **`PrivacySemanticPolicyConfig(BaseModel)`**（`ConfigDict(extra="forbid")`），挂载于 `PrivacyConfig.semantic`：
   - `company_names`, `person_names`, `project_codes`, `internal_domains`, `custom_terms`, `high_sensitivity_terms`: `list[str]`（验证阶段自动 strip、去空、去重并按确定性顺序排序，防止无序输入引起虚假 `policy_fingerprint` 抖动）；
   - `custom_rules: list[CustomSemanticRuleConfig]`（按 `(rule_id, pattern)` 去重并按 `(rule_id, pattern)` 稳定排序）；
   - `enabled_languages: list[str] = ["de", "en", "es", "fr", "ja", "ko", "zh"]`（仅允许白名单 `{"de", "en", "es", "fr", "ja", "ko", "zh"}`，自动去重排序；设计语义为「默认启用全部 7 语种保护词典，用户不可通过配置将语种缩减至低于组织锁定集合」）；
   - `min_confidence_for_auto_redact: float = Field(default=0.75, ge=0.0, le=1.0)`（低于此阈值的命中自动附加 `ReasonCode.LOW_CONFIDENCE` 并保守升级至至少 `REVIEW`）；
   - `logo_template_paths: list[str]`（验证阶段调用本地路径安全守卫：拒绝任何 URI 协议头 `scheme://`、Windows UNC 路径 `\\host\share` 或 `//host/share`、以及空字节 `\x00`，规范化去重排序；**Web Studio `policy_overrides` 明确禁止传入/覆盖 `logo_template_paths`**）；
   - `max_body_overlap_ratio: float = Field(default=0.25, ge=0.0, le=1.0)`（单帧遮盖区域与前景正文重叠超过阈值即产生 `ReasonCode.CONTENT_LOSS` finding 并升级至至少 `REVIEW`）。

4. **单调收紧与防覆盖冲突规则（`tighten_with_org_policy` & `merge_privacy_configs`）**：
   - `tighten_with_org_policy(effective, locked)`：
     - 所有敏感词/词典列表、`enabled_languages`、`logo_template_paths` 取**确定性排序并集**；
     - `custom_rules`：**`locked` 组织规则拥有绝对不可覆盖优先权**——若 `effective` 中存在与 `locked` 相同 `rule_id` 的规则：当两者 `pattern` 不同时，保留 `locked` 原规则并将 `effective` 规则改写确定性不冲突且总长严格 `≤ 64` 字符的 `rule_id`（`f"{r.rule_id[:50]}_u_{sha256(r.pattern)[:8]}"`，确保 `policy_snapshot` 二次校验永不超长）一并保留；当两者 `pattern` 相同，取更严 `category` / `decision_floor` 与更广 `case_sensitive=False`；
     - `min_confidence_for_auto_redact = max(effective, locked)`；
     - `max_body_overlap_ratio = min(effective, locked)`。
   - `merge_privacy_configs(layers)`：同上遵循严格单调并集，高优先级层**绝不允许**用同名 `rule_id` 的不同 `pattern` 覆盖低优先级层已声明规则（同用 `≤ 64` 字符确定性后缀保留）。
   - `PrivacyPolicyEngine.evaluate_findings` 与 `PrivacyValidator` 强制生效链：
     - 为每个 `custom_rule` 构造确定性 `detector_id = f"privacy.semantic.org_rule.{rule.rule_id}"`；
     - `PrivacyPolicyEngine.evaluate_findings` 构建 `custom_rule_floors: dict[str, PrivacyDecision]`，凡命中对应 `detector_id`（含 OCR 包装前缀 `privacy.visual.ocr:privacy.semantic.org_rule.<id>`）立即将决策收紧至至少 `rule.decision_floor`；
     - 凡 finding 携带 `policy_reason in {ReasonCode.LOW_CONFIDENCE, ReasonCode.CONTENT_LOSS, ReasonCode.DETECTOR_UNAVAILABLE, ReasonCode.UNSUPPORTED_FORMAT}`（无论其 `category` 是 `UNKNOWN_MARK`、`VIS_LOGO` 或其他任何类别）或 `confidence is not None and confidence < config.semantic.min_confidence_for_auto_redact`，`PrivacyPolicyEngine.evaluate_findings` 与 `PrivacyValidator` 均强制收紧至至少 `PrivacyDecision.REVIEW`！

---

### 2.2 SQLite `SCHEMA_VERSION = 4` 与防 Stale-Z1 TOCTOU 契约（`src/video_scribe/state/store.py`）

沿用 `MIGRATIONS` 原子前向迁移新增 `version=4, name="privacy_p2_regions_and_boxes"`：

```sql
ALTER TABLE privacy_artifact_refs
    ADD COLUMN unreadable_regions_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE privacy_artifact_refs
    ADD COLUMN manual_boxes_sha256 TEXT NOT NULL DEFAULT '';

ALTER TABLE privacy_jobs
    ADD COLUMN manual_boxes_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE privacy_jobs
    ADD COLUMN manual_boxes_sha256 TEXT NOT NULL DEFAULT '';
```

- **规范哈希 `compute_manual_boxes_sha256(boxes)`**：对排序后的 `(frame_id or "", category.value, round(x1,6), round(y1,6), round(x2,6), round(y2,6))` JSON 列表计算 SHA-256（空列表对应固定规范哈希 `sha256(b"[]")`）。
- **防 Stale-Z1 TOCTOU 硬不变量（闭环 P0-1）**：
  1. `store.save_privacy_manual_boxes(job_id, boxes)`：
     - 服务端校验每条 box 坐标合法、非 `PROTECTED`/`SECRET_BODY`、数量 `≤ 256`、`label` 长度 `≤ 120`；若 `frame_id` 非空，校验其存在于 `store.load_keyframes()`；
     - 在同一 SQLite 原子事务中：若 `privacy_jobs` 无记录则以 `PrivacyConfig.strict_default()` + `state="LOCAL_PREPARING"` upsert；写入 `manual_boxes_json` 与新 `manual_boxes_sha256`；当新 `manual_boxes_sha256` 较既有值发生变化时，**原子删除该任务所有 `zone='Z1'` 的 `privacy_artifact_refs`、原子撤销所有未撤销的 `privacy_authorizations`（置 `revoked_at_utc = now` 及 `payload_json` 同步更新，彻底堵死 `prepare -> approve -> 删框 -> run` TOCTOU 漏洞）、将所有 `ISSUED`/`DISPATCHING` 状态的 `privacy_approvals` 置为 `'REVOKED'`、并将 `privacy_jobs.state` 降级为 `'LOCAL_PREPARING'`**。
  2. `load_verified_z1_artifacts(store, job_id, *, policy_fingerprint, expected_manual_boxes_sha256)`：
     - 除校验路径防穿越、`policy_fingerprint`、`sha256`、`size_bytes`、零残留元数据外，强制校验每条 Z1 行 `manual_boxes_sha256 == expected_manual_boxes_sha256`（兼容空盒时的规范哈希），并完整反序列化还原 `SanitizedArtifactRef.unreadable_regions`！
  3. `approve_job_privacy`（`web/privacy_views.py`）：
     - 校验 `job_id` 存在当前 `policy_fingerprint` 与 `manual_boxes_sha256` 匹配的完整 Z1 产物（即 `stale_z1 == False` 且 `prepared_frames == total_frames`）；若 `stale_z1 == True`，直接抛出 `ValueError("sanitized Z1 artifacts are stale; run local prepare before approving")` 拒绝签发授权！
  4. `_prepare_privacy_stage` 与 `_prepare_missing_z1_artifacts`（`pipeline_common.py`）：
     - **先读后写**：在调用 `store.upsert_privacy_job(..., state="CLASSIFIED")` **之前**，必须先读取 `persisted_job = store.load_privacy_job(manifest.job_id)`、`persisted_findings = store.list_privacy_findings(manifest.job_id)` 以及 `persisted_boxes, persisted_boxes_sha = store.load_privacy_manual_boxes(manifest.job_id)`；
     - 严禁传入空 `()` 给 `policy.evaluate_findings`！始终将 `persisted_findings` 送入 `policy.evaluate_findings(persisted_findings, ...)`（若历史 `persisted_job.state in {"BLOCKED", "LOCAL_ONLY", "REVIEW_REQUIRED"}` 且无更新验证通过记录则同步拒绝），确保 `LOCAL_ONLY` / `REVIEW` / `DETECTOR_UNAVAILABLE` / `UNSUPPORTED_FORMAT` / `LOW_CONFIDENCE` / `CONTENT_LOSS` / `decision_floor` 策略限制在 Z1 复用路径上 100% 强制生效；
     - 若存在缺失或过期的 Z1 帧需要进入 `_prepare_missing_z1_artifacts`，**必须**将持久化 `persisted_boxes` 按帧过滤传入 `FramePrepareInput.manual_boxes`，并在写入 `save_privacy_artifact_ref` 时显式落盘 `manual_boxes_sha256=persisted_boxes_sha`。

---

### 2.3 多引擎语义检测与共享抗混淆契约（`privacy/semantic_engines.py`, `semantic_detector.py`, `validator.py`）

1. **共享抗混淆归一化视图 `normalize_text_for_detection(text: str) -> NormalizedTextView`（闭环 P1-2）**：
   - 遍历原始 `text` 每个 Unicode 码点：
     - 跳过 Unicode 类别 `Cf`（含 `\u200b`, `\u200c`, `\u200d`, `\ufeff`, `\u00ad`, 双向控制符等零宽/格式控制字符）；
     - 对其余字符执行 `unicodedata.normalize("NFKC", ch)`，将展开后的每个输出字符映射回其在原始 `text` 中的精确闭开区间 `[orig_idx, orig_idx + 1)`；
   - 提供 `map_span(norm_start, norm_end) -> tuple[int, int]`，精确返回覆盖原始 `text` 的最小包围码点区间（妥善处理 1-to-N NFKC 展开、零宽穿插与组合附加符号），**全部 4 个语义引擎与 `PrivacyValidator._scan_text` 统一复用此视图**。
   - **长度保护（P2-4）**：对外部/用户配置的 `custom_rules`，按单段上限 `65,536` 字符滑窗（带 `512` 字符重叠）执行，防止超长输入造成线性放大耗时。
2. **四大内置本地引擎（`CompositeSemanticDetector` 编排，零网络）**：
   - `RuleCredentialAndPiiEngine`：P1 全部规则 + Stripe/Slack/GitLab/Google API/Azure SAS/高熵密文赋值（Shannon 熵 `≥ 3.5`）+ Luhn 校验银行卡（带上下文或分组分隔符）+ MOD 97-10 校验 IBAN。
   - `MultilingualProtectedAndEntityEngine`：7 语种（`zh`/`en`/`ja`/`ko`/`de`/`fr`/`es`）保护/密级标记 + 稀疏插空混淆匹配（`C O N F I D E N T I A L`、`机 密`、`社 外 秘`）+ 多语种带标签人名/电话/工号。
   - `OrgCustomPolicyEngine`：消费 `PrivacySemanticPolicyConfig`（与 P1 `CustomPrivacyDictionary` 向后兼容）；`high_sensitivity_terms` → `SECRET_BODY` + `ReasonCode.SECRET_BODY`；`custom_rules` → 对应 `category`、`detector_id="privacy.semantic.org_rule.<rule_id>"`、`policy_reason`。
   - `OcrDeepTextFusionEngine`：
     - 对 `Sequence[OcrTextBox]` 先逐框运行多引擎检测；
     - 跨框行聚合：按 `y` 中心分桶，满足纵向重叠比 `inter_y / min(h_a, h_b) >= 0.45` 的框组内按 `x1` 升序排序，若相邻两框满足 `-0.02 <= next.x1 - prev.x2 <= 0.08` 则归入同一逻辑行片段；
     - 对逻辑行分别执行无空格与单空格拼接检测，跨框命中时计算参与子框的精确最小外接 `NormBBox` 并集与 `min(confidence)`；
     - 置信度低于 `min_confidence_for_auto_redact` 时标记 `ReasonCode.LOW_CONFIDENCE`。
3. **`PrivacyValidator` 对等增强与 Base64 性能优化（闭环 P1-2）**：
   - `_scan_text` 复用 `normalize_text_for_detection`、多语种保护标记、扩展凭证及当前 `config.semantic` 中的 `high_sensitivity_terms` 与 `custom_rules`（触发对应 `decision_floor`）；
   - `_check_json_body` 中对已被识别并完成 `_check_data_image` 字节/元数据验证的纯图像 Base64 字符串跳过 `_scan_text` 文本正则扫描，确保 1080p 帧验证保持 `p95 ≤ 150ms` 且零 Base64 随机串误报。

---

### 2.4 高级图像视觉匿名化与 PR-009 全链路契约

#### A. `src/video_scribe/privacy/visual_detector.py`（Track 2A · Hydrogen 核心实现）

- 纯本地 OpenCV / NumPy / Pillow，零外部依赖、零网络、支持 `CancelToken`、单帧 O(1) 内存释放。
- **EXIF 方向对齐（闭环 P1-4）**：`PrivacyEngine.inspect_frame` 在 `ImageOps.exif_transpose` 摆正图像上顺序执行本地 OCR 与 `visual_detector`（传入 `ocr_boxes`），并将所有 `bbox_norm` 通过 `_INVERSE_EXIF_ORIENTATION` 映射回原始图像坐标系，确保后续 `sanitize_frame_to_z1` 变换链精确对齐。
- **五大核心算法**：
  1. `detect_repeated_visual_marks(...)` → `VIS_REPEAT`（或重叠 OCR 命中保护词时直接升级 `PROTECTED` + `ReasonCode.PROTECTED_MARK`，永不自动遮盖）；
  2. `detect_logo_candidates(...)` → 本地模板多尺度 `TM_CCOEFF_NORMED` + 页眉/页脚/四角紧凑徽标启发式（避开正文中心图表区，低置信度附 `ReasonCode.LOW_CONFIDENCE`）；缺失/损坏模板返 `DETECTOR_UNAVAILABLE`；
  3. `verify_dynamic_frame_identities(...)` → 多帧逐帧比对，标出跨帧新增/移动身份框为 `VIS_DYNAMIC`（满足 T08，绝不继承首帧框选/批准）；
  4. `assess_content_overlap(...)` → 评估遮盖框对前景墨迹与非敏感 OCR 文本的覆盖比例，超 `max_body_overlap_ratio` 时生成 `ReasonCode.CONTENT_LOSS` finding 并落盘 `privacy_findings`（确保 Z1 复用后依然触发 PR-009）；
  5. `inspect_cropped_figure_z1(...)` → 通过 `CoordinateTransformStep(kind="figure_crop")` 投影帧级 `unreadable_regions`（带 `1 px` 边界容差防贴边误报）判定图表 `redaction_uncertain`，并复查裁剪图零 EXIF 与零 `PROTECTED`/`SECRET_BODY`；不安全时返回 `safe_to_emit=False`，由 `stitching/pipeline.py` 立即 `unlink` 磁盘上的 `assets/fig_*.png` 并清空 `block.figure_asset_path`。
- **`privacy/sanitizer.py`**：新增 `verify_transform_chain_consistency(steps)` 校验 3×3/2×3 矩阵有限性、尺寸衔接与 `[0, 1]` 裁剪边界；坚持纯实心不透明矩形遮盖，严禁生成式补全。

#### B. PR-009 全链路落地（中性 Prompt + 确定性传播 + 跨页保留 + 导出/报告标注）

1. **中性 Prompt 约束（闭环 P1-3）**：`recognition/prompts.py` 新增可选参数 `redacted_frame_regions: Mapping[int, int] | None = None`（默认 `None`，既有非隐私调用 100% 不变）；当非空时在用户提示词附加中性 `REDACTION NOTICE`（仅使用 `redacted`/`masked`/`occluded`，**绝不使用** `SECRET`/`PROTECTED`/`CONFIDENTIAL` 避免触发 `PrivacyValidator._PROTECTED_PATTERNS` 自阻断）：明确指令 VLM 不得猜测或补造被遮盖矩形覆盖的正文/表格/公式，用 `[REDACTED]` 占位并输出 `"redaction_uncertain": true`。
2. **解析与跨页保留**：
   - `recognition/openai_vlm.py:parse_blocks_payload` 解析可选布尔字段 `"redaction_uncertain"`；
   - `stitching/aligner.py` 与 `stitching/healer.py` 在块升级、去重优选与跨页缝合（段落/表格/代码/列表）时全部执行 `redaction_uncertain = left.redaction_uncertain or right.redaction_uncertain`（绝不丢失不确定性标记！）；
   - `stitching/pipeline.py` & `pipeline_common.py`（由 `pipeline_scan_extract.py` 经 1–2 行薄调用触发以严守 `≤ 900L`）：基于每帧持久化 `unreadable_regions` 与 `CONTENT_LOSS` findings 确定性传播 `block.redaction_uncertain = True`（含图表相交、`[REDACTED` 占位与正文重叠帧），并将所有 `redaction_uncertain` 的 `block_id` 汇总写入 `MergedDocument.privacy_view.unverified_block_ids`。
3. **导出与审校报告显式标注**：
   - `export/markdown.py`：当 `block.redaction_uncertain` 为 `True` 时，在块渲染文本后独立追加：
     `> [!WARNING] [redaction_uncertain] Portions of this block overlap a masked region; occluded content was not fabricated. Verify against the local original.`
   - `export/report_privacy.py`（新独立模块；同步从当前 900 行的 `export/report.py` 抽离至少 `≥ 2` 行既有辅助至 `export/report_privacy.py`，确保改动后 `export/report.py ≤ 900L`）+ `export/templates/inspection_report.html`：统计 `uncertain_block_count`，为每个 `redaction_uncertain` 块注入 `"redaction_uncertain"` 风险标签与离线报告徽章。

---

### 2.5 交互式隐私预览与框选审阅体验契约（Web Studio Privacy Center）

1. **后端（`web/routes_privacy.py`, `web/privacy_views.py`, `web/privacy_review_helpers.py`）**：
   - 严禁向 `web/server.py`、`web/job_manager.py`、`web/job_store_views.py`、`web/job_models.py` 增加代码行（M2 硬防线）。
   - `handle_privacy_post`（`routes_privacy.py`）允许 `action in {"prepare", "approve", "revoke", "boxes"}`。
   - `GET /api/jobs/{id}/privacy` 返回增补 `frames[]`（含 `frame_id`, `page_index`, `timestamp_sec`, `has_z1`, `finding_count`, `categories`, `max_severity`, `unreadable_regions`, `manual_boxes`, `z0_preview_url`, `z1_preview_url`）、`manual_boxes[]`、`stale_z1: bool`、`quality_summary`（`total_frames`, `prepared_frames`, `unreadable_region_count`, `uncertain_block_count`, `overlap_warning_frames` [帧 ID 列表], `findings_by_category`）。
   - `POST /api/jobs/{id}/privacy/boxes`：强校验（拒绝非 dict 项防 500、拒绝 `PROTECTED`/`SECRET_BODY`、校验 `frame_id`、限制框数 `≤ 256` & `label ≤ 120`），调用 `store.save_privacy_manual_boxes`（原子清理旧 Z1 与待发批准），返回最新 `manual_boxes` 与 `stale_z1: true`。
   - `POST /api/jobs/{id}/privacy/prepare`：显式拒绝 `policy_overrides` 中含 `logo_template_paths`；保存/复用已持久化 `manual_boxes`，运行完整本地多引擎 + 视觉检测 + Z1 制备并落盘 `manual_boxes_sha256` 与 `unreadable_regions_json`。
   - `GET /api/jobs/{id}/privacy/preview/{frame_id}?zone=z0|z1`：Z1 分支强制过滤 `str(row.get("zone") or "").upper() == "Z1"`，并附加响应头 `Cache-Control: no-store`。
2. **前端（`src/video_scribe/web/templates/studio.html`，按 Opus 蓝图实施）**：
   - **鉴权与预览（闭环 P0-3）**：全部 API 与预览图请求统一携带 **`X-VS-Token`**；Z0/Z1 预览图经 `fetch(url, { headers: { "X-VS-Token": TOKEN } })` 转 `URL.createObjectURL(blob)` 渲染，切帧与关闭模态框时立即 `URL.revokeObjectURL` 释放内存。
   - **安全与测试护栏（闭环 P0-3）**：全部动态节点一律使用 `document.createElement` + `textContent` 安全构造；`studio.html` 全文（含注释）**严禁出现**不安全 DOM 注入属性或动态代码求值字面量（确保 `test_phase11_webui.py` 与 `test_phase12_studio_v2.py` 全绿），且内联 JS 通过 `node --check` 语法检查。
   - **PR-020 & ADR-03 C6**：非可关闭局限声明常驻；明确区分 `Off (Legacy Direct — Unprotected)` 与 `Strict / Standard / Offline`；严禁出现“强制忽略风险上传原图”或“解除组织锁定”控件；手动框选类别排除 `PROTECTED` / `SECRET_BODY`。

---

### 2.6 P2 合成对抗基准契约（零 `httpx` 导入 · 闭环 P0-4）

1. **`privacy/gateway.py`**：新增网关自有测试/基准工厂 `create_mock_async_transport(handler)` 与 `create_mock_sync_transport(handler)`（全仓唯一合法 `httpx` 导入点，AST 外发守卫维持 0 例外）；`VideoScribePipeline` / `_prepare_privacy_stage` 支持显式传入受控 `privacy_gateway_transport` 供离线合成基准与测试复用真实网关 10 重校验闭环。
2. **`privacy/benchmark_privacy.py`（100% 无 `httpx` 导入）** + **`benchmark.py`** 注册 `privacy_pii_video`（1920×1080 × 12 帧）与 `privacy_protected_photo`（1600×1200 × 6 帧）：
   - 严守 P0.5 全部冻结门禁：未授权外发绕过 `= 0`、Canary 残留 `= 0`、Z0 原件 SHA-256 变更 `= 0`、动态帧逐帧覆盖 `100%`、无重叠正文保留率 `≥ 98%` / 重叠场景 `≥ 90%`（含 `redaction_uncertain`）、结构完整性 `≥ 0.95`、CPU 预处理 `p95 ≤ 150 ms`、扫描 RSS 增量 `≤ +25 MB`。

---

## 3. 3+1 多 Agent 分工与严格文件所有权白名单（Rev 2.1）

| 阶段 / 轨道 | 执行角色（精确配置） | 独立审查 / 对抗角色 | 独占文件所有权白名单（严格互不相交） |
| :--- | :--- | :--- | :--- |
| **Stage 0 · 契约冻结与公共底座** | **Neon** (`antigravity` / `gemini-4-neon` / `high`) | **Hydrogen**（冷上下文复审本契约 → `APPROVE`） | `docs/architecture/21-privacy-shield-p2-contract.md`, `src/video_scribe/config.py`, `config/privacy_default.yaml`, `src/video_scribe/state/store.py`, `src/video_scribe/privacy/models.py`, `src/video_scribe/privacy/gateway.py`（仅增 mock transport 工厂）, `tests/unit/test_privacy_store.py`（v4 迁移断言） |
| **Track 2A · 高级图像视觉匿名化与变换链** | **Hydrogen** (`antigravity` / `gemini-4-hydrogen` / `high`) | **DeepSeek** 编写独立异构对抗测试 + **Neon** 验收 | `src/video_scribe/privacy/visual_detector.py`, `src/video_scribe/privacy/sanitizer.py`, `tests/unit/test_privacy_visual.py` |
| **Track 2B · 多引擎语义增强、PR-009 全链路与合成基准** | **DeepSeek** (`opencode` / `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立冷上下文红队审查 | `src/video_scribe/privacy/semantic_engines.py`, `src/video_scribe/privacy/semantic_detector.py`, `src/video_scribe/privacy/policy.py`, `src/video_scribe/privacy/validator.py`, `src/video_scribe/privacy/engine.py`, `src/video_scribe/privacy/__init__.py`, `src/video_scribe/privacy/benchmark_privacy.py`, `src/video_scribe/benchmark.py`, `src/video_scribe/recognition/prompts.py`, `src/video_scribe/recognition/openai_vlm.py`, `src/video_scribe/stitching/pipeline.py`, `src/video_scribe/stitching/aligner.py`, `src/video_scribe/stitching/healer.py`, `src/video_scribe/pipeline_common.py`, `src/video_scribe/pipeline_scan_extract.py`（仅薄调用，保 `≤ 900L`）, `src/video_scribe/pipeline.py`, `src/video_scribe/export/markdown.py`, `src/video_scribe/export/report_privacy.py`, `src/video_scribe/export/report.py`（仅薄调用，保 `≤ 900L`）, `src/video_scribe/export/templates/inspection_report.html`, `tests/unit/test_privacy_semantic_p2.py`, `tests/unit/test_privacy_pr009.py`, `tests/integration/test_privacy_p2_e2e.py` |
| **UI Blueprint（已完成）** | **Opus** (`antigravity` / `claude-opus-5-5` / `medium`, `ctx_5154120d2ec2`) | **Neon** 审核并对齐后端字段转交 Track 2C | 无源码写权限（已完成单轮纯文本蓝图交付） |
| **Track 2C · 交互式隐私预览与框选审阅体验** | **DeepSeek** (`opencode` / `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立冷上下文红队审查 + **Neon** 验收 | `src/video_scribe/web/privacy_review_helpers.py`, `src/video_scribe/web/privacy_views.py`, `src/video_scribe/web/routes_privacy.py`, `src/video_scribe/web/templates/studio.html`, `tests/unit/test_privacy_web_review_p2.py` |
| **Track 2D · 异构对抗测试（针对 Track 2A + 全 P2）** | **DeepSeek** (`opencode` / `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立冷上下文终审 | `tests/adversarial/test_privacy_p2_adversarial.py` |
| **终审与发布收口** | **Neon** | **Hydrogen** 全新冷上下文终审（`0 P0 / 0 P1`） | `packaging/video_scribe_studio.spec`（新增 `semantic_engines`, `visual_detector`, `benchmark_privacy`, `report_privacy`, `privacy_review_helpers`）, `docs/architecture/00-current-system-map.md`, `docs/roadmap.md`, `docs/architecture/22-privacy-shield-p2-closure-report.md` |

---

## 4. P2 退出门禁（Exit Criteria）

1. 本契约 Rev 2.1 经全新冷上下文 Hydrogen 复审签收 `APPROVE`（`ctx_5e1f87113a69`）；全部 P2 交付经全新冷上下文 Hydrogen 最终红队审查签收 `APPROVE`（`open_p0_count = 0`, `open_p1_count = 0`）。
2. 确定性安全红线：未授权外发绕过 `= 0`；Canary 残留 `= 0`；Z0 原件 SHA-256 变更 `= 0`；强 AST 外发守卫 0 违例；`OrgLockedPolicy` 单调收紧不可降级；Stale-Z1 TOCTOU 0 绕过。
3. 全部质量门禁全绿：`ruff` 0 错、`mypy` 4 矩阵 0 错、全量 `pytest` 0 失败（新增 P2 测试 0 跳过）、`video-scribe benchmark --json` 全部 8 场景（含 `privacy_pii_video` 与 `privacy_protected_photo`）全绿、M2 行数与函数长度护栏及 `studio.html` JS/安全静态护栏全绿。
4. 本地提交并刷新 XERJ 索引后向维护者汇报，**未经明确确认严禁执行 `git push`**。
