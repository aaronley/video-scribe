# Video-Scribe

> **从任意时长录屏与文档拍照中提取高保真结构化文档**

[![CI](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/video-scribe.svg)](https://pypi.org/project/video-scribe/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB.svg)](#安装与环境准备)

[English](README.md) | **简体中文**

**Video-Scribe** 面向任意时长的文档录屏（MP4 / MKV / MOV / WebM）、有序照片/截图合集以及混合素材目录，导出高保真 **Markdown**、**Word (`.docx`)**、结构化 **JSON IR** 与可交互的离线抽检报告。两阶段流式流水线保持内存恒定，任意中断均可续跑且不重复消耗 VLM 额度，并自动缝合跨页断裂的结构。

![Video-Scribe 端到端演示](docs/assets/demo_walkthrough.gif)

## 核心能力

- **O(1) 内存与断点续传**：FFmpeg 关键帧流式扫描、按需全分辨率抓帧与 SQLite 原子缓存，数小时录屏在恒定内存下完成，中断重启零重复 VLM 调用。
- **录屏与拍照双输入引擎**：录屏自动区分翻页（PPT / PDF）与滚动（长网页 / 文档）模式并抑制粘性导航栏与光标噪点；照片合集支持自然/EXIF 排序、连拍去重、防误裁透视纠偏与屏摄增强。
- **复杂排版高保真还原**：多级标题、跨页长表缝合为单块、带语法标注的代码块、LaTeX 公式与归一化 bbox 图表裁剪；Word 导出经 Pandoc 生成原生可编辑 OMML 公式，并将 Mermaid 图表以高清 PNG 嵌入。
- **离线抽检报告**：零 VLM 生成 `inspection_report.html`，中英双语界面、接缝与风险筛选、离线 Mermaid 对照与就地批注；`report --serve` 实时写回审阅结果，`revise` 按块定向修订并级联重导出。
- **批量合集与讲师旁注**：`batch-extract` 将混合视频与照片子目录合并为一本带统一目录的文档，并把字幕（`.srt` / `.vtt` / Whisper JSON）或 ASR 转写按时间戳挂载为讲师脚注。
- **云端、本地 VLM 与纯离线 Sidecar 通用**：兼容任意 OpenAI 协议端点，内置 `openai_compatible`、`ollama`、`lmstudio`、`vllm`、`llama_cpp` 与 `sidecar`（PaddleOCR-VL / MinerU 离线 HTTP 适配）预设，并提供 `check-vlm` 探针与零命令行本地 Web Studio（`video-scribe ui`）。

![Video-Scribe 流水线前后对比](docs/assets/showcase_pipeline_comparison.png)

## 交互式离线抽检报告

![离线抽检报告](docs/assets/showcase_inspection_report.png)

单一自包含 HTML 文件——左侧关键帧胶片条、逐块来源追溯、接缝自愈与低置信度标记，并在原位展示已渲染的 Mermaid 图表。

## 安装与环境准备

- **必需**：Python 3.11–3.12（`pip` 或 [`uv`](https://docs.astral.sh/uv/)）
- **按需可选**：
  - `ffmpeg` / `ffprobe` — 处理视频录屏与音频提取时必需
  - `pandoc` — 导出带原生可编辑 OMML 公式的 `.docx` 时推荐（缺失时回退 `python-docx`）
  - 本机 Chromium / Edge / Chrome — 将 Mermaid 图表渲染进 `.docx`（缺失时回退原图裁剪或源码）

```bash
# 从 PyPI 安装（或通过 uvx 直接免安装运行）
pip install video-scribe
# 或: uv tool install video-scribe   |   uvx video-scribe --help

# 或从源码安装（开发模式）
git clone https://github.com/aaronley/video-scribe.git && cd video-scribe
uv sync --extra dev
cp .env.example .env   # Windows PowerShell 可用: copy .env.example .env
# 随后填写 VIDEO_SCRIBE_VLM_BASE_URL / VIDEO_SCRIBE_VLM_API_KEY / VIDEO_SCRIBE_VLM_MODEL
```

## 快速开始

### 1. 录屏视频提取

```bash
# 预检（元数据、自动 ROI 与 Token 预估，零 VLM 消耗）
uv run video-scribe inspect demo.mp4 --roi-preview roi.png

# 一键提取为 Markdown + Word（自动识别翻页/滚动模式）
uv run video-scribe extract demo.mp4 -o output/demo

# 断点续跑，或离线零成本重新导出
uv run video-scribe resume --work-dir work/<job_id>
uv run video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f md -f docx -f json
```

### 2. 有序照片 / 截图合集

```bash
# 端到端（连拍去重 + 安全透视纠偏 + 屏摄增强）
uv run video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto

# 或离线两段式：零 VLM 扫描，再导入外部识别结果
uv run video-scribe scan-images photos/ --job-id doc_01 --dedup-burst --dewarp auto
uv run video-scribe import-batches work/doc_01/recognized_batches doc_01 -o output/doc_01
```

### 3. 混合目录批量合并

```bash
# 混合目录按章节顺序合并、生成统一目录，可选自动对齐字幕旁注
uv run video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto
```

### 4. 离线抽检与定向修订

```bash
# 生成离线报告；加 --serve 可实时写回审阅结果
uv run video-scribe report --work-dir work/<job_id> -o output/report --serve

# 由批注生成修订计划，再应用补丁或仅重跑被标记的块
uv run video-scribe revise --plan-only -r work/<job_id>/review.json --work-dir work/<job_id>
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id>
uv run video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>
```

## 常用能力速查

完整参数：`uv run video-scribe <command> --help`。

| 场景 | 关键命令 / 参数 | 说明 |
| :--- | :--- | :--- |
| 一键双击开启 Studio | `Video-Scribe-Studio-win64.zip` / `launch-studio.bat` / `install-shortcut --data-root E:\VideoScribeData` | Releases 免安装 Windows 便携包（内置 FFmpeg+Pandoc）、自选非 C 盘目录、双击脚本或桌面图标 |
| 小白零教程 Web Studio v3 | `video-scribe ui --data-root E:\VideoScribeData`（或 `docker compose up`） | 3 步极简引导：界面配模型与 15s 连通诊断、多盘符 C 盘保护、先扫后认选帧与 ROI 框选省额度、审阅回修闭环 |
| 多格式知识库导出 | `--format md -f docx -f pdf -f obsidian -f notion` | 离线高保真 PDF 直出、Obsidian 笔记包（frontmatter + 相对资产 ZIP）与 Notion 导入包 ZIP |
| 内置 MCP 与一键接入 | `video-scribe mcp install --client cursor --data-root E:\VideoScribeData` | 一键安全接入 Claude Desktop / Cursor / Windsurf / OpenCode（零密钥嵌入），支持 8 工具、Resources 与进度推送 |
| 本地 GPU VLM / 离线 Sidecar | `check-vlm --provider ollama\|sidecar` / `-c config/local_sidecar.yaml` | 支持 `ollama` / `lmstudio` / `vllm` / `llama_cpp` / `sidecar`（MinerU & PaddleOCR-VL），本机回环免填 Key |
| 离线两段式（视频） | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | 将关键帧扫描与外部 VLM / Agent 识别解耦 |
| 屏摄优化与纠偏 | `--enhance auto\|on\|off`、`--dewarp auto\|on\|off`、`--dedup-burst` | 仅对派生图表与通过安全门禁的翻拍页生效 |
| 图表导出控制 | `--diagram-mode hybrid\|crop\|mermaid`、`--no-render-mermaid`、`--mermaid-svg` | Word 内嵌原生 Mermaid PNG，Markdown 附带净化 SVG |
| 字幕 / ASR 旁注 | `batch-extract --subtitles auto` / `--asr-model whisper-1` | 匹配同名字幕或转写音频，缓存并按时间戳对齐 |
| 合成基准回归 | `uv run video-scribe benchmark --json` | 覆盖翻页、滚动、摩尔纹翻拍与复杂跨页长表，零 API 消耗 |

## 开发与测试

```bash
# 代码风格检查
uv run ruff check src tests

# 单元测试、对抗测试与集成测试
uv run pytest tests/unit tests/adversarial tests/integration
```

## 文档导航

- **路线图**：[docs/roadmap.md](docs/roadmap.md)
- **核心架构与契约**：
  - 流水线与算法规范：[docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md)
  - IR Schema 与接口契约：[docs/architecture/02-ir-schema-contract.md](docs/architecture/02-ir-schema-contract.md)
  - 离线审阅与修订闭环：[docs/architecture/03-revision-loop-contract.md](docs/architecture/03-revision-loop-contract.md)
  - Mermaid 离线渲染与 Word 样式：[docs/architecture/04-mermaid-export-contract.md](docs/architecture/04-mermaid-export-contract.md)
  - 屏摄增强规范：[docs/architecture/05-photo-enhancement-contract.md](docs/architecture/05-photo-enhancement-contract.md)
  - 本地 VLM 接入规范：[docs/architecture/06-local-vlm-contract.md](docs/architecture/06-local-vlm-contract.md)
  - 图像序列直出规范：[docs/architecture/07-image-sequence-contract.md](docs/architecture/07-image-sequence-contract.md)
  - 抽检报告实时写回：[docs/architecture/08-live-review-sync-contract.md](docs/architecture/08-live-review-sync-contract.md)
  - 连拍去重与防误裁纠偏：[docs/architecture/09-photo-quality-contract.md](docs/architecture/09-photo-quality-contract.md)
  - 复杂长表与公式校验：[docs/architecture/10-complex-document-contract.md](docs/architecture/10-complex-document-contract.md)
  - 多源批处理与字幕对齐：[docs/architecture/11-batch-collection-contract.md](docs/architecture/11-batch-collection-contract.md)
  - 轻量 Web Studio、HEIC/4K 批量抓帧与离线 Sidecar：[docs/architecture/12-phase11-evolution-contract.md](docs/architecture/12-phase11-evolution-contract.md)
  - MCP Server、Docker 全栈镜像与 Web Studio v2 回修闭环：[docs/architecture/13-phase12-mcp-docker-studio-contract.md](docs/architecture/13-phase12-mcp-docker-studio-contract.md)
  - Web Studio v3 零教程交互、PDF/Obsidian/Notion 导出、C 盘保护与 MCP 一键接入：[docs/architecture/14-phase13-studio-v3-export-mcp-contract.md](docs/architecture/14-phase13-studio-v3-export-mcp-contract.md)
- **协作与工程规范**：
  - 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
  - 安全策略：[SECURITY.md](SECURITY.md)
  - 变更日志：[CHANGELOG.md](CHANGELOG.md)
  - Agent 行为宪法：[AGENTS.md](AGENTS.md)
  - 3+1 多 Agent 协同手册：[docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
  - 工程标准与验收门禁：[docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)

## 许可证与作者

基于 [Apache-2.0 许可证](LICENSE) 发布 —— 由 **Aaron**（[github.com/aaronley](https://github.com/aaronley)）创建并维护。
