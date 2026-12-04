"""Unit tests for Phase 12.2 (Docker + Chromium sandbox) and Phase 12.4 (CI Node 24 tags)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from video_scribe.export import mermaid_render
from video_scribe.export.mermaid_render import (
    MermaidRenderItem,
    _should_disable_browser_sandbox,
    render_mermaid_batch,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------ Chromium sandbox


@pytest.mark.parametrize("value", ["1", "true", "yes", "TRUE", " Yes "])
def test_should_disable_browser_sandbox_explicit_true(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", value)
    monkeypatch.setattr(mermaid_render.sys, "platform", "win32")
    monkeypatch.delenv("container", raising=False)
    assert _should_disable_browser_sandbox() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "FALSE", " No "])
def test_should_disable_browser_sandbox_explicit_false(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", value)
    monkeypatch.setattr(mermaid_render.sys, "platform", "linux")
    monkeypatch.setenv("container", "podman")
    monkeypatch.setattr(
        mermaid_render.Path,
        "exists",
        lambda self: str(self) == "/.dockerenv",
    )
    assert _should_disable_browser_sandbox() is False


def test_should_disable_browser_sandbox_linux_dockerenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", raising=False)
    monkeypatch.delenv("container", raising=False)
    monkeypatch.setattr(mermaid_render.sys, "platform", "linux")
    monkeypatch.setattr(
        mermaid_render.Path,
        "exists",
        lambda self: self.as_posix() == "/.dockerenv",
    )
    assert _should_disable_browser_sandbox() is True


def test_should_disable_browser_sandbox_linux_container_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", raising=False)
    monkeypatch.setenv("container", "podman")
    monkeypatch.setattr(mermaid_render.sys, "platform", "linux")
    monkeypatch.setattr(mermaid_render.Path, "exists", lambda _self: False)
    assert _should_disable_browser_sandbox() is True


@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_should_disable_browser_sandbox_desktop_defaults_false(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", raising=False)
    monkeypatch.delenv("container", raising=False)
    monkeypatch.setattr(mermaid_render.sys, "platform", platform)
    monkeypatch.setattr(mermaid_render.Path, "exists", lambda _self: False)
    assert _should_disable_browser_sandbox() is False


def test_should_disable_browser_sandbox_non_linux_ignores_container_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", raising=False)
    monkeypatch.setenv("container", "docker")
    monkeypatch.setattr(mermaid_render.sys, "platform", "win32")
    monkeypatch.setattr(mermaid_render.Path, "exists", lambda _self: True)
    assert _should_disable_browser_sandbox() is False


@pytest.mark.parametrize("sandbox_disabled", [True, False])
def test_render_mermaid_batch_sandbox_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox_disabled: bool,
) -> None:
    fake_browser = tmp_path / "chromium"
    fake_browser.write_text("#!/bin/sh\n", encoding="utf-8")

    captured_commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured_commands.append(list(command))
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout='<pre id="vs-mmd-result">{}</pre>',
            stderr="",
        )

    monkeypatch.setenv("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", "1" if sandbox_disabled else "0")
    monkeypatch.setattr(mermaid_render.subprocess, "run", fake_run)

    items = [
        MermaidRenderItem(
            block_index=0,
            block_id="b1",
            code="flowchart TD\nA-->B",
            filename_stem="fig_001",
        )
    ]
    results = render_mermaid_batch(items, browser_path=fake_browser)

    assert len(captured_commands) == 1
    cmd = captured_commands[0]
    assert ("--no-sandbox" in cmd) is sandbox_disabled
    assert ("--disable-dev-shm-usage" in cmd) is sandbox_disabled
    if sandbox_disabled:
        assert cmd.index("--no-sandbox") < len(cmd) - 1
        assert cmd.index("--disable-dev-shm-usage") < len(cmd) - 1
    assert cmd[-1].startswith("file://")
    assert results[0].ok is False


# ------------------------------------------------------------ Docker packaging


def test_docker_compose_loopback_and_volumes() -> None:
    compose_path = REPO_ROOT / "docker-compose.yml"
    assert compose_path.is_file()
    raw = compose_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)

    assert isinstance(data, dict)
    services = data["services"]
    svc = services["video-scribe"]
    assert svc["build"] == "."
    assert svc["ports"] == ["127.0.0.1:8765:8765"]
    assert "./data/input:/data/input:ro" in svc["volumes"]
    assert "./data/work:/data/work" in svc["volumes"]
    assert "./data/output:/data/output" in svc["volumes"]
    assert {"path": ".env", "required": False} in svc["env_file"]
    assert "host.docker.internal:host-gateway" in svc["extra_hosts"]
    assert "10001" in raw


def test_dockerfile_non_root_and_env() -> None:
    dockerfile_path = REPO_ROOT / "Dockerfile"
    assert dockerfile_path.is_file()
    text = dockerfile_path.read_text(encoding="utf-8")

    assert "FROM python:3.12-slim-bookworm" in text
    for pkg in ("ffmpeg", "pandoc", "chromium", "fonts-noto-cjk", "ca-certificates"):
        assert pkg in text
    assert "rm -rf /var/lib/apt/lists/*" in text
    assert "useradd -m -u 10001 -s /bin/bash scribe" in text
    assert "chown -R scribe:scribe /data" in text
    assert "HOME=/home/scribe" in text
    assert "PYTHONIOENCODING=utf-8" in text
    assert "VIDEO_SCRIBE_BROWSER=/usr/bin/chromium" in text
    assert "VIDEO_SCRIBE_BROWSER_NO_SANDBOX=1" in text
    assert 'pip install --no-cache-dir ".[heic,privacy,docs]"' in text
    assert "\nUSER scribe\n" in text
    assert "\nWORKDIR /data\n" in text
    assert "\nEXPOSE 8765\n" in text
    assert (
        'CMD ["video-scribe", "ui", "--host", "0.0.0.0", "--port", "8765", '
        '"--no-open", "--work-root", "/data/work", "--output-root", "/data/output"]'
    ) in text


def test_dockerignore_excludes_sensitive_and_runtime_paths() -> None:
    ignore_path = REPO_ROOT / ".dockerignore"
    assert ignore_path.is_file()
    entries = {
        line.strip()
        for line in ignore_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required = {
        ".git",
        ".venv",
        "__pycache__",
        "*.pyc",
        ".pytest_cache",
        ".ruff_cache",
        "dist/",
        "build/",
        "work/",
        "output/",
        "runs/",
        "tests/",
        ".env",
        ".env.local",
        "docs/assets/*.gif",
        "*.mp4",
        "*.mkv",
        "*.mov",
        "*.webm",
    }
    assert required.issubset(entries)


# ------------------------------------------------------- GitHub Actions Node 24


def _collect_workflow_uses(workflow_path: Path) -> list[str]:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    uses_list: list[str] = []
    for job in data.get("jobs", {}).values():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if isinstance(uses, str):
                uses_list.append(uses)
    return uses_list


def test_github_workflows_use_pinned_node24_tags() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    release_path = REPO_ROOT / ".github" / "workflows" / "release.yml"

    ci_uses = _collect_workflow_uses(ci_path)
    release_uses = _collect_workflow_uses(release_path)

    assert "actions/checkout@v7.0.1" in ci_uses
    assert "astral-sh/setup-uv@v10.4.0" in ci_uses

    assert "actions/checkout@v7.0.1" in release_uses
    assert "astral-sh/setup-uv@v10.4.0" in release_uses
    assert "actions/upload-artifact@v7.0.2" in release_uses
    assert "actions/download-artifact@v8.0.2" in release_uses

    for path, uses_list in ((ci_path, ci_uses), (release_path, release_uses)):
        raw = path.read_text(encoding="utf-8")
        assert "@v4" not in raw
        assert "@v5" not in raw
        assert "setup-uv@v10\n" not in raw
        for ref in uses_list:
            assert not ref.endswith(("@v4", "@v5", "@v10")), ref
