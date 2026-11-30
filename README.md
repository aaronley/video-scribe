# Video-Scribe

> **High-Fidelity Structured Document Extraction from Arbitrary-Duration Screen Recordings & Document Photos**

[![CI](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/video-scribe.svg)](https://pypi.org/project/video-scribe/)
[![GitHub Release](https://img.shields.io/github/v/release/aaronley/video-scribe)](https://github.com/aaronley/video-scribe/releases)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB.svg)](#requirements--installation)

**English** | [简体中文](README.zh-CN.md)

**Video-Scribe** turns screen recordings of any length (MP4 / MKV / MOV / WebM), ordered photo or screenshot sets (including iPhone HEIC), and mixed course folders into faithful **Markdown**, **Word (`.docx`)**, **High-Fidelity PDF**, **Obsidian Vault**, **Notion Import**, structured **JSON IR**, and an interactive offline review report. Start in seconds with the **zero-tutorial Web Studio v3** (or the standalone Windows portable ZIP), connect directly to your AI assistant via **one-click MCP**, or automate large batches from the CLI.

![Video-Scribe End-to-End Walkthrough](docs/assets/demo_walkthrough.gif)

## Key Capabilities

- **Zero-Tutorial Web Studio v3 (`video-scribe-studio` / `video-scribe ui`)** — 3-step visual workflow with **17 built-in cloud presets** (Qwen, Zhipu GLM, Volcengine Ark, SiliconFlow, Kimi, StepFun, Hunyuan, Gemini, OpenAI, OpenRouter, OpenCode Zen & Go, xAI, Groq, Together, DeepSeek, Custom) plus local GPU (`Ollama`, `LM Studio`, `vLLM`, `llama.cpp`) and offline OCR Sidecar (`MinerU`, `PaddleOCR-VL`), 15s connectivity & vision probe, **multi-drive C-drive protection**, and a prominent **Close Studio** safety guard.
- **Scan-First Frame Picker & ROI Crop (Save Tokens)** — run a free zero-VLM scan first, preview thumbnails in the browser, drop redundant or blurry frames, drag a visual ROI crop box (e.g. trim taskbars), see live batch/token savings, and confirm extraction with SQLite resume and zero duplicate VLM calls.
- **Multi-Format Knowledge Export** — export **Markdown**, **Word (`.docx`)** (Pandoc native editable OMML equations + high-DPI Mermaid PNGs), **offline High-Fidelity PDF** (via local Chromium/Edge, zero extra bloat), **Obsidian Vault ZIP** (YAML frontmatter + relative assets), **Notion Import ZIP**, and **JSON IR** — or re-export new formats later at zero VLM cost.
- **O(1) Streaming, Cross-Page Healing & Photo Ingest** — FFmpeg streaming scan with automatic page-flip / scroll detection, sticky-bar & cursor denoising, cross-page split-block & long-table healing, plus photo natural/EXIF ordering, burst de-duplication, guarded perspective dewarp, and screen-photo enhancement.
- **Offline Inspection & Targeted Revision** — zero-VLM bilingual `inspection_report.html` with provenance film strip, seam/risk filters, offline Mermaid comparison, live loopback review sync, and one-click per-block `revise` cascade rebuild.
- **Built-In MCP Server & One-Click Client Installer** — `video-scribe mcp install` safely configures **Claude Desktop, Cursor, Windsurf, and OpenCode** (atomic backup, custom non-C: `--data-root`, **zero embedded API keys**), exposing 8 tools, MCP Resources, and live progress notifications.

## Zero-Tutorial Web Studio v3

![Video-Scribe Web Studio v3](docs/assets/showcase_studio_v3.png)

Drop a recording, pick your output formats, configure any cloud/local model right inside Settings (no manual `.env` editing), keep work caches off your `C:` drive, and preview frames before spending a single VLM token.

![Video-Scribe Pipeline Before/After](docs/assets/showcase_pipeline_comparison.png)

## Interactive Offline Inspection Report

![Offline Inspection Report](docs/assets/showcase_inspection_report.png)

One self-contained HTML file — keyframe film strip on the left, block-by-block provenance, healed-seam and low-confidence markers, and rendered Mermaid diagrams in place.

## Quick Start

### Option 1 · Zero-CLI One-Click Web Studio (Recommended)

- **Windows Portable ZIP (No Python / FFmpeg / Pandoc install required)**:
  1. Download `Video-Scribe-Studio-win64.zip` from [GitHub Releases](https://github.com/aaronley/video-scribe/releases/latest).
  2. Unzip anywhere you prefer (e.g. `D:\Video-Scribe-Studio` or `E:\Video-Scribe-Studio` — keeps everything off `C:`).
  3. Double-click `Video-Scribe-Studio.exe` (or `launch-studio.bat`), configure your AI model inside **⚙ Settings** in 30 seconds, and drop in a recording.
- **Via PyPI / `uvx` (Windows, macOS, Linux)**:

```bash
# Launch Web Studio v3 immediately with a custom non-C: data directory
uvx --from video-scribe video-scribe-studio --data-root E:\VideoScribeData

# Or install permanently and create a one-click Desktop / Start Menu shortcut
pip install video-scribe
video-scribe install-shortcut --start-menu --data-root E:\VideoScribeData
```

> **Tip**: When finished in Web Studio, click the top-right **Close Studio** button before closing the browser tab so the local server shuts down cleanly.

### Option 2 · One-Click AI Assistant Integration (MCP)

```bash
# Inspect detected AI clients (Claude Desktop / Cursor / Windsurf / OpenCode)
video-scribe mcp clients

# Preview config diff (no files modified), then install safely with automatic backup
video-scribe mcp install --client cursor --data-root E:\VideoScribeData --dry-run
video-scribe mcp install --client cursor --data-root E:\VideoScribeData
```

### Option 3 · Docker Full-Stack (FFmpeg + Pandoc + Chromium Included)

```bash
docker compose up
```

### Option 4 · CLI Workflows (Power Users & Automation)

```bash
# 1. Screen recording → Markdown + Word + PDF + Obsidian + Notion
video-scribe extract demo.mp4 -o output/demo -f md -f docx -f pdf -f obsidian -f notion

# 2. Resume after interruption, or re-export extra formats offline (zero VLM cost)
video-scribe resume --work-dir work/<job_id>
video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f pdf -f obsidian -f notion

# 3. Ordered photo / screenshot set (burst dedup + safe dewarp + enhance)
video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto

# 4. Mixed course folder with unified TOC and lecturer subtitle footnotes
video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto

# 5. Offline inspection report with live review sync & targeted per-block revision
video-scribe report --work-dir work/<job_id> -o output/report --serve
video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>
```

## Requirements & Installation

- **For Windows Portable ZIP**: Nothing to install — Python, FFmpeg, FFprobe, and Pandoc are bundled (Edge is built into Windows for PDF & Mermaid rendering).
- **For `pip` / `uv` / Source**:
  - **Required**: Python 3.11–3.12 (`pip` or [`uv`](https://docs.astral.sh/uv/))
  - **Optional**:
    - `ffmpeg` / `ffprobe` — required for video recordings and audio extraction
    - `pandoc` — recommended for `.docx` with native editable OMML equations (falls back to `python-docx`)
    - Local Chromium / Edge / Chrome — renders offline high-fidelity PDF and Mermaid diagrams into `.docx`
    - `pip install "video-scribe[heic]"` — optional iPhone `.heic` / `.heif` photo support

```bash
# Install from PyPI
pip install video-scribe
# or: uv tool install video-scribe

# Or install from source for development
git clone https://github.com/aaronley/video-scribe.git && cd video-scribe
uv sync --extra dev
```

## Command & Feature Cheat Sheet

Full flags: `video-scribe <command> --help`.

| Scenario | Key command / flag | Notes |
| :--- | :--- | :--- |
| One-Click Web Studio | `Video-Scribe-Studio-win64.zip` / `launch-studio.bat` / `install-shortcut --data-root E:\VideoScribeData` | Portable Windows ZIP (bundled FFmpeg + Pandoc), user-chosen storage drive, double-click scripts, or desktop icon |
| Zero-Tutorial Web Studio v3 | `video-scribe ui --data-root /path` (or `docker compose up`) | 3-step visual flow: 17 cloud presets + 15s vision test, C-drive protection, scan-first frame picker & ROI crop, live review/revise |
| Multi-Format Knowledge Export | `--format md -f docx -f pdf -f obsidian -f notion` | Offline Chromium/Edge high-fidelity PDF, Obsidian Vault ZIP (frontmatter + assets), and Notion-ready import ZIP |
| Built-in MCP Server & Installer | `video-scribe mcp install --client cursor --data-root /path` | One-click zero-secret setup for Claude Desktop / Cursor / Windsurf / OpenCode + 8 tools, MCP Resources & progress notifications |
| Local GPU VLM / OCR Sidecar | `check-vlm --provider ollama\|sidecar` / `-c config/local_sidecar.yaml` | `ollama` / `lmstudio` / `vllm` / `llama_cpp` / `sidecar` (MinerU & PaddleOCR-VL); loopback needs no API key |
| Two-stage offline (video) | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | Decouples frame scanning from external VLM / agent recognition |
| Screen-photo tuning | `--enhance auto\|on\|off`, `--dewarp auto\|on\|off`, `--dedup-burst` | Only affects derived figures and photo pages that pass safety gates |
| Diagram export | `--diagram-mode hybrid\|crop\|mermaid`, `--no-render-mermaid`, `--mermaid-svg` | Native Mermaid PNG in Word/PDF, sanitized SVG alongside Markdown |
| Subtitle / ASR notes | `batch-extract --subtitles auto` / `--asr-model whisper-1` | Matches same-named subtitles or transcribes audio, cached and aligned by timestamp |
| Synthetic benchmark | `uv run video-scribe benchmark --json` | Page-flip, scrolling, moiré photo, and complex cross-page table cases with zero API cost |

## Development & Testing

```bash
# Lint
uv run ruff check src tests packaging

# Unit, adversarial, and integration suites
uv run pytest tests/unit tests/adversarial tests/integration
```

## Documentation

- **Roadmap**: [docs/roadmap.md](docs/roadmap.md)
- **Architecture & contracts**:
  - Pipeline and algorithms: [docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md)
  - IR schema and interfaces: [docs/architecture/02-ir-schema-contract.md](docs/architecture/02-ir-schema-contract.md)
  - Revision loop: [docs/architecture/03-revision-loop-contract.md](docs/architecture/03-revision-loop-contract.md)
  - Mermaid rendering and Word styling: [docs/architecture/04-mermaid-export-contract.md](docs/architecture/04-mermaid-export-contract.md)
  - Screen-photo enhancement: [docs/architecture/05-photo-enhancement-contract.md](docs/architecture/05-photo-enhancement-contract.md)
  - Local VLM integration: [docs/architecture/06-local-vlm-contract.md](docs/architecture/06-local-vlm-contract.md)
  - Image sequence output: [docs/architecture/07-image-sequence-contract.md](docs/architecture/07-image-sequence-contract.md)
  - Live review sync: [docs/architecture/08-live-review-sync-contract.md](docs/architecture/08-live-review-sync-contract.md)
  - Burst de-duplication and guarded dewarp: [docs/architecture/09-photo-quality-contract.md](docs/architecture/09-photo-quality-contract.md)
  - Complex tables and equation validation: [docs/architecture/10-complex-document-contract.md](docs/architecture/10-complex-document-contract.md)
  - Multi-source batching and subtitles: [docs/architecture/11-batch-collection-contract.md](docs/architecture/11-batch-collection-contract.md)
  - Web Studio, HEIC/4K batch capture, and OCR sidecar: [docs/architecture/12-phase11-evolution-contract.md](docs/architecture/12-phase11-evolution-contract.md)
  - MCP server, Docker stack, and Web Studio v2 revision loop: [docs/architecture/13-phase12-mcp-docker-studio-contract.md](docs/architecture/13-phase12-mcp-docker-studio-contract.md)
  - Web Studio v3 zero-tutorial UX, PDF/Obsidian/Notion export, C-drive protection, and MCP installer: [docs/architecture/14-phase13-studio-v3-export-mcp-contract.md](docs/architecture/14-phase13-studio-v3-export-mcp-contract.md)
- **Contributing and operations**:
  - Contributor guide: [CONTRIBUTING.md](CONTRIBUTING.md)
  - Security policy: [SECURITY.md](SECURITY.md)
  - Changelog: [CHANGELOG.md](CHANGELOG.md)
  - Agent constitution: [AGENTS.md](AGENTS.md)
  - Multi-agent collaboration handbook: [docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
  - Engineering standards and gates: [docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)

## License & Author

Released under the [Apache-2.0 License](LICENSE) — created and maintained by **Aaron** ([github.com/aaronley](https://github.com/aaronley)).
