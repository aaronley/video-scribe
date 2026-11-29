"""Unit and adversarial tests for Phase 13 Track 2 (C1): MCP installer, resources, and progress."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from video_scribe.config import AppConfig, RecognitionConfig
from video_scribe.mcp.installer import (
    SUPPORTED_MCP_CLIENTS,
    build_mcp_server_entry,
    detect_mcp_clients,
    install_mcp_client,
)
from video_scribe.mcp.server import VideoScribeMCPServer
from video_scribe.schemas.export import ExportFormat


def _encode_ndjson(messages: list[dict[str, Any]]) -> bytes:
    return b"".join(
        (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        for msg in messages
    )


def _decode_ndjson(raw: bytes) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in raw.decode("utf-8").splitlines()
        if line.strip()
    ]


def _encode_content_length(messages: list[dict[str, Any]]) -> bytes:
    chunks: list[bytes] = []
    for msg in messages:
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        chunks.append(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    return b"".join(chunks)


def _decode_content_length(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    pos = 0
    while pos < len(raw):
        sep = raw.find(b"\r\n\r\n", pos)
        assert sep != -1, f"Missing LSP header terminator at offset {pos}"
        header_text = raw[pos:sep].decode("ascii")
        headers = {}
        for line in header_text.split("\r\n"):
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        length = int(headers["content-length"])
        body_start = sep + 4
        body_end = body_start + length
        assert body_end <= len(raw)
        frames.append(json.loads(raw[body_start:body_end].decode("utf-8")))
        pos = body_end
    return frames


# --------------------------------------------------------------------------- installer tests
def test_detect_mcp_clients_states_and_platform_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    home.mkdir()
    appdata.mkdir()

    # 1. Fresh home -> all not_installed
    detected_empty = detect_mcp_clients(
        platform_name="win32", home_dir=home, appdata_dir=appdata
    )
    assert [c["id"] for c in detected_empty] == list(SUPPORTED_MCP_CLIENTS)
    assert all(c["status"] == "not_installed" and c["exists"] is False for c in detected_empty)

    hints = {c["id"]: c["config_path_hint"] for c in detected_empty}
    assert hints["cursor"] == "~/.cursor/mcp.json"
    assert hints["windsurf"] == "~/.codeium/windsurf/mcp_config.json"
    assert hints["opencode"] == "~/.config/opencode/opencode.json"

    # Windows/macOS/Linux claude_desktop paths & home abbreviation
    home_appdata = home / "AppData" / "Roaming"
    win_detected = {
        c["id"]: c
        for c in detect_mcp_clients(
            platform_name="win32", home_dir=home, appdata_dir=home_appdata
        )
    }
    assert (
        win_detected["claude_desktop"]["config_path_hint"]
        == "~/AppData/Roaming/Claude/claude_desktop_config.json"
    )
    mac_detected = {
        c["id"]: c for c in detect_mcp_clients(platform_name="darwin", home_dir=home)
    }
    assert (
        mac_detected["claude_desktop"]["config_path_hint"]
        == "~/Library/Application Support/Claude/claude_desktop_config.json"
    )
    lin_detected = {
        c["id"]: c for c in detect_mcp_clients(platform_name="linux", home_dir=home)
    }
    assert (
        lin_detected["claude_desktop"]["config_path_hint"]
        == "~/.config/Claude/claude_desktop_config.json"
    )

    # 2. Seed different states:
    # - claude_desktop: dir exists, no file -> not_configured
    (home_appdata / "Claude").mkdir(parents=True)
    # - cursor: valid JSON without video-scribe -> not_configured
    cursor_cfg = home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text('{"mcpServers": {"other": {}}}', encoding="utf-8")
    # - windsurf: malformed JSON -> parse_error
    windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True)
    windsurf_cfg.write_text("{broken json", encoding="utf-8")
    # - opencode: configured
    opencode_cfg = home / ".config" / "opencode" / "opencode.json"
    opencode_cfg.parent.mkdir(parents=True)
    opencode_cfg.write_text(
        json.dumps(
            {
                "mcp": {
                    "video-scribe": {
                        "type": "local",
                        "command": ["video-scribe", "mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    states = {
        c["id"]: c
        for c in detect_mcp_clients(
            platform_name="win32", home_dir=home, appdata_dir=home_appdata
        )
    }
    assert states["claude_desktop"]["status"] == "not_configured"
    assert states["claude_desktop"]["exists"] is False
    assert states["cursor"]["status"] == "not_configured"
    assert states["cursor"]["exists"] is True
    assert states["windsurf"]["status"] == "parse_error"
    assert states["windsurf"]["exists"] is True
    assert states["opencode"]["status"] == "configured"
    assert states["opencode"]["exists"] is True


def test_build_entry_and_install_all_four_clients_zero_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_a = "sk-live-secret-never-embed-111"
    secret_b = "vs-secret-never-embed-222"
    monkeypatch.setenv("OPENAI_API_KEY", secret_a)
    monkeypatch.setenv("VIDEO_SCRIBE_VLM_API_KEY", secret_b)

    home = tmp_path / "home"
    home.mkdir()
    appdata = home / "AppData" / "Roaming"
    data_root = tmp_path / "data_on_d"
    data_root.mkdir()

    for client_id in SUPPORTED_MCP_CLIENTS:
        entry = build_mcp_server_entry(
            client_id,
            data_root=data_root,
            executable="video-scribe",
        )
        serialized_entry = json.dumps(entry)
        assert "env" not in entry
        assert secret_a not in serialized_entry
        assert secret_b not in serialized_entry
        assert "API_KEY" not in serialized_entry

        if client_id == "opencode":
            assert entry["type"] == "local"
            assert entry["enabled"] is True
            assert entry["command"][:2] == ["video-scribe", "mcp"]
            cmd_tokens = entry["command"]
        else:
            assert entry["command"] == "video-scribe"
            assert entry["args"][0] == "mcp"
            cmd_tokens = [entry["command"], *entry["args"]]

        assert "--work-root" in cmd_tokens
        assert str(data_root / "work") in cmd_tokens
        assert "--output-root" in cmd_tokens
        assert str(data_root / "output") in cmd_tokens
        assert "--allowed-root" in cmd_tokens
        assert str(data_root) in cmd_tokens

        # Dry run must not write anything
        dry = install_mcp_client(
            client_id,
            data_root=data_root,
            dry_run=True,
            platform_name="win32",
            home_dir=home,
            appdata_dir=appdata,
            executable="video-scribe",
        )
        assert dry["ok"] is True
        assert dry["dry_run"] is True
        assert "video-scribe" in dry["snippet"]
        assert "diff_preview" in dry and "+ " in dry["diff_preview"]
        assert secret_a not in dry["snippet"]
        assert secret_b not in dry["snippet"]

    # Confirm dry_run left home completely untouched
    assert list(home.iterdir()) == []

    # Real install for all 4 clients
    for client_id in SUPPORTED_MCP_CLIENTS:
        res = install_mcp_client(
            client_id,
            data_root=data_root,
            platform_name="win32",
            home_dir=home,
            appdata_dir=appdata,
            executable="video-scribe",
        )
        assert res["ok"] is True
        assert res["restart_required"] is True
        assert res["action"] == "installed"
        assert res["backup_path_hint"] is None

    # Verify files on disk contain zero secrets and match client schemas
    claude_data = json.loads(
        (appdata / "Claude" / "claude_desktop_config.json").read_text(encoding="utf-8")
    )
    assert "video-scribe" in claude_data["mcpServers"]
    cursor_data = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert "video-scribe" in cursor_data["mcpServers"]
    windsurf_data = json.loads(
        (home / ".codeium" / "windsurf" / "mcp_config.json").read_text(encoding="utf-8")
    )
    assert "video-scribe" in windsurf_data["mcpServers"]
    opencode_data = json.loads(
        (home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert opencode_data["mcp"]["video-scribe"]["type"] == "local"
    assert opencode_data["mcp"]["video-scribe"]["enabled"] is True

    for path in home.rglob("*.json"):
        raw = path.read_text(encoding="utf-8")
        assert secret_a not in raw
        assert secret_b not in raw


def test_install_preserves_siblings_creates_unique_backups_and_uninstalls(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data_root = tmp_path / "data"
    data_root.mkdir()

    cursor_cfg = home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    initial_obj = {
        "theme": "solarized",
        "mcpServers": {
            "existing-tool": {"command": "npx", "args": ["-y", "other-mcp"]},
        },
    }
    initial_raw = json.dumps(initial_obj, indent=2) + "\n"
    cursor_cfg.write_text(initial_raw, encoding="utf-8")

    # Install #1 -> creates backup with exact original bytes and preserves sibling keys
    res1 = install_mcp_client(
        "cursor",
        data_root=data_root,
        home_dir=home,
        executable="video-scribe",
    )
    assert res1["ok"] is True
    assert res1["backup_path_hint"] is not None
    assert res1["backup_path_hint"].startswith("~/.cursor/mcp.json.bak-")

    backups_1 = list(cursor_cfg.parent.glob("mcp.json.bak-*"))
    assert len(backups_1) == 1
    assert backups_1[0].read_text(encoding="utf-8") == initial_raw

    after_1 = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert after_1["theme"] == "solarized"
    assert after_1["mcpServers"]["existing-tool"] == {"command": "npx", "args": ["-y", "other-mcp"]}
    assert "video-scribe" in after_1["mcpServers"]

    # Install #2 immediately (likely same second) -> unique backup filename, no clobber
    custom_work = tmp_path / "custom_work"
    custom_out = tmp_path / "custom_out"
    res2 = install_mcp_client(
        "cursor",
        data_root=data_root,
        work_root=custom_work,
        output_root=custom_out,
        allowed_roots=[data_root, custom_work, custom_out],
        home_dir=home,
        executable="video-scribe",
    )
    assert res2["ok"] is True
    backups_2 = list(cursor_cfg.parent.glob("mcp.json.bak-*"))
    assert len(backups_2) == 2

    # Uninstall -> removes ONLY video-scribe, keeps existing-tool & theme
    res_un = install_mcp_client(
        "cursor",
        data_root=data_root,
        uninstall=True,
        home_dir=home,
    )
    assert res_un["ok"] is True
    assert res_un["action"] == "uninstalled"
    assert res_un["restart_required"] is True
    assert res_un["backup_path_hint"] is not None

    after_un = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert after_un["theme"] == "solarized"
    assert after_un["mcpServers"] == {
        "existing-tool": {"command": "npx", "args": ["-y", "other-mcp"]}
    }

    # Uninstall again when already absent -> no-op, no extra backup
    backup_count_before = len(list(cursor_cfg.parent.glob("mcp.json.bak-*")))
    res_un2 = install_mcp_client(
        "cursor",
        data_root=data_root,
        uninstall=True,
        home_dir=home,
    )
    assert res_un2["ok"] is True
    assert res_un2["restart_required"] is False
    assert res_un2["backup_path_hint"] is None
    assert len(list(cursor_cfg.parent.glob("mcp.json.bak-*"))) == backup_count_before


def test_malformed_json_aborts_untouched_and_invalid_inputs_rejected(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data_root = tmp_path / "data"
    data_root.mkdir()

    windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True)
    broken = '{"mcpServers": {oops'
    windsurf_cfg.write_text(broken, encoding="utf-8")

    # Both real install and dry_run and uninstall must abort with parse_error without modifying file
    for kwargs in (
        {"dry_run": False, "uninstall": False},
        {"dry_run": True, "uninstall": False},
        {"dry_run": False, "uninstall": True},
    ):
        res = install_mcp_client(
            "windsurf",
            data_root=data_root,
            home_dir=home,
            **kwargs,
        )
        assert res["ok"] is False
        assert res["code"] == "parse_error"
        assert res["message_key"] == "mcp.err.parse"
        assert windsurf_cfg.read_text(encoding="utf-8") == broken
        assert list(windsurf_cfg.parent.glob("*.bak-*")) == []

    # Invalid client_id rejected
    with pytest.raises(ValueError, match="Unsupported MCP client"):
        install_mcp_client("unknown_client", data_root=data_root, home_dir=home)
    with pytest.raises(ValueError, match="Unsupported MCP client"):
        build_mcp_server_entry("unknown_client", data_root=data_root)

    # Relative data_root / work_root / output_root rejected
    with pytest.raises(ValueError, match="absolute path"):
        install_mcp_client("cursor", data_root=Path("relative/data"), home_dir=home)
    with pytest.raises(ValueError, match="absolute path"):
        install_mcp_client(
            "cursor",
            data_root=data_root,
            work_root=Path("relative_work"),
            home_dir=home,
        )
    with pytest.raises(ValueError, match="absolute path"):
        install_mcp_client(
            "cursor",
            data_root=data_root,
            output_root=Path("relative_out"),
            home_dir=home,
        )

    # Non-writable data_root (e.g. points to an existing regular file) rejected when writing
    not_a_dir = tmp_path / "file_not_dir.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        install_mcp_client("cursor", data_root=not_a_dir, home_dir=home)


# ----------------------------------------------------------------- MCP resources & progress
def test_mcp_tool_schemas_include_all_export_formats(tmp_path: Path) -> None:
    stdin_buf = io.BytesIO(
        _encode_ndjson([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    )
    stdout_buf = io.BytesIO()
    VideoScribeMCPServer(
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
        stdin_stream=stdin_buf,
        stdout_stream=stdout_buf,
    ).serve_forever()
    resps = _decode_ndjson(stdout_buf.getvalue())
    tools = {t["name"]: t for t in resps[0]["result"]["tools"]}
    expected_formats = [fmt.value for fmt in ExportFormat]
    assert expected_formats == ["md", "docx", "pdf", "obsidian", "notion", "json"]
    for tool_name in (
        "video_scribe_extract",
        "video_scribe_batch_extract",
        "video_scribe_revise",
    ):
        assert (
            tools[tool_name]["inputSchema"]["properties"]["formats"]["items"]["enum"]
            == expected_formats
        )


def test_mcp_resources_list_read_traversal_and_redaction(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    job_id = "job_alpha"
    secret = "sk-resource-secret-987654"

    (work_root / job_id).mkdir(parents=True)
    (work_root / job_id / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "completed",
                "current_stage": "done",
                "created_at": "2026-11-29T00:00:00Z",
                "updated_at": "2026-11-29T00:05:00Z",
                "note": f"token={secret}",
            }
        ),
        encoding="utf-8",
    )
    # Hidden and _uploads should be ignored
    (work_root / "_uploads").mkdir()
    (work_root / ".hidden").mkdir()

    (output_root / job_id).mkdir(parents=True)
    (output_root / job_id / "lecture_notes.md").write_text(
        f"# Lecture\n\nSecret leak: {secret}\n", encoding="utf-8"
    )
    (output_root / job_id / "provenance.json").write_text(
        json.dumps({"job_id": job_id, "auth": f"Bearer {secret}"}),
        encoding="utf-8",
    )

    # Large document job (> 2 MiB) to verify 2 MiB cap
    big_job = "job_big"
    (output_root / big_job).mkdir(parents=True)
    (output_root / big_job / "document.md").write_text(
        "A" * (2 * 1024 * 1024 + 5000), encoding="utf-8"
    )

    messages: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": "videoscribe://jobs"},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {"uri": f"videoscribe://jobs/{job_id}/document"},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": f"videoscribe://jobs/{job_id}/provenance"},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": f"videoscribe://jobs/{job_id}/manifest"},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "resources/read",
            "params": {"uri": f"videoscribe://jobs/{big_job}/document"},
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "resources/read",
            "params": {"uri": "videoscribe://jobs/../secret/manifest"},
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "resources/read",
            "params": {"uri": "videoscribe://jobs/a%2fb/manifest"},
        },
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "resources/read",
            "params": {"uri": "file:///etc/passwd"},
        },
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "resources/read",
            "params": {"uri": "videoscribe://jobs/missing_job/document"},
        },
    ]

    stdin_buf = io.BytesIO(_encode_ndjson(messages))
    stdout_buf = io.BytesIO()
    cfg = AppConfig(recognition=RecognitionConfig(api_key=secret))
    VideoScribeMCPServer(
        config=cfg,
        work_root=work_root,
        output_root=output_root,
        stdin_stream=stdin_buf,
        stdout_stream=stdout_buf,
    ).serve_forever()

    raw_out = stdout_buf.getvalue()
    assert secret.encode("utf-8") not in raw_out

    resps = _decode_ndjson(raw_out)
    assert len(resps) == 10

    listed_uris = [r["uri"] for r in resps[0]["result"]["resources"]]
    assert "videoscribe://jobs" in listed_uris
    assert f"videoscribe://jobs/{job_id}/document" in listed_uris
    assert f"videoscribe://jobs/{job_id}/provenance" in listed_uris
    assert f"videoscribe://jobs/{job_id}/manifest" in listed_uris
    assert f"videoscribe://jobs/{big_job}/document" in listed_uris

    # jobs summary
    jobs_content = resps[1]["result"]["contents"][0]
    assert jobs_content["mimeType"] == "application/json"
    jobs_json = json.loads(jobs_content["text"])
    assert [j["job_id"] for j in jobs_json["jobs"]] == [job_id]

    # document / provenance / manifest
    doc_content = resps[2]["result"]["contents"][0]
    assert doc_content["mimeType"] == "text/markdown"
    assert "# Lecture" in doc_content["text"]
    assert "[REDACTED]" in doc_content["text"]

    prov_content = resps[3]["result"]["contents"][0]
    assert prov_content["mimeType"] == "application/json"
    assert "[REDACTED]" in prov_content["text"]

    man_content = resps[4]["result"]["contents"][0]
    assert man_content["mimeType"] == "application/json"
    assert "[REDACTED]" in man_content["text"]

    # 2 MiB cap
    big_text = resps[5]["result"]["contents"][0]["text"]
    assert len(big_text.encode("utf-8")) <= 2 * 1024 * 1024
    assert "[truncated at 2 MiB]" in big_text

    # Traversal / invalid URIs -> -32602; missing -> -32002
    for idx in (6, 7, 8):
        assert resps[idx]["error"]["code"] == -32602
    assert resps[9]["error"]["code"] == -32002


def test_mcp_progress_notifications_ndjson_and_content_length(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    work_root.mkdir()

    messages: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {},
                "_meta": {"progressToken": "tok-abc"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {},
                "_meta": {"progressToken": 42},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {},
                "_meta": {"progressToken": ""},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "video_scribe_list_jobs",
                "arguments": {},
                "_meta": {"progressToken": True},
            },
        },
    ]

    for framing in ("ndjson", "content_length"):
        raw_in = (
            _encode_content_length(messages)
            if framing == "content_length"
            else _encode_ndjson(messages)
        )
        stdout_buf = io.BytesIO()
        VideoScribeMCPServer(
            work_root=work_root,
            output_root=tmp_path / "output",
            stdin_stream=io.BytesIO(raw_in),
            stdout_stream=stdout_buf,
        ).serve_forever()

        raw_out = stdout_buf.getvalue()
        frames = (
            _decode_content_length(raw_out)
            if framing == "content_length"
            else _decode_ndjson(raw_out)
        )
        # Expect: start(tok-abc), end(tok-abc), resp(1), start(42), end(42), resp(2), 3, 4
        assert len(frames) == 8
        assert frames[0]["method"] == "notifications/progress"
        assert frames[0]["params"]["progressToken"] == "tok-abc"
        assert frames[0]["params"]["progress"] == 0
        assert frames[0]["params"]["total"] == 1
        assert frames[1]["method"] == "notifications/progress"
        assert frames[1]["params"]["progressToken"] == "tok-abc"
        assert frames[1]["params"]["progress"] == 1
        assert frames[2]["id"] == 1

        assert frames[3]["method"] == "notifications/progress"
        assert frames[3]["params"]["progressToken"] == 42
        assert frames[3]["params"]["progress"] == 0
        assert frames[4]["method"] == "notifications/progress"
        assert frames[4]["params"]["progressToken"] == 42
        assert frames[4]["params"]["progress"] == 1
        assert frames[5]["id"] == 2

        # Empty string and boolean tokens emit NO progress notifications
        assert frames[6]["id"] == 3
        assert frames[7]["id"] == 4
