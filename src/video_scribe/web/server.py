"""Zero-dependency loopback HTTP server assembly for Video-Scribe Web Studio."""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from video_scribe import __version__
from video_scribe.config import AppConfig
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.recognition.openai_vlm import check_vlm_endpoint
from video_scribe.web import (
    routes_config,
    routes_jobs,
    routes_privacy,
    routes_storage_mcp,
)
from video_scribe.web.http_security import (
    WILDCARD_HOSTS,
    IPv6ThreadingHTTPServer,
    LoopbackHTTPServerBase,
    LoopbackThreadingHTTPServer,
    SecureLoopbackRequestHandler,
    build_allowed_hosts,
    inject_json_script_tag,
)
from video_scribe.web.job_manager import StudioJobManager
from video_scribe.web.job_models import (
    _ARTIFACT_MIME_OVERRIDES,
    MAX_FILES_PER_UPLOAD,
    MAX_JOB_LOGS,
    MAX_PREVIEW_BYTES,
    MAX_TOTAL_UPLOADS,
    MAX_UPLOAD_BYTES,
    UPLOAD_CHUNK_SIZE,
    AINotReadyError,
    FormatUnavailableError,
    IdempotencyConflictError,
    JobBusyError,
    RevisionNotFoundError,
    StudioJobRecord,
    UnsupportedRevisionTargetError,
    _is_allowlisted_artifact_name,
)

STUDIO_TEMPLATE_PATH = Path(__file__).with_name("templates") / "studio.html"


class _StudioRequestHandler(SecureLoopbackRequestHandler):
    """Module-level HTTP request handler dispatching to Web Studio route modules."""

    owner: ClassVar[WebStudioServer]

    def _check_owner_host(self, *, head_only: bool = False) -> bool:
        return self.check_host(self.owner._allowed_hosts, head_only=head_only)

    def _check_owner_token(self, *, head_only: bool = False) -> bool:
        return self.check_token(
            self.owner._token, head_only=head_only, include_csrf_code=True, close_on_fail=True
        )

    def _handle_get_or_head(self, *, head_only: bool) -> None:
        if not self._check_owner_host(head_only=head_only):
            return
        owner = self.owner
        parsed_url = urlsplit(self.path)
        raw_path = parsed_url.path
        query_params = parse_qs(parsed_url.query, keep_blank_values=True)

        if raw_path.startswith("/api/"):
            if not self._check_owner_token(head_only=head_only):
                return
            if (
                routes_config.handle_config_get(self, owner, raw_path, head_only=head_only)
                or routes_privacy.handle_privacy_get(
                    self, owner, raw_path, query_params, head_only=head_only
                )
                or routes_storage_mcp.handle_storage_mcp_get(
                    self, owner, raw_path, query_params, head_only=head_only
                )
                or routes_jobs.handle_jobs_get(
                    self, owner._job_manager, raw_path, query_params, head_only=head_only
                )
            ):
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

        if raw_path == "/":
            try:
                body = owner._render_studio_html()
            except OSError:
                self.send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "studio_template_missing"},
                    head_only=head_only,
                )
                return
            self.send_bytes(
                HTTPStatus.OK, body, content_type="text/html; charset=utf-8", head_only=head_only
            )
            return

        if routes_jobs.handle_reports_get(
            self, owner._job_manager, owner._token, raw_path, head_only=head_only
        ):
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_get_or_head(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_get_or_head(head_only=True)

    def do_POST(self) -> None:
        if not self._check_owner_host() or not self.check_origin():
            return
        owner = self.owner
        raw_path = urlsplit(self.path).path
        if not raw_path.startswith("/api/"):
            self.send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True
            )
            return
        if not self._check_owner_token():
            return
        if (
            routes_config.handle_config_post(self, owner, raw_path)
            or routes_privacy.handle_privacy_post(self, owner, raw_path)
            or routes_storage_mcp.handle_storage_mcp_post(self, owner, raw_path)
            or routes_jobs.handle_jobs_post(self, owner._job_manager, raw_path)
        ):
            return
        if raw_path == "/api/shutdown":
            cl = self.validate_content_length(max_bytes=4096, require_header=False)
            if cl is None:
                return
            if cl > 0:
                self.rfile.read(cl)
            owner._job_manager.begin_shutdown()
            self.send_json(HTTPStatus.OK, {"ok": True, "stopping": True}, close=True)
            owner._schedule_client_shutdown()
            return
        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"}, close=True)

    def do_PUT(self) -> None:
        if not self._check_owner_host() or not self.check_origin():
            return
        owner = self.owner
        raw_path = urlsplit(self.path).path
        if (
            routes_config.handle_config_put(self, owner, owner._token, raw_path)
            or routes_storage_mcp.handle_storage_mcp_put(self, owner, owner._token, raw_path)
            or routes_jobs.handle_jobs_put(self, owner._job_manager, owner._token, raw_path)
        ):
            return
        self.send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True)

    def _reject_method(self) -> None:
        if not self._check_owner_host():
            return
        if self.command in {"DELETE", "PATCH"} and not self.check_origin():
            return
        self.send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, close=True)

    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_OPTIONS = _reject_method


class WebStudioServer(LoopbackHTTPServerBase):
    """Zero-dependency loopback HTTP server for the Video-Scribe Web Studio."""

    _server_label = "WebStudioServer"
    _worker_thread_prefix = "vs-web-studio"
    _shutdown_thread_prefix = "vs-studio-shutdown"

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        work_root: Path | str = Path("work"),
        output_root: Path | str = Path("output"),
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        lang: str = "zh",
        pipeline_factory: Callable[..., Any] | None = None,
        template_path: Path | None = None,
        extra_allowed_hosts: Sequence[str] = (),
        config_dir: Path | str | None = None,
        strict_ai_check: bool | None = None,
        storage_opener: Callable[[Path], None] | None = None,
        mcp_platform: str | None = None,
        mcp_home_dir: Path | None = None,
        mcp_appdata_dir: Path | None = None,
    ) -> None:
        if not isinstance(host, str):
            raise ValueError(f"host must be a string; got {host!r}")
        if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
            raise ValueError(f"port must be an integer between 0 and 65535; got {port!r}")
        if token is not None and (not isinstance(token, str) or not token.strip()):
            raise ValueError("token must be a non-empty string when explicitly provided")
        norm_lang = lang.strip().lower().split("-", 1)[0]
        if norm_lang not in SUPPORTED_REPORT_LOCALES:
            raise ValueError(f"Unsupported studio language {lang!r}")

        self._bind_host, self._lang = host.strip(), norm_lang
        self._template_path = (
            Path(template_path) if template_path is not None else STUDIO_TEMPLATE_PATH
        )
        self._storage_opener = storage_opener
        self._mcp_platform, self._mcp_home_dir, self._mcp_appdata_dir = (
            mcp_platform,
            mcp_home_dir,
            mcp_appdata_dir,
        )
        self._settings_store, self._config, resolved_work, resolved_out = (
            routes_config.load_initial_studio_state(
                config if config is not None else AppConfig(), work_root, output_root, config_dir
            )
        )
        self._job_manager = StudioJobManager(
            base_config=self._config,
            work_root=resolved_work,
            output_root=resolved_out,
            pipeline_factory=pipeline_factory,
            default_lang=self._lang,
            strict_ai_check=strict_ai_check,
            settings_store=self._settings_store,
        )
        self._init_server_lifecycle(
            token if token is not None else secrets.token_urlsafe(32)
        )

        server_cls = (
            IPv6ThreadingHTTPServer if ":" in self._bind_host else LoopbackThreadingHTTPServer
        )
        self._httpd = server_cls((self._bind_host, port), self._build_handler_class())
        self._port = int(self._httpd.server_address[1])
        self._allowed_hosts = build_allowed_hosts(
            self._bind_host,
            self._port,
            allow_bare_loopback=(self._port == 80),
            include_ipv6_loopback=True,
            extra_hosts=extra_allowed_hosts,
            env_hosts=os.environ.get("VIDEO_SCRIBE_UI_ALLOWED_HOSTS", ""),
        )

    def _on_before_shutdown(self) -> None:
        self._job_manager.stop(timeout=5.0)

    @property
    def url(self) -> str:
        display_host = "127.0.0.1" if self._bind_host in WILDCARD_HOSTS else self._bind_host
        if ":" in display_host and not display_host.startswith("["):
            display_host = f"[{display_host}]"
        return f"http://{display_host}:{self._port}/"

    @property
    def job_manager(self) -> StudioJobManager:
        return self._job_manager

    @property
    def work_root(self) -> Path:
        return self._job_manager.work_root

    @property
    def output_root(self) -> Path:
        return self._job_manager.output_root

    def __enter__(self) -> WebStudioServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _render_studio_html(self) -> bytes:
        html_text = self._template_path.read_text(encoding="utf-8")
        studio_cfg = {"token": self._token, "lang": self._lang, "version": __version__}
        return inject_json_script_tag(html_text, "vs-studio-config", studio_cfg).encode("utf-8")

    def _config_payload(self) -> dict[str, Any]:
        return routes_config.build_config_payload(
            self._config,
            self._settings_store,
            self._job_manager,
            lang=self._lang,
            work_root=self.work_root,
            output_root=self.output_root,
            has_custom_opener=(self._storage_opener is not None),
        )

    def _update_vlm_config(self, body: dict[str, Any]) -> dict[str, Any]:
        self._config, result = routes_config.update_vlm_config(
            body,
            current_config=self._config,
            settings_store=self._settings_store,
            job_manager=self._job_manager,
        )
        return result

    def _test_vlm_v3(self, body: dict[str, Any]) -> dict[str, Any]:
        return routes_config.test_vlm_v3(
            body, current_config=self._config, settings_store=self._settings_store
        )

    def _storage_drives_payload(self) -> dict[str, Any]:
        return routes_storage_mcp.storage_drives_payload(
            self.work_root, self.output_root, locked=self._job_manager.has_active_jobs()
        )

    def _update_storage_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        return routes_storage_mcp.update_storage_payload(
            body,
            work_root=self.work_root,
            output_root=self.output_root,
            settings_store=self._settings_store,
            job_manager=self._job_manager,
        )

    def _mcp_clients_payload(self) -> dict[str, Any]:
        return routes_storage_mcp.mcp_clients_payload(
            output_root=self.output_root,
            mcp_platform=self._mcp_platform,
            mcp_home_dir=self._mcp_home_dir,
            mcp_appdata_dir=self._mcp_appdata_dir,
        )

    def _mcp_install_payload(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return routes_storage_mcp.mcp_install_payload(
            body,
            work_root=self.work_root,
            output_root=self.output_root,
            mcp_platform=self._mcp_platform,
            mcp_home_dir=self._mcp_home_dir,
            mcp_appdata_dir=self._mcp_appdata_dir,
        )

    def _check_vlm_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        return routes_config.check_vlm_payload(
            body, current_config=self._config, check_vlm_fn=check_vlm_endpoint
        )

    def _build_handler_class(self) -> type[BaseHTTPRequestHandler]:
        owner_ref = self

        class _BoundStudioRequestHandler(_StudioRequestHandler):
            owner = owner_ref

        return _BoundStudioRequestHandler


__all__ = [
    "AINotReadyError",
    "FormatUnavailableError",
    "IdempotencyConflictError",
    "JobBusyError",
    "MAX_FILES_PER_UPLOAD",
    "MAX_JOB_LOGS",
    "MAX_PREVIEW_BYTES",
    "MAX_TOTAL_UPLOADS",
    "MAX_UPLOAD_BYTES",
    "RevisionNotFoundError",
    "STUDIO_TEMPLATE_PATH",
    "StudioJobManager",
    "StudioJobRecord",
    "UPLOAD_CHUNK_SIZE",
    "UnsupportedRevisionTargetError",
    "WebStudioServer",
    "_ARTIFACT_MIME_OVERRIDES",
    "_is_allowlisted_artifact_name",
    "check_vlm_endpoint",
]
