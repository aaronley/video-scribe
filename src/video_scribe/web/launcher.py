"""One-click Web Studio launcher, portable root resolver, and desktop shortcut installer."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from video_scribe import __version__
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES

SHORTCUT_DISPLAY_NAME = "Video-Scribe Studio"
_LINUX_DESKTOP_FILENAME = "video-scribe-studio.desktop"
_DARWIN_COMMAND_FILENAME = f"{SHORTCUT_DISPLAY_NAME}.command"
_WIN32_LNK_FILENAME = f"{SHORTCUT_DISPLAY_NAME}.lnk"

_POWERSHELL_CREATE_LNK = (
    "$ErrorActionPreference = 'Stop'; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$cs = @'\n"
    "using System;\n"
    "using System.Runtime.InteropServices;\n"
    "using System.Runtime.InteropServices.ComTypes;\n"
    "using System.Text;\n"
    '[ComImport, Guid("00021401-0000-0000-C000-000000000046")]\n'
    "public class VsShellLink {}\n"
    "[ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), "
    'Guid("000214F9-0000-0000-C000-000000000046")]\n'
    "public interface IVsShellLinkW {\n"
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
    "    void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, "
    "int cchIconPath, out int piIcon);\n"
    "    void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);\n"
    "    void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, "
    "int dwReserved);\n"
    "    void Resolve(IntPtr hwnd, int fFlags);\n"
    "    void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);\n"
    "}\n"
    "public static class VsLnkWriter {\n"
    "    public static void Save(string lnkPath, string target, string args, "
    "string workdir, string desc) {\n"
    "        var link = (IVsShellLinkW)new VsShellLink();\n"
    "        link.SetPath(target);\n"
    "        if (!string.IsNullOrEmpty(args)) link.SetArguments(args);\n"
    "        if (!string.IsNullOrEmpty(workdir)) link.SetWorkingDirectory(workdir);\n"
    "        if (!string.IsNullOrEmpty(desc)) link.SetDescription(desc);\n"
    "        ((IPersistFile)link).Save(lnkPath, false);\n"
    "    }\n"
    "}\n"
    "'@\n"
    "Add-Type -TypeDefinition $cs; "
    "[VsLnkWriter]::Save($env:VS_LNK_PATH, $env:VS_TARGET_EXE, "
    "$env:VS_ARGS, $env:VS_WORKDIR, $env:VS_DESC)"
)


@dataclass(frozen=True)
class ShortcutResult:
    """Metadata describing desktop or menu shortcuts created by the installer."""

    platform: str
    created: tuple[Path, ...]
    target_executable: str
    arguments: tuple[str, ...]
    working_directory: Path


def _is_frozen(is_frozen: bool | None = None) -> bool:
    return bool(getattr(sys, "frozen", False)) if is_frozen is None else bool(is_frozen)


def _normalize_path_entry(raw: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(raw)))


def _is_dir_writable(directory: Path) -> bool:
    """Probe directory writability via an actual temporary file create/unlink."""
    if not directory.is_dir():
        return False
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".vs_write_probe_", dir=str(directory))
    except OSError:
        return False
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass
    return True


def prepend_bundled_bin_to_path(base_dir: Path | None = None) -> Path | None:
    """Prepend ``<base_dir>/bin`` to ``PATH`` idempotently if that directory exists.

    When ``base_dir`` is omitted, only inspects the executable directory in frozen
    builds (``sys.frozen``). Returns the prepended ``bin`` directory, or ``None``
    when no bundled ``bin`` directory is applicable/found.
    """
    if base_dir is not None:
        resolved_base = Path(base_dir).expanduser().resolve()
    elif _is_frozen():
        resolved_base = Path(sys.executable).resolve().parent
    else:
        return None

    bin_dir = resolved_base / "bin"
    if not bin_dir.is_dir():
        return None

    bin_str = str(bin_dir)
    bin_norm = _normalize_path_entry(bin_str)
    existing_raw = os.environ.get("PATH", "")
    existing_entries = [entry for entry in existing_raw.split(os.pathsep) if entry]

    if existing_entries and _normalize_path_entry(existing_entries[0]) == bin_norm:
        deduped_tail = [
            entry for entry in existing_entries[1:] if _normalize_path_entry(entry) != bin_norm
        ]
        if len(deduped_tail) == len(existing_entries) - 1:
            return bin_dir
        os.environ["PATH"] = os.pathsep.join([existing_entries[0], *deduped_tail])
        return bin_dir

    filtered = [entry for entry in existing_entries if _normalize_path_entry(entry) != bin_norm]
    os.environ["PATH"] = os.pathsep.join([bin_str, *filtered]) if filtered else bin_str
    return bin_dir


def resolve_portable_roots(
    *,
    work_root: Path | None = None,
    output_root: Path | None = None,
    base_dir: Path | None = None,
    is_frozen: bool | None = None,
) -> tuple[Path, Path]:
    """Resolve ``(work_root, output_root)`` with portable frozen-build support.

    Explicit ``work_root`` / ``output_root`` overrides are always honored. In frozen
    builds, defaults next to the executable when writable so portable extractions
    keep all state self-contained, falling back to ``~/VideoScribe`` only when the
    executable directory is read-only. Non-frozen invocations default to ``cwd``.
    """
    frozen = _is_frozen(is_frozen)
    if frozen:
        exe_dir = (
            Path(base_dir).expanduser().resolve()
            if base_dir is not None
            else Path(sys.executable).resolve().parent
        )
        if _is_dir_writable(exe_dir):
            default_work = exe_dir / "work"
            default_output = exe_dir / "output"
        else:
            user_root = Path.home() / "VideoScribe"
            default_work = user_root / "work"
            default_output = user_root / "output"
    else:
        cwd = Path.cwd()
        default_work = cwd / "work"
        default_output = cwd / "output"

    resolved_work = Path(work_root).expanduser() if work_root is not None else default_work
    resolved_output = Path(output_root).expanduser() if output_root is not None else default_output
    return resolved_work, resolved_output


def _normalize_locale(lang: str) -> str:
    locale_norm = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if locale_norm not in SUPPORTED_REPORT_LOCALES:
        raise ValueError(
            f"Unsupported Web Studio language {lang!r}; "
            f"supported: {', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    return locale_norm


def _normalize_platform(platform_name: str | None) -> str:
    plat = (platform_name if platform_name is not None else sys.platform).strip().lower()
    if plat.startswith("win"):
        return "win32"
    if plat == "darwin":
        return "darwin"
    if plat.startswith("linux"):
        return "linux"
    raise ValueError(f"Unsupported platform {plat!r}; expected win32, darwin, or linux")


def _resolve_launcher_command(
    *,
    platform_name: str,
    work_root: Path | None,
    output_root: Path | None,
    lang: str,
) -> tuple[str, list[str], Path]:
    """Resolve executable path, CLI args, and working directory for shortcuts."""
    exe_path = Path(sys.executable).resolve()
    args: list[str] = []

    if _is_frozen():
        target_exe = str(exe_path)
        work_dir = exe_path.parent
    else:
        which_studio = shutil.which("video-scribe-studio")
        sibling_name = (
            "video-scribe-studio.exe" if platform_name == "win32" else "video-scribe-studio"
        )
        sibling_exe = exe_path.with_name(sibling_name)
        if which_studio:
            target_exe = str(Path(which_studio).resolve())
        elif sibling_exe.is_file():
            target_exe = str(sibling_exe.resolve())
        else:
            target_exe = str(exe_path)
            args.extend(["-m", "video_scribe.web.launcher"])
        work_dir = Path.cwd()

    if work_root is not None:
        args.extend(["--work-root", str(Path(work_root).expanduser().resolve())])
    if output_root is not None:
        args.extend(["--output-root", str(Path(output_root).expanduser().resolve())])
    args.extend(["--lang", lang])
    return target_exe, args, work_dir


def _shortcut_filename(platform_name: str) -> str:
    if platform_name == "win32":
        return _WIN32_LNK_FILENAME
    if platform_name == "darwin":
        return _DARWIN_COMMAND_FILENAME
    return _LINUX_DESKTOP_FILENAME


def _shortcut_directories(
    *,
    platform_name: str,
    target_dir: Path | None,
    start_menu: bool,
) -> list[Path]:
    dirs: list[Path] = []
    if target_dir is not None:
        dirs.append(Path(target_dir).expanduser())
    else:
        dirs.append(Path.home() / "Desktop")

    if start_menu:
        if platform_name == "win32":
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
            menu_dir = base / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        elif platform_name == "darwin":
            menu_dir = Path.home() / "Applications"
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME")
            base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
            menu_dir = base / "applications"
        if menu_dir not in dirs:
            dirs.append(menu_dir)
    return dirs


def _create_windows_lnk(
    *,
    lnk_path: Path,
    target_exe: str,
    args: Sequence[str],
    workdir: Path,
) -> None:
    powershell_exe = (
        shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    )
    env = os.environ.copy()
    env["VS_LNK_PATH"] = str(lnk_path)
    env["VS_TARGET_EXE"] = target_exe
    env["VS_ARGS"] = subprocess.list2cmdline(list(args)) if args else ""
    env["VS_WORKDIR"] = str(workdir)
    env["VS_DESC"] = "Launch Video-Scribe Web Studio"

    proc = subprocess.run(
        [
            powershell_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _POWERSHELL_CREATE_LNK,
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"Failed to create Windows shortcut {lnk_path} (exit {proc.returncode}): {detail}"
        )


def _format_xdg_exec_arg(arg: str) -> str:
    """Format a single argument according to the XDG Desktop Entry Exec spec."""
    escaped = arg.replace("%", "%%")
    needs_quoting = not escaped or any(ch in escaped for ch in ' \t\n"\'\\><~|&;$*?#()`')
    if not needs_quoting:
        return escaped
    escaped = (
        escaped.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _create_darwin_command(
    *,
    command_path: Path,
    target_exe: str,
    args: Sequence[str],
    workdir: Path,
) -> None:
    cmd_parts = [shlex.quote(target_exe), *(shlex.quote(arg) for arg in args)]
    lines = [
        "#!/bin/sh",
        f"cd {shlex.quote(str(workdir))} || exit 1",
        f"exec {' '.join(cmd_parts)}",
        "",
    ]
    command_path.write_bytes("\n".join(lines).encode("utf-8"))
    try:
        os.chmod(command_path, 0o755)
    except OSError:
        pass


def _create_linux_desktop(
    *,
    desktop_path: Path,
    target_exe: str,
    args: Sequence[str],
    workdir: Path,
) -> None:
    exec_line = " ".join(_format_xdg_exec_arg(part) for part in (target_exe, *args))
    lines = [
        "[Desktop Entry]",
        "Version=1.0",
        "Type=Application",
        f"Name={SHORTCUT_DISPLAY_NAME}",
        "Comment=Launch Video-Scribe Web Studio",
        f"Exec={exec_line}",
        f"Path={str(workdir).replace(chr(10), ' ')}",
        "Terminal=true",
        "Categories=Utility;Office;",
        "",
    ]
    desktop_path.write_bytes("\n".join(lines).encode("utf-8"))
    try:
        os.chmod(desktop_path, 0o755)
    except OSError:
        pass


def install_desktop_shortcut(
    *,
    target_dir: Path | None = None,
    start_menu: bool = False,
    work_root: Path | None = None,
    output_root: Path | None = None,
    lang: str = "zh",
    platform_name: str | None = None,
) -> ShortcutResult:
    """Install desktop (and optional application menu) shortcuts for Web Studio."""
    plat = _normalize_platform(platform_name)
    locale_norm = _normalize_locale(lang)
    target_exe, args, workdir = _resolve_launcher_command(
        platform_name=plat,
        work_root=work_root,
        output_root=output_root,
        lang=locale_norm,
    )
    filename = _shortcut_filename(plat)
    destinations = _shortcut_directories(
        platform_name=plat,
        target_dir=target_dir,
        start_menu=start_menu,
    )

    created: list[Path] = []
    for dest_dir in destinations:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shortcut_path = dest_dir / filename
        if plat == "win32":
            _create_windows_lnk(
                lnk_path=shortcut_path,
                target_exe=target_exe,
                args=args,
                workdir=workdir,
            )
        elif plat == "darwin":
            _create_darwin_command(
                command_path=shortcut_path,
                target_exe=target_exe,
                args=args,
                workdir=workdir,
            )
        else:
            _create_linux_desktop(
                desktop_path=shortcut_path,
                target_exe=target_exe,
                args=args,
                workdir=workdir,
            )
        created.append(shortcut_path)

    return ShortcutResult(
        platform=plat,
        created=tuple(created),
        target_executable=target_exe,
        arguments=tuple(args),
        working_directory=workdir,
    )


def remove_desktop_shortcut(
    *,
    target_dir: Path | None = None,
    start_menu: bool = False,
    platform_name: str | None = None,
) -> list[Path]:
    """Remove previously installed Video-Scribe Studio shortcuts."""
    plat = _normalize_platform(platform_name)
    filename = _shortcut_filename(plat)
    destinations = _shortcut_directories(
        platform_name=plat,
        target_dir=target_dir,
        start_menu=start_menu,
    )
    removed: list[Path] = []
    for dest_dir in destinations:
        candidate = dest_dir / filename
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink()
            removed.append(candidate)
    return removed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-scribe-studio",
        description="Launch the Video-Scribe zero-CLI Web Studio.",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        default=None,
        help="Combined data directory for work/ and output/ (recommended on a non-C: drive)",
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=None,
        help="Root directory for job state and uploads",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Root directory for exported documents and reports",
    )
    parser.add_argument(
        "--config",
        "-c",
        type=Path,
        default=None,
        help="Optional YAML configuration file",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port (0 = auto-pick free port)",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not automatically open the browser",
    )
    parser.add_argument(
        "--lang",
        "-l",
        type=str,
        default="zh",
        help="Initial Web Studio UI language: zh or en (default: zh)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"video-scribe-studio {__version__}",
    )
    return parser


def launch_studio_gui(argv: Sequence[str] | None = None) -> int:
    """Parse CLI args, start WebStudioServer, open browser, and serve until stopped."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1

    if not (0 <= args.port <= 65535):
        print(
            f"Error: Invalid --port {args.port!r}; expected an integer in 0..65535",
            file=sys.stderr,
        )
        return 2

    try:
        locale_norm = _normalize_locale(args.lang)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    prepend_bundled_bin_to_path()
    env_data_root = os.environ.get("VIDEO_SCRIBE_DATA_ROOT", "").strip()
    effective_data_root = (
        args.data_root
        if args.data_root is not None
        else (Path(env_data_root) if env_data_root else None)
    )
    effective_work = (
        args.work_root
        if args.work_root is not None
        else (effective_data_root / "work" if effective_data_root is not None else None)
    )
    effective_output = (
        args.output_root
        if args.output_root is not None
        else (effective_data_root / "output" if effective_data_root is not None else None)
    )
    resolved_work, resolved_output = resolve_portable_roots(
        work_root=effective_work,
        output_root=effective_output,
    )

    from video_scribe.config import load_config
    from video_scribe.web.server import WebStudioServer

    try:
        app_config = load_config(args.config)
    except Exception as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    try:
        server = WebStudioServer(
            config=app_config,
            work_root=resolved_work,
            output_root=resolved_output,
            host=args.host,
            port=args.port,
            lang=locale_norm,
        )
    except Exception as exc:
        print(f"Failed to start Web Studio: {exc}", file=sys.stderr)
        return 1

    banner = "\n".join(
        [
            "=" * 60,
            f"  {SHORTCUT_DISPLAY_NAME} v{__version__}",
            f"  URL:         {server.url}",
            f"  Work root:   {server.work_root}",
            f"  Output root: {server.output_root}",
            f"  Language:    {locale_norm}",
            "=" * 60,
            "Press Ctrl+C or click Stop Server in the browser to exit.",
        ]
    )
    print(banner, flush=True)

    if not args.no_open:
        try:
            webbrowser.open(server.url)
        except Exception as exc:
            print(f"Warning: could not open browser automatically: {exc}", file=sys.stderr)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


def main() -> None:  # pragma: no cover - console entry point
    raise SystemExit(launch_studio_gui())


if __name__ == "__main__":  # pragma: no cover
    main()
