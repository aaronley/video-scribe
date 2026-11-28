"""Unit and boundary tests for Phase 7.1.1 local-VLM polish."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from docx import Document as DocxDocument

from video_scribe.config import RecognitionConfig, StitchingConfig
from video_scribe.export.docx import export_docx
from video_scribe.export.markdown import (
    format_heading_text,
    render_markdown,
    should_prepend_title,
)
from video_scribe.recognition.openai_vlm import (
    _is_ollama_thinking_model_tag,
    check_vlm_endpoint,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportOptions
from video_scribe.stitching.normalizer import filter_running_headers
from video_scribe.stitching.pipeline import DocumentStitcher


def _batch(index: int, blocks: list[DocumentBlock]) -> BatchRecognitionResult:
    batch_id = f"batch_{index:04d}"
    stamped: list[DocumentBlock] = []
    for block in blocks:
        copy = block.model_copy(deep=True)
        if copy.provenance is None:
            copy.provenance = ProvenanceRef(
                frame_ids=[f"kf_{index:05d}"],
                timestamp_start=float(index),
                timestamp_end=float(index),
                batch_id=batch_id,
            )
        stamped.append(copy)
    return BatchRecognitionResult(
        batch_id=batch_id,
        batch_index=index,
        frame_ids=[f"kf_{index:05d}"],
        blocks=stamped,
    )


class TestHeadingNumberingDedup:
    @pytest.mark.parametrize(
        ("numbering", "text", "expected"),
        [
            ("1.1.2", "1.1.2 工具：Agent 的手脚", "1.1.2 工具：Agent 的手脚"),
            ("1.1", "1.1：概述", "1.1：概述"),
            ("1.1", "1.1、概述", "1.1、概述"),
            ("1.1", "1.1. Overview", "1.1. Overview"),
            ("1.1.", "1.1 Overview", "1.1 Overview"),
            ("1.1", "1.1", "1.1"),
            ("Chapter 1", "chapter 1: Intro", "chapter 1: Intro"),
            ("1.1.2", "工具：Agent 的手脚", "1.1.2 工具：Agent 的手脚"),
            (None, "1.1.2 工具：Agent 的手脚", "1.1.2 工具：Agent 的手脚"),
            ("1.1", "", "1.1"),
            # Boundary safety: MUST NOT strip when numbering is a proper numeric prefix.
            ("1.1", "1.1.2 Sub-section", "1.1 1.1.2 Sub-section"),
            ("1", "100 Tips for Agents", "1 100 Tips for Agents"),
        ],
    )
    def test_format_heading_text_cases(
        self, numbering: str | None, text: str, expected: str
    ) -> None:
        block = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=3,
            heading_numbering=numbering,
            text=text,
        )
        assert format_heading_text(block) == expected

    def test_markdown_and_python_docx_dedup_parity(self, tmp_path: Path) -> None:
        doc = MergedDocument(
            job_id="job_heading_dedup",
            title="1.1.2 工具：Agent 的手脚",
            source_video="demo.mp4",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=3,
                    heading_numbering="1.1.2",
                    text="1.1.2 工具：Agent 的手脚",
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.PARAGRAPH,
                    text="正文内容。",
                ),
            ],
        )
        assert should_prepend_title(doc) is False
        md, _ = render_markdown(doc, ExportOptions())
        assert "### 1.1.2 工具：Agent 的手脚" in md
        assert "1.1.2 1.1.2" not in md

        artifact = export_docx(
            doc,
            tmp_path,
            ExportOptions(prefer_pandoc=False),
            render_mermaid=False,
        )
        parsed = DocxDocument(artifact.path)
        headings = [p.text for p in parsed.paragraphs if p.style.name.startswith("Heading")]
        assert headings == ["1.1.2 工具：Agent 的手脚"]


class TestRunningHeaderFilter:
    def test_strips_repeated_book_running_headers_and_unblocks_seam_dedup(self) -> None:
        header_a = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=1,
            heading_numbering=None,
            text="1.1 现代 Agent = LLM + 上下文 + 工具",
        )
        header_b = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=1,
            heading_numbering="1.1",
            text="1.1 现代 Agent = LLM + 上下文 + 工具",
        )
        header_c = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=1,
            heading_numbering="1.1",
            text="现代 Agent = LLM + 上下文 + 工具",
        )
        shared_para = DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text="这是一段跨页滚动重叠的正文段落，用于验证去掉页眉后接缝去重能够正常命中。",
        )

        batches = [
            _batch(
                0,
                [
                    DocumentBlock(
                        block_type=BlockType.HEADING,
                        heading_level=3,
                        heading_numbering="1.1.2",
                        text="1.1.2 工具：Agent 的手脚",
                    ),
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="开头段落一。"),
                ],
            ),
            _batch(1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落二。")]),
            _batch(2, [shared_para]),
            # Run 1 of running header sits right before overlapping shared_para
            _batch(
                3,
                [
                    header_a,
                    shared_para,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落三。"),
                ],
            ),
            _batch(4, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落四。")]),
            # Run 2
            _batch(
                5,
                [
                    header_b,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落五。"),
                ],
            ),
            # Run 3 spans consecutive batches 6 (bottom) + 7 (top)
            _batch(
                6,
                [
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落六。"),
                    header_a,
                ],
            ),
            _batch(
                7,
                [
                    header_c,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落七。"),
                ],
            ),
            _batch(8, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落八。")]),
            # Run 4
            _batch(
                9,
                [
                    header_b,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="段落九。"),
                ],
            ),
        ]

        original_lengths = [len(b.blocks) for b in batches]
        stitcher = DocumentStitcher(StitchingConfig(enable_llm_arbiter=False))
        doc, _decisions = stitcher.stitch(batches, job_id="job_hdr", source_video="book.mp4")

        # Input batches must not be mutated.
        assert [len(b.blocks) for b in batches] == original_lengths

        texts = [b.text for b in doc.blocks]
        assert not any("现代 Agent = LLM + 上下文 + 工具" in t for t in texts)
        # Opening real heading preserved; shared_para deduplicated once header was cleared.
        assert texts[0] == "1.1.2 工具：Agent 的手脚"
        assert texts.count(shared_para.text) == 1
        assert doc.deduplicated_blocks >= 6  # 5 stripped headers + 1 deduped shared_para

    def test_preserves_opening_chapter_title_when_also_used_as_running_header(self) -> None:
        title = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=1,
            text="Chapter 1: Foundations",
        )
        batches = [
            _batch(0, [title, DocumentBlock(block_type=BlockType.PARAGRAPH, text="Intro.")]),
            _batch(1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Page 1 body.")]),
            _batch(2, [title, DocumentBlock(block_type=BlockType.PARAGRAPH, text="Page 2 body.")]),
            _batch(3, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="Page 2 cont.")]),
            _batch(4, [title, DocumentBlock(block_type=BlockType.PARAGRAPH, text="Page 3 body.")]),
        ]
        filtered, stripped = filter_running_headers(batches)
        assert stripped == 2
        assert filtered[0][0].text == "Chapter 1: Foundations"
        assert all(b.text != "Chapter 1: Foundations" for b in filtered[2])
        assert all(b.text != "Chapter 1: Foundations" for b in filtered[4])

    def test_never_strips_consecutive_scroll_heading_or_non_edge_or_code(self) -> None:
        scroll_heading = DocumentBlock(
            block_type=BlockType.HEADING,
            heading_level=2,
            text="2.1 Streaming Pipeline",
        )
        # Visible in 4 consecutive batches -> single run (run_count == 1) -> MUST NOT strip.
        batches_consecutive = [
            _batch(i, [scroll_heading, DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"p{i}")])
            for i in range(4)
        ]
        filtered_c, stripped_c = filter_running_headers(batches_consecutive)
        assert stripped_c == 0
        assert len(filtered_c[0]) == 2

        # Interior repeated line across 3 non-consecutive batches (edge_ratio == 0) -> keep.
        mid_para = DocumentBlock(block_type=BlockType.PARAGRAPH, text="Return value:")
        batches_mid = [
            _batch(
                0,
                [
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="top0"),
                    mid_para,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="bot0"),
                ],
            ),
            _batch(1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="sep1")]),
            _batch(
                2,
                [
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="top2"),
                    mid_para,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="bot2"),
                ],
            ),
            _batch(3, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="sep3")]),
            _batch(
                4,
                [
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="top4"),
                    mid_para,
                    DocumentBlock(block_type=BlockType.PARAGRAPH, text="bot4"),
                ],
            ),
        ]
        _filtered_m, stripped_m = filter_running_headers(batches_mid)
        assert stripped_m == 0

        # Code blocks at batch edges -> NEVER stripped.
        code_blk = DocumentBlock(
            block_type=BlockType.CODE,
            code_language="python",
            text="import os",
        )
        batches_code = [
            _batch(0, [code_blk]),
            _batch(1, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="a")]),
            _batch(2, [code_blk]),
            _batch(3, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="b")]),
            _batch(4, [code_blk]),
        ]
        _filtered_code, stripped_code = filter_running_headers(batches_code)
        assert stripped_code == 0

    def test_config_toggle_disables_running_header_filter(self) -> None:
        hdr = DocumentBlock(block_type=BlockType.HEADING, heading_level=1, text="Running Header")
        batches = [
            _batch(0, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="start")]),
            _batch(1, [hdr, DocumentBlock(block_type=BlockType.PARAGRAPH, text="p1")]),
            _batch(2, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="p2")]),
            _batch(3, [hdr, DocumentBlock(block_type=BlockType.PARAGRAPH, text="p3")]),
            _batch(4, [DocumentBlock(block_type=BlockType.PARAGRAPH, text="p4")]),
            _batch(5, [hdr, DocumentBlock(block_type=BlockType.PARAGRAPH, text="p5")]),
        ]
        stitcher = DocumentStitcher(
            StitchingConfig(enable_llm_arbiter=False, filter_running_headers=False)
        )
        doc, _ = stitcher.stitch(batches, job_id="job_no_hdr", source_video="book.mp4")
        assert sum(1 for b in doc.blocks if b.text == "Running Header") == 3


class TestOllamaThinkingTagHint:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("qwen3-vl:8b", True),
            ("qwen3-vl", True),
            ("qwen3-vl:latest", True),
            ("qwen3-vl:32b-q4_K_M", True),
            ("qwen3-vl:8b-thinking", True),
            ("library/qwen3-vl:8b", True),
            ("custom-vlm-thinking:latest", True),
            ("qwen3-vl:8b-instruct", False),
            ("qwen3-vl:8b-instruct-q4_K_M", False),
            ("qwen2.5vl:7b", False),
            ("llama3.2-vision:11b", False),
            ("", False),
        ],
    )
    def test_thinking_tag_classifier(self, model: str, expected: bool) -> None:
        assert _is_ollama_thinking_model_tag(model) is expected

    def test_check_vlm_endpoint_warns_only_for_ollama_thinking_tags(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "qwen3-vl:8b"},
                        {"id": "qwen3-vl:8b-instruct"},
                        {"id": "qwen2.5vl:7b"},
                    ]
                },
            )

        transport = httpx.MockTransport(handler)

        res_think = check_vlm_endpoint(
            RecognitionConfig(provider="ollama", model="qwen3-vl:8b"),
            transport=transport,
        )
        assert res_think.reachable is True
        assert res_think.model_found is True
        assert res_think.error is None
        assert res_think.hint is not None
        assert "qwen3-vl:8b-instruct" in res_think.hint
        assert "OLLAMA_CONTEXT_LENGTH=16384" in res_think.hint

        res_inst = check_vlm_endpoint(
            RecognitionConfig(provider="ollama", model="qwen3-vl:8b-instruct"),
            transport=transport,
        )
        assert res_inst.reachable is True
        assert res_inst.model_found is True
        assert res_inst.hint is None

        res_vllm = check_vlm_endpoint(
            RecognitionConfig(provider="vllm", model="qwen3-vl:8b"),
            transport=transport,
        )
        assert res_vllm.reachable is True
        assert res_vllm.model_found is True
        assert res_vllm.hint is None
