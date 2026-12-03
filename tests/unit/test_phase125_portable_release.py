"""Unit tests for Phase 12.5 Track B (portable Windows PyInstaller bundle & release workflow)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"
STUDIO_ENTRY_PATH = REPO_ROOT / "packaging" / "studio_entry.py"
STUDIO_SPEC_PATH = REPO_ROOT / "packaging" / "video_scribe_studio.spec"


def _load_release_workflow() -> dict[str, Any]:
    assert RELEASE_WORKFLOW_PATH.is_file()
    data = yaml.safe_load(RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _extract_spec_call(tree: ast.Module, func_name: str) -> ast.Call:
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == func_name
        ):
            return node.value
    raise AssertionError(f"Missing {func_name}(...) call in {STUDIO_SPEC_PATH}")


def _keyword_literal(call: ast.Call, arg_name: str) -> Any:
    for kw in call.keywords:
        if kw.arg == arg_name:
            return ast.literal_eval(kw.value)
    raise AssertionError(f"Missing keyword argument {arg_name!r} in {call.func}")


# ----------------------------------------------------------- release.yml


def test_release_workflow_jobs_needs_and_permissions() -> None:
    data = _load_release_workflow()
    assert data["permissions"] == {"contents": "read"}

    jobs = data["jobs"]
    assert set(jobs.keys()) == {
        "build",
        "publish-pypi",
        "build-portable-windows",
        "github-release",
    }

    assert jobs["build"]["runs-on"] == "ubuntu-latest"
    assert "needs" not in jobs["build"]

    assert jobs["publish-pypi"]["needs"] == "build"
    assert jobs["publish-pypi"]["if"] == "github.ref_type == 'tag'"
    assert jobs["publish-pypi"]["permissions"] == {"id-token": "write"}

    win_job = jobs["build-portable-windows"]
    assert win_job["needs"] == "build"
    assert win_job["if"] == "github.ref_type == 'tag'"
    assert win_job["runs-on"] == "windows-latest"
    assert "permissions" not in win_job

    gh_job = jobs["github-release"]
    assert gh_job["needs"] == ["build", "publish-pypi", "build-portable-windows"]
    assert gh_job["if"] == "github.ref_type == 'tag'"
    assert gh_job["runs-on"] == "ubuntu-latest"
    assert gh_job["permissions"] == {"contents": "write"}


def test_release_workflow_preserves_node24_pinned_tags() -> None:
    data = _load_release_workflow()
    uses_list: list[str] = []
    for job in data["jobs"].values():
        for step in job["steps"]:
            uses = step.get("uses")
            if isinstance(uses, str):
                uses_list.append(uses)

    assert uses_list.count("actions/checkout@v7.0.1") == 3
    assert uses_list.count("astral-sh/setup-uv@v10.4.0") == 2
    assert uses_list.count("actions/upload-artifact@v7.0.2") == 2
    assert uses_list.count("actions/download-artifact@v8.0.2") == 3
    assert "pypa/gh-action-pypi-publish@release/v1" in uses_list


def test_release_workflow_build_portable_windows_steps() -> None:
    data = _load_release_workflow()
    win_job = data["jobs"]["build-portable-windows"]
    steps = win_job["steps"]

    run_scripts = "\n".join(step.get("run", "") for step in steps)
    assert "choco install" in run_scripts
    assert "GITHUB_PATH" in run_scripts
    assert "uv sync --frozen --extra heic" in run_scripts
    assert (
        "uv run --extra heic --with pyinstaller pyinstaller --noconfirm "
        "packaging/video_scribe_studio.spec"
    ) in run_scripts
    assert "ffmpeg.exe" in run_scripts
    assert "ffprobe.exe" in run_scripts
    assert "pandoc.exe" in run_scripts
    assert "Video-Scribe-Studio.exe --help" in run_scripts
    assert "Video-Scribe-Studio.exe --version" in run_scripts
    assert "Compress-Archive" in run_scripts
    assert "Video-Scribe-Studio-win64.zip" in run_scripts
    assert "scripts/launch-studio.bat" in run_scripts
    assert "scripts/launch-studio.command" in run_scripts

    upload_steps = [
        step for step in steps if step.get("uses") == "actions/upload-artifact@v7.0.2"
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0]["with"] == {
        "name": "release-portable-windows",
        "path": "dist-portable/*",
    }


def test_release_workflow_github_release_downloads_both_artifacts() -> None:
    data = _load_release_workflow()
    gh_steps = data["jobs"]["github-release"]["steps"]
    downloads = [
        step["with"]
        for step in gh_steps
        if step.get("uses") == "actions/download-artifact@v8.0.2"
    ]
    assert {"name": "release-dists", "path": "dist/"} in downloads
    assert {"name": "release-portable-windows", "path": "dist/"} in downloads


# ----------------------------------------------------------- PyInstaller spec


def test_video_scribe_studio_spec_ast_and_bundled_assets() -> None:
    assert STUDIO_SPEC_PATH.is_file()
    source = STUDIO_SPEC_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(STUDIO_SPEC_PATH))

    analysis_call = _extract_spec_call(tree, "Analysis")
    assert ast.literal_eval(analysis_call.args[0]) == ["studio_entry.py"]

    datas = _keyword_literal(analysis_call, "datas")
    expected_datas = {
        ("../src/video_scribe/web/templates/studio.html", "video_scribe/web/templates"),
        (
            "../src/video_scribe/export/templates/inspection_report.html",
            "video_scribe/export/templates",
        ),
        (
            "../src/video_scribe/export/templates/vendor/mermaid.min.js",
            "video_scribe/export/templates/vendor",
        ),
        (
            "../src/video_scribe/export/templates/vendor/LICENSE-mermaid.txt",
            "video_scribe/export/templates/vendor",
        ),
        ("../LICENSE", "."),
        ("../config/default.yaml", "config"),
        ("../config/privacy_default.yaml", "config"),
        ("../config/local_ollama.yaml", "config"),
        ("../config/local_sidecar.yaml", "config"),
    }
    assert set(map(tuple, datas)) == expected_datas

    spec_dir = STUDIO_SPEC_PATH.parent
    for src_rel, _dest in expected_datas:
        resolved = (spec_dir / src_rel).resolve()
        assert resolved.is_file(), f"Missing bundled asset referenced in spec: {resolved}"

    hiddenimports = set(_keyword_literal(analysis_call, "hiddenimports"))
    assert {
        "pillow_heif",
        "lxml.html",
        "lxml.etree",
        "docx",
        "video_scribe.web.server",
        "video_scribe.web.launcher",
        "video_scribe.recognition.sidecar",
        "video_scribe.mcp.server",
    }.issubset(hiddenimports)

    excludes = set(_keyword_literal(analysis_call, "excludes"))
    assert {"pytest", "ruff"}.issubset(excludes)

    exe_call = _extract_spec_call(tree, "EXE")
    assert _keyword_literal(exe_call, "exclude_binaries") is True
    assert _keyword_literal(exe_call, "console") is True
    assert _keyword_literal(exe_call, "name") == "Video-Scribe-Studio"

    coll_call = _extract_spec_call(tree, "COLLECT")
    assert _keyword_literal(coll_call, "name") == "Video-Scribe-Studio"


# ----------------------------------------------------------- studio_entry.py


def test_studio_entry_ast_and_launcher_invocation() -> None:
    assert STUDIO_ENTRY_PATH.is_file()
    source = STUDIO_ENTRY_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(STUDIO_ENTRY_PATH))

    imported_from_launcher = [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "video_scribe.web.launcher"
        for alias in node.names
    ]
    assert "launch_studio_gui" in imported_from_launcher

    calls_freeze_support = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "multiprocessing"
        and node.func.attr == "freeze_support"
        for node in ast.walk(tree)
    )
    assert calls_freeze_support

    raises_system_exit_with_launcher = any(
        isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == "SystemExit"
        and len(node.exc.args) == 1
        and isinstance(node.exc.args[0], ast.Call)
        and isinstance(node.exc.args[0].func, ast.Name)
        and node.exc.args[0].func.id == "launch_studio_gui"
        for node in ast.walk(tree)
    )
    assert raises_system_exit_with_launcher
