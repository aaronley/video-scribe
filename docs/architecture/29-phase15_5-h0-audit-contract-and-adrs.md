# 29 · Phase 15.5 — Privacy Shield Intelligence, Assurance & Architecture Hardening · H0 Audit, Master Contract & ADR Freeze (Frozen Rev 1.4)

> **Status**: `FROZEN / APPROVED (Rev 1.4 — Maintainer Approved + Hydrogen R4 ctx_2c8da680ce7f: APPROVE, Open P0 = 0 / Open P1 = 0 / Open P2 = 0)`  
> **Phase / Milestone**: **Phase 15.5** — H0 Independent Security Re-Audit, Baseline Freeze, H1/H4-A/H6/H7-A Pre-Research & Master Contract (`H0–H7`)  
> **Fixed Baseline Checkout SHA**: `439075ed9099ba0c9af76d52a7063fa6786d5aae` (branch `main`, 1 commit ahead of v0.5.0 `d78ab26cd413602f0577938bbb8b4f4836c261f2`)  
> **Verified Local Commits (Not Pushed)**:
> - H0 Remediation & Rev 1.2 Contract Commit: `a13c82f953fd5f47fafdead5dd7a8f490c03d804` (`13 files changed, +1745/-141`)
> - Requirements Spec Relocation Commit: `7db12e8952c8e542c1b669c0bf02ee7e172c9d68` (`docs/architecture/video-scribe-privacy-shield-spec.md` → `docs/requirements/privacy-shield/` + `video-scribe-phase-15.5-spec-v1.1.md`)
> **Orchestration Run**: Orca Run `run_e38854c74909`  
> **Lead Orchestrator & Author**: Neon (`gemini-4-neon` · `high`)  
> **Independent Audit, Remediation & Review History (Synchronized — FR-07)**:
> - W1 H0 Cold-Context Security Re-Audit (`439075ed`): Hydrogen (`ctx_8e7371f5915d`, `gemini-4-hydrogen` · `high`) — confirmed `1 P0 + 6 P1 + 6 P2` (`F-01..F-13`)
> - W2 H0 Baseline, Dynamic Probes & H1-01 Complexity Audit (`439075ed`): DeepSeek (`ctx_ce597e9f083f`, `opencode-go/deepseek-v4.1-flash`)
> - W3 H6 & H7-A Architecture Design (`439075ed`): Hydrogen (`ctx_f2c5dd83031e`, `gemini-4-hydrogen` · `high`)
> - W4 H4-A Benchmark Freeze & 114-Row Coverage Audit (`439075ed`): DeepSeek (`ctx_84447214673a`, `opencode-go/deepseek-v4.1-flash`)
> - W5 H0 Surgical Security Remediation (`F-01..F-07`, `F-09`): DeepSeek (`ctx_7b112e9f440c`, `CLOSED`)
> - W6 H0 Cold-Context Review R1: Hydrogen (`ctx_58d6a33dc68e`, `APPROVE_WITH_REVISIONS` — `Open P0 = 0, Open P1 = 3, Open P2 = 5`)
> - W7 H0 R1 P1+P2 Closure (`P1-1..P1-3`, `P2-1..P2-4`): DeepSeek (`ctx_e12292903fdf`, `CLOSED`)
> - W8 H0 Cold-Context Review R2 (`a13c82f9`): Hydrogen (`ctx_8d904aae407b`, **`APPROVE` — `Open P0 = 0, Open P1 = 0, Open P2 = 0`**)
> - Maintainer Gate Decision (`2026-12-04`): H0 Remediation `APPROVED`; `H-ADR-13` Z1+`payload_profile` `APPROVED`; OSS Hard-Veto Policy `APPROVED`; `H-ADR-01..16` Final Freeze `APPROVE_WITH_REVISIONS` (`FR-01..FR-07`); H1/H4-A/H6/H7-A Pre-Research `AUTHORIZED`; H0 Environment Debt (`H-T10`/`H-T11`) `REMAINS BLOCKED`
> - W9 Targeted Cold-Context Review R3 (`FR-01..FR-07`, Rev 1.3): Hydrogen (`ctx_f49a31613345`, `APPROVE_WITH_REVISIONS` — `Open P0 = 0, Open P1 = 1 [§7.2 H4-B evaluator independence], Open P2 = 3`)
> - W10 Targeted Cold-Context Review R4 (Rev 1.4): Hydrogen (`ctx_2c8da680ce7f`, **`APPROVE` — `Open P0 = 0, Open P1 = 0, Open P2 = 0`** → `H-ADR-01..H-ADR-16` **FROZEN**)
> **Governing Specifications**:
> - [docs/requirements/privacy-shield/video-scribe-privacy-shield-spec.md](../requirements/privacy-shield/video-scribe-privacy-shield-spec.md) (`VS-PRIVACY-SHIELD-SPEC v1.0.0` — Long-term safety invariants, `PR-001..PR-020`, `T01..T30`)
> - [docs/requirements/privacy-shield/video-scribe-phase-15.5-spec-v1.1.md](../requirements/privacy-shield/video-scribe-phase-15.5-spec-v1.1.md) (`Phase 15.5 v1.1` — `H0–H7`, `PH15-001..PH15-018`, `H-T01..H-T46`, `H-ADR-01..H-ADR-16`)
> **Upstream Frozen Contracts**: [19-privacy-shield-p0-contract.md](19-privacy-shield-p0-contract.md), [21-privacy-shield-p2-contract.md](21-privacy-shield-p2-contract.md), [23-privacy-shield-p3-contract.md](23-privacy-shield-p3-contract.md), [26-privacy-shield-p3_1-contract.md](26-privacy-shield-p3_1-contract.md), [27-privacy-shield-p4-contract.md](27-privacy-shield-p4-contract.md), [28-privacy-shield-p4-closure-report.md](28-privacy-shield-p4-closure-report.md)

---

## 1. H0-01 Baseline Manifest, Evolution Delta & Platform Evidence

### 1.1 Repository & Host Snapshot

| Field | Verified Value at H0 Baseline | Notes |
| :--- | :--- | :--- |
| **Git Branch / SHA** | `main` @ `439075ed9099ba0c9af76d52a7063fa6786d5aae` | 1 commit ahead of v1.1 reference `d78ab26` (`v0.5.0`) |
| **Delta (`d78ab26` → `439075e`)** | `feat(export,stitching,privacy): reuse clean Z1 figures, heal multi-block overlaps, and wire local offline OCR` (+3,708 / -410 across 22 files) | Added `privacy/figure_reuse.py` (474L), `resolve_local_ocr_provider` in `privacy/ocr_adapter.py`, multi-block overlap healing in `stitching/healer.py`, CLI `--local-ocr` & `--prefer-clean-figures` |
| **Pre-Existing Working Tree** | Resolved in commit `7db12e8` (`docs/architecture/video-scribe-privacy-shield-spec.md` → `docs/requirements/privacy-shield/`); untracked `gpt审计包/` untouched | Clean tracked history; zero push executed |
| **SQLite Schema Version** | `SCHEMA_VERSION = 6` (`src/video_scribe/state/store.py`) | 7 Privacy Shield tables + `EXPIRE`/`CLEANUP` audit events |
| **Privacy Package Size** | 29 `.py` modules, **17,017 LOC** (15,193 SLOC), 495 functions | See §4.1 H1-01 complexity baseline |
| **Host Hardware & OS** | Windows 11 x64 (`10.0.26300.0`), Intel Core Ultra 7 265K (20 threads), 31.4 GiB RAM, **NVIDIA GeForce RTX 5070 Ti (16,303 MiB VRAM)** | Python `3.12.13` (uv-managed CPython), `uv 0.12.3`, FFmpeg `8.1.2`, Pandoc `3.6.4`, Edge `158.0.4370.45` |

### 1.2 Post-Remediation Host Verification Results (After W5 + W7 Closure of `F-01..F-07`, `F-09`, `P1-1..P1-3`, `P2-1..P2-4`)

| Check | Exact Command (Host CPython 3.12.13) | Exit Code | Verified Result |
| :--- | :--- | :---: | :--- |
| **Lint** | `uv run ruff check src tests packaging` | `0` | `All checks passed!` (0 errors) |
| **Type Check (4-Matrix)** | `python -m mypy --config-file pyproject.toml --platform {win32,linux} --python-version {3.11,3.12}` | `0` (4/4) | `Success: no issues found in 75 source files` |
| **AST, M2 & H0 Adversarial Suite** | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m pytest tests/unit/test_privacy_egress_static_guard.py tests/unit/test_phase14_m2.py tests/adversarial/test_privacy_h0_remediation.py -v -rs` | `0` | **72 passed, 2 skipped, 0 failed** (45 AST + 8 M2 + 19 H0 passed + 2 H0 symlink tests skipped on non-admin Windows) |
| **Full Host Pytest Suite** | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m pytest tests/unit tests/adversarial tests/integration -q -rs` | `0` | **1,641 passed, 11 skipped, 0 failed** (1,652 collected, 2m37s; 0 regressions) |
| **Synthetic Benchmark (8 Scenarios)** | `VIDEO_SCRIBE_NO_STUDIO_FALLBACK=1 python -m video_scribe benchmark --work-dir <temp> --json` | `0` | **8/8 PASS** (`text_recall=1.0`, `dup_rate=0.0`, `table/code/latex=1.0`, `peak_rss_mb=118.19..170.47`) |
| **Lockfile Integrity** | `uv lock --check` | `0` | `Resolved 64 packages in 1ms` (untouched) |
| **Docker `--network=none` (H0-06)** | `docker version` / `docker info` | `1` | **`BLOCKED`** — Docker Desktop Linux engine pipe `//./pipe/dockerDesktopLinuxEngine` not running. Never marked PASS; remains open release gate until executed on running Docker daemon. |

> *Pre-remediation baseline at `439075ed` was `1,622 passed, 9 skipped, 0 failed` (1,631 collected); H0 remediation added 21 behavioral adversarial tests in `tests/adversarial/test_privacy_h0_remediation.py` (+19 passed on host, +2 Windows symlink tests exercised on Linux CI).*

### 1.3 Exact Skip Ledger (`9` Baseline @ `439075ed` + `2` New H0 Lock-File Symlink Skips = `11` Total @ `a13c82f9`)

> Note: W4 corrected the historical P4 report arithmetic. At `439075ed` (1,631 collected), the 9 skips were **7 Windows symlink-privilege skips + 1 POSIX-permission skip + 1 Windows `?` filename skip** (6 symlink + 1 POSIX within 707 privacy tests). At `a13c82f9` (1,652 collected), H0 remediation added 2 new symlink adversarial tests (items 10–11 below), giving **11 skips total (9 Windows symlink + 1 POSIX + 1 Windows `?`)**:

1. `tests/unit/test_phase14_5_ci_and_batch.py::test_resolve_job_dirs_rejects_symlinked_child` — symlink privilege required
2. `tests/unit/test_privacy_governance_p4.py::test_dangling_system_symlink_locks_and_never_falls_back` — symlink privilege required
3. `tests/unit/test_privacy_governance_p4.py::test_target_symlink_is_rejected` — symlink privilege required
4. `tests/unit/test_privacy_governance_p4.py::test_world_writable_policy_is_rejected_for_system_source` — `@pytest.mark.skipif(os.name == "nt")` (POSIX mode bits)
5. `tests/unit/test_privacy_proxy_p4.py::test_symlinked_ca_bundle_blocks_egress` — symlink privilege required
6. `tests/unit/test_privacy_retention_p4.py::test_secure_delete_file_unlinks_symlink_only` — symlink privilege required
7. `tests/unit/test_privacy_retention_p4.py::test_secure_delete_file_rejects_symlinked_parent` — symlink privilege required
8. `tests/unit/test_privacy_ui_cli_p4.py::test_privacy_audit_export_rejects_symlink` — symlink privilege required
9. `tests/adversarial/test_phase3_adversarial.py::test_question_mark_filenames_are_percent_encoded_in_payload` — Windows forbids `?` in filenames
10. `tests/adversarial/test_privacy_h0_remediation.py:805` (`test_mapping_save_rejects_symlinked_lock_file` — symlinked `.mappings.enc.lock` rejected on `save()`) — symlink privilege required
11. `tests/adversarial/test_privacy_h0_remediation.py:820` (`test_mapping_save_rejects_symlinked_envelope_path` — symlinked `mappings.enc` envelope rejected on `save()`) — symlink privilege required

**Platform Action (H0-06 / H-T10 & H-T11 — `REMAINS BLOCKED`)**:
- Linux CI results **MUST NOT** substitute for Windows-specific security mechanisms (Windows NTFS reparse points/junctions, `SHGetFolderPathW`, Windows DACL boundaries, `msvcrt.locking`).
- Authorized unblock tasks: (a) Docker Desktop real-machine `--network=none` execution (`H-T10`); (b) Windows Developer Mode or symlink-capable Windows runner (`H-T11`); (c) Linux CI POSIX permission & symlink runs; (d) dedicated non-admin Windows junction / `IO_REPARSE_TAG_MOUNT_POINT` adversarial verification. All remain **`BLOCKED`** (never marked `PASS`) until real execution evidence is recorded; H1/H4-A/H6/H7-A work not dependent on them proceeds in parallel, but final security & release gates cannot close while any item stays `BLOCKED`.

---

## 2. H0 Independent Security Re-Audit Ledger (`PS-01..PS-15` & `F-01..F-13`)

### 2.1 Reconciliation of Spec v1.1 §2 `PS-01..PS-15` Against `439075ed`

| ID | v1.1 §2 Item | Verified Evidence at `439075ed` | Classification | Disposition |
| :--- | :--- | :--- | :--- | :--- |
| **PS-01** | Final image check in `validator.py` lacks independent pixel/OCR recheck | `validator.py:318-356` originally missed `icc_profile`/container checks (`F-02`) and still lacks pixel/OCR scanning | `CLOSED_DEFECT` (`F-02` P1 @ `a13c82f9`) + `CONFIRMED_CAPABILITY_GAP` (pixel/OCR) | **`CLOSED_IN_H0`** (`F-02`: `verify_image_metadata_clean`); **`H2_TRACKED`** (independent pixel/OCR/QR recheck) |
| **PS-02** | `semantic_engines.py` 7-lang rules/dict != open NER/semantic understanding | `semantic_engines.py:1-891` is pure regex/dictionary/NFKC rules; no statistical/neural NER or local LLM semantic classifier | `CONFIRMED_CAPABILITY_GAP` | **`H2_TRACKED`** (Presidio/local NER + L3 local VLM/LLM classifier) |
| **PS-03** | `ocr_adapter.py` only optional RapidOCR; lacks multi-backend detection system | `ocr_adapter.py:1-321` wraps optional `rapidocr-onnxruntime` only; no multi-backend capability/weight-digest registry | `CONFIRMED_CAPABILITY_GAP` | **`H1_H2_TRACKED`** (unified detector protocol + PaddleOCR/RapidOCR/Sidecar registry) |
| **PS-04** | `visual_detector.py` / `watermark_cleaner.py` limited generalization & unknown-mark risk | `visual_detector.py` (1,585L) & `watermark_cleaner.py` (452L) lack signal-taxonomy admission gate (`ImplicitSignalCategory`) & post-restoration fidelity rollback | `CONFIRMED_CAPABILITY_GAP` | **`H4_H6_TRACKED`** |
| **PS-05** | `validator.py` raw audio blocked by default; when allowed, multipart filename check != audio semantic recheck | `validator.py:358-414` blocks by default (`allow_raw_audio_upload=False`), and when allowed checks only `audio.<ext>` + non-file fields; zero acoustic/ASR semantic inspection | `HYPOTHESIS_PROVEN` + `CONFIRMED_CAPABILITY_GAP` | Keep default `False` fail-closed; **`H3_TRACKED`** (local ASR -> text sanitize -> recheck) |
| **PS-06** | `gateway.py` DNS pre-check vs `HTTPTransport` actual socket binding | **`F-01` (`P0`)**: `_resolve_and_validate` & `_resolve_proxy_spec` discarded validated IPs; `httpx`/`httpcore` performed a fresh OS `getaddrinfo` (DNS rebinding TOCTOU); proxy pool keyed solely by `proxy_url`; plus **`F-03` (`P1`)** unbracketed IPv6 in `policy._canonical_url` | **`HYPOTHESIS_PROVEN` + `CONFIRMED_DEFECT` (`P0` / `P1`)** | **`CLOSED_IN_H0` (W5 + W7)** — sync+async DNS-pinning `httpcore` backend (fail-closed on missing route) + pool lock/drift eviction + IPv6 brackets, verified by real loopback sync & async tests |
| **PS-07** | `config/privacy_default.yaml` strict vs legacy `config/default.yaml` privacy off (ADR-03) | Confirmed intentional compatibility behavior (`config/default.yaml` `privacy.enabled: false`); cognitive/UX migration risk | `CONFIRMED` (Design Trade-off, non-defect) | **`H5_TRACKED`** (`H-ADR-08` safe-default UX & Studio risk pre-scan) |
| **PS-08** | `keystore.py` / `pseudonymizer.py` rotation, crash recovery, concurrency & identity isolation | **`F-07` (`P1`)** cross-process save race & crash version reuse fixed in `a13c82f9`; Windows ACL boundaries & local Studio self-attested `grantor_role` without org lock remain tracked; 8-thread approval CAS proven safe (1 winner / 7 denials) | `CLOSED_DEFECT` (`F-07` P1 @ `a13c82f9`) + `CONFIRMED_CAPABILITY_GAP` | **`CLOSED_IN_H0`** (`F-07` cross-process lock + on-disk version floor); **`H5_TRACKED`** (key rotation, Windows DACL & identity trust model) |
| **PS-09** | P4 Docker `--network=none` runtime evidence missing + Windows skipped tests | Docker daemon stopped (`BLOCKED`); 7 symlink + 1 POSIX + 1 `?` filename skips verified at `439075ed` | `CONFIRMED` (Historical Verification Debt) | **`H0_BLOCKED` / `H4_TRACKED`** (must execute before H4-B/Release; never marked PASS without run) |
| **PS-10** | Independent real-world holdout & stratified recall/FPR/fidelity evidence insufficient | Only 8 synthetic scenarios with aggregate booleans; 0 independent holdout datasets or Wilson CIs | `CONFIRMED_CAPABILITY_GAP` | **`H4_TRACKED`** (H4-A freeze now; H4-B independent evaluation) |
| **PS-11** | `visual_detector` 1,585L, `engine` 1,298L, `gateway` 1,181L, `pseudonymizer` 1,004L complexity | Verified by W2 AST audit: 29 privacy modules / 17,017 LOC, 2 intentionally lazy-broken cycles, duplicate `_parse_utc` (×5), `_tighten` (×3), `_count_properties` (×2); `sanitize_frame_to_z1` (310L) & `prepare_job` (241L) are top hotspots | `CONFIRMED` (Maintainability Debt) | **`H1_TRACKED`** (characterization tests + targeted deduplication & boundary convergence) |
| **PS-12** | Task-level minimal projection, cross-page correlation, cloud response recheck, vendor governance | `projection.py` lacks task kinds, cumulative cross-page counters, untrusted response merge, and vendor metadata governance | `EXTENSION` | **`H3_H5_H7_TRACKED`** |
| **PS-13** | Implicit visual signal research, risk detection & authorized restoration | Zero C2PA/JUMBF parsing, zero steganography evaluation, no H6 admission/fidelity gates on `enhance.py`/`watermark_cleaner.py` | `EXTENSION` | **`H6_TRACKED`** |
| **PS-14** | QR/barcode, identity regions, screenshot UI chrome, complex hidden doc objects | Zero QR/barcode detector (`H-T27`), no UI chrome/address-bar detector; native PDF/Office adapters exist and pass T03/T04/H-T14 | `CONFIRMED_CAPABILITY_GAP` (QR/UI) + `PARTIAL` (Docs) | **`H2_H3_H4_TRACKED`** |
| **PS-15** | `projection.py` & `structured_first: true` vs strict no-media H7 workflow | Confirmed by W3 & W4: `projection.py` has **0 runtime call sites** in `pipeline*.py`/`recognition/*` (test-only!), allows figure data URIs (`allow_authorized_figure_crops: true`), and lacks `ProcessingProfile` A/B/C/D enforcement | `CONFIRMED_CAPABILITY_GAP` + `EXTENSION` | **`H1_H3_H7_TRACKED`** (`H-ADR-13..16`, H7-A/B/C) |

### 2.2 Newly Discovered H0 Security Findings (`F-01..F-13` from Cold-Context Audit W1)

| Finding | Severity | Status | File & Line (`439075ed`) | Summary & Disposition |
| :--- | :---: | :---: | :--- | :--- |
| **F-01** | **P0** | `CLOSED_IN_H0` | `privacy/gateway.py` | Decoupled DNS pre-check vs `httpcore` TCP dial + proxy pool keying + sync/async IP-drift eviction (`P1-1`/`P2-1`/`P2-2`) → **CLOSED (W5 + W7)** |
| **F-02** | **P1** | `CLOSED_IN_H0` | `privacy/validator.py` | `_check_data_image` now delegates to `verify_image_metadata_clean(raw)` catching `icc_profile` & container metadata → **CLOSED (W5 · R1 PASS)** |
| **F-03** | **P1** | `CLOSED_IN_H0` | `privacy/policy.py` | `_canonical_url` now brackets IPv6 literals (`[::1]:8100`) → **CLOSED (W5 · R1 PASS)** |
| **F-04** | **P1** | `CLOSED_IN_H0` | `pipeline_import_export.py`, `pipeline_revision.py` | `sanitized` jobs in `import_batches` & `revise` now use `resolve_verified_z1_frame_paths` → **CLOSED (W5 · R1 PASS)** |
| **F-05** | **P1** | `CLOSED_IN_H0` | `pipeline_scan_extract.py` | `_privacy_view_shareability` now verifies non-offline, non-revoked SQLite authorization, expiry, and `PolicyEngine.evaluate_findings(...) == ALLOW` (`P1-3`) → **CLOSED (W5 + W7)** |
| **F-06** | **P1** | `CLOSED_IN_H0` | `web/routes_jobs.py`, `web/privacy_views.py` | Private job frame requests strictly serve verified Z1 (`no-store`), exclude `keyframes/`/`selected_frames/`, and catch crafted-ID `ValueError`/`FileNotFoundError` returning `403` `no-store` (`P1-2`); `job_store_views.py` untouched at `899L/900L` → **CLOSED (W5 + W7)** |
| **F-07** | **P1** | `CLOSED_IN_H0` | `privacy/pseudonymizer.py` | Cross-process `msvcrt`/`fcntl` lock (`O_NOFOLLOW` + `S_ISREG` + Windows first-create guard + symlink rejection, `P2-3`) + on-disk version floor → **CLOSED (W5 + W7)**; Windows NTFS ACL hardening tracked to H5-03 |
| **F-08** | **P2** | `DEFERRED_P2_TRACKED` | `tests/unit/test_privacy_egress_static_guard.py:18-33` | AST egress guard omits `ssl`, `ftplib`, `smtplib`, `xmlrpc.client`, `asyncio.create_connection`, `multiprocessing.connection` → **`H1_TRACKED`** |
| **F-09** | **P2** | `PARTIAL_CLOSED_IN_H0` | `export/pdf.py`, `export/mermaid_render.py`, `Dockerfile:18,31` | `--no-proxy-server` **CLOSED in `a13c82f9`** (R1/R2 PASS); `Dockerfile` `VIDEO_SCRIBE_BROWSER_NO_SANDBOX=1` & `0.0.0.0` hardening profile → **`H5/H0-07_TRACKED`** |
| **F-10** | **P2** | `DEFERRED_P2_TRACKED` | `privacy/gateway.py:419-444, 484, 693` | In-process `ValidationResult` unsigned; `dispatch_nonce` not bound to HMAC/SQLite; `save_privacy_validation` outside approval transaction → **`H1_H2_TRACKED`** (`FR-01` enforces trusted provenance) |
| **F-11** | **P2** | `DEFERRED_P2_TRACKED` | `privacy/governance.py:104-121` | `_reject_unsafe_path` checks `path.parent` & `path`, not higher ancestor symlinks; Windows skips writable check → **`H1_H5_TRACKED`** |
| **F-12** | **P2** | `DEFERRED_P2_TRACKED` | `privacy/engine.py:1140-1157`, `web/privacy_views.py:305-381` | Approval preview checks synthetic metadata summary rather than final wire prompt/envelope → **`H3_H5_H7_TRACKED`** (`H-T44`) |
| **F-13** | **P2** | `DEFERRED_P2_TRACKED` | `cli.py:825-1035`, `mcp/server.py:1368, 1914` | CLI `export`/`report` lack `--privacy-*` flags; MCP `_read_private_document_resource` passes `known_canaries=()` → **`H5_TRACKED`** |

---

## 3. H0-02 & H0-07 Egress Inventory & High-Security Deployment Boundary

- **Direct HTTP Egress (`EG-01`..`EG-08`)**: Re-verified at `439075ed` — `src/video_scribe/privacy/gateway.py` remains the **sole** module constructing `httpx.Client` / `httpx.AsyncClient` / transports (45 AST static guards passing). With `F-01` fixed in H0, TCP socket dials are pinned directly to pre-validated IP literals inside `httpcore`'s `NetworkBackend.connect_tcp`, closing the DNS-rebinding TOCTOU window while preserving TLS SNI and HTTP `Host`.
- **Indirect / Subprocess / Local-Service Egress (`EG-09`..`EG-18` + `EG-19`)**:
  - `EG-14` Pandoc: enforces `--sandbox` + remote URL stripping; refuses unsandboxed Pandoc under privacy mode.
  - `EG-11` Chromium: enforces strict CSP + `--host-resolver-rules` + (after H0 `F-09`) `--no-proxy-server`.
  - `EG-18` FFmpeg/FFprobe: validates local canonical file paths (`validate_local_media_path`); H1/H3 will add `-protocol_whitelist file,pipe` defense-in-depth.
  - `EG-19` **Third-Party Python/Native Wheels** (e.g., `rapidocr-onnxruntime`, future `c2pa-python`, `docling`, `faster-whisper`): Python AST guards cannot inspect compiled native extensions or transitive wheel code. Therefore, **application-layer gateways are NOT a substitute for OS network isolation**.
- **High-Security Deployment Reference Profile (H0-07 / H-ADR-03)**:
  1. Run offline extraction / OCR / document-parsing / export jobs inside an OS network-isolated container or namespace (`docker run --network=none`, non-root UID `10001`, `--read-only` root FS, writable volumes scoped strictly to `/data/work` and `/data/output`).
  2. Pre-bake verified model weights (`SHA-256` pinned) into read-only layers; set offline env flags (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, etc.) for any optional local model runtime.
  3. Bind Web Studio strictly to `127.0.0.1` unless behind an authenticating TLS reverse proxy; enable Chromium sandboxing whenever host seccomp/user-namespaces permit.

---

## 4. H1 Architecture Convergence & Open-Source Reuse Ledger

### 4.1 H1-01 Complexity & Coupling Baseline (W2 AST Audit)

- **Scale**: 29 modules in `src/video_scribe/privacy/`, **17,017 LOC**, 495 functions.
- **Top LOC Modules**: `visual_detector.py` (1,585L), `engine.py` (1,298L), `gateway.py` (1,181L), `pseudonymizer.py` (1,004L), `semantic_engines.py` (891L), `metadata.py` (859L).
- **Top Function Hotspots**: `sanitize_frame_to_z1` (310L), `PrivacyEngine.prepare_job` (241L), `_detect_p1_findings` (208L), `attenuate_faint_watermarks` (188L), `_inspect_opened_image` (168L), `detect_repeated_visual_marks` (153L).
- **Import Graph**: Zero import-time circular dependencies (2 intentionally lazy-broken internal cycles: `semantic_detector ↔ semantic_engines` and `adapters/__init__ ↔ adapters/base`; 1 lazy cross-package cycle `benchmark ↔ privacy/benchmark_privacy`).
- **SQLite Single-Writer Integrity**: 60 SQLite write/pragma calls across only 2 files (`state/store.py` = 59, `privacy/retention.py` = 1 `PRAGMA query_only = ON`).
- **H1 Consolidation Targets** (with characterization tests FIRST — zero mechanical LOC splitting):
  1. Deduplicate `_parse_utc` (5 copies, 4 identical), `_tighten` (3 identical copies), and `_count_properties` (2 identical copies in `docx.py`/`pptx.py`) into `privacy/_shared.py` (or `privacy/models.py`).
  2. Freeze shared detector/parser protocol (`DetectorBackend`, `LocalParserBackend`, `ProvenanceVerifier`) and shared `DetectorBundleDigest` cache-key binding (closing `H-T24`).
  3. Preserve `web/server.py < 400L` and M2 `≤ 900L` / `≤ 150L` guardrails (`web/job_store_views.py = 899L`, `web/job_manager.py = 899L` — **ZERO line additions permitted**; all new Web logic goes in `web/routes_privacy.py`, `web/privacy_views.py`, `web/privacy_governance_views.py`, or new dedicated modules).

### 4.2 H1-03 Open-Source Candidate Ledger & Hard-Veto Scoring Rubric

**Frozen Evaluation Rubric (H1-04)**: Capability & Fidelity **30%**, Security & Offline Verifiability **25%**, License & Redistribution **15%**, Maintainability & Supply Chain **15%**, Latency / Memory / Footprint **10%**, Migration Cost **5%**. **Security/Offline** and **License** are **HARD VETOS** (cannot be compensated by total score). **No candidate is marked `ADOPTED` until offline PoC passes on fixed H4-A samples.**

| Candidate | Primary-Source License Check | Model / Data / Binary Caveats | Track | H0/H1 Disposition |
| :--- | :--- | :--- | :---: | :--- |
| **OpenCV / Pillow / NumPy** *(existing)* | Apache-2.0 / MIT-CMU / BSD | Already core dependencies; 100% offline | H1/H2/H6 | **RETAIN (Baseline)** |
| **`pypdf` / `pdfplumber` / `python-docx` / `python-pptx`** *(existing `[docs]`)* | BSD-3 / MIT / MIT / MIT | Installed in `.venv`; 100% offline; zero AGPL | H3/H7 | **RETAIN (Low-overhead native baseline)** |
| **`cryptography` + OS `keyring`** *(existing `[privacy]`)* | Apache-2.0 OR BSD-3 / MIT | AES-256-GCM + HKDF-SHA256; no custom crypto | H5 | **RETAIN** |
| **`rapidocr-onnxruntime`** *(existing `[ocr]`)* | Apache-2.0 (`1.4.4` installed) | Bundled ONNX models; must verify zero runtime download under `--network=none` | H2 | **RETAIN (Tier-1 CPU OCR baseline)** |
| **PaddleOCR / PP-StructureV3** | Apache-2.0 (code) | Model weights & offline bundle must be pinned by SHA-256; prefer existing Sidecar (`recognition/sidecar.py`) | H2/H7 | **POC_PRIORITY_1 (Optional Sidecar / Extra)** |
| **Docling / Docling Core** | MIT (LF AI & Data Foundation) | Verify transitive deps, model weights, offline cache path (`artifacts_path`) & Windows wheel size | H3/H7 | **POC_PRIORITY_1 (Compare vs native + PaddleOCR; adapt to existing IR — do NOT replace IR)** |
| **Presidio** (`data-privacy-stack/presidio`) | MIT | English spaCy defaults insufficient for `zh`; evaluate recognizer architecture + custom `zh`/7-lang rules | H2 | **POC_PRIORITY_1 (Compare vs existing `semantic_engines.py`)** |
| **`c2pa-python` / `c2pa-rs`** | MIT OR Apache-2.0 dual-license | Supports pure-offline PEM trust-anchor verification via `Context`/`Settings`/`Reader`; verify zero network OCSP/TSA calls under `--network=none` | H6 | **POC_PRIORITY_2 (Optional `[provenance]` extra)** |
| **Aletheia** (`daniellerch/aletheia`) | MIT (code) | Sub-dependencies & pretrained weights require separate audit; **expose read-only detection only — exclude attack/extraction modules from production** | H6 | **POC_PRIORITY_2 (Research-only offline benchmark first)** |
| **ZXing-C++** (`zxing-cpp`) | Apache-2.0 | Pure-local C++/Python QR & barcode decoding; zero URL fetching | H2 | **POC_PRIORITY_3 (Optional extra / lightweight adapter)** |
| **`faster-whisper`** | MIT (code) | CTranslate2 Whisper weights must be pre-staged locally with SHA-256 pin; forbid auto-download | H3 | **POC_PRIORITY_3 (Optional `[asr]` extra)** |
| **`scikit-image`** (`skimage.restoration`) | BSD-3-Clause | Adopt ONLY if H6 PoC proves statistically significant CER/fidelity improvement over OpenCV baseline within latency/size budget | H6 | **POC_PRIORITY_4 (Conditional)** |
| **Table Transformer** (`microsoft/table-transformer`) | MIT (code & HF weights) | Verify PubTables-1M training/eval data license separately; evaluate ONLY if Docling/PaddleOCR fail table TEDS/GriTS gate | H7 | **POC_CONDITIONAL (Tier-2 specialist)** |
| **OmniDocBench** | Apache-2.0 (framework) | Third-party source documents in subsets require separate redistribution audit; adopt **metrics/methodology only** in H4-A, do not bundle unverified raw docs | H4/H7 | **METHODOLOGY_REUSE_ONLY** |
| **HanLP** | Apache-2.0 (core code) | Specific pretrained models / hosted APIs carry non-commercial (CC BY-NC-SA 4.0) restrictions → forbid non-commercial weights & remote REST API | H2 | **DEFER / STRICT_AUDIT_IF_NEEDED** |
| **MinerU** (`opendatalab/MinerU`) | **Custom MinerU Open Source License** (Apache-2.0 base + commercial revenue threshold!) | **NOT standard OSI Apache-2.0**; license hard-veto prevents bundling in Apache-2.0 core/portable distribution | H3/H7 | **ISOLATE_EXTERNAL_SIDECAR_ONLY (Never bundle)** |
| **OpenStego** | **GPL-2.0** | Copyleft conflict with Apache-2.0 | H6 | **REJECT_FOR_PRODUCT (Reference-only if needed)** |
| **PyMuPDF (`fitz`)** | **AGPL-3.0** | Hard-banned by existing AST + `pyproject.toml` guard | H3/H7 | **PERMANENTLY_BANNED** |
| **OPA / Cedar** | Apache-2.0 | Evaluate ONLY if `privacy/policy.py` cannot satisfy a proven H5 requirement | H5 | **DEFER** |

---

## 5. Frozen ADR Proposals (`H-ADR-01` .. `H-ADR-16`)

| ADR | Title | Concrete Architectural Decision (For Cold-Context Review & Maintainer Freeze) |
| :--- | :--- | :--- |
| **H-ADR-01** | Phase Scope & Baseline Evolution | Phase 15.5 (`H0–H7`) builds strictly on `main @ 439075ed` (incorporating `figure_reuse.py`, `ocr_adapter.py`, multi-block healing). All `PR-001..20` & `T01..30` remain non-regression invariants; `P0–P4` are verified & surgically hardened (`F-01..F-07`), never rewritten from scratch. |
| **H-ADR-02** | Independent Validation Responsibility & Evidence Binding *(Updated FR-01)* | `PrivacyValidator` (`L4`) must never trust Stage-2 `Sanitizer` completion flags. H0 closes `F-02` (`verify_image_metadata_clean` on wire images); H2 adds independent pixel/OCR/QR/semantic residual re-verification using an independent evidence path. `ValidationResult` gains additive `evidence: ValidationEvidence \| None = None` (`artifact_digests`, `validation_profile`, `validator_versions`, `model_digests`, `coverage_status`, `expires_at_utc`, `issuer_mac_hex`/trusted validator provenance). **FR-01 Hard Invariant**: Whenever `ValidationEvidence` is **missing, expired (`expires_at_utc <= now`), has `coverage_status != COMPLETE`, mismatches `request_sha256`/`policy_fingerprint`, or originates from an untrusted/unverified source**, `PrivacyGateway.issue_approval()` and dispatch **MUST default-deny (fail closed)** for any Phase 15.5 profile/contract requiring independent evidence. **Legacy approvals (`evidence is None`) and pre-Phase-15.5 caches MUST NEVER bypass the new contract** — upgrading or switching into a Phase 15.5 validation profile immediately invalidates legacy approvals and caches (`STALE_POLICY`). |
| **H-ADR-03** | Network Egress, DNS/TLS Pinning & Process Isolation | `PrivacyGateway` pins pre-validated IPs directly into `httpcore`'s `NetworkBackend.connect_tcp` via request-scoped `ContextVar` (preserving TLS SNI & HTTP `Host`, zero second `getaddrinfo`), keys proxy pools by `(proxy_url, ca_bundle_path, resolved_ips)`, and evicts pooled transports on IP or `policy_fingerprint` drift (`F-01`/`F-03`). Chromium enforces `--no-proxy-server` (`F-09`). Process/OS isolation (`--network=none`, non-root, read-only root FS) is mandatory for true air-gapped guarantees because Python AST guards cannot police native wheels (`EG-19`). |
| **H-ADR-04** | Unified Detector Protocol, Weight Digests & Failure Semantics | Introduce additive `SupportStatus`, `ObservationStatus`, `DetectionEvidence` in `schemas/privacy.py` (with `PrivacyFinding.evidence_id` link). **Invariant**: `UNSUPPORTED` / `UNAVAILABLE` / `ERROR` can NEVER emit `NOT_DETECTED` (enforced by Pydantic `model_validator`). Extend `PrivacyContext` with `processing_profile`, derived `payload_profile` (`FR-06`), `task_kind`, `validator_profile`, `local_parser_version`, `detector_bundle_digest` (backend ID + model weight SHA-256) so any backend/weight/profile/payload-profile change immediately invalidates approvals and v2 caches (`H-T24`, `H-T35`). |
| **H-ADR-05** | Open-Source Reuse vs Minimal Self-Build Policy | Follow the §4.2 hard-veto matrix: retain OpenCV/Pillow/`[docs]`/`cryptography`/RapidOCR; PoC PaddleOCR, Docling, Presidio, `c2pa-python`, Aletheia (offline research-only), ZXing-C++, `faster-whisper`, `scikit-image` on identical H4-A fixtures; keep all heavy models as optional extras/sidecars; ban AGPL/GPL & isolate custom-licensed MinerU as external sidecar only. Self-build is authorized ONLY after documenting both a real coverage gap and candidate failure/veto. |
| **H-ADR-06** | Task Projection, Cross-Page Risk & IR Dual Views | Preserve `MergedDocument` as sole SSOT (`view_kind="sanitized"` persisted; `local_full` derived in-memory only via `restore_locally()`, never written to `state.db`). Extend `projection.py` into the shared H3/H7 task projection engine with cross-page sliding-window semantic combination checks (`H-T15`) and H0 `F-05` gating (`shareable_external=False` under `offline` or missing authorization). |
| **H-ADR-07** | Keystore, Concurrency, Crash Recovery & Identity Trust Chain | H0 `F-07` adds cross-process advisory file locking + on-disk version floor to `EncryptedMappingStore.save()`. H5 adds key rotation/re-encryption, Windows NTFS DACL transparency/hardening, and an explicit identity trust model documenting that local self-attested `grantor_role` without OS org-lock/IdP is NOT enterprise authentication. |
| **H-ADR-08** | Safe-Default Experience & ADR-03 Migration | Legacy `config/default.yaml` keeps `privacy.enabled: false` to protect existing CLI workflows and 1,622 tests. H5 introduces explicit risk pre-scan banners in Web Studio new-job flows, clear destination/data-scope confirmation on first external egress, explicit H7 processing-profile selection (preferring `structured_only`/`task_minimal`/`local_only` for new Privacy Shield tasks), and zero silent downgrade on persisted privacy jobs. |
| **H-ADR-09** | Implicit Visual Signal Taxonomy, Research/Prod Isolation & Bounds | Define `ImplicitSignalCategory` (9 classes) & `DetectionEvidence`. Strictly separate H6 research benchmarks (Aletheia offline detection-only; zero attack/extraction modules in production wheels) from production risk gates. Unknown/protected/tracing/stego signals NEVER enter attenuation or removal; `NOT_DETECTED != ABSENT`. |
| **H-ADR-10** | Authorized Ordinary Restoration & Own-Mark Source Reconstruction *(Updated FR-02)* | Enforce a 2-stage H6 admission gate before `ingest/enhance.py` or `watermark_cleaner.py` runs: Stage A excludes restricted/protected/unknown/C2PA-invalid/stego frames; Stage B requires physical camera-defect consistency (forbidding FFT notch on clean digital screenshots) + mandatory post-restoration `verify_restoration_fidelity`. **FR-02 Hard Invariants**: (1) **Trusted Grantor Identity & Issuer Authority Verification**: `IssuerMarkChangeAuthorization` requires verified `owner` or `org_admin` authority bound to an active organization-locked policy or trusted local/org issuer registry (`user_confirmed` and unverified local self-attestation without org-lock/IdP backing are structurally rejected for third-party or org-governed marks; issuer identity, mark family scope, expiry, and revocation are verified before any own-mark substitution or revert executes). (2) **Restricted Local-Only Failure Rollback**: If restoration fails (`RESTORATION_FIDELITY_FAILED`, parity mismatch, or runtime error), the pipeline **MUST discard restored pixels and return ONLY to restricted local state (`LOCAL_ONLY` or `REVIEW` with 0 outbound requests)** — it **MUST NEVER** fall back to uploading the raw Z0 original externally. Clean-source substitution always takes precedence over attenuation; zero untraceability metrics permitted. |
| **H-ADR-11** | H4-A Independent Holdout Dataset, Stratified Metrics & Performance Budgets *(Updated FR-03)* | Freeze 3 disjoint splits (`dev_synth`, `tuning_local`, `holdout_eval`) across 20 stratified families, 7 languages (`zh >= 50%`), hard gates `G1..G10 = 0`, abstain-in-denominator `Recall_all`/`FPR_all` + Wilson 95% CI, Tier-1 CPU & Tier-2 RTX 5070 Ti 16GB budgets, and O(1) scan flatness (`flatness <= 128 MB`, `slope <= 1.0 MB/min`). **FR-03 Hard Invariants**: (1) **Independent Per-Dimension Split Isolation**: Split leakage validation MUST verify pairwise disjointness **independently** across **each** of `source_document_id`, `template_family_id`, `capture_device_id` (where applicable to device-specific captures), `scene_id`, AND **near-duplicate content** (64-bit pHash Hamming `< 6` and 5-gram text Jaccard `> 0.90`). **A differing composite `sha256(doc\|device\|template\|scene)` MUST NEVER be treated as sufficient proof of non-leakage** (sharing any document, template family, or near-duplicate content across `tuning_local` and `holdout_eval` fails manifest validation). (2) **Strict Evaluator Independence**: The H4-B final evaluator/signer **MUST NOT** be an implementer of the evaluated code/algorithm; self-evaluation by an implementing Agent or developer is invalid. |
| **H-ADR-12** | Provenance Credentials (C2PA), Vendor Governance & Audit Retention | Parse & retain Z0 `C2paVerificationStatus` (`PRESENT_VALID`, `PRESENT_INVALID`, `PRESENT_UNVERIFIED`, `ABSENT`, `UNSUPPORTED`, `ERROR`) using strictly offline pinned PEM trust anchors (0 network OCSP/manifest/TSA calls). C2PA valid != outbound authorization; derivatives link parent Z0 SHA-256 without claiming original signature validity. Vendor configs explicitly declare location/retention/training policy (`UNKNOWN` if unverified). |
| **H-ADR-13** | Orthogonal `ProcessingProfile` (A/B/C/D) × `PrivacyMode`, Z2 Reconciliation & SSOT Mapping *(Approved + Updated FR-06)* | **Approved Z2 Reconciliation**: Preserve frozen P0 zone lifecycle semantics (`Z0` raw restricted, `Z1` unapproved candidate, `Z2` HMAC-approved dispatchable, `Z3` external, `Z4` untrusted result); H7 structured candidates live in **`Z1`** with derived `payload_profile`. **FR-06 Single Source of Truth (SSOT) & Mapping Contract**: `PrivacyConfig.processing_profile` (`ProcessingProfile`: `SANITIZED_MEDIA` [A], `STRUCTURED_ONLY` [B], `TASK_MINIMAL` [C], `LOCAL_ONLY` [D]) is the **sole writable configuration source**; `payload_profile` is a **strictly derived, read-only projection** of `(effective PrivacyMode, effective ProcessingProfile)` (`OFFLINE` or `LOCAL_ONLY` → `local_only_no_egress`; `SANITIZED_MEDIA` → `sanitized_media`; `STRUCTURED_ONLY` → `structured_only`; `TASK_MINIMAL` → `task_minimal`). **Conflicting configurations are forbidden** (e.g., setting `processing_profile in {STRUCTURED_ONLY, TASK_MINIMAL, LOCAL_ONLY}` alongside explicit `allow_authorized_figure_crops=True`, `allow_original_upload=True`, or `allow_raw_audio_upload=True` fails validation on explicit direct input and force-clamps to `False` during monotonic tightening). Independent downgrade of either `ProcessingProfile` or `payload_profile` is impossible; both effective values are bound into `policy_fingerprint`, `PrivacyContext`, approvals, and v2 cache keys. Monotonic severity: `LOCAL_ONLY > TASK_MINIMAL > STRUCTURED_ONLY > SANITIZED_MEDIA`. **Zero silent fallback** from B/C to A on failure/resume/revise. |
| **H-ADR-14** | H7 Local Parsing, Strict Task DTOs, Positive Wire Schema Allowlist & Source Inheritance *(Updated FR-04)* | Wire H7 on existing IR (`MergedDocument`/`DocumentBlock`) + native `[docs]` / optional Docling / PaddleOCR Sidecar backends. Define `LocalTaskProjectionPlan` (local-only Z0), `StructuredTaskContent` (`schema_version="h7.task.v1"`, `extra="forbid"`, per-`TaskKind` field allowlist), and `StructuredTaskResult` (`h7.result.v1`). **FR-04 Hard Invariant (Positive Wire Envelope Allowlist)**: For B/C profiles, **BOTH** `PrivacyValidator` AND `PrivacyGateway._consume_approval` MUST validate the **actual vendor wire JSON bytes** against a **strict positive Pydantic v2 schema allowlist** (`extra="forbid"`) per approved endpoint family (e.g., OpenAI `/chat/completions`: allowlisted top-level keys `{model, messages, temperature, max_tokens, response_format}` only; every `messages[i]` allowlisted to `{role ∈ {system, user}, content: str}` with `user` content parsing strictly as `StructuredTaskContent`; every emitted block/field cross-checked against `LocalTaskProjectionPlan.permitted_field_refs`!). Key/MIME/magic-byte denylists (`image_url`, `data:`, `figures`, `attachments`, base64 magic) are retained strictly as **secondary defense-in-depth**, NEVER as the primary security gate. Source classification & H6 risk floors inherit monotonically into B/C (`H-T33`). |
| **H-ADR-15** | Cumulative Disclosure Budget Lifecycle, Safe Cloud Merge & Dual-View Reconstruction *(Updated FR-05)* | Add SQLite `SCHEMA_VERSION = 7` table `privacy_disclosure_state` atomically enforcing cumulative budgets inside `PrivacyGateway._consume_approval` (`BEGIN IMMEDIATE`). **FR-05 Hard Lifecycle Semantics**: (1) **Cross-Task / Cross-Request / Cross-Policy Non-Reset**: Enforce BOTH a **job/source-level cumulative disclosure ceiling** (keyed by `(job_id, source_scope)`) AND a **per-task ceiling** (keyed by `(job_id, task_id)`). Budgets **MUST NOT unconditionally reset** on policy change, task splitting, retry, resume, or re-authorization (raising a ceiling requires an explicit, audited `org_admin`/`owner` budget amendment; tightening policy immediately applies the lower bound). (2) **Exact State-Transition Rules**: **`RESERVE`** atomically increments `reserved_{requests,blocks,chars,tokens}` in the same SQLite transaction as `ISSUED -> DISPATCHING` CAS (serializing concurrent requests); **`CONSUME`** permanently moves `reserved_* -> disclosed_*` on `COMMITTED`; **`RELEASE`** decrements `reserved_*` ONLY when provably never transmitted on the wire (pre-wire `DENY`, `EXPIRED`, `REVOKED`, or pre-send `CANCELLED`); **`CANCELLATION` / `CRASH_RECOVERY`** transitions any unresolved `DISPATCHING` row conservatively to `UNKNOWN_REQUEST_OUTCOME`; **`UNKNOWN_REQUEST_OUTCOME`** permanently moves `reserved_* -> disclosed_*` (NEVER released, preventing crash/timeout budget laundering!). `privacy/task_merge.py` applies `StructuredTaskResult` via 7-step deterministic verification (schema/URL/script rejection, baseline SHA-256 binding, `validate_cloud_placeholders`, 0 unverified numeric/sign/formula/code changes, explicit `model_derived=True` tagging, dual-view isolation). |
| **H-ADR-16** | H7 Staged Delivery (`H7-A/B/C`), Mode Comparison Benchmark & Exit Gates | Execute H7 in 3 gates: **H7-A** (contract + OSS PoC + H4-A freeze), **H7-B** (text + native tables, strict B/C DTO + Gateway zero-media + SQLite v7 + mock E2E `H-T31..38, 44`), **H7-C** (equations/code/charts/ASR, all entry points CLI/Web/MCP/import/resume/revise/arbiter, H4-B A/B/C/D comparison `H-T39..46`). Unverified object types remain `LOCAL_ONLY`/`REVIEW`. |

---

## 6. Full Phase 15.5 Requirement & Test Traceability Matrix (114 Rows Consolidated)

> Baseline coverage verified by W4 (`ctx_84447214673a`) at `439075ed`: **57 COVERED / 43 PARTIAL / 14 NOT_COVERED** across `PR-001..20` (18C/2P), `T01..30` (23C/7P), `PH15-001..18` (1C/11P/6N), `H-T01..46` (15C/23P/8N).

### 6.1 Inherited Non-Regression Baseline (`PR-001..PR-020` & `T01..T30`)

| Req ID | Mandatory Requirement | Linked T-Cases | Status @ `439075ed` | Phase 15.5 Hardening / Non-Regression Target |
| :--- | :--- | :--- | :---: | :--- |
| **PR-001** | Original input read-only; provenance preserved | T01, T02 | `COVERED` | Retain 100%; add signed derivation record in H4/H6 (`H-T01`) |
| **PR-002** | Single controlled egress gateway (`EG-01..18`) | T11, T12, T20, T21, T22 | `COVERED` | Close `F-01` P0 DNS pinning in H0; expand AST guard `F-08` in H1 |
| **PR-003** | Default deny without auth/approval/validation (0 req) | T06, T14, T30 | `COVERED` | Retain + extend to B/C/D profiles (`H-T32`) |
| **PR-004** | `offline` zero external requests; no auto-download/telemetry | T25 (P) | `COVERED` | Close `F-05`/`F-09` in H0; add runtime socket/SDK monitor (`H-T09`) & Docker `--network=none` (`H-T10`) |
| **PR-005** | Protective/unknown marks never auto-egressed | T06, T07 (P), T29 | `COVERED` | Extend with H6 C2PA/stego/unknown implicit signals (`H-T18/20/21/23`) |
| **PR-006** | Local PII & metadata detection/sanitization | T01, T02 | `COVERED` | Close `F-02` in H0; expand H2 multi-backend OCR/NER/QR |
| **PR-007** | Independent validation of final wire bytes; anti-TOCTOU | T12, T30 | `COVERED` | Close `F-02` (H0) + add H2 independent pixel/OCR recheck (`H-T02`) |
| **PR-008** | Encrypted local pseudonymization; job isolation | T16, T17, T23 (P) | `COVERED` | Close `F-07` cross-process save race in H0; add H5 key rotation |
| **PR-009** | No fabrication of occluded/unreadable text | T05, T18 | `COVERED` | Extend to H6 restoration fidelity + H7 `TaskUncertaintyItem` (`H-T39`) |
| **PR-010** | Policy/auth/dest/content changes invalidate approvals & caches | T13, T14 | **`PARTIAL`** | Existing policy/box/destination invalidation covered; detector backend/weight digest missing from cache key (`H-T24`, `H-T35`) → close in H1/H2 |
| **PR-011** | Resume, cancel, bounded concurrency, O(1) scan & fidelity | T15, T18, T26 (P) | `COVERED` | Add 10/60/180m RSS flatness & 12MP/concurrent perf curves (`H-T25`) |
| **PR-012** | ASR, arbiter, revise, import, MCP, export all controlled | T09 (P), T11 (P), T21, T22, T27 | `COVERED` | Close `F-04`/`F-06` in H0; wire B/C/D across all entry points (`H-T41`) |
| **PR-013** | Reports/exceptions/logs/mirrors leak 0 canaries/keys | T23 (P) | `COVERED` | Add temp-file/crash-dump sweep (`H-T26`) & MCP canary scan (`F-13`) |
| **PR-014** | Web/CLI/MCP mode & org-lock consistency | T21, T30 | `COVERED` | Add `ProcessingProfile` org lock & CLI `export`/`report` flags (`F-13`, `H-T17`, `H-T41`) |
| **PR-015** | Unsupported format/missing detector/low-conf fail conservatively | T07 (P), T10 | `COVERED` | Formalize `SupportStatus`/`ObservationStatus` (`H-T03`, `H-T28`, `H-T34`) |
| **PR-016** | Strict separation of `local_full` vs `sanitized` views | T22, T27 | `COVERED` | Close `F-05` (`shareable_external` gate) & `F-06` (Z0 Studio frame route) in H0 (`H-T40`) |
| **PR-017** | Prompt injection, malicious paths, redirects, DNS rebinding | T19 (P), T20, T28 | `COVERED` | Close `F-01`/`F-03` in H0; add untrusted cloud proposal action/data-request refusal (`H-T38`) |
| **PR-018** | Core install, offline run & cross-platform packaging non-regression | T25 (P), T26 (P) | **`PARTIAL`** | Execute Docker `--network=none` (`H-T10`), Windows symlink/junction (`H-T11`), offline install (`H-T28`) |
| **PR-019** | Audit links approvals/requests with minimal principal | T14, T15, T23 (P) | `COVERED` | Add H6 provenance/C2PA & H7 cumulative disclosure audit events |
| **PR-020** | Honest boundaries (no universal watermark removal / anonymity claim) | Docs/UI review | `COVERED` | Maintain & extend bilingual disclaimers for H6 & H7 in H5-07 |

### 6.2 Phase 15.5 New Mandatory Requirements (`PH15-001..PH15-018` & `H-T01..H-T46`)

| Req ID | Requirement Summary | Linked H-T Cases | Baseline Status | Target Track & Implementation Paths | Owner / Independent Reviewer |
| :--- | :--- | :--- | :---: | :--- | :--- |
| **PH15-001** | Independent content recheck beyond digest/metadata | `H-T02`(P), `H-T03`(C), `H-T05`(C) | `PARTIAL` | **H0** (`validator.py` `F-02`) → **H2** (`validator.py`, `privacy/detectors/*`) | DeepSeek / Hydrogen |
| **PH15-002** | Real network egress isolation & connection consistency | `H-T07`(C), `H-T08`(C), `H-T09`(P), `H-T10`(P), `H-T11`(P) | `PARTIAL` | **H0** (`gateway.py` `F-01`, `policy.py` `F-03`, `pdf.py`/`mermaid_render.py` `F-09`) + **H4** Docker/OS isolation | DeepSeek / Hydrogen |
| **PH15-003** | Local multi-backend detection with explicit capability/error states | `H-T03`(C), `H-T04`(P), `H-T05`(C), `H-T24`(P), `H-T28`(P) | `PARTIAL` | **H1/H2** (`schemas/privacy.py`, `privacy/detectors/*`, `ocr_adapter.py`, `semantic_engines.py`) | Hydrogen + DeepSeek / Cross |
| **PH15-004** | Task-level projection, audio & cross-page minimization | `H-T13`(C), `H-T14`(C), `H-T15`(P), `H-T16`(C), `H-T30`(C) | `PARTIAL` | **H3** (`privacy/projection.py`, `subtitle_privacy.py`, `privacy/adapters/*`, `privacy/task_merge.py`) | DeepSeek / Hydrogen |
| **PH15-005** | Implicit visual signal classification, risk detection, unknown conservative | `H-T18`(N), `H-T20`(N), `H-T21`(P), `H-T23`(P) | `PARTIAL` | **H6** (`privacy/implicit_signals.py`, `privacy/visual_detector.py`, `privacy/policy.py`) | Hydrogen / DeepSeek + Neon |
| **PH15-006** | Provenance credentials (C2PA) & derivative retention | `H-T01`(C), `H-T18`(N), `H-T22`(P) | `PARTIAL` | **H6** (`privacy/provenance.py`, `privacy/metadata.py`, `state/store.py`) | DeepSeek / Hydrogen |
| **PH15-007** | Legal ordinary image restoration & authorized own-mark source reconstruction | `H-T19`(P), `H-T21`(P), `H-T22`(P), `H-T23`(P) | `PARTIAL` | **H6** (`privacy/restoration.py`, `watermark_cleaner.py`, `ingest/enhance.py`, `sanitizer.py`) | Hydrogen / DeepSeek + Neon |
| **PH15-008** | Independent holdout & reproducible quality evaluation | `H-T25`(P), `H-T28`(P), `H-T46`(N) | **`NOT_COVERED`** | **H4-A/B** (`privacy/benchmark_h4/*`, `benchmarks/h4a/*`, `tests/*/test_h4a_*.py`) | DeepSeek (harness) / Disjoint Non-Implementer per subsystem (`FR-03`) |
| **PH15-009** | OSS-first selection & interface convergence | `H-T24`(P), `H-T28`(P) | `PARTIAL` | **H1** (`privacy/_shared.py`, `privacy/detectors/protocol.py`, PoC reports) | Neon + DeepSeek / Hydrogen |
| **PH15-010** | Key, store, authorization & audit lifecycle | `H-T07`(C), `H-T12`(P), `H-T17`(C), `H-T26`(C), `H-T29`(C) | `COVERED` | **H0** (`pseudonymizer.py` `F-07`) → **H5** (`keystore.py`, `retention.py`, `audit.py`, `governance.py`) | DeepSeek / Hydrogen |
| **PH15-011** | Safe-default UX, vendor & enterprise governance | `H-T17`(C), `H-T29`(C), `H-T30`(C) | `PARTIAL` | **H5** (`config.py`, `web/privacy_*.py`, `web/templates/studio.html`, `cli_privacy.py`, `mcp/server.py`) | DeepSeek / Hydrogen (+ Neon UI check) |
| **PH15-012** | Cross-platform packaging & real-machine evidence | `H-T09`(P), `H-T10`(P), `H-T11`(P), `H-T28`(P) | `PARTIAL` | **H0/H4/H5** (Docker `--network=none`, Windows symlink/junction runner, PyInstaller smoke) | DeepSeek + Neon / Hydrogen |
| **PH15-013** | H7 B/C mandatory structured; 0 media/attachment egress; 0 silent downgrade | `H-T31`(P), `H-T32`(P), `H-T34`(P), `H-T41`(C), `H-T42`(P), `H-T44`(P) | **`NOT_COVERED`** | **H7-B/C** (`schemas/privacy.py`, `config.py`, `privacy/validator.py`, `privacy/gateway.py`) | Neon + Hydrogen + DeepSeek / Cross |
| **PH15-014** | Source permission/classification/provenance/auth inheritance into B/C | `H-T33`(P), `H-T35`(P), `H-T40`(C), `H-T45`(N) | **`NOT_COVERED`** | **H7-B/C** (`privacy/policy.py`, `privacy/projection.py`, `privacy/engine.py`) | DeepSeek / Hydrogen |
| **PH15-015** | Strict task DTO, minimal scope, cumulative disclosure & approval binding | `H-T35`(P), `H-T36`(N), `H-T37`(N), `H-T44`(P) | **`NOT_COVERED`** | **H7-B** (`schemas/privacy.py`, `state/store.py` v7, `privacy/projection.py`, `privacy/gateway.py`) | Neon + DeepSeek / Hydrogen |
| **PH15-016** | Local structured extraction, IR reuse, independent check & safe cloud merge | `H-T31`(P), `H-T34`(P), `H-T38`(P), `H-T39`(P), `H-T40`(C), `H-T45`(N) | **`NOT_COVERED`** | **H7-B/C** (`privacy/task_merge.py`, `privacy/projection.py`, `pipeline_common.py`, `recognition/*`) | DeepSeek / Hydrogen |
| **PH15-017** | Independent A/B/C/D quality/perf/actual-disclosure/cost comparison | `H-T39`(P), `H-T43`(N), `H-T46`(N) | **`NOT_COVERED`** | **H4-A/B & H7-C** (`privacy/benchmark_h4/metrics/h7.py`, `runners/*`) | DeepSeek (harness) / Disjoint Non-Implementer per subsystem (`FR-03`) |
| **PH15-018** | H7 replaceable local parsing backends, OSS reuse & cross-entry UX | `H-T34`(P), `H-T41`(C), `H-T42`(P), `H-T46`(N) | `PARTIAL` | **H1 & H7-A/B/C** (`privacy/adapters/*`, optional Docling/PaddleOCR adapters, CLI/Web/MCP) | DeepSeek / Hydrogen |

---

## 7. H0–H7 Execution Dependency Graph, Task Breakdown & Single-Owner File Map

### 7.1 Dependency Graph & Parallelism

```mermaid
flowchart LR
  H0["H0: Baseline, Security Re-Audit & P0/P1 Fixes"] --> H1["H1: Schema/ADR Freeze, Complexity Convergence & OSS PoCs"]
  H0 --> H4A["H4-A: Dataset Manifest, Metrics & Budgets Freeze"]
  H1 --> H2["H2: Layered Local Detection & Independent Z1 Recheck"]
  H1 --> H3["H3: Multimodal ASR, Docs & Shared Task Projection"]
  H1 --> H6["H6: C2PA, Stego Risk & Authorized Restoration"]
  H1 --> H7B["H7-B: Text+Table Strict B/C DTO, Zero-Media Gateway & SQLite v7"]
  H4A --> H2
  H4A --> H3
  H4A --> H6
  H4A --> H7B
  H2 --> H7C["H7-C: Complex Objects, All Entry Points & Safe Merge"]
  H3 --> H7C
  H6 --> H7C
  H7B --> H7C
  H2 --> H4B["H4-B: Independent Holdout, A/B/C/D & Real-Machine Verification"]
  H3 --> H4B
  H6 --> H4B
  H7C --> H4B
  H4B --> H5["H5: Safe Defaults, Enterprise Governance, UI/Docs & Release Gate"]
```

### 7.2 Single-Owner File Map & 3+1 Multi-Agent Governance

> **Hard Rule**: At any milestone, each file path has **exactly one** write owner; parallel writers use disjoint slices or `isolation: worktree`; no implementer signs off their own security-critical changes; `>= 2` consecutive red-team rejections trigger the circuit breaker (with optional Opus single-shot distilled consultation per `AGENTS.md` §2/§3).

| Milestone | Primary Write Owner(s) & Disjoint File Slices | Independent Reviewer | Exit Gate |
| :--- | :--- | :--- | :--- |
| **H0** *(CLOSED · Env Debt BLOCKED)* | **DeepSeek (W5/W7)**: `privacy/{gateway,policy,validator,pseudonymizer}.py`, `pipeline_{import_export,revision,scan_extract}.py`, `web/{routes_jobs,privacy_views}.py`, `export/{pdf,mermaid_render}.py`, `tests/adversarial/test_privacy_h0_remediation.py`.<br>**Neon**: `docs/architecture/29-phase15_5-h0-audit-contract-and-adrs.md`. | **Hydrogen** R1 (`ctx_58d6a33dc68e`) → R2 (`ctx_8d904aae407b` **`APPROVE`**, `0 P0 / 0 P1 / 0 P2`) → R3 (`FR-01..07` targeted) | **APPROVED @ `a13c82f9`** (`Open P0 = 0, Open P1 = 0`, 1,641 passed / 11 skipped / 0 failed, 8/8 bench PASS); `H-T10` Docker & `H-T11` Windows symlink remain **`BLOCKED`** |
| **H1 + H4-A** | **Neon**: `schemas/privacy.py`, `schemas/document_ir.py`, `config.py`, `config/privacy_default.yaml`.<br>**DeepSeek**: `privacy/_shared.py`, `privacy/detectors/protocol.py`, `privacy/benchmark_h4/*`, `benchmarks/h4a/*`, offline OSS PoC harnesses.<br>**Hydrogen**: PoC accuracy/safety review & H1/H4-A contract sign-off. | **Hydrogen** (reviews Neon schemas + DeepSeek H1/H4-A); **Neon** (gates OSS PoC verdicts) | `H-ADR-01..16` frozen; OSS PoC verdicts recorded; H4-A manifest/metrics/budgets signed off before H2/H3/H6/H7 coding |
| **H2 + H3** *(Parallel slices)* | **Hydrogen**: `privacy/visual_detector.py`, `privacy/validator.py` independent pixel/OCR recheck, conflict fusion (`privacy/risk_fusion.py`).<br>**DeepSeek**: `privacy/detectors/{ocr,ner,qr_ui,vlm_classifier}.py`, `privacy/subtitle_privacy.py`, `privacy/adapters/*`, `tests/*/test_privacy_h2_*.py`, `tests/*/test_privacy_h3_*.py`. | **Cross-review**: DeepSeek writes adversarial tests for Hydrogen's CV/validator; Hydrogen cold-reviews DeepSeek's detectors/adapters | `H-T02..06`, `H-T13..16`, `H-T24`, `H-T27..28` pass; 0 high-risk canary leak; detector `UNAVAILABLE` fail-closed |
| **H6 + H7-B** *(Parallel slices)* | **Hydrogen**: `privacy/implicit_signals.py`, `privacy/restoration.py`, `watermark_cleaner.py`, `ingest/enhance.py`, `gateway.py` zero-media wire invariant.<br>**DeepSeek**: `privacy/provenance.py` (C2PA), `privacy/metadata.py`, `privacy/projection.py`, `privacy/task_merge.py`, `state/store.py` (SQLite v7), `pipeline_common.py`, `recognition/{openai_vlm,sidecar}.py`, `revision.py`. | **Cross-review**: Hydrogen cold-reviews H7-B & C2PA; DeepSeek writes H6 adversarial & fidelity tests; Neon integrates | `H-T18..23`, `H-T31..38`, `H-T44` pass; 0 B/C media violations; 0 unverified table/formula/code changes; 0 protective-mark removal |
| **H7-C + H4-B** | **DeepSeek**: `cli.py`, `cli_privacy.py`, `web/{routes_privacy,privacy_views,privacy_governance_views}.py`, `mcp/server.py`, `pipeline_{import_export,revision}.py` (zero additions to `job_manager.py`/`job_store_views.py`!).<br>**H4-B Disjoint Holdout Evaluation (`FR-03` Hard Carve-Out)**: No implementer may evaluate or sign off their own subsystem! Specifically: **Hydrogen** (fresh cold-context evaluator, never tuned on holdout) independently evaluates & signs DeepSeek-implemented tracks (**H3, H7-B/C, H2-DeepSeek detectors/adapters**); **Neon** (co-signed by a non-implementing fresh evaluator / **Maintainer**; NEVER Hydrogen!) independently evaluates & signs Hydrogen-implemented tracks (**H2-Hydrogen visual/validator/fusion & H6-Hydrogen implicit-signal/restoration**). | **Disjoint Non-Implementer Sign-Off (`FR-03`)** + **Maintainer** final acceptance of composite H4-B holdout report | `H-T39..46`, `H-T10` (Docker `--network=none`), `H-T11` (Windows symlink/junction) executed & signed with zero self-evaluation |
| **H5** | **DeepSeek**: `privacy/{keystore,retention,audit,governance}.py`, vendor governance config, Studio/CLI/MCP UX consistency, `README*.md`, `CHANGELOG.md`, `packaging/video_scribe_studio.spec`.<br>**Neon**: `docs/architecture/00-current-system-map.md`, `docs/roadmap.md`, Studio visual check, final Release Gate. | **Hydrogen** (final cold-context security sign-off; Opus single-shot blind diff review ONLY if major release gate requested) | Full v1.1 §15 DoD satisfied; local commit verified; Maintainer approval before any `git push` or Release |

---

## 8. Maintainer Decision Record & Binding Freeze Supplements (`FR-01` .. `FR-07`)

> **Recorded Maintainer Decision (`2026-12-04`)**:
> - **H0 Surgical Security Remediation (`a13c82f9`)**: **APPROVED**
> - **`H-ADR-01..H-ADR-16` Architecture Direction**: **APPROVED**
> - **`H-ADR-01..H-ADR-16` Final Freeze**: **APPROVE_WITH_REVISIONS** (frozen upon independent targeted R3 sign-off of `FR-01..FR-07` below; no repeat gate for identical architecture questions unless a new major architecture change, permission expansion, safety-boundary reduction, or P0/P1 defect emerges)
> - **`H-ADR-13` Z1 + `payload_profile` Zone Reconciliation**: **APPROVED**
> - **OSS License & Security Hard-Veto Policy (§4.2)**: **APPROVED** (PoC authorization only; does NOT pre-approve adding production dependencies)
> - **H1 / H4-A / H6 / H7-A Pre-Research**: **AUTHORIZED** (H2/H3/H6/H7 large-scale production feature coding remains gated behind H1/H4-A exit gate)
> - **H0 Environment Verification Debt (`H-T10` Docker `--network=none`, `H-T11` Windows symlink/junction/POSIX)**: **REMAINS BLOCKED** (unblock work authorized; Linux CI cannot substitute for Windows-specific security verification; final release gate cannot close while `BLOCKED`)
> - **Git Push / Release**: **FORBIDDEN** without separate explicit Maintainer authorization.

### 8.1 Normative Traceability of Mandatory Freeze Supplements (`FR-01` .. `FR-07`)

| Supplement ID | Target Section / ADR | Binding Normative Requirement (Enforced in Rev 1.3) | Verification Hook |
| :--- | :--- | :--- | :--- |
| **FR-01** | `H-ADR-02` (§5) | Missing, expired, incomplete-coverage (`coverage_status != COMPLETE`), or untrusted-source `ValidationEvidence` MUST default-deny; legacy approvals (`evidence is None`) and legacy caches MUST NEVER bypass Phase 15.5 validation contracts. | `H-T02`, `H-T24`, `H-T35`, `H-T44` + H1 schema/gateway contract tests |
| **FR-02** | `H-ADR-10` (§5) | Require verified `owner`/`org_admin` identity and issuer authority (reject unverified local self-attestation for governed/third-party marks); on restoration failure (`RESTORATION_FIDELITY_FAILED`/error), rollback ONLY to restricted local state (`LOCAL_ONLY`/`REVIEW`), NEVER falling back to sending raw Z0 externally. | `H-T19`, `H-T21`, `H-T22`, `H-T23` + H6 restoration rollback tests |
| **FR-03** | `H-ADR-11` (§5) | Enforce **independent** split isolation per dimension (`source_document_id`, `template_family_id`, `capture_device_id`, `scene_id`) AND near-duplicate content (pHash Hamming `< 6`, 5-gram Jaccard `> 0.90`); differing composite `sha256` alone is NEVER sufficient proof of zero leakage. H4-B final evaluator/signer MUST NOT be an implementer of the evaluated code. | `benchmark_h4/splits.py` L1–L10 + `test_h4a_manifest.py` + signed H4-B evaluator attestation |
| **FR-04** | `H-ADR-14` (§5) | Enforce a **strict positive Pydantic v2 schema allowlist** (`extra="forbid"`) over the actual vendor wire JSON envelope + per-field cross-check against `LocalTaskProjectionPlan.permitted_field_refs` at BOTH `PrivacyValidator` AND `PrivacyGateway._consume_approval`; denylists (`image_url`, `data:`, base64 magic) are secondary defense-in-depth only. | `H-T31`, `H-T32`, `H-T36`, `H-T44` + positive-allowlist adversarial tests |
| **FR-05** | `H-ADR-15` (§5) | Enforce BOTH job/source-level and per-task cumulative disclosure budgets that **never unconditionally reset** on policy change, task splitting, retry, resume, or re-authorization. Exact atomic SQLite v7 semantics: `RESERVE` (with CAS in `BEGIN IMMEDIATE`), `CONSUME` (`COMMITTED`), `RELEASE` (only provably pre-wire `DENY`/`EXPIRED`/`REVOKED`/pre-send `CANCELLED`), `CONCURRENCY` (serialized), `CANCELLATION`/`CRASH_RECOVERY` (`DISPATCHING` → conservative `UNKNOWN_REQUEST_OUTCOME`), and **`UNKNOWN_REQUEST_OUTCOME`** (permanently consumed, never released). | `H-T35`, `H-T37`, `H-T42` + SQLite v7 fault-injection & concurrency tests |
| **FR-06** | `H-ADR-13` (§5) | `PrivacyConfig.processing_profile` is the **sole writable SSOT**; `payload_profile` is a read-only derived projection of `(effective PrivacyMode, effective ProcessingProfile)`: (`OFFLINE`\|`LOCAL_ONLY` → `local_only_no_egress`; `SANITIZED_MEDIA` → `sanitized_media`; `STRUCTURED_ONLY` → `structured_only`; `TASK_MINIMAL` → `task_minimal`). Conflicting configs rejected/clamped deterministically; independent downgrade impossible; both bound into `policy_fingerprint`, `PrivacyContext`, approvals, and v2 caches. | `H-T32`, `H-T35`, `H-T41` + `config.py` / `policy.py` unit & adversarial tests |
| **FR-07** | Header, §1.1–1.3, §2.1–2.2, §7.2 | All review rounds (W1–W9), defect closures (`F-01..F-07` & `F-09` `--no-proxy-server` closed @ `a13c82f9`), deferred P2 backlog (`F-08`, `F-09` Dockerfile, `F-10..F-13`), 11-skip ledger (`9` baseline + `2` new H0 lock-file skips), commit SHAs (`439075ed`, `a13c82f9`, `7db12e89`), and `BLOCKED` status of `H-T10`/`H-T11` are fully synchronized with zero cross-section contradictions. | Hydrogen R3 targeted cold-context audit |
