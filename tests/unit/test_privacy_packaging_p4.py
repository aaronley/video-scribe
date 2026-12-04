"""P4 packaging, Dockerfile, and PR-020 release-documentation guardrails."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = REPO_ROOT / "packaging" / "video_scribe_studio.spec"
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
SRC_ROOT = REPO_ROOT / "src"


def _discover_privacy_modules() -> list[str]:
    privacy_dir = SRC_ROOT / "video_scribe" / "privacy"
    modules: list[str] = []
    for py_file in sorted(privacy_dir.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules.append(".".join(parts))
    return sorted(set(modules))


def test_pyinstaller_spec_covers_every_privacy_module_and_default_policy() -> None:
    spec_text = SPEC_PATH.read_text(encoding="utf-8")
    required_modules = _discover_privacy_modules() + [
        "video_scribe.schemas.privacy",
        "video_scribe.cli_privacy",
        "video_scribe.export.privacy_export",
        "video_scribe.export.report_privacy",
        "video_scribe.web.routes_privacy",
        "video_scribe.web.privacy_views",
        "video_scribe.web.privacy_review_helpers",
        "video_scribe.web.privacy_governance_views",
    ]
    missing = [mod for mod in required_modules if f'"{mod}"' not in spec_text]
    assert not missing, f"Missing privacy modules in video_scribe_studio.spec: {missing}"
    assert '"../config/privacy_default.yaml"' in spec_text


def test_dockerfile_bundles_privacy_and_docs_extras_without_agpl() -> None:
    dockerfile_text = DOCKERFILE_PATH.read_text(encoding="utf-8")
    lowered = dockerfile_text.lower()
    assert "privacy" in lowered
    assert "docs" in lowered
    assert "pymupdf" not in lowered
    assert "fitz" not in lowered
    assert "COPY config/ ./config/" in dockerfile_text
    assert "USER scribe" in dockerfile_text


def test_readme_documents_privacy_shield_and_pr020_limitations() -> None:
    en_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    zh_text = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

    for snippet in (
        "Privacy Shield",
        "--privacy-mode",
        "--watermark-attenuation",
        "--network=none",
        "PR-020",
        "cannot guarantee absolute anonymization",
        "implicit",
    ):
        assert snippet.lower() in en_text.lower(), f"README.md missing {snippet!r}"

    for snippet in (
        "Privacy Shield",
        "--privacy-mode",
        "--watermark-attenuation",
        "--network=none",
        "PR-020",
        "绝对匿名",
        "隐式",
    ):
        assert snippet in zh_text, f"README.zh-CN.md missing {snippet!r}"
