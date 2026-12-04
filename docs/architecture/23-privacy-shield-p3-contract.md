# 23 · Phase 15 — Privacy Shield · Milestone P3 架构契约与 3+1 施工总纲

> **文档状态**：`Frozen / Approved (Rev 2.1 — Hydrogen ctx_2084a0a6c97e APPROVE, 0 P0 / 0 P1)`
> **基线提交**：`main @ bb48eae`（`3a2ab8c` P2 闭环 + CI 跨平台字体修复；P0 / P1 / P2 均已 `CLOSED / ACCEPTED`，全量测试 `1,184 passed, 2 skipped, 0 failed`，4 矩阵 `mypy` 58 文件 0 错误，`ruff` 0 错误，8 场景合成基准全绿）
> **发起人**：Neon（主控架构师）
> **独立冷上下文红队审查**：Hydrogen R1 首审（`ctx_7a9cf0728ddb`, `APPROVE_WITH_REVISIONS`, 7 P0 / 6 P1 / 4 P2）→ R2 复审（`ctx_b2db6e339f93`, `APPROVE_WITH_REVISIONS`, **0 P0** / 4 P1 / 4 P2）→ R3 终审签收（`ctx_2084a0a6c97e`, **`APPROVE`**, **`0 P0 / 0 P1`**）
> **前置权威契约**：[19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [21-privacy-shield-p2-contract.md](21-privacy-shield-p2-contract.md) / [22-privacy-shield-p2-closure-report.md](22-privacy-shield-p2-closure-report.md) / [00-current-system-map.md](00-current-system-map.md)
> **工程红线**：零破坏 P0/P1/P2 冻结接口（`schemas/privacy.py`、`schemas/document_ir.py`、`schemas/pipeline.py`、`schemas/export.py` 保持向后兼容冻结）；全仓仅 `privacy/gateway.py` 允许导入/构造 `httpx`（强 AST 守卫 0 违例）；**严禁引入或导入 AGPL `PyMuPDF`（`fitz`）**（新增静态 AST + `pyproject.toml` 守卫）；严守 M2 行数红线（`web/server.py < 400L`，全部 `M2_MODULES <= 900L` 且函数 `<= 150L`，`batch.py <= 900L`，`batch_merge.py <= 900L`，`export/report.py <= 900L`）；严禁未经维护者确认执行 `git push`。

---

## 0. Rev 2.0 红队闭环台账（Hydrogen `ctx_7a9cf0728ddb` 全部 7 P0 + 6 P1 + 4 P2）

| 编号 | 级别 | 闭环方案（精准落位于下文章节） |
| :--- | :---: | :--- |
| **P0-1** | P0 | `[[VS_ESC:` 转义升级为**自闭合标记 `[[VS_ESC:ESC]]`**，单遍解码正则锁定 `r"\[\[VS_ESC:(ESC\|[A-Z][A-Z0-9_]*_\d{3,})\]\]\|\[([A-Z][A-Z0-9_]*_\d{3,})\]"`（`ESC` 与 `TAG_NNN` 均不含 `]`，对任意 UTF-8 字符串 100% 严格双射）；编码改为基于原始 `finding.text_span` 区间**单遍构造**（实体跨度直接发 `[TAG_NNN]`，仅对未遮盖间隙执行 `[[VS_ESC:` / `[TAG_NNN]` 转义，彻底根除 `text_span` 偏移漂移）（§2.3） |
| **P0-2** | P0 | `merge_privacy_configs` 与 `_merge_nested_config` 显式补齐与 `tighten_with_org_policy` 完全一致的单调收紧语义：`pseudonymization.allow_persistent` (`AND`)、`pseudonymization.mapping_scope` (`"job"` 优先)、`projection.structured_first` (`OR`)、`projection.allow_authorized_figure_crops` (`AND`)、`projection.max_figure_crops_per_batch` (`min`)、`projection.min_body_retention_ratio` (`max`)；同步在 `config/privacy_default.yaml` 显式落地 `projection:` 默认值（§2.2） |
| **P0-3** | P0 | `validate_zip_archive_safety(path)` 强制**流式分块解压计数**（以真实解压字节数校验单条目 `<= 25 MB`、总解压 `<= 100 MB`、真实压缩比 `<= 100:1` [当 `uncompressed > 1 MB`]，绝不轻信可伪造的 `ZipInfo.file_size`）；拒绝大小写不敏感规范路径重复条目；递归校验嵌套 ZIP（深度 `<= 16`）；在调用 `python-docx` / `python-pptx` **之前**先用 `lxml.etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)` 及显式 `<!DOCTYPE` / `<!ENTITY` 阻断预解析全部 `.xml`/`.rels`（§2.6） |
| **P0-4** | P0 | PDF 适配器强制先扫描原始字节 `/Encrypt` 与 `pypdf.PdfReader.is_encrypted`（**严禁调用 `decrypt()`**），确认未加密后才允许 `pdfplumber.open()`；增加最大页数/对象预算上限；补齐 OCG 隐藏图层（`/OCProperties`/`/OCGs`）、超出 `CropBox`/`MediaBox` 文本、零透明度 `ExtGState` (`ca=0`/`CA=0`)、CMYK 白色 `(0,0,0,0)` 与近白文本、增量更新（`%%EOF > 1` 或 `/Prev` -> `HIDDEN_CONTENT`）、`/XFA`、`/FileAttachment`/`/RichMedia`/`/3D` 注释及页面/注释/表单 `/A`/`/AA`/`/GoToR`/`/SubmitForm` 动作检测与剔除（§2.6） |
| **P0-5** | P0 | Track 3C 白名单新增独立辅助模块 `src/video_scribe/privacy/batch_privacy.py`，将 `_merge_privacy_views`、合集不透明溯源构造、告警清洗与逐源权限校验从当前 `899L` 的 `batch_merge.py` 抽离，保证 `batch_merge.py <= 900L` 且函数持续瘦身（§2.5, §3） |
| **P0-6** | P0 | ① 重排 `subtitles.py:transcribe_video_audio` 顺序：本地 `transcriber_fn` 先于云端 `allow_raw_audio_upload` 校验执行（本地 ASR 失败时绝不回退云端原始音轨上传，返回 `DETECTOR_UNAVAILABLE`），`asr_transcript.json` 归属 Z0 原始 cues，内存中始终经 `sanitize_subtitle_cues` 脱敏后再调用 `align_subtitles_to_document`；② `batch.py` 快速跳过复用前校验子任务 `privacy_jobs` 状态与活跃授权未撤销/未过期，按子项独立实例化或绑定子项授权（绝不跨子项污染共享 `child_pipeline`）；③ `sanitized` 合集溯源中对 `child_job_id` 做不透明哈希并清洗 `merged_doc.warnings` 中的 `chapter_title`/`rel_path`（§2.5） |
| **P0-7** | P0 | ① `MCPPrivacyFilter._resource_gate_error` 将黑名单替换为严格白名单（仅允许 `COMPLETE`, `RESPONSE_COMMITTED`, `APPROVED`, `CANDIDATE_READY`），并硬拒 `origin_kind == "untrusted_external_import"`；② `MCPPrivacyFilter.job_is_private` 补查 `batch_manifest.json` -> `items/*/state.db` 防合集漏判；③ `_read_resource` 写 `DENY` 审计前检查 `privacy_jobs` 存在性防外键 `IntegrityError`；④ `export_json_ir` 对 `sanitized` 文档脱敏 `source_video`；`output_stem`、`export/pdf.py`、`export/knowledge_base.py` 在 `view_kind == "sanitized"` 且 `title` 为空时**禁止**回退 `Path(doc.source_video).stem`（改用不透明 `source_id`）（§2.7） |
| **P1-1** | P1 | HKDF `info` 与 AES-GCM AAD 改为**无歧义长度前缀编码**（`len:value` 字节串，同时校验 `job_id`/`scope` 合法格式）；`EncryptedMappingStore.load()` 强制校验 `magic == "VSMP1"`、`format_version == 1`、`len(nonce) == 12`、`len(salt) >= 16`、`mapping_version >= 1`、非符号链接、POSIX `0600`、以及密文内明文 JSON 的 `(job_id, scope, mapping_version)` 一致性；SQLite 升级 `SCHEMA_VERSION = 5`（`privacy_jobs` 新增 `mapping_version INTEGER NOT NULL DEFAULT 0`）固定并校验最小 `mapping_version` 防回滚攻击；`LocalKeyProvider.require_persistent_storage_for_path` 同时拒绝 `key_file_path` 位于 `target_path.parent` 或 `target_path.parent.parent`（任务根目录）（§2.2, §2.3） |
| **P1-2** | P1 | `PrivacyContext` 新增 `pseudonymization_enabled: bool = False` 与 `mapping_epoch: str = ""`（`allow_persistent=False` 内存会话绑定随机进程会话 ID 使跨进程缓存自动失效；`allow_persistent=True` 绑定已加载映射的 `mapping_version` 且 `resume` 时先重载 `EncryptedMappingStore` 再继续识别，杜绝跨批次占位符序号碰撞）（§2.2, §2.3） |
| **P1-3** | P1 | `validate_cloud_placeholders` 同时在原始文本与 `normalize_text_for_detection(text).normalized`（`Cf`+`NFKC`）上检测未知/变造占位符及未闭合/残缺 `[[VS_ESC:` 转义序列；`missing_placeholders` 仅作审计遥测不污染无关块；新增 `title_anomalies` 上报；明确 `restore_locally` 对 `collection:<id>` 作用域的授权匹配规则与 `authorization.allowed_categories` 核验（§2.3） |
| **P1-4** | P1 | `build_structured_projection` 强制要求 `figure_crops` 源自经 SHA-256 与 Z1 绑定的 `PreparedFrameArtifact`（绝不接收未验证 Z0 原图）；强制单帧全部局部图**并集面积 `< 0.85`**（防拆分两张 0.60 裁剪图拼出整页绕过）；`PrivacyValidator` 增补 `config.projection.allow_authorized_figure_crops` / `max_figure_crops_per_batch` 校验并扩展 `_PATH_PATTERNS`（覆盖 `C:/...`、UNC `\\...`、`/tmp/`、`/var/`、`/etc/`、`/opt/`、`/private/`、`/mnt/`）；`body_retention_ratio` 显式保护 `total_chars == 0` 返回 `1.0`（§2.4） |
| **P1-5** | P1 | 补全 DOCX（`w:moveFrom`/`w:delText`/`w:rPrChange`、`footnotes.xml`/`endnotes.xml`、`w:instrText`/`w:fldSimple` 中 `INCLUDEPICTURE`/`INCLUDETEXT`、`word/activeX/*`、`customXml/*`、`.docm` MIME、直接 `lxml` 遍历 `w:body` 剔除 `w:vanish`/`w:webHidden` 防止 `python-docx` `paragraph.text` 泄露隐藏字）、PPTX（画布外形状 `x < 0` 或 `x > slide_width`、`p:sldId show="0"`、`ppt/activeX/*`、`ppt/tags/*`、`ppt/media/*`）、Text（拒绝 OLE2 魔数 `\xd0\xcf\x11\xe0`、从可见投影剥离 YAML frontmatter 与 HTML 注释、检测 HTML `<img>`/`<a href>` 与 Markdown 引用链接 `[id]: http...`）（§2.6） |
| **P1-6** | P1 | 在 §2.3 / §2.6 / §2.7 与 Stage 0 `privacy/models.py` 中**冻结精确跨轨公开签名**（`EncryptedMappingStore`、`Pseudonymizer`、`restore_locally`、`inspect_and_project_document`、`export_local_restored_document` 等）；`export/docx.py` 在 Pandoc 与 `python-docx` 双路径均渲染可见隐私视图横幅；`mcp/server.py:_tool_report` 调用 `_hydrate_job_privacy`；`_list_resources` 对不允许外发的隐私任务过滤 `document`/`provenance`/`manifest` URI（§2.3, §2.6, §2.7） |
| **P2-1..4** | P2 | ① 严禁对可选 P3 依赖（`cryptography`/`pypdf`/`pdfplumber`/`pptx`）写行内 `# type: ignore[import-not-found]`，统一依赖 `pyproject.toml` `[[tool.mypy.overrides]]`（兼容 `warn_unused_ignores = true`）；② 将 `_job_metadata` 脱敏与 `meta.privacy_view` 装配移入 `export/report_privacy.py` 为 `export/report.py` 留出余量；③ 文档化 Windows DACL 边界并在 `keystore.py`/`pseudonymizer.py` 提供尽力而为的用户受限权限保护；④ `export_local_restored_document` 使用临时 staging 目录重裁剪 Z0 图表，绝不修改 `work/<job_id>/assets/` 且保持 Z1 已 `unlink` 隔离图表的省略语义（§2.1, §2.2, §2.7） |
| **P1-R2-1** | P1 | `merge_privacy_configs` 为嵌套配置（`pseudonymization` / `audit` / `retention` / `projection` / `checks`）引入跨层 `seen` 字段追踪（仅合并各层 `model_fields_set` 中显式声明的字段，首见采纳、再见严格按 `AND`/`OR`/`min`/`max`/`"job"` 优先单调收紧），既保护 `load_config()` 空白基层不锁死显式 opt-in，又杜绝任何后续层降级；`tighten_with_org_policy` 仍无条件全字段强制生效（§2.2） |
| **P1-R2-2** | P1 | OOXML XML 预解析采用 `lxml.etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)` 并在解析后显式拒绝非空 `doc.getroottree().docinfo.doctype` 或任何 `etree.Entity` 节点（彻底免疫 UTF-16LE/BE、UTF-32 编码绕过 ASCII `<!DOCTYPE` 检测）；嵌套 ZIP 递归共享同一可变 `_ZipBudget(remaining_entries=2000, remaining_total_bytes=100MB)` 累计预算，杜绝嵌套归档倍增解压上限（§2.6） |
| **P1-R2-3** | P1 | `batch.py` 中侧车字幕（`.srt`/`.vtt`/`.json`）与本地 ASR 字幕**均须**先经 `sanitize_subtitle_cues` 脱敏后再对齐进 IR；`batch.py:730-731` 在 `merged_doc.warnings.extend(collection_warnings)` 后对 `sanitized` 视图强制调用 `sanitize_collection_warnings(...)` 清洗残余 `chapter_title`/`rel_path`/`source_path`/`child_job_id`（§2.5） |
| **P1-R2-4** | P1 | `PrivacyValidator._PATH_PATTERNS` 全量增加负向后瞻锚定（`(?<![A-Za-z0-9:/])` 约束盘符与 `//` UNC，防止误伤 `https://...`；`(?<![A-Za-z0-9_.:/-])/(?:Users|home|tmp|var|etc|root|opt|private|mnt)/` 防止误伤 URL 路径段 `/v1/var/...`）（§2.4） |

---

## 1. P3 既定范围与五大支柱映射

| 支柱 | 目标范围 | 核心产出模块 | 需求与 Case 映射 |
| :--- | :--- | :--- | :--- |
| **支柱 1 · AES-256-GCM 加密可逆假名化** | `LocalKeyProvider` 无歧义长度前缀 HKDF-SHA256 域隔离派生；SQLite v5 `mapping_version` 防回滚；`EncryptedMappingStore`（AES-256-GCM、独立 96-bit CSPRNG nonce、长度前缀 AAD、非符号链接/`0600`/内层字段校验、无持久安全密钥源/缺 `cryptography` fail-closed）；100% 双射自闭合 `[[VS_ESC:ESC]]` 冲突转义 + 单遍编码/解码；`validate_cloud_placeholders`（原始 + `Cf`/`NFKC` + 残缺转义检测）；`restore_locally()` 仅内存派生 `local_full` 且禁回写 `state.db` | `privacy/keystore.py`, `privacy/models.py`, `state/store.py`, `privacy/pseudonymizer.py`, `tests/unit/test_privacy_pseudonymizer.py` | PR-008, PR-009, PR-013, PR-016, T16, T17, T23, T27 |
| **支柱 2 · 结构化最小投影优先与授权局部图补充** | 最小化结构化文本/表格/公式/代码投影（上下文感知保护代码围栏与 LaTeX 语法）；Z1 绑定的 `PreparedFrameArtifact` 局部裁剪图补充 + 单帧并集面积 `< 0.85` 防整页拼接绕过；`PrivacyValidator` 扩展投影策略与全路径正则检查；中性结构化 Prompt | `privacy/projection.py`, `privacy/validator.py`, `recognition/prompts.py`, `tests/unit/test_privacy_projection.py` | PR-006, PR-007, PR-009, PR-015, ADR-04, T01, T18 |
| **支柱 3 · 本地字幕/ASR 脱敏与合集跨源最严合并** | 本地 `transcriber_fn` 先于云端音频拒否且失败绝不回退云端；`sanitize_subtitle_cues` 本地脱敏/假名化后方可入 `sanitized` IR；独立 `privacy/batch_privacy.py` 抽离合集最严合并逻辑（保 `batch_merge.py <= 900L`）、逐源独立授权防污染、快速复用前校验子任务授权撤销与状态、全局 `unverified_block_ids` 重映射、`child_job_id`/告警不透明脱敏 | `privacy/subtitle_privacy.py`, `privacy/batch_privacy.py`, `ingest/subtitles.py`, `batch.py`, `batch_merge.py`, `tests/unit/test_privacy_subtitle_batch_p3.py` | PR-010, PR-012, PR-014, PR-016, T09, T10, T24 |
| **支柱 4 · MIT/BSD 原生 PDF / DOCX / PPTX / Text 安全输入适配器** | 可选 extra `[docs]`（`pypdf` [BSD-3] + `pdfplumber`/`pdfminer.six` [MIT] + `python-pptx` [MIT] + 既有 `python-docx` [MIT]），**硬禁 AGPL `PyMuPDF`/`fitz`**；流式真实解压字节计数 Zip Bomb/重复条目/嵌套 ZIP/XXE 预解析防护；PDF 先验 `/Encrypt` & `is_encrypted`（禁 `decrypt()`）再 `pdfplumber`，覆盖 OCG/CropBox/零透明/CMYK白/增量更新/`/XFA`/`/FileAttachment`/动作；DOCX 直接 `lxml` 走 `w:body` 剥离隐藏字/修订/`w:moveFrom`/字段指令/宏/外链；PPTX 覆盖画布外形状/隐藏页/备注/批注/宏；Text 拒 OLE2 并剥离 frontmatter/HTML 注释 | `pyproject.toml`, `privacy/adapters/{__init__,base,pdf,docx,pptx,text}.py`, `privacy/engine.py`, `cli_privacy.py`, `tests/unit/test_privacy_adapters.py` | PR-005, PR-015, PR-017, PR-018, ADR-09, T03, T04, T19, T28 |
| **支柱 5 · 完整本地/脱敏导出分离与 MCP 安全资源闭环** | `export/privacy_export.py` 统一受众守卫与独立 `output_local_full/` 内存恢复导出（临时 staging Z0 重裁剪，永不改写 Z1 `assets/` 或 `state.db`）；全格式视图一致性（含 `export_json_ir`/`output_stem`/Obsidian/Notion/PDF/DOCX 双路径可见横幅/Report 视图与不透明 `source_id`）；MCP 白名单状态门禁 + 合集隐私检测 + `_tool_report` 水合 + `_list_resources` 过滤 + `document` 防磁盘污染重渲染与 `PrivacyValidator` 二次扫描 + 安全审计（防 FK 崩溃） | `export/privacy_export.py`, `export/{__init__,markdown,docx,pdf,knowledge_base,report,report_privacy}.py`, `pipeline_import_export.py`, `mcp/server.py`, `tests/unit/test_privacy_export_mcp_p3.py`, `tests/integration/test_privacy_p3_e2e.py`, `tests/adversarial/test_privacy_p3_adversarial.py` | PR-008, PR-012, PR-013, PR-016, PR-019, EG-09, EG-12, EG-17, T22, T23, T27 |

---

## 2. 增量契约、锁定签名与核心安全不变量（Rev 2.0）

### 2.1 依赖、许可证、`mypy` 与静态守卫（`pyproject.toml` & `test_privacy_egress_static_guard.py`）

1. **可选依赖分组（零破坏核心轻量安装，PR-018 / ADR-07 / ADR-09）**：
   - `[project.optional-dependencies]` 新增：
     - `privacy = ["cryptography>=42.0"]`（Apache-2.0 / BSD）
     - `docs = ["pypdf>=5.0", "pdfplumber>=0.11", "python-pptx>=1.0"]`（BSD-3 / MIT；`python-docx>=1.1.2` 已为核心 MIT 依赖）
     - `dev` 增补 `cryptography>=42.0`、`pypdf>=5.0`、`pdfplumber>=0.11`、`python-pptx>=1.0`。
   - `[tool.mypy.overrides]` 增补 `cryptography`, `cryptography.*`, `pypdf`, `pypdf.*`, `pdfplumber`, `pdfplumber.*`, `pptx`, `pptx.*` 的 `ignore_missing_imports = true`。
   - **P2-1 硬规约**：所有引用上述可选依赖的源码文件**严禁**添加行内 `# type: ignore[import-not-found]`（因 `pyproject.toml` 启用了 `warn_unused_ignores = true`，安装依赖后行内 ignore 会导致 `mypy` 报错），统一由 `[[tool.mypy.overrides]]` 处理。
2. **AGPL `PyMuPDF` / `fitz` 永久静态禁令**：
   - `tests/unit/test_privacy_egress_static_guard.py` 强制断言：全仓 `src/video_scribe/**/*.py` AST 零 `fitz` / `pymupdf`（含静态导入、别名、`importlib.import_module`、`__import__`、`getattr`），且 `pyproject.toml` 零 `pymupdf` / `fitz` 声明。

### 2.2 密钥派生、配置单调收紧与 SQLite v5 防回滚（Stage 0 底座）

1. **`LocalKeyProvider` 扩展（`src/video_scribe/privacy/keystore.py` · 闭环 P1-1, P2-3）**：
   - 长度前缀规范编码器 `_len_prefix_join(*parts: str) -> bytes`：`b"".join(f"{len(b)}:".encode("ascii") + b + b";" for b in (p.encode("utf-8") for p in parts))`（杜绝 `|` 分隔符注入歧义）。
   - `derive_mapping_key(self, job_id: str, scope: str, *, salt: bytes) -> bytes`：
     - 校验 `job_id` 与 `scope` 非空、不含空字节与换行、`len(salt) >= 16`；
     - 纯标准库 RFC 5869 HKDF-SHA256：`PRK = HMAC-SHA256(salt, self.key_bytes)`，`info = _len_prefix_join("video-scribe:privacy-mapping-v1", job_id, scope)`，`DEK = HMAC-SHA256(PRK, info + b"\x01")`（32 字节 = 256-bit）。
   - `require_persistent_storage_for_path(self, target_path: Path) -> None`：
     - 若 `not self.is_persistent`（如 `source == "memory"`），立即抛 `PrivacyKeystoreError`；
     - 若 `self.source == "file"` 且 `self.key_file_path is not None`：校验 `resolved_key` 不在 `self.work_dir` 内、不与 `state_db_path.parent` 同目录、**且不在 `target_path.resolve().parent`（如 `privacy/`）或 `target_path.resolve().parent.parent`（如 `work/<job_id>/` 任务根目录）子树内**。
   - **Windows ACL 透明声明（P2-3）**：POSIX 强校验/设置 `0600`；Windows 尝试限制仅当前用户访问（或显式记录无法强保证 NTFS 继承 ACL，遵守 PR-020 透明边界）。
2. **配置单调收紧（`src/video_scribe/config.py` & `config/privacy_default.yaml` · 闭环 P0-2）**：
   - 新增 `PrivacyProjectionConfig(BaseModel)`（`ConfigDict(extra="forbid")`），挂载于 `PrivacyConfig.projection`：
     - `structured_first: bool = True`
     - `allow_authorized_figure_crops: bool = True`
     - `max_figure_crops_per_batch: int = Field(default=6, ge=0, le=32)`
     - `min_body_retention_ratio: float = Field(default=0.80, ge=0.0, le=1.0)`
   - **`merge_privacy_configs` 跨层 `seen` 追踪与 `tighten_with_org_policy` 单调收紧规则（闭环 P0-2, P1-R2-1）**：
     - `merge_privacy_configs(layers)` 对所有嵌套块（`checks`, `pseudonymization`, `audit`, `retention`, `projection`）维护跨层 `nested_seen: dict[tuple[str, str], bool]`：仅处理各层 `nested_obj.model_fields_set` 中显式设置的字段，首见采纳其值、后续再见严格执行下述单调算子（防止默认 `PrivacyConfig()` 基层锁死用户合法 opt-in，同时严禁任何后续层放松前置显式限制）；`tighten_with_org_policy(effective, locked)` 则**无条件**对 `locked` 的全部有效字段（含未显式书写的默认值）执行同套单调算子：
     - `pseudonymization.enabled` / `mapping_local_only` / `encrypt_at_rest`：`OR`
     - `pseudonymization.allow_persistent`：**`AND`**
     - `pseudonymization.mapping_scope`：**`"job"` 优先**
     - `audit.enabled` / `redact_secrets`：`OR`；`audit.include_raw_content`：**`AND`**；`audit.max_text_chars`：**`min`**
     - `retention.*_days`：**`min`**；`retention.keep_audit_events`：`OR`
     - `projection.structured_first`：**`OR`**
     - `projection.allow_authorized_figure_crops`：**`AND`**
     - `projection.max_figure_crops_per_batch`：**`min`**
     - `projection.min_body_retention_ratio`：**`max`**
   - `config/privacy_default.yaml` 显式落地默认 `projection:` 与 `pseudonymization:` 配置段。
3. **SQLite `SCHEMA_VERSION = 5` 防回滚迁移（`src/video_scribe/state/store.py` · 闭环 P1-1）**：
   - 新增前向迁移 `version=5, name="privacy_p3_mapping_version"`：
     ```sql
     ALTER TABLE privacy_jobs
         ADD COLUMN mapping_version INTEGER NOT NULL DEFAULT 0;
     ```
   - 新增原子方法：
     - `store.get_privacy_mapping_version(job_id: str) -> int`
     - `store.advance_privacy_mapping_version(job_id: str, version: int) -> int`（仅允许严格递增 `version > current`，校验 `privacy_jobs` 存在，防降级/回滚；否则抛 `ValueError`）。
   - `PrivacyContext`（`src/video_scribe/privacy/models.py` · 闭环 P1-2）新增向后兼容字段：
     - `pseudonymization_enabled: bool = False`
     - `mapping_epoch: str = ""`（纳入 `to_fingerprint_dict()`；内存模式使用随机不可复用进程 token 禁止跨进程复旧缓存，持久模式绑定 `f"v{mapping_version}"`）。

### 2.3 AES-256-GCM 可逆假名化、双射转义与本地恢复（`src/video_scribe/privacy/pseudonymizer.py` · 闭环 P0-1, P1-1..3, P1-6）

1. **锁定公开类型与函数签名（跨轨契约，同步定义共享 dataclass 于 `privacy/models.py`）**：
   - `PlaceholderValidationReport`（frozen dataclass in `privacy/models.py`）：
     - `valid: bool`
     - `unknown_placeholders: tuple[str, ...]`
     - `malformed_placeholders: tuple[str, ...]`
     - `malformed_escapes: tuple[str, ...]`
     - `missing_placeholders: tuple[str, ...]`
     - `ambiguous_block_ids: tuple[str, ...]`
     - `title_anomalies: tuple[str, ...]`
   - `EncryptedMappingStore`：
     - `__init__(self, path: Path, *, job_id: str, scope: str = "job", key_provider: LocalKeyProvider, allow_persistent: bool = True, encrypt_at_rest: bool = True, state_store: Any | None = None)`
     - `save(self, entries: Mapping[str, Mapping[str, str]], *, mapping_version: int | None = None) -> int`（返回新 `mapping_version`；若提供 `state_store` 同步推进 SQLite `mapping_version`）
     - `load(self, *, expected_job_id: str | None = None, expected_scope: str | None = None, min_mapping_version: int = 1) -> tuple[dict[str, dict[str, str]], int]`
     - `exists(self) -> bool`
     - `delete(self) -> None`
   - `Pseudonymizer`：
     - `__init__(self, *, job_id: str, scope: str = "job", reversible: bool = True, allow_persistent: bool = False, store: EncryptedMappingStore | None = None)`
     - `@classmethod def load_from_store(cls, store: EncryptedMappingStore, *, expected_job_id: str, expected_scope: str = "job", min_mapping_version: int = 1) -> Pseudonymizer`
     - `pseudonymize_text(self, text: str, findings: Sequence[PrivacyFinding], *, preserve_syntax: bool = True) -> str`
     - `escape_literal_placeholders(text: str) -> str`（静态/模块级函数）
     - `persist(self) -> int`（写入 `EncryptedMappingStore`，`allow_persistent=False` 时抛 `PrivacyPolicyError`）
     - `known_placeholders(self) -> frozenset[str]`
     - `mapping_snapshot(self) -> dict[str, dict[str, str]]`（仅本地内存访问，绝不外发/入日志）
     - `mapping_epoch(self) -> str`
   - `validate_cloud_placeholders(document: MergedDocument, known_placeholders: AbstractSet[str], *, expected_placeholders: AbstractSet[str] = frozenset()) -> PlaceholderValidationReport`
   - `restore_locally(sanitized_doc: MergedDocument, *, pseudonymizer: Pseudonymizer | None = None, mapping_store: EncryptedMappingStore | None = None, authorization: AuthorizationRecord, audit_sink: AuditSinkProtocol | None = None, expected_job_id: str | None = None, expected_scope: str | None = None, min_mapping_version: int = 1) -> tuple[MergedDocument, PlaceholderValidationReport]`
2. **AES-256-GCM 密文信封与强解密不变量（P1-1）**：
   - 信封 JSON 字段：`magic="VSMP1"`, `format_version=1`, `job_id`, `scope`, `mapping_version`, `salt_b64`（32B）, `nonce_b64`（12B）, `ciphertext_b64`；
   - AAD = `_len_prefix_join("vs-privacy-map-v1", job_id, scope, str(mapping_version))`；
   - 解密前强制检查：`not path.is_symlink()`、POSIX 权限 `mode & 0o077 == 0`、`magic == "VSMP1"`、`format_version == 1`、`len(salt) >= 16`、`len(nonce) == 12`、`mapping_version >= min_mapping_version`（且不低于 `state_store.get_privacy_mapping_version(job_id)` 若提供）、信封头 `job_id`/`scope` 匹配期望值；
   - 解密后验证明文 JSON 内部嵌入的 `{"job_id": ..., "scope": ..., "mapping_version": ..., "entries": {...}}` 与信封头严格一致；任何不匹配或 `InvalidTag` 一律抛 `PrivacyKeystoreError`；
   - `allow_persistent=True` 且（`encrypt_at_rest=False` 或 `cryptography` 缺失或 `not key_provider.is_persistent`）→ 100% fail-closed 抛 `PrivacyKeystoreError`（缺 `cryptography` 附 `ReasonCode.DETECTOR_UNAVAILABLE`），绝不写明文文件！
3. **100% 严格双射占位符转义 + 单遍 `text_span` 替换（P0-1）**：
   - 占位符格式：`[{TAG}_{NNN}]`，`TAG` ∈ `{"COMPANY", "PERSON", "EMAIL", "PHONE", "EMPLOYEE", "INTERNAL_URL", "PROJECT", "ACCOUNT", "ADDRESS", "CODE_ID", "AUDIO_ENTITY", "ENTITY"}`，`NNN` 为 3+ 位十进制递增编号（禁哈希原文）；
   - **单遍编码算法**：
     1. 检查 `findings`：凡含 `MarkCategory.PROTECTED`、`MarkCategory.SECRET_BODY` 或 `ReasonCode.CREDENTIAL_DETECTED` 立即抛 `PrivacyPolicyError`；
     2. 过滤带合法 `text_span` 的授权实体命中，按 `(start, -end)` 排序并去重重叠跨度（可选 `preserve_syntax=True` 时跳过命中 Markdown 围栏符号或 LaTeX `\command` 宏名的跨度）；
     3. 游标 `cursor = 0` 单遍遍历原文：
        - 对未替换间隙 `gap = text[cursor:start]` 执行无歧义自闭合转义：
          - 先将 `[[VS_ESC:` 替换为 **`[[VS_ESC:ESC]]`**；
          - 再将 `[A-Z][A-Z0-9_]*_\d{3,}` 包裹形式 `\[([A-Z][A-Z0-9_]*_\d{3,})\]` 替换为 **`[[VS_ESC:\1]]`**（由于 `[[VS_ESC:ESC]]` 内是 `ESC` 不含 `_NNN`，两次替换绝不互相干扰！）；
        - 对实体片段 `text[start:end]`：若 `reversible=True` 分配/复用同 `(tag, plaintext)` 占位符 `[TAG_NNN]`；若 `reversible=False` 输出不可逆 `[REDACTED_{TAG}]`（零映射记录）；
        - 末尾剩余间隙 `text[cursor:]` 执行相同间隙转义；
   - **单遍解码算法（`restore_locally` 内部使用）**：
     - 单正则 `re.compile(r"\[\[VS_ESC:(ESC|[A-Z][A-Z0-9_]*_\d{3,})\]\]|\[([A-Z][A-Z0-9_]*_\d{3,})\]")` 一次遍历：
       - `group(1) == "ESC"` → `"[[VS_ESC:"`
       - `group(1)` 非空且非 `"ESC"` → `f"[{group(1)}]"`
       - `group(2)` 非空 → 若 `[group(2)]` 在已验证映射表中则返回原明文（**不再二次扫描**），否则原样保留！
   - 证明：输出字母表中不存在未转义的 `[[VS_ESC:`，且 `ESC` 与 `[A-Z][A-Z0-9_]*_\d{3,}` 均不包含 `]`，对任意含 `]`、嵌套 `[[VS_ESC:...]]`、未闭合 `[[VS_ESC:abc` 或含转义串实体的 UTF-8 输入严格满足 `decode(encode(x)) == x`！
4. **云端占位符校验与恢复安全（P1-3）**：
   - `validate_cloud_placeholders` 同时在原始文本与 `normalize_text_for_detection(text).normalized` 上扫描：
     - 未知/变造占位符（大小写/位数/残缺/NFKC 混淆/零宽插入如 `[\u200bPERSON_001]`、全角 `［PERSON_001］`）；
     - 未闭合或非法 `[[VS_ESC:...` 序列（不匹配 `\[\[VS_ESC:(?:ESC|[A-Z][A-Z0-9_]*_\d{3,})\]\]` 的所有 `[[VS_ESC:` 出现）；
     - `missing_placeholders` 单独记录于报告（因 `SYSTEM_PROMPT` 规则 2 允许省略重复页眉页脚，不因此污染无关块）；
     - 对 `MergedDocument.title` 的异常写入 `title_anomalies`（并设 `valid = False`）；对块异常加入 `ambiguous_block_ids` 并在 `restore_locally` 中强制 `block.redaction_uncertain = True` 且并入 `unverified_block_ids`。
   - `restore_locally` 授权校验：
     - `authorization` 不可为空、未撤销、时区感知且未过期；
     - `job` 作用域要求 `authorization.job_id == sanitized_doc.job_id`；`collection:<col_id>` 作用域允许 `authorization.job_id in {sanitized_doc.job_id, col_id}` 且 `expected_scope == sanitized_doc.privacy_view.mapping_scope`；
     - 若 `authorization.allowed_categories` 非空，拒绝恢复映射表中超出 `allowed_categories` 的类别（默认兼容标准实体类别映射）；
     - 写最小化 `RESTORE` 审计事件（0 原文），严禁写回 `state.db`。

### 2.4 结构化最小投影优先与授权局部图补充（`src/video_scribe/privacy/projection.py` · 闭环 P1-4）

1. **锁定公开类型与函数签名**：
   - `AuthorizedFigureCrop`（frozen dataclass in `privacy/models.py`）：
     - `frame_id: str`
     - `bbox_norm: NormBBox`
     - `z1_artifact: PreparedFrameArtifact`（**强绑定已验证 Z1 产物，绝不接受原始 Z0 路径/字节**）
     - `crop_bytes: bytes`
     - `crop_sha256: str`
     - `content_type: str`
     - `redaction_uncertain: bool = False`
   - `StructuredProjectionResult`（frozen dataclass in `privacy/models.py`）：
     - `decision: PrivacyDecision`
     - `reason_codes: tuple[ReasonCode, ...]`
     - `policy_fingerprint: str`
     - `projected_blocks: tuple[DocumentBlock, ...]`
     - `authorized_crops: tuple[AuthorizedFigureCrop, ...]`
     - `findings: tuple[PrivacyFinding, ...]`
     - `body_retention_ratio: float`
     - `mapping_epoch: str = ""`
   - `build_structured_projection(blocks, *, job_id, source_id, policy_engine, authorization, source_classification, pseudonymizer=None, candidate_figure_crops=(), z1_artifacts_by_frame=None, config=None, ocr_provider=None, cancel_token=None) -> StructuredProjectionResult`
   - `build_structured_outbound_payload(projection: StructuredProjectionResult, *, destination_id: str, model_id: str, normalized_url: str, job_id: str, purpose: RequestPurpose = RequestPurpose.RECOGNIZE_BATCH) -> ImmutableOutboundPayload`
2. **核心防绕过不变量（P1-4）**：
   - **Z1 裁剪图强溯源**：每个候选局部图必须对应 `z1_artifacts_by_frame[frame_id]`（校验 `z1_artifact.artifact_ref.sha256 == hashlib.sha256(z1_artifact.frozen_bytes).hexdigest()` 与 `policy_fingerprint` 一致），裁剪只能从 `z1_artifact.frozen_bytes` 内存解码生成并经 `inspect_cropped_figure_z1` 返回 `safe_to_emit=True`；
   - **防拆图拼整页绕过**：同一 `frame_id` 下全部待附加局部图的精确**并集面积**（使用像素网格或精确矩形并集计算）必须严格 `< 0.85`（单框面积与并集面积双检），且总图数 `<= config.projection.max_figure_crops_per_batch`；超出则拒收/降级 `REVIEW` + `CONTENT_LOSS`；
   - **零正文除零保护**：`total_chars == 0` 时 `body_retention_ratio = 1.0`；低于 `config.projection.min_body_retention_ratio` 时附加 `ReasonCode.CONTENT_LOSS` 并升级决策至至少 `REVIEW`；
   - **`PrivacyValidator` 扩展（`privacy/validator.py` · 闭环 P1-4, P1-R2-4）**：
     - 检查结构化载荷中附加图像数量不超过 `config.projection.max_figure_crops_per_batch`，且当 `config.projection.allow_authorized_figure_crops is False` 时拒绝携带任何结构化补充局部图；
     - 扩展 `_PATH_PATTERNS` 并严格负向后瞻锚定（防误伤合法 URL 如 `https://api.example.com/v1/var/x`）：
       - Windows 盘符路径（正/反斜杠）：`(?<![A-Za-z0-9:/])[A-Za-z]:[\\/][^\s"'<>|]+`
       - Windows UNC 路径：`(?<![A-Za-z0-9:/])(?:\\\\|//)[A-Za-z0-9._-]+(?:[\\/][^\s"'<>|]+)+`
       - Unix 本机根路径：`(?<![A-Za-z0-9_.:/-])/(?:Users|home|tmp|var|etc|root|opt|private|mnt)/[^\s"'<>|]*`
       - `file://` URI：`(?i)\bfile://[^\s"'<>|]*`

### 2.5 本地字幕/ASR 脱敏与合集跨源最严合并（闭环 P0-5, P0-6）

1. **本地字幕与 ASR 脱敏（`src/video_scribe/privacy/subtitle_privacy.py` & `ingest/subtitles.py`）**：
   - `SubtitleSanitizationResult`（frozen dataclass in `privacy/models.py`）：`decision`, `reason_codes`, `cues: tuple[SubtitleCue, ...]`, `findings: tuple[PrivacyFinding, ...]`, `redacted_count: int`。
   - `sanitize_subtitle_cues(cues, *, privacy_config, job_id, source_id, source_classification, authorization=None, pseudonymizer=None) -> SubtitleSanitizationResult`。
   - **`transcribe_video_audio` 顺序修正（P0-6）**：
     - 本地 `transcriber_fn` 分支优先于云端 `allow_raw_audio_upload` 阻断检查（仅当需要向外部 HTTP 端点发包时才检查 `allow_raw_audio_upload` 与 `privacy_gateway`）；
     - 若本地 `transcriber_fn` 失败或缺失，在 Privacy Shield 下**严禁**回退云端原始音轨上传，抛 `PrivacyPolicyError(..., reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,), decision=PrivacyDecision.LOCAL_ONLY)`；
     - `asr_transcript.json` 保持 Z0 本地原始转录（绑定 `policy_fingerprint` + `privacy_mode`），对齐进 IR 前必须在内存中执行 `sanitize_subtitle_cues`！
2. **合集跨源隔离与 `privacy/batch_privacy.py`（P0-5, P0-6）**：
   - 新建 `src/video_scribe/privacy/batch_privacy.py` 承载合集隐私核心逻辑（确保 `batch_merge.py <= 900L` 与 `batch.py <= 900L`）：
     - `resolve_child_authorization(source_authorizations, item, fallback_auth=None) -> AuthorizationRecord | None`（禁止跨子项借用授权；若配置了 `source_authorizations` 则未命中子项返回 `None`）；
     - `is_child_privacy_reuse_valid(child_dir: Path, child_job_id: str, effective_privacy: PrivacyConfig, expected_auth: AuthorizationRecord | None) -> bool`（快速复用前强制核查 `privacy_jobs.state`、`policy_fingerprint` 与 `privacy_authorizations` 未撤销/未过期）；
     - `merge_collection_privacy_views(entries, *, global_block_id_map, final_blocks) -> PrivacyViewMetadata | None`（落地 5 条最严不变量：混合 `None`+受保护 → `local_full, shareable_external=False`；任一 `local_full`/`restored` → `local_full, shareable_external=False`；仅全体共享同一 `"collection:<id>"` 才保留 `mapping_scope`，否则 `None`；基于 `global_block_id_map` 与 `blk.redaction_uncertain` 精确重映射全局 `unverified_block_ids`）；
     - `sanitize_collection_provenance_and_warnings(...)` & `sanitize_collection_warnings(...)`：`sanitized` 合并时将 `root_dir`、`source_path`、`rel_path`、`chapter_title` 与 **`child_job_id`** 全部不透明哈希，且在 `batch.py:730-731` 追加 `collection_warnings` **之后**对 `merged_doc.warnings` 再次执行全量敏感路径/标题清洗（闭环 P1-R2-3）。
   - `batch.py` 中无论是本地侧车字幕（`load_subtitles(sidecar)`）还是本地 ASR 字幕（`transcribe_video_audio(...)`），在 Privacy Shield 启用时**一律**经 `sanitize_subtitle_cues` 脱敏并裁决后再调用 `align_subtitles_to_document`（闭环 P1-R2-3）；严禁向共享 `child_pipeline` 可变注入不同子项的 `privacy_authorization`（按子项独立构造轻量子 `VideoScribePipeline` 实例或使用独立上下文参数）。

### 2.6 MIT/BSD 原生 PDF / DOCX / PPTX / Text 安全输入适配器（`src/video_scribe/privacy/adapters/` · 闭环 P0-3, P0-4, P1-5, P1-6）

1. **锁定公开入口签名**：
   - `DocumentAdapterResult`（frozen dataclass in `privacy/models.py`）：
     - `source_format: str`（`"pdf"` | `"docx"` | `"pptx"` | `"text"` | `"unknown"`）
     - `blocks: tuple[DocumentBlock, ...]`
     - `findings: tuple[PrivacyFinding, ...]`
     - `decision: PrivacyDecision`
     - `reason_codes: tuple[ReasonCode, ...]`
     - `metadata_summary: dict[str, str]`（仅键名/计数，0 明文秘密）
     - `hidden_content_types: tuple[str, ...]`
     - `detector_unavailable: bool = False`
   - `inspect_and_project_document(path: Path, *, job_id: str, source_id: str, policy_engine: PrivacyPolicyEngine, source_classification: SourceClassification = SourceClassification.UNKNOWN, authorization: AuthorizationRecord | None = None, cancel_token: CancelToken | None = None) -> DocumentAdapterResult`（导出于 `privacy/adapters/__init__.py` 与 `privacy/engine.py`）。
2. **Zip Bomb / 重复条目 / 预解析 XXE 防线（`adapters/base.py` · 闭环 P0-3）**：
   - `validate_zip_archive_safety(path: Path, *, max_depth: int = 16) -> tuple[list[str], list[PrivacyFinding]]`：
     - 路径校验（禁 URI/UNC/空字节/越界 symlink）+ 文件大小上限 `50 MB`；
     - 逐条流式分块（64 KB）真实解压读取，跨所有嵌套递归共享同一可变 `_ZipBudget(remaining_entries=2000, remaining_total_bytes=100 * 1024 * 1024)`，校验**真实单条目解压字节（`<= 25 MB`）**、**跨嵌套全局真实总解压字节（`<= 100 MB`）**、真实压缩比（当单条真实解压 `> 1 MB` 且 `actual_decompressed / max(1, compress_size) > 100` 立即拒）、全局总条目数 `<= 2000`（闭环 P0-3, P1-R2-2）；
     - 拒绝重复条目名（按 `name.replace("\\", "/").lstrip("/").casefold()` 归一化判重）、绝对路径、盘符、`..`、空字节与 Unix symlink 标志；
     - 对嵌套 `.zip`/`.docx`/`.pptx`/`.xlsx` 字节流递归执行同套检查并扣除同一 `_ZipBudget` 直至 `max_depth = 16`；
     - 在 `python-docx`/`python-pptx` 打开文件**之前**，遍历压缩包内所有 `.xml`/`.rels` 字节：用 `lxml.etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)` 预解析后显式校验 **`bool(elem.getroottree().docinfo.doctype)` 为 `False` 且文档树无任何实体节点（`isinstance(node, etree._Entity)` 或 `node.tag is etree.Entity`，因 `etree.Entity` 为工厂函数而非类型）**（100% 免疫 UTF-16LE/BE、UTF-32 编码绕过 ASCII `<!DOCTYPE`/`<!ENTITY` 字节扫描！）（闭环 P0-3, P1-R2-2）。
3. **PDF 安全适配器（`adapters/pdf.py` · 仅 `pypdf` + `pdfplumber` · 闭环 P0-4）**：
   - 严禁导入 `fitz`/`pymupdf`；缺 `pypdf` 或 `pdfplumber` 时 fail-closed 返回 `detector_unavailable=True` + `ReasonCode.DETECTOR_UNAVAILABLE` + `LOCAL_ONLY`/`REVIEW`。
   - **加密/DRM 绝对前置检查**：读取原始字节扫描 `/Encrypt` 并用 `pypdf.PdfReader(path)` 检查 `reader.is_encrypted` 与 `"/Encrypt" in reader.trailer`——**绝不调用 `reader.decrypt()`**；任一命中即标 `MarkCategory.PROTECTED` + `ReasonCode.PROTECTED_MARK` 并立即返回空投影，**绝不进入 `pdfplumber.open()`**！
   - 增量更新检测：扫描原始字节 `%%EOF` 出现次数 `> 1` 或 `/Prev` 键 → 记 `HIDDEN_CONTENT`。
   - 页数上限 `MAX_PDF_PAGES = 500`（超限返 `UNSUPPORTED_FORMAT` + `REVIEW`/`LOCAL_ONLY`）。
   - 深度结构风险检测：文档信息字典 & XMP (`DOC_METADATA`)、`/OCProperties`/`/OCGs` 隐藏图层 (`HIDDEN_CONTENT`)、`/AcroForm` 与 `/XFA` (`HIDDEN_CONTENT`)、`/Names -> /EmbeddedFiles` 与 `/FileAttachment`/`/RichMedia`/`/3D` 注释 (`HIDDEN_CONTENT`)、根/页/注释/书签/表单的 `/JS`/`/JavaScript`/`/OpenAction`/`/AA`/`/A`/`/Launch`/`/GoToR`/`/SubmitForm` (`PROTECTED` / `HIDDEN_CONTENT`)、`/URI` 外部链接 (`CODE_ID`)。
   - `pdfplumber` 可见文本与表格提取时剔除隐藏字符：`rendering_mode == 3`、字号 `< 1.0`、零透明度（`ca == 0` / `CA == 0`）、纯白/近白填充色（RGB 全 `>= 0.97`、灰度 `>= 0.97`、CMYK `(0,0,0,0)` / 全部 `<= 0.03`）、或坐标落于页面 `CropBox`/`MediaBox` 之外的字符 → 记 `HIDDEN_CONTENT` 且绝不进入可见投影！
4. **DOCX 安全适配器（`adapters/docx.py` · 闭环 P0-3, P1-5）**：
   - 先过 `validate_zip_archive_safety`（含全 XML/rels 预解析防 XXE）；
   - 检测 `word/vbaProject.bin` / `vbaData.xml` / `.docm` MIME → `PROTECTED`；
   - 检测 `docProps/{core,app,custom}.xml` → `DOC_METADATA`；
   - 检测 `word/comments.xml`、`word/footnotes.xml`、`word/endnotes.xml`、`word/header*.xml`、`word/footer*.xml`、`word/embeddings/*`、`word/activeX/*`、`customXml/*`、`*.rels` 中 `TargetMode="External"` → `HIDDEN_CONTENT` / `CODE_ID`；
   - **直接基于 hardened `lxml` 遍历 `word/document.xml` 的 `w:body`**：
     - 检测并**彻底排除** `w:del`、`w:delText`、`w:moveFrom`、`w:rPrChange`（修订记录）、含 `w:vanish` 或 `w:webHidden` 的 `w:r`（隐藏文字）、以及 `w:instrText`/`w:fldSimple` 中的 `INCLUDEPICTURE` / `INCLUDETEXT` / `HYPERLINK` 外部字段（记 `HIDDEN_CONTENT` / `CODE_ID`，不抓取外链）；
     - 仅白名单投影可见标题、段落与表格，执行 `CompositeSemanticDetector` 与 `PrivacyPolicyEngine` 裁决。
5. **PPTX 安全适配器（`adapters/pptx.py` · 闭环 P0-3, P1-5）**：
   - 先过 `validate_zip_archive_safety`；缺 `python-pptx` 时 fail-closed 返回 `detector_unavailable=True`。
   - 检测 `ppt/vbaProject.bin` / `.pptm` → `PROTECTED`；`docProps/*` → `DOC_METADATA`；`ppt/notesSlides/*`、`ppt/comments/*`、`ppt/embeddings/*`、`ppt/activeX/*`、`ppt/tags/*`、`ppt/media/*`、隐藏幻灯片（`slide.xml` `show="0"` 或 `presentation.xml` `p:sldId` `show="0"`）、`*.rels` `TargetMode="External"` → `HIDDEN_CONTENT` / `CODE_ID`（全部排除出默认投影！）；
   - 检测并排除画布外隐藏形状（`shape.left < 0` 或 `shape.top < 0` 或 `shape.left >= slide_width` 或 `shape.top >= slide_height` → `HIDDEN_CONTENT`）；
   - 仅白名单投影可见幻灯片标题、正文文本框架与表格。
6. **纯文本/Markdown/字幕安全适配器（`adapters/text.py` · 闭环 P1-5）**：
   - 魔数预检拒绝 PDF (`%PDF-`)、ZIP (`PK\x03\x04`)、旧版 OLE2 二进制 `.doc`/`.ppt` (`\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1`) 及空字节二进制文件（`UNSUPPORTED_FORMAT`）；
   - 检测并从可见投影中剥离 YAML frontmatter 与 HTML 注释 `<!-- ... -->`（记 `DOC_METADATA` / `HIDDEN_CONTENT`）；
   - 检测 Markdown 远程图/链接、引用链接定义 `[id]: http...` 以及 HTML `<img src=...>` / `<a href=...>`（记 `CODE_ID` / `HIDDEN_CONTENT`）；
   - 白名单投影标题/段落/表格/代码块/公式，执行本地语义扫描与策略裁决。

### 2.7 完整本地/脱敏双视图导出分离与 MCP 安全资源闭环（闭环 P0-7, P1-6, P2-2, P2-4）

1. **导出受众守卫与本地恢复导出（`src/video_scribe/export/privacy_export.py` · 锁定签名）**：
   - `validate_export_audience(doc: MergedDocument, *, audience: Literal["local", "external_sanitized"] = "local") -> None`
   - `privacy_view_banner_text(doc: MergedDocument) -> str | None`（返回 `"LOCAL FULL VIEW — DO NOT SHARE EXTERNALLY"` 或 `"SANITIZED VIEW (PRIVACY SHIELD)"` 或 `None`）
   - `export_local_restored_document(sanitized_doc: MergedDocument, output_dir: Path, options: ExportOptions, *, pseudonymizer: Pseudonymizer | None = None, mapping_store: EncryptedMappingStore | None = None, authorization: AuthorizationRecord, audit_sink: AuditSinkProtocol | None = None, work_dir: Path | None = None, keyframes: Sequence[KeyframeRecord] = (), recrop_z0_figures: bool = False, cancel_token: CancelToken | None = None) -> tuple[MergedDocument, ExportResult, PlaceholderValidationReport]`
     - 内存中经 `restore_locally` 派生 `local_full` 文档；
     - 校验 `output_dir` 与 `sanitized` 输出目录隔离（若 `work_dir` 提供且 `output_dir.resolve() == (work_dir / "output").resolve()` 则抛 `ValueError` 防止覆盖 `sanitized` 产物！）；
     - 若 `recrop_z0_figures=True`：在独立 `tempfile.TemporaryDirectory()` 内临时重裁剪 Z0 原图（仅针对 `block.figure_asset_path` 非空的图块，保留 Z1 已被 `unlink` 隔离图表的省略语义！），绝不修改 `work/<job_id>/assets/`；
     - 绝不回写 `state.db` 或 `merged_document.json`。
2. **全格式视图分离与路径脱敏（闭环 P0-7, P1-6, P2-2）**：
   - `output_stem(doc)`（`export/markdown.py`）：当 `doc.privacy_view is not None and doc.privacy_view.view_kind == "sanitized"` 且 `doc.title.strip()` 为空时，**严禁**回退 `Path(doc.source_video).stem`，改用 `_privacy_source_id(doc)`；
   - `export_json_ir(doc, output_dir)`：当 `view_kind == "sanitized"` 时序列化前以 `_privacy_source_id(doc)` 替换 `source_video`；
   - `export/knowledge_base.py`（Obsidian / Notion ZIP）：`sanitized` 视图中 `source:` 与空标题回退均使用 `_privacy_source_id(doc)`；写入 `privacy_view` / `shareable_external` / `restored` / `policy_fingerprint`；为 `redaction_uncertain` 块追加 `_REDACTION_UNCERTAIN_WARNING`；绝不将 `mappings.enc` / `privacy/` 打入 ZIP；
   - `export/docx.py`（Pandoc 与 `python-docx` **双路径**）与 `export/pdf.py`：渲染可见 `privacy_view_banner_text(doc)` 横幅/告警框，`sanitized` 视图禁止将原始 `source_video` 路径作为标题回退或写入文档属性，同步渲染 `redaction_uncertain` 警告；
   - `export/report_privacy.py` & `export/report.py`（`report.py <= 900L`）：将 `meta.privacy_view`（含 `local_restricted: True`）与 `sanitized` `source_video` 脱敏逻辑置于 `report_privacy.py`，`report.py` 仅作薄调用。
3. **MCP 安全资源闭环（`src/video_scribe/mcp/server.py` · 闭环 P0-7, P1-6）**：
   - `MCPPrivacyFilter._resource_gate_error`：改用严格状态白名单 `{"COMPLETE", "RESPONSE_COMMITTED", "APPROVED", "CANDIDATE_READY"}`；检查 `view.origin_kind != "untrusted_external_import"`；
   - `MCPPrivacyFilter.job_is_private`：同步检查 `batch_manifest.json`（及 `items/*/state.db` 与 `items/*/privacy/`），杜绝批量合集在默认配置下绕过门禁；
   - `_tool_report`：调用 `self._hydrate_job_privacy(work_dir, job_id, self._config)`；
   - `_list_resources`：对离线/阻断/未获 `MCP_RESOURCE_READ` 授权/非 `shareable_external` 的隐私任务，**过滤隐藏**其 `document`/`provenance`/`manifest` URI（保留 `videoscribe://jobs` 脱敏清单）；
   - `_read_resource` 读取隐私 `document`：
     - 从 `JobStore(job_dir).load_merged_document()` 验证 `view_kind == "sanitized" and shareable_external and not restored` 并确定性重渲染 `sanitized` Markdown（彻底阻断磁盘 `output/*.md` 被 `local_full` 覆盖污染！）；
     - 放行前运行 `PrivacyValidator` 独立文本扫描（凭证、保护标记、本地路径、高敏词、定制规则、默认 Canary），命中即 `MCPToolError` 拒绝；
     - 安全写入 `privacy_audit_events`（仅当 `store.load_privacy_job(job_id) is not None` 时写库，防外键 `IntegrityError` 崩溃！）。
   - `cli_privacy.py`：`privacy scan` 接入 `inspect_and_project_document`（0 外发），并新增 `privacy restore`（仅本地受控导出至 `--output-dir`）。

---

## 3. 3+1 多 Agent 分工与严格文件所有权白名单（Rev 2.0）

> 严格执行 `AGENTS.md` §2–§3、`docs/governance/01-multi-agent-collaboration.md` 模式 C 与「禁止既当运动员又当裁判」原则；Opus 5.5 遵循 5 条防烧额度禁令（常规研发不调用）。

| 阶段 / 轨道 | 执行角色（精确配置） | 独立审查 / 对抗角色 | 独占文件所有权白名单（严格互不相交） |
| :--- | :--- | :--- | :--- |
| **Stage 0 · 契约冻结与公共底座** | **Neon** (`antigravity` · `gemini-4-neon` · `high`) | **Hydrogen**（全新冷上下文复审 Rev 2.0 → `APPROVE`） | `docs/architecture/23-privacy-shield-p3-contract.md`, `pyproject.toml`, `src/video_scribe/config.py`, `config/privacy_default.yaml`, `src/video_scribe/privacy/keystore.py`, `src/video_scribe/privacy/models.py`, `src/video_scribe/state/store.py`（v5 `mapping_version`）, `tests/unit/test_privacy_store.py`（v5 迁移断言）, `tests/unit/test_privacy_egress_static_guard.py`（增 AGPL `PyMuPDF`/`fitz` 禁令） |
| **Track 3A · AES-256-GCM 假名化与结构化最小投影** | **DeepSeek** (`opencode` · `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立密码学与安全红队审查 | `src/video_scribe/privacy/pseudonymizer.py`, `src/video_scribe/privacy/projection.py`, `src/video_scribe/recognition/prompts.py`, `src/video_scribe/privacy/validator.py`, `tests/unit/test_privacy_pseudonymizer.py`, `tests/unit/test_privacy_projection.py` |
| **Track 3B · MIT/BSD 原生 PDF / DOCX / PPTX / Text 安全适配器** | **DeepSeek** (`opencode` · `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立解析安全红队审查 | `src/video_scribe/privacy/adapters/__init__.py`, `src/video_scribe/privacy/adapters/base.py`, `src/video_scribe/privacy/adapters/pdf.py`, `src/video_scribe/privacy/adapters/docx.py`, `src/video_scribe/privacy/adapters/pptx.py`, `src/video_scribe/privacy/adapters/text.py`, `src/video_scribe/privacy/engine.py`, `tests/unit/test_privacy_adapters.py` |
| **Track 3C · 字幕/ASR 脱敏、合集最严合并、双视图导出与 MCP 闭环** | **DeepSeek** (`opencode` · `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 独立安全红队审查 | `src/video_scribe/privacy/subtitle_privacy.py`, `src/video_scribe/privacy/batch_privacy.py`, `src/video_scribe/ingest/subtitles.py`, `src/video_scribe/batch.py`, `src/video_scribe/batch_merge.py`, `src/video_scribe/export/privacy_export.py`, `src/video_scribe/export/__init__.py`, `src/video_scribe/export/markdown.py`, `src/video_scribe/export/docx.py`, `src/video_scribe/export/pdf.py`, `src/video_scribe/export/knowledge_base.py`, `src/video_scribe/export/report.py`, `src/video_scribe/export/report_privacy.py`, `src/video_scribe/pipeline_import_export.py`, `src/video_scribe/cli_privacy.py`, `src/video_scribe/mcp/server.py`, `tests/unit/test_privacy_subtitle_batch_p3.py`, `tests/unit/test_privacy_export_mcp_p3.py` |
| **Track 3D · P3 端到端集成与异构对抗压测** | **DeepSeek** (`opencode` · `opencode-go/deepseek-v4.1-flash`) | **Hydrogen** 全新冷上下文终审 | `src/video_scribe/privacy/__init__.py`, `tests/integration/test_privacy_p3_e2e.py`, `tests/adversarial/test_privacy_p3_adversarial.py` |
| **红队终审与里程碑收口** | **Neon**（`≤ 30L` 精准修口或退回 DeepSeek）+ **Hydrogen**（冷上下文全量安全与密码学终审 `0 P0 / 0 P1`） | 交叉独立签收 | `packaging/video_scribe_studio.spec`（补齐 P3 隐藏导入）, `docs/architecture/00-current-system-map.md`, `docs/roadmap.md`, `docs/architecture/24-privacy-shield-p3-closure-report.md` |

---

## 4. P3 退出门禁（Exit Criteria）

1. 本契约 Rev 2.1 经全新冷上下文 **Hydrogen** 复审签收 `APPROVE`（`0 P0 / 0 P1`）；全部 P3 实现经全新冷上下文 **Hydrogen** 最终安全与密码学红队审查签收 `APPROVE`（`0 P0 / 0 P1`）。
2. **确定性安全红线**：
   - AES-256-GCM 密文长度前缀 AAD、独立 96-bit nonce、SQLite v5 `mapping_version` 防回滚、无持久安全密钥源/缺 `cryptography` 100% fail-closed、映射外泄或跨任务串扰 `= 0`；
   - `[[VS_ESC:ESC]]` 自闭合转义 100% 双射；云端未知/变造/Unicode 混淆/残缺转义 100% 标 `redaction_uncertain` 绝不猜测还原；
   - 强 AST 外发守卫 0 违例（仅 `privacy/gateway.py` 导入 `httpx`）；全仓与 `pyproject.toml` 零 `PyMuPDF`/`fitz`；
   - PDF/DOCX/PPTX/Text 隐藏内容/加密/宏/外链/流式 Zip Bomb/重复条目/XXE/OLE2 扩展名欺骗 0 绕过；
   - 原始音频默认外发 `= 0`；本地 ASR 失败禁云端回退；合集跨源合并 0 扩权；`local_full`/`restored` 试图写入 `state.db`、导出至 `external_sanitized` 或经 MCP 读出均 `= 0` 绕过。
3. **质量门禁全绿**：`ruff` 0 错、4 矩阵 `mypy`（`win32`/`linux` × `3.11`/`3.12`）0 错、全量 `pytest` 0 失败（新增 P3 测试 0 跳过）、`video-scribe benchmark --json` 全部 8 场景全绿、M2 行数/函数长度及 PyInstaller 隐藏导入护栏全绿。
4. 本地提交并刷新 XERJ 索引后向维护者汇报，**未经明确确认严禁执行 `git push`**。
