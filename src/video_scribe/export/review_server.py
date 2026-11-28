"""Loopback HTTP live-sync server for interactive inspection reports (Phase 8.2).

Serves ``inspection_report.html`` and its allowlisted static assets exclusively
over ``127.0.0.1`` with zero external dependencies, injecting an in-memory
session token so every browser review mark / note persists atomically to
``<work_dir>/review.json`` without mutating the on-disk HTML file.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import secrets
import threading
import time
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import ValidationError

from video_scribe.revision import (
    ReviewDocument,
    RevisionError,
    default_review_path,
    load_revision_history,
)

MAX_REVIEW_BYTES = 16 * 1024 * 1024
DEFAULT_POLL_MS = 2500
ALLOWED_STATIC_DIRS: frozenset[str] = frozenset(
    {"report_thumbs", "assets", "report_vendor"}
)

_MIME_OVERRIDES: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}

_TMP_SEQ_LOCK = threading.Lock()
_TMP_SEQ = 0


def _next_tmp_seq() -> int:
    global _TMP_SEQ
    with _TMP_SEQ_LOCK:
        _TMP_SEQ += 1
        return _TMP_SEQ


def _safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safe for embedding inside ``<script type="application/json">``."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _inject_live_config(html: str, config: dict[str, Any]) -> str:
    """Inject ``#vs-live-config`` right before the last ``</body>`` in memory."""
    script_tag = (
        '<script id="vs-live-config" type="application/json">'
        f"{_safe_json_for_script(config)}"
        "</script>"
    )
    head, sep, tail = html.rpartition("</body>")
    if sep:
        return f"{head}{script_tag}\n{sep}{tail}"
    return f"{html}\n{script_tag}\n"


def _atomic_write_json(path: Path, payload: Any) -> int:
    """Atomically write UTF-8 formatted JSON and return the resulting ``st_mtime_ns``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (
        path.parent
        / f".review.{os.getpid()}.{threading.get_ident()}.{_next_tmp_seq()}.tmp"
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
        return path.stat().st_mtime_ns
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _encoding = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


class _LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ReviewSyncServer:
    """Zero-dependency loopback HTTP server syncing browser review marks to ``review.json``."""

    def __init__(
        self,
        *,
        job_id: str,
        work_dir: Path,
        report_path: Path,
        port: int = 0,
        token: str | None = None,
        poll_ms: int = DEFAULT_POLL_MS,
    ) -> None:
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_id must be a non-empty string")
        if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
            raise ValueError(f"port must be an integer between 0 and 65535; got {port!r}")
        if token is not None and (not isinstance(token, str) or not token.strip()):
            raise ValueError("token must be a non-empty string when explicitly provided")
        if not isinstance(poll_ms, int) or isinstance(poll_ms, bool) or poll_ms < 250:
            raise ValueError("poll_ms must be an integer >= 250")

        self._job_id = job_id
        self._work_dir = Path(work_dir).resolve()
        self._report_path = Path(report_path).resolve()
        self._report_dir = self._report_path.parent.resolve()
        self._report_filename = self._report_path.name
        self._review_path = default_review_path(self._work_dir)
        self._token = token if token is not None else secrets.token_urlsafe(24)
        self._poll_ms = poll_ms
        self._io_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._serving_main = False
        self._closed = False
        self._shutdown_requested = False
        self._stopped_by_client = False

        handler_cls = self._build_handler_class()
        self._httpd = _LoopbackThreadingHTTPServer(("127.0.0.1", port), handler_cls)
        self._port = int(self._httpd.server_address[1])
        self._allowed_hosts = frozenset(
            {
                "127.0.0.1",
                "localhost",
                f"127.0.0.1:{self._port}",
                f"localhost:{self._port}",
            }
        )

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/"

    @property
    def token(self) -> str:
        return self._token

    @property
    def review_path(self) -> Path:
        return self._review_path

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def report_path(self) -> Path:
        return self._report_path

    @property
    def stopped_by_client(self) -> bool:
        return self._stopped_by_client

    def _schedule_client_shutdown(self) -> None:
        """Stop ``serve_forever()`` asynchronously after replying to ``POST /api/shutdown``."""
        with self._state_lock:
            self._stopped_by_client = True
            if self._shutdown_requested or self._closed:
                return
            self._shutdown_requested = True
            active = self._serving_main or (
                self._thread is not None and self._thread.is_alive()
            )
        if not active:
            return

        def _do_shutdown() -> None:
            # Brief yield so the HTTP 200 response flushes before shutdown begins.
            time.sleep(0.03)
            try:
                self._httpd.shutdown()
            except Exception:
                pass

        threading.Thread(
            target=_do_shutdown,
            name=f"vs-review-shutdown-{self._port}",
            daemon=True,
        ).start()

    def start(self) -> None:
        """Start serving in a background daemon thread."""
        with self._state_lock:
            if self._closed:
                raise RuntimeError("ReviewSyncServer has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError("ReviewSyncServer is already running")
            thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name=f"vs-review-sync-{self._port}",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def serve_forever(self) -> None:
        """Serve requests on the calling thread until interrupted (Windows Ctrl+C safe)."""
        with self._state_lock:
            if self._closed:
                raise RuntimeError("ReviewSyncServer has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError("ReviewSyncServer is already running")
            self._serving_main = True
        try:
            self._httpd.serve_forever(poll_interval=0.2)
        finally:
            with self._state_lock:
                self._serving_main = False

    def stop(self) -> None:
        """Idempotently shut down and close the listening socket without deadlocking."""
        with self._state_lock:
            already_closed = self._closed
            thread = self._thread
            self._closed = True
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            thread.join(timeout=5.0)
        if not already_closed:
            try:
                self._httpd.server_close()
            except Exception:
                pass

    def __enter__(self) -> ReviewSyncServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _is_valid_host(self, host_headers: list[str] | None) -> bool:
        if not host_headers or len(host_headers) != 1:
            return False
        return host_headers[0].strip().lower() in self._allowed_hosts

    def _is_valid_token(self, provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"), self._token.encode("utf-8")
        )

    def _read_status_payload(self) -> dict[str, Any]:
        report_mtime_ns: int | None = None
        try:
            if self._report_path.is_file():
                report_mtime_ns = self._report_path.stat().st_mtime_ns
        except OSError:
            report_mtime_ns = None

        review_mtime_ns: int | None = None
        try:
            if self._review_path.is_file():
                review_mtime_ns = self._review_path.stat().st_mtime_ns
        except OSError:
            review_mtime_ns = None

        latest_revision_id: str | None = None
        revision_count = 0
        try:
            history = load_revision_history(self._work_dir)
        except (RevisionError, OSError):
            history = None
        if history is not None and history.revisions:
            revision_count = len(history.revisions)
            latest_revision_id = history.revisions[-1].revision_id

        return {
            "job_id": self._job_id,
            "report_mtime_ns": report_mtime_ns,
            "latest_revision_id": latest_revision_id,
            "revision_count": revision_count,
            "review_exists": review_mtime_ns is not None,
            "review_mtime_ns": review_mtime_ns,
        }

    def _read_review_payload(self) -> dict[str, Any]:
        with self._io_lock:
            if not self._review_path.is_file():
                return {"exists": False, "review": None, "mtime_ns": None}
            try:
                mtime_ns = self._review_path.stat().st_mtime_ns
                raw_text = self._review_path.read_text(encoding="utf-8-sig")
                parsed = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": f"Failed to read review.json: {exc}",
                }
            if not isinstance(parsed, dict):
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": "review.json root must be a JSON object",
                }
            try:
                doc = ReviewDocument.model_validate(parsed)
            except ValidationError as exc:
                msg = exc.errors()[0].get("msg", "validation failed")
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": f"Invalid review schema: {msg}",
                }
            if doc.job_id != self._job_id:
                return {
                    "exists": False,
                    "review": None,
                    "mtime_ns": None,
                    "error": (
                        f"review.json job_id {doc.job_id!r} does not match "
                        f"served job {self._job_id!r}"
                    ),
                }
            return {
                "exists": True,
                "review": parsed,
                "mtime_ns": mtime_ns,
            }

    def _save_review_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._io_lock:
            mtime_ns = _atomic_write_json(self._review_path, payload)
        summary = payload.get("summary")
        return {
            "ok": True,
            "saved_at": datetime.now(UTC).isoformat(),
            "review_path": str(self._review_path),
            "mtime_ns": mtime_ns,
            "summary": summary if isinstance(summary, dict) else {},
        }

    def _resolve_static_asset(self, raw_path: str) -> tuple[int, Path | None]:
        """Resolve an allowlisted static asset path without unsafe Windows FS probes."""
        if not raw_path.startswith("/"):
            return HTTPStatus.FORBIDDEN, None
        decoded = unquote(raw_path.lstrip("/"))
        if not decoded or "\x00" in decoded or "\\" in decoded or ":" in decoded:
            return HTTPStatus.FORBIDDEN, None
        segments = decoded.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            return HTTPStatus.FORBIDDEN, None
        if segments[0] not in ALLOWED_STATIC_DIRS or len(segments) < 2:
            return HTTPStatus.NOT_FOUND, None
        try:
            candidate = self._report_dir.joinpath(*segments).resolve()
        except (OSError, RuntimeError, ValueError):
            return HTTPStatus.FORBIDDEN, None
        if not candidate.is_relative_to(self._report_dir):
            return HTTPStatus.FORBIDDEN, None
        try:
            if not candidate.is_file():
                return HTTPStatus.NOT_FOUND, None
        except OSError:
            return HTTPStatus.NOT_FOUND, None
        return HTTPStatus.OK, candidate

    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                *,
                content_type: str,
                head_only: bool = False,
                close: bool = False,
            ) -> None:
                if close:
                    self.close_connection = True
                self.send_response(int(status))
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if close:
                    self.send_header("Connection", "close")
                self.end_headers()
                if not head_only and body:
                    self.wfile.write(body)

            def _send_json(
                self,
                status: int,
                payload: dict[str, Any],
                *,
                head_only: bool = False,
                close: bool = False,
            ) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(
                    status,
                    encoded,
                    content_type="application/json; charset=utf-8",
                    head_only=head_only,
                    close=close,
                )

            def _check_host(self, *, head_only: bool = False) -> bool:
                if not owner._is_valid_host(self.headers.get_all("Host")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "invalid_host"},
                        head_only=head_only,
                        close=True,
                    )
                    return False
                return True

            def _check_token(self, *, head_only: bool = False) -> bool:
                if not owner._is_valid_token(self.headers.get("X-VS-Token")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "forbidden"},
                        head_only=head_only,
                    )
                    return False
                return True

            def _serve_report_html(self, *, head_only: bool) -> None:
                try:
                    if not owner._report_path.is_file():
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "report_not_found"},
                            head_only=head_only,
                        )
                        return
                    mtime_ns = owner._report_path.stat().st_mtime_ns
                    html_text = owner._report_path.read_text(encoding="utf-8")
                except OSError:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "report_not_found"},
                        head_only=head_only,
                    )
                    return
                live_config = {
                    "token": owner._token,
                    "job_id": owner._job_id,
                    "review_path": str(owner._review_path),
                    "poll_ms": owner._poll_ms,
                    "report_mtime_ns": mtime_ns,
                }
                rendered = _inject_live_config(html_text, live_config).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    rendered,
                    content_type="text/html; charset=utf-8",
                    head_only=head_only,
                )

            def _handle_get_or_head(self, *, head_only: bool) -> None:
                if not self._check_host(head_only=head_only):
                    return
                raw_path = urlsplit(self.path).path
                if raw_path.startswith("/api/"):
                    if not self._check_token(head_only=head_only):
                        return
                    if raw_path == "/api/review":
                        self._send_json(
                            HTTPStatus.OK,
                            owner._read_review_payload(),
                            head_only=head_only,
                        )
                        return
                    if raw_path == "/api/status":
                        self._send_json(
                            HTTPStatus.OK,
                            owner._read_status_payload(),
                            head_only=head_only,
                        )
                        return
                    if raw_path == "/api/shutdown":
                        self._send_json(
                            HTTPStatus.METHOD_NOT_ALLOWED,
                            {"error": "method_not_allowed"},
                            head_only=head_only,
                            close=True,
                        )
                        return
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found"},
                        head_only=head_only,
                    )
                    return

                if raw_path in ("/", f"/{owner._report_filename}"):
                    self._serve_report_html(head_only=head_only)
                    return

                status, asset_path = owner._resolve_static_asset(raw_path)
                if status != HTTPStatus.OK or asset_path is None:
                    self._send_json(
                        status,
                        {
                            "error": (
                                "forbidden"
                                if status == HTTPStatus.FORBIDDEN
                                else "not_found"
                            )
                        },
                        head_only=head_only,
                    )
                    return
                try:
                    data = asset_path.read_bytes()
                except OSError:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found"},
                        head_only=head_only,
                    )
                    return
                self._send_bytes(
                    HTTPStatus.OK,
                    data,
                    content_type=_guess_mime_type(asset_path),
                    head_only=head_only,
                )

            def do_GET(self) -> None:
                self._handle_get_or_head(head_only=False)

            def do_HEAD(self) -> None:
                self._handle_get_or_head(head_only=True)

            def do_POST(self) -> None:
                if not self._check_host():
                    return
                raw_path = urlsplit(self.path).path
                if not raw_path.startswith("/api/"):
                    self._send_json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "method_not_allowed"},
                        close=True,
                    )
                    return
                if not self._check_token():
                    return
                if raw_path == "/api/status":
                    self._send_json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "method_not_allowed"},
                        close=True,
                    )
                    return
                if raw_path == "/api/shutdown":
                    if self.headers.get_all("Transfer-Encoding"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "transfer_encoding_not_supported"},
                            close=True,
                        )
                        return
                    cl_headers = self.headers.get_all("Content-Length") or []
                    if len(cl_headers) > 1:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "invalid_content_length"},
                            close=True,
                        )
                        return
                    if len(cl_headers) == 1:
                        raw_cl = cl_headers[0].strip()
                        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "invalid_content_length"},
                                close=True,
                            )
                            return
                        content_length = int(raw_cl)
                        if content_length > 4096:
                            self._send_json(
                                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                {"error": "payload_too_large"},
                                close=True,
                            )
                            return
                        if content_length > 0:
                            self.rfile.read(content_length)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "stopping": True},
                        close=True,
                    )
                    owner._schedule_client_shutdown()
                    return
                if raw_path != "/api/review":
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found"},
                        close=True,
                    )
                    return

                if self.headers.get_all("Transfer-Encoding"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "transfer_encoding_not_supported"},
                        close=True,
                    )
                    return

                cl_headers = self.headers.get_all("Content-Length") or []
                if len(cl_headers) == 0:
                    self._send_json(
                        HTTPStatus.LENGTH_REQUIRED,
                        {"error": "content_length_required"},
                        close=True,
                    )
                    return
                if len(cl_headers) > 1:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_content_length"},
                        close=True,
                    )
                    return
                raw_cl = cl_headers[0].strip()
                if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_content_length"},
                        close=True,
                    )
                    return
                content_length = int(raw_cl)
                if content_length > MAX_REVIEW_BYTES:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"error": "payload_too_large"},
                        close=True,
                    )
                    return

                body = self.rfile.read(content_length) if content_length > 0 else b""
                if len(body) != content_length:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "truncated_body"},
                        close=True,
                    )
                    return

                try:
                    decoded = body.decode("utf-8")
                    payload = json.loads(decoded)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_json"},
                    )
                    return
                if not isinstance(payload, dict):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_review_payload"},
                    )
                    return

                try:
                    doc = ReviewDocument.model_validate(payload)
                except ValidationError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "error": "invalid_review_schema",
                            "detail": exc.errors()[0].get("msg", "validation failed"),
                        },
                    )
                    return
                if doc.job_id != owner._job_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "job_id_mismatch"},
                    )
                    return

                try:
                    result = owner._save_review_payload(payload)
                except OSError as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"write_failed: {exc}"},
                    )
                    return
                self._send_json(HTTPStatus.OK, result)

            def _reject_method(self) -> None:
                if not self._check_host():
                    return
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "method_not_allowed"},
                    close=True,
                )

            do_PUT = _reject_method
            do_DELETE = _reject_method
            do_PATCH = _reject_method
            do_OPTIONS = _reject_method

        return _Handler


__all__ = [
    "ALLOWED_STATIC_DIRS",
    "DEFAULT_POLL_MS",
    "MAX_REVIEW_BYTES",
    "ReviewSyncServer",
]
