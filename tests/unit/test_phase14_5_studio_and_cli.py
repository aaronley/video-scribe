"""Phase 14.5 Track 3: Studio capability flags, template lanes, and CLI helper split."""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import typer

from video_scribe import cli, cli_helpers
from video_scribe.cancellation import JobCancelledError
from video_scribe.pipeline import PipelineError
from video_scribe.web import STUDIO_TEMPLATE_PATH, routes_config
from video_scribe.web.routes_config import can_open_local_folder
from video_scribe.web.server import WebStudioServer

_I18N_BLOCK_RE = re.compile(r"var\s+I18N\s*=\s*(\{.*?\n  \});", re.DOTALL)


def _i18n(html_text: str) -> dict[str, dict[str, str]]:
    match = _I18N_BLOCK_RE.search(html_text)
    assert match is not None, "Could not locate var I18N = {...}; in studio.html"
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def _config(server: WebStudioServer) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{server.url}api/config", headers={"X-VS-Token": server.token}
    )
    with urllib.request.urlopen(request, timeout=10.0) as response:
        assert response.status == 200
        return json.loads(response.read())


@pytest.fixture()
def desktop_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIDEO_SCRIBE_CONTAINER", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(routes_config.sys, "platform", "win32")
    monkeypatch.setattr(routes_config, "Path", lambda value: _FakePath(False))


class _FakePath:
    def __init__(self, exists: bool) -> None:
        self._exists = exists

    def exists(self) -> bool:
        return self._exists


def test_can_open_local_folder_classification(
    monkeypatch: pytest.MonkeyPatch, desktop_env: None
) -> None:
    assert can_open_local_folder() is True
    assert can_open_local_folder(has_custom_opener=True) is True

    monkeypatch.setenv("VIDEO_SCRIBE_CONTAINER", " YES ")
    assert can_open_local_folder() is False
    assert can_open_local_folder(has_custom_opener=True) is True
    monkeypatch.delenv("VIDEO_SCRIBE_CONTAINER")

    monkeypatch.setattr(routes_config, "Path", lambda value: _FakePath(True))
    assert can_open_local_folder() is False

    monkeypatch.setattr(routes_config, "Path", lambda value: _FakePath(False))
    monkeypatch.setattr(routes_config.sys, "platform", "linux")
    assert can_open_local_folder() is False
    monkeypatch.setenv("DISPLAY", ":0")
    assert can_open_local_folder() is True
    monkeypatch.delenv("DISPLAY")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert can_open_local_folder() is True
    monkeypatch.delenv("WAYLAND_DISPLAY")

    monkeypatch.setattr(routes_config.sys, "platform", "darwin")
    assert can_open_local_folder() is True


def test_config_payload_capabilities(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_CONTAINER", "1")
    work_root = tmp_path / "work"
    output_root = tmp_path / "output"

    with WebStudioServer(work_root=work_root, output_root=output_root) as server:
        caps = _config(server)["capabilities"]
        assert caps["can_open_folder"] is False
        assert caps["dual_lane_queue"] is True
        assert caps["cooperative_cancel"] is True
        assert "formats" in caps

    opened: list[Path] = []

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        storage_opener=opened.append,
    ) as server:
        caps = _config(server)["capabilities"]
        assert caps["can_open_folder"] is True
        assert caps["dual_lane_queue"] is True
        assert caps["cooperative_cancel"] is True


def test_studio_template_container_lane_and_cancel_feedback() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    lowered = html.lower()
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "innerhtml" not in lowered
    assert "outerhtml" not in lowered
    assert "eval(" not in html

    i18n = _i18n(html)
    assert set(i18n.keys()) == {"zh", "en"}
    assert set(i18n["zh"].keys()) == set(i18n["en"].keys())
    assert i18n["zh"]["lane.light"].strip()
    assert i18n["zh"]["lane.heavy"].strip()
    assert i18n["en"]["lane.light"].strip()
    assert i18n["en"]["lane.heavy"].strip()
    assert "正在安全保存进度" in i18n["zh"]["act.cancel.pending"]
    assert "Saving checkpoint" in i18n["en"]["act.cancel.pending"]

    assert 'data-can-open-folder="false"' in html
    assert '[data-action="open-folder"]' in html
    assert 'data-action="open-folder"' in html
    assert "can_open_folder === false" in html
    assert 'setAttribute("data-can-open-folder", "false")' in html

    assert "function laneOf(" in html
    assert 't("lane." + lane)' in html
    assert "job.lane" in html

    assert "function setCancelPending(" in html
    assert 'class="cancel-pending-hint"' in html
    assert 'data-i18n="act.cancel.pending"' in html
    assert 'data-action="pause"], [data-action="cancel-scan"]' in html


def test_cli_reexports_and_typer_surface() -> None:
    helper_names = (
        "_accepts_keyword",
        "_artifact_table",
        "_parse_dewarp",
        "_parse_enhance",
        "_parse_provider",
        "_parse_sort_mode",
        "_print_batch_result",
        "_print_benchmarks",
        "_print_inspect",
        "_print_result",
        "_print_scan",
        "_recognition_overrides",
        "_scan_payload",
        "console",
        "stderr_console",
    )
    for name in helper_names:
        assert getattr(cli, name) is getattr(cli_helpers, name), name

    assert cli.VideoScribePipeline is not None
    assert callable(cli.load_config)
    assert callable(cli._load_config)
    assert callable(cli._pipeline)

    explicit = {command.name for command in cli.app.registered_commands}
    assert {"ui", "extract-images", "scan-images", "batch-extract"} <= explicit
    for func_name in (
        "inspect",
        "extract",
        "scan",
        "resume",
        "export_command",
        "report_command",
        "revise_command",
        "benchmark",
        "ui_command",
        "version",
        "main",
    ):
        assert callable(getattr(cli, func_name)), func_name


def test_cli_parse_helpers_behaviour() -> None:
    assert cli._parse_provider(None) is None
    assert cli._parse_provider("openai") == "openai"
    with pytest.raises(typer.Exit) as provider_exit:
        cli._parse_provider("definitely-not-a-provider")
    assert provider_exit.value.exit_code == 2

    assert cli._parse_sort_mode("NATURAL") == "natural"
    with pytest.raises(typer.Exit) as sort_exit:
        cli._parse_sort_mode("sideways")
    assert sort_exit.value.exit_code == 2

    assert cli._parse_enhance("Off") == "off"
    assert cli._parse_enhance(None) is None
    with pytest.raises(typer.Exit) as enhance_exit:
        cli._parse_enhance("maybe")
    assert enhance_exit.value.exit_code == 2

    assert cli._parse_dewarp(None) is None
    assert cli._parse_dewarp("AUTO") == "auto"

    def accepts(**kwargs: object) -> None:
        del kwargs

    def positional(value: object) -> None:
        del value

    assert cli._accepts_keyword(accepts, "anything") is True
    assert cli._accepts_keyword(positional, "anything") is False
    assert cli._accepts_keyword(positional, "value") is True


def test_cli_fail_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeConsole:
        def __init__(self) -> None:
            self.messages: list[str] = []

        def print(self, message: object, **kwargs: object) -> None:
            del kwargs
            self.messages.append(str(message))

    fake = FakeConsole()
    monkeypatch.setattr(cli, "stderr_console", fake)

    with pytest.raises(typer.Exit) as cancelled:
        cli._fail(JobCancelledError("user cancelled"))
    assert cancelled.value.exit_code == 1
    assert "Cancelled" in fake.messages[-1]

    with pytest.raises(typer.Exit) as pipeline:
        cli._fail(PipelineError("boom"))
    assert pipeline.value.exit_code == 1
    assert "Error" in fake.messages[-1]
