#!/usr/bin/env python3
"""H-T10: fail-closed Docker ``--network=none`` offline isolation verification.

This script is meant to run **inside** the production ``Dockerfile`` image
(stdlib + installed ``video_scribe[heic,privacy,docs]`` only).  It never imports
``pytest`` or any ``dev``-only dependency.

Every check returns a JSON-serializable dict::

    {"name": str, "passed": bool, "duration_ms": float,
     "details": dict, "error": str | None}

``run_all_checks(...)`` aggregates them and ``main()`` prints JSON to stdout and
exits ``0`` only when every check passed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DEFAULT_WORK_DIR = Path("/data/work/h_t10")
DEFAULT_OUTPUT_DIR = Path("/data/output/h_t10")
READONLY_PROBE_PATH = Path("/app/.h_t10_readonly_probe")
# ``/data`` is chowned to the runtime user, so probing it only fails when the
# container root filesystem itself is mounted read-only (docker --read-only).
DATA_ROOTFS_PROBE_PATH = Path("/data/.h_t10_readonly_probe")

AGPL_MODULES: tuple[str, ...] = ("fitz", "pymupdf")
PRODUCTION_PACKAGES: tuple[str, ...] = (
    "cryptography",
    "pypdf",
    "pptx",
    "docx",
    "pillow_heif",
)
BENCHMARK_SCENARIOS: tuple[str, ...] = (
    "page_flip_cursor",
    "scroll_sticky_chrome",
    "scroll_backtrack",
    "segmented_resume_long",
    "photo_sequence_moire",
    "complex_doc_multipage",
    "privacy_pii_video",
    "privacy_protected_photo",
)
ORG_POLICY_TEXT = """privacy:
  mode: offline
  default_decision: BLOCK
  fail_closed: true
  enabled: true
"""


# --------------------------------------------------------------------------- utils
def _result(
    name: str,
    started: float,
    *,
    passed: bool,
    details: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Build the canonical, JSON-serializable check result."""
    return {
        "name": name,
        "passed": bool(passed),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
        "details": details or {},
        "error": None if passed else (error or "check failed"),
    }


def _module_available(module_name: str) -> bool:
    """Return True when *module_name* can be imported by the running interpreter."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _run_command(
    cmd: Sequence[str],
    *,
    timeout: float = 120.0,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Run *cmd* non-interactively and capture text output without raising."""
    try:
        completed = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "stdout": completed.stdout or "",
        "stderr": (completed.stderr or "")[-4000:],
        "error": None,
    }


def _binary_version(binary: str, extra_args: Sequence[str] = ("--version",)) -> dict[str, Any]:
    """Run ``<binary> <extra_args>`` and record its first output line."""
    outcome = _run_command([binary, *extra_args], timeout=60.0)
    first_line = next(
        (line.strip() for line in outcome["stdout"].splitlines() if line.strip()), ""
    )
    if not first_line:
        first_line = next(
            (line.strip() for line in outcome["stderr"].splitlines() if line.strip()), ""
        )
    return {
        "command": [binary, *extra_args],
        "ok": bool(outcome["ok"] and first_line),
        "version": first_line[:200],
        "returncode": outcome["returncode"],
        "error": outcome["error"],
    }


def _parse_json_output(text: str) -> Any:
    """Extract the first JSON document from noisy CLI output, or return ``None``."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    for index, char in enumerate(stripped):
        if char not in "[{":
            continue
        try:
            return json.loads(stripped[index:])
        except json.JSONDecodeError:
            continue
    return None


def _environment() -> dict[str, Any]:
    """Capture a path-free snapshot of the runtime guard rails."""
    euid: int | None = None
    if hasattr(os, "geteuid"):
        euid = os.geteuid()
    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": sys.platform,
        "euid": euid,
        "cwd": os.getcwd(),
        "is_docker": Path("/.dockerenv").exists(),
        "video_scribe_browser": os.environ.get("VIDEO_SCRIBE_BROWSER", ""),
        "video_scribe_browser_no_sandbox": os.environ.get(
            "VIDEO_SCRIBE_BROWSER_NO_SANDBOX", ""
        ),
    }


# ------------------------------------------------------------------- checks
def _probe_readonly_write(probe_path: Path) -> tuple[bool, str | None]:
    """Return ``(blocked, error)``; any successful write is a hard failure."""
    try:
        with probe_path.open("x", encoding="utf-8") as handle:
            handle.write("h-t10 read-only rootfs probe\n")
    except OSError as exc:
        if probe_path.exists():
            try:
                probe_path.unlink()
            except OSError:
                pass
        return True, f"{type(exc).__name__}: {exc}"
    probe_path.unlink(missing_ok=True)
    return False, None


def check_container_hardening(
    *,
    require_read_only_rootfs: bool = True,
    readonly_probe_path: Path | None = None,
) -> dict[str, Any]:
    """Assert non-root, read-only rootfs probes, zero AGPL, binaries and extras."""
    started = time.perf_counter()
    steps: dict[str, Any] = {}
    failures: list[str] = []

    if os.name == "posix" and hasattr(os, "geteuid"):
        euid = os.geteuid()
        non_root = euid != 0
        steps["non_root"] = {"passed": non_root, "euid": euid}
        if not non_root:
            failures.append("container process is running as root (euid 0)")
    else:
        steps["non_root"] = {"passed": True, "skipped_reason": "non-POSIX host"}

    if require_read_only_rootfs:
        if readonly_probe_path is not None:
            probe_paths = [Path(readonly_probe_path)]
        else:
            # ``/app`` proves the image tree is not writable; ``/data`` is
            # chowned to the runtime user and only fails under --read-only.
            probe_paths = [READONLY_PROBE_PATH, DATA_ROOTFS_PROBE_PATH]
        probes: dict[str, Any] = {}
        for probe_path in probe_paths:
            blocked, block_error = _probe_readonly_write(probe_path)
            probes[str(probe_path)] = {"blocked": blocked, "error": block_error}
            if not blocked:
                failures.append(
                    f"read-only rootfs probe wrote {probe_path}; rootfs is writable"
                )
        steps["readonly_rootfs"] = {
            "passed": all(item["blocked"] for item in probes.values()),
            "probes": probes,
        }
    else:
        steps["readonly_rootfs"] = {
            "passed": True,
            "skipped_reason": "require_read_only_rootfs=False",
        }

    agpl = {name: _module_available(name) for name in AGPL_MODULES}
    steps["agpl_modules"] = {"passed": not any(agpl.values()), **agpl}
    for name, present in agpl.items():
        if present:
            failures.append(f"forbidden AGPL module is installed: {name}")

    binaries = {
        "ffmpeg": _binary_version("ffmpeg", ("-version",)),
        "ffprobe": _binary_version("ffprobe", ("-version",)),
        "pandoc": _binary_version("pandoc", ("--version",)),
        "browser": _binary_version(
            os.environ.get("VIDEO_SCRIBE_BROWSER", "").strip() or "chromium",
            ("--version",),
        ),
    }
    steps["binaries"] = {
        "passed": all(item["ok"] for item in binaries.values()),
        **binaries,
    }
    for name, item in binaries.items():
        if not item["ok"]:
            failures.append(f"required binary failed: {name} ({item['error'] or 'no output'})")

    packages = {name: _module_available(name) for name in PRODUCTION_PACKAGES}
    steps["production_packages"] = {"passed": all(packages.values()), **packages}
    for name, present in packages.items():
        if not present:
            failures.append(f"required production package missing: {name}")

    return _result(
        "container_hardening",
        started,
        passed=not failures,
        details={"steps": steps},
        error="; ".join(failures) if failures else None,
    )


def _probe_tcp(host: str, port: int, timeout: float = 2.0) -> dict[str, Any]:
    """Attempt a real TCP connect; a successful connect is a failure."""
    try:
        connection = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        return {
            "target": f"{host}:{port}",
            "blocked": True,
            "error_type": type(exc).__name__,
            "errno": exc.errno,
            "error": str(exc)[:200],
        }
    connection.close()
    return {
        "target": f"{host}:{port}",
        "blocked": False,
        "error_type": None,
        "errno": None,
        "error": "TCP connection succeeded",
    }


def _probe_dns(host: str, port: int) -> dict[str, Any]:
    """Attempt a real DNS resolution; a successful resolution is a failure."""
    try:
        answers = socket.getaddrinfo(host, port)
    except OSError as exc:
        return {
            "target": f"{host}:{port}",
            "blocked": True,
            "error_type": type(exc).__name__,
            "errno": exc.errno,
            "error": str(exc)[:200],
        }
    return {
        "target": f"{host}:{port}",
        "blocked": False,
        "error_type": None,
        "errno": None,
        "error": f"DNS resolution returned {len(answers)} answer(s)",
        "answer_count": len(answers),
    }


def check_network_isolation(*, require_network_none: bool = True) -> dict[str, Any]:
    """Prove OS-level egress is impossible when the container runs ``--network=none``."""
    started = time.perf_counter()
    if not require_network_none:
        return _result(
            "network_isolation",
            started,
            passed=True,
            details={"skipped_reason": "require_network_none=False"},
        )

    probes = {
        "tcp_1_1_1_1_443": _probe_tcp("1.1.1.1", 443),
        "tcp_8_8_8_8_53": _probe_tcp("8.8.8.8", 53),
        "dns_example_com_443": _probe_dns("example.com", 443),
    }
    failures = [
        f"{name} was not blocked ({probe['error']})"
        for name, probe in probes.items()
        if not probe["blocked"]
    ]
    return _result(
        "network_isolation",
        started,
        passed=not failures,
        details={"probes": probes, "all_blocked": not failures},
        error="; ".join(failures) if failures else None,
    )


def _create_policy_symlink(link: Path, target: Path) -> tuple[Path | None, str | None]:
    """Create a symlink (POSIX) or fall back to an NTFS junction (Windows).

    Returns ``(path_to_load, error)``; a junction links a *directory*, so the
    returned path is the policy file inside the junction.
    """
    try:
        link.symlink_to(target)
        return link, None
    except OSError as exc:
        if os.name != "nt":
            return None, f"{type(exc).__name__}: {exc}"
    junction = link.parent / f"{link.stem}_junction"
    outcome = _run_command(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target.parent)], timeout=30.0
    )
    if not outcome["ok"]:
        return None, outcome["error"] or outcome["stderr"] or "mklink /J failed"
    return junction / target.name, None


def _discover_h4a_benchmarks_dir() -> Path | None:
    """Locate the H4-A fixtures (not baked into the production image)."""
    env_value = os.environ.get("VIDEO_SCRIBE_H4A_DATA", "").strip()
    candidates: list[Path] = []
    if env_value:
        candidates.append(Path(env_value))
    candidates.extend(
        [
            Path("/app/benchmarks/h4a"),
            Path.cwd() / "benchmarks" / "h4a",
            Path(__file__).resolve().parent.parent / "benchmarks" / "h4a",
        ]
    )
    for candidate in candidates:
        if (candidate / "manifests" / "dev_synth.json").is_file():
            return candidate
    return None


def _gateway_step(work_dir: Path) -> dict[str, Any]:
    """PrivacyGateway must refuse egress before any DNS/transport activity."""
    from video_scribe.config import PrivacyConfig
    from video_scribe.privacy.gateway import PrivacyGateway
    from video_scribe.privacy.models import PrivacyGatewayError
    from video_scribe.schemas.privacy import PrivacyMode, ProcessingProfile
    from video_scribe.state.store import JobStore

    store = JobStore(work_dir / "gateway_job")
    config = PrivacyConfig(enabled=True, mode=PrivacyMode.OFFLINE)
    dns_calls: list[tuple[str, int]] = []

    def _counting_resolver(host: str, port: int) -> list[str]:
        dns_calls.append((host, port))
        return ["127.0.0.1"]

    gateway = PrivacyGateway(store=store, config=config, dns_resolver=_counting_resolver)
    blocked = False
    reason_code: str | None = None
    error: str | None = None
    try:
        gateway.probe(
            "https://api.example.com/v1/models",
            destination_id="cloud1",
        )
    except PrivacyGatewayError as exc:
        blocked = True
        reason_code = exc.reason_codes[0].value if exc.reason_codes else None
    except Exception as exc:  # noqa: BLE001 - reported as a failed sub-step
        error = f"{type(exc).__name__}: {exc}"

    profile = config.effective_processing_profile
    passed = (
        blocked
        and profile == ProcessingProfile.LOCAL_ONLY
        and reason_code == "OFFLINE_MODE"
        and not dns_calls
    )
    return {
        "passed": passed,
        "blocked": blocked,
        "reason_code": reason_code,
        "requests_dispatched": 0,
        "dns_attempts": len(dns_calls),
        "effective_processing_profile": profile.value,
        "error": error,
    }


def _symlinked_org_policy_step(work_dir: Path) -> dict[str, Any]:
    """A symlinked org policy must fail closed."""
    from video_scribe.privacy.governance import load_active_org_policy_with_status

    policy_dir = work_dir / "org_policy_symlink"
    policy_dir.mkdir(parents=True, exist_ok=True)
    real = policy_dir / "org_policy.yaml"
    real.write_text(ORG_POLICY_TEXT, encoding="utf-8")
    link = policy_dir / "org_policy_link.yaml"
    link.unlink(missing_ok=True)
    load_path, create_error = _create_policy_symlink(link, real)
    if load_path is None:
        return {
            "passed": False,
            "locked_failure": None,
            "error": f"could not create policy symlink: {create_error}",
        }
    policy, status = load_active_org_policy_with_status(load_path)
    return {
        "passed": policy is None and status.locked_failure is True,
        "locked_failure": status.locked_failure,
        "error_code": status.error_code,
    }


def _world_writable_org_policy_step(work_dir: Path) -> dict[str, Any]:
    """A world-writable SYSTEM_READONLY org policy must fail closed (POSIX)."""
    if os.name != "posix":
        return {"passed": True, "skipped_reason": "POSIX permission semantics"}
    import video_scribe.config as config_module
    from video_scribe.privacy.governance import load_active_org_policy_with_status

    policy_dir = work_dir / "org_policy_world_writable"
    policy_dir.mkdir(parents=True, exist_ok=True)
    policy_dir.chmod(0o755)
    path = policy_dir / "system_org_policy.yaml"
    path.write_text(ORG_POLICY_TEXT, encoding="utf-8")
    path.chmod(0o666)
    original = config_module.org_policy_readonly_path
    try:
        config_module.org_policy_readonly_path = lambda: path  # type: ignore[assignment]
        _, status = load_active_org_policy_with_status()
    finally:
        config_module.org_policy_readonly_path = original  # type: ignore[assignment]
    return {
        "passed": (
            status.locked_failure is True
            and status.error_code == "world_writable_rejected"
        ),
        "locked_failure": status.locked_failure,
        "error_code": status.error_code,
    }


def _h4a_smoke_step(work_dir: Path) -> dict[str, Any]:
    """Run the offline H4-A smoke lane as a subprocess and parse its JSON."""
    benchmarks_dir = _discover_h4a_benchmarks_dir()
    cmd = [
        sys.executable,
        "-m",
        "video_scribe.privacy.benchmark_h4",
        "smoke",
        "--json",
        "--work-dir",
        str(work_dir / "h4a_smoke"),
    ]
    if benchmarks_dir is not None:
        cmd.extend(["--benchmarks-dir", str(benchmarks_dir)])
    outcome = _run_command(cmd, timeout=900.0)
    payload = _parse_json_output(outcome["stdout"])
    if not isinstance(payload, dict):
        return {
            "passed": False,
            "returncode": outcome["returncode"],
            "benchmarks_dir": str(benchmarks_dir) if benchmarks_dir else None,
            "error": outcome["error"] or "smoke lane produced no JSON report",
            "stderr_tail": outcome["stderr"][-1000:],
        }
    summary = payload.get("detection_summary") or {}
    canary_leak_count = summary.get("canary_leak_count")
    passed = (
        outcome["returncode"] == 0
        and payload.get("status") == "ok"
        and canary_leak_count == 0
    )
    return {
        "passed": passed,
        "returncode": outcome["returncode"],
        "benchmarks_dir": str(benchmarks_dir) if benchmarks_dir else None,
        "status": payload.get("status"),
        "canary_leak_count": canary_leak_count,
        "stderr_tail": outcome["stderr"][-1000:] if not passed else "",
    }


def check_privacy_offline_and_governance(*, work_dir: Path) -> dict[str, Any]:
    """OFFLINE/LOCAL_ONLY gateway, org-policy integrity and H4-A smoke lane."""
    started = time.perf_counter()
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    steps: dict[str, Any] = {}
    failures: list[str] = []

    step_factories: dict[str, Callable[[], dict[str, Any]]] = {
        "privacy_gateway_offline": lambda: _gateway_step(work),
        "symlinked_org_policy": lambda: _symlinked_org_policy_step(work),
        "world_writable_org_policy": lambda: _world_writable_org_policy_step(work),
        "h4a_smoke_benchmark": lambda: _h4a_smoke_step(work),
    }
    for name, factory in step_factories.items():
        try:
            step = factory()
        except Exception as exc:  # noqa: BLE001 - each sub-step is reported
            step = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
        steps[name] = step
        if not step["passed"]:
            failures.append(f"{name}: {step.get('error') or 'failed'}")

    if (
        not steps["h4a_smoke_benchmark"]["passed"]
        and steps["h4a_smoke_benchmark"].get("benchmarks_dir") is None
    ):
        failures.append(
            "H4-A benchmark fixtures are absent; the image must COPY benchmarks/ "
            "or mount them and set VIDEO_SCRIBE_H4A_DATA"
        )

    return _result(
        "privacy_offline_and_governance",
        started,
        passed=not failures,
        details={"steps": steps},
        error="; ".join(failures) if failures else None,
    )


def check_synthetic_benchmark_8_scenarios(*, work_dir: Path) -> dict[str, Any]:
    """Run all eight synthetic pipelines offline and require every one to pass."""
    started = time.perf_counter()
    bench_root = Path(work_dir) / "bench"
    env = os.environ.copy()
    env["VIDEO_SCRIBE_NO_STUDIO_FALLBACK"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    outcome = _run_command(
        [
            sys.executable,
            "-m",
            "video_scribe",
            "benchmark",
            "--work-dir",
            str(bench_root),
            "--json",
        ],
        timeout=1800.0,
        env=env,
    )
    payload = _parse_json_output(outcome["stdout"])
    scenarios = payload if isinstance(payload, list) else []
    by_name = {
        str(item.get("scenario_name")): item
        for item in scenarios
        if isinstance(item, dict)
    }
    missing = [name for name in BENCHMARK_SCENARIOS if name not in by_name]
    failed = [
        name
        for name, item in by_name.items()
        if not item.get("passed")
    ]
    peak_rss = max(
        (float(item.get("peak_rss_mb") or 0.0) for item in by_name.values()), default=0.0
    )
    passed = (
        outcome["returncode"] == 0
        and not missing
        and len(by_name) == len(BENCHMARK_SCENARIOS)
        and not failed
    )
    details = {
        "returncode": outcome["returncode"],
        "scenario_count": len(by_name),
        "scenarios": sorted(by_name),
        "missing_scenarios": missing,
        "failed_scenarios": failed,
        "peak_rss_mb": round(peak_rss, 3),
        "per_scenario": {
            name: {
                "passed": bool(item.get("passed")),
                "peak_rss_mb": float(item.get("peak_rss_mb") or 0.0),
                "elapsed_sec": float(item.get("elapsed_sec") or 0.0),
            }
            for name, item in by_name.items()
        },
        "stderr_tail": outcome["stderr"][-2000:] if not passed else "",
    }
    errors: list[str] = []
    if outcome["returncode"] != 0:
        errors.append(f"benchmark exited {outcome['returncode']}")
    if missing:
        errors.append(f"missing scenarios: {', '.join(missing)}")
    if failed:
        errors.append(f"failed scenarios: {', '.join(sorted(failed))}")
    if not isinstance(payload, list):
        errors.append("benchmark produced no JSON scenario list")
    return _result(
        "synthetic_benchmark_8_scenarios",
        started,
        passed=passed,
        details=details,
        error="; ".join(errors) if errors else None,
    )


def _synthetic_png(path: Path, size: tuple[int, int] = (320, 180)) -> None:
    """Write a valid synthetic PNG without any networking dependency."""
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (245, 245, 240)).save(path, format="PNG")


def _seed_export_job(
    work_dir: Path,
) -> tuple[Any, Any, Any, list[Any], Any]:
    """Build a minimal but valid job: manifest, keyframe and merged document."""
    from video_scribe.schemas.document_ir import (
        BlockType,
        DocumentBlock,
        FigureType,
        MergedDocument,
        NormBBox,
        PrivacyViewMetadata,
        ProvenanceRef,
    )
    from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
    from video_scribe.schemas.video import (
        FrameTriggerKind,
        KeyframeRecord,
        ROIBox,
        VideoMeta,
    )
    from video_scribe.state.store import JobStore

    job_dir = Path(work_dir) / "export_job"
    job_dir.mkdir(parents=True, exist_ok=True)
    keyframe_path = job_dir / "keyframes" / "kf_0001.png"
    _synthetic_png(keyframe_path)

    store = JobStore(job_dir)
    manifest = JobManifest(
        job_id="h_t10_export",
        video_meta=VideoMeta(
            path=str(job_dir / "synthetic.mp4"),
            duration_sec=42.0,
            width=320,
            height=180,
            fps=30.0,
            avg_fps=30.0,
        ),
        current_stage=StageName.DONE,
        status=JobStatus.COMPLETED,
        roi=ROIBox(x=0, y=0, width=320, height=180, sticky_top_px=0, confidence=0.9),
        created_at="2026-12-05T00:00:00+00:00",
        updated_at="2026-12-05T00:00:00+00:00",
    )
    store.save_manifest(manifest)

    keyframe = KeyframeRecord(
        frame_id="kf_0001",
        seq_index=0,
        timestamp_sec=0.0,
        trigger_kind=FrameTriggerKind.INITIAL,
        image_path=str(keyframe_path),
        width=320,
        height=180,
        sharpness=100.0,
    )
    store.upsert_keyframes([keyframe])

    def _block(
        block_id: str,
        block_type: Any,
        *,
        text: str = "",
        **kwargs: Any,
    ) -> Any:
        return DocumentBlock(
            block_id=block_id,
            block_type=block_type,
            text=text,
            provenance=ProvenanceRef(
                frame_ids=["kf_0001"],
                timestamp_start=0.0,
                timestamp_end=1.0,
                batch_id="batch_0000",
            ),
            **kwargs,
        )

    blocks = [
        _block("b_heading", BlockType.HEADING, text="H-T10 Offline Export"),
        _block(
            "b_paragraph",
            BlockType.PARAGRAPH,
            text=(
                "Fully offline export proof. Remote reference: "
                "![remote](https://example.invalid/leak.png)"
            ),
        ),
        _block(
            "b_table",
            BlockType.TABLE,
            table_headers=["Column A", "Column B"],
            table_rows=[["1", "2"], ["3", "4"]],
        ),
        _block("b_equation", BlockType.EQUATION, text="$$E = mc^2$$"),
        _block(
            "b_figure",
            BlockType.FIGURE,
            text="Offline flowchart",
            figure_type=FigureType.FLOWCHART,
            figure_bbox=NormBBox(x1=0.1, y1=0.1, x2=0.9, y2=0.6),
            figure_frame_id="kf_0001",
            mermaid_code="flowchart LR\nA[Input] --> B[Output]",
        ),
    ]
    document = MergedDocument(
        job_id="h_t10_export",
        title="H-T10 Offline Export",
        source_video=str(job_dir / "synthetic.mp4"),
        blocks=blocks,
        total_keyframes=1,
        total_batches=1,
        # ADR-06: state.db refuses local_full/restored views; a sanitized view
        # still activates the privacy gates in DOCX/PDF/report exports.
        privacy_view=PrivacyViewMetadata(
            view_kind="sanitized",
            policy_fingerprint="h-t10-offline-policy",
        ),
    )
    store.save_merged_document(document)
    return store, manifest, document, [keyframe], keyframe_path


def check_offline_full_export_and_report(*, work_dir: Path, output_dir: Path) -> dict[str, Any]:
    """Real offline Markdown/DOCX/PDF/Obsidian/Notion export plus HTML report."""
    started = time.perf_counter()
    from video_scribe.export import export_document
    from video_scribe.export.privacy_export import privacy_view_banner_text
    from video_scribe.export.report import export_inspection_report
    from video_scribe.schemas.export import ExportFormat, ExportOptions

    _, manifest, document, keyframes, _ = _seed_export_job(work_dir)
    out = Path(output_dir) / "export"
    out.mkdir(parents=True, exist_ok=True)

    failures: list[str] = []
    pandoc_help = _run_command(["pandoc", "--help"], timeout=60)
    pandoc_help_text = f"{pandoc_help['stdout']}\n{pandoc_help['stderr']}"
    pandoc_sandbox = pandoc_help["ok"] and "--sandbox" in pandoc_help_text
    if not pandoc_sandbox:
        failures.append(
            "installed pandoc lacks --sandbox; privacy-mode DOCX must not fall back "
            "to an unrestricted conversion (production image needs pandoc >= 3.0)"
        )

    options = ExportOptions(
        formats=[
            ExportFormat.MARKDOWN,
            ExportFormat.DOCX,
            ExportFormat.PDF,
            ExportFormat.OBSIDIAN,
            ExportFormat.NOTION,
        ],
        include_provenance_json=True,
    )
    result = export_document(
        document,
        out,
        options,
        render_mermaid=False,
        render_mermaid_svg=False,
    )
    artifacts: dict[str, Any] = {}
    for artifact in result.artifacts:
        path = Path(artifact.path)
        artifacts[artifact.format.value] = {
            "path": str(path),
            "exists": path.is_file(),
            "size_bytes": path.stat().st_size if path.is_file() else 0,
            "engine": artifact.engine,
            "warnings": list(artifact.warnings),
        }

    for fmt in ("md", "docx", "pdf", "obsidian", "notion"):
        item = artifacts.get(fmt)
        if item is None:
            failures.append(f"missing {fmt} artifact")
        elif not item["exists"] or item["size_bytes"] <= 0:
            failures.append(f"{fmt} artifact missing or empty")

    pdf_path = Path(artifacts["pdf"]["path"]) if "pdf" in artifacts else None
    pdf_magic = pdf_path.read_bytes()[:5] if pdf_path and pdf_path.is_file() else b""
    if pdf_magic != b"%PDF-":
        failures.append(f"pdf does not start with %PDF- (got {pdf_magic!r})")

    zip_formats = {
        fmt: (
            zipfile.is_zipfile(Path(artifacts[fmt]["path"]))
            if fmt in artifacts and artifacts[fmt]["exists"]
            else False
        )
        for fmt in ("docx", "obsidian", "notion")
    }
    for fmt, is_zip in zip_formats.items():
        if not is_zip:
            failures.append(f"{fmt} is not a valid ZIP archive")

    docx_body = ""
    docx_path = Path(artifacts["docx"]["path"]) if "docx" in artifacts else None
    if docx_path is not None and zip_formats["docx"] and docx_path.is_file():
        with zipfile.ZipFile(docx_path) as archive:
            if "word/document.xml" in archive.namelist():
                docx_body = archive.read("word/document.xml").decode("utf-8", "replace")
    docx_remote_stripped = "example.invalid" not in docx_body
    if not docx_remote_stripped:
        failures.append("docx embedded a remote image reference under privacy mode")
    docx_engine = artifacts.get("docx", {}).get("engine")
    if docx_engine != "pandoc":
        failures.append(
            "docx was not produced by Pandoc --sandbox "
            f"(engine={docx_engine!r}); image needs a Pandoc whose sandbox can read "
            "its data files (Debian bookworm pandoc 2.17 fails and falls back)"
        )

    report = export_inspection_report(
        document,
        out,
        manifest=manifest,
        keyframes=keyframes,
        embed_keyframes=True,
    )
    report_html = report.path.read_text(encoding="utf-8")
    if "<!doctype html" not in report_html.lower():
        failures.append("inspection report is missing <!DOCTYPE html>")

    assets_dir = out / "assets"
    leaked_remote_asset = (assets_dir / "leak.png").exists()
    if leaked_remote_asset:
        failures.append("remote image reference was materialized locally")

    details = {
        "artifacts": artifacts,
        "pdf_magic": pdf_magic.decode("latin-1", "replace"),
        "zip_archives": zip_formats,
        "report": {
            "path": str(report.path),
            "size_bytes": report.size_bytes,
            "block_count": report.block_count,
            "keyframe_count": report.keyframe_count,
            "embedded_keyframes": report.embedded_keyframes,
        },
        "privacy_banner": privacy_view_banner_text(document),
        "remote_asset_materialized": leaked_remote_asset,
        "docx_remote_reference_stripped": docx_remote_stripped,
        "docx_engine": docx_engine,
        "pandoc_sandbox": pandoc_sandbox,
    }
    return _result(
        "offline_full_export_and_report",
        started,
        passed=not failures,
        details=details,
        error="; ".join(failures) if failures else None,
    )


def run_all_checks(
    *,
    work_dir: Path = DEFAULT_WORK_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    require_network_none: bool = True,
    require_read_only_rootfs: bool = True,
) -> dict[str, Any]:
    """Run every H-T10 check and aggregate a machine-readable verdict."""
    work = Path(work_dir)
    out = Path(output_dir)
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)

    checks: list[dict[str, Any]] = []
    specs: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        (
            "container_hardening",
            lambda: check_container_hardening(
                require_read_only_rootfs=require_read_only_rootfs
            ),
        ),
        (
            "network_isolation",
            lambda: check_network_isolation(require_network_none=require_network_none),
        ),
        (
            "privacy_offline_and_governance",
            lambda: check_privacy_offline_and_governance(work_dir=work),
        ),
        (
            "synthetic_benchmark_8_scenarios",
            lambda: check_synthetic_benchmark_8_scenarios(work_dir=work),
        ),
        (
            "offline_full_export_and_report",
            lambda: check_offline_full_export_and_report(work_dir=work, output_dir=out),
        ),
    ]
    for name, factory in specs:
        try:
            checks.append(factory())
        except Exception as exc:  # noqa: BLE001 - one bad check never aborts the run
            checks.append(
                {
                    "name": name,
                    "passed": False,
                    "duration_ms": 0.0,
                    "details": {},
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    all_passed = bool(checks) and all(check["passed"] for check in checks)
    return {
        "status": "PASS" if all_passed else "FAIL",
        "all_passed": all_passed,
        "checks": checks,
        "environment": _environment(),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: print the JSON report and return a fail-closed exit code."""
    parser = argparse.ArgumentParser(
        description="H-T10 Docker --network=none offline isolation verification"
    )
    parser.add_argument("--work-dir", default=str(DEFAULT_WORK_DIR))
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument(
        "--require-network-none",
        dest="require_network_none",
        action="store_true",
        default=True,
    )
    parser.add_argument(
        "--no-require-network-none",
        dest="require_network_none",
        action="store_false",
    )
    parser.add_argument(
        "--require-read-only-rootfs",
        dest="require_read_only_rootfs",
        action="store_true",
        default=True,
    )
    parser.add_argument(
        "--no-require-read-only-rootfs",
        dest="require_read_only_rootfs",
        action="store_false",
    )
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    report = run_all_checks(
        work_dir=Path(args.work_dir),
        output_dir=Path(args.output_dir),
        require_network_none=args.require_network_none,
        require_read_only_rootfs=args.require_read_only_rootfs,
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(text + "\n", encoding="utf-8")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
