"""Unit tests for Phase 12.5 Track A: Web Studio Launcher & Desktop Shortcuts."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from video_scribe import __version__
from video_scribe.web.launcher import (
    SHORTCUT_DISPLAY_NAME,
    ShortcutResult,
    install_desktop_shortcut,
    launch_studio_gui,
    prepend_bundled_bin_to_path,
    remove_desktop_shortcut,
    resolve_portable_roots,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BAT_PATH = REPO_ROOT / "scripts" / "launch-studio.bat"
COMMAND_PATH = REPO_ROOT / "scripts" / "launch-studio.command"


def _read_win_shortcut(lnk_path: Path) -> dict[str, str]:
    """Read back a real Windows .lnk shortcut using pure-Unicode IShellLinkW."""
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$cs = @'\n"
        "using System;\n"
        "using System.Runtime.InteropServices;\n"
        "using System.Runtime.InteropServices.ComTypes;\n"
        "using System.Text;\n"
        '[ComImport, Guid("00021401-0000-0000-C000-000000000046")]\n'
        "public class VsShellLinkTest {}\n"
        "[ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), "
        'Guid("000214F9-0000-0000-C000-000000000046")]\n'
        "public interface IVsShellLinkWTest {\n"
        "    void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, "
        "int cchMaxPath, IntPtr pfd, int fFlags);\n"
        "    void GetIDList(out IntPtr ppidl);\n"
        "    void SetIDList(IntPtr pidl);\n"
        "    void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, "
        "int cchMaxName);\n"
        "    void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);\n"
        "    void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, "
        "int cchMaxPath);\n"
        "    void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);\n"
        "    void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, "
        "int cchMaxPath);\n"
        "    void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);\n"
        "    void GetHotkey(out short pwHotkey);\n"
        "    void SetHotkey(short wHotkey);\n"
        "    void GetShowCmd(out int piShowCmd);\n"
        "    void SetShowCmd(int iShowCmd);\n"
        "    void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder p, "
        "int cch, out int piIcon);\n"
        "    void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string p, int iIcon);\n"
        "    void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, "
        "int dwReserved);\n"
        "    void Resolve(IntPtr hwnd, int fFlags);\n"
        "    void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);\n"
        "}\n"
        "public static class VsLnkReader {\n"
        "    public static string[] Read(string lnkPath) {\n"
        "        var link = (IVsShellLinkWTest)new VsShellLinkTest();\n"
        "        ((IPersistFile)link).Load(lnkPath, 0);\n"
        "        var target = new StringBuilder(1024);\n"
        "        var args = new StringBuilder(4096);\n"
        "        var workdir = new StringBuilder(1024);\n"
        "        var desc = new StringBuilder(1024);\n"
        "        link.GetPath(target, target.Capacity, IntPtr.Zero, 0);\n"
        "        link.GetArguments(args, args.Capacity);\n"
        "        link.GetWorkingDirectory(workdir, workdir.Capacity);\n"
        "        link.GetDescription(desc, desc.Capacity);\n"
        "        return new string[] {\n"
        "            target.ToString(), args.ToString(), workdir.ToString(), desc.ToString()\n"
        "        };\n"
        "    }\n"
        "}\n"
        "'@\n"
        "Add-Type -TypeDefinition $cs; "
        "$vals = [VsLnkReader]::Read($env:VS_LNK_PATH); "
        "Write-Output ('TARGET=' + $vals[0]); "
        "Write-Output ('ARGS=' + $vals[1]); "
        "Write-Output ('WORKDIR=' + $vals[2]); "
        "Write-Output ('DESC=' + $vals[3])"
    )
    env = os.environ.copy()
    env["VS_LNK_PATH"] = str(lnk_path)
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            ps_script,
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    result: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            result[key.strip()] = val.strip()
    return result


def test_prepend_bundled_bin_to_path_idempotent_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    initial_path = os.pathsep.join([str(tmp_path / "sysA"), str(tmp_path / "sysB")])
    monkeypatch.setenv("PATH", initial_path)

    # Non-frozen without base_dir -> no-op
    assert prepend_bundled_bin_to_path() is None
    assert os.environ["PATH"] == initial_path

    # Missing <base_dir>/bin -> no-op
    assert prepend_bundled_bin_to_path(tmp_path) is None
    assert os.environ["PATH"] == initial_path

    # Existing <base_dir>/bin -> prepended once, idempotent across repeated calls
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    first = prepend_bundled_bin_to_path(tmp_path)
    assert first == bin_dir.resolve()
    entries_after_first = os.environ["PATH"].split(os.pathsep)
    assert entries_after_first[0] == str(bin_dir.resolve())
    assert len(entries_after_first) == 3

    second = prepend_bundled_bin_to_path(tmp_path)
    assert second == bin_dir.resolve()
    assert os.environ["PATH"].split(os.pathsep) == entries_after_first

    # Deduplicates if bin_dir was already later in PATH
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "sysA"), str(bin_dir)]))
    prepend_bundled_bin_to_path(tmp_path)
    deduped = os.environ["PATH"].split(os.pathsep)
    assert deduped == [str(bin_dir.resolve()), str(tmp_path / "sysA")]


def test_prepend_bundled_bin_to_path_frozen_autodiscovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "portable"
    bin_dir = app_dir / "bin"
    bin_dir.mkdir(parents=True)
    fake_exe = app_dir / "video-scribe-studio.exe"
    fake_exe.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setenv("PATH", str(tmp_path / "existing"))

    found = prepend_bundled_bin_to_path()
    assert found == bin_dir.resolve()
    assert os.environ["PATH"].split(os.pathsep)[0] == str(bin_dir.resolve())


def test_resolve_portable_roots_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Non-frozen default uses cwd
    monkeypatch.chdir(tmp_path)
    w_nonfrozen, o_nonfrozen = resolve_portable_roots(is_frozen=False)
    assert w_nonfrozen == tmp_path / "work"
    assert o_nonfrozen == tmp_path / "output"

    # Frozen writable directory keeps state next to executable
    portable_dir = tmp_path / "usb_drive"
    portable_dir.mkdir()
    w_frozen, o_frozen = resolve_portable_roots(base_dir=portable_dir, is_frozen=True)
    assert w_frozen == portable_dir.resolve() / "work"
    assert o_frozen == portable_dir.resolve() / "output"
    assert not any(p.name.startswith(".vs_write_probe_") for p in portable_dir.iterdir())

    # Frozen read-only directory falls back to ~/VideoScribe
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    def _deny_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        raise PermissionError("Read-only filesystem")

    monkeypatch.setattr(tempfile, "mkstemp", _deny_mkstemp)
    w_ro, o_ro = resolve_portable_roots(base_dir=portable_dir, is_frozen=True)
    assert w_ro == fake_home / "VideoScribe" / "work"
    assert o_ro == fake_home / "VideoScribe" / "output"

    # Explicit overrides always win
    custom_w = tmp_path / "custom_w"
    custom_o = tmp_path / "custom_o"
    w_exp, o_exp = resolve_portable_roots(
        work_root=custom_w,
        output_root=custom_o,
        base_dir=portable_dir,
        is_frozen=True,
    )
    assert w_exp == custom_w
    assert o_exp == custom_o


def test_launch_studio_gui_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    rc_help = launch_studio_gui(["--help"])
    assert rc_help == 0
    help_out = capsys.readouterr().out
    assert "--work-root" in help_out
    assert "--output-root" in help_out
    assert "--no-open" in help_out
    assert "--lang" in help_out
    assert "--version" in help_out

    rc_ver = launch_studio_gui(["--version"])
    assert rc_ver == 0
    ver_out = capsys.readouterr().out
    assert "video-scribe-studio" in ver_out
    assert __version__ in ver_out


def test_launch_studio_gui_validation_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert launch_studio_gui(["--port", "70000"]) == 2
    assert launch_studio_gui(["--lang", "fr"]) == 2

    fake_server = MagicMock()
    fake_server.url = "http://127.0.0.1:45678/"
    fake_server.work_root = tmp_path / "w"
    fake_server.output_root = tmp_path / "o"
    fake_server.serve_forever.side_effect = KeyboardInterrupt()

    server_ctor = MagicMock(return_value=fake_server)
    monkeypatch.setattr("video_scribe.web.server.WebStudioServer", server_ctor)
    opened_urls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url) or True)

    rc = launch_studio_gui(
        [
            "--work-root",
            str(tmp_path / "w"),
            "--output-root",
            str(tmp_path / "o"),
            "--lang",
            "en",
        ]
    )
    assert rc == 0
    assert opened_urls == ["http://127.0.0.1:45678/"]
    fake_server.serve_forever.assert_called_once()
    fake_server.stop.assert_called_once()

    # --no-open skips webbrowser.open
    opened_urls.clear()
    fake_server.reset_mock()
    fake_server.serve_forever.side_effect = None
    rc_no_open = launch_studio_gui(["--no-open"])
    assert rc_no_open == 0
    assert opened_urls == []
    fake_server.stop.assert_called_once()


def test_install_and_remove_desktop_shortcut_windows_real_lnk(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Real .lnk COM creation only runs on Windows")

    # Include spaces, single quote, $, CJK, Hangul, and accented Latin to verify
    # locale-independent Unicode safety across both CP936 and CP1252 Windows systems.
    special_dir = tmp_path / "桌面 测试's $Studio 한국어 café"
    work_dir = tmp_path / "工作 目录's $data 한국어" / "work"
    output_dir = tmp_path / "输出 目录 café" / "output"

    result = install_desktop_shortcut(
        target_dir=special_dir,
        work_root=work_dir,
        output_root=output_dir,
        lang="en",
        platform_name="win32",
    )
    assert isinstance(result, ShortcutResult)
    assert result.platform == "win32"
    lnk_path = special_dir / f"{SHORTCUT_DISPLAY_NAME}.lnk"
    assert result.created == (lnk_path,)
    assert lnk_path.is_file()
    assert lnk_path.stat().st_size > 0

    parsed = _read_win_shortcut(lnk_path)
    assert parsed["TARGET"] == result.target_executable
    assert "--work-root" in parsed["ARGS"]
    assert str(work_dir.resolve()) in parsed["ARGS"]
    assert "--lang en" in parsed["ARGS"]

    removed = remove_desktop_shortcut(target_dir=special_dir, platform_name="win32")
    assert removed == [lnk_path]
    assert not lnk_path.exists()
    assert remove_desktop_shortcut(target_dir=special_dir, platform_name="win32") == []


def test_install_and_remove_desktop_shortcut_darwin_and_linux(tmp_path: Path) -> None:
    work_dir = tmp_path / "My Work" / "work"
    output_dir = tmp_path / "My Output" / "output"

    # macOS .command
    mac_dir = tmp_path / "mac desktop"
    mac_res = install_desktop_shortcut(
        target_dir=mac_dir,
        work_root=work_dir,
        output_root=output_dir,
        lang="zh",
        platform_name="darwin",
    )
    cmd_path = mac_dir / f"{SHORTCUT_DISPLAY_NAME}.command"
    assert mac_res.created == (cmd_path,)
    raw_mac = cmd_path.read_bytes()
    assert b"\r\n" not in raw_mac
    mac_text = raw_mac.decode("utf-8")
    assert mac_text.startswith("#!/bin/sh\n")
    assert "exec " in mac_text
    assert f"'{work_dir.resolve()}'" in mac_text or str(work_dir.resolve()) in mac_text
    assert remove_desktop_shortcut(target_dir=mac_dir, platform_name="darwin") == [cmd_path]
    assert not cmd_path.exists()

    # Linux .desktop
    linux_dir = tmp_path / "linux desktop"
    linux_res = install_desktop_shortcut(
        target_dir=linux_dir,
        work_root=work_dir,
        output_root=output_dir,
        lang="en",
        platform_name="linux",
    )
    desktop_path = linux_dir / "video-scribe-studio.desktop"
    assert linux_res.created == (desktop_path,)
    raw_linux = desktop_path.read_bytes()
    assert b"\r\n" not in raw_linux
    linux_text = raw_linux.decode("utf-8")
    assert "[Desktop Entry]" in linux_text
    assert "Type=Application" in linux_text
    assert "Terminal=true" in linux_text
    assert "Categories=Utility;Office;" in linux_text
    assert "Exec=" in linux_text
    expected_xdg_work = str(work_dir.resolve()).replace("\\", "\\\\")
    assert f'"{expected_xdg_work}"' in linux_text
    assert remove_desktop_shortcut(target_dir=linux_dir, platform_name="linux") == [desktop_path]
    assert not desktop_path.exists()


def test_launch_scripts_exist_and_have_expected_content(tmp_path: Path) -> None:
    assert BAT_PATH.is_file()
    bat_bytes = BAT_PATH.read_bytes()
    assert not bat_bytes.startswith(b"\xef\xbb\xbf"), "Windows .bat must not have UTF-8 BOM"
    assert b"\r\n" in bat_bytes, "Windows .bat must use CRLF line endings"
    assert b"\n" not in bat_bytes.replace(b"\r\n", b""), (
        "Windows .bat must not contain bare LF line endings"
    )
    bat_text = bat_bytes.decode("utf-8")
    assert "@echo off" in bat_text
    assert "chcp 65001" in bat_text
    assert "PYTHONIOENCODING=utf-8" in bat_text
    assert r"%~dp0data\work" in bat_text
    assert r"%~dp0data\output" in bat_text
    assert "video-scribe-studio" in bat_text
    assert "video-scribe ui" in bat_text
    assert "uvx video-scribe ui" in bat_text
    assert "irm https://astral.sh/uv/install.ps1 | iex" in bat_text
    assert "goto :install_uv" in bat_text

    if sys.platform == "win32":
        bat_copy_dir = tmp_path / "bat_test"
        bat_copy_dir.mkdir()
        bat_copy = bat_copy_dir / "launch-studio.bat"
        bat_copy.write_bytes(bat_bytes)
        bin_dir = bat_copy_dir / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "video-scribe-studio.cmd"
        stub.write_bytes(b"@echo off\r\necho STUB_ARGS=%*\r\nexit /b 0\r\n")
        proc = subprocess.run(
            ["cmd.exe", "/c", str(bat_copy), "--no-open"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "STUB_ARGS=" in proc.stdout
        assert "--no-open" in proc.stdout

    assert COMMAND_PATH.is_file()
    cmd_bytes = COMMAND_PATH.read_bytes()
    assert b"\r\n" not in cmd_bytes, "macOS .command script must use LF line endings"
    cmd_text = cmd_bytes.decode("utf-8")
    assert cmd_text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in cmd_text
    assert 'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"' in cmd_text
    assert "$SCRIPT_DIR/data/work" in cmd_text
    assert "$SCRIPT_DIR/data/output" in cmd_text
    assert "video-scribe-studio" in cmd_text
    assert "video-scribe ui" in cmd_text
    assert "uvx video-scribe ui" in cmd_text
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in cmd_text

    bash_exe = shutil.which("bash")
    if (
        bash_exe
        and "system32" not in bash_exe.lower()
        and "windowsapps" not in bash_exe.lower()
    ):
        proc = subprocess.run(
            [bash_exe, "-n", str(COMMAND_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_load_config_resolves_pyinstaller_meipass_default_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from video_scribe.config import load_config

    meipass_cfg = tmp_path / "_internal" / "config"
    meipass_cfg.mkdir(parents=True)
    (meipass_cfg / "default.yaml").write_text(
        "ingest:\n  scan_fps: 4.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cfg = load_config()
    assert cfg.ingest.scan_fps == 4.0
