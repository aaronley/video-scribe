"""Shared loopback HTTP security, static-path validation, and handler helpers.

Pure Python standard-library leaf module shared by ``video_scribe.web`` and
``video_scribe.export.review_server``. Never import ``video_scribe.*`` modules
from here so import order remains strictly acyclic.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import socket
import threading
import time
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

ALLOWED_STATIC_DIRS: frozenset[str] = frozenset(
    {"report_thumbs", "assets", "report_vendor"}
)
WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", ""})
PROTO_POLLUTION_KEYS: frozenset[str] = frozenset(
    {"__proto__", "constructor", "prototype"}
)
STATIC_MIME_OVERRIDES: dict[str, str] = {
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


class LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    """Daemonized threaded HTTP server with address reuse enabled."""

    daemon_threads = True
    allow_reuse_address = True


class IPv6ThreadingHTTPServer(LoopbackThreadingHTTPServer):
    """IPv6 variant of ``LoopbackThreadingHTTPServer``."""

    address_family = socket.AF_INET6


class LoopbackHTTPServerBase:
    """Lifecycle, host/token checks, and shutdown mixin for loopback HTTP servers."""

    _httpd: LoopbackThreadingHTTPServer
    _port: int
    _token: str
    _allowed_hosts: frozenset[str]
    _server_label: str = "LoopbackServer"
    _worker_thread_prefix: str = "vs-http"
    _shutdown_thread_prefix: str = "vs-http-shutdown"

    def _init_server_lifecycle(self, token: str) -> None:
        self._token = token
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._serving_main = False
        self._closed = False
        self._shutdown_requested = False
        self._stopped_by_client = False

    def _on_before_shutdown(self) -> None:
        """Hook invoked before stopping the underlying ``ThreadingHTTPServer``."""

    @property
    def port(self) -> int:
        return self._port

    @property
    def token(self) -> str:
        return self._token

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

        def _do_shutdown() -> None:
            # Brief yield so the HTTP 200 response flushes before shutdown begins.
            time.sleep(0.03)
            self._on_before_shutdown()
            if active:
                try:
                    self._httpd.shutdown()
                except Exception:
                    pass

        threading.Thread(
            target=_do_shutdown,
            name=f"{self._shutdown_thread_prefix}-{self._port}",
            daemon=True,
        ).start()

    def start(self) -> None:
        """Start serving in a background daemon thread."""
        with self._state_lock:
            if self._closed:
                raise RuntimeError(f"{self._server_label} has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError(f"{self._server_label} is already running")
            thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name=f"{self._worker_thread_prefix}-{self._port}",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def serve_forever(self) -> None:
        """Serve requests on the calling thread until interrupted (Windows Ctrl+C safe)."""
        with self._state_lock:
            if self._closed:
                raise RuntimeError(f"{self._server_label} has already been stopped")
            if self._thread is not None or self._serving_main:
                raise RuntimeError(f"{self._server_label} is already running")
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
        self._on_before_shutdown()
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

    def _is_valid_host(self, host_headers: Sequence[str] | None) -> bool:
        return is_valid_host(host_headers, self._allowed_hosts)

    def _is_valid_token(self, provided: str | None) -> bool:
        return is_valid_token(provided, self._token)


def next_tmp_seq() -> int:
    """Return a process-wide monotonic sequence number for atomic temp files."""
    global _TMP_SEQ
    with _TMP_SEQ_LOCK:
        _TMP_SEQ += 1
        return _TMP_SEQ


def add_allowed_host(allowed: set[str], raw_entry: str, port: int) -> None:
    """Normalize and add an allowed ``Host`` header entry (with/without port)."""
    cleaned = raw_entry.strip().lower()
    if not cleaned:
        return
    allowed.add(cleaned)
    has_explicit_port = (
        ("]:" in cleaned) if cleaned.startswith("[") else (":" in cleaned)
    )
    if not has_explicit_port:
        allowed.add(f"{cleaned}:{port}")


def build_allowed_hosts(
    bind_host: str,
    port: int,
    *,
    allow_bare_loopback: bool = False,
    include_ipv6_loopback: bool = True,
    extra_hosts: Sequence[str] = (),
    env_hosts: str = "",
) -> frozenset[str]:
    """Build the immutable ``Host`` allowlist for a loopback HTTP server."""
    allowed: set[str] = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
    }
    if include_ipv6_loopback:
        allowed.add(f"[::1]:{port}")
    if allow_bare_loopback:
        allowed.update({"127.0.0.1", "localhost"})
        if include_ipv6_loopback:
            allowed.add("[::1]")

    stripped_bind = bind_host.strip()
    if stripped_bind not in WILDCARD_HOSTS:
        norm_bind = stripped_bind.lower()
        if ":" in norm_bind and not norm_bind.startswith("["):
            norm_bind = f"[{norm_bind}]"
        allowed.add(f"{norm_bind}:{port}")
        if allow_bare_loopback:
            allowed.add(norm_bind)

    for entry in extra_hosts:
        if isinstance(entry, str):
            add_allowed_host(allowed, entry, port)
    for entry in env_hosts.split(","):
        add_allowed_host(allowed, entry, port)

    return frozenset(allowed)


def is_valid_host(
    host_headers: Sequence[str] | None, allowed_hosts: AbstractSet[str]
) -> bool:
    """Verify exactly one ``Host`` header is present and in ``allowed_hosts``."""
    if not host_headers or len(host_headers) != 1:
        return False
    return host_headers[0].strip().lower() in allowed_hosts


def is_valid_token(provided: str | None, expected_token: str) -> bool:
    """Constant-time comparison of the ``X-VS-Token`` request header."""
    if not provided:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"), expected_token.encode("utf-8")
    )


def is_valid_origin(
    origin_headers: Sequence[str] | None,
    referer_headers: Sequence[str] | None,
    host_headers: Sequence[str] | None,
) -> bool:
    """Enforce exact same-origin HTTP ``Origin`` / ``Referer`` headers."""
    origins = list(origin_headers or ())
    hosts = list(host_headers or ())
    host_val = hosts[0].strip().lower() if len(hosts) == 1 else ""
    if len(origins) > 1:
        return False
    if len(origins) == 1:
        raw_origin = origins[0].strip()
        if not raw_origin or raw_origin.lower() == "null":
            return False
        parsed = urlsplit(raw_origin)
        return not (
            parsed.scheme.lower() != "http"
            or parsed.netloc.lower() != host_val
            or parsed.path not in {"", "/"}
            or bool(parsed.query)
            or bool(parsed.fragment)
        )

    referers = list(referer_headers or ())
    if len(referers) > 1:
        return False
    if len(referers) == 1:
        parsed = urlsplit(referers[0].strip())
        if parsed.scheme.lower() != "http" or parsed.netloc.lower() != host_val:
            return False
    return True


def has_unsafe_json_keys(value: Any) -> bool:
    """Iteratively reject prototype-pollution object keys anywhere in a JSON tree."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                if isinstance(key, str) and key in PROTO_POLLUTION_KEYS:
                    return True
                if isinstance(item, (dict, list)):
                    stack.append(item)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return False


def validate_content_length_headers(
    transfer_encoding_headers: Sequence[str] | None,
    content_length_headers: Sequence[str] | None,
    *,
    max_bytes: int,
    require_header: bool = True,
    require_positive: bool = False,
) -> tuple[int | None, tuple[HTTPStatus, dict[str, Any]] | None]:
    """Validate ``Transfer-Encoding`` and ``Content-Length`` request headers."""
    if transfer_encoding_headers:
        return None, (
            HTTPStatus.BAD_REQUEST,
            {"error": "transfer_encoding_not_supported"},
        )
    cl_headers = list(content_length_headers or ())
    if len(cl_headers) == 0:
        if require_header:
            return None, (
                HTTPStatus.LENGTH_REQUIRED,
                {"error": "content_length_required"},
            )
        return 0, None
    if len(cl_headers) > 1:
        return None, (
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_content_length"},
        )
    raw_cl = cl_headers[0].strip()
    if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
        return None, (
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_content_length"},
        )
    content_length = int(raw_cl)
    if require_positive and content_length <= 0:
        return None, (
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_content_length"},
        )
    if content_length > max_bytes:
        return None, (
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            {"error": "payload_too_large"},
        )
    return content_length, None


def resolve_allowlisted_static_path(
    base_dir: Path | None,
    raw_relpath: str,
    *,
    allowed_dirs: AbstractSet[str] = ALLOWED_STATIC_DIRS,
    allowed_root_files: AbstractSet[str] = frozenset(),
    forbidden_top_names: AbstractSet[str] = frozenset(),
    require_leading_slash: bool = False,
) -> tuple[int, Path | None]:
    """Safely resolve an allowlisted static file path inside ``base_dir``."""
    if require_leading_slash:
        if not raw_relpath.startswith("/"):
            return HTTPStatus.FORBIDDEN, None
        decoded = unquote(raw_relpath.lstrip("/"), encoding="utf-8", errors="replace")
    else:
        decoded = unquote(raw_relpath, encoding="utf-8", errors="replace").lstrip("/")

    if not decoded or "\x00" in decoded or "\\" in decoded or ":" in decoded:
        return HTTPStatus.FORBIDDEN, None
    segments = decoded.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return HTTPStatus.FORBIDDEN, None

    is_root_file = len(segments) == 1 and segments[0] in allowed_root_files
    is_allowed_dir = len(segments) >= 2 and segments[0] in allowed_dirs
    if not (is_root_file or is_allowed_dir):
        if segments[0].lower() in forbidden_top_names:
            return HTTPStatus.FORBIDDEN, None
        return HTTPStatus.NOT_FOUND, None

    if base_dir is None or not base_dir.is_dir():
        return HTTPStatus.NOT_FOUND, None
    base = base_dir.resolve()
    try:
        candidate = base.joinpath(*segments).resolve()
    except (OSError, RuntimeError, ValueError):
        return HTTPStatus.FORBIDDEN, None
    if not candidate.is_relative_to(base):
        return HTTPStatus.FORBIDDEN, None
    if is_allowed_dir:
        try:
            allowed_subdir = (base / segments[0]).resolve()
        except (OSError, RuntimeError, ValueError):
            return HTTPStatus.FORBIDDEN, None
        if not allowed_subdir.is_relative_to(base) or not candidate.is_relative_to(
            allowed_subdir
        ):
            return HTTPStatus.FORBIDDEN, None
    elif is_root_file:
        allowed_root_lower = {name.lower() for name in allowed_root_files}
        if candidate.parent != base or candidate.name.lower() not in allowed_root_lower:
            return HTTPStatus.FORBIDDEN, None
    try:
        if not candidate.is_file():
            return HTTPStatus.NOT_FOUND, None
    except OSError:
        return HTTPStatus.NOT_FOUND, None
    return HTTPStatus.OK, candidate


def guess_mime_type(
    path: Path, extra_overrides: Mapping[str, str] | None = None
) -> str:
    """Return an explicit MIME type override or fall back to ``mimetypes``."""
    ext = path.suffix.lower()
    if extra_overrides and ext in extra_overrides:
        return extra_overrides[ext]
    if ext in STATIC_MIME_OVERRIDES:
        return STATIC_MIME_OVERRIDES[ext]
    guessed, _encoding = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safe for embedding inside ``<script type="application/json">``."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def inject_json_script_tag(html: str, element_id: str, config: dict[str, Any]) -> str:
    """Inject a JSON ``<script>`` tag right before the last ``</body>`` in memory."""
    script_tag = (
        f'<script id="{element_id}" type="application/json">'
        f"{safe_json_for_script(config)}"
        "</script>"
    )
    head, sep, tail = html.rpartition("</body>")
    if sep:
        return f"{head}{script_tag}\n{sep}{tail}"
    return f"{html}\n{script_tag}\n"


def atomic_write_json(path: Path, payload: Any, *, prefix: str = ".vs") -> int:
    """Atomically write UTF-8 JSON and return the resulting ``st_mtime_ns``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = (
        path.parent
        / f"{prefix}.{os.getpid()}.{threading.get_ident()}.{next_tmp_seq()}.tmp"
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


class SecureLoopbackRequestHandler(BaseHTTPRequestHandler):
    """Shared HTTP/1.1 loopback handler enforcing Host/Token/Origin/Content-Length."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        head_only: bool = False,
        close: bool = False,
        cache_control: str = "no-store",
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        if close:
            self.close_connection = True
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, val in extra_headers.items():
                self.send_header(key, val)
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        head_only: bool = False,
        close: bool = False,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_bytes(
            status,
            encoded,
            content_type="application/json; charset=utf-8",
            head_only=head_only,
            close=close,
        )

    def check_host(
        self, allowed_hosts: AbstractSet[str], *, head_only: bool = False
    ) -> bool:
        if not is_valid_host(self.headers.get_all("Host"), allowed_hosts):
            self.send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "invalid_host"},
                head_only=head_only,
                close=True,
            )
            return False
        return True

    def check_token(
        self,
        expected_token: str,
        *,
        head_only: bool = False,
        include_csrf_code: bool = False,
        close_on_fail: bool = False,
    ) -> bool:
        if not is_valid_token(self.headers.get("X-VS-Token"), expected_token):
            payload: dict[str, Any] = {"error": "forbidden"}
            if include_csrf_code:
                payload["code"] = "csrf"
            self.send_json(
                HTTPStatus.FORBIDDEN,
                payload,
                head_only=head_only,
                close=close_on_fail,
            )
            return False
        return True

    def check_origin(self) -> bool:
        if not is_valid_origin(
            self.headers.get_all("Origin"),
            self.headers.get_all("Referer"),
            self.headers.get_all("Host"),
        ):
            self.send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "invalid_origin", "code": "origin"},
                close=True,
            )
            return False
        return True

    def validate_content_length(
        self,
        *,
        max_bytes: int,
        require_header: bool = True,
        require_positive: bool = False,
    ) -> int | None:
        length, err = validate_content_length_headers(
            self.headers.get_all("Transfer-Encoding"),
            self.headers.get_all("Content-Length"),
            max_bytes=max_bytes,
            require_header=require_header,
            require_positive=require_positive,
        )
        if err is not None:
            status, payload = err
            self.send_json(status, payload, close=True)
            return None
        return length

    def read_json_body(
        self,
        *,
        allow_empty: bool = False,
        max_bytes: int = 1024 * 1024,
        non_dict_error: str = "json_object_required",
    ) -> dict[str, Any] | None:
        content_length = self.validate_content_length(
            max_bytes=max_bytes,
            require_header=not allow_empty,
        )
        if content_length is None:
            return None
        if content_length == 0:
            if allow_empty:
                return {}
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "empty_body"})
            return None
        body = self.rfile.read(content_length)
        if len(body) != content_length:
            self.send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "truncated_body"},
                close=True,
            )
            return None
        try:
            decoded = body.decode("utf-8")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
            return None
        if not isinstance(parsed, dict):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": non_dict_error})
            return None
        return parsed


__all__ = [
    "ALLOWED_STATIC_DIRS",
    "IPv6ThreadingHTTPServer",
    "LoopbackHTTPServerBase",
    "LoopbackThreadingHTTPServer",
    "PROTO_POLLUTION_KEYS",
    "STATIC_MIME_OVERRIDES",
    "SecureLoopbackRequestHandler",
    "WILDCARD_HOSTS",
    "add_allowed_host",
    "atomic_write_json",
    "build_allowed_hosts",
    "guess_mime_type",
    "has_unsafe_json_keys",
    "inject_json_script_tag",
    "is_valid_host",
    "is_valid_origin",
    "is_valid_token",
    "next_tmp_seq",
    "resolve_allowlisted_static_path",
    "safe_json_for_script",
    "validate_content_length_headers",
]
