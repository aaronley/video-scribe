"""Adversarial tests for the Phase 3 offline interactive inspection report."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from html import unescape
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
    artifact, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])

    # Only the bundled offline Mermaid sidecar may carry a src attribute.
    sources = re.findall(
        r"<script\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", html, re.IGNORECASE
    )
    assert sources == ["report_vendor/mermaid.min.js"]
    assert (tmp_path / "output" / "report_vendor" / "mermaid.min.js").is_file()
    assert not re.search(
        r"<script\b[^>]*\bsrc\s*=\s*['\"]https?://", html, re.IGNORECASE
    )
    assert not re.search(r"<link\b[^>]*\bhref\s*=", html, re.IGNORECASE)
    assert not re.search(r"(?:src|href)\s*=\s*['\"]https?://", html, re.IGNORECASE)
    assert "@import" not in html
    assert artifact.mermaid_script_path is not None


def test_mermaid_enabled_report_stays_offline_and_string_free(tmp_path: Path) -> None:
    doc = _hostile_document()
    _, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])

    # The diagram figure forces the Mermaid runtime to be bundled...
    assert "report_vendor/mermaid.min.js" in html
    # ...yet the runtime itself never uses raw HTML-string APIs or dynamic code.
    assert "innerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert "outerHTML" not in html
    assert "eval" not in html
    assert not re.search(
        r"<script\b[^>]*\bsrc\s*=\s*['\"]https?://", html, re.IGNORECASE
    )


def test_mermaid_renderer_is_sanitized_and_strict(tmp_path: Path) -> None:
    doc = _hostile_document()
    _, html = _export(tmp_path, doc, [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])

    # Sanitizer contract: DOMParser validation, dangerous-tag removal, attribute scrub.
    assert "function mountSanitizedSvg(container, svgMarkup)" in html
    assert 'new DOMParser().parseFromString(svgMarkup, "image/svg+xml")' in html
    assert 'parsed.querySelector("parsererror")' in html
    assert 'container.replaceChildren(imported)' in html
    for tag in ("script", "foreignobject", "iframe", "object", "embed", "link", "meta", "base"):
        assert f'"{tag}"' in html, tag
    assert 'attrName.startsWith("on")' in html
    for scheme in ("javascript:", "vbscript:", "data:text/html"):
        assert scheme in html
    assert 'xlink:href' in html

    # Mermaid configuration: strict security, no raw HTML labels, theme-aware.
    assert 'securityLevel: "strict"' in html
    assert "htmlLabels: false" in html
    assert "flowchart: { htmlLabels: false, useMaxWidth: true }" in html
    assert "sequence: { useMaxWidth: true }" in html
    assert 'mermaidThemeName()' in html
    assert 'mermaidEpoch += 1' in html

    # Figure views are fully bilingual and default to side-by-side compare.
    assert 'viewCompare: "并排对照"' in html
    assert 'viewCompare: "Compare"' in html
    assert 'paneCrop: "原图裁剪"' in html
    assert 'paneMermaid: "Mermaid 渲染图"' in html
    assert 'mermaidOffline: "Mermaid 离线渲染不可用，已保留原图与源码"' in html
    assert (
        'mermaidOffline: "Mermaid offline render unavailable — crop & source retained"'
        in html
    )


def test_missing_mermaid_vendor_degrades_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import video_scribe.export.report as report_module

    missing = tmp_path / "vendor_absent" / "mermaid.min.js"
    monkeypatch.setattr(report_module, "_MERMAID_VENDOR_PATH", missing)

    artifact, html = _export(
        tmp_path, _hostile_document(), [_keyframe(0, tmp_path / "kf_00000.png", 0.0)]
    )

    assert artifact.mermaid_script_path is None
    assert not (tmp_path / "output" / "report_vendor").exists()
    assert "report_vendor/mermaid.min.js" not in html
    assert "<!--__MERMAID_SCRIPT_TAG__-->" not in html
    assert any("Mermaid runtime not bundled" in warning for warning in artifact.warnings)
    # The report still renders and keeps the crop/source fallback.
    assert artifact.path.is_file()
    _, payload = _payload_from(html)
    figure = next(block for block in payload["blocks"] if block["block_id"] == "b_figure")
    assert figure["mermaid_code"] == XSS_PAYLOADS[3]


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


# -------------------------------- P1-1/P1-2 marker-delimited runtime blocks

_SVG_SANITIZER_BEGIN = "/*__VS_SVG_SANITIZER_BEGIN__*/"
_SVG_SANITIZER_END = "/*__VS_SVG_SANITIZER_END__*/"
_LIGHTBOX_CLONE_BEGIN = "/*__VS_LIGHTBOX_CLONE_BEGIN__*/"
_LIGHTBOX_CLONE_END = "/*__VS_LIGHTBOX_CLONE_END__*/"


def _marker_slice(text: str, begin: str, end: str) -> str:
    start = text.index(begin) + len(begin)
    stop = text.index(end, start)
    return text[start:stop]


def _mermaid_report_html(tmp_path: Path) -> str:
    _, html = _export(tmp_path, _hostile_document(), [_keyframe(0, tmp_path / "kf_00000.png", 0.0)])
    return html


def test_svg_sanitizer_hardening_contract(tmp_path: Path) -> None:
    html = _mermaid_report_html(tmp_path)
    sanitizer = _marker_slice(html, _SVG_SANITIZER_BEGIN, _SVG_SANITIZER_END)

    # SMIL animation elements can rewrite attributes after the scrub, so they
    # are removed together with the classic script/remote-content carriers.
    assert (
        'const MM_DANGEROUS = ["script", "foreignobject", "iframe", "object", "embed", '
        '"link", "meta", "base", "animate", "set", "animatemotion", "animatetransform"];'
        in sanitizer
    )
    # data: is blocked wholesale, not just data:text/html.
    assert 'const MM_BAD_URL = ["javascript:", "vbscript:", "data:"];' in sanitizer
    assert "const MM_CTRL = /[\\u0000-\\u0020\\u007f]+/g;" in sanitizer

    # Scheme checks normalize away ASCII control chars/whitespace first, so
    # `java&#x09;script:` and ` DATA:` cannot smuggle a scheme past the scrub.
    assert (
        'return String(value == null ? "" : value).replace(MM_CTRL, "").toLowerCase();'
        in sanitizer
    )

    # Attributes are matched by localName, which also catches xlink:href/ns0:href.
    assert 'if (localName.startsWith("on") || attrName.startsWith("on"))' in sanitizer
    assert 'if (localName === "href" || localName === "src") {' in sanitizer
    assert 'if (tag === "use") {' in sanitizer
    assert 'if (raw.charAt(0) !== "#") removeSvgAttribute(node, attr);' in sanitizer
    assert 'if (urlSchemeUnsafe(raw)) removeSvgAttribute(node, attr);' in sanitizer

    # CSS that can fetch remote resources or run legacy script is neutralized,
    # while Mermaid's own url(#marker) fragments survive.
    assert 'text = text.replace(/@\\s*import[^;]*;?/gi, "");' in sanitizer
    assert 'text = text.replace(/expression\\s*\\([^)]*\\)/gi, "");' in sanitizer
    assert "-moz-binding\\s*:[^;]*;?" in sanitizer
    assert 'normalizeUrl(target).charAt(0) === "#" ? match : "none"' in sanitizer
    assert '"@import"' not in sanitizer

    # <style> bodies and inline style attributes both go through the CSS scrub.
    assert "function sanitizeSvgStyleElements(root)" in sanitizer
    assert "sanitizeSvgStyleElements(svgRoot);" in sanitizer
    assert "const cleaned = sanitizeCssText(attr.value);" in sanitizer

    # Still a DOM-only mount: no HTML-string sinks, no dynamic code.
    for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML", "eval", "document.write"):
        assert banned not in sanitizer, banned


def test_lightbox_clone_remaps_own_id_graph(tmp_path: Path) -> None:
    html = _mermaid_report_html(tmp_path)
    clone_src = _marker_slice(html, _LIGHTBOX_CLONE_BEGIN, _LIGHTBOX_CLONE_END)

    assert "function cloneSvgForLightbox(svgEl)" in clone_src
    assert "let lbSvgSeq = 0;" in clone_src
    assert 'const prefix = "lb-" + (++lbSvgSeq) + "-";' in clone_src
    assert "function buildIdRemapper(idMap)" in clone_src
    assert "idMap.set(oldId, prefix + oldId);" in clone_src
    assert 'el.setAttribute("id", idMap.get(oldId));' in clone_src
    # Two passes: url(#id) first, then bare #id selectors/fragments.
    assert r'const urlRe = new RegExp("url\\(' in clone_src
    assert 'const refRe = new RegExp("#' in clone_src
    assert clone_src.index("const urlRe") < clone_src.index("const refRe")
    assert 'value.charAt(0) === "#" && idMap.has(value.slice(1))' in clone_src
    assert "const next = remap(text);" in clone_src

    # The lightbox decides by the node itself; a container that merely holds an
    # <svg> (e.g. #stageFrame ROI markup) must not inherit the zoom styles.
    assert 'const isSvg = String(node.localName || "").toLowerCase() === "svg";' in html
    assert 'body.classList.toggle("lb-svg", isSvg);' in html
    assert 'querySelector("svg")' not in html

    # Render ids are monotonic, not derived from block order.
    assert "let mermaidRenderSeq = 0;" in html
    assert 'const renderId = "vs-mmd-" + mermaidEpoch + "-" + (++mermaidRenderSeq);' in html
    assert "String(b.order" not in html


# ------------------------- P1-1/P1-2 real DOM verification (headless Chromium)

_HEADLESS_BROWSERS = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path("/usr/bin/chromium"),
    Path("/usr/bin/chromium-browser"),
    Path("/usr/bin/google-chrome"),
    Path("/usr/bin/microsoft-edge"),
)


def _headless_browser() -> Path | None:
    for candidate in _HEADLESS_BROWSERS:
        if candidate.is_file():
            return candidate
    return None


_SVG_HOSTILE_MARKUP = """<svg xmlns="http://www.w3.org/2000/svg"
  xmlns:ns0="http://www.w3.org/1999/xlink" id="vs-mmd-1-1" width="120" height="80">
<style>
#vs-mmd-1-1 .node > rect { fill: #eeeeee; }
@import url("https://evil.example/x.css");
.x { background: url(https://evil.example/y.png); }
.edge { marker-end: url(#arrow); }
.quoted { stroke: url("#arrow"); }
</style>
<defs>
  <marker id="arrow" markerWidth="10" markerHeight="10"><path d="M0,0 L10,5 L0,10 z"/></marker>
  <clipPath id="cp"><rect width="6" height="6"/></clipPath>
</defs>
<script>window.__pwned = 1;</script>
<foreignObject><div xmlns="http://www.w3.org/1999/xhtml">boom</div></foreignObject>
<animate attributeName="x" to="10" dur="1s"/>
<set attributeName="fill" to="red"/>
<rect id="r1" class="node edge" onclick="window.__pwned = 2"
  style="marker-end: url(#arrow)" clip-path="url(#cp)" marker-end="url(#arrow)"
  width="10" height="10"/>
<a href="java&#x09;script:alert(1)"><text x="1" y="9">bad</text></a>
<image ns0:href="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=" x="0" y="0" width="4" height="4"/>
<use href="https://evil.example/x.svg#q"/>
<use href="#r1" x="30" y="0"/>
</svg>"""

_DOM_CHECKS_JS = r"""
(() => {
  "use strict";
  const results = [];
  function check(name, cond, detail) {
    results.push({ name: name, ok: !!cond, detail: detail == null ? "" : String(detail) });
  }
  const HOSTILE = __HOSTILE__;

  /* ---- mountSanitizedSvg ---- */
  const host = document.createElement("div");
  const mounted = mountSanitizedSvg(host, HOSTILE);
  const svg = host.querySelector("svg");
  check("mounts a valid svg", mounted && !!svg);
  check("strips <script>", !host.querySelector("script"));
  check("strips <foreignObject>", !host.querySelector("foreignObject"));
  check("strips <animate>", !host.querySelector("animate"));
  check("strips <set>", !host.querySelector("set"));
  check("strips on* handlers", !host.querySelector("[onclick]"));

  const anchor = host.querySelector("a");
  check("strips control-char javascript: href", anchor != null && !anchor.hasAttribute("href"));

  const image = host.querySelector("image");
  check("strips namespaced data: href", image != null && !image.hasAttribute("href")
    && !image.hasAttributeNS("http://www.w3.org/1999/xlink", "href"));

  const uses = Array.from(host.querySelectorAll("use"));
  check("strips external <use href>", uses.length === 2 && uses[0].getAttribute("href") === null);
  check("keeps same-document <use href='#r1'>",
    uses.length === 2 && uses[1].getAttribute("href") === "#r1");

  const styleText = String((host.querySelector("style") || {}).textContent || "");
  check("keeps mermaid style rules", styleText.indexOf("#vs-mmd-1-1 .node > rect") >= 0);
  check("strips @import", styleText.toLowerCase().indexOf("@import") < 0);
  check("strips external css url()", styleText.indexOf("evil.example") < 0);
  check("keeps url(#arrow) in css", styleText.indexOf("url(#arrow)") >= 0);

  const rect = host.querySelector("#r1");
  check("keeps marker-end url(#arrow)",
    rect != null && rect.getAttribute("marker-end") === "url(#arrow)");
  check("keeps clip-path url(#cp)",
    rect != null && rect.getAttribute("clip-path") === "url(#cp)");
  check("keeps inline style url(#arrow)",
    rect != null && String(rect.getAttribute("style") || "").indexOf("url(#arrow)") >= 0);
  check("keeps defs/marker", host.querySelector("marker#arrow") != null
    && host.querySelector("clipPath#cp") != null);

  /* ---- cloneSvgForLightbox ---- */
  const cloneA = cloneSvgForLightbox(svg);
  const idA = String(cloneA.getAttribute("id") || "");
  check("clone id prefixed", /^lb-\d+-vs-mmd-1-1$/.test(idA), idA);
  check("original ids untouched",
    svg.getAttribute("id") === "vs-mmd-1-1" && svg.querySelector("#arrow") != null);

  const cloneStyle = String((cloneA.querySelector("style") || {}).textContent || "");
  check("clone style remapped to new id", cloneStyle.indexOf("#" + idA + " ") >= 0);
  check("clone style has no stale #vs-mmd-1-1", cloneStyle.indexOf("#vs-mmd-1-1") < 0);
  check("clone style remaps css url(#arrow)", cloneStyle.indexOf("url(#lb-") >= 0);

  const cloneMarkerId = String(cloneA.querySelector("marker").getAttribute("id") || "");
  const cloneRect = cloneA.querySelector("[id$='-r1']");
  check("clone marker id prefixed", /^lb-\d+-arrow$/.test(cloneMarkerId), cloneMarkerId);
  check("clone marker-end remapped", cloneRect != null
    && cloneRect.getAttribute("marker-end") === "url(#" + cloneMarkerId + ")");
  check("clone clip-path remapped", cloneRect != null
    && cloneRect.getAttribute("clip-path")
      === "url(#" + String(cloneA.querySelector("clipPath").getAttribute("id")) + ")");
  const cloneUse = Array.from(cloneA.querySelectorAll("use"))
    .filter((u) => u.getAttribute("href"))[0];
  check("clone href fragment remapped", cloneUse != null
    && /^#lb-\d+-r1$/.test(String(cloneUse.getAttribute("href"))));

  const cloneB = cloneSvgForLightbox(svg);
  check("clone ids stay unique", cloneB.getAttribute("id") !== idA);

  /* ---- mount guards ---- */
  const guard = document.createElement("div");
  check("rejects non-svg markup", mountSanitizedSvg(guard, "<div>hi</div>") === false);
  check("rejects broken markup", mountSanitizedSvg(guard, "<svg><g></svg>") === false);
  check("rejects empty markup", mountSanitizedSvg(guard, "   ") === false);
  check("no script executed", window.__pwned === undefined);

  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
  document.title = results.every((r) => r.ok) ? "PASS" : "FAIL";
})();
"""

_REQUIRED_DOM_CHECKS = (
    "strips <script>",
    "strips <foreignObject>",
    "strips <animate>",
    "strips <set>",
    "strips control-char javascript: href",
    "strips namespaced data: href",
    "strips external <use href>",
    "keeps same-document <use href='#r1'>",
    "strips @import",
    "strips external css url()",
    "keeps url(#arrow) in css",
    "keeps marker-end url(#arrow)",
    "clone id prefixed",
    "clone style remapped to new id",
    "clone style remaps css url(#arrow)",
    "clone marker-end remapped",
    "clone href fragment remapped",
)


def _dom_harness(sanitizer_script: str) -> str:
    hostile = json.dumps(_SVG_HOSTILE_MARKUP).replace("<", "\\u003c")
    checks = _DOM_CHECKS_JS.replace("__HOSTILE__", hostile)
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        "<title>booting</title></head><body>"
        f"<script>{sanitizer_script}</script>"
        f"<script>{checks}</script>"
        "</body></html>"
    )


@pytest.mark.skipif(
    _headless_browser() is None, reason="no headless Chromium/Edge available"
)
def test_svg_sanitizer_and_lightbox_clone_in_real_dom(tmp_path: Path) -> None:
    browser = _headless_browser()
    assert browser is not None

    html = _mermaid_report_html(tmp_path)
    runtime = "\n".join(
        (
            _marker_slice(html, _SVG_SANITIZER_BEGIN, _SVG_SANITIZER_END),
            _marker_slice(html, _LIGHTBOX_CLONE_BEGIN, _LIGHTBOX_CLONE_END),
        )
    )
    harness = tmp_path / "dom_harness.html"
    harness.write_text(_dom_harness(runtime), encoding="utf-8")

    completed = subprocess.run(
        [
            str(browser),
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={tmp_path / 'browser_profile'}",
            "--virtual-time-budget=5000",
            "--dump-dom",
            harness.resolve().as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    dump = completed.stdout or ""
    match = re.search(r'<pre id="vs-results">(.*?)</pre>', dump, re.DOTALL)
    assert match is not None, (completed.stderr or "")[-2000:] or dump[-2000:]

    results = json.loads(unescape(match.group(1)))
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures
    check_names = {entry["name"] for entry in results}
    missing = [name for name in _REQUIRED_DOM_CHECKS if name not in check_names]
    assert not missing, missing


# --------------------------- per-block revision notes (real DOM, headless Edge)

_NOTE_DOM_JS = r"""
(() => {
  "use strict";
  const results = [];
  function check(name, cond, detail) {
    results.push({ name: name, ok: !!cond, detail: detail == null ? "" : String(detail) });
  }
  const KEY = "vs_review_job_xss";
  function stored() {
    try { return JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; }
  }
  function item(payload, id) {
    const list = (payload && payload.items) || [];
    for (const entry of list) if (entry.block_id === id) return entry;
    return null;
  }
  function field(payload, id, name) {
    const entry = item(payload, id);
    return entry ? entry[name] : undefined;
  }
  function blockOf(id) { return document.getElementById("b-" + id); }
  function taOf(id) {
    const b = blockOf(id);
    return b ? b.querySelector("textarea.note-ta") : null;
  }
  function rowOf(id) { const b = blockOf(id); return b ? b.querySelector(".note-row") : null; }
  function typeNote(id, text) {
    const ta = taOf(id);
    ta.focus();
    ta.value = text;
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    return ta;
  }
  function commitViaKeys(id) {
    const ta = taOf(id);
    ta.focus();
    ta.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true }));
  }
  try {
    const NOTE = __NOTE__;
    const PARA_NOTE = __PARA__;
    const CODE_NOTE = __CODE2__;

    /* ---- 1. Legacy v1.0 {s, t} localStorage entries load cleanly ---- */
    const boot = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    check("schema is 1.1", boot.schema === "video-scribe-review/1.1", boot.schema);
    const legacyVerified = item(boot, "b_heading");
    const legacyFlagged = item(boot, "b_para");
    const legacyNoted = item(boot, "b_code");
    check("legacy verified loads without note",
      !!(legacyVerified && legacyVerified.status === "verified" && legacyVerified.note === ""),
      JSON.stringify(legacyVerified));
    check("legacy flagged loads without note",
      !!(legacyFlagged && legacyFlagged.status === "flagged" && legacyFlagged.note === ""),
      JSON.stringify(legacyFlagged));
    check("legacy note-only entry exports",
      !!(legacyNoted && legacyNoted.status === "noted" && legacyNoted.note === "预加载批注 seeded"),
      JSON.stringify(legacyNoted));
    check("boot summary counts legacy state",
      boot.summary.verified === 1 && boot.summary.flagged === 1 && boot.summary.noted === 1,
      JSON.stringify(boot.summary));

    /* ---- 2. verified block: hostile note preserved, never downgrades ---- */
    blockOf("b_heading").querySelector('[data-act="note"]').click();
    const hta = taOf("b_heading");
    check("note button opens editor", !!(hta && rowOf("b_heading") && !rowOf("b_heading").hidden));
    check("note button focuses editor", document.activeElement === hta);
    hta.value = NOTE;
    hta.dispatchEvent(new Event("input", { bubbles: true }));
    for (const key of ["j", "k", "f", "v", "n", "r", "z", "[", "]", "/"]) {
      hta.dispatchEvent(
        new KeyboardEvent("keydown", { key: key, bubbles: true, cancelable: true }));
    }
    check("shortcuts do not misfire while typing",
      document.activeElement === hta
        && document.querySelector(".blk.is-active") === blockOf("b_heading"));
    hta.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    check("escape blurs without closing a non-empty note",
      document.activeElement !== hta && rowOf("b_heading") && !rowOf("b_heading").hidden);

    let payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    const headingItem = item(payload, "b_heading");
    check("verified block stays verified with note",
      !!(headingItem && headingItem.status === "verified" && headingItem.note === NOTE),
      JSON.stringify(headingItem));
    check("verified note increments noted count",
      payload.summary.noted === 2, payload.summary.noted);
    check("verified block stays in verified count",
      payload.summary.verified === 1, payload.summary.verified);
    const headingAction = payload.actionable_items.filter((i) => i.block_id === "b_heading")[0];
    check("verified note exported as actionable",
      !!(headingAction && headingAction.note === NOTE && headingAction.status === "verified"));
    check("hostile note never executes", typeof window.__pwned === "undefined");

    /* ---- 3. Unflagged noted block must stay unflagged ---- */
    typeNote("b_para", PARA_NOTE);
    commitViaKeys("b_para");
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    check("adding note keeps explicit flagged status",
      field(payload, "b_para", "status") === "flagged");

    blockOf("b_para").querySelector('[data-act="flagged"]').click();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    let state = stored();
    check("unflag keeps typed note",
      field(payload, "b_para", "status") === "noted"
        && field(payload, "b_para", "note") === PARA_NOTE);
    check("unflag stores s null with note",
      !!(state.b_para && state.b_para.s === null && state.b_para.n === PARA_NOTE),
      JSON.stringify(state.b_para));

    let pta = taOf("b_para");
    pta.focus();
    pta.blur();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("blur does not reflag noted block",
      field(payload, "b_para", "status") === "noted" && state.b_para && state.b_para.s === null,
      JSON.stringify(state.b_para));

    pta = taOf("b_para");
    pta.focus();
    pta.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("escape does not reflag noted block",
      field(payload, "b_para", "status") === "noted" && state.b_para && state.b_para.s === null,
      JSON.stringify(state.b_para));

    document.getElementById("langBtn").click();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("relocalize does not reflag noted block",
      field(payload, "b_para", "status") === "noted" && state.b_para && state.b_para.s === null,
      JSON.stringify(state.b_para));
    document.getElementById("langBtn").click();

    /* ---- 4. Pre-loaded note edit flushed by immediate relocalize ---- */
    const cta = taOf("b_code");
    check("preloaded note editor visible on boot",
      !!(cta && cta.value === "预加载批注 seeded" && rowOf("b_code") && !rowOf("b_code").hidden),
      cta && cta.value);
    cta.focus();
    cta.value = CODE_NOTE;
    cta.dispatchEvent(new Event("input", { bubbles: true }));
    document.getElementById("langBtn").click();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("immediate relocalize keeps edited preloaded note",
      field(payload, "b_code", "note") === CODE_NOTE
        && field(payload, "b_code", "status") === "noted",
      JSON.stringify(item(payload, "b_code")));
    check("immediate relocalize does not reflag preloaded note",
      !!(state.b_code && state.b_code.s === null && state.b_code.n === CODE_NOTE),
      JSON.stringify(state.b_code));

    /* ---- 5. Note-clear semantics ---- */
    blockOf("b_code").querySelector('[data-act="note-clear"]').click();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("clear deletes note-only entry from storage",
      !("b_code" in state) && item(payload, "b_code") === null,
      JSON.stringify(state.b_code));

    blockOf("b_heading").querySelector('[data-act="note-clear"]').click();
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("clear on verified block keeps verified status",
      !!(state.b_heading && state.b_heading.s === "verified" && !("n" in state.b_heading)),
      JSON.stringify(state.b_heading));
    check("clear on verified block empties exported note",
      !!(item(payload, "b_heading") && item(payload, "b_heading").status === "verified"
        && item(payload, "b_heading").note === ""));

    /* ---- 6. Note-only risk blocks stay in unreviewed risk list ---- */
    payload = window.__VIDEO_SCRIBE_EXPORT_REVIEW__();
    state = stored();
    check("note-only risk block stays unreviewed",
      payload.unreviewed_risk_block_ids.indexOf("b_para") >= 0
        && state.b_para && state.b_para.s === null,
      JSON.stringify(payload.unreviewed_risk_block_ids));
    check("risk_unreviewed matches unreviewed risk ids",
      payload.summary.risk_unreviewed === payload.unreviewed_risk_block_ids.length,
      payload.summary.risk_unreviewed + "/" + payload.unreviewed_risk_block_ids.length);
  } catch (err) {
    check("note harness completed", false, (err && err.stack) || err);
  }
  const out = document.createElement("pre");
  out.id = "vs-results";
  out.textContent = JSON.stringify(results);
  document.body.appendChild(out);
  document.title = results.every((r) => r.ok) ? "PASS" : "FAIL";
})();
"""

_LEGACY_BOOT_JS = """
try {
  localStorage.clear();
  localStorage.setItem("vs_lang", "zh");
  localStorage.setItem("vs_review_job_xss", JSON.stringify({
    b_heading: { s: "verified", t: "2026-01-01T00:00:00.000Z" },
    b_para: { s: "flagged", t: "2026-01-01T00:00:00.000Z" },
    b_code: { s: null, t: "2026-01-01T00:00:00.000Z", n: "预加载批注 seeded" }
  }));
} catch (e) {}
"""


@pytest.mark.skipif(
    _headless_browser() is None, reason="no headless Chromium/Edge available"
)
def test_per_block_revision_notes_in_real_dom(tmp_path: Path) -> None:
    browser = _headless_browser()
    assert browser is not None

    artifact, html = _export(
        tmp_path, _hostile_document(), [_keyframe(0, tmp_path / "kf_00000.png", 0.0)]
    )
    note = '这里改成 <script>alert(1)</script> & "新标题"'
    replacements = {
        "__NOTE__": note,
        "__PARA__": "段落需要补一行",
        "__CODE2__": "预加载批注 seeded-修改",
    }
    checks = _NOTE_DOM_JS
    for token, value in replacements.items():
        checks = checks.replace(token, json.dumps(value).replace("<", "\\u003c"))
    assert "__NOTE__" not in checks

    boot = f"<script>{_LEGACY_BOOT_JS}</script>"
    assert html.count('<meta charset="utf-8">') == 1
    assert html.count("</body>") == 1
    harness_html = html.replace(
        '<meta charset="utf-8">', f'<meta charset="utf-8">{boot}', 1
    ).replace("</body>", f"<script>{checks}</script></body>", 1)

    harness = artifact.path.parent / "note_harness.html"
    harness.write_text(harness_html, encoding="utf-8")

    completed = subprocess.run(
        [
            str(browser),
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={tmp_path / 'note_browser_profile'}",
            "--virtual-time-budget=5000",
            "--dump-dom",
            harness.resolve().as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    dump = completed.stdout or ""
    match = re.search(r'<pre id="vs-results">(.*?)</pre>', dump, re.DOTALL)
    assert match is not None, (completed.stderr or "")[-2000:] or dump[-2000:]

    results = json.loads(unescape(match.group(1)))
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, failures
    check_names = {entry["name"] for entry in results}
    required = {
        "legacy verified loads without note",
        "legacy flagged loads without note",
        "legacy note-only entry exports",
        "note button opens editor",
        "shortcuts do not misfire while typing",
        "verified block stays verified with note",
        "verified note exported as actionable",
        "unflag stores s null with note",
        "blur does not reflag noted block",
        "escape does not reflag noted block",
        "relocalize does not reflag noted block",
        "immediate relocalize keeps edited preloaded note",
        "immediate relocalize does not reflag preloaded note",
        "clear deletes note-only entry from storage",
        "clear on verified block keeps verified status",
        "note-only risk block stays unreviewed",
        "risk_unreviewed matches unreviewed risk ids",
        "hostile note never executes",
    }
    assert required <= check_names, required - check_names


