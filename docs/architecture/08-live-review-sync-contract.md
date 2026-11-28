# 08. Live Review Sync & Zero-Export Revision Loop Contract (Phase 8.2)

> Status: Locked v1.1 (Neon -> Hydrogen Round-2 red-team contract review: APPROVE 0 P0, 0 P1)
> Scope: Phase 8.2 — Eliminate manual review JSON download/transfer friction via a zero-dependency loopback live-sync server (`video-scribe report --serve`), automatic persistence to `<work_dir>/review.json`, automatic default `--review` discovery in `video-scribe revise`, and live browser reload banner when new revisions land.

---

## 1. Goals & Non-Goals

### Goals
1. **Zero-Export Human-in-the-Loop Workflow**:
   - User opens the inspection report via `video-scribe report <job_id> --serve` (binds `127.0.0.1` only).
   - Every review mark (`verified`, `flagged`, inline revision `note`, `reset`, `import`) automatically debounces and persists atomically to **`<work_dir>/review.json`** (standard `video-scribe-review/1.1` JSON).
   - Multi-round review persistence: reloading or re-opening the report automatically hydrates `<work_dir>/review.json` from the server so prior verified/flagged/noted marks are never lost across revisions.
   - User tells the Agent "批好了" (or runs `video-scribe revise <job_id> --plan-only` / `--vlm` WITHOUT `--review`), and `revise` automatically discovers `<work_dir>/review.json`.
   - When `video-scribe revise --apply-patch` or `--vlm` finishes rebuilding `inspection_report.html` on disk, the open browser tab detects the updated report via lightweight status polling and displays a non-intrusive reload banner inside the document pane ("检测到新修订 rev_XXXX，点击刷新查看改动 Diff") so the user reloads in one click.
2. **100% Offline `file://` Compatibility**:
   - On-disk `inspection_report.html` stays completely static, zero-token, and zero-network when opened via `file://`.
   - Existing `localStorage` persistence, `Export Review JSON`, `Import Review`, and `window.__VIDEO_SCRIBE_EXPORT_REVIEW__` / `window.__VIDEO_SCRIBE_IMPORT_REVIEW__` hooks remain 100% intact.
3. **Zero Frozen-Schema Changes & Zero New Dependencies**:
   - Uses Python stdlib (`http.server.ThreadingHTTPServer`, `secrets`, `hmac`, `webbrowser`, `threading`, `urllib.parse`, `mimetypes`) only.
   - Zero changes to `src/video_scribe/schemas/` or `src/video_scribe/state/store.py`.

### Non-Goals
- Multi-user authentication, remote LAN/internet hosting, or WebSocket dependencies (strictly single-user `127.0.0.1` loopback).
- Mutating `inspection_report.html` on disk with session tokens.

---

## 2. Frozen Invariants (Must NOT Change)

- `src/video_scribe/schemas/*` (untouched)
- `src/video_scribe/state/store.py` (untouched)
- `video-scribe-review/1.1` JSON format (untouched; validated via existing `load_review_document` / `ReviewDocument`)
- Offline report security invariants:
  - Untrusted text is ONLY ever assigned via `textContent` / `createTextNode` (zero `innerHTML`).
  - Generated HTML MUST NOT contain the literal substring `"eval"` anywhere (including comments and variable names — verified by `test_report.py` and `test_phase3_adversarial.py`).

---

## 3. Canonical Review File Convention

- Constant: `DEFAULT_REVIEW_FILENAME = "review.json"` in `src/video_scribe/revision.py`.
- Canonical path for a job: `work_dir / "review.json"`.
- Helper in `src/video_scribe/revision.py`:
  ```python
  def default_review_path(work_dir: str | Path) -> Path:
      """Return the canonical auto-synced review JSON path ``<work_dir>/review.json``."""
      return Path(work_dir) / DEFAULT_REVIEW_FILENAME
  ```
- Atomic persistence: write formatted UTF-8 JSON to sibling temp file (`.review.<pid>.<tid>.<seq>.tmp`), `os.replace` with brief Windows `PermissionError` retry (3 attempts, 50 ms backoff), unlink temp in `finally`.

---

## 4. Loopback Live-Sync Server Contract (`src/video_scribe/export/review_server.py`)

### 4.1 Security Model
1. **Strict loopback bind**: Always binds `127.0.0.1` (`host="127.0.0.1"`). Never accepts a configurable bind host.
2. **Host header validation (DNS rebinding defense on ALL endpoints)**:
   - EVERY HTTP request (`GET /`, static assets, `HEAD`, and `/api/*`) MUST have **exactly one** `Host` header (`len(headers.get_all("Host") or []) == 1`).
   - Stripped lowercase value MUST match one of `127.0.0.1`, `localhost`, `127.0.0.1:<self.port>`, or `localhost:<self.port>`.
   - Missing, duplicate, or any other `Host` (including attacker domains, wrong ports, IPv6 literals, or `@` userinfo) -> `403 Forbidden` (`{"error": "invalid_host"}`, `Cache-Control: no-store`).
3. **Per-session random token**: `secrets.token_urlsafe(24)` generated at server startup (unless caller injects an explicit non-empty `token` for deterministic unit tests).
   - Injected **in-memory only** when serving `GET /` or `GET /<report_filename>` as:
     ```html
     <script id="vs-live-config" type="application/json">{"token":"...","job_id":"...","review_path":"...","poll_ms":2500,"report_mtime_ns":1795932938000000000}</script>
     ```
     serialized via `_safe_json_for_script` escaping (`<` -> `\u003c`, `>` -> `\u003e`, `&` -> `\u0026`, `\u2028` -> `\u2028`, `\u2029` -> `\u2029`) and inserted immediately before the **last** `</body>` using `html.rsplit("</body>", 1)` (or appended at end if `</body>` is absent).
   - On-disk `inspection_report.html` is NEVER modified with the token.
4. **API authentication & CSRF defense**:
   - ALL `/api/*` endpoints (`GET /api/review`, `POST /api/review`, `GET /api/status`) MUST verify request header `X-VS-Token` using `hmac.compare_digest(provided, expected_token)`.
   - Missing or mismatched token -> `403 Forbidden` (`{"error": "forbidden"}`).
   - No `Access-Control-Allow-Origin` header is emitted (same-origin browser policy enforced).
   - All `/api/*` and HTML responses send `Cache-Control: no-store`.
5. **Strict framing & payload validation on `POST /api/review`**:
   - Reject any request carrying a `Transfer-Encoding` header with `400 Bad Request` (`{"error": "transfer_encoding_not_supported"}`) and `self.close_connection = True`.
   - Inspect `headers.get_all("Content-Length")`:
     - Missing (`0` headers) -> `411 Length Required` (`{"error": "content_length_required"}`).
     - Duplicate (`> 1` headers) -> `400 Bad Request` (`{"error": "invalid_content_length"}`).
   - Validate the single stripped `Content-Length` string is strictly ASCII base-10 digits (`raw.isascii() and raw.isdigit()`, rejecting negative numbers like `-1`, signs like `+10`, whitespace, or hex) -> invalid returns `400 Bad Request` (`{"error": "invalid_content_length"}`).
   - Check `content_length > 16 * 1024 * 1024` **BEFORE** reading `rfile` -> `413 Payload Too Large` (`{"error": "payload_too_large"}`) with `self.close_connection = True`.
   - Read exact `content_length` bytes (`self.rfile.read(content_length)` if `content_length > 0` else `b""`); if `len(body) != content_length` -> `400 Bad Request` (`{"error": "truncated_body"}`).
   - Reject malformed UTF-8 / invalid JSON with `400 Bad Request`.
   - Validate parsed JSON via `ReviewDocument.model_validate(payload)` (reusing `src/video_scribe/revision.py` schema) AND verify `doc.job_id == self.job_id`; mismatch or validation error -> `400 Bad Request`.
   - Persist atomically to `self.work_dir / "review.json"` under a server-side `threading.Lock` so concurrent browser autosaves never race.
6. **Strict static file containment (Windows-safe)**:
   - Only `GET` and `HEAD` are allowed for static paths under `report_dir`. (Non-GET/HEAD on static or unsupported methods on `/api/*` -> `405 Method Not Allowed`.)
   - Exact resolution pipeline (order is mandatory):
     1. `raw_path = urlsplit(self.path).path` (strips `?query` and `#fragment` **before** percent-decoding so filenames containing encoded `?`/`#` such as `kf%3F000.jpg` / `kf%23000.jpg` remain intact!).
     2. Route `/api/*` BEFORE static file resolution (unknown `/api/*` -> `404 Not Found`).
     3. If `raw_path in ("/", f"/{self.report_filename}")`: serve `self.report_path` with `#vs-live-config` injection (`HEAD` sends identical headers + `Content-Length`, empty body).
     4. Otherwise, single `decoded = unquote(raw_path.lstrip("/"))`.
     5. **Lexical gate BEFORE any filesystem call** (prevents Windows UNC/SMB `\\server\share` NTLM leaks & drive-letter probes):
        - Reject with `403 Forbidden` if `not decoded`, or if any of `"\x00"`, `"\\"`, `":"` appears in `decoded`.
        - Split `segments = decoded.split("/")`; reject with `403 Forbidden` if any segment is `""`, `"."`, or `".."`.
     6. **Strict subdirectory allowlist** (prevents leaking `state.db`, `review.json`, `merged_document.json`, etc. even when `--output == work_dir`):
        - `segments[0]` MUST be in `{"report_thumbs", "assets", "report_vendor"}` and `len(segments) >= 2`; otherwise -> `404 Not Found`.
     7. Resolve `candidate = (report_dir_resolved.joinpath(*segments)).resolve()` and verify `candidate.is_relative_to(report_dir_resolved)` -> if not (e.g., symlink escape), `403 Forbidden`.
     8. Verify `candidate.is_file()` -> if missing or a directory, `404 Not Found`.
     9. Serve file bytes with accurate MIME type and `Cache-Control: no-store` (`HEAD` omits body, keeps `Content-Length`).

### 4.2 HTTP Endpoints
1. `GET /`, `HEAD /`, `GET /<report_filename>`, `HEAD /<report_filename>` (requires valid `Host`):
   - Reads the **current** `report_path` bytes/text and `st_mtime_ns` from disk on every request (so reloading immediately serves newly rebuilt `inspection_report.html` after `video-scribe revise`).
   - Injects `#vs-live-config` (including `report_mtime_ns` from the file just read!) immediately before the last `</body>` using `_safe_json_for_script` escaping and `rsplit("</body>", 1)`.
   - Returns `200 OK`, `Content-Type: text/html; charset=utf-8`, `Content-Length: <len(encoded)>`, `Cache-Control: no-store`.
   - If `report_path` is temporarily missing -> `404 Not Found`.
2. `GET /api/review` (requires valid `Host` + `X-VS-Token`):
   - Under `self._lock`:
     - If `not review_path.is_file()`: returns `200 {"exists": false, "review": null, "mtime_ns": null}`.
     - Reads UTF-8 JSON, validates via `ReviewDocument.model_validate(raw)` AND `doc.job_id == self.job_id`.
     - If valid: returns `200 {"exists": true, "review": raw, "mtime_ns": <int>}`.
     - If corrupted, invalid schema, or mismatched `job_id`: returns `200 {"exists": false, "review": null, "mtime_ns": null, "error": "<short reason>"}` cleanly without crashing.
3. `POST /api/review` (requires valid `Host` + `X-VS-Token`):
   - Enforces §4.1.5 framing, size, JSON, `ReviewDocument`, and `job_id` validation.
   - Atomically writes formatted UTF-8 JSON to `work_dir / "review.json"` under `self._lock`.
   - Returns `200 {"ok": true, "saved_at": "<utc_iso>", "review_path": "<str>", "mtime_ns": <int>, "summary": {...}}`.
4. `GET /api/status` (requires valid `Host` + `X-VS-Token`):
   - Reads `report_path.stat().st_mtime_ns` (or `None` if missing), `review_path.stat().st_mtime_ns` (or `None`), and reads `load_revision_history(work_dir)` safely (catching `RevisionError` / `OSError` -> `None`) to get `(latest_revision_id, revision_count)`.
   - Returns `200`:
     ```json
     {
       "job_id": "...",
       "report_mtime_ns": 1795932938000000000,
       "latest_revision_id": "rev_0001",
       "revision_count": 1,
       "review_exists": true,
       "review_mtime_ns": 1795932900000000000
     }
     ```
5. `POST /api/shutdown` (requires valid `Host` + `X-VS-Token`; `GET`/`HEAD` rejected with `405`):
   - Rejects `Transfer-Encoding` (`400`); if `Content-Length` is provided, requires valid unsigned base-10 digits `<= 4096` and drains body.
   - Replies `200 {"ok": true, "stopping": true}` with `Connection: close`, `Cache-Control: no-store`, and schedules `self._httpd.shutdown()` asynchronously from a detached daemon thread (idempotent, deadlock-free) so `serve_forever()` exits cleanly with code `0`.
6. Static assets (`GET`/`HEAD` `/<allowlisted_dir>/<relpath>`, requires valid `Host`):
   - Serves files strictly matching §4.1.6 with accurate MIME types (`.js`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, `.json`, `.css`, `.html`).

### 4.3 Python API & Lifecycle (`ReviewSyncServer`)
```python
class ReviewSyncServer:
    def __init__(
        self,
        *,
        job_id: str,
        work_dir: Path,
        report_path: Path,
        port: int = 0,
        token: str | None = None,
    ) -> None: ...

    @property
    def port(self) -> int: ...
    @property
    def url(self) -> str: ...  # http://127.0.0.1:<port>/
    @property
    def token(self) -> str: ...
    @property
    def review_path(self) -> Path: ...

    def start(self) -> None: ...         # starts background daemon thread
    def serve_forever(self) -> None: ... # blocking foreground loop on caller thread (Windows Ctrl+C clean)
    def stop(self) -> None: ...          # deadlock-free idempotent shutdown + server_close
    def __enter__(self) -> ReviewSyncServer: ...
    def __exit__(self, *args: object) -> None: ...
```
Lifecycle invariants:
- `__init__` binds a `ThreadingHTTPServer` subclass with `daemon_threads = True` and `allow_reuse_address = True` on `("127.0.0.1", port)` immediately so `self.port` and `self.url` are valid before `start()` or `serve_forever()`.
- `stop()` is 100% idempotent and deadlock-free:
  - If neither `start()` nor `serve_forever()` was ever started, `stop()` MUST NOT call `self._httpd.shutdown()` (avoiding Python `BaseServer.__is_shut_down.wait()` deadlock); it simply closes the socket via `server_close()`.
  - If a background thread was started via `start()`, `stop()` calls `self._httpd.shutdown()` and joins the thread (with timeout), then calls `server_close()`.
  - If `serve_forever()` ran on the main thread and exited via `KeyboardInterrupt`, `finally: server.stop()` closes the socket cleanly without hanging.

---

## 5. Frontend Live-Sync & Reload Prompt Contract (`inspection_report.html`)

1. **Strict activation guard**:
   - Reads `#vs-live-config` JSON script element if present.
   - Activates live sync ONLY when `#vs-live-config` parses cleanly, has non-empty `token`, matches `jobId`, AND `location.protocol === "http:"` with `location.hostname === "127.0.0.1" || location.hostname === "localhost"`.
   - Under `file://` or without `#vs-live-config`: live sync is completely inert, `#syncPill` and `#updateBanner` stay `hidden`, zero `fetch()` calls ever occur!
2. **UI Elements (all localized `zh` / `en`, rendered strictly via `textContent`, zero `"eval"` substring)**:
   - Explicit CSS guard: `#syncPill[hidden], #updateBanner[hidden] { display: none; }` so `.btn { display: inline-flex; }` and banner `display: flex` never override `[hidden]`.
   - Topbar status pill `#syncPill` (button, `hidden` in offline mode):
     - States: `synced` (`已自动同步` / `Auto-synced`), `saving` (`同步中…` / `Syncing…`), `error` (`同步断开` / `Sync offline`).
     - Clicking `#syncPill` calls `flushPendingNotes()` then performs an immediate `POST /api/review`, showing a toast confirming sync to `review.json` (and noting the user can now tell the Agent).
   - Non-intrusive live update banner `#updateBanner` (`hidden` until rebuilt report lands):
     - Placed **inside `<section class="doc">` at the top of `.doc-inner` directly above `.doc-head`** (preserving `<body>`'s 3-row CSS grid `<header>`, `<nav>`, `<main>` intact!).
     - Baseline tracking:
       - `baselineReportMtimeNs`: initialized from `liveConfig.report_mtime_ns` (or on first `/api/status` response if absent).
       - `baselineRevId`: initialized at boot from `REVS.length ? String(REVS[REVS.length - 1].revision_id || "") : null`.
     - Trigger condition: show `#updateBanner` **ONLY** when `data.report_mtime_ns != null && baselineReportMtimeNs != null && data.report_mtime_ns !== baselineReportMtimeNs` (preventing premature alerts while `revise` is still exporting/rebuilding `inspection_report.html` or when `--no-report` is used).
     - Text: if `data.latest_revision_id && data.latest_revision_id !== baselineRevId`, display `"检测到新修订（{rev}），点击刷新查看改动 Diff"` / `"New revision ({rev}) ready — click to reload and view Diff"`; otherwise display `"报告已更新，点击刷新"` / `"Report updated — click to reload"`.
     - Reload button `#updateReloadBtn`: calls `flushPendingNotes()`, `await flushLiveSync()` (normal `fetch`, without `keepalive` 64 KiB cap) if dirty or pending, then calls `location.reload()`.
3. **Boot Hydration, Concurrency & Flush Guarantees**:
   - Track `hydrated = false`, `localEditedBeforeHydration = false`, monotonic `syncVersion = 0`, and `syncedVersion = 0`.
   - Any local user mutation calling `saveReview()` (when `!suppressSync`):
     - Increments `syncVersion += 1`.
     - If `!hydrated`, sets `localEditedBeforeHydration = true`.
     - Schedules debounced `POST /api/review` (`300 ms`).
   - On boot (live mode): `GET /api/review` with `X-VS-Token`:
     - On response, sets `hydrated = true`:
       - If `localEditedBeforeHydration` is `true`: DO NOT overwrite `review` with disk state; immediately schedule/flush local state to server so user edits win!
       - Else if `data.exists === true && data.review`: calls `ingestReview(data.review, { suppressSync: true })` (NOTE: `ingestReview(payloadOrJson, opts)` accepts optional `{ suppressSync: false }`, 100% backward-compatible with `window.__VIDEO_SCRIBE_IMPORT_REVIEW__(payload)`), sets `syncedVersion = syncVersion`, and sets `#syncPill` to `synced`.
       - Else if `data.error`: shows a non-blocking warning toast and leaves disk untouched until the user edits or clicks `#syncPill`.
       - Else if `Object.keys(review).length > 0` (user already had localStorage marks before starting `--serve`): increments `syncVersion` and triggers initial `POST /api/review` so disk catches up.
       - Else: sets `syncedVersion = syncVersion`, `#syncPill` -> `synced`.
   - Serialized `POST /api/review` & dirty tracking:
     - Captures `postedVersion = syncVersion` before sending; only marks `syncedVersion = Math.max(syncedVersion, postedVersion)` when HTTP `200` with `ok: true` is returned.
     - `#syncPill` displays `synced` **only** when `syncVersion === syncedVersion`; if `syncVersion > syncedVersion` after a POST completes, schedules a follow-up POST automatically.
   - Safe unload & visibility flush (`pagehide` and `visibilitychange` when `document.visibilityState === "hidden"`):
     - ALWAYS calls `flushPendingNotes()` first so pending `120 ms` `noteTimers` and active `<textarea>` keystrokes are committed into `review` and bump `syncVersion`!
     - If `syncTimer` is pending or `syncVersion > syncedVersion`: clears `syncTimer`, serializes `body = JSON.stringify(buildReviewPayload())`, measures UTF-8 byte length via `new Blob([body]).size`, and dispatches `POST /api/review` setting `keepalive: true` **ONLY** when `byteLength <= 60 * 1024` (omitting `keepalive` for larger payloads to avoid Chromium's 64 KiB `keepalive` drop/TypeError).
   - On `resetBtn`: clears local marks and triggers live sync (writing a valid empty `video-scribe-review/1.1` payload to `review.json` so disk matches UI).
4. **Status Polling**:
   - Polls `GET /api/status` every `poll_ms` (default `2500 ms`), skipping ticks while `document.hidden === true`.
   - On network failure: marks `#syncPill` as `error` (`同步断开`) without toast spam.
   - On recovery (`GET /api/status` succeeds): if `syncVersion > syncedVersion`, immediately re-triggers `POST /api/review` (never flipping `#syncPill` to `synced` while local state is dirty); if `syncVersion === syncedVersion`, restores `#syncPill` to `synced`.

---

## 6. CLI & Pipeline Contract (`cli.py` & `pipeline.py`)

### 6.1 `video-scribe report` (`--serve`, `--port`, `--no-open`)
New options on `report`:
- `--serve` (`bool`, default `False`): serve the generated report over `127.0.0.1` with automatic `<work_dir>/review.json` sync and live revision reload alerts.
- `--port` (`int`, default `0`): loopback port for `--serve` (`0` = auto-pick free port; reject `< 0` or `> 65535` with exit code `2`).
- `--no-open` (`bool`, default `False`): with `--serve`, do not open the default browser automatically.

Validation & execution rules:
- `--serve` + `--json` -> exit code `2` (incompatible: `--serve` blocks in foreground).
- (`--port != 0` or `--no-open`) without `--serve` -> exit code `2` (catch misplaced flags clearly).
- `--port < 0` or `--port > 65535` -> exit code `2`.
- When `--serve` is enabled:
  1. Resolve target **before** calling `generate_report` via `pipeline.resolve_report_serve_target(job_id, work_dir)` (which uses `_resolve_existing_job_dir(job_id, work_dir)` to block path traversal before any work runs, opens `JobStore(resolved_work_dir)`, requires `document = store.load_merged_document()`, and returns `(resolved_work_dir, document.job_id)` — working cleanly even when `manifest is None`!).
  2. Call `pipeline.generate_report(None, work_dir=resolved_work_dir, output_dir=output_dir, embed_keyframes=embed_keyframes, locale=normalized_lang)`.
  3. Construct `ReviewSyncServer(job_id=served_job_id, work_dir=resolved_work_dir, report_path=artifact.path, port=port)`.
  4. Print URL, `review.json` path, and `Ctrl+C` stop hint.
  5. If not `--no-open`, attempt `webbrowser.open(server.url)` wrapped in `try/except Exception` (warning on failure, never crashing).
  6. Run `server.serve_forever()` on the main thread inside `try ... except KeyboardInterrupt ... finally: server.stop()`.

### 6.2 `video-scribe revise` (Default `<work_dir>/review.json` Auto-Discovery)
In `src/video_scribe/pipeline.py`:
- `plan_revision(review_path: str | Path | None = None, job_id: str | None = None, *, work_dir: Path | None = None, plan_output_path: Path | None = None) -> RevisionPlan`
- `revise_with_vlm(review_path: str | Path | None = None, job_id: str | None = None, *, work_dir: Path | None = None, ...)`
- When `review_path is None`:
  - Requires `job_id is not None or work_dir is not None` (else `PipelineError`).
  - Resolves existing job dir via `self._resolve_existing_job_dir(job_id, work_dir)`.
  - Looks up `candidate = default_review_path(target)` (`<work_dir>/review.json`).
  - If `not candidate.is_file()`: raises `PipelineError(f"No review file found at {candidate}; pass --review or annotate via 'video-scribe report --serve'")`.
  - Uses `candidate` as `review_path`.
- In `src/video_scribe/cli.py` (`revise_command`):
  - Line 950 rule:
    `if (plan_only or vlm) and review is None and job_id is None and work_dir is None: usage_error("--plan-only and --vlm require --review, or a job_id/--work-dir containing review.json")`
  - Existing behavior when `--review` IS passed (including inferring `job_id` from `--review` without positional `job_id`) remains 100% unchanged.
  - Existing behavior when neither `--review` nor `job_id`/`--work-dir` is passed still exits with code `2`.

---

## 7. File Ownership Whitelist (Phase 8.2)

Implementation may touch ONLY:
- `docs/architecture/08-live-review-sync-contract.md`
- `docs/roadmap.md`
- `src/video_scribe/revision.py` (`DEFAULT_REVIEW_FILENAME`, `default_review_path`)
- `src/video_scribe/export/review_server.py` (new)
- `src/video_scribe/export/__init__.py` (export `ReviewSyncServer`)
- `src/video_scribe/export/templates/inspection_report.html` (live-sync pill, update banner inside `.doc-inner`, debounced autosave, boot hydration, status polling)
- `src/video_scribe/pipeline.py` (`resolve_report_serve_target`, optional `review_path=None` auto-discovery in `plan_revision` & `revise_with_vlm`)
- `src/video_scribe/cli.py` (`report --serve/--port/--no-open`, `revise` default `review.json` support)
- `tests/unit/test_live_review_sync.py` (new)
- `tests/adversarial/test_phase82_adversarial.py` (new)

---

## 8. Acceptance Criteria (Definition of Done)

1. `ReviewSyncServer` binds `127.0.0.1` only, validates `Host` on every request (`403` on DNS rebinding), injects `#vs-live-config` (with `report_mtime_ns` and `_safe_json_for_script` escaping) in-memory without modifying on-disk HTML, serves allowlisted static assets under `report_dir` cleanly on Windows (`kf%3F000.jpg` works; UNC/drive/`..`/non-allowlisted paths rejected), rejects missing/bad `X-VS-Token` (`403`), rejects `Transfer-Encoding` (`400`), missing `Content-Length` (`411`), negative/duplicate/non-digit `Content-Length` (`400`), oversized payloads (`413`), truncated bodies (`400`), invalid schema / mismatched `job_id` (`400`), and atomically persists valid `video-scribe-review/1.1` JSON to `<work_dir>/review.json`.
2. `ReviewSyncServer.stop()` never deadlocks even if `start()`/`serve_forever()` was never called, and closes cleanly on repeated calls.
3. `GET /api/status` reflects live `report_mtime_ns`, `latest_revision_id`, `revision_count`, and `review_exists` updates immediately after `apply_revision_patch` rebuilds the report; frontend `#updateBanner` renders inside `.doc-inner` only when `report_mtime_ns` changes.
4. `video-scribe revise <job_id> --plan-only` (and `--vlm`) with NO `--review` flag automatically loads `<work_dir>/review.json`; missing `review.json` raises `PipelineError` (exit code `1`); omitting both `--review` and job target exits with code `2`.
5. `video-scribe report --serve` works even when `manifest is None`, blocks `job_id` traversal before `generate_report`, and exits with code `2` on `--serve --json`, `--port -1`, `--port 70000`, or `--no-open` / `--port` without `--serve`.
6. Offline `file://` HTML behavior has zero regressions: existing Phase 3 / 3.3 / 4 / 4.1 report tests (including headless browser DOM tests!) pass 100%, on-disk HTML never contains session tokens, `innerHTML`, or the substring `"eval"`.
7. `ruff check src tests` and full `pytest tests/unit tests/adversarial tests/integration` pass 100%.
8. Hydrogen independent cold-context review returns `APPROVE (0 P0, 0 P1)`.
