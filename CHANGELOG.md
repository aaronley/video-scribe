# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-05

General Availability release of **Phase 15.5 — Privacy Shield Intelligence, Assurance & Clean-Room Reconstruction** (`H0–H7`), closing `H-T10` (real Docker `--network=none --read-only` isolation) and `H-T11` (real Windows native symlinks, NTFS junctions, `SHGetFolderPathW`, and `msvcrt` cross-process locking) across the full 5-job GitHub Actions CI matrix while preserving strict defaults and zero new mandatory core dependencies.

### Added

- **Phase 15.5 — Privacy Shield H0–H7**:
  - **H0 audit contract & ADRs**: Consolidated privacy boundaries (H-ADR-01..16, F-01..F-13) covering DNS-pinned egress, processing profiles, identity trust, vendor governance, residual cleanup, and honest assurance language.
  - **H1/H2 layered detection & Z1 recheck**: Added shared `DetectorProtocol`/`DetectorRegistry`, expanded AST egress/AGPL static guards (`F-08`), QR/barcode & UI chrome detectors, spaced-obfuscation semantic detection, and independent Z1 pixel/OCR recheck.
  - **H3 offline local ASR & cross-page risk**: Added air-gapped local ASR (`FasterWhisperLocalAsrBackend`, SHA-256 weight pin, `HF_HUB_OFFLINE=1`), cross-page risk fusion, and hardened PDF/DOCX/PPTX/text input adapters.
  - **H4 offline benchmark & FR-03 disjoint evaluation**: Added deterministic `benchmark_h4` harness with 7-dimension split isolation and per-subsystem non-self-evaluation (`A/B/C/D` wire-byte/token/cost comparison).
  - **H5 governance, keys & assurance**: Added `ProcessingProfile` A/B/C/D (`sanitized_media` / `structured_only` / `task_minimal` / `local_only`) across all 8 entry points (CLI, Studio, MCP, pipeline, revision, arbiter); `LocalKeyProvider.key_id`, `derive_mapping_key_with`, `rotate_key`, and secret-free `inspect_key_security`; `EncryptedMappingStore.reencrypt_mapping_store` with monotonic version bump and wrong-key rollback protection; `resolve_identity_trust_tier` plus the local-self-attestation note; vendor-governance metadata tightening and UNKNOWN/is_verified exposure; `cleanup_crash_residual_temp_files`; SQLite v7 disclosure-budget audit summaries and `STORAGE_ERASURE_DISCLAIMER`; `privacy key-status` / `privacy rotate-key`; bilingual Studio profile selector, egress banner, vendor warning, and H6/H7 boundary notice; MCP profile descriptions and governance payloads; optional `[privacy-qr]` / `[privacy-provenance]` / `[privacy-asr]` extras.
  - **H6/H7 implicit signal governance & clean-room reconstruction**: Added offline C2PA/JUMBF verification, read-only stego risk evidence, 2-stage restoration gate with empirical fidelity rollback, and structured-evidence-only B/C clean-room reconstruction with SQLite v7 cumulative disclosure budgets and fail-closed cloud proposal merging.
  - **H-T10 & H-T11 Real Platform Security Gates**:
    - Added stdlib-only `scripts/verify_docker_offline_h_t10.py` + `tests/unit/test_docker_offline_h_t10.py` and the `docker-offline-h-t10` GitHub Actions CI job executing `docker run --rm --network=none --read-only` against the production image (5/5 checks PASS: non-root/RO rootfs/zero-AGPL, TCP/DNS isolation, privacy OFFLINE/LOCAL_ONLY/org-lock/H4-A smoke, 8/8 synthetic benchmark, and full offline export/report via Pandoc `--sandbox` + Chromium PDF).
    - Added 19-test `tests/adversarial/test_privacy_windows_symlinks.py`, expanded `tests/adversarial/test_privacy_windows_junctions.py` to 14 tests, wired `VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS=1` fail-loud non-skip guards across all symlink tests, and added the dedicated Windows-only `H-T11` CI gate (`164 passed, 0 symlink skips` on `windows-latest` Python 3.11 & 3.12).
  - **Honest PR-020 boundaries**: Documented no absolute anonymization, no universal implicit/steganographic/forensic watermark removal, local self-attestation ≠ enterprise IdP, SSD/NVMe/CoW physical-erasure limitations, and synthetic scope of in-repo H4-B holdouts (`n < 30`).

### Fixed

- **Windows CA Bundle Symlink/Junction Bypass & TOCTOU (`privacy/gateway.py`)**: Enforced `".."` traversal rejection, `os.path.abspath` anchoring, `F-11` ancestor `is_link_or_reparse` traversal (closing the Windows `O_NOFOLLOW == 0` CA bundle bypass), single-FD bounded read into `ssl.create_default_context(cadata=...)`, and safe handling of non-ASCII/empty PEM files.
- **Privacy Mode `python-docx` Fallback External Resource Stripping (`export/docx.py`)**: Extended `_build_python_docx(..., privacy_mode=True)` to strip external resource URLs across titles, headings, TOC entries, paragraphs, lists, tables, callouts, footnotes, and figure captions, and preserved blocked-resource warnings on the Markdown-reuse path.
- **Windows NTFS Junction Redirection in CLI Audit Export (`cli_privacy.py`)**: Hardened `_audit_export_target` with `os.path.abspath` and `is_link_or_reparse` across target and ancestors instead of `Path.is_symlink()` alone.
- **Docker Pandoc `--sandbox` Support (`Dockerfile`)**: Upgraded base image to `python:3.12-slim-trixie` and installed the official SHA-256-verified Pandoc `3.14` static binary (`+embed_data_files`, `amd64`/`arm64`) so `pandoc --sandbox -t docx` executes natively inside `--network=none --read-only` containers without external data-directory I/O.

## [0.5.0] - 2026-12-04

Major Privacy Shield & field-hardening release delivering end-to-end fail-closed egress governance, local faint watermark attenuation, reversible AES-256-GCM pseudonymization, enterprise org-policy locking, and local VLM / stitching reliability upgrades.

### Added

- **Phase 15 — Privacy Shield (Milestones P0, P1, P2, P3, P3.1 & P4 Complete)**:
  - **Unified Fail-Closed Egress Gateway & 18-Boundary Takeover (P1)**: Centralized every `httpx` client inside `video_scribe.privacy.gateway` (`trust_env=False`, `follow_redirects=False`, DNS-rebinding & TLS checks, 10-check atomic SQLite CAS, `UNKNOWN_REQUEST_OUTCOME` no-blind-retry), added strong AST egress & AGPL static guards (45+ checks, 0 non-gateway exceptions), hardened Pandoc (`--sandbox` + remote URL stripping), Chromium (strict CSP + `--host-resolver-rules`), FFmpeg (no URI/UNC inputs), and MCP (all 8 tools, 4 resources, progress & stderr filtered).
  - **Multi-Engine 7-Language Semantic & Visual Anonymization (P2)**: Added `privacy/semantic_engines.py` (7-language protected marks, `Cf`+`NFKC` obfuscation resistance, AST ReDoS-guarded org custom rules, OCR cross-box line fusion), `privacy/visual_detector.py` (repeated marks, corner/template logos, cross-frame dynamic identities, Z1 figure-crop re-classification), PR-009 `redaction_uncertain` end-to-end preservation, SQLite v4 stale-Z1 TOCTOU protection, and 2 deterministic privacy benchmarks (`privacy_pii_video`, `privacy_protected_photo`).
  - **AES-256-GCM Reversible Pseudonymization, Structured Projection & MIT/BSD Document Adapters (P3)**: Added `privacy/pseudonymizer.py` + `LocalKeyProvider` (HKDF-SHA256, SQLite v5 monotonic `mapping_version`, bijective placeholder escaping, memory-only `restore_locally`), `privacy/projection.py` (structured-first projection + authorized Z1 figure crops), `privacy/subtitle_privacy.py` & `privacy/batch_privacy.py`, MIT/BSD native PDF/DOCX/PPTX/Text safe input adapters (`[docs]`, zero AGPL), and strict `sanitized` vs `local_full` dual-view export & MCP isolation.
  - **Field Hardening & Pure-Local Faint Watermark Attenuation (P3.1)**: Added multi-encoding ICC binary parser with anchored standard color-profile `cprt` allowlist (eliminating standard phone ICC false-positive `BLOCK`), adaptive ink & horizontal text-line peer exclusion in `visual_detector.py`, pure-local CIE Lab faint diagonal watermark attenuation (`privacy/watermark_cleaner.py`, `watermark_attenuation: off|auto|on`), and optional offline `rapidocr-onnxruntime` adapter (`privacy/ocr_adapter.py`).
  - **Enterprise Governance, Z0/Z1 Retention Cleanup, Proxy Trust Boundaries, Bilingual Studio Privacy Center & Release Hardening (P4)**:
    - System-level read-only org-locked policy loader (`privacy/governance.py`, Win32 `SHGetFolderPathW(CSIDL_COMMON_APPDATA)` anti-`PROGRAMDATA`-spoofing, parent-dir/symlink/reparse/world-writable checks, single-FD `O_NOFOLLOW` read, optional `VIDEO_SCRIBE_ORG_POLICY_SHA256` pinning, and runtime `PrivacyGateway` + Web Studio + CLI + MCP enforcement).
    - SQLite v6 lifecycle migration (`EXPIRE` / `CLEANUP` audit events), atomic revocation (`revoke_privacy_authorizations_and_approvals`) & Python UTC expiration sweep (`expire_stale_privacy_approvals`), Z0/Z1 retention expiration & O(1) best-effort secure deletion executor (`privacy/retention.py`, zero-side-effect `dry_run`, collection `items/*` & active-job protection), and secret-free/path-free JSON & Markdown audit summary export (`privacy/audit.py`).
    - Explicit local/corporate proxy trust boundary configuration (`PrivacyProxyTrustConfig`: `direct_only` vs `corporate_explicit`, idempotent org-locked upper-bound merging, `httpx.Proxy(ssl_context=ctx)` custom CA verification, per-destination transport pool routing keeping `LOCAL_TRUSTED_RUNTIME` direct loopback, and permanent `trust_env=False`).
    - Exposed `--watermark-attenuation off|auto|on`, `privacy cleanup`, and `privacy audit-export` in CLI, completed full `zh`/`en` bilingual Web Studio Privacy Center (watermark attenuation selector with org-lock floor, org-lock/proxy/retention status, Dry-run/Z1/Z0 cleanup actions, JSON/MD audit export downloads, authorization live status badges, and shared HTTP `sanitize_http_privacy_overrides` guard), updated `packaging/video_scribe_studio.spec` & `Dockerfile` (`[heic,privacy,docs]`, zero AGPL), and published explicit PR-020 security boundaries & limitations.

### Fixed

- **CLI `--format` / `-f` Multi-Format Export Propagation**: Fixed `video-scribe extract -f ...` dropping requested export formats into `recognition_overrides` instead of `ExportConfig.formats`, added comma-separated & repeatable format parsing with strict exit code `2` on empty values, and exposed matching `-f / --format` support on `extract-images` and `resume`.
- **Privacy CLI `--policy` Approved Destinations Merging**: Stopped `PrivacyConfig.strict_default()` from marking its default empty `approved_destinations` in `model_fields_set`, preserving explicitly declared destinations in `--policy` YAML (such as local trusted Ollama runtimes) while keeping user-YAML intersection, monotonic mode tightening, and unconditional organization-lock enforcement intact.
- **Local 8B VLM JSON Recovery & Retry Hardening**: Added O(N) context-aware unescaped quote repair and swapped/missing closing-bracket recovery (without silently closing mid-page truncations) in `repair_json_text()`, added bounded format-correction retries (merging instructions into the existing user turn and dropping noisy sequential anchors on final retry) in `OpenAIVLMRecognizer.recognize_batch()`, and tuned `config/local_ollama.yaml` to `batch_size_page: 1`.
- **Cross-Batch Paragraph Overlap & Regressed Running-Header Cleanup**: Added deterministic suffix-prefix fuzzy overlap trimming with full-prefix numeric guards and Unicode `casefold()` offset alignment (`heal_implicit_paragraph_overlap`), plus secondary ancestor-section regression filtering in `filter_running_headers()`.
- **Visual Detector 1D Edge / Flowchart / Bezel False-Positive Guard**: Added gradient-isotropy and cross-copy amplitude-consistency filtering in `detect_repeated_visual_marks()`, eliminating false-positive redaction boxes and `CONTENT_LOSS` blocks on screen-photographed flowcharts and monitor bezels while preserving 2D tiled watermark recall.

## [0.4.2] - 2026-12-01

Patch release fixing two offline inspection report progressive-rendering edge cases and a Windows CI bash-stub check.

### Fixed

- **Inspection Report Small-Document DOM Compatibility**: Kept documents with `<= 200` blocks fully mounted in DOM using `el.hidden` filter toggles so cached block references and hidden-state assertions remain intact while filtering and jumping from the revision history drawer.
- **Inspection Report Narrow-Viewport Progressive Rendering**: Switched the progressive load-more `IntersectionObserver` root from `#docScroll` to the viewport (`root: null`) guarded by `!moreWrap.hidden`, and reset `visibleBlockLimit` in `applyFilters()` for large documents so narrow viewports (`<= 980px`) do not auto-expand all pages on initial load.
- **Windows CI Launcher Test**: Skipped the WindowsApps WSL stub `bash.EXE` when validating `scripts/launch-studio.command` syntax.

## [0.4.1] - 2026-12-01

Reliability, maintainability, security, and 10x-scale hardening release (Phase 14 & Phase 14.5) with zero breaking changes to existing `state.db` jobs, CLI flags, Web Studio v3 APIs, or MCP tools.

### Added

- **Unified 22-Preset SSOT & Cross-Entry `studio.env` Discovery**:
  - Consolidated all 22 cloud/local/sidecar presets into `video_scribe.presets`, making presets such as `qwen`, `zhipu`, `opencode_zen`, `opencode_go`, etc. available consistently across CLI, MCP, and Web Studio.
  - Extended `load_config()` and `video-scribe mcp` with automatic discovery of Web Studio's `studio_settings.json` and secret-isolated `studio.env` (`CLI > explicit env > .env > YAML > Studio config > defaults`), so configuring an API key once in Web Studio immediately powers CLI and MCP without embedding keys in client configs.
- **Declarative Exporter Registry (`video_scribe.export.registry`)**:
  - Centralized format ordering, Mermaid PNG requirements, artifact allowlists, MIME types, and availability checks across exporters and Web Studio downloads.
- **End-to-End Cooperative Cancellation (`video_scribe.cancellation`)**:
  - Added `CancelToken`, `JobCancelledError`, and `run_cancellable_subprocess` with full process-tree termination (`taskkill /F /T` on Windows / `killpg` on POSIX), graceful in-flight VLM batch checkpointing, generation-guarded `StudioJobManager` unwind, and immediate UI disable/status feedback on Pause and Cancel Scan.
- **SQLite Schema Migration Framework & Re-Entrant Connection Reuse (`video_scribe.state.store`)**:
  - Added forward-only atomic `PRAGMA user_version` (v2) migrations with `schema_migrations` audit table, thread-isolated re-entrant `JobStore.session()` connection reuse with savepoints and deferred `post_commit` JSON mirror writes, and Windows handle-safe cleanup.
- **8-Dimension VLM Batch & Collection Cache Fingerprinting**:
  - Added deterministic, secret-free `cache_fingerprint` validation across `BatchRecognitionResult`, `BatchRecognizer`, `pipeline_scan_extract`, and `batch.py` (`batch_extract`), automatically invalidating stale caches when switching model/provider/enhance/prompt/anchor settings without double-counting budget, while remaining 100% backward-compatible with legacy unfingerprinted caches.
- **Web Studio Dual-Lane Queue & Container-Aware Capabilities**:
  - Split `StudioJobManager` into non-head-of-line-blocking **light** (`scan` / `revise`) and **heavy** (`extract` / `batch_collection`) lanes with strict per-`job_id` mutual exclusion; added `lane` badges in Web Studio UI and `capabilities.can_open_folder` / `dual_lane_queue` / `cooperative_cancel` (auto-hiding local folder buttons in Docker/headless environments).
- **10x-Scale Export & Large-Report Performance Guardrails**:
  - Defaulted photo ingestion to high-quality WebP (`q=92`) with batched SQLite `upsert_keyframes()`, chunked offline Chromium Mermaid rendering (16 diagrams/chunk, non-C temp dir), dynamic PDF print timeouts, auto-degrade protection for `embed_keyframes=True` above 200 frames (`EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD = 200`), and progressive 200-item block/film rendering in `inspection_report.html` with full-dataset filtering and `ensureBlockVisible` / `ensureFrameVisible` jump expansion.

### Changed

- **Modular Refactoring & Core Static Typing CI**:
  - Decomposed `web/server.py` (`< 400L`) and `pipeline.py` (`≤ 900L`) into focused modules (`web/http_security.py`, `web/job_{models,store_views,execution,manager}.py`, `web/routes_{config,storage_mcp,jobs}.py`, `pipeline_{common,import_export,revision,scan_extract}.py`), extracted `batch_merge.py` (`batch.py ≤ 900L`) and `cli_helpers.py` with 100% re-export compatibility, added `docs/architecture/00-current-system-map.md`, and enforced core-package `mypy` + `ruff check src tests packaging` + inline HTML JS syntax/i18n checks in CI.

### Fixed

- **Security (`http_security`)**: Enforced strict symlink boundary containment for allowlisted static subdirectories and files in `resolve_allowlisted_static_path`.
- **Windows Concurrent SQLite WAL Initialization (`state/store.py`)**: Added per-path module-level initialization serialization, idempotent WAL detection with bounded exponential+jitter backoff retry (and `BEGIN IMMEDIATE` retry), and guaranteed connection close on any PRAGMA failure.
- **Windows 8.3 Short-Path TOCTOU Race (`web/job_models.py`)**: Fixed concurrent `work_dir` creation causing `RUNNER~1` vs long-path `is_relative_to()` mismatches in `resolve_job_dirs()` via two-pass containment re-resolution without weakening symlink/traversal confinement.
- **Web Studio & Inspection Report Edge Cases**: Fixed `cancelPending` reset across non-throwing 4xx/5xx `api()` responses, 404/job switches/discard/awaiting_pick transitions, stale `textarea` blur protection for unmounted blocks, `.is-active` restoration on block re-mount, and `video_scribe.cli` console monkeypatch forwarding in `cli_helpers.py`.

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
