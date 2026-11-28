"""Unit tests for Phase 9 complex document stitching, validators, report tags, and benchmarks."""

from __future__ import annotations

from pathlib import Path

import pytest

from video_scribe.benchmark import BENCHMARK_SCENARIOS, run_synthetic_benchmarks
from video_scribe.config import StitchingConfig
from video_scribe.export.report import build_report_payload, export_inspection_report
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.stitching import (
    DocumentStitcher,
    detect_reading_order_anomalies,
    merge_adjacent_tables,
    normalize_document_blocks,
    normalize_table_columns,
    validate_latex_syntax,
)


def _prov(
    frame_ids: list[str],
    batch_id: str,
    ts_start: float = 0.0,
    ts_end: float = 1.0,
) -> ProvenanceRef:
    return ProvenanceRef(
        frame_ids=frame_ids,
        timestamp_start=ts_start,
        timestamp_end=ts_end,
        batch_id=batch_id,
    )


class TestStitchingConfigDefaults:
    def test_phase9_flags_default_true(self) -> None:
        cfg = StitchingConfig()
        assert cfg.merge_multipage_tables is True
        assert cfg.validate_latex is True
        assert cfg.check_reading_order is True


class TestTableNormalizationAndMerging:
    def test_normalize_table_columns_trims_phantom_and_preserves_overflow(self) -> None:
        raw_headers = ["Name", "Value", "  "]
        raw_rows = [
            ["a", "1", ""],
            ["b"],
            ["c", "3", "   "],
        ]
        headers, rows = normalize_table_columns(raw_headers, raw_rows)
        assert headers == ["Name", "Value"]
        assert rows == [["a", "1"], ["b", ""], ["c", "3"]]
        # Caller inputs must not be mutated
        assert len(raw_headers) == 3
        assert len(raw_rows[1]) == 1

        # Non-empty overflow cell must expand col_count, never drop data
        hdr2, rows2 = normalize_table_columns(["A", "B"], [["1", "2", "extra"], ["3", "4"]])
        assert hdr2 == ["A", "B", ""]
        assert rows2 == [["1", "2", "extra"], ["3", "4", ""]]

        # Headerless and empty tables
        assert normalize_table_columns([], []) == ([], [])
        assert normalize_table_columns([], [["x", ""], ["y", "z", ""]]) == (
            [],
            [["x", ""], ["y", "z"]],
        )

    def test_multipage_three_page_table_within_and_across_batches(self) -> None:
        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Parameter", "Description (Notes)", ""],
            table_rows=[
                ["alpha", "Step | size", ""],
                ["beta", "Momentum\nfactor", ""],
            ],
            provenance=_prov(["kf_0001", "kf_0002"], "batch_0000", 0.0, 1.0),
        )
        t2 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Parameter", "Description（Notes）"],
            table_rows=[
                ["beta", "Momentum\nfactor"],
                ["gamma", "Decay coefficient"],
            ],
            provenance=_prov(["kf_0001", "kf_0002"], "batch_0000", 0.0, 1.0),
        )
        t3 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Parameter", "Description (Notes)"],
            table_rows=[
                ["Parameter", "Description (Notes)"],  # repeated header embedded in rows
                ["gamma", "Decay coefficient"],
                ["delta", "Tolerance bound"],
            ],
            provenance=_prov(["kf_0003", "kf_0004"], "batch_0001", 2.0, 3.0),
        )
        b0 = BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_0001", "kf_0002"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            blocks=[t1, t2],
        )
        b1 = BatchRecognitionResult(
            batch_id="batch_0001",
            batch_index=1,
            frame_ids=["kf_0003", "kf_0004"],
            timestamp_start=2.0,
            timestamp_end=3.0,
            blocks=[t3],
        )
        stitcher = DocumentStitcher(StitchingConfig(enable_llm_arbiter=False))
        doc, _decisions = stitcher.stitch([b0, b1], job_id="j_tbl", source_video="doc")
        tables = [b for b in doc.blocks if b.block_type == BlockType.TABLE]
        assert len(tables) == 1
        merged = tables[0]
        assert merged.table_headers == ["Parameter", "Description (Notes)"]
        assert merged.table_rows == [
            ["alpha", "Step | size"],
            ["beta", "Momentum\nfactor"],
            ["gamma", "Decay coefficient"],
            ["delta", "Tolerance bound"],
        ]
        # GFM text escaping matches export/markdown.py
        assert r"Step \| size" in merged.text
        assert "Momentum<br>factor" in merged.text
        assert doc.healed_boundaries >= 2

    def test_headerless_continuation_table_merges(self) -> None:
        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Key", "Val"],
            table_rows=[["k1", "v1"]],
            truncated_bottom=True,
            provenance=_prov(["kf_0001"], "batch_0000", 0.0, 0.0),
        )
        t2 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=[],
            table_rows=[["k2", "v2"]],
            provenance=_prov(["kf_0002"], "batch_0000", 1.0, 1.0),
        )
        merged, count = merge_adjacent_tables([t1, t2])
        assert count == 1
        assert len(merged) == 1
        assert merged[0].table_headers == ["Key", "Val"]
        assert merged[0].table_rows == [["k1", "v1"], ["k2", "v2"]]

    def test_merge_multipage_tables_flag_opt_out(self) -> None:
        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["ColA", "ColB"],
            table_rows=[["1", "2"]],
            provenance=_prov(["kf_0001"], "batch_0000"),
        )
        t2 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["ColA", "ColB"],
            table_rows=[["3", "4"]],
            provenance=_prov(["kf_0002"], "batch_0000"),
        )
        b0 = BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_0001", "kf_0002"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            blocks=[t1, t2],
        )
        stitcher = DocumentStitcher(
            StitchingConfig(enable_llm_arbiter=False, merge_multipage_tables=False)
        )
        doc, _ = stitcher.stitch([b0], job_id="j_optout", source_video="doc")
        assert len([b for b in doc.blocks if b.block_type == BlockType.TABLE]) == 2


class TestLatexValidator:
    @pytest.mark.parametrize(
        "expr",
        [
            r"E = m c^{2}",
            r"$$\frac{\frac{a}{b}}{c} + \binom{n}{k}$$",
            r"$\alpha + \beta = \gamma$",
            r"\begin{align*} a &= b \\ c &= d \end{align*}",
            r"\begin{cases} x & \text{if $x > 0$} \\ 0 & \mbox{otherwise} \end{cases}",
            r"\left( \frac{1}{2} \right) + \left\lvert x \right\rvert + \left\lVert y \right\rVert",
            r"\left\{ a \in [0, 1) \mid a \in ]0, 2[ \right.",
            r"a \% b + \$5 + \{x\} \\{y} \\% comment with unclosed {",
            r"x = 1 % trailing comment with { and \begin{cases}",
            r"\frac ab + \dfrac{x}{y} + \tfrac 12",
        ],
    )
    def test_valid_latex_accepted(self, expr: str) -> None:
        ok, reason = validate_latex_syntax(expr)
        assert ok is True, f"Expected valid LaTeX for {expr!r}, got {reason!r}"
        assert reason == ""

    @pytest.mark.parametrize(
        ("expr", "expected_substr"),
        [
            ("", "Empty"),
            ("$$   $$", "Empty"),
            ("```latex\nx=1\n```", "fence"),
            (r"x + y\\", "ignored_placeholder"),
        ],
    )
    def test_empty_and_fence_cases(self, expr: str, expected_substr: str) -> None:
        if expected_substr == "ignored_placeholder":
            # Double backslash is a valid line break, NOT dangling
            assert validate_latex_syntax(expr)[0] is True
            return
        ok, reason = validate_latex_syntax(expr)
        assert ok is False
        assert expected_substr.lower() in reason.lower()

    @pytest.mark.parametrize(
        ("expr", "expected_substr"),
        [
            (r"x + y\\", ""),  # skipped below
            ("x + \\", "backslash"),
            (r"x + {y", "Unclosed brace"),
            (r"\frac{a}{b", "missing required argument"),
            (r"a + b}", "Unmatched closing brace"),
            (r"\begin{cases} x & x > 0", "Unclosed environment"),
            (r"\begin{align} x = 1 \end{matrix}", "Mismatched environment"),
            (r"\begin{} x \end{}", "Malformed"),
            (r"\left( a + b", "Unclosed \\left"),
            (r"a + b \right)", "Unmatched \\right"),
            (r"\left x \right)", "delimiter"),
            (r"x + $y$", "Unescaped '$'"),
            (r"\text{for $x > 0}", "Unclosed '$'"),
            (r"\frac{a}", "missing required argument"),
            (r"\binom{n}{", "missing required argument"),
            (r"\frac{a}\end{align}", "missing required argument"),
        ],
    )
    def test_invalid_latex_rejected(self, expr: str, expected_substr: str) -> None:
        if not expected_substr:
            return
        ok, reason = validate_latex_syntax(expr)
        assert ok is False, f"Expected invalid LaTeX for {expr!r}"
        assert expected_substr.lower() in reason.lower()


class TestReadingOrderDetector:
    def test_monotonic_headings_clean(self) -> None:
        blocks = [
            DocumentBlock(
                block_id="blk_00001", block_type=BlockType.HEADING, heading_level=1, text="Doc"
            ),
            DocumentBlock(
                block_id="blk_00002",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.1",
                text="Intro",
            ),
            DocumentBlock(
                block_id="blk_00003",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.2",
                text="Method",
            ),
            DocumentBlock(
                block_id="blk_00004",
                block_type=BlockType.HEADING,
                heading_level=3,
                heading_numbering="1.2.1",
                text="Detail",
            ),
            DocumentBlock(
                block_id="blk_00005",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="2.1",
                text="Results",
            ),
        ]
        assert detect_reading_order_anomalies(blocks) == []

    def test_heading_inversion_and_h1_appendix_reset(self) -> None:
        blocks = [
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="2.2",
                text="Second",
            ),
            DocumentBlock(
                block_id="blk_00002",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="2.1",
                text="First",
            ),
            # Unnumbered H1 divider resets numbering
            DocumentBlock(
                block_id="blk_00003",
                block_type=BlockType.HEADING,
                heading_level=1,
                text="Appendix A",
            ),
            DocumentBlock(
                block_id="blk_00004",
                block_type=BlockType.HEADING,
                heading_level=2,
                heading_numbering="1.1",
                text="Extra",
            ),
        ]
        anomalies = detect_reading_order_anomalies(blocks)
        assert len(anomalies) == 1
        assert anomalies[0].block_index == 1
        assert anomalies[0].block_id == "blk_00002"
        assert anomalies[0].kind == "heading_numbering_inversion"
        assert "2.2 to 2.1" in anomalies[0].detail

    def test_mid_sentence_interleaving_detected_but_complete_sentence_ignored(self) -> None:
        blocks = [
            DocumentBlock(
                block_id="blk_00001",
                block_type=BlockType.PARAGRAPH,
                text="This pipeline processes multi-column frames in",
            ),
            DocumentBlock(
                block_id="blk_00002",
                block_type=BlockType.FIGURE,
                text="Figure 1: Pipeline overview",
            ),
            DocumentBlock(
                block_id="blk_00003",
                block_type=BlockType.PARAGRAPH,
                text="streaming order without loading full frames.",
            ),
            # Complete sentence before heading should NOT flag
            DocumentBlock(
                block_id="blk_00004",
                block_type=BlockType.PARAGRAPH,
                text="This sentence ends properly with a period.",
            ),
            DocumentBlock(
                block_id="blk_00005",
                block_type=BlockType.HEADING,
                heading_level=2,
                text="Next Section",
            ),
            DocumentBlock(
                block_id="blk_00006",
                block_type=BlockType.PARAGRAPH,
                text="lowercase note after a completed sentence.",
            ),
        ]
        anomalies = detect_reading_order_anomalies(blocks)
        assert len(anomalies) == 1
        assert anomalies[0].block_index == 2
        assert anomalies[0].kind == "interleaved_sentence"


class TestNormalizerAndReportIntegration:
    def test_normalizer_emits_warnings_and_preserves_latex_text(self) -> None:
        bad_tex = r"\begin{cases} x & x > 0"
        blocks = [
            DocumentBlock(
                block_type=BlockType.HEADING, heading_level=2, heading_numbering="2.2", text="B"
            ),
            DocumentBlock(
                block_type=BlockType.HEADING, heading_level=2, heading_numbering="2.1", text="A"
            ),
            DocumentBlock(block_type=BlockType.EQUATION, text=bad_tex),
        ]
        warnings = normalize_document_blocks(blocks)
        assert blocks[2].text == bad_tex
        assert any("Invalid LaTeX syntax on blk_00003" in w for w in warnings)
        assert any("Possible reading-order anomaly on blk_00002" in w for w in warnings)

        # Opt-out flags suppress warnings cleanly
        warnings_off = normalize_document_blocks(
            [b.model_copy(deep=True) for b in blocks],
            validate_latex=False,
            check_reading_order=False,
        )
        assert warnings_off == []

    def test_report_payload_and_html_surface_latex_and_reading_order_tags(
        self, tmp_path: Path
    ) -> None:
        prov = _prov(["kf_0001"], "batch_0000")
        doc = MergedDocument(
            job_id="phase9_report",
            title="Phase 9 Report",
            source_video="demo",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="2.2",
                    text="Second",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="2.1",
                    text="First",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.EQUATION,
                    text=r"\frac{a}{b}",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="blk_00004",
                    block_type=BlockType.EQUATION,
                    text=r"\begin{cases} x",
                    provenance=prov,
                ),
            ],
        )
        payload = build_report_payload(doc, locale="zh")
        assert payload["blocks"][0]["risk_tags"] == []
        assert "reading_order" in payload["blocks"][1]["risk_tags"]
        assert payload["blocks"][2]["latex_error"] is None
        assert "latex_syntax" not in payload["blocks"][2]["risk_tags"]
        assert "latex_syntax" in payload["blocks"][3]["risk_tags"]
        assert payload["blocks"][3]["latex_error"] is not None
        assert "Unclosed environment" in payload["blocks"][3]["latex_error"]
        assert payload["stats"]["risk_count"] == 2

        artifact = export_inspection_report(doc, tmp_path, locale="zh")
        html = artifact.path.read_text(encoding="utf-8")
        assert "latex_syntax" in html
        assert "reading_order" in html
        assert "fig-note math-err" in html


class TestExpandedBenchmarks:
    def test_phase9_benchmark_scenarios_registered_and_pass(self, tmp_path: Path) -> None:
        assert "photo_sequence_moire" in BENCHMARK_SCENARIOS
        assert "complex_doc_multipage" in BENCHMARK_SCENARIOS

        results = run_synthetic_benchmarks(
            tmp_path / "bench",
            scenarios=["photo_sequence_moire", "complex_doc_multipage"],
        )
        assert len(results) == 2
        by_name = {m.scenario_name: m for m in results}

        photo_m = by_name["photo_sequence_moire"]
        assert photo_m.passed is True, f"photo_sequence_moire failed: {photo_m}"
        assert photo_m.keyframe_count == 5
        assert photo_m.expected_section_coverage == 1.0
        assert photo_m.duplication_rate == 0.0

        complex_m = by_name["complex_doc_multipage"]
        assert complex_m.passed is True, f"complex_doc_multipage failed: {complex_m}"
        assert complex_m.expected_section_coverage == 1.0
        assert complex_m.duplication_rate == 0.0
        assert complex_m.table_fidelity == 1.0
        assert complex_m.latex_fidelity == 1.0
