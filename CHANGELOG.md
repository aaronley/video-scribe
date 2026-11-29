# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.0] - 2026-11-29

Major usability, export, and ecosystem release introducing the zero-tutorial Web Studio v3 (co-designed with Opus 5.5 High), user-controlled storage with C-drive protection, scan-first visual frame picker & ROI cropper, offline PDF / Obsidian / Notion exporters, and one-click MCP client installation.

### Added

- **Zero-Tutorial Web Studio v3 (`video-scribe ui` / `video-scribe-studio`)**:
  - 5-stage visual workflow (`compose`, `scanning`, `frame_picker`, `extracting`, `done`) with a calm 3-step default flow, collapsible advanced options, live preview sample, prominent top-bar **Close Studio** button with exit reminder & `beforeunload` protection, light/dark warm-paper themes (`color-scheme` matched), and 1:1 `zh`/`en` i18n parity.
  - **In-Browser Visual AI Setup & 15s Diagnostics**: 17 built-in cloud presets (Qwen, Zhipu GLM, Volcengine Ark, SiliconFlow, Moonshot Kimi, StepFun, Hunyuan, Gemini, OpenAI, OpenRouter, OpenCode Zen, OpenCode Go, xAI Grok, Groq, Together AI, DeepSeek, Custom OpenAI-compatible) plus local GPU (`Ollama`, `LM Studio`, `vLLM`, `llama.cpp`) and offline OCR Sidecar presets, with official key-console links, secret-isolated local `.env` storage (raw API keys never returned to browser), and a 15-second `follow_redirects=False` connectivity + 32×32 PNG vision probe returning 14 plain-language diagnoses.
  - **C-Drive Protection & User-Chosen Storage Roots**: live multi-drive free-space meters, gentle non-C drive suggestion, persistent `work_root` / `output_root` configuration, `--data-root` & `VIDEO_SCRIBE_DATA_ROOT` support across CLI/launcher/double-click scripts, symbolic OS folder opening, and safe reclaimable cache cleanup that never touches output documents or active jobs.
  - **Scan-First Visual Frame Picker & ROI Cropper**: zero-cost `scan` into `awaiting_pick`, lazy disk-cached thumbnail grid, bulk selection & live token-savings estimator, interactive `<dialog>` ROI drag-crop with 3 novice presets, `Idempotency-Key` protected `confirm-extract`, ROI-change SQLite cache invalidation & coordinate alignment, `rescan` / `pause` / `resume`, and zero-VLM re-export into additional formats.
- **High-Fidelity PDF, Obsidian, and Notion Exporters (`--format pdf|obsidian|notion`)**:
  - Offline Chromium/Edge print-ready PDF exporter (`video_scribe.export.pdf`) with zero extra binary bloat, strict HTML escaping, and asset path confinement.
  - Obsidian Vault ZIP exporter (YAML frontmatter + local relative assets) and Notion Import ZIP exporter (standard GFM + flat `assets/`), plus per-format error isolation.
- **One-Click MCP Client Installer & MCP Resources / Progress (`video-scribe mcp install` / `clients`)**:
  - Detects and safely configures Claude Desktop, Cursor, Windsurf, and OpenCode with `--data-root` storage choice, `--dry-run` preview, malformed-JSON abort protection, atomic timestamped backup & merge, `--uninstall`, and zero embedded API keys.
  - Added `resources/list`, `resources/read` (`videoscribe://jobs`, `document`, `provenance`, `manifest` with secret redaction & 2 MiB ceiling), dynamic `ExportFormat` schemas, and `notifications/progress` framing in `VideoScribeMCPServer`.

## [0.3.1] - 2026-11-29

Patch release fixing Windows `.lnk` desktop shortcut creation on non-CJK system locales.

### Fixed

- Replaced `WScript.Shell.CreateShortcut` (which marshals `.lnk` paths through the legacy Windows ANSI code page `CP_ACP`) with the native pure-Unicode `IShellLinkW` + `IPersistFile` COM interface in `video-scribe install-shortcut`, ensuring CJK, Hangul, and accented Unicode paths work reliably on English (`en-US` / CP1252) and international Windows installations.

## [0.3.0] - 2026-11-29

Adds the built-in zero-dependency MCP server, Docker full-stack deployment, Web Studio v2 batch collection & live review-to-revision loop, one-click Web Studio launcher & desktop shortcuts, and automated portable Windows ZIP releases.

### Added

- **Built-In MCP Server (`video-scribe mcp`)**: zero-dependency JSON-RPC 2.0 binary stdio MCP server with dual `ndjson` / `Content-Length` framing, 16 MiB frame ceiling, `allowed_roots` path confinement, strict job directory validation, stdout isolation, secret redaction, and 8 pipeline-aligned tools (`check_environment`, `check_vlm`, `scan_video`, `extract_video`, `extract_images`, `batch_extract`, `get_job_status`, `revise_job`).
- **Docker Full-Stack Deployment**: multi-stage `Dockerfile`, `docker-compose.yml`, and `.dockerignore` packaging FFmpeg, Pandoc, and Chromium (with container sandbox detection) alongside `video-scribe ui --host 0.0.0.0`.
- **Web Studio v2 Batch Collections & Live Review-Revision Loop**: added multi-chapter `batch_collection` job submission and historical job discovery, in-memory live review config injection into `inspection_report.html`, `GET`/`POST`/`PUT` review sync endpoints, and one-click `plan` / `apply-patch` / `vlm` revision actions directly inside Web Studio.
- **One-Click Web Studio Launcher & Desktop Shortcuts**: added `video-scribe-studio` GUI entry point, `video-scribe install-shortcut` (`--start-menu`, `--remove`, Windows `.lnk` / macOS `.command` / Linux `.desktop`), cross-platform double-click scripts (`scripts/launch-studio.bat` & `scripts/launch-studio.command`), and `.gitattributes` line-ending locks.
- **Portable Windows ZIP Release Pipeline**: added PyInstaller 6 `onedir` bundle (`packaging/studio_entry.py`, `packaging/video_scribe_studio.spec`), frozen `sys._MEIPASS` default config resolution, and the `build-portable-windows` GitHub Actions job producing `Video-Scribe-Studio-win64.zip` with bundled `ffmpeg`, `ffprobe`, and `pandoc`.

### Changed

- Upgraded all GitHub Actions workflow actions (`ci.yml` and `release.yml`) to pinned Node 24-compatible tags (`actions/checkout@v7.0.1`, `actions/upload-artifact@v7.0.2`, `actions/download-artifact@v8.0.2`, `astral-sh/setup-uv@v10.4.0`).

## [0.2.0] - 2026-11-29

First official PyPI release, adding the zero-CLI loopback Web Studio, HEIC / 4K batch capture acceleration, and pure-offline OCR/layout Sidecar support.

### Added

- **Zero-CLI Lightweight Web Studio (`video-scribe ui`)**: zero-dependency loopback `127.0.0.1` web UI with bilingual (`zh` / `en`) live toggle, light/dark theme, O(1) streaming drag-and-drop uploads (CJK percent-encoded filenames + duplicate disambiguation), local path mode, live progress logs, Markdown preview, header-authenticated `Blob` artifact downloads, direct `inspection_report.html` viewing, and graceful browser shutdown.
- **iPhone `.heic` / `.heif` Optional Extra & 4K Batched FFmpeg Capture**: optional `video-scribe[heic]` (`pillow-heif>=0.18`) lazy opener with thread-safe module-identity caching, plus chunked VFR FFmpeg `select` batch full-resolution frame capture (`capture_full_res_frames_batch`) with atomic replacement and automatic lossless per-frame fallback.
- **Pure-Offline OCR / Layout Sidecar Adapter (`--provider sidecar`)**: zero-CUDA/PyTorch HTTP sidecar client (`config/local_sidecar.yaml`) normalizing native IR, MinerU (`lxml.html` `colspan`/`rowspan` table parsing), and PaddleOCR-VL responses with encoded-frame `bbox_unit` alignment, `OPENAI_API_KEY` isolation, and `check-vlm --provider sidecar` health probe.
- **PyPI Trusted Publishing & Walkthrough Showcase**: OIDC `.github/workflows/release.yml` workflow for automated PyPI + GitHub Releases, plus a 32-second synthetic end-to-end walkthrough GIF in both READMEs.

### Fixed

- Added `pythonpath = ["."]` to `[tool.pytest.ini_options]` so bare `uv run pytest` collects test fixtures reliably on clean Linux and Windows runners.
- Stripped Rich ANSI escape sequences in CLI `--help` assertions and aligned Linux CI headless Chrome flags (`--no-sandbox`) for Ubuntu 24.04 AppArmor compatibility.
- Eliminated a module import-order cycle between `video_scribe.recognition` and `video_scribe.ingest.subtitles`.

## [0.1.0] - 2026-11-29

Initial public open-source release.

### Added

#### Video and Photo Ingestion

- O(1)-memory FFmpeg streaming scan for arbitrary-duration recordings.
- Automatic ROI detection plus cursor and static-bar denoising.
- Page mode based on SSIM stability detection and scroll mode based on FFT phase correlation.
- Ordered photo-sequence ingest through `extract-images` and `scan-images`.
- Burst-retake deduplication with `--dedup-burst`.
- Five-gate anti-vignette perspective rectification with `--dewarp auto`.
- Screen-photo enhancement with `--enhance auto`.

#### Recognition and Stitching

- Async micro-batch VLM recognition with atomic SQLite checkpoint resume.
- Cloud OpenAI-compatible endpoints and local GPU presets (`ollama`, `lmstudio`, `vllm`, `llama_cpp`), with a `check-vlm` connectivity probe.
- Offline two-stage `scan` / `import-batches` workflow.
- Cross-page split-block and multi-page long-table healing.
- Deterministic suffix-prefix alignment for overlapping captures.
- Static LaTeX and reading-order validators.

#### Export, Inspection, and Revision Loop

- Markdown and Pandoc OMML Word (`.docx`) export, including native offline high-DPI Mermaid PNG embedding.
- Structured JSON IR plus `provenance.json` traceability.
- 100% offline bilingual (`zh` / `en`) interactive `inspection_report.html`.
- Live loopback `--serve` review sync and targeted `revise` cascade rebuild with `--plan-only`, `--apply-patch`, and `--vlm`.

#### Batch Collections and Benchmarks

- `batch-extract` mixed multi-video / multi-photo chapter merge with a unified table of contents.
- Sidecar subtitle (`.srt` / `.vtt` / Whisper JSON) and cached ASR lecturer footnotes.
- Zero-API synthetic `video-scribe benchmark` regression suite.

[Unreleased]: https://github.com/aaronley/video-scribe/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/aaronley/video-scribe/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/aaronley/video-scribe/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/aaronley/video-scribe/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/aaronley/video-scribe/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/aaronley/video-scribe/releases/tag/v0.1.0
