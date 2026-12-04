# 28 · Phase 15 — Privacy Shield · Milestone P4 最终关闭报告、全量追溯矩阵与安全终审记录

> **里程碑状态**：**`READY FOR RELEASE / LOCAL COMMITTED (Awaiting Human Gate for git push origin main & Release)`**  
> **Phase 15 总体状态**：Milestone **P0 / P1 / P2 / P3 / P3.1 / P4** 全链路实现与独立冷上下文红队审查已全部闭环（**`Open P0 = 0, Open P1 = 0`**）  
> **基线提交**：`origin/main @ 4a5858d`  
> **主控架构师**：Neon（`gemini-4-neon` · `high`）  
> **独立冷上下文最终安全签收**：Hydrogen（`gemini-4-hydrogen` · `high`）  
> - 契约审查：Contract R1 `ctx_65598c22bb66`（`APPROVE_WITH_REVISIONS`, 3 P0 / 4 P1 / 2 P2）→ R2 `ctx_55881aa1b1a3`（`APPROVE_WITH_REVISIONS`, 2 剩余项）→ **R3 `ctx_cd467250eb71` `APPROVE`（0 P0 / 0 P1）**  
> - 代码审查：Code R1 `ctx_03f3b849ed05`（`REJECT`, 2 P0 / 3 P1 / 3 P2）→ **Code R2 `ctx_0462bdb6eb8e` `APPROVE`（`Open P0 = 0, Open P1 = 0`）**  
> **前置权威契约**：[27-privacy-shield-p4-contract.md](27-privacy-shield-p4-contract.md)（Frozen Rev 2.1） / [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [24-privacy-shield-p3-closure-report.md](24-privacy-shield-p3-closure-report.md) / [26-privacy-shield-p3_1-contract.md](26-privacy-shield-p3_1-contract.md)

---

## 1. P4 四大支柱交付与退出门禁核验总表

| 支柱 / 门禁 | 交付范围与关键不变量 | 核验状态 | 精确证据 |
| :--- | :--- | :---: | :--- |
| **Track 4A-1 · 系统级只读组织锁定治理（PR-014）** | `privacy/governance.py`（全仓唯一组织锁真源）：Windows 改用 `SHGetFolderPathW(CSIDL_COMMON_APPDATA)` 禁读可变 `PROGRAMDATA`；`os.path.lexists` 防悬空/无权限静默回退；父目录与目标拒绝 symlink/NTFS 重解析点（`0x0400`）与 POSIX `0o002` 全局可写；单次 FD `O_NOFOLLOW` + `fstat` 校验 `S_ISREG` 与 1 MiB 上限完成 SHA-256 钉扎（`VIDEO_SCRIBE_ORG_POLICY_SHA256`）与 YAML 解析；`PrivacyGateway`（`issue_approval`/`authorize_request`/`probe`）、`config.py`、`policy.py`、`cli.py`（含 `check-vlm` 与 `revise`）、`cli_privacy.py`、`web/privacy_views.py`、`web/job_execution.py`、`web/routes_config.py`、`mcp/server.py` 全入口统一 fail-closed 执行；修复 `GET /api/privacy/policy` `org_policy_locked` 真实反映活跃组织锁 | **PASS** | `privacy/governance.py`, `config.py`, `privacy/{policy,gateway}.py`, `cli.py`, `cli_privacy.py`, `web/{privacy_views,privacy_governance_views,job_execution,routes_config}.py`, `mcp/server.py`, `tests/unit/test_privacy_governance_p4.py`, `tests/adversarial/test_privacy_p4_adversarial.py` |
| **Track 4A-2 · SQLite v6 与 Z0/Z1 留存清理和安全删除（RT-06）** | `state/store.py` 升级 `SCHEMA_VERSION = 6`（原子重建 `privacy_audit_events` 扩展 CHECK 约束加入 `EXPIRE`/`CLEANUP`，保持 FK 与索引）；`privacy/retention.py` 消费 `PrivacyRetentionConfig`（`z0_retention_days`/`z1_retention_days`/`keep_audit_events`），`dry_run=True` 严格零建库/零迁移且兼容旧 v1/v2 缺表，跳过 `_uploads` 与符号链接目录并覆盖合集 `items/*` 且继承父合集活跃保护；64 KiB O(1) 零字节覆写 + `fsync` + `unlink`（symlink 仅删链接本身、原始输入 0 触碰）；严格按区白名单校验 `rel_path`；组织锁损坏时保留调用方留存窗口并强锁 `keep_audit_events=True`；联动撤销授权/批准、回退状态与写 `CLEANUP` 审计 | **PASS** | `state/store.py` (v6), `privacy/retention.py`, `tests/unit/test_privacy_retention_p4.py`, `tests/unit/test_phase14_m3_store_and_cache.py`, `tests/unit/test_privacy_store.py` |
| **Track 4A-3 · 授权撤销/过期闭环、无密审计导出与企业代理信任边界** | `JobStore.revoke_privacy_authorizations_and_approvals` 单事务同步更新 SQL 列与 `payload_json` 并精确撤销关联批准；`expire_stale_privacy_approvals` 使用 Python `_parse_utc` 精确比较 ISO-8601（含 `Z`/微秒/非 UTC 偏移）并写 `EXPIRE` 审计；`load_authorization_rows` 保持 SQL 撤销列优先并计算 `effective_status`/`remaining_ttl_sec`；`privacy/audit.py:export_job_audit_summary` 导出 JSON/Markdown 审计摘要并全量脱敏密钥与全平台路径（`file://`、`[A-Za-z]:[\\/]`、UNC、POSIX 根路径）且转义 Markdown 表格；`PrivacyProxyTrustConfig`（`direct_only` vs `corporate_explicit`、`trust_env: Literal[False]`、IPv6 括号化、`proxy_hosts_locked_empty` 保证 `tighten_with_org_policy` 全输入 100% 严格幂等）+ `PrivacyGateway` `httpx.Proxy(ssl_context=ctx)` 分池路由（直连池 `trust_env=False`，`LOCAL_TRUSTED_RUNTIME` 恒直连回环，`corporate_explicit` 跳过云端域名本地直连 DNS）；同步吸收 P3 Code R2 留档 2 项 P2 加固（`pseudonymizer.py` `_VALID_ESCAPE_RE` 映射、`docx.py`/`pptx.py` 大小写无关主 XML 查找） | **PASS** | `config.py`, `config/privacy_default.yaml`, `privacy/{audit,gateway,pseudonymizer}.py`, `privacy/adapters/{docx,pptx}.py`, `tests/unit/test_privacy_proxy_p4.py`, `tests/adversarial/test_privacy_p4_adversarial.py` |
| **Track 4B & 4C · CLI/Studio 双语体验、离线打包与发版收口** | CLI 全命令（`extract`/`extract-images`/`resume`/`revise`/`batch-extract`/`import-batches`/`privacy prepare`）透出 `--watermark-attenuation off\|auto\|on`，新增 `privacy cleanup` 与 `privacy audit-export`（`--output` 拒 symlink 与任务目录内路径）；Web Studio Privacy Center 100% `zh`/`en` 双语无硬编码英文，新增 `watermark_attenuation` 选择器（接入 `preparePrivacy` 与 `POST /api/jobs` 且受组织锁下界保护、默认 `off` 不误触 ADR-03）、共享 HTTP `sanitize_http_privacy_overrides` 同步守护 `prepare_job_privacy` 与 `build_job_config`、留存清理面板、无密 JSON/MD 审计导出下载与授权实时状态徽章；`packaging/video_scribe_studio.spec` 100% 覆盖全部 Privacy 模块并通过真实 **Windows PyInstaller 6.22.3 便携包打包与离线冒烟**；`Dockerfile` 升级 `".[heic,privacy,docs]"`（0 AGPL）；更新 `README*.md`、`CHANGELOG.md`、`docs/roadmap.md`、`00-current-system-map.md` 与 PR-020 诚实边界声明 | **PASS** *(Docker 宿主机环境说明见 §2.3)* | `cli.py`, `cli_privacy.py`, `web/{routes_privacy,routes_config,privacy_views,privacy_review_helpers,privacy_governance_views,job_models,job_execution}.py`, `web/templates/studio.html`, `packaging/video_scribe_studio.spec`, `Dockerfile`, `README*.md`, `CHANGELOG.md`, `docs/roadmap.md`, `tests/unit/test_privacy_{ui_cli,packaging}_p4.py`, `tests/integration/test_privacy_p4_e2e.py` |

---

## 2. 全量质量门禁、8 场景基准与打包冒烟实测记录

### 2.1 代码质量、类型检查与测试套件

| 检查项 | 执行命令 | 退出码 | 实测结果 |
| :--- | :--- | :---: | :--- |
| Lint | `uv run ruff check src tests packaging` | `0` | **`All checks passed!`**（0 错误） |
| Type Check (4 矩阵) | `python -m mypy --config-file pyproject.toml --platform {win32,linux} --python-version {3.11,3.12}` | `0` | **`Success: no issues found in 74 source files`**（4/4 矩阵全绿） |
| AST Egress & AGPL Guard | `python -m pytest tests/unit/test_privacy_egress_static_guard.py -q` | `0` | **45 passed**（全仓 0 非 `privacy/gateway.py` 网络导入 / 0 `fitz`·`pymupdf`） |
| P4 Packaging & PR-020 Guard | `python -m pytest tests/unit/test_privacy_packaging_p4.py -q` | `0` | **3 passed**（100% Privacy 模块覆盖于 `.spec`、`Dockerfile` 零 AGPL、双语 PR-020 声明完备） |
| M2 行数与函数红线 | `python -m pytest tests/unit/test_phase14_m2.py -q` | `0` | `web/server.py` 390L (<400)、`job_models.py` 897L、`job_execution.py` 893L、`job_manager.py` 899L（全 `≤ 900L`，最大函数 `145L ≤ 150L`） |
| Studio v3 双语与无头浏览器 | `VIDEO_SCRIBE_BROWSER=<Chrome> pytest tests/unit/test_phase13_studio_v3_ui.py -q` | `0` | **0 外链 URL、0 `innerHTML`、100% `zh`/`en` 键对等、无头浏览器 0 JS 错误** |
| P4 新增测试套件 | `pytest tests/unit/test_privacy_{governance,retention,proxy,ui_cli,packaging}_p4.py tests/integration/test_privacy_p4_e2e.py tests/adversarial/test_privacy_p4_adversarial.py` | `0` | **109 passed, 7 skipped, 0 failed**（116 collected；7 项 skipped 均为非管理员 Windows 符号链接创建权限受限） |
| Full Pytest 终验回归 | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 pytest tests/unit tests/adversarial tests/integration -q` | `0` | **1,563 passed, 9 skipped, 0 failed**（1,572 collected；9 项 skipped = 2 基线平台限制 + 7 Windows 符号链接权限测试） |
| Dependency Lock | `uv lock --check` | `0` | `Resolved 64 packages in 2ms` |

### 2.2 8 场景合成基准实测指标

| 场景名称 | 关键帧数 | 覆盖率 | 文本召回 | 重复率 | 表格/代码/公式保真度 | 峰值 RSS (MB) | 耗时 (s) | 状态 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `page_flip_cursor` | 4 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 114.52 | 1.10 | **PASS** |
| `scroll_sticky_chrome` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 114.52 | 1.23 | **PASS** |
| `scroll_backtrack` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 115.40 | 1.48 | **PASS** |
| `segmented_resume_long` | 6 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 139.93 | 2.07 | **PASS** |
| `photo_sequence_moire` | 5 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 139.93 | 0.74 | **PASS** |
| `complex_doc_multipage` | 4 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 139.93 | 0.22 | **PASS** |
| `privacy_pii_video` | 2 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 161.05 | 1.72 | **PASS** |
| `privacy_protected_photo` | 6 | 1.0 | 1.0 | 0.0 | 1.0 / 1.0 / 1.0 | 170.84 | 2.38 | **PASS** |

### 2.3 Windows PyInstaller 便携包与 Docker `--network=none` 冒烟核验记录

1. **Windows PyInstaller 便携包实测（PASS）**：
   - 构建命令：`uv run --python cpython-3.12 --extra heic --extra privacy --extra docs --with pyinstaller pyinstaller --noconfirm --workpath <scratch>/build --distpath <scratch>/dist packaging/video_scribe_studio.spec`（PyInstaller `6.22.3` + Python `3.12.13`，`cryptography` OpenSSL runtime hook 自动装载，退出码 `0`）。
   - 冒烟结果：`Video-Scribe-Studio.exe --version` → `video-scribe-studio 0.4.2`（Exit 0）；`Video-Scribe-Studio.exe --help`（Exit 0）；确认 `_internal/config/privacy_default.yaml` 已正确打包内嵌；验收后已清理全部临时构建产物。
2. **Dockerfile 与 `--network=none` 离线冒烟说明（静态 PASS · 宿主机 Daemon 未启动）**：
   - 静态与契约验收全部通过：`Dockerfile` 已升级 `pip install --no-cache-dir ".[heic,privacy,docs]"`（100% Apache-2.0/MIT/BSD，零 AGPL）、保留非 root `scribe` 用户并对 `/app/config` 设置 `a+rX` 可读权限，`test_phase12_docker_ci.py` 与 `test_privacy_packaging_p4.py` 全绿；
   - 实机容器运行状态：本机检测到 `docker.exe` 已安装，但 WSL2 `docker-desktop` 引擎当前处于 `Stopped` 状态（`npipe:////./pipe/dockerDesktopLinuxEngine` 未启动）。按不越权弹窗原则未强启宿主机 GUI，启动 Docker Desktop 后可直接执行 `README.md` 中的 `docker build -t video-scribe:offline .` 与 `docker run --rm --network=none video-scribe:offline ...` 完成容器实跑复验。

---

## 3. 全量需求追溯矩阵（PR-001..PR-020 & T01..T30 终审闭合）

| 需求 ID | 核心强制要求 | 对应测试 Case (T01..T30) | 最终闭环状态 | 核心落位与验证证据 |
| :--- | :--- | :--- | :---: | :--- |
| **PR-001** | 原始输入只读不覆盖；保留源溯源 | T01, T02 | **PASSED** | `privacy/sanitizer.py`, `privacy/retention.py`（仅操作 `work_dir` 内 Z0/Z1，0 修改原文件） |
| **PR-002** | 全部材料外发统一经唯一网关受控（EG-01..18） | T11, T12, T20, T21, T22 | **PASSED** | `privacy/gateway.py` + 45 项 AST 外发守卫（0 非网关 `httpx`）+ Pandoc/Chromium/FFmpeg/MCP 加固 |
| **PR-003** | 无授权/批准/有效验证默认拒绝（0 请求） | T06, T14, T30 | **PASSED** | `privacy/policy.py`, `privacy/gateway.py`, `test_privacy_{policy,gateway,adversarial}.py` |
| **PR-004** | `offline` 零外部请求、禁隐式下载/遥测 | T25 | **PASSED** | `privacy/gateway.py`（含 `probe` 与代理拦截）、`export/{docx,pdf,mermaid_render}.py`, `test_privacy_e2e.py` |
| **PR-005** | 保护性/未知标记不自动放行 | T06, T07, T29 | **PASSED** | `privacy/{policy,metadata,semantic_detector,semantic_engines,adapters/*}.py`（含 P3.1 多编码 ICC 防走私） |
| **PR-006** | 支持的普通身份标识与元数据本地脱敏 | T01, T02 | **PASSED** | `privacy/{metadata,semantic_detector,semantic_engines,visual_detector,sanitizer,watermark_cleaner}.py` |
| **PR-007** | 独立验证最终实际字节载荷，防 TOCTOU/重放 | T12, T30 | **PASSED** | `privacy/validator.py`, `privacy/gateway.py`（10 重原子 SQLite CAS + 冻结 wire bytes） |
| **PR-008** | 假名化映射本地加密受限、按任务隔离 | T16, T17, T23 | **PASSED** | `privacy/{pseudonymizer,keystore}.py`（AES-256-GCM + HKDF-SHA256 + SQLite v5 单调 `mapping_version`） |
| **PR-009** | 不补造被遮盖正文，显式标 `redaction_uncertain` | T05, T18 | **PASSED** | `schemas/document_ir.py`, `privacy/sanitizer.py`, `recognition/prompts.py`, `test_privacy_pr009.py` |
| **PR-010** | 策略/授权/目的地/内容变更使批准与全链路缓存失效 | T13, T14 | **PASSED** | `state/store.py` (v6), `batcher.py` (v2 指纹), `batch.py`, `subtitles.py`, `revision.py`, `retention.py` |
| **PR-011** | 断点续传、取消、有界并发、O(1) 内存与高保真 | T15, T18, T26 | **PASSED** | 8/8 合成基准全绿（`text_recall=1.0, duplication=0.0, fidelity=1.0`）+ 64 KiB O(1) 安全删除 |
| **PR-012** | ASR/仲裁/回修/`import_batches`/MCP/导出全受控 | T09, T11, T21, T22, T27 | **PASSED** | `subtitle_privacy.py`, `batch_privacy.py`, `export/privacy_export.py`, `mcp/server.py`, `test_privacy_p3_e2e.py` |
| **PR-013** | 报告/异常/镜像/日志/审计导出不泄漏 canary/密钥/路径 | T23 | **PASSED** | `privacy/audit.py`（秘密+全平台路径脱敏）、`test_privacy_{adversarial,p4_adversarial}.py` |
| **PR-014** | Web/CLI/MCP/Gateway 组织锁定策略单调一致且防篡改 | T21, T30 | **PASSED** | **P4 全量闭环**：`privacy/governance.py`（`SHGetFolderPathW`、单 FD `O_NOFOLLOW`、SHA-256 钉扎、运行期复验）+ 四入口统一执行 |
| **PR-015** | 不支持格式、缺失检测器、低置信度保守降级 | T07, T10 | **PASSED** | `privacy/{policy,engine,validator,ocr_adapter,adapters/*}.py` |
| **PR-016** | 完整本地输出与脱敏输出权限严格分离 | T22, T27 | **PASSED** | `schemas/document_ir.py`, `export/privacy_export.py`, `state/store.py` 禁写 `local_full`, `mcp/server.py` |
| **PR-017** | 防 Prompt Injection/路径穿越/Zip Bomb/XXE/重定向/DNS 重绑定/代理绕过 | T19, T20, T28 | **PASSED** | `privacy/gateway.py`（直连+企业代理信任边界）、`privacy/adapters/base.py`, `export/docx.py`, `ingest/probe.py` |
| **PR-018** | 核心安装、离线使用与跨平台打包不回归 | T25, T26 | **PASSED** | `pyproject.toml`, `packaging/video_scribe_studio.spec`（PyInstaller 6.22.3 实测）, `Dockerfile`, 4 矩阵 `mypy` |
| **PR-019** | 审计链关联批准与请求，最小化无原文秘密 | T14, T15, T23 | **PASSED** | `state/store.py` (v6 含 `EXPIRE`/`CLEANUP`), `privacy/audit.py` (`export_job_audit_summary` JSON/MD) |
| **PR-020** | 不宣传隐式水印消除或绝对匿名化保证 | 文档与 UI 审查 | **PASSED** | `README.md`, `README.zh-CN.md`, `studio.html` 双语提示, `cli_privacy.py`, `retention.py`, `audit.py`, `test_privacy_packaging_p4.py` |

---

## 4. 3+1 多 Agent 任务台账（Milestone P4 · Orca Run `run_1308b48851fe`）

> 本里程碑全程在常驻 3 角色（Neon + Hydrogen + DeepSeek）内 100% 闭环，未触发连续打回熔断，Opus 5.5 严格按「超低频顾问」原则 **0 消耗**。

| 阶段 / 轨道 | 执行角色（模型配置） | Dispatch ID | 独立审查 / 验证 | 产出与状态 |
| :--- | :--- | :--- | :--- | :--- |
| **Stage 0 · 契约起草与冻结** | **Neon** (`gemini-4-neon` · `high`) | 主控 | Hydrogen 冷上下文 Contract R1 (`ctx_65598c22bb66`) → R2 (`ctx_55881aa1b1a3`) → **R3 (`ctx_cd467250eb71`) `APPROVE` (0 P0 / 0 P1)** | `docs/architecture/27-privacy-shield-p4-contract.md` (Frozen Rev 2.1) — **CLOSED** |
| **Track 4A · 企业治理、留存、代理与审计** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_ab069ca1cd82` | Neon 留存语义预检修复 + Hydrogen Code R1/R2 终审 | `privacy/{governance,retention,audit,policy,gateway,pseudonymizer,__init__}.py`, `privacy/adapters/{docx,pptx}.py`, `config.py`, `config/privacy_default.yaml`, `state/store.py` (v6), `mcp/server.py`, `tests/unit/test_privacy_{governance,retention,proxy}_p4.py` — **CLOSED** |
| **Track 4B · CLI/Studio 双语与 P4 集成/对抗测试** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `ctx_a5bfd256ae35` | Neon 集成核验 + Hydrogen Code R1/R2 终审 | `cli.py`, `cli_privacy.py`, `web/{privacy_governance_views,routes_privacy,routes_config,privacy_views,privacy_review_helpers,job_models,job_execution}.py`, `web/templates/studio.html`, `tests/{unit/test_privacy_ui_cli_p4,integration/test_privacy_p4_e2e,adversarial/test_privacy_p4_adversarial}.py` — **CLOSED** |
| **Track 4C · 打包、Docker、文档与 R1 缺陷闭环** | **Neon** (`gemini-4-neon` · `high`) | 主控 | Hydrogen Code R2 (`ctx_0462bdb6eb8e`) **`APPROVE` (0 P0 / 0 P1)** | `packaging/video_scribe_studio.spec`（PyInstaller 6.22.3 冒烟）、`Dockerfile`、`README*.md`、`CHANGELOG.md`、`docs/roadmap.md`、`00-current-system-map.md`、`test_privacy_packaging_p4.py`；全量闭环 Code R1 全部 2 P0 / 3 P1 并补充 5 项定向回归测试（`test_r1_p0_1_*`..`test_r1_p1_3_*`）；全量 1,563 passed / 4 矩阵 mypy / 8 基准全绿 — **CLOSED** |

---

## 5. 独立冷上下文红队审查完整记录（P4 全周期）

| 轮次 | Dispatch ID | 审查官 | 审查对象 | 结论 | 发现与闭环 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| C1 | `ctx_65598c22bb66` | Hydrogen | P4 契约 Rev 1.0 | `APPROVE_WITH_REVISIONS` | 3 P0 + 4 P1 + 2 P2（组织代理模式单调与空清单绕过、Windows `PROGRAMDATA` 欺骗与 Web 组织锁缺口、留存 `dry_run`/合集 `items/`/FK/`rel_path`、`httpx.Proxy` SSLContext 与分池、ISO-8601 过期比较、父目录/TOCTOU 与路径脱敏、UI `org_locked_watermark_attenuation` 与 HTTP 注入面）→ 修订 Rev 2.0 |
| C2 | `ctx_55881aa1b1a3` | Hydrogen | P4 契约 Rev 2.0 | `APPROVE_WITH_REVISIONS` | 残留 1 P0-1 幂等性漏洞（不相交 `allowed_proxy_hosts` 折叠为空后二次复验反弹）+ 1 新 P1（`build_job_config` 原始 `privacy_policy` 字典未走安全白名单）+ 3 P2 → 修订 Rev 2.1 引入 `proxy_hosts_locked_empty` 与共享 `sanitize_http_privacy_overrides` |
| **C3** | **`ctx_cd467250eb71`** | **Hydrogen** | **P4 契约 Rev 2.1 冻结** | **`APPROVE`** | **`0 P0 / 0 P1`，契约正式冻结放行施工** |
| R1 | `ctx_03f3b849ed05` | Hydrogen | P4 全量代码首审 | `REJECT` | 2 P0（`cli_privacy.py` & `web/privacy_views.py` `load_org_locked_policy()` 在 `locked_failure` 返回 `None`；`cli.py check-vlm` 缺省标志绕过组织锁）+ 3 P1（`gateway.py` 企业代理直连云端域名 DNS 与直连池漏设 `trust_env=False`；`retention.py` 组织锁损坏误缩留存天数；`studio.html` `preparePrivacy()` 未透传 `privacyWatermarkSelect`）+ 3 P2 → Neon 全部闭环并新增 5 项定向回归测试 |
| **R2** | **`ctx_0462bdb6eb8e`** | **Hydrogen** | **最终冷上下文签收** | **`APPROVE` (`0 P0 / 0 P1`)** | **Code R1 全部 2 P0 / 3 P1 彻底闭环、`ruff` 0 错、45 项 AST 外发/AGPL 守卫全绿、M2 行数与函数红线全绿；Neon 在宿主机完成 4 矩阵 `mypy`（74 文件）、全量 `pytest`（1,563 passed, 9 skipped, 0 failed）、8/8 合成基准与 Windows PyInstaller 6.22.3 便携包冒烟全绿验证** |

---

## 6. 人工推送与发版门禁

- 本地提交已完成并验收全绿，遵循全局 **Pre-Push Human Confirmation Gate**：**未执行 `git push origin main`、未打发版 Tag**，等待维护者审阅本关闭报告与本地提交后明确授权再推送远端与发版。
