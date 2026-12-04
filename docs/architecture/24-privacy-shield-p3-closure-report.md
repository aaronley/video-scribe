# 24 · Phase 15 — Privacy Shield · Milestone P3 最终关闭报告、追溯矩阵与安全审查记录

> **里程碑状态**：**`CLOSED / ACCEPTED`**（满足 P3 契约 Rev 2.1 全部退出门禁；独立冷上下文 Hydrogen 终审 **`Open P0 = 0, Open P1 = 0`**；维护者已确认批准关闭 P3 并推送至 `origin/main` @ `a15a400`）
> **基线提交**：`main @ bb48eae`（基于 `3a2ab8c`；P0 / P1 / P2 均已 `CLOSED / ACCEPTED`）
> **主控架构师**：Neon（`gemini-4-neon` · `high`）
> **独立冷上下文最终安全签收**：Hydrogen（Contract R1 `ctx_7a9cf0728ddb` → R2 `ctx_b2db6e339f93` → **R3 `ctx_2084a0a6c97e` `APPROVE` 0 P0 / 0 P1**；Code R1 `ctx_ffaf0e162562` `REJECT` 2 P0 / 3 P1 / 4 P2 → **Code R2 `ctx_18108d4dca1c` `APPROVE` · `Open P0 = 0, Open P1 = 0`**）
> **前置权威契约**：[23-privacy-shield-p3-contract.md](23-privacy-shield-p3-contract.md)（Frozen Rev 2.1，Hydrogen `ctx_2084a0a6c97e` `APPROVE`）/ [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [22-privacy-shield-p2-closure-report.md](22-privacy-shield-p2-closure-report.md)

---

## 1. P3 五大支柱交付与退出门禁核验总表

| 支柱 / 门禁 | 交付范围与关键不变量 | 核验状态 | 精确证据 |
| :--- | :--- | :---: | :--- |
| **支柱 1 · AES-256-GCM 加密可逆假名化（PR-008）** | `LocalKeyProvider` RFC 5869 HKDF-SHA256 按 `(job_id, scope, salt)` 派生 32 字节映射密钥（`encode_length_prefixed` 防拼接碰撞、`require_persistent_storage_for_path` 强制主密钥与 `work_dir`/`state.db`/`mappings.enc` 隔离）；`EncryptedMappingStore` AES-256-GCM 密文封包（每保存新 32B salt + 12B nonce + `AAD` 绑定 `job_id/scope/mapping_version`）+ SQLite v5 `privacy_jobs.mapping_version` 严格单调防回滚（拒绝 `bool` 与 symlink）；`Pseudonymizer` 确定性双射占位符冲突转义（`[[VS_ESC:ESC]]` 无条件转义、`CREDENTIAL_DETECTED`→`SECRET_BODY`→`PROTECTED` 优先级硬拒绝）；`validate_cloud_placeholders` 基于 `NormalizedTextView.map_span` 捕获 `Cf`/NFKC/全角混淆共现与未知/缺失/标题异常；`restore_locally` 强校验 `authorization.job_id == sanitized_doc.job_id == pseudonymizer.job_id` 与有效授权，仅在内存衍生 `local_full`（绝不写回 `state.db`） | **PASS** | `privacy/{keystore,pseudonymizer,models}.py`, `state/store.py` (v5), `tests/unit/test_privacy_{pseudonymizer,store}.py`, `tests/adversarial/test_privacy_p3_adversarial.py`, `tests/integration/test_privacy_p3_e2e.py` |
| **支柱 2 · 结构化最小投影优先与授权局部图补充** | `PrivacyProjectionConfig` + `merge_privacy_configs` 跨层 `nested_seen` 单调收紧；`build_structured_projection` 优先投影文本/表格/代码块/公式/Mermaid，经 `_semantic_context_from_config(cfg)` 全量接线 `cfg.semantic` 与 `cfg.checks.multilingual_semantic`；授权 Z1 局部图补充强制校验 `Z1` 冻结帧 SHA-256、策略指纹、单图面积 `≤ 0.85`、单帧并集面积 `≤ 0.85`（拒绝的超大裁剪绝不污染 `seen_boxes`）、单批上限 `max_figure_crops_per_batch` 与二次视觉分类；`build_structured_outbound_payload` + 中性 `build_structured_projection_prompt` + `PrivacyValidator` 负后行路径正则与裁剪数量校验 | **PASS** | `config.py`, `config/privacy_default.yaml`, `privacy/{projection,validator}.py`, `recognition/prompts.py`, `tests/unit/test_privacy_projection.py`, `tests/adversarial/test_privacy_p3_adversarial.py` |
| **支柱 3 · 本地字幕/ASR 脱敏与合集跨源最严合并** | `ingest/subtitles.py` 修正本地 `transcriber_fn` 优先于云端 `allow_raw_audio_upload` 阻断顺序（本地失败严禁回退云端，返 `DETECTOR_UNAVAILABLE` + `LOCAL_ONLY`）；`privacy/subtitle_privacy.py` 在对齐入 IR 前本地脱敏所有侧车/ASR 字幕（凭证/受保护标记直接 `BLOCK` 并清空 `cues`）；`privacy/batch_privacy.py` 承载每子项独立授权解析（严禁跨子项借用父级或兄弟授权，`batch.py` `transcribe_video_audio` 与子管道均严格传入 `item_authorization`）、快速复用前核查状态/策略指纹/撤销授权、跨源最严视图合并（`None`/混合/`local_full`/`restored` 均收紧为 `local_full, shareable_external=False`；全局 `unverified_block_ids` 精确重映射；仅统一 `collection:<id>` 保留 `mapping_scope`）与后置 `collection_warnings`/溯源不透明哈希脱敏 | **PASS** | `privacy/{subtitle_privacy,batch_privacy}.py`, `ingest/subtitles.py`, `batch.py` (843L), `batch_merge.py` (888L), `tests/unit/test_privacy_subtitle_batch_p3.py`, `tests/adversarial/test_privacy_p3_adversarial.py` |
| **支柱 4 · MIT/BSD 原生 PDF / DOCX / PPTX / Text 安全输入适配器** | 严格禁用 AGPL `PyMuPDF`/`fitz`（`test_privacy_egress_static_guard.py` 静态 AST + `pyproject.toml` 双重强禁）；`adapters/base.py` 统一 Zip Bomb 限额（共享跨嵌套可变 `_ZipBudget` 2000 条目 / 100 MB 总解压 / 25 MB 单条 / >1 MB 压缩比 >100 拒、每层独立 `seen_names` 防内嵌 OOXML 误杀、路径穿越/symlink/重复条目拦截、`lxml` 预解析检查 `docinfo.doctype` 与实体节点免疫 UTF-16/UTF-32 XXE）；`adapters/pdf.py`（`pypdf` + `pdfplumber`）绝对前置 `/Encrypt` 拦截（绝不调用 `decrypt()`、绝不进入 `pdfplumber`）、增量更新/活动内容/隐藏图层/白字/不可见字剔除；`adapters/docx.py` & `adapters/pptx.py` 大小写无关 `docProps` 与 `[Content_Types].xml`、VBA 宏硬阻断、隐藏文本/修订/批注/备注/画布外元素剥离；`adapters/text.py` 魔数拒 OLE2/伪装二进制并剥离 frontmatter/HTML 注释；`PrivacyEngine.inspect_and_project_document` 薄委托 | **PASS** | `pyproject.toml`, `privacy/adapters/{__init__,base,pdf,docx,pptx,text}.py`, `privacy/engine.py`, `tests/unit/test_privacy_adapters.py`, `tests/unit/test_privacy_egress_static_guard.py`, `tests/adversarial/test_privacy_p3_adversarial.py` |
| **支柱 5 · 完整本地/脱敏双视图导出与 MCP 安全资源闭环** | `export/privacy_export.py` 实现 `validate_export_audience`（`external_sanitized` 硬拒 `local_full`/`restored`/`shareable_external=False`）、`privacy_view_banner_text`（MD/DOCX/PDF/KB/Report 全格式显式横幅，含 Pandoc 复用路径）与 `export_local_restored_document`（拒绝写入 `work_dir`/`work_dir/output`、`mappings.enc` 绝不入包）；`cli_privacy.py` 落地 `privacy restore` 与 `inspect` 文档适配输出；`mcp/server.py` 私有任务强制从 `state.db` 重渲染 `sanitized` 视图（免疫磁盘 `output_root/*.md` 被 `local_full` 覆写泄露）、`resources/list` 隐藏 `provenance`、子目录批量隐私检测与无 `privacy_jobs` 行拒绝不触发 SQLite FK 错 | **PASS** | `export/{privacy_export,__init__,markdown,docx,pdf,knowledge_base,report,report_privacy}.py`, `pipeline_import_export.py`, `cli_privacy.py`, `mcp/server.py`, `tests/unit/test_privacy_export_mcp_p3.py`, `tests/integration/test_privacy_p3_e2e.py`, `tests/adversarial/test_privacy_p3_adversarial.py` |
| **全量静态、类型、测试、基准与打包护栏** | `ruff` 0 错；4 矩阵 `mypy`（`win32`/`linux` × `3.11`/`3.12`，69 核心文件 + 12 P3 扩展模块）0 错；强 AST 外发与 AGPL 守卫 45/45；M2 行数与函数长度全达标；全量 `pytest` **1,348 passed, 2 skipped, 0 failed**（+164 项新增 P3 测试 **0 跳过**）；8/8 合成基准全绿；PyInstaller 补齐 11 项 P3 隐藏导入；`uv.lock` 校验一致 | **PASS** | 见 §2 与 §3 实测记录 |

---

## 2. 全量质量门禁与 8 场景合成基准实测记录

### 2.1 命令与结果汇总

| 检查项 | 执行命令 | 退出码 | 实测结果 |
| :--- | :--- | :---: | :--- |
| Lint | `uv run ruff check src tests packaging` | `0` | `All checks passed!`（0 错误） |
| Type Check (4 矩阵 + P3 扩展) | `python -m mypy --config-file pyproject.toml --platform {win32,linux} --python-version {3.11,3.12}` + 12 P3 扩展模块 | `0` | `Success: no issues found in 69 source files`（4/4 矩阵全绿）+ `Success: no issues found in 12 source files` |
| Full Pytest | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m pytest tests/unit tests/adversarial tests/integration -q` | `0` | **1,348 passed, 2 skipped, 0 failed**（共 1,350 collected；较 P2 基线 1,184 passed 净增 **+164 项 P3 测试，0 跳过 / 0 失败**；2 项 skipped 同 P0/P1/P2 基线 Windows 平台原生限制） |
| AST Egress & AGPL Guard | `python -m pytest tests/unit/test_privacy_egress_static_guard.py -q` | `0` | **45 passed**（全仓 0 非 `privacy/gateway.py` 网络库导入、0 `fitz`/`pymupdf` 导入或依赖声明） |
| M2 行数与函数红线 | `tests/unit/test_phase14_m2.py` | `0` | `web/server.py` 390L（<400）、`batch.py` 843L、`batch_merge.py` 888L、`export/report.py` 891L、`pipeline_import_export.py` 787L、`privacy/adapters/text.py` 342L（全 `≤ 900L` 且函数 `≤ 150L`） |
| Dependency Lock | `uv lock --check` | `0` | `Resolved 55 packages in 1ms`（含可选 extras `privacy` & `docs`） |
| Synthetic Benchmarks | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m video_scribe benchmark --json` | `0` | **8/8 场景全绿** |

### 2.2 8 场景合成基准详细指标

| 场景名称 | 关键帧数 | 覆盖率 | 文本召回 | 重复率 | 表格/代码/公式保真度 | 峰值 RSS (MB) | 耗时 (s) | 状态 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `page_flip_cursor` | 4 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 113.68 | 1.09 | **PASS** |
| `scroll_sticky_chrome` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 113.68 | 1.09 | **PASS** |
| `scroll_backtrack` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 113.68 | 1.12 | **PASS** |
| `segmented_resume_long` | 6 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 137.49 | 1.49 | **PASS** |
| `photo_sequence_moire` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 137.49 | 0.61 | **PASS** |
| `complex_doc_multipage` | 4 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 137.49 | 0.17 | **PASS** |
| `privacy_pii_video` | 2 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 152.79 | 1.38 | **PASS** |
| `privacy_protected_photo` | 6 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 161.48 | 2.12 | **PASS** |

---

## 3. 需求追溯增量更新（PR-001 至 PR-020 · P3 里程碑状态）

P1/P2 全部已通过需求保持全绿回归，**PR-008 于 P3 正式晋升 `PASSED`（PR-001..PR-020 核心隐私能力闭环达成）**：

| 需求 ID | P3 新增 / 强化覆盖 | 实现与验证证据 | 状态 |
| :--- | :--- | :--- | :---: |
| **PR-008** | **P3 核心晋升**：AES-256-GCM 加密可逆假名化、HKDF-SHA256 按作用域派生密钥、SQLite v5 `mapping_version` 单调防回滚、`[[VS_ESC:ESC]]` 确定性双射转义、`validate_cloud_placeholders` 抗混淆校验与 `restore_locally` 内存恢复 | `privacy/{keystore,pseudonymizer}.py`, `state/store.py`, `cli_privacy.py`, `test_privacy_pseudonymizer.py`, `test_privacy_p3_e2e.py`, `test_privacy_p3_adversarial.py` | **PASSED** |
| **PR-003 / PR-004** | 结构化最小投影优先 + 授权 Z1 局部图裁剪上限（0.85 单图/并集、批次上限、二次视觉分类）与 `cfg.semantic` 完整接线 | `privacy/{projection,validator}.py`, `recognition/prompts.py`, `test_privacy_projection.py`, `test_privacy_p3_adversarial.py` | **PASSED** |
| **PR-005 / PR-006** | MIT/BSD 原生 PDF/DOCX/PPTX/Text 安全输入适配器（零 AGPL `PyMuPDF`）、Zip Bomb/UTF-16 XXE/加密 PDF 预拦截、本地字幕与 ASR 脱敏 | `privacy/adapters/*`, `privacy/subtitle_privacy.py`, `ingest/subtitles.py`, `test_privacy_adapters.py`, `test_privacy_subtitle_batch_p3.py` | **PASSED** |
| **PR-010 / PR-012 / PR-013** | 合集跨源最严合并（`batch_privacy.py` 每子项独立授权与复用校验）、双视图导出隔离（`external_sanitized` vs `local_full` 横幅与路径防覆写）、MCP 私有任务强制从 `state.db` 渲染脱敏文档与隐藏 `provenance` | `privacy/batch_privacy.py`, `batch.py`, `batch_merge.py`, `export/privacy_export.py`, `export/*.py`, `mcp/server.py`, `test_privacy_export_mcp_p3.py` | **PASSED** |
| **PR-018** | 可选 extras `privacy` (`cryptography`) 与 `docs` (`pypdf`, `pdfplumber`, `python-pptx`) 全 MIT/BSD、AST + `pyproject.toml` 强禁 AGPL、4 矩阵 `mypy` 69+12 文件 0 错、`packaging/video_scribe_studio.spec` 补齐 11 项 P3 隐藏导入 | `pyproject.toml`, `uv.lock`, `packaging/video_scribe_studio.spec`, `test_privacy_egress_static_guard.py` | **PASSED** |

---

## 4. 3+1 多 Agent 任务台账（Milestone P3 · Orca Run `run_d047cbbfb7fc`）

> 本里程碑全程在常驻 3 角色（Neon + Hydrogen + DeepSeek）内 100% 闭环，未触发连续打回熔断，Opus 5.5 严格按「超低频顾问」原则 **0 消耗**。

| 阶段 / 轨道 | 执行角色（模型配置） | Dispatch ID | 独立审查 / 对抗验证角色 | 产出与状态 |
| :--- | :--- | :--- | :--- | :--- |
| **Stage 0 · 契约起草与公共底座** | **Neon** (`gemini-4-neon` · `high`) | 主控 | Hydrogen 三轮冷上下文契约审查签收 `APPROVE` | `23-privacy-shield-p3-contract.md` (Rev 2.1)、`pyproject.toml`、`privacy_default.yaml`、`config.py`、`privacy/{keystore,models}.py`、`state/store.py` (v5)、`test_privacy_egress_static_guard.py` — **CLOSED** |
| **Track 3A · 可逆假名化与结构化最小投影** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_dc89165cc91e` | Hydrogen 冷上下文 Code R1/R2 审查 + Track 3D 压测 | `privacy/{pseudonymizer,projection,validator}.py`、`recognition/prompts.py`、`tests/unit/test_privacy_{pseudonymizer,projection}.py` — **CLOSED** |
| **Track 3B · MIT/BSD 原生文档安全适配器** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_b81b8a32abc4` | Hydrogen 冷上下文 Code R1/R2 审查 + Track 3D 压测 | `privacy/adapters/{__init__,base,pdf,docx,pptx,text}.py`、`privacy/engine.py`、`tests/unit/test_privacy_adapters.py` — **CLOSED** |
| **Track 3C · 字幕/合集/双视图导出与 MCP 闭环** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_bcd91e3c04b5` | Hydrogen 冷上下文 Code R1/R2 审查 + Track 3D 压测 | `privacy/{subtitle_privacy,batch_privacy}.py`、`ingest/subtitles.py`、`batch{,_merge}.py`、`export/{privacy_export,__init__,markdown,docx,pdf,knowledge_base,report,report_privacy}.py`、`pipeline_import_export.py`、`cli_privacy.py`、`mcp/server.py`、`tests/unit/test_privacy_{subtitle_batch,export_mcp}_p3.py` — **CLOSED** |
| **Track 3D · 端到端集成与异构对抗测试集** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_cb6444096c4e` | Hydrogen Code R1/R2 核验 + Neon 验收 | `privacy/__init__.py`（80 公开符号）、`tests/integration/test_privacy_p3_e2e.py`、`tests/adversarial/test_privacy_p3_adversarial.py`（含发现并协助定位 3 处预审缺陷）— **CLOSED** |
| **红队修复收口与最终验证** | **Neon** (`gemini-4-neon` · `high`) | 主控 | Hydrogen Code R2 冷上下文终审签收 `APPROVE` | 全量闭环 Code R1 `F-01`..`F-09` 并新增 8 项定向回归测试（`test_r1_f01_*`..`test_r1_f08_*`）、修复 `cli_privacy.py` 静态类型与 `_merge_privacy_views` 兼容别名、补齐 PyInstaller 11 项隐藏导入、全量 1,348 tests / 4 矩阵 mypy / 8 基准全绿 — **CLOSED** |

---

## 5. 独立冷上下文红队审查完整记录（P3 全周期）

| 轮次 | Dispatch ID | 审查官 | 审查对象 | 结论 | 发现与闭环 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| C1 | `ctx_7a9cf0728ddb` | Hydrogen | P3 契约 Rev 1.0 | `APPROVE_WITH_REVISIONS` | 7 P0 + 6 P1 + 4 P2（非双射转义、`merge_privacy_configs` 降级、OOXML/PDF 解析器攻击、`batch_merge.py` 行数、`transcribe_video_audio` 顺序、MCP/导出隔离与跨轨签名锁定）→ 修订 Rev 2.0 全闭环 |
| C2 | `ctx_b2db6e339f93` | Hydrogen | P3 契约 Rev 2.0 | `APPROVE_WITH_REVISIONS` | 0 P0 + 4 P1 + 4 P2（嵌套 `seen` 追踪、UTF-16/32 DOCTYPE + 共享嵌套 ZIP 预算、后置 `collection_warnings` 清洗与侧车字幕脱敏、负后行路径正则）→ 修订 Rev 2.1 全闭环 |
| **C3** | **`ctx_2084a0a6c97e`** | **Hydrogen** | **P3 契约 Rev 2.1 冻结** | **`APPROVE`** | **`0 P0 / 0 P1`，契约正式冻结（2 项非阻塞 P2 实施备注已落位）** |
| R1 | `ctx_ffaf0e162562` | Hydrogen | P3 全量代码首审 | `REJECT` | 2 P0（`F-01` `batch.py:713` 错传父级授权给 ASR；`F-02` `projection.py` 漏传 `SemanticDetectionContext` 导致 `cfg.semantic` 失效）+ 3 P1（`F-03` `restore_locally` 漏校 `pseudonymizer.job_id` 与 symlink 掩蔽；`F-04` `validate_cloud_placeholders` `Cf`/NFKC 共现绕过与标题未知占位符遗漏；`F-05` `export_docx` Pandoc 复用路径跳过隐私横幅）+ 4 P2（`F-06` 拒绝裁剪污染 `seen_boxes`；`F-07` 嵌套 OOXML 误报重名与大小写 `docProps`；`F-08` `bool` 伪作 `mapping_version`；`F-09` `_project_markdown` 拆分）→ Neon 全量修复并补充 8 项回归测试 |
| **R2** | **`ctx_18108d4dca1c`** | **Hydrogen** | **最终冷上下文签收** | **`APPROVE` (`0 P0 / 0 P1`)** | **`F-01`..`F-09` 全部闭环、`ruff` 0 错、AST 外发/AGPL 守卫 0 违规、M2 行数与函数预算全绿；余 2 项非阻塞 P2 建议留档供 P4 顺手加固；Neon 在宿主机完成 4 矩阵 `mypy`（69+12 文件）、全量 `pytest`（1,348 passed）与 8 场景 `benchmark` 全绿验证** |

---

## 6. 剩余范围与下一阶段（Milestone P4）

- **P4 既定范围**（见 [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) §7.1）：
  1. 企业级系统只读锁定策略治理（OS 路径锁定配置发现与策略不可降级审计）；
  2. 全量 Z0/Z1 留存清理与生命周期调度（`PrivacyRetentionConfig` 落地与安全擦除命令）；
  3. Web Studio Privacy Center 双语完整体验（P3 假名化视图切换、恢复导出向导与合集跨源隐私汇总）；
  4. Docker `--network=none` 纯离线全链路验证、Windows PyInstaller 便携包终审验证，以及顺手吸收 Code R2 留档的 2 项非阻塞 P2 加固建议（`pseudonymizer.py:674-678` 转义前缀混淆跨度与 `adapters/{docx,pptx}.py` 主 XML 大小写无关读取）。
- **人工门禁状态**：维护者已正式批准关闭 **Milestone P3**（`CLOSED / ACCEPTED`）并推送至 `origin/main`（`a15a400`）；基于真实屏摄照片集的实测发现与 P3.1 修复/去水印增强任务书已归档至 [25-privacy-shield-p3-field-findings-and-remediation.md](25-privacy-shield-p3-field-findings-and-remediation.md)。
