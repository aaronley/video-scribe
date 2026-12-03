"""Loopback HTTP live-sync server for interactive inspection reports (Phase 8.2).

Serves ``inspection_report.html`` and its allowlisted static assets exclusively
over ``127.0.0.1`` with zero external dependencies, injecting an in-memory
session token so every browser review mark / note persists atomically to
``<work_dir>/review.json`` without mutating the on-disk HTML file.
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

from pydantic import ValidationError

from video_scribe.revision import (
    ReviewDocument,
    RevisionError,
    default_review_path,
    load_revision_history,
)
from video_scribe.schemas.document_ir import PrivacyViewMetadata
from video_scribe.web.http_security import (
    ALLOWED_STATIC_DIRS,
    LoopbackHTTPServerBase,
    LoopbackThreadingHTTPServer,
    SecureLoopbackRequestHandler,
    atomic_write_json,
    build_allowed_hosts,
    guess_mime_type,
    inject_json_script_tag,
    next_tmp_seq,
    resolve_allowlisted_static_path,
    safe_json_for_script,
)

MAX_REVIEW_BYTES = 16 * 1024 * 1024
DEFAULT_POLL_MS = 2500

# Backward-compatible internal aliases retained for existing callers/tests.
_LoopbackThreadingHTTPServer = LoopbackThreadingHTTPServer
_next_tmp_seq = next_tmp_seq
_safe_json_for_script = safe_json_for_script
_guess_mime_type = guess_mime_type


def _inject_live_config(html: str, config: dict[str, Any]) -> str:
    """Inject ``#vs-live-config`` right before the last ``</body>`` in memory."""
    return inject_json_script_tag(html, "vs-live-config", config)


def _atomic_write_json(path: Path, payload: Any) -> int:
    """Atomically write UTF-8 formatted JSON and return the resulting ``st_mtime_ns``."""
    return atomic_write_json(path, payload, prefix=".review")


class _ReviewRequestHandler(SecureLoopbackRequestHandler):
    """Module-level HTTP request handler bound to a ``ReviewSyncServer``."""

    owner: ClassVar[ReviewSyncServer]

    def _check_owner_host(self, *, head_only: bool = False) -> bool:
        return self.check_host(self.owner._allowed_hosts, head_only=head_only)

    def _check_owner_token(self, *, head_only: bool = False) -> bool:
        return self.check_token(
            self.owner._token,
            head_only=head_only,
            include_csrf_code=False,
            close_on_fail=False,
        )

    def _serve_report_html(self, *, head_only: bool) -> None:
        owner = self.owner
        try:
            if not owner._report_path.is_file():
                self.send_json(
                    HTTPStatus.NOT_FOUND, {"error": "report_not_found"}, head_only=head_only
                )
                return
            mtime_ns = owner._report_path.stat().st_mtime_ns
            html_text = owner._report_path.read_text(encoding="utf-8")
        except OSError:
            self.send_json(
                HTTPStatus.NOT_FOUND, {"error": "report_not_found"}, head_only=head_only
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
        self.send_bytes(
            HTTPStatus.OK, rendered, content_type="text/html; charset=utf-8", head_only=head_only
        )

    def _serve_static_asset(self, raw_path: str, *, head_only: bool) -> None:
        status, asset_path = self.owner._resolve_static_asset(raw_path)
        if status != HTTPStatus.OK or asset_path is None:
            err = "forbidden" if status == HTTPStatus.FORBIDDEN else "not_found"
            self.send_json(status, {"error": err}, head_only=head_only)
            return
        try:
            data = asset_path.read_bytes()
        except OSError:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only)
            return
        self.send_bytes(
            HTTPStatus.OK, data, content_type=_guess_mime_type(asset_path), head_only=head_only
        )

    def _handle_get_or_head(self, *, head_only: bool) -> None:
        if not self._check_owner_host(head_only=head_only):
            return
        owner = self.owner
        raw_path = urlsplit(self.path).path
        if raw_path.startswith("/api/"):
            if not self._check_owner_token(head_only=head_only):
                return
            if raw_path == "/api/review":
                self.send_json(HTTPStatus.OK, owner._read_review_payload(), head_only=head_only)
                return
            if raw_path == "/api/status":
                self.send_json(HTTPStatus.OK, owner._read_status_payload(), head_only=head_only)
                return
            if raw_path == "/api/shutdown":
                self.send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "method_not_allowed"},
                    head_only=head_only,
                    close=True,
                )
                return
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only)
            return

        if raw_path in ("/", f"/{owner._report_filename}"):
            self._serve_report_html(head_only=head_only)
            return
        self._serve_static_asset(raw_path, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_get_or_head(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_get_or_head(head_only=True)

    def _handle_post_shutdown(self) -> None:
        content_length = self.validate_content_length(max_bytes=4096, require_header=False)
        if content_length is None:
            return
        if content_length > 0:
            self.rfile.read(content_length)
        self.send_json(HTTPStatus.OK, {"ok": True, "stopping": True}, close=True)
        self.owner._schedule_client_shutdown()

    def _handle_post_review(self) -> None:
        payload = self.read_json_body(
            allow_empty=False, max_bytes=MAX_REVIEW_BYTES, non_dict_error="invalid_review_payload"
        )
        if payload is None:
            return
        try:
            doc = ReviewDocument.model_validate(payload)
        except ValidationError as exc:
            self.send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "invalid_review_schema",
                    "detail": exc.errors()[0].get("msg", "validation failed"),
                },
            )
            return
        if doc.job_id != self.owner._job_id:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "job_id_mismatch"})
            return
        try:
            result = self.owner._save_review_payload(payload)
        except OSError as exc:
            self.send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"write_failed: {exc}"}
            )
            return
        self.send_json(HTTPStatus.OK, result)

    def do_POST(self) -> None:
        if not self._check_owner_host():
            return
        raw_path = urlsplit(self.path).path
        if not raw_path.startswith("/api/"):
            self.send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True
            )
            return
        if not self._check_owner_token():
            return
        if raw_path == "/api/status":
            self.send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True
            )
            return
        if raw_path == "/api/shutdown":
            self._handle_post_shutdown()
            return
        if raw_path != "/api/review":
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"}, close=True)
            return
        self._handle_post_review()

    def _reject_method(self) -> None:
        if not self._check_owner_host():
            return
        self.send_json(
            HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True
        )

    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_OPTIONS = _reject_method


class ReviewSyncServer(LoopbackHTTPServerBase):
    """Zero-dependency loopback HTTP server syncing browser review marks to ``review.json``."""

    _server_label = "ReviewSyncServer"
    _worker_thread_prefix = "vs-review-sync"
    _shutdown_thread_prefix = "vs-review-shutdown"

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
        self._privacy_view = self._load_privacy_view()
        self._poll_ms = poll_ms
        self._io_lock = threading.Lock()
        self._init_server_lifecycle(
            token if token is not None else secrets.token_urlsafe(24)
        )

        handler_cls = self._build_handler_class()
        self._httpd = LoopbackThreadingHTTPServer(("127.0.0.1", port), handler_cls)
        self._port = int(self._httpd.server_address[1])
        self._allowed_hosts = build_allowed_hosts(
            "127.0.0.1",
            self._port,
            allow_bare_loopback=True,
            include_ipv6_loopback=False,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/"

    @property
    def review_path(self) -> Path:
        return self._review_path

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def report_path(self) -> Path:
        return self._report_path

    def __enter__(self) -> ReviewSyncServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _load_privacy_view(self) -> PrivacyViewMetadata | None:
        path = self._work_dir / "merged_document.json"
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("privacy_view"), dict):
            return None
        try:
            return PrivacyViewMetadata.model_validate(raw["privacy_view"])
        except ValidationError:
            return None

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
            "privacy_view": (
                self._privacy_view.model_dump(mode="json")
                if self._privacy_view is not None
                else None
            ),
            "shareable_external": (
                True
                if self._privacy_view is None
                else self._privacy_view.shareable_external
            ),
            "external_writeback_allowed": (
                True
                if self._privacy_view is None
                else self._privacy_view.shareable_external
            ),
        }

    def _read_review_payload(self) -> dict[str, Any]:
        with self._io_lock:
            if not self._review_path.is_file():
                return {"exists": False, "review": None, "mtime_ns": None}
            try:
                mtime_ns = self._review_path.stat().st_mtime_ns
                parsed = json.loads(self._review_path.read_text(encoding="utf-8-sig"))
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
            return {"exists": True, "review": parsed, "mtime_ns": mtime_ns}

    def _save_review_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if (
            self._privacy_view is not None
            and not self._privacy_view.shareable_external
            and payload.get("shareable_external") is True
        ):
            return {
                "ok": False,
                "error": "privacy_view_forbids_external_share",
            }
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
        return resolve_allowlisted_static_path(
            self._report_dir,
            raw_path,
            allowed_dirs=ALLOWED_STATIC_DIRS,
            require_leading_slash=True,
        )

    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        owner_ref = self

        class _BoundReviewRequestHandler(_ReviewRequestHandler):
            owner = owner_ref

        return _BoundReviewRequestHandler


__all__ = [
    "ALLOWED_STATIC_DIRS",
    "DEFAULT_POLL_MS",
    "MAX_REVIEW_BYTES",
    "ReviewSyncServer",
]
