"""Storage roots, reclaimable cache, and MCP client installer routes for Web Studio."""

from __future__ import annotations

from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol

from video_scribe.mcp.installer import (
    SUPPORTED_MCP_CLIENTS,
    detect_mcp_clients,
    install_mcp_client,
)
from video_scribe.web.http_security import SecureLoopbackRequestHandler
from video_scribe.web.job_manager import StudioJobManager
from video_scribe.web.settings_store import (
    StorageValidationError,
    StudioSettingsStore,
    clean_reclaimable_cache,
    inspect_reclaimable_cache,
    list_storage_drives,
    open_storage_target,
    validate_and_prepare_dir,
)


class StorageMCPRouteOwner(Protocol):
    """Subset of ``WebStudioServer`` used by storage and MCP route handlers."""

    @property
    def work_root(self) -> Path: ...

    @property
    def output_root(self) -> Path: ...

    @property
    def job_manager(self) -> StudioJobManager: ...

    @property
    def _storage_opener(self) -> Callable[[Path], None] | None: ...

    def _storage_drives_payload(self) -> dict[str, Any]: ...
    def _update_storage_payload(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def _mcp_clients_payload(self) -> dict[str, Any]: ...
    def _mcp_install_payload(
        self, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]: ...


def storage_drives_payload(
    work_root: Path, output_root: Path, *, locked: bool
) -> dict[str, Any]:
    """Return available storage drives and active roots."""
    return list_storage_drives(work_root, output_root, locked=locked)


def update_storage_payload(
    body: dict[str, Any],
    *,
    work_root: Path,
    output_root: Path,
    settings_store: StudioSettingsStore,
    job_manager: StudioJobManager,
) -> dict[str, Any]:
    """Validate, persist, and switch Studio ``work_root`` / ``output_root``."""
    raw_work = body.get("work_root")
    raw_out = body.get("output_root")
    if raw_work is None and raw_out is None:
        raise StorageValidationError(
            "invalid_path",
            "Provide work_root or output_root",
            message_key="st.err.invalid",
        )
    new_work = (
        validate_and_prepare_dir(raw_work) if raw_work is not None else work_root
    )
    new_out = (
        validate_and_prepare_dir(raw_out) if raw_out is not None else output_root
    )
    settings_store.save_storage(new_work, new_out)
    job_manager.set_storage_roots(new_work, new_out)
    drives = storage_drives_payload(
        job_manager.work_root,
        job_manager.output_root,
        locked=job_manager.has_active_jobs(),
    )
    return {
        "ok": True,
        "roots": drives["roots"],
        "locked": drives["locked"],
    }


def mcp_clients_payload(
    *,
    output_root: Path,
    mcp_platform: str | None,
    mcp_home_dir: Path | None,
    mcp_appdata_dir: Path | None,
) -> dict[str, Any]:
    """List supported MCP clients and their installation status."""
    clients = detect_mcp_clients(
        platform_name=mcp_platform,
        home_dir=mcp_home_dir,
        appdata_dir=mcp_appdata_dir,
    )
    return {
        "default_data_root": str(output_root.parent),
        "clients": clients,
    }


def mcp_install_payload(
    body: dict[str, Any],
    *,
    work_root: Path,
    output_root: Path,
    mcp_platform: str | None,
    mcp_home_dir: Path | None,
    mcp_appdata_dir: Path | None,
) -> tuple[int, dict[str, Any]]:
    """Install or uninstall Video-Scribe MCP config for a desktop client."""
    client_id = str(body.get("client_id") or "").strip()
    if client_id not in SUPPORTED_MCP_CLIENTS:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "code": "invalid_client",
            "message_key": "err.generic",
        }
    raw_root = body.get("data_root")
    if raw_root is None or (isinstance(raw_root, str) and not raw_root.strip()):
        data_root = output_root.parent
    elif isinstance(raw_root, str):
        data_root = Path(raw_root.strip())
    else:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "code": "invalid_path",
            "message_key": "st.err.invalid",
        }
    dry_run = bool(body.get("dry_run", False))
    uninstall = bool(body.get("uninstall", False))
    if not data_root.is_absolute():
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "code": "invalid_path",
            "message_key": "st.err.invalid",
        }

    use_current_roots = data_root.resolve() == output_root.parent.resolve()
    try:
        result = install_mcp_client(
            client_id,
            data_root=data_root,
            work_root=work_root if use_current_roots else None,
            output_root=output_root if use_current_roots else None,
            dry_run=dry_run,
            uninstall=uninstall,
            platform_name=mcp_platform,
            home_dir=mcp_home_dir,
            appdata_dir=mcp_appdata_dir,
        )
    except ValueError as exc:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "code": "invalid_path",
            "message_key": "st.err.invalid",
            "detail_safe": str(exc),
        }
    if not result.get("ok"):
        return HTTPStatus.CONFLICT, result
    return HTTPStatus.OK, result


def handle_storage_mcp_get(
    handler: SecureLoopbackRequestHandler,
    owner: StorageMCPRouteOwner,
    raw_path: str,
    query_params: dict[str, list[str]],
    *,
    head_only: bool,
) -> bool:
    """Handle GET/HEAD routes for ``/api/storage/*`` and ``/api/mcp/clients``."""
    if raw_path == "/api/storage/drives":
        handler.send_json(
            HTTPStatus.OK, owner._storage_drives_payload(), head_only=head_only
        )
        return True
    if raw_path == "/api/storage/cache":
        raw_days = (query_params.get("older_than_days") or ["30"])[0].strip()
        try:
            days = int(raw_days)
            if days < 0:
                raise ValueError("negative")
        except ValueError:
            handler.send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "code": "invalid_request"},
                head_only=head_only,
            )
            return True
        payload = inspect_reclaimable_cache(
            owner.work_root,
            older_than_days=days,
            active_job_ids=owner.job_manager.active_job_ids(),
        )
        handler.send_json(HTTPStatus.OK, payload, head_only=head_only)
        return True
    if raw_path == "/api/mcp/clients":
        handler.send_json(
            HTTPStatus.OK, owner._mcp_clients_payload(), head_only=head_only
        )
        return True
    return False


def _handle_storage_open_post(
    handler: SecureLoopbackRequestHandler, owner: StorageMCPRouteOwner
) -> None:
    body = handler.read_json_body(allow_empty=False)
    if body is None:
        return
    target = str(body.get("target") or "").strip()
    job_id_val = (
        str(body["job_id"]).strip()
        if isinstance(body.get("job_id"), str) and body["job_id"].strip()
        else None
    )
    try:
        opened = open_storage_target(
            target,
            work_root=owner.work_root,
            output_root=owner.output_root,
            job_id=job_id_val,
            opener=owner._storage_opener,
        )
    except ValueError as exc:
        err_code = (
            "invalid_target"
            if target not in {"work", "output", "job_output"}
            else "invalid_job_id"
        )
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "code": err_code, "detail_safe": str(exc)},
        )
        return
    except FileNotFoundError as exc:
        handler.send_json(
            HTTPStatus.NOT_FOUND,
            {"ok": False, "code": "not_found", "detail_safe": str(exc)},
        )
        return
    handler.send_json(
        HTTPStatus.OK, {"ok": True, "target": target, "path": str(opened)}
    )


def handle_storage_mcp_post(
    handler: SecureLoopbackRequestHandler,
    owner: StorageMCPRouteOwner,
    raw_path: str,
) -> bool:
    """Handle POST routes for ``/api/storage/*`` and ``/api/mcp/install``."""
    if raw_path == "/api/storage/open":
        _handle_storage_open_post(handler, owner)
        return True
    if raw_path == "/api/storage/cache/clean":
        body = handler.read_json_body(allow_empty=True)
        if body is None:
            return True
        raw_days = body.get("older_than_days", 30)
        if isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days < 0:
            handler.send_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "code": "invalid_request"}
            )
            return True
        res = clean_reclaimable_cache(
            owner.work_root,
            older_than_days=raw_days,
            active_job_ids=owner.job_manager.active_job_ids(),
            output_root=owner.output_root,
        )
        handler.send_json(HTTPStatus.OK, {"ok": True, **res})
        return True
    if raw_path == "/api/mcp/install":
        body = handler.read_json_body(allow_empty=False)
        if body is None:
            return True
        status_code, payload = owner._mcp_install_payload(body)
        handler.send_json(status_code, payload)
        return True
    return False


def handle_storage_mcp_put(
    handler: SecureLoopbackRequestHandler,
    owner: StorageMCPRouteOwner,
    expected_token: str,
    raw_path: str,
) -> bool:
    """Handle ``PUT /api/storage``."""
    if raw_path != "/api/storage":
        return False
    if not handler.check_token(
        expected_token, include_csrf_code=True, close_on_fail=True
    ):
        return True
    body = handler.read_json_body(allow_empty=False)
    if body is None:
        return True
    try:
        result = owner._update_storage_payload(body)
    except StorageValidationError as exc:
        handler.send_json(
            HTTPStatus.BAD_REQUEST,
            {
                "ok": False,
                "code": exc.code,
                "message_key": exc.message_key,
                "detail_safe": str(exc),
            },
        )
        return True
    handler.send_json(HTTPStatus.OK, result)
    return True
