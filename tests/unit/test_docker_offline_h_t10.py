"""Unit tests for the H-T10 Docker ``--network=none`` verification harness.

These tests must pass on every host (Windows / Linux, Docker present or not):
the harness itself is only *executed* inside the production image, but its
logic and the surrounding static contracts are checked here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_docker_offline_h_t10.py"
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def verify() -> ModuleType:
    """Load the verification script as a module without installing it."""
    assert SCRIPT_PATH.is_file(), f"missing verification script: {SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location(
        "verify_docker_offline_h_t10", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fake_binary_version(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {
        "command": ["fake"],
        "ok": True,
        "version": "fake 1.0",
        "returncode": 0,
        "error": None,
    }


# ------------------------------------------------------------------ network
def test_network_isolation_passes_only_when_all_probes_blocked(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(101, "Network is unreachable")

    def _raise_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(-2, "Name or service not known")

    monkeypatch.setattr(verify.socket, "create_connection", _raise_connect)
    monkeypatch.setattr(verify.socket, "getaddrinfo", _raise_dns)

    result = verify.check_network_isolation(require_network_none=True)

    assert result["name"] == "network_isolation"
    assert result["passed"] is True
    assert result["error"] is None
    probes = result["details"]["probes"]
    assert set(probes) == {"tcp_1_1_1_1_443", "tcp_8_8_8_8_53", "dns_example_com_443"}
    assert all(probe["blocked"] for probe in probes.values())


def test_network_isolation_fails_when_tcp_connect_succeeds(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeConnection:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    connection = _FakeConnection()

    def _connect(address: tuple[str, int], **_kwargs: Any) -> Any:
        if address[0] == "1.1.1.1":
            return connection
        raise OSError(101, "Network is unreachable")

    def _raise_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(-2, "Name or service not known")

    monkeypatch.setattr(verify.socket, "create_connection", _connect)
    monkeypatch.setattr(verify.socket, "getaddrinfo", _raise_dns)

    result = verify.check_network_isolation(require_network_none=True)

    assert result["passed"] is False
    assert "tcp_1_1_1_1_443" in (result["error"] or "")
    assert result["details"]["probes"]["tcp_1_1_1_1_443"]["blocked"] is False
    assert connection.closed is True


def test_network_isolation_fails_when_dns_resolves(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise_connect(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(101, "Network is unreachable")

    def _resolve(*_args: Any, **_kwargs: Any) -> Any:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(verify.socket, "create_connection", _raise_connect)
    monkeypatch.setattr(verify.socket, "getaddrinfo", _resolve)

    result = verify.check_network_isolation(require_network_none=True)

    assert result["passed"] is False
    assert "dns_example_com_443" in (result["error"] or "")
    assert result["details"]["probes"]["dns_example_com_443"]["blocked"] is False


# --------------------------------------------------------------- hardening
def test_container_hardening_fails_closed_on_agpl_package(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        verify,
        "_module_available",
        lambda name: name == "fitz" or name in verify.PRODUCTION_PACKAGES,
    )
    monkeypatch.setattr(verify, "_binary_version", _fake_binary_version)

    result = verify.check_container_hardening(
        require_read_only_rootfs=False, readonly_probe_path=tmp_path / "probe"
    )

    assert result["passed"] is False
    assert "fitz" in (result["error"] or "")
    assert result["details"]["steps"]["agpl_modules"]["fitz"] is True


def test_container_hardening_fails_closed_on_pymupdf(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        verify,
        "_module_available",
        lambda name: name == "pymupdf" or name in verify.PRODUCTION_PACKAGES,
    )
    monkeypatch.setattr(verify, "_binary_version", _fake_binary_version)

    result = verify.check_container_hardening(
        require_read_only_rootfs=False, readonly_probe_path=tmp_path / "probe"
    )

    assert result["passed"] is False
    assert "pymupdf" in (result["error"] or "")


def test_container_hardening_fails_when_rootfs_is_writable(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        verify, "_module_available", lambda name: name in verify.PRODUCTION_PACKAGES
    )
    monkeypatch.setattr(verify, "_binary_version", _fake_binary_version)
    monkeypatch.setattr(verify.os, "geteuid", lambda: 1000, raising=False)

    result = verify.check_container_hardening(
        require_read_only_rootfs=True, readonly_probe_path=tmp_path / "writable_probe"
    )

    assert result["passed"] is False
    assert "rootfs" in (result["error"] or "")
    probes = result["details"]["steps"]["readonly_rootfs"]["probes"]
    assert [item["blocked"] for item in probes.values()] == [False]
    assert not (tmp_path / "writable_probe").exists()


def test_container_hardening_passes_when_rootfs_write_is_blocked(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        verify, "_module_available", lambda name: name in verify.PRODUCTION_PACKAGES
    )
    monkeypatch.setattr(verify, "_binary_version", _fake_binary_version)
    monkeypatch.setattr(verify.os, "geteuid", lambda: 1000, raising=False)
    read_only_dir = tmp_path / "readonly_dir"
    read_only_dir.mkdir()

    result = verify.check_container_hardening(
        require_read_only_rootfs=True, readonly_probe_path=read_only_dir
    )

    probes = result["details"]["steps"]["readonly_rootfs"]["probes"]
    assert [item["blocked"] for item in probes.values()] == [True]
    assert result["passed"] is True


# ------------------------------------------------------------- aggregation
def _stub_check(name: str, passed: bool) -> dict[str, Any]:
    return {
        "name": name,
        "passed": passed,
        "duration_ms": 0.0,
        "details": {},
        "error": None if passed else f"{name} failed",
    }


def _patch_all_checks(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, passed: bool
) -> None:
    names = (
        "check_container_hardening",
        "check_network_isolation",
        "check_privacy_offline_and_governance",
        "check_synthetic_benchmark_8_scenarios",
        "check_offline_full_export_and_report",
    )
    for name in names:
        monkeypatch.setattr(
            verify, name, lambda *_a, _name=name, **_k: _stub_check(_name, passed)
        )


def test_run_all_checks_and_main_fail_closed(
    verify: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_all_checks(verify, monkeypatch, passed=False)

    report = verify.run_all_checks(
        work_dir=tmp_path / "work",
        output_dir=tmp_path / "output",
        require_network_none=False,
        require_read_only_rootfs=False,
    )

    assert report["status"] == "FAIL"
    assert report["all_passed"] is False
    assert len(report["checks"]) == 5
    assert all(check["passed"] is False for check in report["checks"])

    exit_code = verify.main(
        [
            "--work-dir",
            str(tmp_path / "work"),
            "--output-dir",
            str(tmp_path / "output"),
            "--no-require-network-none",
            "--no-require-read-only-rootfs",
        ]
    )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "FAIL"
    assert payload["environment"]["python"]


def test_run_all_checks_and_main_pass(
    verify: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_all_checks(verify, monkeypatch, passed=True)
    json_out = tmp_path / "reports" / "h_t10.json"

    exit_code = verify.main(
        [
            "--work-dir",
            str(tmp_path / "work"),
            "--output-dir",
            str(tmp_path / "output"),
            "--json-out",
            str(json_out),
        ]
    )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"
    assert payload["all_passed"] is True
    assert json_out.is_file()
    assert json.loads(json_out.read_text(encoding="utf-8"))["all_passed"] is True


# ------------------------------------------------------------ Dockerfile
def test_dockerfile_contract() -> None:
    text = DOCKERFILE_PATH.read_text(encoding="utf-8")

    users = [
        line.strip()
        for line in text.splitlines()
        if line.strip().upper().startswith("USER ")
    ]
    assert users, "Dockerfile must drop privileges"
    assert users[-1].split(None, 1)[1].strip() == "scribe"

    assert ".[heic,privacy,docs]" in text
    assert "VIDEO_SCRIBE_BROWSER=/usr/bin/chromium" in text

    lowered = text.lower()
    assert "fitz" not in lowered
    assert "pymupdf" not in lowered


# ------------------------------------------------------------------- CI
def _load_workflow() -> dict[str, Any]:
    return yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))


def _find_step(job: dict[str, Any], needle: str) -> dict[str, Any]:
    for step in job["steps"]:
        if needle.lower() in str(step.get("name", "")).lower():
            return step
    raise AssertionError(f"no step matching {needle!r} in job {job.get('name')!r}")


def test_ci_has_h_t10_docker_offline_job() -> None:
    workflow = _load_workflow()
    jobs = workflow["jobs"]
    assert "docker-offline-h-t10" in jobs

    job = jobs["docker-offline-h-t10"]
    assert job["runs-on"] == "ubuntu-latest"
    assert "H-T10" in job["name"]
    assert "--network=none" in job["name"]

    uses = [str(step.get("uses", "")) for step in job["steps"]]
    assert any(item.startswith("actions/checkout@") for item in uses)

    scripts = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "docker build" in scripts
    assert "docker run" in scripts
    assert "--network=none" in scripts
    assert "--read-only" in scripts
    assert "set -o pipefail" in scripts
    assert "python /opt/h_t10_verify.py" in scripts
    assert "tee h_t10_report.json" in scripts

    upload = next(
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == "h-t10-docker-offline-report"
    assert upload["with"]["path"] == "h_t10_report.json"


def test_ci_has_h_t11_windows_symlink_gate() -> None:
    workflow = _load_workflow()
    test_job = workflow["jobs"]["test"]
    assert "windows-latest" in test_job["strategy"]["matrix"]["os"]

    step = _find_step(test_job, "H-T11")
    assert step["if"] == "runner.os == 'Windows'"
    assert step["shell"] == "pwsh"

    run = str(step["run"])
    assert "os.symlink" in run
    assert "VIDEO_SCRIBE_REQUIRE_WINDOWS_SYMLINKS" in run
    assert "VIDEO_SCRIBE_NO_STUDIO_FALLBACK" in run
    assert "tests/adversarial/test_privacy_windows_symlinks.py" in run
    assert "tests/adversarial/test_privacy_windows_junctions.py" in run
    assert "-rs" in run
    assert "$LASTEXITCODE" in run


def test_ci_pytest_step_reports_skips() -> None:
    workflow = _load_workflow()
    test_job = workflow["jobs"]["test"]
    step = _find_step(test_job, "Test")
    run = str(step["run"])

    assert "uv run pytest tests/unit tests/adversarial tests/integration" in run
    assert "-rs" in run


def test_python_docx_fallback_strips_external_resources_in_privacy_mode(
    tmp_path: Path,
) -> None:
    import zipfile

    from video_scribe.export.docx import export_docx
    from video_scribe.schemas.document_ir import (
        BlockType,
        DocumentBlock,
        MergedDocument,
    )
    from video_scribe.schemas.export import ExportOptions

    doc = MergedDocument(
        job_id="docx_priv_fallback",
        source_video="synthetic.mp4",
        title="Doc ![title](https://example.invalid/title.png)",
        blocks=[
            DocumentBlock(
                block_id="b0",
                block_type=BlockType.HEADING,
                heading_level=2,
                text="Sec ![hdr](https://example.invalid/hdr.png)",
            ),
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.PARAGRAPH,
                text="See ![remote](https://example.invalid/p.png) now.",
            ),
            DocumentBlock(
                block_id="b2",
                block_type=BlockType.LIST,
                text="- Item ![img](https://example.invalid/list.png)",
            ),
            DocumentBlock(
                block_id="b3",
                block_type=BlockType.TABLE,
                text="",
                table_headers=["Col"],
                table_rows=[["![cell](https://example.invalid/cell.png)"]],
            ),
            DocumentBlock(
                block_id="b4",
                block_type=BlockType.CALLOUT,
                text='<img src="https://example.invalid/callout.png">',
            ),
            DocumentBlock(
                block_id="b5",
                block_type=BlockType.FOOTNOTE,
                text="Ref ![fn](https://example.invalid/fn.png)",
            ),
            DocumentBlock(
                block_id="b6",
                block_type=BlockType.FIGURE,
                text="Fig ![cap](https://example.invalid/cap.png)",
            ),
        ],
    )
    artifact = export_docx(
        doc,
        tmp_path / "out",
        ExportOptions(prefer_pandoc=False),
        include_toc=True,
        privacy_mode=True,
    )
    assert artifact.engine == "python-docx"
    with zipfile.ZipFile(artifact.path) as archive:
        xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
    assert "example.invalid" not in xml
    assert xml.count("[blocked external resource]") >= 8
    assert any("blocked 8 external resource" in w for w in artifact.warnings)
