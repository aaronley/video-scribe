# 01 · 3+1 Agent 分工与协同操作手册（已由 v2.0 通用规范替代）

> **文档状态**：**Superseded / Historical Archive** — 本旧流程治理文档已废止，不再作为强制执行规则。当前统一上位开发与交付准则请直接阅读 [docs/UNIVERSAL_DEVELOPMENT_STANDARD.md](../UNIVERSAL_DEVELOPMENT_STANDARD.md) 与 [AGENTS.md](../../AGENTS.md)。本文件仅保留历史背景参考。

---

## 1. 长期固定 3+1 Agent 编组

配置单一事实源见：[config/agent-routing.yaml](../../config/agent-routing.yaml)。

- **Neon**（`antigravity` · `gemini-4-neon` · `thought_level: high`）：总控架构师 & 契约守护者 & 集成验收官。
- **Hydrogen**（`antigravity` · `gemini-4-hydrogen` · `thought_level: high`）：CV/缝合核心算法专家 & 独立冷上下文红队审查官。
- **DeepSeek**（`opencode` · `opencode-go/deepseek-v4.1-flash` · `variant: max`）：主力工程研发（FFmpeg/VLM/SQLite/Export/CLI）& 合成基准与异构对抗测试官。
- **Opus**（`antigravity` · `claude-opus-5-5` · `medium` / `high`，`escalation_or_explicit_only`）：单轮脱水首席顾问 & 前端视觉蓝图师。

### Opus 5 条防烧额度禁令
1. 禁止派发 `worktree` 多文件编码任务或 `uv`/`pytest`/`ruff` 调试循环；
2. 禁止在 Opus 会话中读图或调用 `html_preview`（视觉核验由 Neon 承担）；
3. 强制 Prompt 预脱水内联（关键切片直接贴入，不扫全仓、不跑终端、1–2 轮直出结论）；
4. 日常模块与报告维护权归属 DeepSeek / Neon；
5. 仅在熔断前疑难僵局、重大前端纯视觉原型、核心安全/发布 Diff 盲审或用户显式点名时触发。

---

## 2. 三种标准协同模式

- **模式 A（工程模块流水线）**：Neon 锁契约 → DeepSeek 主力实现与单测 → Hydrogen 全新上下文红队审查 → `≤ 30` 行非核心小改动由 Neon 直接收口并重跑测试，否则退回 DeepSeek 修复并新启 Hydrogen 复审。
- **模式 B（核心算法攻坚）**：Neon 锁契约与基准 → Hydrogen 实现 CV/缝合核心算法 → DeepSeek 独立编写异构对抗测试（极值/噪点/边界压测）→ Neon 验收入库。
- **模式 C（并行多轨推进）**：Neon 将互不相交的目录切片并行派发给 Hydrogen 与 DeepSeek（触及共享文件时必须 `isolation: "worktree"`，严格互不相交切片可使用 `isolation: "shared"` + 明确白名单），完成后交叉审查合入。

---

## 3. 调度铁律与防死锁熔断

1. **全新审查原则**：每轮 Review / Re-check 必须启动新的 `delegate_task`，不复用原实现子代理会话。
2. **零轮询异步等待**：派发异步子任务后等待系统回调，不轮询。
3. **自包含任务单**：任务单必须显式包含必读契约路径、允许修改白名单、必跑验收命令与交付格式。
4. **连续打回熔断**：同一任务在红队审查或测试门禁连续被打回 `≥ 2` 次，立即触发熔断并升级人类仲裁（必要时在第 1 次打回僵局后派发 Opus 单轮脱水会诊）。
