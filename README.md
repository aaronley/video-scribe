# Video-Scribe

> **High-Fidelity Structured Document Extraction from Arbitrary-Duration Screen Recordings & Document Photos**

[![CI](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/video-scribe.svg)](https://pypi.org/project/video-scribe/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB.svg)](#requirements--installation)

**English** | [简体中文](README.zh-CN.md)

**Video-Scribe** turns screen recordings of any length (MP4 / MKV / MOV / WebM), ordered photo or screenshot sets, and mixed material folders into faithful **Markdown**, **Word (`.docx`)**, structured **JSON IR**, and an interactive offline review report. A two-stage streaming pipeline keeps memory flat, resumes after any interruption without re-spending VLM credits, and heals structure that was split across pages.

![Video-Scribe End-to-End Walkthrough](docs/assets/demo_walkthrough.gif)

## Key Capabilities

- **O(1) streaming and resumable runs** — FFmpeg keyframe scan, on-demand full-resolution frame grabs, and atomic SQLite caching let hour-long recordings finish in constant memory and restart with zero duplicate VLM calls.
- **Dual video and photo ingest** — recordings are classified into page-flip or scrolling mode with sticky-bar and cursor noise suppression; photo sets get natural/EXIF ordering, burst de-duplication, guarded perspective dewarp, and screen-photo enhancement.
- **High-fidelity IR** — multi-level headings, cross-page tables stitched and healed into one block, syntax-tagged code, LaTeX equations, and figure crops with normalized bounding boxes; Word export uses Pandoc for native editable OMML equations and embeds Mermaid diagrams as high-resolution PNGs.
- **Offline inspection report** — a zero-VLM `inspection_report.html` with bilingual UI, seam and risk filters, offline Mermaid comparison, and in-place comments; `report --serve` syncs review results live, and `revise` applies targeted per-block fixes with cascading re-export.
- **Batch collections and lecturer notes** — `batch-extract` merges mixed video and photo sub-folders into one book with a unified table of contents, and attaches subtitles (`.srt` / `.vtt` / Whisper JSON) or ASR transcripts as timestamped lecturer footnotes.
- **Cloud, local VLM, and offline OCR sidecars** — any OpenAI-compatible endpoint plus built-in `openai_compatible`, `ollama`, `lmstudio`, `vllm`, `llama_cpp`, and `sidecar` (PaddleOCR-VL / MinerU HTTP adapter) presets, with a `check-vlm` probe and a zero-CLI loopback Web Studio (`video-scribe ui`).

![Video-Scribe Pipeline Before/After](docs/assets/showcase_pipeline_comparison.png)

## Interactive Offline Inspection Report

![Offline Inspection Report](docs/assets/showcase_inspection_report.png)

One self-contained HTML file — keyframe film strip on the left, block-by-block provenance, healed-seam and low-confidence markers, and the rendered Mermaid diagram in place.

## Requirements & Installation

- **Required**: Python 3.11–3.12 (`pip` or [`uv`](https://docs.astral.sh/uv/))
- **Optional**:
  - `ffmpeg` / `ffprobe` — required for video recordings and audio extraction
  - `pandoc` — recommended for `.docx` export with native editable OMML equations (falls back to `python-docx`)
  - A local Chromium / Edge / Chrome — renders Mermaid diagrams into `.docx` (falls back to the original crop or source)

```bash
# Install from PyPI (or run directly with uvx)
pip install video-scribe
# or: uv tool install video-scribe   |   uvx video-scribe --help

# Or install from source for development
git clone https://github.com/aaronley/video-scribe.git && cd video-scribe
uv sync --extra dev
cp .env.example .env   # Windows PowerShell: copy .env.example .env
# then set VIDEO_SCRIBE_VLM_BASE_URL / VIDEO_SCRIBE_VLM_API_KEY / VIDEO_SCRIBE_VLM_MODEL
```

## Quick Start

### 1. Screen Recordings

```bash
# Pre-flight (metadata, automatic ROI, token estimate — no VLM calls)
uv run video-scribe inspect demo.mp4 --roi-preview roi.png

# Extract to Markdown + Word (page-flip / scrolling detected automatically)
uv run video-scribe extract demo.mp4 -o output/demo

# Resume, or re-export offline with zero VLM cost
uv run video-scribe resume --work-dir work/<job_id>
uv run video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f md -f docx -f json
```

### 2. Ordered Photo / Screenshot Sets

```bash
# End-to-end (burst de-duplication + safe dewarp + screen-photo enhancement)
uv run video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto

# Or the offline two-stage path: scan without VLM, then import recognized batches
uv run video-scribe scan-images photos/ --job-id doc_01 --dedup-burst --dewarp auto
uv run video-scribe import-batches work/doc_01/recognized_batches doc_01 -o output/doc_01
```

### 3. Mixed Batch Collections

```bash
# Chapter-ordered merge of a mixed folder, with a unified TOC and optional subtitle notes
uv run video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto
```

### 4. Offline Inspection & Targeted Revision

```bash
# Build the offline report; add --serve to write review results back live
uv run video-scribe report --work-dir work/<job_id> -o output/report --serve

# Turn review comments into a plan, then apply a patch or re-run only the flagged blocks
uv run video-scribe revise --plan-only -r work/<job_id>/review.json --work-dir work/<job_id>
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id>
uv run video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>
```

## Command & Feature Cheat Sheet

Full flags: `uv run video-scribe <command> --help`.

| Scenario | Key command / flag | Notes |
| :--- | :--- | :--- |
| One-Click Web Studio | `Video-Scribe-Studio-win64.zip` / `launch-studio.bat` / `install-shortcut --data-root E:\VideoScribeData` | Portable Windows ZIP (bundled FFmpeg + Pandoc), user-chosen storage drive, double-click scripts, or desktop icon |
| Zero-Tutorial Web Studio v3 | `video-scribe ui --data-root /path` (or `docker compose up`) | 3-step visual flow: in-browser AI setup & 15s test, C-drive protection, scan-first frame picker & ROI crop, live review/revise |
| Multi-Format Knowledge Export | `--format md -f docx -f pdf -f obsidian -f notion` | Offline Chromium/Edge high-fidelity PDF, Obsidian Vault ZIP (frontmatter + assets), and Notion-ready import ZIP |
| Built-in MCP Server & Installer | `video-scribe mcp install --client cursor --data-root /path` | One-click zero-secret setup for Claude Desktop / Cursor / Windsurf / OpenCode + 8 tools, MCP Resources & progress notifications |
| Local GPU VLM / OCR Sidecar | `check-vlm --provider ollama\|sidecar` / `-c config/local_sidecar.yaml` | `ollama` / `lmstudio` / `vllm` / `llama_cpp` / `sidecar` (MinerU & PaddleOCR-VL); loopback needs no API key |
| Two-stage offline (video) | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | Decouples frame scanning from external VLM / agent recognition |
| Screen-photo tuning | `--enhance auto\|on\|off`, `--dewarp auto\|on\|off`, `--dedup-burst` | Only affects derived figures and photo pages that pass safety gates |
| Diagram export | `--diagram-mode hybrid\|crop\|mermaid`, `--no-render-mermaid`, `--mermaid-svg` | Native Mermaid PNG in Word, sanitized SVG alongside Markdown |
| Subtitle / ASR notes | `batch-extract --subtitles auto` / `--asr-model whisper-1` | Matches same-named subtitles or transcribes audio, cached and aligned by timestamp |
| Synthetic benchmark | `uv run video-scribe benchmark --json` | Page-flip, scrolling, moiré photo, and complex cross-page table cases with zero API cost |

## Development & Testing

```bash
# Lint
uv run ruff check src tests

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
