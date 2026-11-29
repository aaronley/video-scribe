# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/945882813/video-scribe/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/945882813/video-scribe/releases/tag/v0.1.0
