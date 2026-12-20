# AGENTS.md — Video-Scribe 项目执行准则与技术约束

> 本文件适用于所有在 `video-scribe` 仓库内工作的 AI Agent（不限模型或运行时）。通用开发、思考、设计、验证、审计与治理方式统一遵循《[GPT 通用项目卓越开发与交付规范 v2.0](docs/UNIVERSAL_DEVELOPMENT_STANDARD.md)》（文中“GPT”泛指实际承担任务的 AI 模型或 Agent）。

---

## 1. 上位开发与交付规范（v2.0）

本项目采用《[GPT 通用项目卓越开发与交付规范 v2.0](docs/UNIVERSAL_DEVELOPMENT_STANDARD.md)》作为默认上位执行准则。所有参与规划、研究、设计、实施、创作、验证、审计及协调的 AI Agent 必须读取并遵循本规范。

目标是充分发挥深度推理、科学严谨性、系统思维、架构设计、批判性分析、知识综合及创新能力，真实提升核心交付物质量、项目整体质量和长期价值，而不是单纯追求速度或减少文档。

思考与设计深度由问题实际需要决定；积极开展必要的理论推导、研究、探索、技术设计、实质审计和质量验证。区分有价值的知识与成果文档和低价值流程性文档。在授权范围内自主完成完整闭环，优先解决共同根因，按风险采用最小充分治理，不以流程完成替代真实成果，不陷入碎片化整改、过度工程和无效审计循环。

不得以提高效率为由降低必要质量标准、弱化安全、隐瞒失败或扩大授权。下方项目专用技术、安全和验收约束继续有效；存在实质冲突时明确说明并请求必要裁决。

---

## 2. 项目定位

**Video-Scribe** — *High-Fidelity Structured Document Extraction from Arbitrary-Duration Screen Recordings*。
面向任意时长录屏与文档照片序列的高保真结构化文档提取工具，核心目标为：**流式 O(1) 内存扫描、精确去重与跨页缝合、排版高保真（标题/表格/代码/LaTeX/图表）、可回溯来源与断点可恢复性**。

---

## 3. 不可违背的项目技术、安全与授权底线

以下约束属于项目产品与安全合同，不因治理精简而削弱：

1. **核心契约与类型基线**：跨模块数据结构以 `src/video_scribe/schemas/`（Pydantic v2 JSON IR）为单一事实源；改动跨模块契约时同步核验所有下游消费者与静态检查（`uv run ruff check src tests packaging`、`uv run mypy`、`uv run pytest`）。
2. **流式 O(1) 内存与原子缓存不变量**：
   - 视频扫描阶段必须采用 FFmpeg 流式管道逐帧处理，严禁将整段视频帧一次性载入内存或无差别全分辨率落盘。
   - 凡消耗外部 VLM/LLM API 额度的批处理阶段，必须以原子事务落盘缓存至 SQLite，保证中断重启后零重复调用；同一 `work/<job_id>` 的变更操作须遵守跨进程 `.job.lock` 互斥。
3. **统一外发与隐私安全边界**：
   - 全仓所有 `httpx` 出站调用必须经由 `src/video_scribe/privacy/gateway.py`（通过 `test_privacy_egress_static_guard.py` 静态 AST 守卫）；严禁引入 AGPL 依赖（如 `PyMuPDF`/`fitz`）。
   - 严禁在代码、配置文件、日志、MCP 客户端配置或测试快照中写入或打印真实 API Key；遵守 `PR-020` 诚实边界，不宣称绝对匿名、通用隐式水印去除或企业级 IdP。
4. **领域必检项**：
   - **长视频与跨平台安全**：FFmpeg/Pandoc/Chromium 子进程采用列表参数（`shell=False`）、显式 `utf-8` 编码与 `stderr` 排空防死锁，兼容 Windows 路径、符号链接/NTFS Junction 与 VFR 时间戳。
   - **视口与噪声鲁棒性**：静态任务栏/导航栏/滚动条不污染差异得分，光标与时钟跳动不误触关键帧。
   - **跨边界结构与图表保真**：跨屏断裂的段落、表格、代码块与 `$$...$$` 公式须无缝合并；`bbox_norm` 严格裁剪 `[0, 1]`，Mermaid 校验失败自动降级保留高清裁剪图。
5. **高风险变更独立复核**：涉及核心安全网关、隐私隔离、加密密钥存储、不可逆数据迁移或重大架构裁决的改动，须具备真实独立性审查或对抗验证，不以自审冒充独立审计。
6. **人工确认门禁**：
   - **远端推送门禁**：严禁未经用户明确确认执行 `git push`（含新建/更新远端分支、打 Tag 或覆盖远端历史）。须先完成本地提交与验证，汇报提交哈希、变更清单与实测结果，获批后再推送。
   - **外部费用与破坏性操作**：真实云端大规模 API 消耗、破坏性契约变更、依赖/发布策略变更须先获维护者明确确认。

---

## 4. 本地 XERJ 检索与记忆工作流

本仓库已接入本地 `xerj` MCP：
- 项目索引前缀：`--prefix video-scribe`；数据/模型/语料库统一位于 `E:\Tools\xerj\`（**严禁将任何 XERJ 数据存储在 `C:\`**）。
- 查符号定义与跨文件检索时优先使用 `xerj_def` / `xerj_search` / `xerj_code_search`；重大代码变更后可执行：
  ```powershell
  xerj autoindex "<REPO_ROOT>" --prefix video-scribe --yes --disable-feedback
  ```

---

## 5. 核心参考索引

- **通用开发与交付规范（上位准则）**：[docs/UNIVERSAL_DEVELOPMENT_STANDARD.md](docs/UNIVERSAL_DEVELOPMENT_STANDARD.md)
- **当前系统架构全景（新会话首读）**：[docs/architecture/00-current-system-map.md](docs/architecture/00-current-system-map.md)
- 核心流水线与算法基线：[docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md)
- IR Schema 与接口契约：[docs/architecture/02-ir-schema-contract.md](docs/architecture/02-ir-schema-contract.md)
- 长期可维护性审计基线：[docs/governance/03-maintainability-audit-v0.4.0.md](docs/governance/03-maintainability-audit-v0.4.0.md)
