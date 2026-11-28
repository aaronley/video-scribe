"""Adversarial tests for the Phase 3 offline interactive inspection report."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pytest
from PIL import Image

from video_scribe.export.report import _quote_segment, export_inspection_report
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import StitchDecision, StitchDecisionKind
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord

_DATA_RE = re.compile(
    r'<script id="vs-report-data" type="application/json">(.*?)</script>',
    re.DOTALL,
)
_DATA_TAG_PREFIX = '<script id="vs-report-data" type="application/json">'
_HOOK_LINE = 'const HOOK_TOKEN = "/*__REPORT_DATA_JSON__*/";'

XSS_PAYLOADS = [
    "</script><script>alert(1)</script>",
    "<!--<script>alert(2)</script>-->",
    "<img src=x onerror=alert(3)>",
    "javascript:alert(4)",
    "line\u2028separator\u2029para",
]


def _payload_from(html: str) -> tuple[str, dict[str, object]]:
    match = _DATA_RE.search(html)
    assert match is not None, "report data tag missing"
    raw = match.group(1)
    return raw, json.loads(raw)


def _keyframe(index: int, image_path: Path, timestamp: float) -> KeyframeRecord:
    return KeyframeRecord(
        frame_id=f"kf_{index:05d}",
        seq_index=index,
        timestamp_sec=timestamp,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(image_path),
        width=64,
        height=36,
    )


def _write_png(path: Path, size: tuple[int, int] = (64, 36)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (250, 250, 250)).save(path)


def _hostile_document() -> MergedDocument:
    title = XSS_PAYLOADS[0]
    blocks = [
        DocumentBlock(
            block_id="b_heading",
            block_type=BlockType.HEADING,
            text=XSS_PAYLOADS[1],
            provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
        ),
        DocumentBlock(
            block_id="b_para",
            block_type=BlockType.PARAGRAPH,
            text=XSS_PAYLOADS[2] + "\n" + XSS_PAYLOADS[4],
            provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
        ),
        DocumentBlock(
            block_id="b_code",
            block_type=BlockType.CODE,
            text=XSS_PAYLOADS[2],
            code_language="html",
            provenance=ProvenanceRef(frame_ids=["kf_00001"], batch_id="batch_0001"),
        ),
        DocumentBlock(
            block_id="b_figure",
            block_type=BlockType.FIGURE,
            text=XSS_PAYLOADS[0],
            figure_asset_path=f"assets/{XSS_PAYLOADS[0]}.png",
            mermaid_code=XSS_PAYLOADS[3],
            provenance=ProvenanceRef(frame_ids=["kf_00001"], batch_id="batch_0001"),
        ),
    ]
    return MergedDocument(
        job_id="job_xss",
        title=title,
        source_video=XSS_PAYLOADS[0],
        blocks=blocks,
        total_batches=2,
        warnings=[XSS_PAYLOADS[3], XSS_PAYLOADS[4]],
    )


def _export(tmp_path: Path, doc: MergedDocument, keyframes: list[KeyframeRecord]) -> tuple:
    artifact = export_inspection_report(
        doc,
        tmp_path / "output",
        keyframes=keyframes,
        stitch_decisions=[
            StitchDecision(
                left_batch_id="batch_0000",
                right_batch_id="batch_0001",
                kind=StitchDecisionKind.HEALED_SPLIT,
                merged_boundary_block=True,
                dropped_right_blocks=1,
                detail=XSS_PAYLOADS[2],
            )
        ],
        embed_keyframes=False,
    )
    html = artifact.path.read_text(encoding="utf-8")
    return artifact, html


def test_xss_and_script_breakout_payloads_are_contained(tmp_path: Path) -> None:
    doc = _hostile_document()
    keyframes = [
        _keyframe(0, tmp_path / f"missing/{XSS_PAYLOADS[1]}.png", 0.0),
        _keyframe(1, tmp_path / "kf_00001.png", 4.0),
    ]
    _write_png(Path(keyframes[1].image_path))

    artifact, html = _export(tmp_path, doc, keyframes)
    assert artifact.path.is_file()

    raw, payload = _payload_from(html)
    lowered = raw.lower()
    assert "</script" not in lowered
    assert "<!--" not in raw
    assert "\\u003c/" in raw
    assert "\\u003c!--" in raw
    assert "\\u2028" in raw
    assert "\\u2029" in raw

    # Payload survives the JSON round-trip with its text intact.
    assert payload["schema_version"] == "1.0"
    assert payload["job"]["title"] == XSS_PAYLOADS[0]
    assert payload["job"]["source_video"] == XSS_PAYLOADS[0]
    blocks = {block["block_id"]: block for block in payload["blocks"]}
    assert blocks["b_para"]["text"] == XSS_PAYLOADS[2] + "\n" + XSS_PAYLOADS[4]
    assert blocks["b_code"]["text"] == XSS_PAYLOADS[2]
    assert blocks["b_figure"]["text"] == XSS_PAYLOADS[0]
    assert blocks["b_figure"]["mermaid_code"] == XSS_PAYLOADS[3]
    assert payload["seams"][0]["detail"] == XSS_PAYLOADS[2]
    assert XSS_PAYLOADS[3] in payload["warnings"]

    # The runtime never uses raw HTML-string APIs.
    assert "innerHTML" not in html
    assert "insertAdjacentHTML" not in html


def test_hook_token_in_javascript_is_not_clobbered(tmp_path: Path) -> None:
    doc = _hostile_document()
    _, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])
    assert _HOOK_LINE in html
    assert html.count(_HOOK_LINE) == 1
    assert html.count(_DATA_TAG_PREFIX) == 1
    assert (
        '<script id="vs-report-data" type="application/json">/*__REPORT_DATA_JSON__*/</script>'
        not in html
    )


def test_runtime_is_bilingual_and_has_no_html_string_apis(tmp_path: Path) -> None:
    doc = _hostile_document()
    _, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])

    # Safe DOM-only runtime: no raw HTML-string APIs and no dynamic code execution.
    assert "innerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert "eval" not in html
    assert _HOOK_LINE in html

    # Both complete dictionaries ship inside the template runtime.
    assert re.search(r"zh:\s*\{", html) is not None
    assert re.search(r"en:\s*\{", html) is not None
    assert 'titleSuffix: "Video-Scribe 抽检报告"' in html
    assert 'titleSuffix: "Video-Scribe Inspection"' in html
    assert 'searchPlaceholder: "搜索正文、块 ID、代码…"' in html
    assert 'searchPlaceholder: "Search text, id, code…"' in html
    assert 'exportLabel: "导出审阅 JSON"' in html
    assert 'exportLabel: "Export Review JSON"' in html


@pytest.mark.parametrize("locale", ["zh", "en"])
def test_rendered_html_lang_matches_locale(tmp_path: Path, locale: str) -> None:
    doc = _hostile_document()
    artifact = export_inspection_report(
        doc,
        tmp_path / f"output_{locale}",
        keyframes=[_keyframe(0, tmp_path / "kf_00000.png", 0.0)],
        locale=locale,
    )
    html = artifact.path.read_text(encoding="utf-8")
    expected = '<html lang="zh-CN">' if locale == "zh" else '<html lang="en">'
    assert expected in html
    _, payload = _payload_from(html)
    assert payload["locale"] == locale


def test_missing_and_corrupt_assets_degrade_gracefully(tmp_path: Path) -> None:
    doc = _hostile_document()
    missing = _keyframe(0, tmp_path / "nope" / "kf_00000.png", 0.0)
    corrupt_path = tmp_path / "kf_00001.png"
    corrupt_path.write_bytes(b"\x00not-a-png")
    corrupt = _keyframe(1, corrupt_path, 4.0)

    artifact, html = _export(tmp_path, doc, [missing, corrupt])
    assert artifact.keyframe_count == 2
    assert artifact.warnings
    _, payload = _payload_from(html)
    assert [frame["thumb_src"] for frame in payload["keyframes"]] == [None, None]
    figure = next(block for block in payload["blocks"] if block["block_id"] == "b_figure")
    assert figure["figure_asset_src"] is None
    assert any("Keyframe thumbnail unavailable" in warning for warning in artifact.warnings)
    assert any("Figure asset missing" in warning for warning in artifact.warnings)


def test_scale_500_blocks_60_keyframes_under_three_seconds(tmp_path: Path) -> None:
    keyframes = [
        _keyframe(index, tmp_path / "keyframes" / f"kf_{index:05d}.png", index * 1.5)
        for index in range(60)
    ]
    for keyframe in keyframes:
        _write_png(Path(keyframe.image_path), (64, 36))

    frame_ids = [keyframe.frame_id for keyframe in keyframes]
    blocks = [
        DocumentBlock(
            block_id=f"blk_{index:05d}",
            block_type=BlockType.PARAGRAPH,
            text=f"Paragraph {index} " + ("content " * 20),
            confidence=0.9 if index % 10 else 0.6,
            provenance=ProvenanceRef(
                frame_ids=[frame_ids[index % len(frame_ids)]],
                timestamp_start=float(index % 60),
                timestamp_end=float(index % 60),
                batch_id=f"batch_{index // 50:04d}",
            ),
        )
        for index in range(500)
    ]
    doc = MergedDocument(
        job_id="job_scale",
        title="Scale report",
        source_video="scale.mp4",
        blocks=blocks,
        total_batches=10,
        total_keyframes=60,
    )

    started = time.perf_counter()
    artifact = export_inspection_report(
        doc,
        tmp_path / "output",
        keyframes=keyframes,
        stitch_decisions=[],
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 3.0, f"report generation took {elapsed:.2f}s"
    assert artifact.keyframe_count == 60
    assert artifact.block_count == 500
    assert artifact.size_bytes > 0
    assert len(list((tmp_path / "output" / "report_thumbs").glob("*.jpg"))) == 60
    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert len(payload["blocks"]) == 500
    assert len(payload["keyframes"]) == 60


def test_report_has_no_external_script_or_link_urls(tmp_path: Path) -> None:
    doc = _hostile_document()
    _, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", html, re.IGNORECASE)
    assert not re.search(r"<link\b[^>]*\bhref\s*=", html, re.IGNORECASE)
    assert not re.search(r"(?:src|href)\s*=\s*['\"]https?://", html, re.IGNORECASE)
    assert "@import" not in html


# --------------------------------------------------------- P0-1 path traversal


def _figure_document(figure_asset_path: str) -> MergedDocument:
    return MergedDocument(
        job_id="job_figure",
        title="Figure document",
        source_video="figure.mp4",
        blocks=[
            DocumentBlock(
                block_id="b_fig",
                block_type=BlockType.FIGURE,
                text="caption",
                figure_asset_path=figure_asset_path,
                provenance=ProvenanceRef(frame_ids=["kf_00000"], batch_id="batch_0000"),
            )
        ],
        total_batches=1,
    )


def _frame(frame_id: str, image_path: Path, timestamp: float = 0.0) -> KeyframeRecord:
    return KeyframeRecord(
        frame_id=frame_id,
        seq_index=0,
        timestamp_sec=timestamp,
        trigger_kind=FrameTriggerKind.SCROLL_STRIDE,
        image_path=str(image_path),
        width=64,
        height=36,
    )


@pytest.mark.parametrize(
    "evil",
    [
        "../evil.html",
        "..\\evil.html",
        "nested/evil.html",
        "nested\\evil.html",
        ".",
        "..",
        "C:\\evil.html",
        "/tmp/evil.html",
    ],
)
def test_report_filename_traversal_is_rejected(tmp_path: Path, evil: str) -> None:
    doc = _hostile_document()
    output = tmp_path / "output"
    with pytest.raises(ValueError):
        export_inspection_report(doc, output, report_filename=evil)
    # Validation happens before any disk write.
    assert not output.exists()
    assert not (tmp_path / "evil.html").exists()


def test_report_filename_absolute_path_is_rejected(tmp_path: Path) -> None:
    doc = _hostile_document()
    output = tmp_path / "output"
    absolute = tmp_path / "evil.html"
    with pytest.raises(ValueError):
        export_inspection_report(doc, output, report_filename=str(absolute))
    assert not absolute.exists()
    assert not output.exists()


@pytest.mark.parametrize(
    "frame_id",
    [
        "../../escape",
        "..\\..\\escape",
        "sub/dir/escape",
        "C:\\escape",
        "..",
        "a\x00b",
    ],
)
def test_frame_id_traversal_never_escapes_thumbs(tmp_path: Path, frame_id: str) -> None:
    doc = _hostile_document()
    image = tmp_path / "src" / "keyframe.png"
    _write_png(image)
    output = tmp_path / "output"

    artifact = export_inspection_report(
        doc,
        output,
        keyframes=[_frame(frame_id, image)],
        stitch_decisions=[],
        embed_keyframes=False,
    )

    assert not (tmp_path / "escape.jpg").exists()
    assert not list((tmp_path / "output").parent.glob("escape*"))
    assert not list(output.rglob("escape.jpg"))
    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] is None
    assert any("unsafe keyframe id" in warning.lower() for warning in artifact.warnings)


# --------------------------------------------------- P0-2 arbitrary file read


@pytest.mark.parametrize("embed", [False, True])
@pytest.mark.parametrize(
    "raw",
    [
        "../secret.png",
        "../../secret.png",
        "assets/../../../secret.png",
        "..\\secret.png",
    ],
)
def test_relative_figure_traversal_never_leaks(
    tmp_path: Path, embed: bool, raw: str
) -> None:
    secret = tmp_path / "secret.png"
    _write_png(secret)
    output = tmp_path / f"output_{int(embed)}"

    artifact = export_inspection_report(
        _figure_document(raw),
        output,
        embed_keyframes=embed,
    )

    assert not list(output.rglob("secret.png"))
    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["blocks"][0]["figure_asset_src"] is None
    assert any(
        "Figure asset missing or rejected" in warning for warning in artifact.warnings
    )


@pytest.mark.parametrize("embed", [False, True])
def test_absolute_external_figure_never_leaks_or_embeds(
    tmp_path: Path, embed: bool
) -> None:
    secret = tmp_path / "outside" / "secret.png"
    _write_png(secret)
    trusted = tmp_path / "trusted_assets"
    trusted.mkdir()
    output = tmp_path / f"output_abs_{int(embed)}"

    artifact = export_inspection_report(
        _figure_document(str(secret)),
        output,
        source_assets_dir=trusted,
        embed_keyframes=embed,
    )

    assert not list(output.rglob("secret.png"))
    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["blocks"][0]["figure_asset_src"] is None
    assert "data:" not in artifact.path.read_text(encoding="utf-8").split(
        '"figure_asset_src"'
    )[1][:16]
    assert any("rejected" in warning for warning in artifact.warnings)


# ------------------------------------------------- P1-3 corrupt-image handling


@pytest.mark.parametrize("exc_type", [SyntaxError, EOFError, RuntimeError])
def test_pillow_errors_degrade_to_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    image = tmp_path / "keyframe.png"
    _write_png(image)
    output = tmp_path / "output"

    def boom(*_args: object, **_kwargs: object) -> None:
        raise exc_type("hostile image")

    monkeypatch.setattr(Image, "open", boom)
    artifact = export_inspection_report(
        _figure_document("missing.png"),
        output,
        keyframes=[_frame("kf_00000", image)],
    )

    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] is None
    assert any(
        "Keyframe thumbnail unavailable" in warning for warning in artifact.warnings
    )


def test_decompression_bomb_error_degrades_to_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "keyframe.png"
    _write_png(image)
    output = tmp_path / "output"

    def boom(*_args: object, **_kwargs: object) -> None:
        raise Image.DecompressionBombError("bomb")

    monkeypatch.setattr(Image, "open", boom)
    artifact = export_inspection_report(
        _figure_document("missing.png"),
        output,
        keyframes=[_frame("kf_00000", image)],
    )

    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] is None
    assert any(
        "Keyframe thumbnail unavailable" in warning for warning in artifact.warnings
    )


def test_truncated_png_bytes_degrade_to_none(tmp_path: Path) -> None:
    image = tmp_path / "keyframe.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    output = tmp_path / "output"

    artifact = export_inspection_report(
        _figure_document("missing.png"),
        output,
        keyframes=[_frame("kf_00000", image)],
    )

    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] is None
    assert any(
        "Keyframe thumbnail unavailable" in warning for warning in artifact.warnings
    )


# ------------------------------------------------- P2-4 URL-encoded asset URLs


def test_hash_filenames_are_percent_encoded_in_payload(tmp_path: Path) -> None:
    image = tmp_path / "src" / "keyframe.png"
    _write_png(image)
    assets = tmp_path / "assets_src"
    _write_png(assets / "fig#1.png", (40, 20))
    output = tmp_path / "output"

    artifact = export_inspection_report(
        _figure_document("assets/fig#1.png"),
        output,
        keyframes=[_frame("kf#000", image)],
        source_assets_dir=assets,
    )

    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] == "report_thumbs/kf%23000.jpg"
    assert payload["blocks"][0]["figure_asset_src"] == "assets/fig%231.png"
    assert (output / "report_thumbs" / "kf#000.jpg").is_file()
    assert (output / "assets" / "fig#1.png").is_file()


def test_quote_segment_encodes_url_delimiters() -> None:
    assert _quote_segment("a#b.png") == "a%23b.png"
    assert _quote_segment("a?b.png") == "a%3Fb.png"
    assert _quote_segment("a b.png") == "a%20b.png"
    assert _quote_segment("a%b.png") == "a%25b.png"


@pytest.mark.skipif(
    os.name == "nt", reason="Windows forbids '?' in file names on disk"
)
def test_question_mark_filenames_are_percent_encoded_in_payload(
    tmp_path: Path,
) -> None:
    image = tmp_path / "src" / "keyframe.png"
    _write_png(image)
    assets = tmp_path / "assets_src"
    _write_png(assets / "fig?1.png", (40, 20))
    output = tmp_path / "output"

    artifact = export_inspection_report(
        _figure_document("assets/fig?1.png"),
        output,
        keyframes=[_frame("kf?000", image)],
        source_assets_dir=assets,
    )

    _, payload = _payload_from(artifact.path.read_text(encoding="utf-8"))
    assert payload["keyframes"][0]["thumb_src"] == "report_thumbs/kf%3F000.jpg"
    assert payload["blocks"][0]["figure_asset_src"] == "assets/fig%3F1.png"
