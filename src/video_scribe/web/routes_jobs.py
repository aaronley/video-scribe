"""Job submission, upload, frame picker, review, revise, and report routes."""

from __future__ import annotations

import os
import time
from http import HTTPStatus
from typing import Any
from urllib.parse import quote, unquote

from video_scribe.batch import SUPPORTED_VIDEO_EXTENSIONS
from video_scribe.export.review_server import DEFAULT_POLL_MS, MAX_REVIEW_BYTES
from video_scribe.ingest.images import ALL_IMAGE_EXTENSIONS
from video_scribe.pipeline import PipelineError
from video_scribe.revision import RevisionError
from video_scribe.web.http_security import (
    SecureLoopbackRequestHandler,
    guess_mime_type,
    inject_json_script_tag,
)
from video_scribe.web.job_manager import StudioJobManager
from video_scribe.web.job_models import (
    _ARTIFACT_MIME_OVERRIDES,
    MAX_JSON_BODY_BYTES,
    MAX_UPLOAD_BYTES,
    UPLOAD_CHUNK_SIZE,
    AINotReadyError,
    JobBusyError,
    RevisionNotFoundError,
    UnsupportedRevisionTargetError,
    _sanitize_upload_filename,
    _validate_studio_job_id,
)
from video_scribe.web.privacy_views import (
    is_private_job_dir,
    resolve_privacy_preview_image,
)


def _send_job_lookup_error(
    handler: SecureLoopbackRequestHandler,
    exc: Exception,
    *,
    head_only: bool = False,
) -> None:
    if isinstance(exc, PipelineError):
        handler.send_json(
            HTTPStatus.FORBIDDEN, {"error": "invalid_job_id"}, head_only=head_only
        )
    else:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "job_not_found"}, head_only=head_only
        )


def handle_upload(
    handler: SecureLoopbackRequestHandler, job_manager: StudioJobManager
) -> None:
    """Stream an uploaded video or photo file into the session upload staging dir."""
    content_length = handler.validate_content_length(
        max_bytes=MAX_UPLOAD_BYTES, require_header=True, require_positive=True
    )
    if content_length is None:
        return

    raw_filename = handler.headers.get("X-VS-Filename")
    if raw_filename is None or not raw_filename.strip():
        handler.send_json(
            HTTPStatus.BAD_REQUEST, {"error": "missing_filename"}, close=True
        )
        return

    try:
        upload_id = job_manager.validate_upload_id(
            handler.headers.get("X-VS-Upload-Id")
        )
        sanitized_name, kind = _sanitize_upload_filename(
            raw_filename,
            supported_video_extensions=SUPPORTED_VIDEO_EXTENSIONS,
            all_image_extensions=ALL_IMAGE_EXTENSIONS,
        )
    except ValueError as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_upload_request", "detail": str(exc)},
            close=True,
        )
        return

    try:
        target_path, part_path, final_name = job_manager.reserve_upload_destination(
            upload_id, sanitized_name
        )
    except OverflowError as exc:
        handler.send_json(
            HTTPStatus.TOO_MANY_REQUESTS,
            {"error": "upload_limit_exceeded", "detail": str(exc)},
            close=True,
        )
        return
    except ValueError as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_upload_request", "detail": str(exc)},
            close=True,
        )
        return

    committed = False
    bytes_written = 0
    error_response: tuple[HTTPStatus, dict[str, Any]] | None = None
    try:
        remaining = content_length
        with part_path.open("wb") as fh:
            while remaining > 0:
                chunk = handler.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                bytes_written += len(chunk)
                remaining -= len(chunk)

        if bytes_written != content_length:
            error_response = (
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "truncated_upload",
                    "expected": content_length,
                    "received": bytes_written,
                },
            )
        else:
            for attempt in range(3):
                try:
                    os.replace(part_path, target_path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.05)
            committed = True
    except OSError as exc:
        error_response = (
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"upload_write_failed: {exc.__class__.__name__}"},
        )
    finally:
        job_manager.release_upload_reservation(target_path, committed=committed)
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    if error_response is not None:
        handler.send_json(error_response[0], error_response[1], close=True)
        return

    handler.send_json(
        HTTPStatus.OK,
        {
            "upload_id": upload_id,
            "filename": final_name,
            "name": final_name,
            "size_bytes": bytes_written,
            "bytes": bytes_written,
            "kind": kind,
            "estimated_work_bytes": max(bytes_written * 2, 64 * 1024 * 1024),
        },
    )


def handle_save_review(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
) -> None:
    """Validate and atomically persist ``review.json`` for ``job_id``."""
    body = handler.read_json_body(allow_empty=False, max_bytes=MAX_REVIEW_BYTES)
    if body is None:
        return
    try:
        result = job_manager.save_review_payload(job_id, body)
    except (PipelineError, FileNotFoundError) as exc:
        _send_job_lookup_error(handler, exc)
        return
    except ValueError as exc:
        msg = str(exc)
        if msg == "unsafe_review_keys":
            handler.send_json(HTTPStatus.BAD_REQUEST, {"error": "unsafe_review_keys"})
        elif msg == "job_id_mismatch":
            handler.send_json(HTTPStatus.BAD_REQUEST, {"error": "job_id_mismatch"})
        elif msg.startswith("invalid_review_schema:"):
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "invalid_review_schema",
                    "detail": msg.split(":", 1)[1],
                },
            )
        else:
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "invalid_review_payload", "detail": msg},
            )
        return
    except OSError as exc:
        handler.send_json(
            HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"write_failed: {exc}"}
        )
        return
    handler.send_json(HTTPStatus.OK, result)


def _handle_get_artifact_download(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
    name_part: str,
    *,
    head_only: bool,
) -> None:
    status, artifact_path = job_manager.resolve_artifact_path(job_id, name_part)
    if status != HTTPStatus.OK or artifact_path is None:
        handler.send_json(
            status,
            {"error": ("forbidden" if status == HTTPStatus.FORBIDDEN else "not_found")},
            head_only=head_only,
        )
        return
    try:
        data = artifact_path.read_bytes()
    except OSError:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
        )
        return
    content_type = guess_mime_type(artifact_path, _ARTIFACT_MIME_OVERRIDES)
    encoded_name = quote(artifact_path.name, safe="")
    handler.send_bytes(
        HTTPStatus.OK,
        data,
        content_type=content_type,
        head_only=head_only,
        extra_headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"
        },
    )


def _handle_get_job_frames(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> None:
    raw_off = (query_params.get("offset") or ["0"])[0].strip()
    raw_lim = (query_params.get("limit") or ["500"])[0].strip()
    try:
        offset = int(raw_off)
        limit = int(raw_lim)
        if offset < 0 or limit <= 0:
            raise ValueError("bounds")
        limit = min(2000, limit)
    except ValueError:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": "invalid_request"},
            head_only=head_only,
        )
        return
    try:
        payload = job_manager.get_job_frames(job_id, offset=offset, limit=limit)
    except (PipelineError, FileNotFoundError) as exc:
        _send_job_lookup_error(handler, exc, head_only=head_only)
        return
    handler.send_json(HTTPStatus.OK, payload, head_only=head_only)


def _handle_get_frame_image(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
    frame_tail: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> bool:
    fid_part, _, img_kind = frame_tail.partition("/")
    if not fid_part or img_kind not in {"thumb", "full"}:
        return False
    frame_id = unquote(fid_part)
    if is_private_job_dir(job_manager.work_root, job_id):
        try:
            preview_status, preview_path, preview_mime = resolve_privacy_preview_image(
                job_manager.work_root, job_id, frame_id, zone="z1"
            )
        except (ValueError, FileNotFoundError, PipelineError):
            preview_status, preview_path, preview_mime = "forbidden", None, None
        if preview_status != "ok" or preview_path is None:
            handler.send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "privacy_z0_frame_forbidden"},
                head_only=head_only,
            )
            return True
        try:
            img_bytes = preview_path.read_bytes()
        except OSError:
            handler.send_json(
                HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
            )
            return True
        handler.send_bytes(
            HTTPStatus.OK,
            img_bytes,
            content_type=preview_mime or "application/octet-stream",
            head_only=head_only,
            cache_control="no-store",
        )
        return True
    width_val: int | None = None
    if img_kind == "thumb":
        raw_w = (query_params.get("w") or ["320"])[0].strip()
        try:
            width_val = int(raw_w)
            if width_val <= 0:
                raise ValueError("non-positive")
        except ValueError:
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": "invalid_width"},
                head_only=head_only,
            )
            return True
    status, img_path, mime = job_manager.resolve_frame_image(
        job_id, frame_id, width=width_val
    )
    if status != HTTPStatus.OK or img_path is None:
        handler.send_json(
            status,
            {"error": ("forbidden" if status == HTTPStatus.FORBIDDEN else "not_found")},
            head_only=head_only,
        )
        return True
    try:
        img_bytes = img_path.read_bytes()
    except OSError:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
        )
        return True
    handler.send_bytes(
        HTTPStatus.OK,
        img_bytes,
        content_type=mime,
        head_only=head_only,
        cache_control="private, max-age=3600",
    )
    return True


def _handle_get_job_subresource(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    tail: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> bool:
    if "/artifacts/" in tail:
        job_part, _, name_part = tail.partition("/artifacts/")
        _handle_get_artifact_download(
            handler, job_manager, unquote(job_part), name_part, head_only=head_only
        )
        return True

    if "/" in tail:
        job_part, _, sub_part = tail.partition("/")
        job_id = unquote(job_part)
        if job_part and sub_part == "artifacts":
            try:
                payload = job_manager.get_job_artifacts(job_id)
            except (PipelineError, FileNotFoundError) as exc:
                _send_job_lookup_error(handler, exc, head_only=head_only)
                return True
            handler.send_json(HTTPStatus.OK, payload, head_only=head_only)
            return True
        if job_part and sub_part == "frames":
            _handle_get_job_frames(
                handler, job_manager, job_id, query_params, head_only=head_only
            )
            return True
        if job_part and sub_part.startswith("frames/"):
            return _handle_get_frame_image(
                handler,
                job_manager,
                job_id,
                sub_part[len("frames/") :],
                query_params,
                head_only=head_only,
            )
        if job_part and sub_part in {"review", "report-status"}:
            try:
                payload = (
                    job_manager.read_review_payload(job_id)
                    if sub_part == "review"
                    else job_manager.read_report_status_payload(job_id)
                )
            except (PipelineError, FileNotFoundError) as exc:
                _send_job_lookup_error(handler, exc, head_only=head_only)
                return True
            handler.send_json(HTTPStatus.OK, payload, head_only=head_only)
            return True
        return False

    if tail:
        job_id = unquote(tail)
        try:
            detail = job_manager.get_job_detail(job_id)
        except PipelineError as exc:
            _send_job_lookup_error(handler, exc, head_only=head_only)
            return True
        if detail is None:
            handler.send_json(
                HTTPStatus.NOT_FOUND, {"error": "job_not_found"}, head_only=head_only
            )
            return True
        handler.send_json(HTTPStatus.OK, detail, head_only=head_only)
        return True
    return False


def handle_jobs_get(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    raw_path: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> bool:
    """Handle GET/HEAD routes for ``/api/jobs*`` and ``/api/uploads``."""
    if raw_path == "/api/jobs":
        handler.send_json(
            HTTPStatus.OK, {"jobs": job_manager.list_jobs()}, head_only=head_only
        )
        return True
    if raw_path.startswith("/api/jobs/"):
        return _handle_get_job_subresource(
            handler,
            job_manager,
            raw_path[len("/api/jobs/") :],
            query_params,
            head_only=head_only,
        )
    if raw_path == "/api/uploads":
        handler.send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "method_not_allowed"},
            head_only=head_only,
            close=True,
        )
        return True
    return False


def _handle_post_submit_job(
    handler: SecureLoopbackRequestHandler, job_manager: StudioJobManager
) -> None:
    if job_manager.is_stopping:
        cl = handler.validate_content_length(
            max_bytes=MAX_JSON_BODY_BYTES, require_header=False
        )
        if cl is None:
            return
        handler.send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "server_shutting_down"},
            close=True,
        )
        return
    body = handler.read_json_body(allow_empty=False, max_bytes=MAX_JSON_BODY_BYTES)
    if body is None:
        return
    try:
        record = job_manager.submit(body)
    except AINotReadyError:
        handler.send_json(
            HTTPStatus.CONFLICT,
            {"ok": False, "code": "ai_not_ready", "message_key": "cta.need.ai"},
        )
        return
    except RuntimeError:
        handler.send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "server_shutting_down"},
            close=True,
        )
        return
    except FileExistsError as exc:
        handler.send_json(
            HTTPStatus.CONFLICT,
            {"error": "job_already_exists", "detail": str(exc)},
        )
        return
    except (ValueError, PipelineError) as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_job_request", "detail": str(exc)},
        )
        return
    handler.send_json(
        HTTPStatus.ACCEPTED,
        {
            "job_id": record.job_id,
            "status": record.status,
            "stage": record.stage,
        },
    )


def _handle_post_confirm_extract(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
) -> None:
    if job_manager.is_stopping:
        cl = handler.validate_content_length(
            max_bytes=MAX_JSON_BODY_BYTES, require_header=False
        )
        if cl is None:
            return
        handler.send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "server_shutting_down"},
            close=True,
        )
        return
    body = handler.read_json_body(allow_empty=False, max_bytes=MAX_JSON_BODY_BYTES)
    if body is None:
        return
    idem_key = handler.headers.get("Idempotency-Key") or ""
    try:
        status_code, payload = job_manager.confirm_extract(
            job_id, body, idempotency_key=idem_key
        )
    except PipelineError:
        handler.send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_job_id"})
        return
    handler.send_json(status_code, payload)


def _handle_post_export_more(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
) -> None:
    body = handler.read_json_body(allow_empty=False, max_bytes=MAX_JSON_BODY_BYTES)
    if body is None:
        return
    try:
        result = job_manager.export_more(job_id, body)
    except JobBusyError as exc:
        handler.send_json(
            HTTPStatus.CONFLICT,
            {"ok": False, "code": "job_busy", "detail_safe": str(exc)},
        )
        return
    except RevisionNotFoundError as exc:
        handler.send_json(
            HTTPStatus.NOT_FOUND,
            {"ok": False, "code": "job_not_found", "detail_safe": str(exc)},
        )
        return
    except (ValueError, PipelineError) as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": "invalid_request", "detail_safe": str(exc)},
        )
        return
    handler.send_json(HTTPStatus.OK, result)


def _handle_post_revise(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    job_id: str,
) -> None:
    if job_manager.is_stopping:
        cl = handler.validate_content_length(
            max_bytes=MAX_REVIEW_BYTES, require_header=False
        )
        if cl is None:
            return
        handler.send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "server_shutting_down"},
            close=True,
        )
        return
    try:
        _validate_studio_job_id(job_id)
    except PipelineError:
        handler.send_json(
            HTTPStatus.FORBIDDEN, {"error": "invalid_job_id"}, close=True
        )
        return
    body = handler.read_json_body(allow_empty=True, max_bytes=MAX_REVIEW_BYTES)
    if body is None:
        return
    try:
        result = job_manager.revise_job(job_id, body)
    except JobBusyError as exc:
        handler.send_json(
            HTTPStatus.CONFLICT, {"error": "job_busy", "detail": str(exc)}
        )
        return
    except UnsupportedRevisionTargetError as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {
                "error": "batch_collection_revision_unsupported",
                "detail": str(exc),
            },
        )
        return
    except RevisionNotFoundError as exc:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "job_not_found", "detail": str(exc)}
        )
        return
    except RuntimeError:
        handler.send_json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "server_shutting_down"},
            close=True,
        )
        return
    except (ValueError, PipelineError, RevisionError) as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"error": "invalid_revision_request", "detail": str(exc)},
        )
        return
    status_code = (
        HTTPStatus.OK if result.get("mode") == "plan_only" else HTTPStatus.ACCEPTED
    )
    handler.send_json(status_code, result)


def _handle_post_job_action(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    tail: str,
) -> bool:
    if "/" not in tail:
        return False
    job_part, _, sub_part = tail.partition("/")
    if not job_part:
        return False
    job_id = unquote(job_part)

    if sub_part == "confirm-extract":
        _handle_post_confirm_extract(handler, job_manager, job_id)
        return True
    if sub_part == "export":
        _handle_post_export_more(handler, job_manager, job_id)
        return True
    if sub_part in {"cancel", "pause", "resume"}:
        cl = handler.validate_content_length(max_bytes=4096, require_header=False)
        if cl is None:
            return True
        if cl > 0:
            handler.rfile.read(cl)
        try:
            if sub_part == "cancel":
                handler.send_json(HTTPStatus.OK, job_manager.cancel_job(job_id))
            elif sub_part == "pause":
                handler.send_json(HTTPStatus.OK, job_manager.pause_job(job_id))
            else:
                status_code, payload = job_manager.resume_job(job_id)
                handler.send_json(status_code, payload)
        except PipelineError:
            handler.send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_job_id"})
        return True
    if sub_part == "rescan":
        body = handler.read_json_body(allow_empty=True, max_bytes=MAX_JSON_BODY_BYTES)
        if body is None:
            return True
        try:
            status_code, payload = job_manager.rescan_job(job_id, body)
        except PipelineError:
            handler.send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_job_id"})
            return True
        handler.send_json(status_code, payload)
        return True
    if sub_part == "review":
        handle_save_review(handler, job_manager, job_id)
        return True
    if sub_part == "revise":
        _handle_post_revise(handler, job_manager, job_id)
        return True
    return False


def handle_jobs_post(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    raw_path: str,
) -> bool:
    """Handle POST routes for uploads, source checks, and job control."""
    if raw_path == "/api/uploads":
        handle_upload(handler, job_manager)
        return True
    if raw_path == "/api/source/check":
        body = handler.read_json_body(allow_empty=False, max_bytes=MAX_JSON_BODY_BYTES)
        if body is None:
            return True
        try:
            res = job_manager.check_source(body)
        except ValueError as exc:
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": "invalid_request", "detail_safe": str(exc)},
            )
            return True
        handler.send_json(HTTPStatus.OK, res)
        return True
    if raw_path == "/api/jobs":
        _handle_post_submit_job(handler, job_manager)
        return True
    if raw_path.startswith("/api/jobs/"):
        return _handle_post_job_action(
            handler, job_manager, raw_path[len("/api/jobs/") :]
        )
    return False


def handle_jobs_put(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    expected_token: str,
    raw_path: str,
) -> bool:
    """Handle ``PUT /api/jobs/{job_id}/review``."""
    if not raw_path.startswith("/api/jobs/"):
        return False
    tail = raw_path[len("/api/jobs/") :]
    if "/" not in tail:
        return False
    job_part, _, sub_part = tail.partition("/")
    if not job_part or sub_part != "review":
        return False
    if not handler.check_token(
        expected_token, include_csrf_code=True, close_on_fail=True
    ):
        return True
    handle_save_review(handler, job_manager, unquote(job_part))
    return True


def handle_reports_get(
    handler: SecureLoopbackRequestHandler,
    job_manager: StudioJobManager,
    token: str,
    raw_path: str,
    *,
    head_only: bool,
) -> bool:
    """Serve ``/reports/{job_id}/inspection_report.html`` and allowlisted assets."""
    if not raw_path.startswith("/reports/"):
        return False
    rest = raw_path[len("/reports/") :]
    job_part, sep, rel_part = rest.partition("/")
    if not job_part or not sep or not rel_part:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
        )
        return True
    decoded_job = unquote(job_part)
    status, asset_path = job_manager.resolve_report_asset(decoded_job, rel_part)
    if status != HTTPStatus.OK or asset_path is None:
        handler.send_json(
            status,
            {"error": ("forbidden" if status == HTTPStatus.FORBIDDEN else "not_found")},
            head_only=head_only,
        )
        return True

    if rel_part == "inspection_report.html":
        try:
            work_dir, _so, _eo = job_manager.resolve_job_dirs(decoded_job)
        except PipelineError:
            work_dir = None
        if work_dir is not None and work_dir.is_dir():
            try:
                mtime_ns = asset_path.stat().st_mtime_ns
                html_text = asset_path.read_text(encoding="utf-8")
            except OSError:
                handler.send_json(
                    HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
                )
                return True
            validated_id = work_dir.name
            encoded_job = quote(validated_id, safe="")
            live_config = {
                "job_id": validated_id,
                "token": token,
                "poll_ms": DEFAULT_POLL_MS,
                "report_mtime_ns": mtime_ns,
                "review_url": f"/api/jobs/{encoded_job}/review",
                "status_url": f"/api/jobs/{encoded_job}/report-status",
                "shutdown_url": "",
            }
            data = inject_json_script_tag(
                html_text, "vs-live-config", live_config
            ).encode("utf-8")
            handler.send_bytes(
                HTTPStatus.OK,
                data,
                content_type="text/html; charset=utf-8",
                head_only=head_only,
            )
            return True

    try:
        data = asset_path.read_bytes()
    except OSError:
        handler.send_json(
            HTTPStatus.NOT_FOUND, {"error": "not_found"}, head_only=head_only
        )
        return True
    handler.send_bytes(
        HTTPStatus.OK,
        data,
        content_type=guess_mime_type(asset_path),
        head_only=head_only,
    )
    return True
