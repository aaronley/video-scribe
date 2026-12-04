# 27 · Phase 15 — Privacy Shield · Milestone P4 Architecture Contract (Enterprise Governance, Retention, UI/CLI & Release)

> **Status**: `FROZEN / APPROVED (Rev 2.1 — Hydrogen Cold-Context R3 ctx_cd467250eb71: APPROVE, 0 P0 / 0 P1)`  
> **Milestone**: Phase 15 — Privacy Shield · **Milestone P4（收官与发版）**  
> **Baseline Commit**: `origin/main @ 4a5858d`（P0 / P1 / P2 / P3 / P3.1 已全部 `CLOSED / ACCEPTED`）  
> **Revision History**:
> - `Rev 1.0`: 初始草案；经 Hydrogen 独立冷上下文首审（`ctx_65598c22bb66`）检出 3 P0 / 4 P1 / 2 P2（`APPROVE_WITH_REVISIONS`）。
> - `Rev 2.0`: 闭环 R1 7/9 项；经全新冷上下文 Hydrogen R2 复审（`ctx_55881aa1b1a3`）检出 1 项 R1 P0-1 残留幂等性漏洞、1 项新 P1 与 3 项 P2 提示。
> - `Rev 2.1`: 彻底闭环 R2 全部剩余项；经全新冷上下文 Hydrogen R3 终审（`ctx_cd467250eb71`）签发 **`APPROVE (0 P0 / 0 P1)`**，契约正式冻结放行施工。
> **Author**: Neon（主控架构师）  
> **Independent Reviewer**: Hydrogen（独立冷上下文契约审查官）  
> **Upstream Contracts**: [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md)（§5.5 / §7 / §8）/ [23-privacy-shield-p3-contract.md](23-privacy-shield-p3-contract.md) / [24-privacy-shield-p3-closure-report.md](24-privacy-shield-p3-closure-report.md) / [26-privacy-shield-p3_1-contract.md](26-privacy-shield-p3_1-contract.md)

---

## 1. Scope & Non-Regression Invariants

本契约锁定 **Phase 15 · Milestone P4（Privacy Shield 收官与发版）** 的全部跨模块契约、企业治理边界、Z0/Z1 留存与安全删除语义、授权撤销/过期闭环、无密审计摘要导出、本地/企业代理信任边界、CLI 与 Web Studio Privacy Center 完整中/EN 双语体验、PyInstaller/Docker 离线打包验收，以及 PR-001..PR-020 / T01..T30 全量收口标准。

### 1.1 不可违背的不变量

1. **零回归兼容（ADR-03）**：`config/default.yaml` 维持 `privacy.enabled: false`，既有非隐私工作流与全部历史测试（`1,385+`）100% 保持绿灯。
2. **唯一外发出口与强 AST 守卫（ADR-02）**：全仓仍仅允许 `src/video_scribe/privacy/gateway.py` 导入与构造 `httpx.Client`/`AsyncClient`；强 AST 守卫保持 **0 非网关网络导入 / 0 AGPL (`fitz`/`pymupdf`)**。
3. **O(1) 内存与零原始文件修改（PR-001 / PR-011）**：安全删除与留存清理采用 64 KiB 分块 O(1) 覆写，严格限定于 `<work_root>/<safe_job_id>/`（含合集 `items/<child_job_id>/`）内，**绝不修改或删除用户原始输入文件**，**绝不跟随符号链接**，`dry_run=True` 严格零写盘/零建库/零迁移。
4. **M2 行数与函数长度红线**：严格遵守 `tests/unit/test_phase14_m2.py`（`web/server.py < 400L`，全部 M2 模块 `≤ 900L`，全部函数 `≤ 150L`）。现网 `web/job_models.py` 仅余 7 行、`web/job_manager.py` 紧邻上限：**禁止向 `web/job_manager.py` 新增任何行**，`web/job_models.py` 最多 1–3 行最小透传，全部新增 Web 治理/留存/审计逻辑必须落位 `web/routes_privacy.py`、`web/privacy_views.py`、`web/privacy_review_helpers.py` 与新增辅助模块 `web/privacy_governance_views.py`。
5. **Studio HTML 安全与 1:1 双语红线**：`studio.html` 保持 **0 字面 `http://`/`https://`**、**0 `innerHTML`/`outerHTML`/`eval(`**、`X-VS-Token` 认证、`I18N.zh` 与 `I18N.en` 100% 精确键对等。
6. **PR-020 诚实边界声明**：所有 README、CLI、Web Studio 与审计导出文案均明确声明隐私防护降低风险但**不保证绝对匿名化或消除全部隐式/隐写水印**，用户空间覆写删除在 SSD/CoW 文件系统上属尽力而为而非物理销毁保证。

---

## 2. Track 4A — Enterprise Governance, Retention Lifecycle, Revocation/Expiry, Audit Export & Proxy Trust

### 2.1 系统级只读组织锁定策略治理与防篡改/防降级闭环（PR-014 · 闭环 P0-2 / P1-3）

新增独立治理模块 **`src/video_scribe/privacy/governance.py`**，作为全仓（`config.py`、`privacy/policy.py`、`privacy/gateway.py`、`cli_privacy.py`、`web/privacy_views.py`、`web/routes_config.py`、`web/job_execution.py`、`mcp/server.py`）读取与校验组织锁定策略的**唯一真源（SSOT）**：

1. **数据模型（Pydantic v2 `ConfigDict(frozen=True, extra="forbid")`）**：
   - `OrgPolicySource(StrEnum)`：`NONE = "none"`, `SYSTEM_READONLY = "system_readonly"`, `ENV = "env"`, `EXPLICIT = "explicit"`。
   - `OrgPolicyStatus(BaseModel)`：
     - `source: OrgPolicySource`
     - `locked: bool`（只要存在任意激活的组织策略即 `True`，**无论策略合法还是因损坏/篡改触发 fail-closed**；修复既有 `privacy_views.py` 仅在 failure 时置 `org_policy_locked=True` 的缺陷）
     - `locked_failure: bool`（仅在损坏/不可读/符号链接/重解析点/权限异常/超限/哈希不匹配触发 fail-closed 时为 `True`）
     - `sha256: str | None = None`（单次 FD 读取的策略文件原始字节 SHA-256 十六进制）
     - `policy_fingerprint: str | None = None`（已加载组织策略的规范指纹）
     - `integrity_pinned: bool = False`（是否启用了 `VIDEO_SCRIBE_ORG_POLICY_SHA256` 完整性钉扎）
     - `error_code: str | None = None`（安全错误分类码，如 `symlink_rejected` / `parent_dir_unsafe` / `non_regular_file` / `world_writable_rejected` / `policy_too_large` / `sha256_mismatch` / `invalid_sha256_pin` / `unreadable_or_corrupt` / `missing_pinned_policy`；**绝不暴露本机原始文件路径**）

2. **系统只读路径防欺骗与防 TOCTOU 单 FD 读取（闭环 P0-2 & P1-3）**：
   - **`config.py:org_policy_readonly_path()` 防 `PROGRAMDATA` 环境变量欺骗**：
     - Windows 平台（`os.name == "nt"`）**禁止读取 `os.environ["PROGRAMDATA"]`**；通过 Win32 API `ctypes.windll.shell32.SHGetFolderPathW(0, 0x0023, 0, 0, buf)`（`CSIDL_COMMON_APPDATA = 0x0023`）获取真实系统只读公共程序数据目录（API 不可用时回退至 `Path(os.environ.get("SystemDrive", "C:") + r"\ProgramData")`），拼接 `VideoScribe\org_policy.yaml`。
     - POSIX 平台返回 `Path("/etc/video-scribe/org_policy.yaml")`。
     - `governance.py` 始终动态调用 `config.org_policy_readonly_path()`，保持既有测试对 `config.org_policy_readonly_path` 的 monkeypatch 100% 兼容。
   - **路径优先级与 `lexists` 不可降级**：
     - 优先级：`显式函数参数 org_policy_path > 系统只读路径 org_policy_readonly_path() > os.environ["VIDEO_SCRIBE_ORG_POLICY_PATH"]`（严禁从 `.env` 读取）。
     - 系统只读路径存在性必须使用 **`os.path.lexists(system_path)`**（而非 `is_file()`）：只要系统路径存在任何目录项（含悬空符号链接、目录或无权限项），即锁定 `source = SYSTEM_READONLY`，**严禁静默回退至 `ENV` 或 `NONE`**。
   - **父目录检查 + 单次 FD `O_NOFOLLOW` 无 TOCTOU 读取**：
     - 当 `source == SYSTEM_READONLY` 时，先检查直接父目录 `path.parent`（绝不误查测试临时根目录 `/tmp`）：
       - 拒绝父目录为符号链接（`path.parent.is_symlink()`）或 Windows NTFS 重解析点（`getattr(os.lstat(path.parent), "st_file_attributes", 0) & 0x0400 != 0`）→ fail-closed (`parent_dir_unsafe`)；
       - 在 POSIX（`os.name != "nt"`）上拒绝父目录全局可写（`stat.S_IMODE(st.st_mode) & 0o002 != 0`）→ fail-closed (`parent_dir_unsafe`)。
     - 对所有组织策略路径（`SYSTEM_READONLY` / `ENV` / `EXPLICIT`）：
       - 显式拒绝目标自身为符号链接或 Windows 重解析点 → fail-closed (`symlink_rejected`)；
       - 以 `os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))` 单次打开文件描述符 `fd`，立即对 `os.fstat(fd)` 校验：
         1. `stat.S_ISREG(st.st_mode)`（拒绝目录、FIFO 命名管道、设备节点）→ 否则 fail-closed (`non_regular_file`)；
         2. 若 `source == SYSTEM_READONLY` 且 POSIX `stat.S_IMODE(st.st_mode) & 0o002 != 0` → fail-closed (`world_writable_rejected`)；
         3. 读取上限 `MAX_ORG_POLICY_BYTES = 1 * 1024 * 1024`（1 MiB + 1 字节探针），超限即 fail-closed (`policy_too_large`)；
       - 基于这唯一一次读入的 `raw_bytes` 同步完成 SHA-256 计算、完整性钉扎比对与 YAML/Pydantic 解析，彻底消除 `stat` → `read` 间的 TOCTOU 窗口。
   - **可选 SHA-256 完整性钉扎（`VIDEO_SCRIBE_ORG_POLICY_SHA256`）**：
     - 仅从 `os.environ` 读取（禁 `.env`）。若非空：先校验为 64 位十六进制（否则 fail-closed `invalid_sha256_pin`）；若无激活组织策略文件 → fail-closed (`missing_pinned_policy`)；否则用 `hmac.compare_digest(actual_sha256, expected_lower)` 校验，不匹配即 fail-closed (`sha256_mismatch`)。

3. **全入口一致执行与运行期动态防降级复验（闭环 P0-2）**：
   - 公开函数：`load_active_org_policy_with_status(org_policy_path: Path | None = None) -> tuple[PrivacyConfig | None, OrgPolicyStatus]` 与 `verify_runtime_org_policy(effective: PrivacyConfig, *, org_policy_path: Path | None = None) -> OrgPolicyStatus`。
   - **Web Studio 长驻服务防绕过**：
     - `web/job_execution.py:build_job_config()` **无条件**（无论用户是否传入 `privacy_mode`）调用 `load_active_org_policy_with_status()`：若 `status.locked_failure` 则强制 `_fail_closed_privacy_config()`；若存在有效 `org_locked` 则强制 `tighten_with_org_policy(new_privacy, org_locked)`。
     - `web/routes_config.py:_active_privacy_config()` 每次执行 `POST /api/vlm/test` / `POST /api/check-vlm` 探针前动态合并活跃组织锁状态；只要存在激活或损坏的组织策略，即强制经 `PrivacyGateway.probe()` 执行，绝不退回 `create_passthrough_sync_client()`。
   - **Gateway 运行期防降级复验**：
     - `PrivacyGateway.issue_approval()`、`PrivacyGateway.authorize_request()` 与 `PrivacyGateway.probe()` 在每次签发/发包/探针前调用 `verify_runtime_org_policy(self.config)`：
       - 若 `status.locked_failure` 为 `True` → 抛出 `PrivacyPolicyError(..., reason_codes=(ReasonCode.OFFLINE_MODE, ReasonCode.STALE_POLICY), decision=PrivacyDecision.BLOCK)`（0 请求）；
       - 若存在激活组织策略且 `tighten_with_org_policy(self.config, active_org).model_dump(mode="json") != self.config.model_dump(mode="json")` → 抛出 `PrivacyPolicyError(..., reason_codes=(ReasonCode.STALE_POLICY,), decision=PrivacyDecision.BLOCK)`（0 请求）。
   - **跨入口 SSOT 与测试钩子兼容（P2-2）**：
     - `config.py:load_config()`、`privacy/policy.py:_load_active_org_policy()`、`cli_privacy.py`、`web/privacy_views.py`、`web/routes_config.py`、`web/job_execution.py` 与 `mcp/server.py` 全部统一复用 `governance.load_active_org_policy_with_status()`。
     - `web/privacy_views.py:load_org_locked_policy()` 与 `cli_privacy.py:load_org_locked_policy()` 保留同名薄封装委托至 `governance.load_active_org_policy_with_status()`，保持既有测试 monkeypatch 兼容。

---

### 2.2 SQLite `SCHEMA_VERSION = 6` 与 Z0 / Z1 留存清理和安全删除执行器（闭环 P0-3 / P1-2）

#### 2.2.1 SQLite `SCHEMA_VERSION = 6` 前向迁移与精确时间比较 (`src/video_scribe/state/store.py`)
- 新增迁移 `version=6, name="privacy_p4_audit_lifecycle_events"`：
  - 原子重建 `privacy_audit_events` 表（先建 `privacy_audit_events_v6` → `INSERT INTO privacy_audit_events_v6 SELECT ... FROM privacy_audit_events` → `DROP TABLE privacy_audit_events` → `ALTER TABLE privacy_audit_events_v6 RENAME TO privacy_audit_events` → 重建索引 `idx_privacy_audit_job_time`，全程在迁移事务内且保持 `FOREIGN KEY (job_id) REFERENCES privacy_jobs(job_id) ON DELETE CASCADE` 有效；迁移完成后运行 `PRAGMA foreign_key_check` 校验零违例），将 `event_type` 的 `CHECK` 约束扩展为：
    ```sql
    CHECK (event_type IN (
        'INSPECT', 'VALIDATE', 'APPROVE', 'DISPATCH', 'COMMITTED',
        'DENY', 'REVOKE', 'RESTORE', 'UNKNOWN_REQUEST_OUTCOME',
        'EXPIRE', 'CLEANUP'
    ))
    ```
  - 同步在 `src/video_scribe/privacy/audit.py` 的 `AUDIT_EVENT_TYPES` 中加入 `"EXPIRE"` 与 `"CLEANUP"`。
- 新增 `JobStore` 原子生命周期方法：
  1. `revoke_privacy_authorizations_and_approvals(job_id: str, *, authorization_id: str | None = None, revoked_at_utc: str | None = None) -> tuple[int, int]`：单事务同步更新 `privacy_authorizations.revoked_at_utc` **与** `payload_json` 内的 `revoked_at_utc`，并撤销匹配 `privacy_approvals`（`ISSUED`/`DISPATCHING` → `REVOKED`；指定 `authorization_id` 时仅撤销绑定该 `authorization_id` 的待决批准，未指定时撤销该 `job_id` 全部待决批准）。
  2. `expire_stale_privacy_approvals(job_id: str, *, clock: Callable[[], datetime] | None = None, now_utc: datetime | None = None) -> int`（**闭环 P1-2**）：
     - **严禁使用 SQL ASCII 字符串比较 ISO-8601 时间戳**；在单事务内查询 `SELECT approval_id, expires_at_utc FROM privacy_approvals WHERE job_id = ? AND dispatch_state = 'ISSUED'`，在 Python 侧用 `_parse_utc()` 解析每条 `expires_at_utc`（解析失败即视作已过期），对所有 `expires is None or expires <= now_dt` 批量更新为 `dispatch_state = 'EXPIRED'`；
     - 若更新数量 `> 0`，查询 `privacy_jobs` 的 `policy_fingerprint`，仅当该 `privacy_jobs` 行存在时追加一条 `EXPIRE` 审计事件。
  3. `update_privacy_job_state(job_id: str, state: str) -> bool`：仅更新 `privacy_jobs.state` 与 `updated_at`（不覆写 `policy_snapshot_json`）。
  4. `clear_privacy_audit_events(job_id: str) -> int`：仅在 `keep_audit_events=False` 且经有效策略允许时于事务内执行 `DELETE FROM privacy_audit_events WHERE job_id = ?`。

#### 2.2.2 Z0 / Z1 留存窗口与安全删除模块 (`src/video_scribe/privacy/retention.py` · 闭环 P0-3)
- **消费配置**：`PrivacyRetentionConfig(z0_retention_days: int = 30, z1_retention_days: int = 7, keep_audit_events: bool = True)`。
  - 每个任务清理时计算有效策略（与活跃组织锁定策略按 `min(z0_retention_days)` / `min(z1_retention_days)` 与 `keep_audit_events OR` 单调收紧），确保用户无法绕过组织留存上限或关闭审计保留。
- **零副作用 `dry_run` 与工作根目录发现（闭环 P0-3 & R2 P2）**：
  - `dry_run=True` 时**严禁实例化 `JobStore`**（避免 `JobStore.__init__` 建子目录、创建空 `state.db` 或升级旧 `v1..v5` 数据库）；只通过 SQLite 只读 URI（`sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)`，库不存在则跳过）读取只读元数据（`privacy_jobs`、`job_manifest`、`privacy_artifact_refs`）；**遇到旧 `v1`/`v2` 数据库缺失隐私表时优雅捕获 `sqlite3.OperationalError`（`no such table`）视作无隐私记录，严禁报错中断扫描**。
  - `run_work_root_retention_cleanup(work_root, ...)`：
    - 显式跳过保留目录（`_uploads` 及所有以 `_` 或 `.` 开头的非任务目录）、**任何符号链接/重解析点任务目录或 `items/` 目录（严禁进入 symlink 任务目录）**，以及同时不含 `state.db`、`manifest.json`、`privacy/` 的非任务目录；
    - 同步发现合集子任务目录 **`<work_root>/<collection_id>/items/<child_job_id>/`**（使用规范相对标识 `f"{collection_id}/items/{child_job_id}"` 区分报告条目）；若父级 `collection_id` 或子级 `child_job_id` 在 `active_job_ids` 中，均跳过保护标记为 `skipped_active=True`！
- **Z1 与 Z0 资产范围及严格分区白名单（闭环 P0-3 / RT-06）**：
  - **Z1 清理范围**：`privacy/candidates/` 目录全部内容 + `privacy_artifact_refs` 中 `zone = 'Z1'` 且 `rel_path` 严格位于 `privacy/candidates/` 下的受限文件（拒绝任何越出 `privacy/candidates/` 的 `rel_path`）。
    - 执行联动（非 `dry_run`）：安全删除文件 → 移除空的 `privacy/candidates/` 目录 → 删除 `privacy_artifact_refs WHERE job_id=? AND zone='Z1'` → 撤销 `privacy_approvals` 中 `ISSUED`/`DISPATCHING` 为 `REVOKED` → 若 `privacy_jobs` 行存在且 `state` 非 `BLOCKED`/`CANCELLED` 则回退为 `LOCAL_PREPARING`。
  - **Z0 清理范围**：目录 `keyframes/`、`selected_frames/`、`thumbs/`；文件 `batches_plan.json`、`image_sources.json`、`asr_transcript.json`、`revision_plan.json`、`revision_cache.json`、`privacy/mappings.enc`（含 `privacy/*.enc.tmp`）；以及 `privacy_artifact_refs` 中 `zone = 'Z0'` 且不在禁删列表内的受限文件（**显式禁止删除** `state.db`、`state.db-wal`、`state.db-shm`、`manifest.json`、`merged_document.json`、`batches/`、`assets/`、`output/`、`output_local_full/`）。
    - 执行联动（非 `dry_run`）：安全删除全部 Z0 资产与 `mappings.enc` → 删除 `privacy_artifact_refs WHERE job_id=? AND zone='Z0'` → 若 `privacy_jobs` 行存在：原子撤销该任务全部未撤销授权与待决批准，并将非 `BLOCKED`/`CANCELLED` 的 `privacy_jobs.state` 回退为 `LOCAL_PREPARING`。
  - **审计与 `keep_audit_events` 精确语义（闭环 P0-3）**：
    - 当 `effective.retention.keep_audit_events is True`：保留既有 `privacy_audit_events`，且**仅当 `store.load_privacy_job(job_id) is not None` 时**追加一条 `CLEANUP` 审计事件（避免对非隐私任务触发 SQLite `FOREIGN KEY` `IntegrityError`）。
    - 当 `effective.retention.keep_audit_events is False`（仅在组织锁也允许关闭时可达）：在事务内 `DELETE FROM privacy_audit_events WHERE job_id = ?`（不写 `CLEANUP` 行），仍完整保留 `state.db` 与已导出结果目录。
- **安全删除原语 `secure_delete_file(path: Path, *, root: Path) -> int`**：
  1. 严格检查从 `root.resolve()` 到 `path` 的每一级父目录均非符号链接且在 `root` 内；
  2. 若 `path.is_symlink()`：**仅 `unlink()` 符号链接自身**，0 字节覆写外部目标；
  3. 常规文件（`S_ISREG`）：O(1) 内存（64 KiB 分块）单遍零字节覆写 + `flush()` + `os.fsync()` + `os.unlink()`；
  4. PR-020 诚实声明：清理报告包含 `deletion_limitation_note`（明确说明 SSD/CoW/日志文件系统上用户态覆写属尽力而为）。
- **过期判定**：
  - `last_activity_utc` = `max(privacy_jobs.updated_at, job_manifest.updated_at, 目标区文件最大 mtime)`（均转为 UTC，支持 `clock` 注入）；满足 `force=True` 或 `retention_days == 0` 或 `(now - last_activity_utc) >= timedelta(days=retention_days)` 即符合清理条件。
  - `job_id in active_job_ids`（或父合集在 `active_job_ids`）一律跳过并标 `skipped_active=True`。
- **公开 API 与返回模型**（Pydantic v2 `frozen=True, extra="forbid"`）：
  - `RetentionZoneResult`、`JobRetentionCleanupReport`、`WorkRootCleanupReport`
  - `run_job_retention_cleanup(...)` / `run_work_root_retention_cleanup(...)`

---

### 2.3 授权撤销/有效期闭环与无密审计摘要导出（闭环 P1-2 / P1-3 / P2-2）

1. **授权撤销与有效期状态闭环**：
   - `web/privacy_review_helpers.py:load_authorization_rows(store, job_id, *, clock=None)`（**闭环 P1-2**）：
     - 先记录 SQL 列上的 `sql_revoked = row["revoked_at_utc"]`，合并 `payload_json` 后**始终以非空 SQL `revoked_at_utc` 优先**（绝不被 JSON 内旧 `null` 覆盖）；
     - 使用 `_parse_utc()` 计算 `effective_status` 与 `remaining_ttl_sec`：
       - 若 `revoked_at_utc` 非空 → `"revoked"`, `remaining_ttl_sec = 0`；
       - 否则若 `expires is None or expires <= now or (issued is not None and issued > now)` → `"expired"`, `remaining_ttl_sec = 0`；
       - 否则 → `"active"`, `remaining_ttl_sec = max(1, int((expires - now).total_seconds()))`。
   - `get_job_privacy_payload()` 在读取前调用 `store.expire_stale_privacy_approvals(job_id)`。
   - `revoke_job_privacy()` 改用 `store.revoke_privacy_authorizations_and_approvals(job_id, authorization_id=authorization_id)`。

2. **无密审计摘要导出 (`src/video_scribe/privacy/audit.py` · 闭环 P1-3 / P2-2)**：
   - 新增 `_scrub_local_paths(text: str) -> str`：覆盖以下全部模式并替换为 `[REDACTED:PATH]`：
     - `file://[^\s"'<>|]+` URI；
     - Windows 盘符路径 `[A-Za-z]:[\\/][^\s"'<>|]*`（同时覆盖反斜杠 `\` 与 `as_posix()` 正斜杠 `/`、全盘符 `A:`–`Z:`）；
     - Windows UNC 路径 `\\\\[^\s"'<>|]+`；
     - 常见 POSIX 绝对路径 `(?<![A-Za-z0-9_])/(?:Users|home|tmp|var|etc|root|opt|private|mnt|data|srv|Volumes)/[^\s"'<>|]*`。
   - `redact_secrets_from_text` / `redact_secrets_from_mapping` 保持既有行为兼容；导出出口调用专用 `sanitize_audit_export_payload()` 联合执行秘密脱敏与 `_scrub_local_paths()` 递归清洗（同时覆盖 JSON 字典值与 Markdown 文本）。
   - 新增 `export_job_audit_summary(store: JobStore, job_id: str, *, format: Literal["json", "markdown"] = "json", include_events: bool = True, org_policy_status: OrgPolicyStatus | None = None, clock: Callable[[], datetime] | None = None) -> tuple[dict[str, Any], str]`：
     - 导出前先调用 `store.expire_stale_privacy_approvals(job_id, clock=clock)` 确保状态新鲜；
     - 结构化摘要包含：`schema_version` (`"1.0"`), `exported_at_utc`, `job_id`, `privacy_mode`, `state`, `source_classification`, `policy_fingerprint`, `org_policy`（无路径状态摘要）, `event_counts`, `decision_counts`, `authorization_summary`（总数/active/expired/revoked/grantor_roles）, `approval_summary`（按 `dispatch_state` 计数 + 仅含已批准 `destination_id` 列表）, `retention_policy`, `events`（元数据与摘要，0 正文/0 密钥/0 路径）, `limitation_statement`（PR-020）。
     - `format="markdown"` 中所有表格单元格转义 `|` 与换行符，防止 Markdown 表格注入。

---

### 2.4 本地 / 企业代理信任边界配置 (`config.py` + `privacy/gateway.py` · 闭环 P0-1 / P1-1)

1. **配置 Schema (`PrivacyProxyTrustConfig` in `src/video_scribe/config.py`)**：
   挂载于 `PrivacyConfig.proxy: PrivacyProxyTrustConfig = Field(default_factory=PrivacyProxyTrustConfig)`（`config/privacy_default.yaml` 同步声明默认 `mode: direct_only`）：
   ```python
   class PrivacyProxyTrustConfig(BaseModel):
       model_config = ConfigDict(extra="forbid")
       mode: Literal["direct_only", "corporate_explicit"] = "direct_only"
       proxy_url: str | None = None
       require_tls_proxy: bool = True
       allow_loopback_http_proxy: bool = False
       allowed_proxy_hosts: list[str] = Field(default_factory=list)
       proxy_hosts_locked_empty: bool = False  # True when host intersection collapsed to empty (fail-closed, idempotent)
       ca_bundle_path: str | None = None
       trust_env: Literal[False] = False
   ```
   - **校验不变量（闭环 P1-1）**：
     - `trust_env` 硬锁为字面 `False`，传入 `True` 直接 Pydantic 校验失败。
     - `proxy_url`（非 `None` 时）：强制 **`scheme in {"http", "https"}`**（明确拒绝 `socks5://` / `socks4://` 等其它协议），严禁 userinfo (`user:pass@`)、query、fragment、非空路径（仅允许 `""` 或 `"/"`）及控制字符；主机经 `_validate_canonical_host` 校验，**重建规范 URL 时对含冒号的 IPv6 主机加 `[...]` 方括号**（如 `https://[::1]:8443`）。
     - `allowed_proxy_hosts`：去重排序并逐项经 `_validate_canonical_host` 校验。
     - `ca_bundle_path`（非 `None` 时）：经 `validate_local_template_path` 校验（禁 URI/UNC/空字节）。
     - `mode == "direct_only"` 时若显式提供非空 `proxy_url` 直接校验失败。

2. **单调收紧与组织代理拓扑权威严格幂等合并（闭环 P0-1 & R2 幂等性/P2 `load_config` `model_fields_set`）**：
   - **`load_config()` 保留 `PrivacyConfig` 精确实例**：`load_config()` 构造 `AppConfig` 时将已合并的 `merged_privacy` 直接经 `AppConfig.model_validate(data).model_copy(update={"privacy": merged_privacy})` 保留（避免经 `model_dump(mode="json")` 再验证把全部未显式设置的默认字段污染进 `model_fields_set`）。
   - **普通配置层合并 (`merge_privacy_configs`)**：
     - 对 `proxy` 块采用显式追踪：默认无代理配置层（`mode == "direct_only"` 且未设置 `proxy_url`/`allowed_proxy_hosts`/`proxy_hosts_locked_empty` 且 `proxy` 未在 `layer.model_fields_set` 中显式给出）不抢占 `seen`；当两层均显式配置 `proxy.mode` 时按 `corporate_explicit (0) < direct_only (1)` 取更严；当合并结果为 `direct_only` 时清空 `proxy_url=None`、`allowed_proxy_hosts=[]`、`allow_loopback_http_proxy=False`、`proxy_hosts_locked_empty=False`。
     - `require_tls_proxy` 逻辑 `OR`；`allow_loopback_http_proxy` 逻辑 `AND`；`allowed_proxy_hosts` 双方均显式设置非空列表时取集合交集，**若交集为空则置 `allowed_proxy_hosts=[]` 且 `proxy_hosts_locked_empty=True`**（粘性空集标记，经逻辑 `OR` 向下传递）。
   - **组织锁合并 (`tighten_with_org_policy(effective, locked)`) — 全输入严格幂等且以 `locked` 为绝对上界**：
     1. 若 `locked.proxy.mode == "direct_only"`：无条件强制 `mode="direct_only"`, `proxy_url=None`, `allowed_proxy_hosts=[]`, `proxy_hosts_locked_empty=False`, `allow_loopback_http_proxy=False`, `require_tls_proxy=True`, `ca_bundle_path=locked.proxy.ca_bundle_path`。
     2. 若 `locked.proxy.mode == "corporate_explicit"`：
        - 组织策略权威强制走企业显式代理：`mode = "corporate_explicit"`；
        - **`allowed_proxy_hosts` 粘性上界交集（彻底闭环 R2 幂等性缺陷）**：
          - 若 `effective.proxy.proxy_hosts_locked_empty or locked.proxy.proxy_hosts_locked_empty` → `allowed_proxy_hosts = []`, `proxy_hosts_locked_empty = True`；
          - 否则若 `not locked.proxy.allowed_proxy_hosts` → `allowed_proxy_hosts = []`, `proxy_hosts_locked_empty = bool(effective.proxy.allowed_proxy_hosts)`（结果恒为 `[]`，绝不可被用户列表绕过）；
          - 否则若 `effective.proxy.allowed_proxy_hosts` 非空 → 计算 `inter = sorted(set(effective.proxy.allowed_proxy_hosts) & set(locked.proxy.allowed_proxy_hosts))`；若 `inter` 非空则 `allowed_proxy_hosts = inter, proxy_hosts_locked_empty = False`；**若 `inter` 为空（不相交）则 `allowed_proxy_hosts = [], proxy_hosts_locked_empty = True`**（二次调用命中第一分支保持 `([], True)`，永不反弹复活 `locked.proxy.allowed_proxy_hosts`！）；
          - 否则（`effective` 为空且 `proxy_hosts_locked_empty=False`，`locked` 非空）→ `allowed_proxy_hosts = list(locked.proxy.allowed_proxy_hosts)`, `proxy_hosts_locked_empty = False`。
        - `proxy_url`：若 `locked.proxy.proxy_url` 非空则强制使用 `locked.proxy.proxy_url`（下游不可篡改代理地址）；否则仅保留 `effective.proxy.proxy_url`（并在网关校验其主机位于 `allowed_proxy_hosts` 内）；
        - `require_tls_proxy` 与 `allow_loopback_http_proxy`：当 `effective.proxy.mode == "corporate_explicit"` 时按 `effective.require_tls_proxy or locked.require_tls_proxy` 与 `effective.allow_loopback_http_proxy and locked.allow_loopback_http_proxy` 收紧；当 `effective.proxy.mode == "direct_only"`（未配置代理默认值）时直接继承 `locked.proxy.require_tls_proxy` 与 `locked.proxy.allow_loopback_http_proxy`；
        - `ca_bundle_path`：`locked.proxy.ca_bundle_path` 优先（非空时不可被下游替换）。
        - **严格幂等不变量**：对任意 `(effective, locked)`（含空集、重叠、不相交、默认 `strict_default()`、`direct_only`、已冲突等全部组合），必满足 `tighten_with_org_policy(tighten_with_org_policy(effective, locked), locked) == tighten_with_org_policy(effective, locked)`，确保 `verify_runtime_org_policy()` 运行期复验零误报。

3. **网关代理执行与按目的地分池路由 (`src/video_scribe/privacy/gateway.py` · 闭环 P1-1)**：
   - 新增 `_resolve_proxy_spec(destination: ApprovedDestination) -> _ResolvedProxySpec | None`（纯验证与规格构建）：
     - `offline` 模式：直接拒（0 代理、0 非本地请求）。
     - `LOCAL_TRUSTED_RUNTIME` 目的地：返回 `None`（强制直连回环，绝不经由企业代理；继续对目的地执行回环 DNS 校验）。
     - `APPROVED_CLOUD` 目的地：
       - `proxy.mode == "direct_only"`：返回 `None`，执行既有目的地直连 DNS 公网 IP 校验与 `verify=True`。
       - `proxy.mode == "corporate_explicit"`：
         1. 若 `proxy.proxy_hosts_locked_empty` 为 `True`、或 `proxy_url` 为空、或 `allowed_proxy_hosts` 为空、或代理 `host` 不在 `allowed_proxy_hosts` 内 → 立即 fail-closed 抛出 `NETWORK_POLICY_VIOLATION`。
         2. 方案与代理 DNS 校验：
            - 若 `proxy_scheme == "http"`：仅当 `not require_tls_proxy and allow_loopback_http_proxy` 时允许，且 `self.dns_resolver(proxy_host, proxy_port)` 返回的全部 IP 必须均为回环地址（否则 `NETWORK_POLICY_VIOLATION`）；
            - 若 `proxy_scheme == "https"`：`self.dns_resolver(proxy_host, proxy_port)` 返回的全部 IP 禁止 `unspecified`/`link_local`/`multicast`/`reserved`，且除非 `allow_loopback_http_proxy=True` 否则拒绝回环 IP（允许企业内网 RFC1918 或公网 IP）。
         3. **目标域名 DNS 语义（闭环 P1-1）**：在 `corporate_explicit` 模式下，外部域名由企业代理负责解析（适配无直连公网 DNS 的企业内网），网关对目标 `destination.host` 强制校验：若其为 IP 字面量则必须通过 `_validate_address(..., APPROVED_CLOUD)`（拒绝内网/回环/链路本地 IP 字面量）；若为域名则仍强制通过 `ApprovedDestination` 白名单、`require_tls`、`allowed_models`、`allowed_purposes` 与凭证精确绑定。
         4. **自定义 CA 证书与 `httpx.Proxy(ssl_context=ctx)`（闭环 P1-1）**：
            - 若配置 `ca_bundle_path`：单次 `O_NOFOLLOW` 校验其存在、非符号链接、常规可读文件，构造 `ssl_context = ssl.create_default_context(cafile=str(ca_path))`（失败则 fail-closed `NETWORK_POLICY_VIOLATION`）；**严禁任何路径使用 `verify=False`**。
            - 构造真实 `httpx` 传输时，必须显式使用 **`httpx.Proxy(url=canonical_proxy_url, ssl_context=ssl_context)`** 并传入 **`httpx.HTTPTransport(verify=ssl_context_or_True, proxy=proxy_obj, trust_env=False)`**（异步对应 `httpx.AsyncHTTPTransport(...)`），确保与 HTTPS 代理自身握手及目标站点 TLS 握手同时受 `ca_bundle_path` 保护且绝对关闭 `trust_env`。
   - **按目的地信任级别分池路由（闭环 P1-1）**：
     - `authorize_request()` 与 `probe()` **无条件**调用 `_resolve_proxy_spec(destination)`（确保注入 `MockTransport` 的单测同样完整执行代理策略/DNS/CA 校验！）。
     - 当未注入外部 `inner_transport` 时，`PrivacyGuardedTransport` / `PrivacyGuardedAsyncTransport` 维护惰性创建并在 `close()`/`aclose()` 中统一回收的直连池（`proxy=None, trust_env=False`）与企业代理池（`proxy=httpx.Proxy(...), trust_env=False`），根据本次 `destination.trust_class` 自动路由：`LOCAL_TRUSTED_RUNTIME` 恒走直连池，`APPROVED_CLOUD` 在 `corporate_explicit` 下走代理池；`probe()` 同步走同一路由逻辑。

---

## 3. Track 4B — UI/CLI Complete Experience, Deferred P3 P2 Hardening, Packaging & Release

### 3.1 CLI 完整体验 (`src/video_scribe/cli.py` + `src/video_scribe/cli_privacy.py` · 闭环 P1-4 / P2-2)

1. **`--watermark-attenuation off|auto|on` 全命令透出**：
   - `resolve_cli_privacy_config(..., watermark_attenuation: str | None = None)`：校验值域 `{"off", "auto", "on"}`（非法值抛 `ValueError`）；当传入非 `None` 值时激活 Privacy Shield fail-closed 默认值（ADR-03），按单调序应用并经 `tighten_with_org_policy` 防降级组织锁定的 `watermark_attenuation`。
   - 在 `cli.py` 中为 `extract`、`extract-images`、`resume`、`revise`、`batch-extract`、`import-batches` 全部增加 `--watermark-attenuation` 选项；同步更新 `cli.py` 所有激活判断（纳入 `watermark_attenuation is not None`）并捕获 `ValueError` 返回退出码 `EXIT_CONFIG_ERROR (2)`。
   - 在 `cli_privacy.py:prepare` 增加 `--watermark-attenuation` 选项。
2. **新增 `privacy` 子命令**：
   - `video-scribe privacy cleanup [--job-id <id>] [--work-root <dir>] [--zone z0|z1|all] [--dry-run] [--force] [--policy <yaml>] [--json]`
   - `video-scribe privacy audit-export --job-id <id> [--work-root <dir>] [--format json|md] [--output <path>] [--json]`
     - `--output` 路径安全守卫（**闭环 P2-2**）：拒绝写入符号链接（或父目录含符号链接逃逸）及拒绝写入 `<work_root>/<job_id>/` 内部（防止污染任务受限目录），采用原子写盘。
3. **增强 `privacy policy` 与 `privacy status`**：
   - `privacy policy` 输出包含 `org_policy_locked`, `org_policy_locked_failure`, `org_policy_source`, `org_policy_sha256`, `org_locked_watermark_attenuation`, `watermark_attenuation`, `proxy`（无密摘要）与 `retention`。
   - `privacy status` 输出每条授权的 `effective_status` (`active|expired|revoked`) 与 `remaining_ttl_sec`。

### 3.2 Web Studio Privacy Center 完整中/EN 双语与 P3.1/P4 交互（闭环 P1-4）

1. **后端路由与模块预算（严守 M2 红线）**：
   - 新增 **`src/video_scribe/web/privacy_governance_views.py`** 承载 `get_org_policy_payload_fields`、`export_job_privacy_audit_payload`、`cleanup_job_privacy_payload`、`cleanup_work_root_privacy_payload` 与 `get_active_studio_job_ids(owner)`（通过 `getattr(owner, "_job_manager", None)` 读取当前运行中的任务 ID，**对 `web/job_manager.py` 零行改动**！）。
   - `web/routes_privacy.py`：
     - 在 `_PATH_RE` 匹配之前显式处理 `POST /api/privacy/retention/cleanup`；
     - 在 `/api/jobs/{id}/privacy/...` 下新增 `GET .../audit-export?format=json|md`（`Cache-Control: no-store`，Markdown 模式带 `Content-Disposition: attachment`）与 `POST .../cleanup`；
     - 所有治理/留存接口均经既有 `SecureLoopbackRequestHandler` 的 `X-VS-Token` + `Host`/`Origin` 校验。
   - `GET /api/privacy/policy` 完整字段：
     - `org_policy_locked: bool`（反映真实活跃组织锁，无论合法或 fail-closed）
     - `org_policy_locked_failure: bool`
     - `org_policy_source: str`
     - `org_policy_sha256: str | None`
     - `org_policy_fingerprint: str | None`
     - `org_locked_watermark_attenuation: Literal["off", "auto", "on"] | None`（**闭环 P1-4**：前端据此精准禁用低于组织锁定下界的档位）
     - `watermark_attenuation: Literal["off", "auto", "on"]`
     - `proxy: dict[str, Any]`（仅含 `mode`, `require_tls_proxy`, `allow_loopback_http_proxy`, `allowed_proxy_hosts`, `has_ca_bundle`，**绝不返回 `ca_bundle_path` 或代理凭证**）
     - `retention: dict[str, Any]`
   - **HTTP 策略覆写共享安全白名单（闭环 P1-4 & R2 P1/P2）**：
     - 在 `web/privacy_governance_views.py` 定义唯一共享校验函数 `sanitize_http_privacy_overrides(raw: Mapping[str, Any]) -> dict[str, Any]`，**同时接入 `web/privacy_views.py:prepare_job_privacy()` 与 `web/job_execution.py:build_job_config()`**（封堵 `POST /api/jobs` 的 `privacy_policy` 平行注入面）：
       1. 优先检查顶层或 `semantic` 内是否含 `logo_template_paths`，命中时保持既有精确报错文案 `ValueError("policy_overrides may not change logo_template_paths")`（100% 兼容既有 P2 回归测试）；
       2. 严禁 `proxy`、`approved_destinations`、`org_policy_locked_failure`、`allow_original_upload`、`allow_raw_audio_upload`、`allow_external_tools`、`allow_unapproved_destinations` 及任何未列入安全白名单的特权字段；
       3. 仅允许安全白名单顶层字段：`{"enabled", "mode", "watermark_attenuation", "default_decision", "checks", "semantic", "pseudonymization", "projection", "audit", "retention"}`（其中 `enabled` 仅支持单调 `OR` 不可降级；`semantic` 内禁止 `logo_template_paths`）。
   - **Compose 作业提交防误触 ADR-03（闭环 P1-4）**：
     - `web/job_models.py` 仅增加 ≤ 3 行透传 `watermark_attenuation`（确保严格 `≤ 900L`）；
     - `studio.html` Compose 表单**仅在用户选择了非 `"off"` 档位，或当前隐私模式已启用时**才在 `POST /api/jobs` 请求体中附带 `watermark_attenuation`，保证默认旧工作流（`privacy.enabled: false` + `watermark_attenuation: "off"`）绝不被意外切入 `strict` 模式。

2. **`studio.html` 完整双语与 P3.1/P4 功能补齐**：
   - 彻底消除 Privacy Center 内所有硬编码英文（`privacyModeLabel`、Topbar 胶囊、`Org-Lock` 徽章、Severity 下拉选项、Role/Classification 标签、按钮文案），在 `applyLocale()` 中同步刷新 `applyPrivacyPolicy(state.privacyPolicy)` 与已打开的 Privacy Review Modal。
   - 在 Compose Privacy Shield 卡片与 Privacy Review Modal 透出 **`watermark_attenuation`（`off | auto | on`）**选择器，依据 `org_locked_watermark_attenuation` 禁用低于组织锁定下界的选项并显示双语锁定提示；同时展示组织锁来源、代理模式与 Z0/Z1 留存天数摘要。
   - 在 Privacy Review Modal 右侧面板新增：
     - **视图与恢复状态区**：展示 `privacy_view`（`sanitized` / `local_full`、`shareable_external`、`mapping_scope`、`restored`）；
     - **留存与清理控制区**：支持「模拟清理（Dry-run）」、「清理 Z1 缓存」、「清理 Z0 与映射」按钮，实时反馈清理统计与 PR-020 删除边界提示；
     - **无密审计摘要导出区**：「导出审计 JSON」与「导出审计 Markdown」按钮（走 `X-VS-Token` 认证 `Blob` 下载）；
     - 授权列表展示 `active` / `expired` / `revoked` 双语状态徽章与剩余有效期。
   - 保持 `test_phase13_studio_v3_ui.py` 全部约束（0 外链 URL、0 `innerHTML`/`outerHTML`/`eval(`、100% `I18N.zh` ↔ `I18N.en` 精确键对等、无头浏览器 0 JS 错误）。

### 3.3 吸收 P3 Code R2 留档的 2 项非阻塞 P2 加固（闭环 P2-1）

1. `src/video_scribe/privacy/pseudonymizer.py`（`_scan_text_anomalies`）：在 `normalized != text` 分支中：
   - 对 `_ESCAPE_PREFIX_RE.finditer(normalized)` 使用 `norm_view.map_span(...)` 校验原文切片；
   - **同时对 `_VALID_ESCAPE_RE.finditer(normalized)` 使用 `norm_view.map_span(m.start(), m.end())` 验证 `text[orig_start:orig_end] == m.group(0)`**，彻底拦截藏于 `[[VS_ESC:\u200bESC]]` 负载内部的 `Cf`/NFKC 混淆攻击（闭环 P2-1）。
2. `src/video_scribe/privacy/adapters/docx.py` & `pptx.py`：读取 `word/document.xml` 与 `ppt/presentation.xml` 时采用 `name_map` 大小写无关查找。

### 3.4 离线打包、Docker `--network=none` 与发布文档收口（Neon 主导 · 闭环 P2-2）

1. **`packaging/video_scribe_studio.spec`**：
   - 补齐 `video_scribe.privacy.watermark_cleaner`、`video_scribe.privacy.ocr_adapter`、`video_scribe.privacy.governance`、`video_scribe.privacy.retention`、`video_scribe.web.privacy_governance_views`；确保全部 `privacy.*`、`web.routes_privacy`、`web.privacy_views`、`web.privacy_review_helpers`、`cli_privacy`、`export.privacy_export`、`export.report_privacy` 与 `config/privacy_default.yaml` 均已声明。
   - 新增自动化单测（`tests/unit/test_privacy_packaging_p4.py`）静态校验 `src/video_scribe/privacy/**/*.py` 与全部 Privacy Web/CLI/Export 模块及 `config/privacy_default.yaml` 100% 覆盖于 `video_scribe_studio.spec`。
   - 执行真实 Windows PyInstaller 便携包打包与离线冒烟验证（隔离构建环境，不污染 `pyproject.toml` 核心依赖，验收后清理临时 `build/` 与 `dist/`）。
2. **`Dockerfile` 与 `--network=none` 离线冒烟**：
   - `Dockerfile` 升级安装 `".[heic,privacy,docs]"`（100% Apache-2.0/MIT/BSD，0 AGPL）；非可编辑安装下策略文件位于 `/app/config/privacy_default.yaml`，冒烟与文档显式验证非 root 用户 `scribe` 对 `/app/config/privacy_default.yaml` 的只读权限（闭环 P2-2）。
   - 执行 `docker build` 与 `docker run --rm --network=none ...` 离线冒烟（验证 `video-scribe privacy policy --json`、`video-scribe privacy scan --policy /app/config/privacy_default.yaml`、`video-scribe benchmark --json` 离线零外发；若宿主机 Docker Daemon 未运行，先尝试启动或如实记录环境状态，严禁伪造结果）。
3. **发布文档与 PR-020 声明**：
   - 更新 `README.md`、`README.zh-CN.md`（Privacy Shield 完整说明、`--watermark-attenuation`、企业锁定/留存/代理信任、Docker `--network=none` 离线部署、显式 **PR-020 安全边界与局限声明**）。
   - 更新 `CHANGELOG.md`、`docs/roadmap.md`、`docs/architecture/00-current-system-map.md`。
   - 产出最终关闭报告 `docs/architecture/28-privacy-shield-p4-closure-report.md`（含 PR-001..PR-020 & T01..T30 完整追溯核验、全部门禁实测、3+1 任务台账与 Hydrogen 最终冷上下文 `APPROVE` 记录）。

---

## 4. 3+1 Multi-Agent Execution Plan & File Ownership Whitelist（已补全 P0-2 遗漏路径）

| 轨道 | 执行角色 | 专属写权限路径白名单 | 独立审查 / 验证 |
| :--- | :--- | :--- | :--- |
| **Stage 0 · 契约锁定** | **Neon** (`gemini-4-neon` · `high`) | `docs/architecture/27-privacy-shield-p4-contract.md` | **Hydrogen** 独立冷上下文复审签发 `APPROVE` |
| **Track 4A · 企业治理、留存、代理与审计** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `src/video_scribe/config.py`, `config/privacy_default.yaml`, `src/video_scribe/state/store.py`, `src/video_scribe/privacy/governance.py`, `src/video_scribe/privacy/retention.py`, `src/video_scribe/privacy/audit.py`, `src/video_scribe/privacy/policy.py`, `src/video_scribe/privacy/gateway.py`, `src/video_scribe/privacy/pseudonymizer.py`, `src/video_scribe/privacy/adapters/docx.py`, `src/video_scribe/privacy/adapters/pptx.py`, `src/video_scribe/privacy/__init__.py`, `src/video_scribe/mcp/server.py`, `tests/unit/test_privacy_governance_p4.py`, `tests/unit/test_privacy_retention_p4.py`, `tests/unit/test_privacy_proxy_p4.py` | **Hydrogen** 独立冷上下文红队终审 + Neon 集成验真 |
| **Track 4B · CLI、Web Studio 双语与端到端/对抗测试** | **DeepSeek** (`opencode-go/deepseek-v4.1-flash`) | `src/video_scribe/cli.py`, `src/video_scribe/cli_privacy.py`, `src/video_scribe/web/routes_config.py`, `src/video_scribe/web/routes_privacy.py`, `src/video_scribe/web/privacy_views.py`, `src/video_scribe/web/privacy_review_helpers.py`, `src/video_scribe/web/privacy_governance_views.py`, `src/video_scribe/web/job_models.py`（≤3 行最小透传，严格 `≤900L`）, `src/video_scribe/web/job_execution.py`, `src/video_scribe/web/templates/studio.html`, `tests/unit/test_privacy_ui_cli_p4.py`, `tests/integration/test_privacy_p4_e2e.py`, `tests/adversarial/test_privacy_p4_adversarial.py` | **Hydrogen** 独立冷上下文红队终审 + Neon 视觉与无头浏览器核验（严禁修改 `web/job_manager.py`、`web/server.py`） |
| **Track 4C · 打包、Docker、文档与收口** | **Neon** (`gemini-4-neon` · `high`) | `packaging/video_scribe_studio.spec`, `Dockerfile`, `tests/unit/test_privacy_packaging_p4.py`, `README.md`, `README.zh-CN.md`, `CHANGELOG.md`, `docs/roadmap.md`, `docs/architecture/00-current-system-map.md`, `docs/architecture/28-privacy-shield-p4-closure-report.md` | **Hydrogen** 独立冷上下文最终全量安全终审 → 人工确认后方可 `git push` |

> **并行安全约定**：Track 4A 与 Track 4B 白名单严格互不相交；按「Stage 0 锁契约 → Track 4A 落地并自验 → Track 4B 落地并跑全量 E2E/对抗测试 → Track 4C 打包/Docker/文档 → Hydrogen 独立冷上下文终审」推进，杜绝接口漂移与并发合并冲突。

---

## 5. Quantitative Acceptance Criteria (P4 Exit Gate / DoD)

1. **企业治理（PR-014）**：
   - Windows `SHGetFolderPathW(CSIDL_COMMON_APPDATA)` 防 `PROGRAMDATA` 欺骗、系统级只读路径 `lexists` + 父目录非 symlink/重解析点 + 单 FD `O_NOFOLLOW` 防 TOCTOU、POSIX 全局可写拒绝、`VIDEO_SCRIBE_ORG_POLICY_SHA256` 完整性钉扎、运行期 `PrivacyGateway` 防降级复验、Web Studio `build_job_config` / `routes_config` / `mcp/server.py` 全入口闭环、以及 `get_effective_privacy_policy_payload()` `org_policy_locked` 修正 100% 通过。
2. **留存与安全删除（RT-06）**：
   - `dry_run=True` 零建库/零迁移、跳过 `_uploads` 并覆盖合集 `items/*`、Z0（含 `mappings.enc` 及全部 RT-06 资产）与 Z1（严格限 `privacy/candidates/`）按窗口过期清理、64 KiB O(1) 零字节覆写、符号链接不跟删、原始输入 0 修改、`active_job_ids`（含父合集）保护、无 `privacy_jobs` 行零 FK 错、`keep_audit_events=True/False` 精确语义 100% 通过。
3. **授权撤销/过期与无密审计导出（PR-013 / PR-019）**：
   - SQLite v6 迁移兼容旧 v1..v5 DB；撤销同步更新列与 `payload_json` 并精确作废待决批准；Python `_parse_utc` 精确过期比较（含 `Z`/微秒/非 UTC 偏移）+ `EXPIRE` 审计；JSON/Markdown 审计导出含 0 canary / 0 密钥 / 0 原始本机路径（含盘符正反斜杠/UNC/`file://`/POSIX 根路径）且含 PR-020 声明；`cli privacy audit-export --output` 拒绝符号链接与任务目录内路径。
4. **本地/企业代理信任边界（ADR-10）**：
   - `trust_env=False` 不可修改；`tighten_with_org_policy` 严格幂等且满足企业锁定 `corporate_explicit` 可达 + `allowed_proxy_hosts` 组织上界；`proxy_url` 仅限 `http`/`https` 且正确括号化 IPv6；`httpx.Proxy(ssl_context=ctx)` 自定义 CA 校验（禁 `verify=False`）；`LOCAL_TRUSTED_RUNTIME` 按目标分池直连回环、`offline` 0 请求。
5. **CLI & Web Studio 完整双语体验（PR-020）**：
   - `--watermark-attenuation off|auto|on` 在 CLI 与 Studio UI 全链路生效且不可降级组织锁（Compose 默认不误触 ADR-03，`policy_overrides` 实施安全白名单）；`studio.html` 0 外链 URL、0 `innerHTML`、100% `zh`/`en` 键对等、无头浏览器 0 JS 错误；M2 行数红线全部达标。
6. **打包与离线验收（PR-018）**：
   - `packaging/video_scribe_studio.spec` 覆盖 100% Privacy 模块并完成 Windows PyInstaller 便携包冒烟；`Dockerfile` 零 AGPL 并验收 `--network=none` 全离线冒烟（含 `/app/config/privacy_default.yaml` 非 root 可读性验证）。
7. **全量质量门禁与红队终审**：
   - `ruff check src tests packaging` 0 错误；
   - `mypy` 4 矩阵（`win32`/`linux` × `3.11`/`3.12`）0 错误；
   - 全量 `pytest`（含 45+ AST 外发/AGPL 守卫 + M2 行数红线 + 新增 P4 单测/集成/对抗测试）全绿；
   - 8/8 合成基准（含 `privacy_pii_video` & `privacy_protected_photo`）全绿；
   - PR-001..PR-020 与 T01..T30 逐项核验 100% 闭环；
   - 独立冷上下文 **Hydrogen** 最终代码红队审查签发 **`APPROVE (0 P0 / 0 P1)`**；
   - 完成本地提交，**在 `git push origin main` 与发版前等待维护者明确人工确认**。
