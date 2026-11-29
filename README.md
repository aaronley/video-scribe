# Video-Scribe

> **High-Fidelity Structured Document Extraction from Arbitrary-Duration Screen Recordings & Document Photos**

**Video-Scribe** 面向任意时长的本地文档录屏（MP4 / MKV / MOV / WebM）、手机翻拍/截图合集以及混合素材目录，通过 O(1) 内存流式抽帧、异步微批次 VLM 识别与跨页缝合拼接，导出高保真 **Markdown**、**Word (`.docx`)**、结构化 **JSON IR** 与可交互的离线抽检报告。

---

## 核心能力

- **长视频 O(1) 内存与断点续传**：两阶段 FFmpeg 流式扫描 + 按需全分辨率抓帧 + SQLite 原子缓存，支持任意时长录屏中断续跑且零重复消耗 VLM 额度。
- **录屏与拍照双输入引擎**：录屏自动识别翻页（PPT / PDF）与滚动（长网页 / 文档）模式并过滤边栏与光标噪点；照片合集支持自然/EXIF 排序、连拍模糊去重（`--dedup-burst`）、防误裁自动透视纠偏（`--dewarp auto`）与摩尔纹/阴影增强（`--enhance auto`）。
- **复杂排版高保真还原**：保留多级标题、跨页长表无缝合并、带语法标注的代码块、LaTeX 公式与静态校验；Word 导出优先通过 Pandoc 生成原生可编辑 OMML 公式，并支持将 Mermaid 图表离线栅格化为高清 PNG 嵌入 `.docx`。
- **交互式抽检与定向修订闭环**：零 VLM 生成离线 `inspection_report.html`（支持中英切换、接缝/风险筛选、离线 Mermaid 对照与就地批注），可通过 `report --serve` 自动同步审阅结果，再由 `revise` 按块精准修订并级联重导出。
- **混合目录批量汇总与讲师旁注**：`batch-extract` 支持混合视频与照片子目录一键合并为带统一目录（TOC）的整本手册，并可将视频字幕（`.srt` / `.vtt` / Whisper JSON）或音频 ASR 对齐挂载为讲师旁注。
- **云端与本地 VLM 通用**：兼容 OpenAI API 协议，内置 `openai_compatible`、`ollama`、`lmstudio`、`vllm`、`llama_cpp` 预设与 `check-vlm` 连通性探针。

---

## 安装与环境准备

- **必需**：Python 3.11–3.12、[`uv`](https://docs.astral.sh/uv/)
- **按需可选**：
  - `ffmpeg` / `ffprobe`：处理视频录屏与音频提取时必需
  - `pandoc`：导出带原生可编辑 OMML 公式的 `.docx` 时推荐安装（缺失时自动回退 `python-docx`）
  - 本机 Chromium / Edge / Chrome：将 Mermaid 图表原生渲染进 `.docx` 时使用（缺失时自动回退原图裁剪或源码）

```bash
uv sync --extra dev
cp .env.example .env   # Windows PowerShell 可用: copy .env.example .env
# 编辑 .env 填入 VIDEO_SCRIBE_VLM_BASE_URL / VIDEO_SCRIBE_VLM_API_KEY / VIDEO_SCRIBE_VLM_MODEL
```

---

## 快速开始

### 1. 录屏视频提取

```bash
# 预检视频（探测元数据、自动 ROI 与 Token 预估，零 VLM 消耗）
uv run video-scribe inspect demo.mp4 --roi-preview roi.png

# 一键提取为 Markdown + Word（自动适配翻页/滚动模式）
uv run video-scribe extract demo.mp4 -o output/demo

# 断点续跑或离线重新导出（零 VLM 消耗）
uv run video-scribe resume --work-dir work/<job_id>
uv run video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f md -f docx -f json
```

### 2. 拍照 / 截图合集提取

```bash
# 端到端提取有序照片目录（自动连拍去重 + 防误裁透视纠偏 + 屏摄增强）
uv run video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto

# 或离线两段式：零 VLM 扫描生成 batches_plan.json，再导入外部识别结果拼接导出
uv run video-scribe scan-images photos/ --job-id doc_01 --dedup-burst --dewarp auto
uv run video-scribe import-batches work/doc_01/recognized_batches doc_01 -o output/doc_01
```

### 3. 多视频 / 多图集批量合并

```bash
# 混合目录按章节顺序提取、生成统一目录与汇总抽检报告，可选自动对齐视频字幕旁注
uv run video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto
```

### 4. 离线抽检与定向修订

```bash
# 生成离线 HTML 抽检报告；加 --serve 可在本地浏览器实时写回 review.json
uv run video-scribe report --work-dir work/<job_id> -o output/report --serve

# 按审阅批注生成修订计划、原子应用人工/Agent 补丁或由 VLM 定向重修
uv run video-scribe revise --plan-only -r work/<job_id>/review.json --work-dir work/<job_id>
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id>
uv run video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>
```

---

## 常用能力速查

完整参数请执行 `uv run video-scribe <command> --help` 或查阅下方架构契约。

| 场景 | 关键命令 / 参数 | 说明 |
| :--- | :--- | :--- |
| 本地 GPU VLM | `check-vlm --provider ollama` / `extract -c config/local_ollama.yaml` | 支持 `ollama` / `lmstudio` / `vllm` / `llama_cpp`，本机回环地址免填 API Key |
| 离线两段式（视频） | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | 将关键帧扫描与外部 VLM / Agent 识别解耦 |
| 屏摄优化与纠偏 | `--enhance auto\|on\|off`、`--dewarp auto\|on\|off`、`--dedup-burst` | 仅对派生图表与满足安全门禁的翻拍页生效，干净录屏零改动 |
| 图表导出控制 | `--diagram-mode hybrid\|crop\|mermaid`、`--no-render-mermaid`、`--mermaid-svg` | 支持 Word 原生嵌入 Mermaid PNG 或 Markdown 附带净化 SVG |
| 音视频讲师旁注 | `batch-extract --subtitles auto` / `--asr-model whisper-1` | 自动匹配同名字幕或调用兼容 ASR 缓存转写并按时间戳挂载脚注 |
| 合成基准回归 | `uv run video-scribe benchmark --json` | 零真实 API 消耗验证翻页、滚动、摩尔纹翻拍与复杂跨页长表场景 |

---

## 开发与测试

```bash
# 代码风格检查
uv run ruff check src tests

# 运行单元测试、对抗测试与集成测试
uv run pytest tests/unit tests/adversarial tests/integration
```

---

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
- **协作与工程规范**：
  - Agent 行为宪法：[AGENTS.md](AGENTS.md)
  - 3+1 多 Agent 协同手册：[docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
  - 工程标准与验收门禁：[docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)
