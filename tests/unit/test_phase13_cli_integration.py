"""CLI and launcher integration tests for Phase 13 (MCP install, --data-root, formats)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from video_scribe.cli import app
from video_scribe.web.launcher import launch_studio_gui

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def test_cli_mcp_subcommands_help_and_clients() -> None:
    runner = CliRunner()

    res_mcp = runner.invoke(app, ["mcp", "--help"])
    assert res_mcp.exit_code == 0, res_mcp.output
    out_mcp = _plain(res_mcp.output)
    assert "install" in out_mcp
    assert "clients" in out_mcp
    assert "--allowed-root" in out_mcp

    res_clients = runner.invoke(app, ["mcp", "clients", "--json"])
    assert res_clients.exit_code == 0, res_clients.output
    clients = json.loads(res_clients.output)
    ids = {item["id"] for item in clients}
    assert {"claude_desktop", "cursor", "windsurf", "opencode"}.issubset(ids)


def test_cli_mcp_install_dry_run_with_custom_data_root(tmp_path: Path) -> None:
    runner = CliRunner()
    custom_data = (tmp_path / "CustomDriveData").resolve()
    res = runner.invoke(
        app,
        [
            "mcp",
            "install",
            "--client",
            "cursor",
            "--data-root",
            str(custom_data),
            "--dry-run",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["client_id"] == "cursor"
    snippet_obj = json.loads(payload["snippet"])
    args = snippet_obj["mcpServers"]["video-scribe"]["args"]
    assert str(custom_data / "work") in args
    assert str(custom_data / "output") in args
    assert "API_KEY" not in payload["snippet"]


def test_cli_ui_and_shortcut_advertise_data_root_and_formats(tmp_path: Path) -> None:
    runner = CliRunner()

    res_ui = runner.invoke(app, ["ui", "--help"])
    assert res_ui.exit_code == 0
    assert "--data-root" in _plain(res_ui.output)

    res_extract = runner.invoke(app, ["extract", "--help"])
    assert res_extract.exit_code == 0
    extract_help = _plain(res_extract.output)
    for fmt in ("pdf", "obsidian", "notion"):
        assert fmt in extract_help

    shortcut_dir = tmp_path / "shortcut_out"
    data_dir = (tmp_path / "NonCData").resolve()
    res_install = runner.invoke(
        app,
        [
            "install-shortcut",
            "--target-dir",
            str(shortcut_dir),
            "--data-root",
            str(data_dir),
            "--lang",
            "en",
        ],
    )
    assert res_install.exit_code == 0, res_install.output
    created = list(shortcut_dir.iterdir())
    assert len(created) == 1

    res_rm = runner.invoke(
        app,
        ["install-shortcut", "--target-dir", str(shortcut_dir), "--remove"],
    )
    assert res_rm.exit_code == 0, res_rm.output
    assert list(shortcut_dir.iterdir()) == []


def test_launcher_data_root_flag_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_server = MagicMock()
    fake_server.url = "http://127.0.0.1:45678/"
    fake_server.work_root = tmp_path / "d1" / "work"
    fake_server.output_root = tmp_path / "d1" / "output"
    fake_server.serve_forever.side_effect = None
    captured: list[dict[str, object]] = []

    def fake_ctor(**kwargs: object) -> MagicMock:
        captured.append(kwargs)
        return fake_server

    monkeypatch.setattr("video_scribe.web.server.WebStudioServer", fake_ctor)

    rc = launch_studio_gui(["--data-root", str(tmp_path / "d1"), "--no-open"])
    assert rc == 0
    assert captured[-1]["work_root"] == (tmp_path / "d1" / "work").resolve()
    assert captured[-1]["output_root"] == (tmp_path / "d1" / "output").resolve()

    monkeypatch.setenv("VIDEO_SCRIBE_DATA_ROOT", str(tmp_path / "env_data"))
    rc2 = launch_studio_gui(["--no-open"])
    assert rc2 == 0
    assert captured[-1]["work_root"] == (tmp_path / "env_data" / "work").resolve()
    assert captured[-1]["output_root"] == (tmp_path / "env_data" / "output").resolve()
