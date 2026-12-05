# 00 · Current System Map（Video-Scribe 当前架构全景与新会话首读导航）

> **当前基线**：`v0.6.0`（Phase 14/14.5 + Phase 15 P0–P4 完成；**Phase 15.5 — Privacy Shield Intelligence, Assurance & Clean-Room Reconstruction · H0–H7 全轨闭环，含 `H-T10` Docker `--network=none` 与 `H-T11` Windows 原生符号链接 5/5 CI 全绿实证**）  
> **受众**：新接入的开发者与全新 AI Agent 会话（开始任何任务前，先读本页 + `AGENTS.md`，再按需精读对应历史 Phase 契约）  
> **审计与重构基线**：[docs/governance/03-maintainability-audit-v0.4.0.md](../governance/03-maintainability-audit-v0.4.0.md)

---

## 1. 一句话数据流（核心 SSOT 闭环）

```text
[录屏视频 / 照片序列 / 批量课程目录]
        │
        ▼  Ingest & CV (FFmpeg 流式 O(1) 内存 / 自动 ROI / FFT 滚动 / 翻页稳定 / HEIC+去畸变)
   SQLite StateStore (work/<job_id>/state.db) + keyframes/
        │
        ▼  Recognition (OpenAI-Compatible 云端 / 本地 GPU / OCR Sidecar，原子批次缓存零重复扣费)
   BatchRecognitionResult (per-batch JSON in SQLite)
        │
        ▼  Stitching & Healing (窗口去重 / 跨页段落·表格·代码·公式缝合 / LLM 边界仲裁 / 阅读顺序)
   MergedDocument (JSON IR · 单一事实来源 SSOT)
        │
        ├──▶ Exporters: Markdown (.md) / Word (.docx) / PDF (.pdf) / Obsidian (.zip) / Notion (.zip) / JSON IR
        ├──▶ Inspection Report: 自包含离线 HTML (inspection_report.html) + 本地实时审校 (review_server.py)
        └──▶ Revision Loop: 审校批注 (review_patch.json) → 局部级联重算 (revision.py) → 刷新导出
```

---

## 2. 模块分层与核心入口边界

| 架构层 | 核心目录 / 文件 | 职责与核心约束 |
| :--- | :--- | :--- |
| **契约与 Schema（SSOT）** | `src/video_scribe/schemas/` | `document_ir.py`（`MergedDocument`/`DocumentBlock`/`ProvenanceRef`）、`video.py`、`pipeline.py`、`export.py`、`revision.py`。跨模块结构变更须 Neon 发起并经 Hydrogen 复审。 |
| **配置与预设** | `src/video_scribe/presets.py`、`src/video_scribe/config.py`、`src/video_scribe/web/settings_store.py` | 22 预设单一真源（`presets.py` 纯叶子模块）；优先级：`CLI/调用参数 > 显式环境变量 (VIDEO_SCRIBE_*) > 当前目录 .env > 用户 YAML > 自动发现的 Studio 配置 (studio_settings.json + studio.env) > config/default.yaml`，跨预设/端点严格密钥隔离。 |
| **协作取消与子进程治理** | `src/video_scribe/cancellation.py` | `CancelToken` + `JobCancelledError` + `run_cancellable_subprocess`：Windows `taskkill /F /T` / POSIX `killpg` 进程树即时回收、`asyncio` 跨线程唤醒、`BatchRecognizer` 串行/并发双路径优雅落盘窗口与 `StudioJobManager` 代际隔离。 |
| **持久化与断点库** | `src/video_scribe/state/store.py` | SQLite WAL 事务 + `PRAGMA user_version`（**v7**，含 9 张 Privacy Shield 表：`privacy_jobs` / `privacy_findings` / `privacy_artifact_refs` / `privacy_authorizations` / `privacy_validations` / `privacy_approvals` / `privacy_audit_events` + v7 `privacy_disclosure_state` / `privacy_dispatch_reservations` 原子两阶段累积披露预算状态机）前向迁移框架 + 线程隔离可重入 `session()` 连接复用 + `post_commit` 延迟 JSON 镜像落盘 + 禁落盘 `local_full` 视图守卫。 |
| **本地隐私预处理与安全网关** | `src/video_scribe/privacy/`、`src/video_scribe/schemas/privacy.py`、`config/privacy_default.yaml` | 全仓唯一 `httpx` 客户端工厂（`privacy/gateway.py`，含同步/异步 DNS 钉扎 `httpcore` 后端、严格 `FR-01` `ValidationEvidence` 校验、正交 `ProcessingProfile` A/B/C/D 强制网关阻断与 SQLite v7 累积预算 CAS）+ 强 AST 外发与 AGPL 禁用守卫（`F-08` 扩展，0 非网关例外 / 0 `fitz`）、**H2 分层本地检测（QR/条码 `qr_detector.py`、UI Chrome `ui_chrome_detector.py`、独立 Z1 像素/OCR 复检 `z1_recheck.py`、空白混淆检测）**、**H3 离线本地 ASR（`asr_local.py` SHA-256 权重钉扎 + `HF_HUB_OFFLINE=1`）、跨页风险融合（`cross_page_risk.py`）与复杂文档适配器加固**、**H6 离线 C2PA/JUMBF 嗅探验证（`provenance.py`）、隐写风险证据（`stego_risk.py`）与两阶段画质恢复/保真回滚门禁（`restoration_gate.py`）**、**H7-B/C 无媒体结构化投影（`projection.py` 覆盖全部 6 类 `TaskKind` + `build_h7_asr_projection`）与 fail-closed 云端建议合并（`task_merge.py`）**、**H5 密钥轮换与原子映射重加密（`keystore.py` / `pseudonymizer.py`）、`IdentityTrustTier` / `VendorGovernanceMetadata`、`F-11` 祖先路径加固（`governance.py`）、崩溃残留清理（`retention.py`）与 v7 披露审计汇总（`audit.py`）**、以及离线 `benchmark_h4`（`FR-03` 7 维隔离 + A/B/C/D 对比）。 |
| **流式采集与图像增强** | `src/video_scribe/ingest/` | `probe.py`、`stream.py`（FFmpeg 管道）、`roi.py`、`motion.py`、`extractor.py`、`images.py`（照片/HEIC 序列，默认 WebP q=92 + 批量 SQLite 提交）、`dewarp.py`、`enhance.py`、`subtitles.py`。 |
| **识别后端** | `src/video_scribe/recognition/` | `base.py`、`batcher.py`（异步并发 + 防双计预算守卫 + 8 维确定性 `cache_fingerprint` 校验，兼容旧无指纹缓存）、`openai_vlm.py`、`sidecar.py`（RapidOCR / PaddleOCR / Surya / MinerU）、`prompts.py`。 |
| **拼接与跨页愈合** | `src/video_scribe/stitching/` | `dedup.py`、`merger.py`、`arbiter.py`、`heading.py`、`table_heal.py`、`latex_heal.py`、`reading_order.py`、`cross_doc.py`。 |
| **主控编排与批量** | `src/video_scribe/pipeline.py`、`src/video_scribe/pipeline_{common,import_export,revision,scan_extract}.py`、`src/video_scribe/batch.py`、`src/video_scribe/batch_merge.py`、`src/video_scribe/revision.py` | `VideoScribePipeline` 薄外观层（`≤ 900L`）+ 阶段协调子模块、`batch.py`（`≤ 900L`，纳入 8 维 VLM 缓存指纹）+ `batch_merge.py` 跨文档合并/发现拆分、局部级联重算。 |
| **多格式导出与审校** | `src/video_scribe/export/`（含 `registry.py`、`privacy_export.py`、`review_server.py`） | `__init__.py`（注册表编排 + 受众守卫 + 单格式错误隔离 + 取消不吞错）、`privacy_export.py`（`sanitized` vs `local_full` 双视图隔离、全格式隐私横幅与本地恢复导出）、`markdown.py`、`docx.py`、`pdf.py`（离线 Chromium 打印）、`knowledge_base.py`（Obsidian/Notion ZIP）、`mermaid_render.py`（分块离线 Chromium 渲染）、`report.py`（`>200` 帧自动降级侧车）、`review_server.py`（复用 `web/http_security.py`）、`templates/inspection_report.html`（200 项渐进分段渲染）。 |
| **多入口适配壳** | `src/video_scribe/cli.py`、`src/video_scribe/cli_helpers.py`、`src/video_scribe/cli_privacy.py`、`src/video_scribe/web/`、`src/video_scribe/mcp/` | **CLI**（Typer + `cli_helpers.py` + `cli_privacy.py`，全入口支持 `--processing-profile` A/B/C/D、`export`/`report` 隐私标志、`privacy key-status`/`rotate-key`/`cleanup`/`audit-export`）、**Web Studio v3**（`http_security.py` + `job_{models,store_views,execution,manager}.py` + `routes_{config,storage_mcp,jobs,privacy}.py` + `privacy_{views,review_helpers,governance_views}.py` + 薄组装层 `server.py < 400L` + `templates/studio.html` 双语 Privacy Center 含 A/B/C/D 选择器、风险预扫描横幅、供应商治理与 `PR-020` 边界声明）、**MCP Server**（零依赖 stdio JSON-RPC 2.0 + `installer.py` + 无条件组织锁、`ProcessingProfile`、`LOCAL_ONLY` 阻断、真实 canary 扫描与供应商治理透出）。 |
| **质量门禁与打包基准** | `.github/workflows/ci.yml`、`packaging/`、`scripts/`、`src/video_scribe/benchmark/` | `ruff check src tests packaging` + 核心包 `mypy`（`win32`/`linux` × `3.11`/`3.12` 零错误）+ PyInstaller 6 Windows 便携包 spec 与入口、Docker 镜像、合成录屏回归基准。 |

---

## 3. 配置与密钥安全红线（速查）

1. **密钥存储隔离**：Web Studio 将非敏感设置写入 `studio_settings.json`，将 `VIDEO_SCRIBE_VLM_API_KEY` 单独原子写入同目录 `studio.env`（POSIX `0600`），**绝不**将明文密钥写入 `studio_settings.json`、`~/.video-scribe/studio_pointer.json`、MCP 客户端配置（Claude Desktop / Cursor / Windsurf / OpenCode）、日志或异常文本。
2. **Studio 自动发现链**（供 CLI / MCP 复用）：`显式 studio_config_dir (如 MCP work_root 父目录)` → `VIDEO_SCRIBE_CONFIG_DIR` → `cwd` → `~/.video-scribe/studio_pointer.json` → `~/VideoScribe`。
3. **测试隔离**：测试套件默认通过环境变量 `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1` 隔离宿主机的个人 Studio 配置，避免本地开发机污染单测结果。

---

## 4. 历史 Phase 架构契约导航索引

> 历史契约文档按 Phase 演进归档，若与当前代码存在细节演进，以**本页 + 源码 Schema + 较新 Phase 契约**为准。

| 编号 | 契约文档 | 核心涵盖范围 | 状态 |
| :--- | :--- | :--- | :--- |
| 01 | [01-pipeline-and-algorithms.md](01-pipeline-and-algorithms.md) | 流式 O(1) 扫描、ROI、FFT 滚动、翻页与去重基础 | 核心基线 |
| 02 | [02-ir-schema-contract.md](02-ir-schema-contract.md) | JSON IR（`MergedDocument` / `DocumentBlock` / `ProvenanceRef`）契约 | 核心 SSOT |
| 03 | [03-revision-loop-contract.md](03-revision-loop-contract.md) | 离线审校报告与 `revise` 局部级联重算 | 已实现 |
| 04 | [04-mermaid-export-contract.md](04-mermaid-export-contract.md) | 离线 Chromium Mermaid 渲染与降级裁剪图 | 已实现 |
| 05 | [05-photo-enhancement-contract.md](05-photo-enhancement-contract.md) | 纸质拍照文档增强（光照/对比度/二值化） | 已实现 |
| 06 | [06-local-vlm-contract.md](06-local-vlm-contract.md) | Ollama / LM Studio / vLLM / llama.cpp 本地推理预设与锚点 | 已实现 |
| 07 | [07-image-sequence-contract.md](07-image-sequence-contract.md) | 图片/HEIC 序列采集、排序与连拍去重 | 已实现（Phase 14 增强 WebP + 批量落盘） |
| 08 | [08-live-review-sync-contract.md](08-live-review-sync-contract.md) | 本地实时审校服务器（Loopback 安全与原位回写） | 已实现 |
| 09 | [09-photo-quality-contract.md](09-photo-quality-contract.md) | 透视去畸变（Dewarp）与连拍清晰度优选 | 已实现 |
| 10 | [10-complex-document-contract.md](10-complex-document-contract.md) | 跨页表格合并、LaTeX 校验、标题规范化与阅读顺序 | 已实现 |
| 11 | [11-batch-collection-contract.md](11-batch-collection-contract.md) | 混合目录批处理与跨文档拼接 | 已实现 |
| 12 | [12-phase11-evolution-contract.md](12-phase11-evolution-contract.md) | OCR Sidecar（RapidOCR/PaddleOCR/Surya/MinerU）与字幕融合 | 已实现 |
| 13 | [13-phase12-mcp-docker-studio-contract.md](13-phase12-mcp-docker-studio-contract.md) | MCP Server、Docker 容器与 Web Studio v2/v2.5 便携启动器 | 已实现（`v0.3.x`） |
| 14 | [14-phase13-studio-v3-export-mcp-contract.md](14-phase13-studio-v3-export-mcp-contract.md) | Web Studio v3、PDF/Obsidian/Notion 导出、MCP 一键接入与 C 盘保护 | 已实现（`v0.4.0`） |
| 15 | [15-phase14-m1-contracts-and-cancellation.md](15-phase14-m1-contracts-and-cancellation.md) | Phase 14 · M1：22 预设 SSOT、声明式导出注册表、全链路协作式取消与进程树回收 | 已实现（Phase 14 M1） |
| 16 | [16-phase14-m2-modularization-and-typing.md](16-phase14-m2-modularization-and-typing.md) | Phase 14 · M2：模块化拆分 `web/server.py` 与 `pipeline.py`、共享 `web/http_security.py` 与核心包 `mypy` CI | 已实现（Phase 14 M2） |
| 17 | [17-phase14-m3-sqlite-migration-and-dual-lane.md](17-phase14-m3-sqlite-migration-and-dual-lane.md) | Phase 14 · M3：SQLite `PRAGMA user_version` 迁移与 `session()` 复用、VLM 缓存指纹、Web Studio 轻/重双车道队列与同 `job_id` 互斥 | 已实现（Phase 14 M3） |
| 18 | [18-phase14-5-ci-hardening-and-cleanup.md](18-phase14-5-ci-hardening-and-cleanup.md) | Phase 14.5：Windows CI 双并发根因根治（路径级 WAL 锁 + 8.3 短路径两遍校验）、`batch.py` 指纹与拆分、离线报告 P2-3 大文档保护、Web Studio 双车道/取消/容器感知与 `v0.4.1` 收口 | 已实现（`v0.4.1`） |
| 19 | [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [video-scribe-privacy-shield-spec.md](../requirements/privacy-shield/video-scribe-privacy-shield-spec.md) | **Phase 15 — Privacy Shield（P0 审计与冻结架构总纲）**：18 处外发/泄露边界穷举、ADR-01..12、Pydantic v2 隐私契约、SQLite v3 DDL、缓存 v2 失效、强 AST 外发守卫与 P0–P4 施工白名单 | **P0 已冻结签收** |
| 20 | [20-privacy-shield-p1-closure-report.md](20-privacy-shield-p1-closure-report.md) | **Phase 15 — Privacy Shield · Milestone P1 最终关闭报告**：P1 全部 9 项门禁核验、EG-01..18 非 httpx/子进程/动态证据矩阵、2 项 skipped 审计、ADR-03 防降级边界、PR-001..20 需求追溯矩阵、3+1 任务台账与 Hydrogen 最终冷上下文 `APPROVE` 记录 | **P1 已正式关闭（`CLOSED / ACCEPTED`）** |
| 21 | [21-privacy-shield-p2-contract.md](21-privacy-shield-p2-contract.md) | **Phase 15 — Privacy Shield · Milestone P2 架构契约（Frozen Rev 2.1）**：多引擎 7 语种/OCR 深度语义检测与组织定制规则、高级图像视觉匿名化与 PR-009 全链路、SQLite v4 与防 Stale-Z1 TOCTOU、交互式 Privacy Center 预览画框与零 `httpx` 隐私基准契约 | **P2 契约已冻结签收** |
| 22 | [22-privacy-shield-p2-closure-report.md](22-privacy-shield-p2-closure-report.md) | **Phase 15 — Privacy Shield · Milestone P2 最终关闭报告**：P2 四大支柱与 PR-009 验收、1,184 tests / 4 矩阵 `mypy`（58 文件）/ 8 场景基准实测、3+1 任务台账与 Hydrogen R1–R3 冷上下文终审（0 P0 / 0 P1）记录 | **P2 已正式关闭（`CLOSED / ACCEPTED`）** |
| 23 | [23-privacy-shield-p3-contract.md](23-privacy-shield-p3-contract.md) | **Phase 15 — Privacy Shield · Milestone P3 架构契约（Frozen Rev 2.1）**：AES-256-GCM 加密可逆假名化与 `LocalKeyProvider`、结构化最小投影与授权 Z1 局部图、本地字幕/ASR 脱敏与合集跨源最严合并、MIT/BSD 原生 PDF/DOCX/PPTX/Text 安全输入适配器、双视图导出与 MCP 安全资源闭环 | **P3 契约已冻结签收** |
| 24 | [24-privacy-shield-p3-closure-report.md](24-privacy-shield-p3-closure-report.md) | **Phase 15 — Privacy Shield · Milestone P3 最终关闭报告**：P3 五大支柱与 PR-008 验收、1,348 tests / 4 矩阵 `mypy`（69+12 文件）/ 45 项静态守卫 / 8 场景基准实测、3+1 任务台账与 Hydrogen Contract R1–R3 + Code R1–R2 冷上下文终审（0 P0 / 0 P1）记录 | **P3 已正式关闭（`CLOSED / ACCEPTED`）** |
| 25 | [25-privacy-shield-p3-field-findings-and-remediation.md](25-privacy-shield-p3-field-findings-and-remediation.md) | **Privacy Shield P3.1 真实屏摄实测与修复任务书**：记录 12MP 真实手机屏摄照片集离线测试暴露的 3 项实战问题（FF-01 标准 ICC 误报 `BLOCK`、FF-02 中文标题/正文误涂、FF-03 斜向浅灰平铺水印无损洗白与可选本地 OCR）及施工方案 | **已闭环（P3.1）** |
| 26 | [26-privacy-shield-p3_1-contract.md](26-privacy-shield-p3_1-contract.md) | **Privacy Shield P3.1 Field Hardening & Watermark Attenuation 契约（Frozen Rev 1.1）**：多编码 ICC 二进制解析与标准色彩 `cprt` 全串锚定白名单、`visual_detector` 稀疏页安全自适应墨迹排除/水平文本行同侪剔除/平滑背景漂移过滤、纯本地 Lab 浅灰斜向平铺水印无损洗白（`watermark_cleaner.py`，`PrivacyConfig` SSOT 绑定）与可选离线 `rapidocr-onnxruntime` 适配器（`ocr_adapter.py`） | **P3.1 已正式关闭（`CLOSED / ACCEPTED`）** |
| 27 | [27-privacy-shield-p4-contract.md](27-privacy-shield-p4-contract.md) | **Phase 15 — Privacy Shield · Milestone P4 架构契约（Frozen Rev 2.1）**：系统级只读组织锁定策略防篡改/防降级闭环、SQLite v6 与 Z0/Z1 留存清理和安全删除、授权撤销/过期闭环与无密无路径审计导出、显式企业代理信任边界、CLI/Studio 双语体验与 `--watermark-attenuation` 透出、离线打包与 PR-001..20 / T01..30 收口 | **P4 契约已冻结签收** |
| 28 | [28-privacy-shield-p4-closure-report.md](28-privacy-shield-p4-closure-report.md) | **Phase 15 — Privacy Shield · Milestone P4 最终关闭报告**：P4 全量门禁、4 矩阵 `mypy`（74 文件）、全量 `pytest`（1,563 passed）、45 项 AST 守卫、8 场景基准、Windows PyInstaller 6.22.3 便携包冒烟、PR-001..20 & T01..30 终审追溯矩阵、3+1 任务台账与 Hydrogen 冷上下文 `APPROVE` 签收记录 | **已发布（`v0.5.0`）** |
| 29 | [29-phase15_5-h0-audit-contract-and-adrs.md](29-phase15_5-h0-audit-contract-and-adrs.md) | **Phase 15.5 H0 审计、主契约与 `H-ADR-01..16`（Frozen Rev 1.4）**：`F-01..F-13` 安全审计与 H0 闭环、`FR-01..FR-07` 强制约束、114 行需求测试基线与 3+1 单一写责任人矩阵 | **已冻结签收** |
| 30 | [30-phase15_5-h1-oss-poc-and-h4a-freeze.md](30-phase15_5-h1-oss-poc-and-h4a-freeze.md) | **Phase 15.5 H1 收敛、离线开源 PoC 与 H4-A 基准冻结**：共享检测器协议、`F-08` AST 守卫、Windows NTFS Junction 11/11 实测、12 候选 6 轴评分与 3 个可选 extra、纯离线 `benchmark_h4` 基准框架 | **H1/H4-A 已签收** |
| 31 | [31-phase15_5-wave2-h4b-h5-closure-report.md](31-phase15_5-wave2-h4b-h5-closure-report.md) | **Phase 15.5 Wave 1 + Wave 2 + GA Hardening（H0–H7 + `H-T10`/`H-T11`）最终关闭与 `v0.6.0` GA 发布总闸报告**：FR-03 严格不相交双评估人评测、A/B/C/D 四模式对比、H5 密钥轮换与企业治理、5/5 GitHub Actions CI（含 `H-T10` `--network=none --read-only` Docker 与 `H-T11` Windows 原生符号链接零跳过实证）与 114 行总追踪矩阵（`PR-001..20`、`T01..30`、`PH15-001..18`、`H-T01..46`） | **已闭环（`v0.6.0` GA 就绪）** |

---

## 5. Phase 14 / 14.5 可维护性优化路线（已全部落地）

- **Stage 1 · Quick Wins**（已完成）：`studio.env` 跨入口统一发现 + CI/PyInstaller/内联 JS 三重静态护栏 + 照片 WebP q=92 / 批量 SQLite / Mermaid 分块 / 动态 PDF 超时 + 本系统总图。
- **Stage 2 · M1**（已完成）：统一 `presets.py` SSOT + `ExporterSpec` 注册表 + 协作式 `CancelToken`（进程树即时终止 + 在途单次 VLM 请求优雅落盘缓存 + `StudioJobManager` 代际隔离）。
- **Stage 2 · M2**（已完成）：提取共用 `web/http_security.py` + `web/__init__.py` 惰性导出断环 + 模块化拆分 `web/server.py`（`< 400L`）与 `pipeline.py`（`841L`）+ 核心包 `mypy`（`win32`/`linux` × `3.11`/`3.12`）进 CI。
- **Stage 2 · M3**（已完成）：SQLite `PRAGMA user_version` v2 迁移框架与线程隔离 `session()` 连接复用 + 8 维确定性 VLM 缓存指纹（兼容旧无指纹缓存、防陈旧 `merged_document` 复用、预算不双计）+ Web Studio 轻/重双车道非 HOL 队列与同 `job_id` 互斥。
- **Phase 14.5 · `v0.4.1`**（已完成）：Windows CI 并发 WAL 锁与 8.3 短路径 TOCTOU 根治 + `batch.py` 接入 VLM 缓存指纹并拆出 `batch_merge.py` + `cli_helpers.py` 抽离 + 离线报告 `>200` 帧降级保护与大文档 200 项渐进渲染 + Web Studio 双车道/取消反馈/容器目录隐藏。
