# Phase 15.5 — H1 Convergence, Offline OSS PoC & H4-A Benchmark Freeze Specification

> **Document ID**: `30-phase15_5-h1-oss-poc-and-h4a-freeze.md`  
> **Revision**: `1.0 (H1 / H4-A / H6-H7A Pre-Research Gate Deliverable)`  
> **Date**: `2026-12-05`  
> **Baseline Commit**: `986818cd46b9e47c7ac87b6fa142cab4a152c291` (Frozen Master Contract Rev 1.4)  
> **Governing Specs**:  
> - `docs/requirements/privacy-shield/video-scribe-privacy-shield-spec.md` (`v1.0.0`, `PR-001..PR-020`)  
> - `docs/requirements/privacy-shield/video-scribe-phase-15.5-spec-v1.1.md` (`v1.1`, `H0–H7`, `PH15-001..PH15-018`)  
> - `docs/architecture/29-phase15_5-h0-audit-contract-and-adrs.md` (`Rev 1.4`, `H-ADR-01..H-ADR-16`, `FR-01..FR-07`)

---

## 1. H1 / H4-A Gate Executive Summary

This document freezes the **H1 architecture convergence**, **H1/H6/H7-A offline OSS PoC & empirical baseline evaluation**, and **H4-A executable benchmark & anti-leakage governance harness** prior to opening `H2 / H3 / H6 / H7-B/C` production feature coding.

| Track | Status | Key Deliverables Locked |
| :--- | :---: | :--- |
| **H1-A: Cross-Module Schemas & Config SSOT** | **READY FOR GATE** | `src/video_scribe/schemas/privacy.py`, `src/video_scribe/schemas/__init__.py`, `src/video_scribe/config.py`, `src/video_scribe/privacy/models.py`, `src/video_scribe/privacy/policy.py`, `tests/unit/test_privacy_h1_contracts.py` (closed Hydrogen R1 5 P1 + 4 P2 findings). |
| **H1-B: Convergence, Detector Protocol, F-08 & Windows Reparse Hardening** | **READY FOR GATE** | `src/video_scribe/privacy/_shared.py` (deduplicated `_parse_utc` / `_tighten` / `_count_properties` across 8 modules), `src/video_scribe/privacy/detectors/protocol.py`, `tests/unit/test_privacy_egress_static_guard.py` (`F-08` closed), `src/video_scribe/privacy/pseudonymizer.py` & `retention.py` NTFS junction hardening, `tests/adversarial/test_privacy_windows_junctions.py` (`11/11` real non-admin Windows `mklink /J` PASS, `0` skips). |
| **H1/H6/H7-A: Offline OSS PoC & Empirical Baseline** | **READY FOR GATE** | Zero new mandatory core dependencies; 12 OSS candidates scored on the frozen 6-axis rubric; empirical host measurements on `Core Ultra 7 265K / 31.35 GB RAM / RTX 5070 Ti / CPython 3.12.13`; 3 optional extras proposed for Maintainer sign-off (`[privacy-qr]`, `[privacy-provenance]`, `[privacy-asr]`). |
| **H4-A: Executable Benchmark & FR-03 Isolation Harness** | **READY FOR GATE** | Pure-offline `src/video_scribe/privacy/benchmark_h4/` (20 modules, zero network imports), frozen public-safe `benchmarks/h4a/` artifacts (7 files), `.gitignore` exclusions for `local/` / `holdout/` / `gold/`, `tests/unit/test_h4a_*.py`, and `python -m video_scribe.privacy.benchmark_h4 smoke --json` (< 1s deterministic smoke lane). |
| **H0 External Environment Debt (`H-T10`, `H-T11` symlink leg)** | **`BLOCKED`** | Docker Desktop Linux engine remains stopped (`H-T10`); non-admin Windows lacks `SeCreateSymbolicLinkPrivilege` (`H-T11` symlink leg; **NTFS junction leg now 100% verified**). Never marked `PASS` without real execution. |

---

## 2. H1 Architecture Convergence & Contract Freeze Summary

### 2.1 Frozen Cross-Module Contracts (`FR-01`..`FR-06`)
1. **`FR-01` (`ValidationEvidence` & `DetectionEvidence`)**:
   - `ValidationEvidence` binds `request_sha256`, `artifact_digests`, `validation_profile`, `validator_versions`, `model_digests`, `decision`, `coverage_status`, `approval_scope`, timezone-aware ISO-8601 `expires_at_utc`, `processing_profile`, `payload_profile`, and `issuer_mac_hex`. Incomplete/unknown coverage or `LOCAL_ONLY` profiles cannot emit `ALLOW`.
   - `DetectionEvidence` enforces non-blank provenance metadata, forbids `UNSUPPORTED`/`UNAVAILABLE`/`ERROR` from emitting `DETECTED` or `NOT_DETECTED`, requires `ReasonCode.DETECTOR_UNAVAILABLE` / `UNSUPPORTED_FORMAT` respectively, and binds `c2pa_status` strictly to `ImplicitSignalCategory.C2PA_CREDENTIAL`.
2. **`FR-02` (`IssuerMarkChangeAuthorization`)**:
   - Strictly restricts `grantor_role` to `owner | org_admin` (forbids `user_confirmed`), validates opaque IDs (`auth_id`, `job_id`, `issuer_id`, `issuer_authority_ref`, `authority_proof_ref`, `mark_family_id`, `clean_source_ref`), enforces `expires_at_utc > issued_at_utc` and `revoked_at_utc >= issued_at_utc`, requires `authority_proof_ref` when `authority_source == "issuer_signed"`, and requires `clean_source_sha256` + `clean_source_ref` for `clean_source_substitution`.
3. **`FR-04` (`H7` B/C Positive Wire Allowlist & Task DTOs)**:
   - `OpenAIStructuredWireEnvelopeAllowlist` enforces `extra="forbid"`, rejects `tools` / attachments / multimodal lists / `data:image/` URIs, requires at least one `role="user"` message, and strictly parses every `user` message through `StructuredTaskContent.model_validate_json(...)`.
   - `StructuredTaskContent` requires at least one non-neighbor primary block, restricts `is_context_neighbor` blocks to plain text types (`HEADING/PARAGRAPH/LIST/CODE`) with empty table/equation/chart fields, bounds all nested cell/dict/chart lengths, and enforces per-`TaskKind` block & field allowlists across all 6 `TaskKind`s.
   - `StructuredTaskResult` binds `ProposedBlockChange.change_kind` to `task_kind` and mandates `is_model_derived=True` on generative kinds (`equation_explanation`, `summary_or_translation`, `chart_description`).
4. **`FR-06` (`ProcessingProfile` SSOT & `PayloadProfile` Derivation)**:
   - `PrivacyConfig.processing_profile` is the sole writable SSOT; `effective_processing_profile` (`OFFLINE` -> `LOCAL_ONLY`) and `effective_payload_profile` are read-only derived properties (`derive_payload_profile`).
   - `_enforce_processing_profile_invariants` checks `effective_processing_profile`, rejecting explicit conflicting media flags (`allow_original_upload=True`, `allow_raw_audio_upload=True`, `projection.allow_authorized_figure_crops=True`) and `projection.structured_first=False` (for B/C), while deterministically clamping non-explicit defaults.
   - `PrivacyPolicyEngine` canonicalizes fingerprints through `_clamp_non_media_profile_flags`, and `resolve_effective_job_privacy_config` upgrades legacy v0.5.0 `mode=offline` snapshots cleanly without dropping `approved_destinations`.
5. **Detector Protocol & Cache Invalidation (`H-ADR-01` / `H-T24`)**:
   - `src/video_scribe/privacy/detectors/protocol.py` freezes `@runtime_checkable` `DetectorBackend`, `LocalParserBackend`, `ProvenanceVerifier`, immutable `DetectorCapability`, and deterministic fail-closed `DetectorRegistry` delegating to `compute_detector_bundle_digest(...)` (wired into `PrivacyContext.to_fingerprint_dict()`).

### 2.2 H1-B Static Guard (`F-08`) & Windows NTFS Reparse Hardening (`H-T11` Partial Unblock)
- **`F-08` Closed**: `tests/unit/test_privacy_egress_static_guard.py` now forbids non-gateway imports/calls of `ssl`, `ftplib`, `smtplib`, `poplib`, `imaplib`, `xmlrpc`, `xmlrpc.client`, `multiprocessing.connection`, and `asyncio`/`loop` `create_connection` / `create_datagram_endpoint` (narrow, documented `ssl` allowlists strictly limited to `privacy/gateway.py` and `web/settings_store.py`).
- **Real Non-Admin Windows NTFS Junction Verification (`mklink /J`)**:
  - Added `tests/adversarial/test_privacy_windows_junctions.py` (`11/11 PASS`, `0` skipped on Windows).
  - Hardened `privacy/pseudonymizer.py` (rejects junction/reparse parent directories on `save`/`load`) and `privacy/retention.py` (`run_job_retention_cleanup` and `_validate_parents` reject symlink/reparse `job_path`/`root` before touching any file).
  - Verified `privacy/governance.py` rejects direct-parent and target junctions (`parent_dir_unsafe`) and enforces `VIDEO_SCRIBE_ORG_POLICY_SHA256` integrity pinning even behind OS-level ancestor volume mounts (such as redirected Windows `AppData` mounts or macOS `/var -> /private/var`).
- **Packaging Parity**: All 23 new `video_scribe.privacy.*` modules (`_shared`, `detectors.*`, `benchmark_h4.*`) are registered in `packaging/video_scribe_studio.spec` and verified by `tests/unit/test_privacy_packaging_p4.py`.

---

## 3. Empirical Offline Baseline Benchmarks (Host Measurements)

Executed offline (`socket.socket.connect` hard-blocked: `0` socket attempts) on Windows 11 x64 (`Intel Core Ultra 7 265K`, `31.35 GB RAM`, `NVIDIA GeForce RTX 5070 Ti 16 GiB`, `CPython 3.12.13`) against currently installed core + `[docs]` + `[privacy]` + `[ocr]` dependencies (`OpenCV 5.1.0.95`, `NumPy 2.5.5`, `Pillow 13.0.0`, `pypdf 7.2.0`, `pdfplumber 0.11.11`, `python-docx 1.2.0`, `python-pptx 1.0.2`, `rapidocr-onnxruntime 1.4.4`, `cryptography 51.0.0`).

### 3.1 Key Empirical Findings Directly Shaping H2 / H3 / H6 / H7-B
1. **H6 Attenuation False-Trigger Confirmed (Proving `H-ADR-10` 2-Stage Gate)**:
   - On **clean, unwatermarked** digital screenshots containing shaded UI/code boxes (`fill=(242,244,247)`), `attenuate_faint_watermarks(mode=AUTO)` false-triggered (`applied=True` at both 1080p and 720p).
   - When watermarked (tiled 28° diagonal faint watermark), `STANDARD (0.92)` achieved **`48.02 dB PSNR` / `0.99667 SSIM`** vs clean ground truth (table SSIM `0.99704`, `ink_retention_ratio = 1.0`, RapidOCR canary `EMP-90421` 100% preserved) at `156.4 ms` p50 (1080p) / `76.5 ms` p50 (720p).
   - **Empirical Fidelity Rollback Floors (`H-ADR-10`)**: `ink_retention_ratio >= 0.98`, region SSIM `>= 0.985`, and `0` dropped OCR canaries — computed with pure NumPy/OpenCV (~15 LOC, zero extra deps).
2. **H2 QR Detection Gap**:
   - `cv2.QRCodeDetector` failed (`0/1` recall) on `720p` (`147 px` QR) and `64 px` small QRs; `cv2.QRCodeDetectorAruco` succeeded on 1080p/720p/15°-rotated QRs (`58.3 ms` / `24.1 ms` p50) but **still failed on `64 px` small QRs** and cannot decode DataMatrix/Aztec/PDF417/1D barcodes.
3. **H2 Semantic Detection Gap & Speed**:
   - `CompositeSemanticDetector` ran in **`0.945 ms` p50 / `1.389 ms` p95** with `0` FPs on benign technical text and `12/12` recall on structured/dictionary/zero-width targets, but **missed** spaced-out email evasion (`z h a n g s a n @ c o m p a n y . c o m`) and open unlabeled CJK NER (`李四`, `王五`, street addresses).
4. **H2 RapidOCR Offline Cost & Model Digests**:
   - Bundled `rapidocr-onnxruntime==1.4.4` (`16.19 MB`, 3 ONNX models) runs 100% offline in **`3,731.7 ms` p50** (`+5.52 MB` RSS delta) on a dense 49-box 1080p frame on CPU — proving OCR recheck must remain scoped to Z1 candidate/cropped/restored frames rather than raw video scan loops.
   - Bundled ONNX SHA-256 digests recorded for `PrivacyContext.detector_bundle_digest` (`H-T24`):
     - `ch_PP-OCRv4_det_infer.onnx`: `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9`
     - `ch_PP-OCRv4_rec_infer.onnx`: `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b`
     - `ch_ppocr_mobile_v2.0_cls_infer.onnx`: `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c`
5. **H3 Native Document Adapters**:
   - `inspect_pdf` (`22.8 ms` p50, `+10.0 MB`), `inspect_docx` (`24.5 ms` p50, `+4.7 MB`), and `inspect_pptx` (`23.8 ms` p50, `+3.2 MB`) cleanly detect metadata, comments, notes, hidden slides, and external URIs under `PrivacyConfig.strict_default()`.
6. **H7 Mode A / B / C / D Outbound Wire Payload Minimization (1080p Synthetic Frame)**:

| Profile / Mode | Wire Bytes | Media Bytes | Image-Byte Ratio | Reduction vs A (PNG) | Reduction vs A (JPEG) | Est. Tokens (`chars/4`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **A: `SANITIZED_MEDIA` (PNG)** | `113,931` | `113,706` | `99.80%` | baseline | — | — (+vision tiles) |
| **A: `SANITIZED_MEDIA` (JPEG q85)** | `201,188` | `200,963` | `99.89%` | — | baseline | — (+vision tiles) |
| **B: `STRUCTURED_ONLY`** (`LAYOUT_POLISH`) | `2,972` | `0` | **`0.00%`** | **`-97.39%`** | **`-98.52%`** | `619.0` |
| **C: `TASK_MINIMAL`** (`TABLE_REBUILD`) | `1,095` | `0` | **`0.00%`** | **`-99.04%`** | **`-99.46%`** | `195.2` |
| **D: `LOCAL_ONLY`** | `0` | `0` | **`0.00%`** | **`-100.00%`** | **`-100.00%`** | `0` |

---

## 4. 6-Axis Weighted OSS Candidate Evaluation & H1 Gate Dependency Proposal

Rubric weights (frozen in `29-phase15_5-h0-audit-contract-and-adrs.md` §4.2): **Cap 30%**, **Sec/Offline 25% (Hard Veto)**, **License 15% (Hard Veto)**, **Packaging/CI 15%**, **Perf/Footprint 10%**, **Migration 5%**.

| # | Candidate | License & Key Footprint | Score (/10) | Hard Veto? | H1 Gate Verdict |
| :-: | :--- | :--- | :-: | :---: | :--- |
| 1 | **`RapidOCR`** (`rapidocr-onnxruntime`) | Apache-2.0 (`16.19 MB` bundled ONNX) | **8.88** | No | **KEEP EXISTING `[ocr]` EXTRA** |
| 2 | **`ZXing-C++`** (`zxing-cpp>=2.2.0,<3.0`) | Apache-2.0 (`~692 KB` win_amd64 wheel, 0 transitive deps) | **9.55** | No | **PROPOSE OPTIONAL EXTRA `[privacy-qr]`** |
| 3 | **`c2pa-python` / `c2pa-rs`** (`>=0.39.0,<1.0`) | MIT OR Apache-2.0 (`~9.1 MB` wheel, offline PEM anchors) | **9.05** | No | **PROPOSE OPTIONAL EXTRA `[privacy-provenance]`** |
| 4 | **`faster-whisper`** (`>=1.1.0,<2.0`) | MIT (`ctranslate2` `~40-70 MB`, `local_files_only=True`) | **8.43** | No | **PROPOSE OPTIONAL EXTRA `[privacy-asr]`** |
| 5 | **`PaddleOCR / PP-StructureV3`** | Apache-2.0 (heavy PaddlePaddle + multi-100 MB weights) | **7.59** | No | **`EXTERNAL_SIDECAR_ONLY`** (via `sidecar.py`) |
| 6 | **`scikit-image`** | BSD-3-Clause (pulls `scipy`, `networkx`, `tifffile`, etc.) | **7.45** | No | **`KEEP_CORE_ZERO_NEW_DEP`** (use OpenCV/NumPy) |
| 7 | **`Docling`** | MIT (pulls `torch`, `torchvision`, `transformers`) | **7.35** | No | **`EXTERNAL_SIDECAR_ONLY`** (do not bundle `torch`) |
| 8 | **`Table Transformer`** | MIT weights (`~115 MB`, pulls `torch` + `transformers`) | **6.85** | No | **`EXTERNAL_SIDECAR_ONLY`** |
| 9 | **`Microsoft Presidio`** | MIT (poor default CJK without `~396 MB` `zh_core_web_trf`) | **6.83** | No | **`RESEARCH_BENCHMARK_ONLY`** (benchmark vs L3 local VLM) |
| 10 | **`MinerU`** | Custom MinerU License (commercial MAU/revenue cap + online attribution) | **6.09** | **YES (License)** | **`EXTERNAL_SIDECAR_ONLY`** (never bundle) |
| 11 | **`Aletheia`** | MIT (not on PyPI; pulls TF + GNU Octave + embedding/attack sims) | **5.18** | **YES (Prod Sec)** | **`RESEARCH_BENCHMARK_ONLY`** (detection-only subset; attack/embed cmds vetoed) |
| 12 | **`PyMuPDF (fitz)` / `OpenStego`** | AGPL-3.0 / GPL-2.0 | **0.00** | **YES (Copyleft)** | **`REJECT_HARD_VETO`** (permanent) |

### Explicit Maintainer Dependency Decision Request (H1 Gate)
- **Zero new mandatory core dependencies** (`[project].dependencies` stays untouched).
- Request Maintainer approval at this gate ONLY for adding optional extras in `H2/H3/H6` (strictly lazy-imported, zero impact on core install or PyInstaller offline bundle, explicit `SupportStatus.UNAVAILABLE` / `PRESENT_UNVERIFIED` fail-closed degradation when absent):
  1. `[privacy-qr]`: `zxing-cpp>=2.2.0,<3.0` (Apache-2.0, `~692 KB`)
  2. `[privacy-provenance]`: `c2pa-python>=0.39.0,<1.0` (MIT OR Apache-2.0, `~9.1 MB`, offline `remote_manifest_fetch=False` + SHA-256-pinned PEM trust anchors; stdlib JUMBF/caBX box sniffer in core detects presence even when uninstalled)
  3. `[privacy-asr]`: `faster-whisper>=1.1.0,<2.0` (MIT, strictly `local_files_only=True` + `HF_HUB_OFFLINE=1` + SHA-256-verified local model directory)

---

## 5. H4-A Frozen Executable Benchmark & FR-03 Anti-Leakage Governance

### 5.1 Frozen Package & Public-Safe Artifacts
- **Offline Harness (`src/video_scribe/privacy/benchmark_h4/`, 20 modules, zero network imports)**:
  - `manifest.py` / `taxonomy.py` / `gold.py` / `canaries.py`: Schema validation, `L1..L10` leakage taxonomy, gold-set integrity, synthetic canary scanner (`CANARY-H4A-*` / `.invalid` domains only).
  - `splits.py` (**`FR-03` Independent Per-Dimension Isolation**): Asserts strict disjointness independently across **`source_document_id`**, **`template_family_id`**, **`capture_device_id`**, **`scene_id`**, **`group_id`**, file hashes, **64-bit pHash Hamming distance (`<= 6`)**, and **5-gram text Jaccard (`>= 0.85`)**. Composite-tuple uniqueness never bypasses single-dimension overlap.
  - `metrics/{stats,detection,fidelity,performance,h7}.py`: Exact Wilson 95% CI, seeded paired bootstrap, abstain/error-in-denominator `Recall_all`/`FPR_all`, `INSUFFICIENT_SAMPLE` flagging for `n < 30`, pure-NumPy/stdlib PSNR/SSIM/CER/Table-F1/Formula-EM/Heading-F1, `FidelityGateEvaluator`, latency/RSS flatness budgets, and Mode `A/B/C/D` comparison metrics.
  - `runners/{smoke,local,holdout}.py` & `report.py`:
    - `smoke`: Strictly offline, reads only `benchmarks/h4a/manifests/dev_synth.json` (never opens `local/` or `holdout/`), evaluates `G1..G10` honestly (`PASS` / `FAIL` / `BLOCKED` — never marks unexecuted gates `PASS`).
    - `holdout`: Refuses execution unless `allow_holdout=True`, `FR-03` split isolation passes against `dev_synth` and `tuning_local`, AND an explicit evaluator attestation proves **strict per-subsystem disjointness (`implemented_subsystems ∩ evaluated_subsystems == ∅`)**.
- **Frozen Public-Safe Repo Artifacts (`benchmarks/h4a/`)**:
  - `README.md`, `canary_registry.json`, `rate_card.json`, `schema/dataset_manifest.schema.json`, `manifests/dev_synth.json`, `manifests/tuning_local.template.json`, `manifests/holdout_eval.template.json`.
  - `.gitignore` excludes `benchmarks/h4a/local/`, `benchmarks/h4a/holdout/`, and `benchmarks/h4a/gold/` so private real-world tuning/holdout media can never enter git.

### 5.2 Deterministic Smoke Lane Verification (`python -m video_scribe.privacy.benchmark_h4 smoke --json`)
- Execution time: **`~0.6s`** (budget `< 5s`), exit code `0`, `status: "ok"`.
- Canary & residual leak checks: `canary_leak_count = 0`, `z1_residual_leak_rate = 0.0`, `self_tests.canary_scanner = true`.
- `FR-03` split isolation self-test: `self_tests.split_isolation = true` across all 7 dimensions (`capture_device_id`, `group_id`, `phash64`, `scene_id`, `source_document_id`, `template_family_id`, `text_5gram_jaccard`).
- Hard gates `G1..G10`: **`4 PASS`** (`G2` canary leak, `G3` original mutation, `G5` B/C zero-media disclosure, `G9` field-scope equality), **`6 BLOCKED`** (`G1`, `G4`, `G6`, `G7`, `G8`, `G10` — honestly awaiting real H2/H3/H6/H7-B/C and sealed H4-B runs), **`0 FAIL`**.

---

## 6. Next Phase Authorization Gate (Pending Maintainer Approval)

No large-scale `H2 / H3 / H6 / H7-B/C` production feature coding will start and **no `git push` will execute** until the Maintainer approves:
1. H1-A/H1-B frozen contracts & convergence (`Open P0 = 0, Open P1 = 0` post Hydrogen cold-context R2 review).
2. H4-A executable benchmark & `FR-03` anti-leakage harness freeze.
3. Optional dependency extra proposals (`[privacy-qr]` `zxing-cpp`, `[privacy-provenance]` `c2pa-python`, `[privacy-asr]` `faster-whisper`) while keeping core dependencies at **0 additions**.
4. Authorization to proceed into `H2 + H3 + H6 + H7-B` implementation tracks (strictly preserving `H-T10` Docker and `H-T11` symlink debt tracking until unblocked in real environments).
