"""Adversarial regression tests for Phase 9 contract invariants (Hydrogen P0/P1 suite)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from video_scribe.config import StitchingConfig
from video_scribe.export.report import (
    _TEMPLATE_PATH,
    build_report_payload,
    export_inspection_report,
)
from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import StitchDecisionKind
from video_scribe.stitching import (
    DocumentStitcher,
    detect_reading_order_anomalies,
    merge_adjacent_tables,
    validate_latex_syntax,
)
from video_scribe.stitching.healer import _headers_match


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


class TestTableHeaderAdversarialGuards:
    """Hydrogen P0-3 regressions: prevent semantic false-merges across distinct tables."""

    def test_rejects_input_vs_output_even_in_wide_table(self) -> None:
        assert (
            _headers_match(["ID", "名称", "类型", "输入"], ["ID", "名称", "类型", "输出"]) is False
        )
        assert (
            _headers_match(["ID", "Name", "Type", "Input"], ["ID", "Name", "Type", "Output"])
            is False
        )

    def test_rejects_numeric_token_mismatch(self) -> None:
        assert _headers_match(["ID", "Metric", "Step 1"], ["ID", "Metric", "Step 2"]) is False
        assert _headers_match(["Phase 1", "Score"], ["Phase 2", "Score"]) is False

    def test_rejects_distinct_symbols_and_all_empty_headers(self) -> None:
        assert _headers_match(["#", "Value"], ["*", "Value"]) is False
        assert _headers_match(["", ""], ["", ""]) is False
        assert _headers_match(["   ", ""], ["", "  "]) is False

    def test_accepts_nfkc_and_minor_ocr_typos(self) -> None:
        assert (
            _headers_match(
                ["Parameter", "Description (Notes):"], ["Parameter", "Description（Notes）"]
            )
            is True
        )
        assert (
            _headers_match(
                ["Parameter", "Description", "Default", "Range"],
                ["Parameter", "Descripton", "Default", "Range"],
            )
            is True
        )

    def test_independent_tables_separated_by_heading_or_paragraph_never_merge(self) -> None:
        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Field", "Type"],
            table_rows=[["a", "int"]],
            provenance=_prov(["kf_0001"], "batch_0000"),
        )
        sep = DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text="Table 2: Response payload fields.",
            provenance=_prov(["kf_0002"], "batch_0000"),
        )
        t2 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Field", "Type"],
            table_rows=[["b", "str"]],
            provenance=_prov(["kf_0002"], "batch_0000"),
        )
        out, count = merge_adjacent_tables([t1, sep, t2])
        assert count == 0
        assert len(out) == 3


class TestProvenanceAndBatchSeamTableAdversarial:
    """Hydrogen P0-1 & P0-2 regressions."""

    def test_same_single_frame_blocks_implicit_merge_but_allows_multiframe_batch(self) -> None:
        # Two distinct tables on the EXACT same single frame -> MUST NOT merge implicitly
        same_left = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Key", "Value"],
            table_rows=[["a", "1"]],
            provenance=_prov(["kf_0001"], "batch_0000"),
        )
        same_right = DocumentBlock(
            block_type=BlockType.TABLE,
            text="",
            table_headers=["Key", "Value"],
            table_rows=[["b", "2"]],
            provenance=_prov(["kf_0001"], "batch_0000"),
        )
        out_same, count_same = merge_adjacent_tables([same_left, same_right])
        assert count_same == 0
        assert len(out_same) == 2

        # Single-frame right matching left_fids[-1] without continuation flags -> MUST NOT merge
        span_left = same_left.model_copy(
            update={"provenance": _prov(["kf_0001", "kf_0002"], "batch_0000")}
        )
        tail_right = same_right.model_copy(update={"provenance": _prov(["kf_0002"], "batch_0000")})
        out_tail, count_tail = merge_adjacent_tables([span_left, tail_right])
        assert count_tail == 0
        assert len(out_tail) == 2

        # Multi-frame batch siblings (openai_vlm.py behavior) -> MUST merge!
        batch_left = same_left.model_copy(
            update={"provenance": _prov(["kf_0001", "kf_0002"], "batch_0000")}
        )
        batch_right = same_right.model_copy(
            update={"provenance": _prov(["kf_0001", "kf_0002"], "batch_0000")}
        )
        out_batch, count_batch = merge_adjacent_tables([batch_left, batch_right])
        assert count_batch == 1
        assert len(out_batch) == 1
        assert out_batch[0].table_rows == [["a", "1"], ["b", "2"]]

        # Absent provenance -> allowed to merge
        no_prov_left = same_left.model_copy(update={"provenance": None})
        no_prov_right = same_right.model_copy(update={"provenance": None})
        out_np, count_np = merge_adjacent_tables([no_prov_left, no_prov_right])
        assert count_np == 1
        assert len(out_np) == 1

    def test_unflagged_cross_batch_overlapping_continuation_heals_without_arbiter(self) -> None:
        arbiter_calls: list[int] = []

        def _forbidden_arbiter(left: list[DocumentBlock], right: list[DocumentBlock]):
            arbiter_calls.append(1)
            return left + right, "should not be called"

        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="| ColA | ColB |\n| --- | --- |\n| r1 | v1 |\n| r2 | v2 |\n| r3 | v3 |",
            table_headers=["ColA", "ColB"],
            table_rows=[["r1", "v1"], ["r2", "v2"], ["r3", "v3"]],
            provenance=_prov(["kf_0001", "kf_0002"], "batch_0000", 0.0, 1.0),
        )
        t2 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="| ColA | ColB |\n| --- | --- |\n| r2 | v2 |\n| r3 | v3 |\n| r4 | v4 |",
            table_headers=["ColA", "ColB"],
            table_rows=[["r2", "v2"], ["r3", "v3"], ["r4", "v4"]],
            provenance=_prov(["kf_0003", "kf_0004"], "batch_0001", 2.0, 3.0),
        )
        b0 = BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_0001", "kf_0002"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            blocks=[t1],
        )
        b1 = BatchRecognitionResult(
            batch_id="batch_0001",
            batch_index=1,
            frame_ids=["kf_0003", "kf_0004"],
            timestamp_start=2.0,
            timestamp_end=3.0,
            blocks=[t2],
        )
        stitcher = DocumentStitcher(
            StitchingConfig(enable_llm_arbiter=True, merge_multipage_tables=True),
            arbiter_fn=_forbidden_arbiter,
        )
        doc, decisions = stitcher.stitch([b0, b1], job_id="j_seam", source_video="doc")
        assert arbiter_calls == []
        assert len(decisions) == 1
        assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
        assert len(doc.blocks) == 1
        assert doc.blocks[0].table_rows == [["r1", "v1"], ["r2", "v2"], ["r3", "v3"], ["r4", "v4"]]

    def test_identical_duplicate_table_at_seam_preserves_exact_dedup(self) -> None:
        t1 = DocumentBlock(
            block_type=BlockType.TABLE,
            text="| ColA | ColB |\n| --- | --- |\n| r1 | v1 |\n| r2 | v2 |",
            table_headers=["ColA", "ColB"],
            table_rows=[["r1", "v1"], ["r2", "v2"]],
            provenance=_prov(["kf_0001", "kf_0002"], "batch_0000", 0.0, 1.0),
        )
        t2 = t1.model_copy(
            deep=True,
            update={"provenance": _prov(["kf_0002", "kf_0003"], "batch_0001", 1.0, 2.0)},
        )
        b0 = BatchRecognitionResult(
            batch_id="batch_0000",
            batch_index=0,
            frame_ids=["kf_0001", "kf_0002"],
            timestamp_start=0.0,
            timestamp_end=1.0,
            blocks=[t1],
        )
        b1 = BatchRecognitionResult(
            batch_id="batch_0001",
            batch_index=1,
            frame_ids=["kf_0002", "kf_0003"],
            timestamp_start=1.0,
            timestamp_end=2.0,
            blocks=[t2],
        )
        stitcher = DocumentStitcher(StitchingConfig(enable_llm_arbiter=False))
        doc, decisions = stitcher.stitch([b0, b1], job_id="j_exact", source_video="doc")
        assert len(decisions) == 1
        assert decisions[0].kind == StitchDecisionKind.EXACT_DEDUP
        assert len(doc.blocks) == 1
        assert doc.blocks[0].table_rows == [["r1", "v1"], ["r2", "v2"]]


class TestLatexTokenizerAdversarial:
    """Hydrogen P1-1 regressions."""

    def test_control_symbol_boundary_backslash_brace_and_percent(self) -> None:
        # \\{a} = newline \\ followed by balanced group {a}
        assert validate_latex_syntax(r"x \\{a}") == (True, "")
        # \\{a = newline \\ followed by UNCLOSED brace {
        ok, reason = validate_latex_syntax(r"x \\{a")
        assert ok is False
        assert "Unclosed brace" in reason

        # \\% { = newline \\ followed by comment % hiding '{'
        assert validate_latex_syntax("x \\\\% unclosed {") == (True, "")
        # \% { = escaped literal percent followed by unclosed '{'
        ok2, reason2 = validate_latex_syntax(r"50\% {")
        assert ok2 is False
        assert "Unclosed brace" in reason2

    def test_nested_text_inline_math_and_non_consuming_frac_lookahead(self) -> None:
        assert validate_latex_syntax(r"\text{if $x = \text{ok}$ then $y=1$}") == (True, "")
        ok_bad_frac, reason = validate_latex_syntax(r"\frac{\left( a}{b}")
        assert ok_bad_frac is False
        assert "Unclosed \\left" in reason

        for bad in (r"\frac{a}\right)", r"\frac{a}\\ b", r"\frac{a}&b", r"\frac{a}^2"):
            ok, msg = validate_latex_syntax(bad)
            assert ok is False, f"Expected failure for {bad!r}"
            assert "missing required argument" in msg.lower()


class TestReadingOrderAndReportSecurityAdversarial:
    """Hydrogen P1-2 & P1-3 regressions."""

    def test_empty_block_ids_mapped_by_block_index_in_report(self) -> None:
        prov = _prov(["kf_0001"], "batch_0000")
        doc = MergedDocument(
            job_id="dup_ids",
            title="Synthetic",
            source_video="demo",
            blocks=[
                DocumentBlock(
                    block_id="",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="2.2",
                    text="B",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="2.1",
                    text="A",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="",
                    block_type=BlockType.HEADING,
                    heading_level=1,
                    heading_numbering="Appendix A",
                    text="Appendix A",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="1.1",
                    text="Reset OK",
                    provenance=prov,
                ),
            ],
        )
        anomalies = detect_reading_order_anomalies(doc.blocks)
        assert [a.block_index for a in anomalies] == [1]

        payload = build_report_payload(doc, locale="en")
        assert "reading_order" not in payload["blocks"][0]["risk_tags"]
        assert "reading_order" in payload["blocks"][1]["risk_tags"]
        assert "reading_order" not in payload["blocks"][2]["risk_tags"]
        assert "reading_order" not in payload["blocks"][3]["risk_tags"]

    def test_inspection_report_template_zero_eval_and_zero_innerhtml(self) -> None:
        html = _TEMPLATE_PATH.read_text(encoding="utf-8")
        assert "eval" not in html.lower()
        assert "innerhtml" not in html.lower()

    def test_xss_in_latex_error_renders_safely_in_headless_browser(self, tmp_path: Path) -> None:
        prov = _prov(["kf_0001"], "batch_0000")
        xss_tex = r"<img src=x onerror=alert(1)> \begin{cases} x"
        doc = MergedDocument(
            job_id="phase9_xss",
            title="XSS Guard",
            source_video="demo",
            blocks=[
                DocumentBlock(
                    block_id="blk_00001",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="3.2",
                    text="Later",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="blk_00002",
                    block_type=BlockType.HEADING,
                    heading_level=2,
                    heading_numbering="3.1",
                    text="Earlier",
                    provenance=prov,
                ),
                DocumentBlock(
                    block_id="blk_00003",
                    block_type=BlockType.EQUATION,
                    text=xss_tex,
                    provenance=prov,
                ),
            ],
        )
        artifact = export_inspection_report(doc, tmp_path, locale="zh")
        html = artifact.path.read_text(encoding="utf-8")
        assert "eval" not in html.lower()

        browser = None
        for candidate in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            shutil.which("msedge"),
            shutil.which("chrome"),
            shutil.which("chromium"),
        ):
            if candidate and Path(candidate).is_file():
                browser = str(candidate)
                break
        if browser is None:
            pytest.skip("Headless Chromium/Edge not installed on host")

        uri = artifact.path.resolve().as_uri()
        proc = subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--virtual-time-budget=2000",
                "--dump-dom",
                uri,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[:500]
        dom = proc.stdout
        assert "fig-note math-err" in dom
        assert "公式语法异常" in dom
        assert "r-latex_syntax" in dom
        assert "r-reading_order" in dom
        assert "阅读序异常" in dom
        # XSS payload must be text-escaped, never live <img ... onerror=...>
        assert '<img src="x" onerror=' not in dom
        assert "&lt;img src=x onerror=alert(1)&gt;" in dom
