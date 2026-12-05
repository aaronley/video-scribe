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
- **Privacy Shield (Local-First Sanitization, Governance & Offline Hardening)** — unified fail-closed egress gateway (`--privacy-mode standard|strict|offline`), four egress processing profiles (`sanitized_media` / `structured_only` / `task_minimal` / `local_only`), 7-language PII/credential/metadata/visual redaction, optional pure-local faint diagonal watermark attenuation (`--watermark-attenuation off|auto|on`), AES-256-GCM reversible local pseudonymization with key lifecycle rotation and honest key-security inspection, MIT/BSD native PDF/DOCX/PPTX adapters (zero AGPL), system read-only organization policy locks (`org_policy.yaml` + optional SHA-256 pinning), explicit vendor-governance metadata, corporate proxy trust boundaries, Z0/Z1 retention cleanup, secret-free audit export, and full bilingual Web Studio Privacy Center.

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

### Option 3 · Docker Full-Stack (FFmpeg + Pandoc + Chromium + Privacy Shield Included)

```bash
docker compose up

# Air-gapped / zero-network offline verification (PR-004 / PR-018)
docker build -t video-scribe:offline .
docker run --rm --network=none video-scribe:offline \
  video-scribe privacy policy --json
docker run --rm --network=none video-scribe:offline \
  video-scribe privacy scan /app/config/privacy_default.yaml --policy /app/config/privacy_default.yaml --mode offline --json
```

### Option 4 · CLI Workflows (Power Users & Automation)

```bash
# 1. Screen recording → Markdown + Word + PDF + Obsidian + Notion
video-scribe extract demo.mp4 -o output/demo -f md -f docx -f pdf -f obsidian -f notion

# 2. Resume after interruption (with optional multi-format export), or re-export offline (zero VLM cost)
video-scribe resume --work-dir work/<job_id> -f md,docx,pdf
video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f pdf -f obsidian -f notion

# 3. Ordered photo / screenshot set (burst dedup + safe dewarp + enhance + multi-format export)
video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto -f md,docx,pdf

# 4. Mixed course folder with unified TOC and lecturer subtitle footnotes
video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto

# 5. Offline inspection report with live review sync & targeted per-block revision
video-scribe report --work-dir work/<job_id> -o output/report --serve
video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>

# 6. Privacy Shield: local sanitization + faint watermark attenuation + approval + gateway-enforced extraction
video-scribe scan-images photos/ --job-id <job_id> --dedup-burst --dewarp auto
video-scribe privacy prepare work/<job_id> --policy privacy_policy.yaml --watermark-attenuation on --processing-profile structured_only
video-scribe privacy approve --job-id <job_id> --role owner --classification internal_authorized --destination <dest_id> --purpose recognize_batch
video-scribe resume <job_id> -c config/local_ollama.yaml --privacy-policy privacy_policy.yaml --watermark-attenuation on --processing-profile structured_only -o output/photos -f md,docx,pdf
video-scribe privacy audit-export --job-id <job_id> --work-root work --format md --output audit_summary.md
video-scribe privacy cleanup --work-root work --zone all --dry-run --json

# 7. Privacy Shield key lifecycle: inspect permissions (secret-free) then rotate safely
video-scribe privacy key-status --key-file E:\keys\video-scribe.key --json
video-scribe privacy rotate-key --key-file E:\keys\video-scribe.key --work-dir work --job-id <job_id> --json
```

> **Tip (Accuracy vs. Privacy)**: Local 8B VLMs (`-c config/local_ollama.yaml`) run 100% offline at zero API cost and include automatic JSON repair/retry hardening, while flagship cloud VLMs deliver higher 1:1 layout fidelity on dense tables and code. For sensitive screen photos, run local `privacy prepare --watermark-attenuation on` first to strip EXIF/GPS and faint tiled watermarks into clean Z1 images, review them locally, and approve only Z1 artifacts for an allowlisted endpoint.

## Privacy Shield & Security Boundaries (PR-020)

Video-Scribe ships with **Privacy Shield** (off by default in `config/default.yaml` for backward compatibility; fail-closed `strict` / `LOCAL_ONLY` whenever activated via `--privacy-mode`, `--privacy-policy`, `--watermark-attenuation`, `video-scribe privacy`, Web Studio Privacy Center, or an organization lock):

- **Single Egress Control Plane**: All outbound HTTP traffic passes through `video_scribe.privacy.gateway` (`trust_env=False`, `follow_redirects=False`, DNS-rebinding & TLS checks, atomic SQLite approval consumption, and explicit corporate proxy trust boundaries). Pandoc runs with `--sandbox` + remote URL stripping, Chromium uses strict CSP + `--host-resolver-rules`, and FFmpeg rejects URI inputs.
- **Enterprise Governance & Lifecycle**: Supports system read-only organization policy files (`/etc/video-scribe/org_policy.yaml` on POSIX, `CSIDL_COMMON_APPDATA\VideoScribe\org_policy.yaml` on Windows) with symlink/reparse/world-writable protection, optional `VIDEO_SCRIBE_ORG_POLICY_SHA256` integrity pinning, monotonic tightening across CLI / Web Studio / MCP / Gateway, Z0/Z1 retention expiration with best-effort zero-overwrite deletion, and secret-free/path-free JSON & Markdown audit exports.
- **Explicit Security Boundaries & Limitations (PR-020)**:
  - **No Absolute Anonymization Guarantee**: Privacy Shield reduces exposure risk through deterministic local rules, metadata stripping, visual redaction, and independent byte validation, but **cannot guarantee absolute anonymization** or serve as a legal/compliance certification.
  - **Implicit / Steganographic Watermarks**: `--watermark-attenuation` (`off|auto|on`) is a pure-local visual clarity enhancement for light diagonal tiled overlays and **does not claim to remove implicit watermarks, forensic/steganographic markers, screen-capture tracing patterns, or unknown visual signals**. Protected copyright/secret marks remain hard-blocked (`PROTECTED_MARK` → `BLOCK`).
  - **Best-Effort Secure Deletion**: User-space zero-overwriting during Z0/Z1 retention cleanup is best-effort and cannot guarantee physical erasure on wear-levelled SSDs, copy-on-write filesystems, OS snapshots, or external backups. Always review sanitized Z1 artifacts before sharing outside your machine.

## Phase 15.5 Privacy Shield & Processing Profiles

Phase 15.5 adds explicit **ProcessingProfile** contracts, identity-trust reporting, vendor-governance metadata, key lifecycle management, crash-residual cleanup, and local assurance summaries. These are additive: existing privacy behavior and strict defaults remain backward compatible.

| Profile | CLI value | Egress payload | Typical use |
| :--- | :--- | :--- | :--- |
| **A — Sanitized media** | `sanitized_media` | Sanitized frames may egress after approval | Highest layout fidelity on approved endpoints |
| **B — Structured only (recommended)** | `structured_only` | Zero media; structured text only | Default hardening for sensitive documents |
| **C — Task minimal** | `task_minimal` | Zero media; minimum task text | Lowest-disclosure recognition tasks |
| **D — Local only (offline)** | `local_only` | No external egress | Air-gapped / local VLM deployments |

```bash
# Choose a profile per run (forced to local_only whenever --privacy-mode offline)
video-scribe extract demo.mp4 --processing-profile structured_only
video-scribe privacy prepare work/<job_id> --processing-profile task_minimal

# Secret-free key inspection and authenticated rotation (AES-256-GCM + HKDF-SHA256)
video-scribe privacy key-status --key-file E:\keys\video-scribe.key --json
video-scribe privacy rotate-key --key-file E:\keys\video-scribe.key --work-dir work --job-id <job_id> --json
```

- **Key lifecycle**: `key-status` reports source, persistence, truncated key ID, permission enforcement, and platform ACL notes without revealing key bytes. `rotate-key` fails closed for ephemeral memory keys, atomically replaces file/keyring material, and re-encrypts an existing `privacy/mappings.enc` under the new key with a monotonic version bump; a wrong prior key leaves the original mapping untouched.
- **Governance & vendor metadata**: organization-policy-locked mode reports `identity_trust_tier=org_policy_locked`; otherwise roles are `local_self_attested` workflow confirmations, **not enterprise IdP authentication**. Approved destinations expose `vendor_governance` (`runtime_location`, retention, training opt-out, residency, contract review) with `is_verified=false` until every field is known; Studio and MCP surface an explicit UNKNOWN warning.
- **Lifecycle assurance**: retention exports an honest `STORAGE_ERASURE_DISCLAIMER`, and `privacy cleanup` can remove only safe crash-leftover temp files (`. *.tmp`, `.studio_patch_*.json`, `.patch*.tmp`) without touching `state.db`, `mappings.enc`, keyframes, manifests, merged output, or Z0 originals. Audit export includes a path-free disclosure-budget summary and identity-trust tier.
- **Optional extras (zero new mandatory dependencies)**: `pip install "video-scribe[privacy-qr]"` (QR detection, `zxing-cpp`), `pip install "video-scribe[privacy-provenance]"` (C2PA provenance, `c2pa-python`), `pip install "video-scribe[privacy-asr]"` (local ASR, `faster-whisper`). Core installs remain unaffected.
- **High-security offline deployment**: run the container with `--network=none`, a non-root user, and a read-only root filesystem (plus a writable `--tmpfs` or mounted work directory), for example `docker run --rm --network=none --read-only --user 1000:1000 --tmpfs /tmp -v /data:/data video-scribe:offline`.
- **Honest PR-020 boundaries**: no absolute anonymization guarantee; no universal removal of implicit, steganographic, or forensic watermarks; H7 clean-room reconstruction preserves source classification/provenance and never bypasses privacy gates; local self-attestation is not enterprise IdP; software deletion cannot guarantee physical erasure on SSDs, NVMe flash translation layers, CoW filesystems, snapshots, or backups.

## Requirements & Installation

- **For Windows Portable ZIP**: Nothing to install — Python, FFmpeg, FFprobe, and Pandoc are bundled (Edge is built into Windows for PDF & Mermaid rendering).
- **For `pip` / `uv` / Source**:
  - **Required**: Python 3.11–3.12 (`pip` or [`uv`](https://docs.astral.sh/uv/))
  - **Optional**:
    - `ffmpeg` / `ffprobe` — required for video recordings and audio extraction
    - `pandoc` — recommended for `.docx` with native editable OMML equations (falls back to `python-docx`)
    - Local Chromium / Edge / Chrome — renders offline high-fidelity PDF and Mermaid diagrams into `.docx`
    - `pip install "video-scribe[heic]"` — optional iPhone `.heic` / `.heif` photo support
    - `pip install "video-scribe[privacy]"` — optional AES-256-GCM reversible local pseudonymization (`cryptography`, Apache-2.0/BSD)
    - `pip install "video-scribe[privacy-qr]"`, `pip install "video-scribe[privacy-provenance]"`, and `pip install "video-scribe[privacy-asr]"` — optional QR (`zxing-cpp`), C2PA provenance (`c2pa-python`), and local ASR (`faster-whisper`); never required by the core install
    - `pip install "video-scribe[docs]"` — optional MIT/BSD native PDF/DOCX/PPTX safe document adapters (`pypdf`, `pdfplumber`, `python-pptx`; zero AGPL)
    - `pip install "video-scribe[ocr]"` — optional pure-local lightweight OCR (`rapidocr-onnxruntime`)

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
| Multi-Format Knowledge Export | `-f md,docx,pdf,obsidian,notion` (repeatable on `extract`, `extract-images`, `resume`, `export`) | Offline Chromium/Edge high-fidelity PDF, Obsidian Vault ZIP (frontmatter + assets), and Notion-ready import ZIP |
| Built-in MCP Server & Installer | `video-scribe mcp install --client cursor --data-root /path` | One-click zero-secret setup for Claude Desktop / Cursor / Windsurf / OpenCode + 8 tools, MCP Resources & progress notifications |
| Local GPU VLM / OCR Sidecar | `check-vlm -c config/local_ollama.yaml` / `-c config/local_sidecar.yaml` | `ollama` / `lmstudio` / `vllm` / `llama_cpp` / `sidecar` (MinerU & PaddleOCR-VL); single-page batching + JSON repair/retry; loopback needs no API key |
| Two-stage offline (video) | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | Decouples frame scanning from external VLM / agent recognition |
| Screen-photo tuning | `--enhance auto\|on\|off`, `--dewarp auto\|on\|off`, `--dedup-burst` | Only affects derived figures and photo pages that pass safety gates |
| Diagram export | `--diagram-mode hybrid\|crop\|mermaid`, `--no-render-mermaid`, `--mermaid-svg` | Native Mermaid PNG in Word/PDF, sanitized SVG alongside Markdown |
| Subtitle / ASR notes | `batch-extract --subtitles auto` / `--asr-model whisper-1` | Matches same-named subtitles or transcribes audio, cached and aligned by timestamp |
| Synthetic benchmark | `uv run video-scribe benchmark --json` | 8 scenarios (page-flip, scrolling, moiré photo, complex table, plus `privacy_pii_video` & `privacy_protected_photo`) with zero API cost |
| Privacy Shield & Governance | `video-scribe privacy {scan,prepare,status,approve,revoke,restore,key-status,rotate-key,cleanup,audit-export,policy}` | Fail-closed local sanitization, `--processing-profile sanitized_media\|structured_only\|task_minimal\|local_only`, `--watermark-attenuation off\|auto\|on`, org-locked policy, key rotation, Z0/Z1 retention cleanup, and secret-free audit export |

## Development & Testing

```bash
# Lint & type check
uv run ruff check src tests packaging
uv run mypy

# Unit, adversarial, and integration suites
uv run pytest tests/unit tests/adversarial tests/integration
```

## Documentation

- **Current system map (start here)**: [docs/architecture/00-current-system-map.md](docs/architecture/00-current-system-map.md)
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
  - Privacy Shield architecture & P0–P4 / P3.1 contracts: [docs/architecture/19-privacy-shield-p0-contract.md](docs/architecture/19-privacy-shield-p0-contract.md), [26-privacy-shield-p3_1-contract.md](docs/architecture/26-privacy-shield-p3_1-contract.md), [27-privacy-shield-p4-contract.md](docs/architecture/27-privacy-shield-p4-contract.md)
- **Contributing and operations**:
  - Contributor guide: [CONTRIBUTING.md](CONTRIBUTING.md)
  - Security policy: [SECURITY.md](SECURITY.md)
  - Changelog: [CHANGELOG.md](CHANGELOG.md)
  - Agent constitution: [AGENTS.md](AGENTS.md)
  - Multi-agent collaboration handbook: [docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
  - Engineering standards and gates: [docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)

## License & Author

Released under the [Apache-2.0 License](LICENSE) — created and maintained by **Aaron** ([github.com/aaronley](https://github.com/aaronley)).
