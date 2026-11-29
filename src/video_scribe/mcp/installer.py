"""Zero-secret one-click MCP client detector and config installer."""

from __future__ import annotations

import copy
import difflib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

SUPPORTED_MCP_CLIENTS: tuple[str, ...] = (
    "claude_desktop",
    "cursor",
    "windsurf",
    "opencode",
)

_CLIENT_LABELS: dict[str, str] = {
    "claude_desktop": "Claude Desktop",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "opencode": "OpenCode",
}

_CLIENT_ROOT_KEYS: dict[str, str] = {
    "claude_desktop": "mcpServers",
    "cursor": "mcpServers",
    "windsurf": "mcpServers",
    "opencode": "mcp",
}

_SERVER_KEY = "video-scribe"


def _normalize_platform(platform_name: str | None) -> str:
    raw = (platform_name if platform_name is not None else sys.platform).strip().lower()
    if raw.startswith("win"):
        return "win32"
    if raw in {"darwin", "macos", "osx"}:
        return "darwin"
    if raw.startswith("linux"):
        return "linux"
    raise ValueError(f"Unsupported platform {platform_name!r}; expected win32, darwin, or linux")


def _validate_client_id(client_id: str) -> str:
    if not isinstance(client_id, str) or client_id not in SUPPORTED_MCP_CLIENTS:
        raise ValueError(
            f"Unsupported MCP client {client_id!r}; expected one of: "
            f"{', '.join(SUPPORTED_MCP_CLIENTS)}"
        )
    return client_id


def _resolve_homes(
    *,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
) -> tuple[str, Path, Path]:
    plat = _normalize_platform(platform_name)
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    if appdata_dir is not None:
        appdata = Path(appdata_dir).expanduser()
    elif home_dir is None and plat == "win32":
        env_appdata = os.environ.get("APPDATA", "").strip()
        appdata = Path(env_appdata) if env_appdata else (home / "AppData" / "Roaming")
    else:
        appdata = home / "AppData" / "Roaming"
    return plat, home, appdata


def _resolve_client_config_path(
    client_id: str,
    *,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
) -> tuple[Path, Path]:
    cid = _validate_client_id(client_id)
    plat, home, appdata = _resolve_homes(
        platform_name=platform_name,
        home_dir=home_dir,
        appdata_dir=appdata_dir,
    )
    if cid == "claude_desktop":
        if plat == "win32":
            cfg_path = appdata / "Claude" / "claude_desktop_config.json"
        elif plat == "darwin":
            cfg_path = (
                home
                / "Library"
                / "Application Support"
                / "Claude"
                / "claude_desktop_config.json"
            )
        else:
            cfg_path = home / ".config" / "Claude" / "claude_desktop_config.json"
    elif cid == "cursor":
        cfg_path = home / ".cursor" / "mcp.json"
    elif cid == "windsurf":
        cfg_path = home / ".codeium" / "windsurf" / "mcp_config.json"
    else:  # opencode
        cfg_path = home / ".config" / "opencode" / "opencode.json"
    return cfg_path, home


def _abbreviate_home(path: Path, home: Path) -> str:
    try:
        rel = path.relative_to(home)
    except ValueError:
        try:
            rel = path.resolve().relative_to(home.resolve())
        except ValueError:
            return str(path)
    rel_posix = rel.as_posix()
    return "~" if rel_posix == "." else f"~/{rel_posix}"


def _resolve_executable(executable: str | None) -> str:
    if executable is not None:
        cleaned = str(executable).strip()
        if not cleaned:
            raise ValueError("executable must not be empty when provided")
        return cleaned
    found = shutil.which("video-scribe")
    if found:
        return str(Path(found))
    exe_path = Path(sys.executable)
    for name in ("video-scribe.exe", "video-scribe"):
        sibling = exe_path.with_name(name)
        if sibling.is_file():
            return str(sibling)
    if bool(getattr(sys, "frozen", False)):
        return str(exe_path)
    return "video-scribe"


def _require_absolute_path(path: Path, name: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError(f"{name} must be an absolute path: {path}")
    return candidate


def _ensure_root_writable(path: Path, name: str) -> None:
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"{name} exists and is not a directory: {path}")
        probe_dir = path
    else:
        probe_dir = path.parent
        while not probe_dir.exists() and probe_dir != probe_dir.parent:
            probe_dir = probe_dir.parent
        if not probe_dir.is_dir():
            raise ValueError(f"{name} parent directory does not exist or is not writable: {path}")

    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".vs_write_probe_", dir=str(probe_dir))
    except OSError as exc:
        raise ValueError(f"{name} is not writable ({path}): {exc}") from exc
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass


def _read_config_json(path: Path) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Read and validate a JSON object config file.

    Returns ``(parsed_dict, raw_text, error_message)``.
    """
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, None, f"{exc.__class__.__name__}: {exc}"
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, raw_text, f"JSONDecodeError: {exc}"
    if not isinstance(parsed, dict):
        return None, raw_text, f"Expected top-level JSON object, got {type(parsed).__name__}"
    return parsed, raw_text, None


def _unique_backup_path(config_path: Path, timestamp: str | None = None) -> Path:
    stamp = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    base = config_path.with_name(f"{config_path.name}.bak-{stamp}")
    if not base.exists():
        return base
    counter = 1
    while True:
        candidate = config_path.with_name(f"{config_path.name}.bak-{stamp}-{counter}")
        if not candidate.exists():
            return candidate
        counter += 1


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def detect_mcp_clients(
    *,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Detect supported local MCP clients and their video-scribe registration status."""
    results: list[dict[str, Any]] = []
    for client_id in SUPPORTED_MCP_CLIENTS:
        cfg_path, home = _resolve_client_config_path(
            client_id,
            platform_name=platform_name,
            home_dir=home_dir,
            appdata_dir=appdata_dir,
        )
        root_key = _CLIENT_ROOT_KEYS[client_id]
        exists = cfg_path.is_file()
        if exists:
            parsed, _raw, err = _read_config_json(cfg_path)
            if err is not None or parsed is None:
                status = "parse_error"
            else:
                section = parsed.get(root_key)
                if isinstance(section, dict) and _SERVER_KEY in section:
                    status = "configured"
                else:
                    status = "not_configured"
        elif cfg_path.parent.is_dir():
            status = "not_configured"
        else:
            status = "not_installed"

        results.append(
            {
                "id": client_id,
                "label": _CLIENT_LABELS[client_id],
                "status": status,
                "config_path_hint": _abbreviate_home(cfg_path, home),
                "exists": exists,
            }
        )
    return results


def build_mcp_server_entry(
    client_id: str,
    *,
    data_root: Path,
    work_root: Path | None = None,
    output_root: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Build a zero-secret MCP server config entry for ``client_id``."""
    cid = _validate_client_id(client_id)
    resolved_data = _require_absolute_path(data_root, "data_root")
    resolved_work = (
        _require_absolute_path(work_root, "work_root")
        if work_root is not None
        else resolved_data / "work"
    )
    resolved_output = (
        _require_absolute_path(output_root, "output_root")
        if output_root is not None
        else resolved_data / "output"
    )

    if allowed_roots is None:
        effective_allowed: list[Path] = [resolved_data]
    else:
        effective_allowed = []
        seen: set[Path] = set()
        for idx, raw_root in enumerate(allowed_roots):
            abs_root = _require_absolute_path(raw_root, f"allowed_roots[{idx}]")
            if abs_root not in seen:
                seen.add(abs_root)
                effective_allowed.append(abs_root)

    exe = _resolve_executable(executable)
    mcp_args: list[str] = [
        "mcp",
        "--work-root",
        str(resolved_work),
        "--output-root",
        str(resolved_output),
    ]
    for root in effective_allowed:
        mcp_args.extend(["--allowed-root", str(root)])

    if cid == "opencode":
        return {
            "type": "local",
            "command": [exe, *mcp_args],
            "enabled": True,
        }
    return {
        "command": exe,
        "args": mcp_args,
    }


def install_mcp_client(
    client_id: str,
    *,
    data_root: Path,
    work_root: Path | None = None,
    output_root: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
    platform_name: str | None = None,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Install, preview (``dry_run``), or uninstall the zero-secret Video-Scribe MCP entry."""
    cid = _validate_client_id(client_id)
    resolved_data = _require_absolute_path(data_root, "data_root")
    resolved_work = (
        _require_absolute_path(work_root, "work_root")
        if work_root is not None
        else resolved_data / "work"
    )
    resolved_output = (
        _require_absolute_path(output_root, "output_root")
        if output_root is not None
        else resolved_data / "output"
    )

    if not dry_run and not uninstall:
        _ensure_root_writable(resolved_data, "data_root")
        if work_root is not None:
            _ensure_root_writable(resolved_work, "work_root")
        if output_root is not None:
            _ensure_root_writable(resolved_output, "output_root")

    cfg_path, home = _resolve_client_config_path(
        cid,
        platform_name=platform_name,
        home_dir=home_dir,
        appdata_dir=appdata_dir,
    )
    cfg_hint = _abbreviate_home(cfg_path, home)
    root_key = _CLIENT_ROOT_KEYS[cid]

    entry: dict[str, Any] | None = None
    if not uninstall:
        entry = build_mcp_server_entry(
            cid,
            data_root=resolved_data,
            work_root=resolved_work,
            output_root=resolved_output,
            allowed_roots=allowed_roots,
            executable=executable,
        )

    exists = cfg_path.is_file()
    original_raw_bytes: bytes | None = None
    original_text = ""
    original_data: dict[str, Any] = {}

    if exists:
        try:
            original_raw_bytes = cfg_path.read_bytes()
        except OSError as exc:
            return {
                "ok": False,
                "code": "parse_error",
                "message_key": "mcp.err.parse",
                "client_id": cid,
                "config_path_hint": cfg_hint,
                "error": f"Failed to read {cfg_hint}: {exc}",
            }
        parsed, raw_text, err = _read_config_json(cfg_path)
        if err is not None or parsed is None:
            return {
                "ok": False,
                "code": "parse_error",
                "message_key": "mcp.err.parse",
                "client_id": cid,
                "config_path_hint": cfg_hint,
                "error": f"Invalid JSON in {cfg_hint}: {err}",
            }
        original_text = raw_text or ""
        original_data = parsed

    updated_data = copy.deepcopy(original_data)
    changed = False
    if uninstall:
        section = updated_data.get(root_key)
        if section is not None and not isinstance(section, dict):
            return {
                "ok": False,
                "code": "parse_error",
                "message_key": "mcp.err.parse",
                "client_id": cid,
                "config_path_hint": cfg_hint,
                "error": f"Expected '{root_key}' to be a JSON object in {cfg_hint}",
            }
        if isinstance(section, dict) and _SERVER_KEY in section:
            del section[_SERVER_KEY]
            changed = True
    else:
        assert entry is not None
        section = updated_data.get(root_key)
        if section is None:
            section = {}
            updated_data[root_key] = section
        elif not isinstance(section, dict):
            return {
                "ok": False,
                "code": "parse_error",
                "message_key": "mcp.err.parse",
                "client_id": cid,
                "config_path_hint": cfg_hint,
                "error": f"Expected '{root_key}' to be a JSON object in {cfg_hint}",
            }
        if section.get(_SERVER_KEY) != entry:
            changed = True
        section[_SERVER_KEY] = entry

    updated_text = json.dumps(updated_data, ensure_ascii=False, indent=2) + "\n"
    snippet = (
        json.dumps({root_key: {_SERVER_KEY: entry}}, ensure_ascii=False, indent=2)
        if entry is not None
        else "{}"
    )

    if dry_run:
        before_lines = (original_text if exists else "{}\n").splitlines(keepends=True)
        after_lines = updated_text.splitlines(keepends=True)
        diff_preview = "".join(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"{cfg_hint} (before)",
                tofile=f"{cfg_hint} (after)",
            )
        )
        return {
            "ok": True,
            "client_id": cid,
            "config_path_hint": cfg_hint,
            "snippet": snippet,
            "diff_preview": diff_preview,
            "dry_run": True,
            "action": "uninstalled" if uninstall else "installed",
        }

    if uninstall and (not exists or not changed):
        return {
            "ok": True,
            "client_id": cid,
            "config_path_hint": cfg_hint,
            "backup_path_hint": None,
            "restart_required": False,
            "action": "uninstalled",
        }

    backup_path_hint: str | None = None
    if exists and original_raw_bytes is not None:
        backup_path = _unique_backup_path(cfg_path)
        backup_path.write_bytes(original_raw_bytes)
        backup_path_hint = _abbreviate_home(backup_path, home)

    _write_text_atomic(cfg_path, updated_text)
    return {
        "ok": True,
        "client_id": cid,
        "config_path_hint": cfg_hint,
        "backup_path_hint": backup_path_hint,
        "restart_required": True,
        "action": "uninstalled" if uninstall else "installed",
    }
