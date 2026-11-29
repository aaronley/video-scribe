"""CLI and real stdio subprocess integration tests for Phase 12 (MCP & Web Studio --host)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from video_scribe.cli import app


def test_cli_ui_and_mcp_help() -> None:
    runner = CliRunner()

    res_ui = runner.invoke(app, ["ui", "--help"], env={"COLUMNS": "160", "NO_COLOR": "1"})
    assert res_ui.exit_code == 0
    plain_ui = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res_ui.output)
    assert "--host" in plain_ui
    assert "--port" in plain_ui

    res_mcp = runner.invoke(app, ["mcp", "--help"], env={"COLUMNS": "160", "NO_COLOR": "1"})
    assert res_mcp.exit_code == 0
    plain_mcp = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res_mcp.output)
    assert "--work-root" in plain_mcp
    assert "--output-root" in plain_mcp
    assert "--allowed-root" in plain_mcp

    res_sc = runner.invoke(
        app, ["install-shortcut", "--help"], env={"COLUMNS": "160", "NO_COLOR": "1"}
    )
    assert res_sc.exit_code == 0
    plain_sc = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res_sc.output)
    assert "--target-dir" in plain_sc
    assert "--start-menu" in plain_sc
    assert "--remove" in plain_sc


def test_cli_install_and_remove_shortcut_roundtrip(tmp_path: Path) -> None:
    runner = CliRunner()
    res_add = runner.invoke(
        app,
        ["install-shortcut", "--target-dir", str(tmp_path), "--lang", "en"],
        env={"COLUMNS": "160", "NO_COLOR": "1"},
    )
    assert res_add.exit_code == 0, res_add.output
    created = list(tmp_path.iterdir())
    assert len(created) == 1

    res_rm = runner.invoke(
        app,
        ["install-shortcut", "--target-dir", str(tmp_path), "--remove"],
        env={"COLUMNS": "160", "NO_COLOR": "1"},
    )
    assert res_rm.exit_code == 0, res_rm.output
    assert list(tmp_path.iterdir()) == []


def test_cli_mcp_real_stdio_roundtrip_zero_stdout_pollution(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    work_root.mkdir()
    output_root.mkdir()

    # Seed one read-only historical job manifest so list_jobs returns a real entry
    job_dir = work_root / "demo_hist"
    job_dir.mkdir()
    (job_dir / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "demo_hist",
                "source_video": "demo.mp4",
                "status": "completed",
                "current_stage": "done",
                "updated_at": "2026-11-29T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "video_scribe_list_jobs", "arguments": {}},
        },
    ]
    payload = ("\n".join(json.dumps(req) for req in requests) + "\n").encode("utf-8")

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "video_scribe",
            "mcp",
            "--work-root",
            str(work_root),
            "--output-root",
            str(output_root),
            "--allowed-root",
            str(tmp_path),
        ],
        input=payload,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    lines = [
        line.strip()
        for line in proc.stdout.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 3, lines  # initialize, tools/list, tools/call (notification silent)
    init_resp, list_resp, call_resp = [json.loads(line) for line in lines]

    assert init_resp["id"] == 1
    assert init_resp["result"]["protocolVersion"] == "2025-03-26"
    assert init_resp["result"]["serverInfo"]["name"] == "video-scribe"

    assert list_resp["id"] == 2
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert len(tool_names) == 8
    assert "video_scribe_extract" in tool_names
    assert "video_scribe_batch_extract" in tool_names
    assert "video_scribe_revise" in tool_names

    assert call_resp["id"] == 3
    assert call_resp["result"]["isError"] is False
    parsed_jobs = json.loads(call_resp["result"]["content"][0]["text"])
    assert any(item["job_id"] == "demo_hist" for item in parsed_jobs["jobs"])
    assert not (job_dir / "state.db").exists()  # strict read-only scan
