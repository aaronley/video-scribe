"""Phase 14 Stage 1 quick wins: Studio discovery, static guards, 10x hardening."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest
from PIL import Image

from video_scribe.config import (
    PROVIDER_PRESETS,
    IngestConfig,
    RecognitionConfig,
    discover_studio_config_dir,
    load_config,
    load_studio_recognition_defaults,
    parse_studio_env_key,
    read_studio_pointer,
    write_studio_pointer,
)
from video_scribe.export import mermaid_render as mermaid_module
from video_scribe.export import pdf as pdf_module
from video_scribe.export.mermaid_render import (
    MERMAID_CHUNK_SIZE,
    MermaidRenderItem,
    MermaidRenderOutput,
    materialize_mermaid_assets,
    render_mermaid_batch,
)
from video_scribe.export.pdf import _compute_pdf_timeout_sec, export_pdf
from video_scribe.ingest.images import _atomic_save_image, ingest_image_sequence
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    FigureType,
    MergedDocument,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.schemas.video import MotionMode, VideoMeta
from video_scribe.state.store import JobStore
from video_scribe.web import settings_store as settings_store_module
from video_scribe.web.settings_store import StudioSettingsStore, _infer_preset_from_config

REPO_ROOT = Path(__file__).resolve().parents[2]
QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MERMAID_CODE = "flowchart TD\n  A[In] --> B[Out]"
SVG_TEXT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 5" '
    'width="10" height="5"><rect width="10" height="5" fill="#fff"/></svg>'
)


# --------------------------------------------------------------------- helpers


def _write_studio_config(
    config_dir: Path,
    *,
    provider: str = "openai_compatible",
    base_url: str = QWEN_BASE_URL,
    model: str = "qwen-vl-max",
    api_key: str | None = "sk-studio-secret",
    key_cleared: bool = False,
) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "vlm": {
            "group": "cloud",
            "preset": "qwen",
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "key_cleared": key_cleared,
        }
    }
    (config_dir / "studio_settings.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    if api_key is not None:
        (config_dir / "studio.env").write_text(
            f"VIDEO_SCRIBE_VLM_API_KEY={json.dumps(api_key)}\n", encoding="utf-8"
        )
    return config_dir


def _solid_png(path: Path, color: tuple[int, int, int] = (20, 40, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), color).save(path, format="PNG")
    return path


def _make_meta(source: Path) -> VideoMeta:
    return VideoMeta(
        path=str(source),
        duration_sec=0.0,
        width=64,
        height=48,
        fps=1.0,
        avg_fps=1.0,
        codec="image_sequence",
    )


def _png_bytes(size: tuple[int, int] = (32, 16)) -> bytes:
    from io import BytesIO

    buffer = BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def _mermaid_doc(tmp_path: Path) -> MergedDocument:
    return MergedDocument(
        job_id="phase14",
        title="Phase 14",
        source_video=str(tmp_path / "video.mp4"),
        blocks=[
            DocumentBlock(
                block_id="b1",
                block_type=BlockType.FIGURE,
                text="架构图",
                figure_type=FigureType.FLOWCHART,
                mermaid_code=MERMAID_CODE,
            )
        ],
    )


@pytest.fixture
def isolated_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Clear host VIDEO_SCRIBE_* state and run from an empty temporary cwd."""
    for name in list(os.environ):
        if name.startswith("VIDEO_SCRIBE_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    return workdir


# --------------------------------------------------------------------- QW-1


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("VIDEO_SCRIBE_VLM_API_KEY=plain-key\n", "plain-key"),
        ("VIDEO_SCRIBE_VLM_API_KEY='single-quoted'\n", "single-quoted"),
        ('VIDEO_SCRIBE_VLM_API_KEY="json\\"quoted"\n', 'json"quoted'),
    ],
)
def test_parse_studio_env_key_variants(
    tmp_path: Path, content: str, expected: str
) -> None:
    env_path = tmp_path / "studio.env"
    env_path.write_text(content, encoding="utf-8")
    assert parse_studio_env_key(env_path) == expected


def test_parse_studio_env_key_missing_and_custom_key(tmp_path: Path) -> None:
    assert parse_studio_env_key(tmp_path / "missing.env") == ""
    env_path = tmp_path / "studio.env"
    env_path.write_text("# comment\nOTHER=value\n", encoding="utf-8")
    assert parse_studio_env_key(env_path) == ""
    assert parse_studio_env_key(env_path, "OTHER") == "value"


def test_studio_pointer_roundtrip_contains_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = tmp_path / "pointer" / "studio_pointer.json"
    monkeypatch.setenv("VIDEO_SCRIBE_STUDIO_POINTER_PATH", str(pointer))
    target = tmp_path / "studio_cfg"
    target.mkdir()

    write_studio_pointer(target)

    assert read_studio_pointer() == target.resolve()
    text = pointer.read_text(encoding="utf-8")
    raw = json.loads(text)
    assert set(raw) == {"config_dir", "updated_at"}
    assert "api_key" not in raw and "VIDEO_SCRIBE_VLM_API_KEY" not in text

    pointer.write_text("{not json", encoding="utf-8")
    assert read_studio_pointer() is None

    pointer.write_text(
        json.dumps({"config_dir": str(tmp_path / "gone")}), encoding="utf-8"
    )
    assert read_studio_pointer() is None


def test_discover_explicit_dir_even_when_fallback_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    studio_dir = _write_studio_config(tmp_path / "studio")
    assert discover_studio_config_dir(studio_config_dir=studio_dir) == studio_dir


def test_discover_uses_env_config_dir_before_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", raising=False)
    env_dir = _write_studio_config(tmp_path / "env_config")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "studio_settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("VIDEO_SCRIBE_CONFIG_DIR", str(env_dir))

    assert discover_studio_config_dir() == env_dir


def test_discover_uses_pointer_when_fallback_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", raising=False)
    monkeypatch.delenv("VIDEO_SCRIBE_CONFIG_DIR", raising=False)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    pointer = tmp_path / "pointer.json"
    monkeypatch.setenv("VIDEO_SCRIBE_STUDIO_POINTER_PATH", str(pointer))
    studio_dir = _write_studio_config(tmp_path / "pointer_target")
    write_studio_pointer(studio_dir)

    assert discover_studio_config_dir() == studio_dir


def test_discover_name_disabled_ignores_pointer_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    monkeypatch.setenv("VIDEO_SCRIBE_STUDIO_POINTER_PATH", str(tmp_path / "p.json"))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "studio.env").write_text("VIDEO_SCRIBE_VLM_API_KEY=x\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    write_studio_pointer(cwd)

    assert discover_studio_config_dir() is None


def test_load_studio_recognition_defaults_valid_and_cleared(tmp_path: Path) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")
    defaults = load_studio_recognition_defaults(studio_dir)
    assert defaults == {
        "provider": "openai_compatible",
        "base_url": QWEN_BASE_URL,
        "model": "qwen-vl-max",
        "api_key": "sk-studio-secret",
    }

    cleared = _write_studio_config(tmp_path / "cleared", key_cleared=True)
    assert "api_key" not in load_studio_recognition_defaults(cleared)


def test_load_studio_recognition_defaults_ignores_corrupt_and_invalid(
    tmp_path: Path,
) -> None:
    studio_dir = tmp_path / "corrupt"
    studio_dir.mkdir()
    (studio_dir / "studio_settings.json").write_text("{bad", encoding="utf-8")
    (studio_dir / "studio.env").write_text(
        "VIDEO_SCRIBE_VLM_API_KEY=env-only\n", encoding="utf-8"
    )
    defaults = load_studio_recognition_defaults(studio_dir)
    assert defaults == {"api_key": "env-only"}

    invalid = tmp_path / "invalid"
    invalid.mkdir()
    (invalid / "studio_settings.json").write_text(
        json.dumps(
            {"vlm": {"provider": "bogus", "base_url": "  ", "model": ""}}
        ),
        encoding="utf-8",
    )
    assert load_studio_recognition_defaults(invalid) == {}


def test_load_config_applies_studio_defaults(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")

    config = load_config(studio_config_dir=studio_dir)

    assert config.recognition.provider == "openai_compatible"
    assert config.recognition.base_url == QWEN_BASE_URL
    assert config.recognition.model == "qwen-vl-max"
    assert config.recognition.api_key == "sk-studio-secret"


def test_load_config_env_beats_studio(
    isolated_cwd: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")
    monkeypatch.setenv("VIDEO_SCRIBE_VLM_MODEL", "env-model")

    config = load_config(studio_config_dir=studio_dir)

    assert config.recognition.model == "env-model"


def test_load_config_user_yaml_beats_studio(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")
    user_yaml = tmp_path / "user.yaml"
    user_yaml.write_text("recognition:\n  model: user-model\n", encoding="utf-8")

    config = load_config(user_yaml, studio_config_dir=studio_dir)

    assert config.recognition.model == "user-model"
    assert config.recognition.base_url == QWEN_BASE_URL


def test_load_config_cli_overrides_win(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")

    config = load_config(
        studio_config_dir=studio_dir,
        recognition_overrides={"model": "cli-model", "api_key": "sk-cli"},
    )

    assert config.recognition.model == "cli-model"
    assert config.recognition.api_key == "sk-cli"


def test_load_config_provider_switch_never_borrows_studio_endpoint(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")

    config = load_config(
        studio_config_dir=studio_dir, recognition_overrides={"provider": "ollama"}
    )

    assert config.recognition.provider == "ollama"
    assert config.recognition.base_url == PROVIDER_PRESETS["ollama"]["base_url"]
    assert config.recognition.model == PROVIDER_PRESETS["ollama"]["model"]
    assert config.recognition.api_key == ""


def test_load_config_does_not_leak_key_to_switched_endpoint(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    studio_dir = _write_studio_config(tmp_path / "studio")

    config = load_config(
        studio_config_dir=studio_dir,
        recognition_overrides={"base_url": "https://api.example.com/v1"},
    )

    assert config.recognition.base_url == "https://api.example.com/v1"
    assert config.recognition.api_key == ""


def test_cli_load_config_forwards_studio_config_dir(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    from video_scribe.cli import _load_config

    studio_dir = _write_studio_config(tmp_path / "studio")
    config = _load_config(None, studio_config_dir=studio_dir)

    assert config.recognition.model == "qwen-vl-max"
    assert config.recognition.api_key == "sk-studio-secret"


def test_mcp_redacts_studio_env_key(
    isolated_cwd: Path, tmp_path: Path
) -> None:
    from video_scribe.mcp.server import VideoScribeMCPServer

    studio_dir = _write_studio_config(tmp_path / "studio")
    config = load_config(studio_config_dir=studio_dir)
    assert config.recognition.api_key == "sk-studio-secret"

    server = VideoScribeMCPServer(
        config=config,
        work_root=tmp_path / "work",
        output_root=tmp_path / "out",
    )
    assert "sk-studio-secret" in server._known_secrets()
    assert "sk-studio-secret" not in server._redact("key=sk-studio-secret")


def test_infer_preset_covers_all_cloud_presets() -> None:
    for preset in settings_store_module.STUDIO_PRESETS:
        if preset.get("group") != "cloud" or not preset.get("base_url"):
            continue
        rec = RecognitionConfig(
            provider="openai_compatible", base_url=str(preset["base_url"])
        )
        assert _infer_preset_from_config(rec) == ("cloud", preset["id"])


def test_pointer_publish_respects_host_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(
        settings_store_module, "write_studio_pointer", lambda path: calls.append(path)
    )
    monkeypatch.setenv("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    monkeypatch.delenv("VIDEO_SCRIBE_STUDIO_POINTER_PATH", raising=False)
    store = StudioSettingsStore(config_dir=tmp_path / "cfg")

    store.save_storage(tmp_path / "work", tmp_path / "out")
    assert calls == []

    monkeypatch.setenv(
        "VIDEO_SCRIBE_STUDIO_POINTER_PATH", str(tmp_path / "pointer.json")
    )
    store.save_storage(tmp_path / "work2", tmp_path / "out2")
    store.save_vlm(preset="qwen", model="qwen-vl-max", api_key="sk-new")
    assert calls == [tmp_path / "cfg", tmp_path / "cfg"]


# --------------------------------------------------------------------- QW-2

_SPEC_REQUIRED_MODULES = (
    "video_scribe.web.settings_store",
    "video_scribe.export.pdf",
    "video_scribe.export.knowledge_base",
    "video_scribe.export.mermaid_render",
    "video_scribe.export.review_server",
    "video_scribe.mcp.installer",
)


def test_pyinstaller_spec_hiddenimports_are_complete_and_importable() -> None:
    spec_text = (REPO_ROOT / "packaging" / "video_scribe_studio.spec").read_text(
        encoding="utf-8"
    )
    for module in _SPEC_REQUIRED_MODULES:
        assert f'"{module}"' in spec_text

    hidden_block = re.search(
        r"hiddenimports=\[(.*?)\]", spec_text, re.DOTALL
    )
    assert hidden_block is not None
    entries = re.findall(r'"([^"]+)"', hidden_block.group(1))
    video_scribe_entries = [e for e in entries if e.startswith("video_scribe.")]
    assert set(_SPEC_REQUIRED_MODULES) <= set(video_scribe_entries)
    for module in video_scribe_entries:
        importlib.import_module(module)


_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCRIPT_RE = re.compile(
    r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


def _inline_js_blocks(html: str) -> list[str]:
    cleaned = _COMMENT_RE.sub("", html)
    blocks: list[str] = []
    for match in _SCRIPT_RE.finditer(cleaned):
        attrs = match.group("attrs").lower()
        if "src=" in attrs or "application/json" in attrs:
            continue
        body = _PLACEHOLDER_RE.sub("_VS_PLACEHOLDER_", match.group("body"))
        blocks.append(body)
    return blocks


@pytest.mark.parametrize(
    "rel_path",
    [
        "src/video_scribe/web/templates/studio.html",
        "src/video_scribe/export/templates/inspection_report.html",
    ],
)
def test_inline_scripts_are_valid_javascript(
    rel_path: str, tmp_path: Path
) -> None:
    html = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    cleaned = _COMMENT_RE.sub("", html)
    assert len(re.findall(r"<script\b", cleaned, re.IGNORECASE)) == len(
        re.findall(r"</script\s*>", cleaned, re.IGNORECASE)
    )

    blocks = _inline_js_blocks(html)
    assert blocks, "expected at least one inline script block"
    node = shutil.which("node")
    for index, body in enumerate(blocks):
        assert "</script" not in body.lower()
        js_path = tmp_path / f"{Path(rel_path).stem}_{index}.js"
        js_path.write_text(body, encoding="utf-8")
        if node:
            completed = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert completed.returncode == 0, completed.stderr
            assert completed.stderr.strip() == ""


# --------------------------------------------------------------------- QW-3


def test_photo_and_video_keyframe_formats_are_independent() -> None:
    ingest = IngestConfig()
    assert ingest.photo_keyframe_format == "webp"
    assert ingest.keyframe_format == "png"
    yaml_text = (REPO_ROOT / "config" / "default.yaml").read_text(encoding="utf-8")
    assert re.search(r'^\s+photo_keyframe_format:\s*"webp".*$', yaml_text, re.MULTILINE)


@pytest.mark.parametrize(
    ("fmt", "pil_format"),
    [("png", "PNG"), ("jpg", "JPEG"), ("webp", "WEBP")],
)
def test_atomic_save_image_formats(tmp_path: Path, fmt: str, pil_format: str) -> None:
    dest = tmp_path / f"shot.{fmt}"
    _atomic_save_image(Image.new("RGBA", (24, 16), (10, 20, 30, 128)), dest, fmt)

    assert dest.is_file()
    with Image.open(dest) as opened:
        assert opened.format == pil_format
    assert not [p for p in tmp_path.iterdir() if ".tmp" in p.name]


def test_atomic_save_image_rejects_unknown_format(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _atomic_save_image(Image.new("RGB", (8, 8)), tmp_path / "x.gif", "gif")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("fmt", ["png", "jpg", "webp"])
def test_ingest_batches_sqlite_writes_and_uses_photo_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    sources = [
        _solid_png(tmp_path / "photos" / f"{idx}.png", (idx * 10, 20, 30))
        for idx in range(5)
    ]
    work_dir = tmp_path / "work"
    store = JobStore(work_dir)

    batch_sizes: list[int] = []
    original_upsert_many = store.upsert_keyframes

    def _counting_upsert(records):  # noqa: ANN001
        materialized = list(records)
        batch_sizes.append(len(materialized))
        original_upsert_many(materialized)

    monkeypatch.setattr(store, "upsert_keyframes", _counting_upsert)
    monkeypatch.setattr(
        store,
        "upsert_keyframe",
        lambda record: pytest.fail("per-row upsert_keyframe must not be called"),
    )

    result = ingest_image_sequence(
        sources,
        work_dir,
        store,
        meta=_make_meta(sources[0]),
        requested_mode=MotionMode.PAGE_FLIP,
        keyframe_format=fmt,
        db_batch_size=2,
    )

    assert len(result.keyframes) == 5
    assert batch_sizes == [2, 2, 1]
    assert all(Path(kf.image_path).suffix == f".{fmt}" for kf in result.keyframes)
    assert len(store.load_keyframes()) == 5
    leftovers = [
        p for p in (work_dir / "keyframes").iterdir() if ".tmp" in p.name
    ]
    assert leftovers == []


def test_ingest_rejects_invalid_format_and_batch_size(tmp_path: Path) -> None:
    source = _solid_png(tmp_path / "one.png")
    store = JobStore(tmp_path / "work")
    meta = _make_meta(source)

    with pytest.raises(ValueError):
        ingest_image_sequence(
            [source], tmp_path / "work", store, meta=meta, keyframe_format="gif"  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        ingest_image_sequence(
            [source], tmp_path / "work", store, meta=meta, db_batch_size=0
        )


class _Completed:
    returncode = 0
    stdout = ""
    stderr = ""


def test_mermaid_chunking_and_output_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = tmp_path / "mermaid.min.js"
    vendor.write_text("// stub", encoding="utf-8")
    browser = tmp_path / "browser.exe"
    browser.write_bytes(b"stub")
    monkeypatch.setattr(mermaid_module, "MERMAID_VENDOR_PATH", vendor)
    monkeypatch.setattr(
        mermaid_module, "find_headless_browser", lambda: (browser, None)
    )

    commands: list[list[str]] = []

    def _fake_run(command, *args, **kwargs):  # noqa: ANN001
        commands.append(list(command))
        return _Completed()

    monkeypatch.setattr(mermaid_module.subprocess, "run", _fake_run)

    items = [
        MermaidRenderItem(index, f"b{index}", MERMAID_CODE, f"fig_{index}")
        for index in range(5)
    ]
    temp_root = tmp_path / "render_root"

    results = render_mermaid_batch(items, chunk_size=2, temp_root=temp_root)

    assert set(results) == {0, 1, 2, 3, 4}
    assert len(commands) == 3
    assert temp_root.is_dir()
    assert list(temp_root.iterdir()) == []
    for command in commands:
        harness = Path(url2pathname(urlparse(command[-1]).path))
        assert harness.parent.parent == temp_root.resolve()


def test_mermaid_default_chunk_size_is_16() -> None:
    assert MERMAID_CHUNK_SIZE == 16


def test_materialize_default_renderer_passes_output_as_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = _mermaid_doc(tmp_path)
    output = tmp_path / "out"
    captured: dict[str, object] = {}

    def _fake_batch(items, **kwargs):  # noqa: ANN001
        captured["items"] = list(items)
        captured["kwargs"] = kwargs
        return {
            item.block_index: MermaidRenderOutput(
                block_index=item.block_index,
                ok=True,
                png_bytes=_png_bytes(),
                svg_text=SVG_TEXT,
                width=32,
                height=16,
            )
            for item in items
        }

    monkeypatch.setattr(mermaid_module, "render_mermaid_batch", _fake_batch)

    png_map, svg_map = materialize_mermaid_assets(
        doc, output, write_png=True, write_svg=False
    )

    assert captured["kwargs"] == {"temp_root": output}
    assert svg_map == {}
    assert png_map and (output / png_map[0]).is_file()


def test_materialize_custom_renderer_gets_single_positional_arg(
    tmp_path: Path,
) -> None:
    doc = _mermaid_doc(tmp_path)
    received: list[int] = []

    def _renderer(*args, **kwargs):  # noqa: ANN001
        assert len(args) == 1
        assert kwargs == {}
        received.append(len(list(args[0])))
        return {
            0: MermaidRenderOutput(
                block_index=0,
                ok=True,
                png_bytes=_png_bytes(),
                svg_text=SVG_TEXT,
                width=32,
                height=16,
            )
        }

    materialize_mermaid_assets(
        doc, tmp_path / "out", write_png=True, write_svg=False, renderer=_renderer
    )
    assert received == [1]


def test_pdf_timeout_formula() -> None:
    assert _compute_pdf_timeout_sec(0) == 60.0
    assert _compute_pdf_timeout_sec(1_500_000) == 145.0
    assert _compute_pdf_timeout_sec(10_000_000) == 300.0
    assert _compute_pdf_timeout_sec(1_500_000, base_timeout_sec=200.0) == 200.0


def _patch_pdf_render(
    monkeypatch: pytest.MonkeyPatch, html: str
) -> None:
    monkeypatch.setattr(
        pdf_module,
        "_render_print_html_internal",
        lambda *args, **kwargs: (html, 0, []),
    )
    monkeypatch.setattr(
        pdf_module.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd="browser", timeout=1)
        ),
    )


def test_export_pdf_honors_explicit_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = tmp_path / "browser.exe"
    browser.write_bytes(b"stub")
    _patch_pdf_render(monkeypatch, "<html></html>")

    with pytest.raises(RuntimeError, match="137.6s"):
        export_pdf(
            _mermaid_doc(tmp_path),
            tmp_path / "out",
            ExportOptions(),
            browser_executable=str(browser),
            timeout_sec=137.6,
        )


def test_export_pdf_scales_timeout_with_html_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = tmp_path / "browser.exe"
    browser.write_bytes(b"stub")
    _patch_pdf_render(monkeypatch, "x" * 1_500_000)

    with pytest.raises(RuntimeError, match="145s"):
        export_pdf(
            _mermaid_doc(tmp_path),
            tmp_path / "out",
            ExportOptions(),
            browser_executable=str(browser),
        )


def test_export_pdf_respects_monkeypatched_module_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = tmp_path / "browser.exe"
    browser.write_bytes(b"stub")
    monkeypatch.setattr(pdf_module, "_PDF_TIMEOUT_SEC", 222.0)
    _patch_pdf_render(monkeypatch, "<html></html>")

    with pytest.raises(RuntimeError, match="222s"):
        export_pdf(
            _mermaid_doc(tmp_path),
            tmp_path / "out",
            ExportOptions(),
            browser_executable=str(browser),
        )


@pytest.mark.parametrize("bad_timeout", [0.0, -5.0, float("nan"), float("inf")])
def test_export_pdf_rejects_invalid_timeout(tmp_path: Path, bad_timeout: float) -> None:
    browser = tmp_path / "browser.exe"
    browser.write_bytes(b"stub")
    with pytest.raises(ValueError, match="finite positive"):
        export_pdf(
            _mermaid_doc(tmp_path),
            tmp_path / "out",
            ExportOptions(),
            browser_executable=str(browser),
            timeout_sec=bad_timeout,
        )


def test_bom_studio_env_and_settings_parsed(tmp_path: Path) -> None:
    studio_dir = tmp_path / "studio_bom"
    studio_dir.mkdir()
    (studio_dir / "studio_settings.json").write_bytes(
        b'\xef\xbb\xbf{"vlm":{"provider":"openai_compatible","base_url":"https://bom.example/v1","model":"bom-vl"}}'
    )
    (studio_dir / "studio.env").write_bytes(
        b'\xef\xbb\xbfVIDEO_SCRIBE_VLM_API_KEY="sk-bom-secret-1234"\n'
    )
    cfg = load_config(studio_config_dir=studio_dir)
    assert cfg.recognition.base_url == "https://bom.example/v1"
    assert cfg.recognition.model == "bom-vl"
    assert cfg.recognition.api_key == "sk-bom-secret-1234"


def test_mcp_base_url_override_drops_inherited_api_key(tmp_path: Path) -> None:
    from video_scribe.mcp.server import VideoScribeMCPServer

    studio_dir = tmp_path / "studio_mcp"
    studio_dir.mkdir()
    (studio_dir / "studio_settings.json").write_text(
        json.dumps(
            {
                "vlm": {
                    "provider": "openai_compatible",
                    "base_url": "https://primary.example/v1",
                    "model": "vl-1",
                }
            }
        ),
        encoding="utf-8",
    )
    (studio_dir / "studio.env").write_text(
        'VIDEO_SCRIBE_VLM_API_KEY="sk-primary-secret"\n',
        encoding="utf-8",
    )
    cfg = load_config(studio_config_dir=studio_dir)
    server = VideoScribeMCPServer(
        config=cfg,
        work_root=tmp_path / "work",
        output_root=tmp_path / "output",
    )
    same_host_cfg = server._build_job_config(base_url="https://primary.example/v1/")
    assert same_host_cfg.recognition.api_key == "sk-primary-secret"
    foreign_host_cfg = server._build_job_config(base_url="https://evil.example/v1")
    assert foreign_host_cfg.recognition.api_key == ""
