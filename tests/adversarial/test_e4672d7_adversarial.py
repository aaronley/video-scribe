"""Independent adversarial suite for commit e4672d7.

Covers the CV micro-jitter guard, Pandoc footnote preparation, and filename
stem/title deduplication. Tests that expose genuine src/ defects are kept as
strict failing assertions rather than weakened.
"""

from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest

from video_scribe.config import IngestConfig
from video_scribe.export import export_document
from video_scribe.export.docx import _prepare_pandoc_markdown
from video_scribe.export.markdown import (
    output_stem,
    render_markdown,
    should_prepend_title,
)
from video_scribe.ingest.motion import StreamKeyframeDetector
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, MergedDocument
from video_scribe.schemas.export import ExportFormat, ExportOptions
from video_scribe.schemas.video import FrameTriggerKind, MotionMode, ROIBox

PANDOC_AVAILABLE = shutil.which("pandoc") is not None
NON_INITIAL = {
    FrameTriggerKind.PAGE_FLIP,
    FrameTriggerKind.SCROLL_STRIDE,
    FrameTriggerKind.SCENE_JUMP,
}
RESERVED_BASES = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10)
}


def _make_document_canvas(
    height: int = 1200, width: int = 480, seed: int = 42
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    canvas = np.full((height, width), 248, dtype=np.uint8)
    y = 20
    while y < height - 30:
        line_h = int(rng.integers(13, 21))
        x = 24
        while x < width - 30:
            word_w = int(rng.integers(18, 64))
            if x + word_w > width - 24:
                break
            shade = int(rng.integers(15, 100))
            cv2.rectangle(canvas, (x, y), (x + word_w, y + line_h), shade, -1)
            x += word_w + int(rng.integers(5, 14))
        y += line_h + int(rng.integers(5, 13))
    return canvas


def _shake(image: np.ndarray, dx: int, dy: int, flicker: int = 0) -> np.ndarray:
    shifted = cv2.warpAffine(
        image,
        np.float32([[1, 0, dx], [0, 1, dy]]),
        (image.shape[1], image.shape[0]),
        borderValue=248,
    )
    if flicker:
        shifted = np.clip(shifted.astype(np.int16) + flicker, 0, 255).astype(np.uint8)
    return shifted


def _make_detector(width: int, height: int) -> StreamKeyframeDetector:
    roi = ROIBox(x=0, y=0, width=width, height=height)
    return StreamKeyframeDetector(roi_scan=roi, mode=MotionMode.AUTO, config=IngestConfig())


def _feed(
    detector: StreamKeyframeDetector,
    frames: list[np.ndarray],
    t0: float = 0.0,
    dt: float = 0.5,
) -> tuple[list[tuple[int, FrameTriggerKind]], list[tuple[int, FrameTriggerKind]]]:
    emitted: list[tuple[int, FrameTriggerKind]] = []
    for index, frame in enumerate(frames):
        for candidate in detector.process_frame(index, t0 + index * dt, frame):
            emitted.append((candidate.frame_index, candidate.trigger_kind))
    flushed = [(candidate.frame_index, candidate.trigger_kind) for candidate in detector.flush()]
    return emitted, flushed


def _add_bullet_block(base: np.ndarray, lines: int, blob_h: int) -> np.ndarray:
    updated = base.copy()
    top = 172
    bottom = top + lines * (blob_h + 6) + 6
    cv2.rectangle(updated, (16, top), (base.shape[1] - 16, bottom), 248, -1)
    rng = np.random.default_rng(1234 + lines)
    for line in range(lines):
        y = top + 6 + line * (blob_h + 6)
        x = 32
        while x < base.shape[1] - 40:
            word_w = int(rng.integers(18, 56))
            if x + word_w > base.shape[1] - 32:
                break
            cv2.rectangle(updated, (x, y), (x + word_w, y + blob_h), 40, -1)
            x += word_w + int(rng.integers(6, 13))
    return updated


def _make_doc(tmp_path: Path, title: str, blocks: list[DocumentBlock]) -> MergedDocument:
    return MergedDocument(
        job_id="adv-e4672d7",
        title=title,
        source_video=str(tmp_path / "source.mp4"),
        blocks=blocks,
    )


def _docx_text(path: Path) -> tuple[str, str, list[str]]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        body_xml = archive.read("word/document.xml").decode("utf-8")
        footnote_xml = (
            archive.read("word/footnotes.xml").decode("utf-8")
            if "word/footnotes.xml" in names
            else ""
        )
    body = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", body_xml, re.S))
    footnotes = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", footnote_xml, re.S))
    return body, footnotes, names


# --- CV micro-jitter guard -------------------------------------------------


def test_micro_jitter_3_to_5px_with_flicker_never_triggers_false_capture() -> None:
    canvas = _make_document_canvas()
    base = canvas[120:420, :]
    cycle = [(3, 3, 6), (4, 4, 8), (-5, 0, -6), (0, 5, 8), (2, 5, 3), (-3, 4, -8)]
    frames = [base] + [_shake(base, dx, dy, flicker) for dx, dy, flicker in cycle * 2]

    emitted, flushed = _feed(_make_detector(480, 300), frames)
    false_captures = [
        (index, kind) for index, kind in emitted + flushed if kind in NON_INITIAL
    ]
    assert false_captures == [], f"micro-jitter produced false keyframes: {false_captures}"


def test_genuine_multiline_bullet_insert_is_captured() -> None:
    canvas = _make_document_canvas()
    base = canvas[120:420, :]
    updated = _add_bullet_block(base, lines=3, blob_h=18)

    emitted, _ = _feed(_make_detector(480, 300), [base, base, base] + [updated] * 5)
    captured = [kind for _, kind in emitted if kind != FrameTriggerKind.INITIAL]
    assert captured, "genuine 3-line bullet insert was never captured"


def test_single_new_bullet_line_is_captured_before_eof() -> None:
    canvas = _make_document_canvas()
    base = canvas[120:420, :]
    updated = _add_bullet_block(base, lines=1, blob_h=14)

    emitted, flushed = _feed(_make_detector(480, 300), [base, base, base] + [updated] * 5)
    captured = [kind for _, kind in emitted if kind != FrameTriggerKind.INITIAL]
    assert captured, (
        "a genuine single-line bullet insert was not captured while streaming; "
        f"emitted={emitted}, flush={flushed} (deferred to EOF/FINAL)"
    )


@pytest.mark.parametrize("step", [1.5, 2.0])
def test_slow_subthreshold_scroll_keeps_full_coverage(step: float) -> None:
    viewport_h = 300
    canvas = _make_document_canvas(height=1600)
    n_frames = 400
    offsets = [int(round(i * step)) for i in range(n_frames)]
    frames = [canvas[offset : offset + viewport_h, :] for offset in offsets]

    emitted, flushed = _feed(_make_detector(480, viewport_h), frames)
    starts = sorted(offsets[index] for index, _ in emitted + flushed)

    assert len(starts) > 1, "slow scroll produced no sampled keyframes"
    assert starts[0] == 0, f"scroll must start at the top, got {starts[0]}"
    gaps = [b - a for a, b in zip(starts[:-1], starts[1:], strict=False)]
    assert max(gaps) <= viewport_h, f"scroll coverage gap {max(gaps)}px exceeds viewport"
    assert starts[-1] <= offsets[-1] < starts[-1] + viewport_h, (
        f"tail content at {offsets[-1]}px was not covered by last keyframe at {starts[-1]}px"
    )


def test_genuine_page_flip_between_dense_similar_pages_triggers() -> None:
    page_a = _make_document_canvas(height=480, width=480, seed=1)
    page_b = _make_document_canvas(height=480, width=480, seed=999)

    emitted, flushed = _feed(_make_detector(480, 480), [page_a] * 3 + [page_b] * 5)
    kinds = [kind for _, kind in emitted + flushed]
    assert FrameTriggerKind.PAGE_FLIP in kinds, f"similar dense page flip missed: {kinds}"


def test_detector_buffer_is_bounded_under_many_jitter_frames() -> None:
    canvas = _make_document_canvas()
    base = canvas[120:420, :]
    detector = _make_detector(480, 300)
    rng = np.random.default_rng(7)
    for index in range(300):
        dx = int(rng.integers(-5, 6))
        dy = int(rng.integers(-4, 5))
        flicker = int(rng.integers(-8, 9))
        detector.process_frame(index, index * 0.5, _shake(base, dx, dy, flicker))

    assert detector._buffer.maxlen is not None
    assert detector._buffer.maxlen <= 32
    assert len(detector._buffer) <= detector._buffer.maxlen


# --- Pandoc footnote preparation -------------------------------------------


def test_prepare_links_unicode_superscripts_and_mixed_references() -> None:
    text = "Cited[^1] and sup² here.\n\n[^1]: one\n\n[^2]: ² two\n\n[^3]: three\n"
    prepared = _prepare_pandoc_markdown(text)

    assert "Cited[^1] and sup[^2] here." in prepared
    assert "[^2]: two" in prepared
    assert "[3] three" in prepared


def test_prepare_does_not_rewrite_superscript_in_fenced_code() -> None:
    text = (
        "```python\nvalue = x¹\n```\n\n"
        "````text\nvalue = x¹\n````\n\n"
        "[^1]: ¹ note one\n"
    )
    prepared = _prepare_pandoc_markdown(text)

    assert prepared.count("value = x¹") == 2, prepared


def test_prepare_does_not_rewrite_superscript_in_inline_code() -> None:
    text = "Body uses `x¹` inline.\n\n[^1]: note one\n"
    prepared = _prepare_pandoc_markdown(text)

    assert "`x¹`" in prepared, f"inline code superscript was rewritten: {prepared!r}"
    assert "`x[^1]`" not in prepared


def test_prepare_does_not_rewrite_superscript_in_latex_math() -> None:
    text = (
        "Inline $y^1 + z¹$ math.\n\n"
        "$$x¹$$\n\n"
        "$$\nx¹ + 1\n$$\n\n"
        "[^1]: 数学脚注说明。\n"
    )
    prepared = _prepare_pandoc_markdown(text)

    assert "$y^1 + z¹$" in prepared, prepared
    assert "$$x¹$$" in prepared, prepared
    assert "$$\nx¹ + 1\n$$" in prepared, prepared
    assert "[^1]:" not in prepared
    assert "[1] 数学脚注说明。" in prepared


def test_render_markdown_indents_multiline_footnote_continuation(tmp_path: Path) -> None:
    document = _make_doc(
        tmp_path,
        "多行脚注",
        [DocumentBlock(block_type=BlockType.FOOTNOTE, text="line one\nline two")],
    )
    rendered, _ = render_markdown(document, ExportOptions())

    assert "[^1]: line one\n    line two\n" in rendered, rendered


def test_prepare_multidigit_superscript_does_not_collide_with_single_digit() -> None:
    text = "Result A¹⁰ here.\n\n[^1]: one\n\n[^10]: ten\n"
    prepared = _prepare_pandoc_markdown(text)

    assert "A[^1]⁰" not in prepared, f"¹ inside ¹⁰ was rewritten: {prepared!r}"
    assert "A[^10]" in prepared


def test_prepare_preserves_literal_footnote_definition_inside_fence() -> None:
    text = "Body.\n\n```\n[^1]: literal code\n```\n\n[^2]: two\n"
    prepared = _prepare_pandoc_markdown(text)

    assert "```\n[^1]: literal code\n```" in prepared, prepared


def test_four_backtick_fence_with_inner_fence_does_not_desync() -> None:
    text = (
        "Before ².\n\n"
        "````markdown\nvalue = x¹\n```\n````\n\n"
        "After ³.\n\n"
        "[^2]: two\n\n"
        "[^3]: three\n"
    )
    prepared = _prepare_pandoc_markdown(text)

    assert "Before [^2]." in prepared
    assert "After [^3]." in prepared, f"fence state desynced after inner fence: {prepared!r}"


@pytest.mark.skipif(not PANDOC_AVAILABLE, reason="pandoc is not installed")
def test_pandoc_docx_mixed_footnotes_end_to_end(tmp_path: Path) -> None:
    document = _make_doc(
        tmp_path,
        "混合脚注",
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="正文引用¹和²。"),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="引用脚注一。"),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="Unicode 脚注二。"),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="孤立脚注三。"),
        ],
    )
    output = tmp_path / "out"
    output.mkdir()
    options = ExportOptions(formats=[ExportFormat.MARKDOWN, ExportFormat.DOCX])

    result = export_document(document, output, options)
    docx_artifact = next(item for item in result.artifacts if item.format == ExportFormat.DOCX)
    assert docx_artifact.engine == "pandoc"
    assert Path(docx_artifact.path).name == "混合脚注.docx"

    body, footnotes, names = _docx_text(Path(docx_artifact.path))
    assert "word/footnotes.xml" in names
    assert "引用脚注一。" in footnotes, footnotes
    assert "Unicode 脚注二。" in footnotes, footnotes
    assert "孤立脚注三。" in body, body
    leftover = [path.name for path in output.iterdir() if path.name.endswith(".pandoc-input.md")]
    assert leftover == [], f"temporary pandoc input leaked: {leftover}"


@pytest.mark.skipif(not PANDOC_AVAILABLE, reason="pandoc is not installed")
def test_pandoc_docx_fenced_code_superscript_footnote_not_silently_dropped(
    tmp_path: Path,
) -> None:
    document = _make_doc(
        tmp_path,
        "代码脚注",
        [
            DocumentBlock(
                block_type=BlockType.CODE,
                text="value = x¹",
                code_language="python",
            ),
            DocumentBlock(block_type=BlockType.FOOTNOTE, text="代码脚注说明。"),
        ],
    )
    output = tmp_path / "out"
    output.mkdir()

    result = export_document(
        document,
        output,
        ExportOptions(formats=[ExportFormat.DOCX]),
    )
    docx_artifact = next(item for item in result.artifacts if item.format == ExportFormat.DOCX)
    body, footnotes, _ = _docx_text(Path(docx_artifact.path))

    assert "代码脚注说明。" in body or "代码脚注说明。" in footnotes, (
        "footnote referenced only from fenced code was silently dropped; "
        f"body={body!r}, footnotes={footnotes!r}"
    )


@pytest.mark.skipif(not PANDOC_AVAILABLE, reason="pandoc is not installed")
def test_pandoc_docx_multidigit_superscript_keeps_tenth_footnote(tmp_path: Path) -> None:
    footnote_blocks = [
        DocumentBlock(block_type=BlockType.FOOTNOTE, text=f"第{i}条说明。")
        for i in range(1, 11)
    ]
    document = _make_doc(
        tmp_path,
        "十号脚注",
        [DocumentBlock(block_type=BlockType.PARAGRAPH, text="结果 A¹⁰ 很重要。")]
        + footnote_blocks,
    )
    output = tmp_path / "out"
    output.mkdir()

    result = export_document(
        document,
        output,
        ExportOptions(formats=[ExportFormat.DOCX]),
    )
    docx_artifact = next(item for item in result.artifacts if item.format == ExportFormat.DOCX)
    body, footnotes, _ = _docx_text(Path(docx_artifact.path))

    assert "第10条说明。" in footnotes, (
        "footnote 10 was lost because ¹ was replaced inside ¹⁰; "
        f"body={body!r}, footnotes={footnotes!r}"
    )
    assert "第1条说明。" in body, (
        "unreferenced footnote 1 should survive as a visible fallback note; "
        f"body={body!r}, footnotes={footnotes!r}"
    )


@pytest.mark.skipif(not PANDOC_AVAILABLE, reason="pandoc is not installed")
def test_pandoc_docx_unreferenced_multiline_asterisk_footnote_survives(
    tmp_path: Path,
) -> None:
    document = _make_doc(
        tmp_path,
        "安全脚注",
        [
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="没有引用标记的正文。"),
            DocumentBlock(
                block_type=BlockType.FOOTNOTE,
                text="*asterisks* and\nsecond line with *stars*.",
            ),
        ],
    )
    output = tmp_path / "out"
    output.mkdir()

    result = export_document(
        document,
        output,
        ExportOptions(formats=[ExportFormat.DOCX]),
    )
    docx_artifact = next(item for item in result.artifacts if item.format == ExportFormat.DOCX)
    body, _, _ = _docx_text(Path(docx_artifact.path))

    assert "*asterisks*" in body, body
    assert "second line with *stars*." in body, body


# --- Filename stem and title dedup -----------------------------------------


def test_output_stem_preserves_cjk_and_sanitizes_hostile_titles(tmp_path: Path) -> None:
    assert output_stem(_make_doc(tmp_path, "第一章：系统架构设计 <草稿>/v1", [])) == (
        "第一章-系统架构设计-草稿-v1"
    )
    assert output_stem(_make_doc(tmp_path, 'a<b>c:d"e/f\\g|h?i*j', [])) == (
        "a-b-c-d-e-f-g-h-i-j"
    )
    assert output_stem(_make_doc(tmp_path, "../../etc/passwd", [])) == "etc-passwd"
    assert output_stem(_make_doc(tmp_path, "第1章 Overview", [])) == "第1章-overview"
    assert len(output_stem(_make_doc(tmp_path, "长" * 80, []))) == 60
    assert output_stem(_make_doc(tmp_path, "标题. ", [])) == "标题"
    assert output_stem(_make_doc(tmp_path, "...", [])) == "document"


@pytest.mark.parametrize(
    "title", ["CON.summary", "NUL.txt", "COM1.log", "LPT9.tar.gz", "aux.cfg"]
)
def test_output_stem_guards_windows_reserved_names_with_extensions(
    tmp_path: Path, title: str
) -> None:
    stem = output_stem(_make_doc(tmp_path, title, []))
    base = stem.split(".", 1)[0]
    assert base not in RESERVED_BASES, (
        f"{title!r} -> {stem!r} keeps a Windows-reserved base name"
    )


def test_should_prepend_title_cases(tmp_path: Path) -> None:
    def doc(title: str, blocks: list[DocumentBlock]) -> MergedDocument:
        return _make_doc(tmp_path, title, blocks)

    heading = DocumentBlock(block_type=BlockType.HEADING, text="Title", heading_level=1)
    paragraph = DocumentBlock(block_type=BlockType.PARAGRAPH, text="intro")

    assert not should_prepend_title(doc("Title", [heading]))
    assert not should_prepend_title(
        doc(
            "1.2 Title",
            [
                DocumentBlock(
                    block_type=BlockType.HEADING,
                    text="Title",
                    heading_level=2,
                    heading_numbering="1.2",
                )
            ],
        )
    )
    assert should_prepend_title(doc("Other", [heading]))
    assert not should_prepend_title(doc("Title", [paragraph, heading]))
    assert should_prepend_title(doc("Other", [paragraph, heading]))
    assert should_prepend_title(doc("Title", [paragraph]))
    assert not should_prepend_title(doc("", [paragraph]))

    rendered, _ = render_markdown(
        doc("Title", [heading]), ExportOptions(formats=[ExportFormat.MARKDOWN])
    )
    assert rendered.count("# Title") == 1, rendered
    rendered, _ = render_markdown(
        doc("Title", [paragraph]), ExportOptions(formats=[ExportFormat.MARKDOWN])
    )
    assert rendered.startswith("# Title"), rendered
