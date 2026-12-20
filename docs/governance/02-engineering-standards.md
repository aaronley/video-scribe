# 02 · 工程标准与验收清单（已由 v2.0 通用规范与 AGENTS.md 替代）

> **文档状态**：**Superseded / Historical Archive** — 本 Phase 1 历史验收清单已废止。当前统一上位开发与交付准则及项目技术底线请见 [docs/UNIVERSAL_DEVELOPMENT_STANDARD.md](../UNIVERSAL_DEVELOPMENT_STANDARD.md) 与 [AGENTS.md](../../AGENTS.md)。

---

## 1. Python 与 Git 工程基线

1. **Python 3.12 + `uv`**：统一使用 `pyproject.toml` 管理依赖，所有静态检查与测试通过 `uv run ruff check` 与 `uv run pytest` 执行。
2. **Pydantic v2 类型安全**：跨模块数据一律使用 `src/video_scribe/schemas/` 中的 Pydantic 模型；纯计算逻辑与 FFmpeg/网络/文件系统 I/O 解耦。
3. **Windows 优先兼容**：所有子进程（FFmpeg、FFprobe、Pandoc）使用列表参数（`shell=False`）、显式 `utf-8` 编码、安全关闭管道防止死锁；路径操作统一使用 `pathlib.Path`。
4. **严禁提交敏感与大文件**：真实 `.env`、API 密钥及原始录屏视频（`.mp4/.mkv`）永久禁止入库；测试视频一律由 `tests/fixtures/synthetic_video.py` 确定性实时生成至临时目录。

---

## 2. 三层测试体系

- `tests/unit/`：算法、Schema、状态库、Prompt 构造、导出器单元测试（无网络、毫秒级运行）。
- `tests/adversarial/`：异构 Agent 编写的极端边界与对抗测试（全白/全黑视频、剧烈光标抖动、粘性导航栏、高速运动模糊、回滚再下滚、跨屏断裂表格/代码块、损坏 JSON 响应重试）。
- `tests/integration/`：基于合成翻页/滚动/混合录屏与 Mock VLM 的完整端到端提取、断点续传幂等性、峰值内存及 Markdown/Word 导出验证。

---

## 3. Phase 1 模块验收完成定义（DoD）

- [ ] 严格对齐 `src/video_scribe/schemas/` 与 `docs/architecture/02-ir-schema-contract.md` 冻结签名
- [ ] `uv run ruff check src tests` 零告警，`uv run pytest tests/unit tests/adversarial tests/integration -v` 全绿
- [ ] 完成跨角色独立审查（DeepSeek 代码过 Hydrogen 红队审查；Hydrogen 算法过 DeepSeek 对抗测试）
- [ ] CLI `inspect` / `extract` / `resume` / `export` 在合成翻页与滚动录屏上实测跑通，Pandoc `.docx` 与 `python-docx` 兜底均产出合法可读文档
