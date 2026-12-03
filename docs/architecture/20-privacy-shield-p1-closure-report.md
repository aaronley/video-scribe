# 20 · Phase 15 — Privacy Shield · Milestone P1 最终关闭报告、追溯矩阵与安全审查记录

> **里程碑状态**：**`CLOSED / ACCEPTED`**（满足维护者 P1 Human Gate 全部 9 项关闭条件；0 未关闭 P0 / 0 未关闭 P1）
> **主控架构师**：Neon（`gemini-4-neon`）
> **独立冷上下文最终安全签收**：Hydrogen（`ctx_4e8858d2db29`, **`APPROVE`**, `open_p0_count = 0`, `open_p1_count = 0`）
> **基线工程提交**：`d9a9f11ae9a88fcb0e0363f6af9deeb423f168d1`（P1 MVP 交付）→ 经维护者条件门禁冷上下文复审补齐 Condition 6/8 加固与本关闭文档后形成最终 P1 关闭提交
> **权威前置契约**：[19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md) / [video-scribe-privacy-shield-spec.md](video-scribe-privacy-shield-spec.md)
> **后续阶段**：**Milestone P2** 已获维护者启动授权（将于新对话按 P2 前置调研、契约冻结与独立审查流程启动）

---

## 1. 维护者 9 项关闭条件逐项核验结论

| 条件 | 要求摘要 | 核验状态 | 精确证据 |
| :--- | :--- | :---: | :--- |
| **C1** | 确认基线提交 `d9a9f11`、证据与最终代码一致、工作区洁净 | **PASS** | 原始工程交付提交 `d9a9f11ae9a88fcb0e0363f6af9deeb423f168d1`；按 C2 独立冷上下文复审发现的 1 P0 + 1 P1 (+2 细项 P1) 完成修复、回归与冷上下文终审 `APPROVE` 后统一形成最终关闭提交，工作区无未提交生产代码。 |
| **C2** | 独立冷上下文最终签收，未关闭 P0/P1 必须为 0 | **PASS** | 全新冷上下文 Hydrogen 终审（`ctx_592324f2bb05` → `ctx_114b5c5c0bbd` → **`ctx_4e8858d2db29` `APPROVE`**），最终确认 **`open_p0_count = 0`、`open_p1_count = 0`**。 |
| **C3** | 明确报告 2 项 `skipped` 测试名称、原因、安全影响与归属 | **PASS** | 见 §2；两项均为既有 Windows 宿主机 OS 限制（非 Privacy Shield 测试），Linux CI 矩阵全量执行，且 Windows 上紧邻的仿真/单测已通过；227 项新增隐私测试 **0 跳过**。 |
| **C4** | 确认 EG-01..EG-18 全量受控（不止 `httpx` AST，涵盖其他网络库/子进程/SDK/间接路径） | **PASS** | 见 §3；除唯一 `httpx` 工厂与 0 例外强 AST 守卫外，逐一核验 `urllib`/`http.client`/`httpcore`/`requests`/`aiohttp`/`socket`/`asyncio`/`importlib`/`getattr`、FFmpeg/FFprobe、Pandoc、Chromium、MCP、Web Studio、Export 与 `import_batches` 全部具备静态与动态测试证据。 |
| **C5** | 确认 strict/offline/无授权/验证失败/撤销/策略失效下实际外发数均为 0 | **PASS** | 见 §4；全部拒绝分支经 `httpx.MockTransport` Spy 断言实际出线请求数 `== 0`。 |
| **C6** | 明确 ADR-03 向后兼容安全边界，杜绝隐私任务静默降级为普通任务 | **PASS** | 见 §5；`config/default.yaml` 保留 `privacy.enabled: false` 不代表获得 Privacy Shield 保护；同时通过 `resolve_effective_job_privacy_config` 在扫描、恢复、`confirm-extract`、修订、导入、Web Studio 与 MCP 全链路水合持久化 `privacy_jobs` 快照与 `OrgLockedPolicy`，杜绝任何隐私任务静默降级。 |
| **C7** | 完善 P1 Requirements Traceability Matrix（PR-001..PR-020） | **PASS** | 见 §6；完整映射至实现路径、测试节点、动态证据与状态。 |
| **C8** | 确认手动框选→预览→批准→实际载荷复检→mock 云端识别→本地重建完整操作闭环 | **PASS** | 见 §7；由 `test_condition8_manual_box_prepare_approve_recognize_stitch_closed_loop` 与 `test_reprepare_replaces_stale_z1_and_supports_frame_scoped_manual_boxes` 实测闭环验证（含 Z1 复用不覆写与 0 Z0 红块像素泄漏）。 |
| **C9** | 更新 Roadmap、系统架构图、开发任务台账、安全审查记录与本关闭报告 | **PASS** | 已更新 [roadmap.md](../roadmap.md)、[00-current-system-map.md](00-current-system-map.md) 与本文件（含 §8 任务台账与 §9 安全审查记录）。 |

---

## 2. 2 项 `skipped` 测试专项审计（Condition 3）

全量 `pytest tests/unit tests/adversarial tests/integration` 共运行 **1,107** 个用例：**1,105 passed, 2 skipped, 0 failed**。其中新增的 **227** 项 Privacy Shield 用例 **0 项跳过**；唯一 2 项跳过均为 P0 基线前即存在的 Windows 平台原生限制用例：

| 用例节点 ID | 跳过原因 | 安全影响分析 | Windows 替代动态证据 | 后续归属 |
| :--- | :--- | :--- | :--- | :--- |
| `tests/unit/test_phase14_5_ci_and_batch.py::test_resolve_job_dirs_rejects_symlinked_child` (`L219-234`) | `symlink creation is not permitted on this host`（Windows 非提权账户无 `SeCreateSymbolicLinkPrivilege`） | **无安全缺口**：同模块 `Path.resolve()` 逃逸逻辑完全执行并被仿真测试覆盖，且真实符号链接用例在 Linux CI 矩阵实跑。 | `test_phase14_5_ci_and_batch.py::test_resolve_job_dirs_rejects_escape_via_resolve`（`PASSED`）及 `test_phase14_m2.py::test_http_security_static_symlink_escape_guards_via_resolve`（`PASSED`）。 | Phase 14.5 / GitHub Actions `ubuntu-latest` (3.11 & 3.12) |
| `tests/adversarial/test_phase3_adversarial.py::test_question_mark_filenames_are_percent_encoded_in_payload` (`L639-660`) | `Windows forbids '?' in file names on disk`（`@pytest.mark.skipif(os.name == "nt")`，NTFS 内核禁含 `?`） | **无安全缺口**：Windows 磁盘不可能创建含 `?` 文件名；URL 编码逻辑在 Windows 已有独立单测验证。 | `test_phase3_adversarial.py::test_quote_segment_encodes_url_delimiters`（`PASSED`，断言 `_quote_segment("a?b.png") == "a%3Fb.png"`）。 | Phase 3 / GitHub Actions `ubuntu-latest` (3.11 & 3.12) |

---

## 3. EG-01 至 EG-18 全出口控制与非 `httpx` 路径核验证据（Condition 4）

> **全仓静态扫描结论**：`tests/unit/test_privacy_egress_static_guard.py`（39/39 通过，`_PENDING_TRACK_1C_HTTPX_MIGRATION == frozenset()`）覆盖全仓 `src/video_scribe/**/*.py`，确认除 `src/video_scribe/privacy/gateway.py` 外 **0 处** `httpx` 导入/构造/模块调用、**0 处** `http.client`/`httpcore`/`urllib.request`/`urllib3`/`requests`/`aiohttp`/`socket.create_connection`/`socket.socket.connect`/`asyncio.open_connection`、**0 处** `getattr`/别名/动态 `importlib.import_module`/`__import__` 绕过；此外对全部子进程、协议与间接外发面逐项核验如下：

| ID | 出口/信任边界 | 防护机制（含非 httpx/子进程/协议层） | 动态测试证据 |
| :--- | :--- | :--- | :--- |
| **EG-01** | `recognition/openai_vlm.py` (`OpenAIVLMRecognizer`) | 唯一经 `PrivacyGateway.dispatch_async` + Z1 冻结字节（禁再 enhance/resize）+ 禁无守卫 `tenacity` + `UNKNOWN_REQUEST_OUTCOME` | `test_privacy_e2e.py::test_end_to_end_synthetic_pii_pipeline_mock_vlm_and_z1_crop`、`test_timeout_records_unknown_outcome_without_tenacity_retry` |
| **EG-02** | `recognition/openai_vlm.py` (`SyncOpenAIBoundaryArbiter`) | 经 `PrivacyGateway.dispatch_sync` + `PrivacyError` 绝不被宽泛 `except Exception` 吞并或写入 `StitchDecision.detail` | `test_privacy_adversarial.py::test_arbiter_privacy_errors_are_not_swallowed` |
| **EG-03** | `recognition/openai_vlm.py` (`check_vlm_endpoint`) | 经 `PrivacyGateway.probe()`；`offline`/未批目的地 0 请求阻断；凭证-端点绑定 | `test_privacy_e2e.py::test_offline_mode_zero_requests_across_all_egress_paths` |
| **EG-04** | `recognition/sidecar.py` (`SidecarRecognizer`) | 全部目的地（含 `LOCAL_TRUSTED_RUNTIME`）统一经 `PrivacyGateway.dispatch_async` 与 DNS 回环校验；禁 passthrough 绕过 | `test_privacy_adversarial.py::test_sidecar_local_trusted_runtime_cannot_bypass_privacy_gateway` |
| **EG-05** | `recognition/sidecar.py` (`check_sidecar_endpoint`) | 经 `PrivacyGateway.probe()`；`offline` 阻断非受信本地运行时 | `test_privacy_e2e.py::test_offline_mode_zero_requests_across_all_egress_paths` |
| **EG-06** | `ingest/subtitles.py` (`transcribe_video_audio`) | `allow_raw_audio_upload` 取 `privacy_config AND gateway.config`（默认 `False` 0 请求）；放行时固定 boundary + 不透明 `audio.mp3` + `asr_transcript.json` 指纹失效 | `test_privacy_e2e.py::test_subtitle_privacy_blocks_raw_audio_by_default`、`test_subtitle_privacy_multipart_opaque_and_cache_invalidation` |
| **EG-07** | `revision.py` (`OpenAIBlockReviser`) & `pipeline_revision.py` | 最小白名单 DTO（剔除 `provenance`/`figure_asset_path`/Z0 路径）+ Z1 冻结帧复用 + `revision_cache.json` 策略指纹失效 | `test_privacy_adversarial.py::test_reviser_whitelist_dto_and_cache_fingerprint_invalidation` |
| **EG-08** | `web/settings_store.py` (`diagnose_vlm_connection`) & `routes_config.py` | 移除 `import httpx`，`offline` 先于 API Key 校验短路（0 请求），启用隐私时强制经 `PrivacyGateway.probe()` | `test_privacy_e2e.py::test_cli_check_vlm_offline_without_key_reports_offline`、`test_offline_mode_zero_requests_across_all_egress_paths` |
| **EG-09** | `mcp/server.py` (4 Resources) | `MCPPrivacyFilter.filter_resource` 强制校验 `privacy_jobs.state`、未撤销未过期 `MCP_RESOURCE_READ` 授权、`policy_fingerprint` 与 `sanitized + shareable_external=True` | `test_privacy_adversarial.py::test_mcp_resources_guard_private_job`、`test_mcp_offline_blocks_private_resources`、`test_mcp_non_shareable_view_refuses_document` |
| **EG-10** | `web/routes_privacy.py`, `privacy_views.py`, `job_store_views.py`, `job_models.py`, `export/review_server.py` | Host/Token/Origin 守卫、Z0/Z1 预览隔离防路径穿越、隐私任务 `source_name`/`source_display`/`markdown_preview` 脱敏、服务端签发批准防越权、`_FORBIDDEN_JOB_FILES` 合并 Z0 文件、`review_server` 暴露并校验 `privacy_view` | `test_privacy_e2e.py::test_web_studio_privacy_center_api_roundtrip`、`test_review_server_exposes_and_validates_privacy_view`、`test_privacy_adversarial.py::test_web_preview_path_traversal_rejected` |
| **EG-11** | `export/pdf.py` & `export/mermaid_render.py` (Chromium 子进程) | HTML 注入严格 `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; ...">` + 命令行强制 `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` | `test_privacy_adversarial.py::test_pdf_and_mermaid_inject_strict_csp_and_host_resolver_rules` |
| **EG-12** | `export/markdown.py`, `state/store.py`, `privacy/audit.py` | `sanitized` 视图脱敏 `source_video` 为不透明 `source_id`、`local_full` 标注 `shareable_external: false`、`JobStore.save_merged_document` 硬禁落盘 `local_full`/`restored=True`、审计与异常零 canary/密钥 | `test_privacy_e2e.py::test_export_view_separation_and_store_forbids_local_full` |
| **EG-13** | 本地 `webbrowser.open` / 文件管理器 | 仅本机 UI/目录打开（无材料外发，容器/无头自动禁用） | 既有单测 + P0 审计放行 |
| **EG-14** | `export/docx.py` (Pandoc 子进程) | 写入输入前剥离 Markdown/引用链接/尖括号/前导空白/多行及无引号 HTML/`//` 协议相对/UNC 远程资源；探测并强制 `--sandbox`（不支持时降级离线 `python-docx`） | `test_privacy_adversarial.py::test_pandoc_strips_remote_images_and_enables_sandbox`、`test_docx_strip_external_resources_covers_reference_angle_unc_and_multiline_html` |
| **EG-15** | `pipeline_import_export.py` (`import_batches`) | 强制水合持久化隐私配置 + 标记 `origin_kind="untrusted_external_import", shareable_external=False` + 仅 Z1 裁剪 + 阻断未复核自动 `revise --vlm` + 合法 `INSPECT` 凭证审计 | `test_privacy_adversarial.py::test_import_batches_marks_untrusted_and_blocks_vlm_revision`、`test_import_credential_flagging_records_audit_event`、`test_apply_import_privacy_hydrates_persisted_job_and_persists_snapshot` |
| **EG-16** | Z0 资产隔离与全链路缓存失效 | `batcher.py` (`v2` 指纹 + `allow_legacy_unfingerprinted=False`)、`batch.py`、`_FORBIDDEN_JOB_FILES`、`asr_transcript.json`、`revision_cache.json` 全量绑定 `policy_fingerprint` | `test_privacy_e2e.py::test_batcher_v2_fingerprint_invalidates_and_rejects_legacy`、`test_privacy_store.py` |
| **EG-17** | `mcp/server.py` (8 工具 + `_emit_progress` + `_progress_to_stderr`) | `MCPPrivacyFilter` 覆盖全 8 工具（含 `check_vlm` 网关接管、`inspect`/`scan` 全局私密、`revise(plan_only)` 摘要、`batch_extract` 脱敏）、异常路径清洗、行内绝对路径正则与 stderr 脱敏 | `test_privacy_adversarial.py::test_mcp_check_vlm_offline_blocks_probe_zero_calls`、`test_mcp_tool_results_and_progress_never_leak_paths` |
| **EG-18** | `ingest/probe.py`, `ingest/stream.py`, `ingest/subtitles.py` (FFmpeg/FFprobe 子进程) | `validate_local_media_path` 先 `.lstrip()` 拦截一切 URI 协议头（`http(s)/rtsp/concat/file/pipe` 等）及 Windows UNC (`\\host\share`/`//host/share`)，在 `subprocess` 前即拒 | `test_privacy_adversarial.py::test_ffmpeg_and_ffprobe_reject_uri_schemes_before_subprocess` |

---

## 4. 零外发拒绝分支矩阵（Condition 5）

| 拒绝场景 | 强制预期结果 | Mock Transport Spy 实测外发请求数 | 对应测试证据 |
| :--- | :--- | :---: | :--- |
| `strict` 默认空 `approved_destinations=[]` | `UNAPPROVED_DESTINATION` 拒绝 | **0** | `test_privacy_policy.py`、`test_privacy_gateway.py` |
| `offline` 模式（VLM/Sidecar/Arbiter/ASR/Reviser/Probes/MCP） | `OFFLINE_MODE` 拒绝（CLI 退出码 11） | **0** | `test_privacy_e2e.py::test_offline_mode_zero_requests_across_all_egress_paths`、`test_cli_offline_extract_and_check_vlm_make_zero_requests` |
| 无授权 / 授权不足 / `user_confirmed` 越权 | `AUTHORIZATION_MISSING` / `PROTECTED_MARK` | **0** | `test_privacy_policy.py`、`test_privacy_gateway.py`、`test_privacy_e2e.py` |
| 独立验证失败（残留 canary/凭证/路径/EXIF/未知 `content_type`） | `PrivacyValidationError` / `BLOCK` | **0** | `test_privacy_gateway.py`、`test_privacy_adversarial.py` |
| 授权撤销（发前撤销 / 重试前撤销）或批准过期 | `AUTHORIZATION_REVOKED` / `APPROVAL_EXPIRED` | **0** | `test_privacy_gateway.py`、`test_privacy_adversarial.py` |
| 策略指纹变更 / 组织策略损坏 / 载荷 stream 篡改 / DNS 重绑定 (`::ffff:127.0.0.1`) | `STALE_POLICY` / `PAYLOAD_MISMATCH` / `NETWORK_POLICY_VIOLATION` | **0** | `test_privacy_gateway.py`、`test_privacy_adversarial.py` |

---

## 5. ADR-03 向后兼容边界与防静默降级机制（Condition 6）

1. **安全边界明示**：
   - `config/default.yaml` 保持 `privacy.enabled: false`，仅用于保障存量普通工作流与既有 878 项测试零破坏向后兼容；**`privacy.enabled: false` 不代表该任务已获得 Privacy Shield 隐私保护**（仅处于普通直连模式，UI/文档与 CLI 均明确区分）。
   - 凡经任意 Privacy Shield 入口启用（`--privacy-mode` / `--privacy-policy` / `--privacy-auth` / `privacy` 子命令 / `config/privacy_default.yaml` / Studio Privacy Center / 生效的 `OrgLockedPolicy`），立即从 `PrivacyConfig.strict_default()`（`enabled=True, mode=strict, default_decision=LOCAL_ONLY, fail_closed=True, approved_destinations=[]`）起步。
2. **杜绝隐私任务静默降级（Condition 6 硬保证）**：
   - 任何在隐私模式下执行过 `scan`、`scan_images`、`privacy prepare`、`import-batches` 或 `extract` 的任务，都会在 `state.db` 的 `privacy_jobs` 表持久化 `policy_snapshot`（及 `privacy/` 目录与 `MergedDocument.privacy_view`）。
   - 后续所有恢复与二次操作路径（`extract_from_scan` / `confirm-extract`、`continue_job` / `resume`、`revise_with_vlm`、`import_recognized_batches`、Web Studio `_instantiate_pipeline`、`approve_job_privacy`、MCP `_tool_extract` / `_tool_revise`）均强制调用 `resolve_effective_job_privacy_config(store, job_id, configured)`：即使调用方未传 `--privacy-mode` 且默认 `config.privacy.enabled=False`，系统也会自动水合持久化策略快照并与当前 `OrgLockedPolicy` 单调收紧合并，**绝不允许已标记的隐私任务静默降级为普通任务**（已由 `test_condition6_persisted_privacy_job_cannot_silently_downgrade` 与 `test_apply_import_privacy_hydrates_persisted_job_and_persists_snapshot` 端到端验证）。

---

## 6. P1 Requirements Traceability Matrix（Condition 7 · PR-001 至 PR-020）

| 需求 ID | 核心强制要求 | 实现落位 | 对应测试 Case / Pytest 证据 | P1 状态 |
| :--- | :--- | :--- | :--- | :---: |
| **PR-001** | 原始输入只读不覆盖；保留源溯源 | `privacy/sanitizer.py`, `state/store.py` | T01/T02: `test_privacy_track1b_adversarial.py`, `test_privacy_e2e.py::test_condition8_*`（Z0 SHA256 恒定） | **PASSED** |
| **PR-002** | 全部材料相关外发统一受控（EG-01..18） | `privacy/gateway.py`, EG-01..18, 强 AST 守卫 | T11/T12/T20/T21/T22: `test_privacy_egress_static_guard.py` (39/39), `test_privacy_gateway.py`, `test_privacy_adversarial.py` | **PASSED** |
| **PR-003** | 无授权/批准/有效验证默认拒绝（0 请求） | `privacy/policy.py`, `privacy/gateway.py` | T06/T14/T30: `test_privacy_policy.py`, `test_privacy_gateway.py`, `test_privacy_e2e.py` | **PASSED** |
| **PR-004** | `offline` 零外部请求、禁隐式下载/遥测 | `privacy/gateway.py`, `export/{docx,pdf,mermaid_render}.py`, `mcp/server.py` | T25: `test_privacy_e2e.py::test_offline_mode_zero_requests_across_all_egress_paths`, `test_cli_check_vlm_offline_without_key_reports_offline` | **PASSED** |
| **PR-005** | 保护性/未知标记（含中英简繁）不自动放行 | `privacy/{policy,metadata,semantic_detector}.py` | T06/T07/T29: `test_privacy_track1b_adversarial.py` (44/44), `test_privacy_policy.py` | **PASSED** |
| **PR-006** | 支持的普通身份标识与非必要元数据本地识别脱敏 | `privacy/{metadata,semantic_detector,sanitizer}.py` | T01/T02: `test_privacy_metadata.py`, `test_privacy_sanitizer.py`, `test_privacy_track1b_adversarial.py`（100% 凭证/EXIF、≥98% PII 召回） | **PASSED** |
| **PR-007** | 独立验证最终实际字节载荷，防 TOCTOU/并发重放 | `privacy/validator.py`, `privacy/gateway.py` | T12/T30: `test_privacy_gateway.py`（stream 消费防 TOCTOU、并发 CAS 重放、HMAC 伪造）, `test_privacy_adversarial.py` | **PASSED** |
| **PR-008** | 假名化映射本地加密受限、按任务隔离 | `privacy/keystore.py`（P1 密钥存储底座；`pseudonymizer.py` 归属 P3） | `test_privacy_gateway.py`（独立密钥文件禁同目录 `state.db`） | **P3 SCOPED**（P1 底座已备） |
| **PR-009** | 不补造被遮盖正文，显式标 `redaction_uncertain` | `schemas/document_ir.py`, `privacy/sanitizer.py` | `DocumentBlock.redaction_uncertain` + `unreadable_regions` + 实心遮盖禁生成式补全 | **P2 SCOPED**（P1 Schema/遮盖已备） |
| **PR-010** | 策略/授权/目的地/内容变更使批准与全链路缓存失效 | `state/store.py`, `batcher.py`, `batch.py`, `subtitles.py`, `revision.py` | T13/T14: `test_privacy_store.py`, `test_privacy_e2e.py::test_batcher_v2_fingerprint_invalidates_and_rejects_legacy`, `test_subtitle_privacy_*`, `test_reviser_*` | **PASSED** |
| **PR-011** | 断点续传、取消、有界并发、O(1) 扫描与高保真保持 | `pipeline*.py`, `cancellation.py`, `benchmark` | T15/T18/T26: `benchmark --json` 6/6 全绿（RSS 110–134 MB）、`test_privacy_track1b_adversarial.py`（CancelToken）、`test_privacy_e2e.py`（`UNKNOWN_REQUEST_OUTCOME`） | **PASSED** |
| **PR-012** | ASR/仲裁/回修/`import_batches`/MCP/导出全纳入控制 | EG-02/06/07/09/12/15/17 | T09/T11/T21/T22/T27: `test_privacy_e2e.py` + `test_privacy_adversarial.py` 全覆盖 | **PASSED**（P3 补齐可逆恢复） |
| **PR-013** | 报告/异常/镜像/日志零 canary 与密钥泄露 | `privacy/audit.py`, `mcp/server.py`, `web/privacy_views.py` | T23: `test_privacy_track1b_adversarial.py`, `test_privacy_adversarial.py::test_mcp_tool_results_and_progress_never_leak_paths` | **PASSED** |
| **PR-014** | Web/CLI/MCP 模式与 `OrgLockedPolicy` 单调收紧一致 | `config.py`, `cli_privacy.py`, `web/{job_execution,privacy_views}.py`, `mcp/server.py` | T21/T30: `test_privacy_policy.py`, `test_privacy_adversarial.py::test_org_lock_cannot_be_downgraded_*`, `test_condition6_*` | **PASSED** |
| **PR-015** | 未支持格式/缺检测器/低置信度保守降级 | `privacy/{policy,engine,validator}.py` | T07/T10: `test_privacy_engine.py`, `test_privacy_track1b_adversarial.py`（OCR 缺失/异常 -> `DETECTOR_UNAVAILABLE`） | **PASSED** |
| **PR-016** | 完整本地与脱敏输出视图分离 + Z1 图表裁剪 | `schemas/document_ir.py`, `stitching/pipeline.py`, `export/markdown.py`, `state/store.py`, `mcp/server.py` | T22/T27: `test_privacy_e2e.py::test_export_view_separation_and_store_forbids_local_full`, `test_condition8_*`, `test_apply_patch_sanitized_refuses_z0_raw_frame_crop` | **PASSED**（P3 补齐恢复分离） |
| **PR-017** | 防 Prompt Injection/路径穿越/重定向/DNS 重绑定/Pandoc/FFmpeg 外连 | `privacy/gateway.py`, `export/{docx,pdf,mermaid_render}.py`, `ingest/{probe,stream,subtitles}.py` | T19/T20/T28: `test_privacy_adversarial.py` 全覆盖 | **PASSED**（P3 补齐 Office/PDF 解析） |
| **PR-018** | 核心安装、离线使用与跨平台打包不回归 | `pyproject.toml`, `packaging/video_scribe_studio.spec` | 零新增核心依赖、4 矩阵 `mypy` 53 文件 0 错误、`test_phase125_portable_release.py` 通过 | **PASSED** |
| **PR-019** | 审计链关联批准与请求，最小化无原文秘密 | `privacy/audit.py`, `state/store.py` | T14/T15/T23: `test_privacy_store.py`, `test_privacy_gateway.py`, `test_import_credential_flagging_records_audit_event` | **PASSED** |
| **PR-020** | 不宣传隐式水印消除或绝对匿名化保证 | `cli_privacy.py`, `web/privacy_views.py` | `test_privacy_e2e.py` 断言局限声明字段与文案存在且 `claims_total_anonymization` 为 False | **PASSED** |

---

## 7. 完整操作闭环验证记录（Condition 8）

已在 `tests/integration/test_privacy_e2e.py::test_condition8_manual_box_prepare_approve_recognize_stitch_closed_loop` 与 `test_reprepare_replaces_stale_z1_and_supports_frame_scoped_manual_boxes` 中端到端跑通全部 7 步：

1. **手动授权区域遮盖**：构造含敏感红块 `(255,0,0)` 的 Z0 关键帧，传入 `ManualRedactionBox`（支持按帧 `frame_id` 作用域过滤，拒绝 `PROTECTED`/`SECRET_BODY`）执行 `prepare_job_privacy`（0 外发）；重跑 `prepare` 原子替换旧 Z1 引用避免旧未遮盖版本残留。
2. **风险预览**：`resolve_privacy_preview_image(..., zone="z1")` 返回脱敏候选预览图，像素级断言红块区域 100% 被不透明遮盖。
3. **服务端用户批准**：`approve_job_privacy` 校验组织锁、非空目的地/用途白名单与角色权限后，签发并持久化 `AuthorizationRecord`。
4. **流水线复用不覆写**：`_prepare_privacy_stage`（即使调用方默认 `privacy.enabled=False`）自动水合持久化策略与批准，并通过 `load_verified_z1_artifacts`（路径防穿越 + `policy_fingerprint` + `sha256` + `verify_image_metadata_clean`）精确复用已制备的带手动遮盖 Z1 字节，绝不无框选重跑覆盖。
5. **独立实际载荷复检**：`PrivacyValidator.validate_candidate_request` 独立解码冻结 `body_bytes` 中的 Base64 图像验证零 EXIF/元数据与零 canary/凭证残留。
6. **Mock 云端识别**：`OpenAIVLMRecognizer` 经 `PrivacyGateway.dispatch_async` 与 Mock Transport Spy 发送，抓包解码出线图像验证红块像素已被遮盖。
7. **本地重建与视图分离**：`DocumentStitcher` 严格从 Z1 脱敏帧裁剪图表 `assets/fig_*.png`（断言 0 Z0 红块像素泄漏），标记 `MergedDocument.privacy_view.view_kind == "sanitized"` 与不透明 `source_video`，且 Z0 原文件 SHA-256 前后 100% 不变。

---

## 8. 3+1 开发任务台账（Milestone P1）

| 阶段 / 轨道 | 执行角色 | 审查 / 测试角色 | 产出与状态 |
| :--- | :--- | :--- | :--- |
| **公共 Schema 冻结** | Neon | Hydrogen（`ctx_0549374e5af4`, `ctx_8f087aa97424`） | `schemas/privacy.py`, `schemas/document_ir.py`, `schemas/__init__.py` — **CLOSED** |
| **Track 1A（网关/策略/存储/指纹/AST）** | DeepSeek（`ctx_b989a0c532d3`, `ctx_fde8c40fd61e`） | Hydrogen（`ctx_8e152735f459` `REJECT` → `ctx_e2f42e3c94bb` **`APPROVE`**） | 104 项单测 + 39 项 AST 守卫 — **CLOSED** |
| **Track 1B（元数据/检测/Z1 遮盖/引擎）** | Hydrogen（`ctx_ce59ae382991`） | DeepSeek 异构对抗测试（`ctx_3704100a1d19`, 44 用例发现繁体中文标记缺口 → Neon 补齐） | 62 项单元+对抗测试，1080p CPU `p95=59.50 ms` — **CLOSED** |
| **Track 1C（EG-01..18 + CLI/Web/MCP）** | DeepSeek（`ctx_f9d50579eb83`, `ctx_eca61f2b7656`, `ctx_f7abef06ad24`, `ctx_844b0fa0f009`, `ctx_e0bc997c48e8`） | Hydrogen（`ctx_bc3efd7826bf` `REJECT` → `ctx_cc624a84f75f` `APPROVE_WITH_REVISIONS` → Neon 收口） | 57 项 E2E/对抗测试 + AST 白名单清零 — **CLOSED** |
| **P1 维护者门禁最终加固与冷上下文终审** | Neon（Condition 6 防静默降级 + Condition 8 Z1 复用/重跑/多帧修复） | Hydrogen（`ctx_592324f2bb05` → `ctx_114b5c5c0bbd` → **`ctx_4e8858d2db29` `APPROVE`**） | **0 P0 / 0 P1，全部 9 项门禁关闭条件 PASS** — **CLOSED / ACCEPTED** |

---

## 9. 独立冷上下文安全审查记录汇总

| 轮次 | Dispatch ID | 审查官 | 范围 | 结论 | 发现与闭环 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| R1 | `ctx_0549374e5af4` | Hydrogen | 公共 Schema 首审 | `APPROVE_WITH_REVISIONS` | 1 P0 + 2 P1 + 1 P2（Host/Path/Hex64/OpaqueID）→ 已全修 |
| R2 | `ctx_8f087aa97424` | Hydrogen | 公共 Schema 复审 | `APPROVE_WITH_REVISIONS` | IPv4 混淆字面量 & 统一无括号小写 IPv6 → Neon 12 负例探针全闭环 |
| R3 | `ctx_8e152735f459` | Hydrogen | Track 1A 首审 | `REJECT` | 3 P0 + 5 P1 → DeepSeek 一次性修复 +30 回归测试 |
| R4 | `ctx_e2f42e3c94bb` | Hydrogen | Track 1A 复审 | **`APPROVE`** | 0 P0 / 0 P1 |
| R5 | `ctx_bc3efd7826bf` | Hydrogen | Track 1C 首审 | `REJECT` | 5 P0 + 8 P1 → DeepSeek 双路修复 + 2 E2E 缺陷清零 |
| R6 | `ctx_cc624a84f75f` | Hydrogen | Track 1C 复审 | `APPROVE_WITH_REVISIONS` | 5 P0 全闭环；余 2 P1（`cli.revise`/`batch.py`）+ 2 P2 → Neon 收口 |
| R7 | `ctx_592324f2bb05` | Hydrogen | `d9a9f11` 门禁终审 | `APPROVE_WITH_REVISIONS` | 发现 Condition 6 静默降级（1 P0）+ Condition 8 Z1 覆写（1 P1）→ Neon 全链路修复 |
| R8 | `ctx_114b5c5c0bbd` | Hydrogen | C6/C8 修复复审 | `APPROVE_WITH_REVISIONS` | 0 P0；发现重跑旧 Z1 残留/多帧框选 + `_apply_import_privacy` 水合（2 P1）→ Neon 修复 |
| **R9** | **`ctx_4e8858d2db29`** | **Hydrogen** | **最终冷上下文签收** | **`APPROVE`** | **`0 P0 / 0 P1`，全部门禁条件闭环签收** |
