# 10. Complex Document Stitching, LaTeX Validation, Reading-Order Audit & Expanded Benchmarks Contract (Phase 9)

> Status: Locked v1.1 (Neon -> Hydrogen Round-2 red-team contract review: APPROVE 0 P0, 0 P1)
> Scope: Phase 9 — Upgrade deterministic document stitching and verification for complex multi-page specs and academic papers: (1) multi-page long table column alignment, repeated-header fuzzy dedup, and cross-batch + within-batch table consolidation; (2) static LaTeX syntax validation with inspection-report risk highlighting; (3) deterministic reading-order / two-column inversion detection with report risk highlighting; (4) expanded synthetic adversarial benchmark scenarios covering photo sequences, moire, multi-page long tables, two-column inversions, and malformed LaTeX.

---

## 1. Goals & Non-Goals

### Goals
1. **Multi-Page Long Table Consolidation & Column Normalization**:
   - Seamlessly merge long tables spanning 2+ consecutive pages **both across batch seams and within the same batch** (including tables separated only by stripped running page headers, and unflagged cross-batch continuations with overlapping rows).
   - Trim phantom all-empty trailing columns, normalize ragged rows without ever discarding non-empty cell data, deduplicate repeated header rows (including NFKC punctuation/whitespace & conservative column-wise OCR similarity with strict numeric-token & per-column floor guards), and deduplicate row-level overlaps.
   - Never falsely merge two independent tables separated by a caption/heading/paragraph, two tables on the exact same single frame without explicit continuation flags, or tables with semantically distinct headers (`"输入"` vs `"输出"`, `"Step 1"` vs `"Step 2"`).
2. **Static LaTeX Syntax Validation + Inspection Report Highlighting**:
   - Deterministic, zero-dependency, single-pass static validator (`validate_latex_syntax`) with exact TeX control-symbol vs control-word tokenization (`\\{` and `\\%` handled cleanly), checking brace balance (`{`/`}`), environment nesting (`\begin{...}`/`\end{...}`), `\left`/`\right` delimiter pairing (including `\lvert`/`\rvert`/`\lVert`/`\rVert`), stray unescaped `$` (allowing paired `$...$` inside `\text{...}`/`\mbox{...}`), dangling `\`, and non-consuming 2-argument lookahead on binary math commands (`\frac`, `\dfrac`, `\tfrac`, `\binom`), while allowing valid mathematical half-open intervals such as `[0, 1)` or `]a, b[`.
   - Flag invalid equations in `MergedDocument.warnings` (preserving original `block.text` untouched so humans can fix them via `revise`) AND highlight them in `inspection_report.html` with risk tag `latex_syntax` + exact inline error banner `.math-err`.
3. **Deterministic Reading-Order / Multi-Column Anomaly Detection**:
   - Detect backward section-numbering inversions (e.g. `2.2` followed by `2.1` or `3.1` followed by `1.4`, resetting cleanly on unnumbered H1 part/appendix dividers) and mid-sentence paragraph interleaving split by an intervening heading/table/figure.
   - Surface findings via `MergedDocument.warnings` and report risk tag `reading_order` (mapped by `block_index` in `report.py`, localized `zh`/`en` in `inspection_report.html`) without silently reordering blocks.
4. **Expanded `video-scribe benchmark` Synthetic Adversarial Scenarios**:
   - Add `"photo_sequence_moire"` and `"complex_doc_multipage"` to `BENCHMARK_SCENARIOS` (keeping all 4 existing video scenarios untouched), quantitatively exercising Phase 6/8/9 pipelines end-to-end under the frozen `BenchmarkMetrics` schema.
5. **Zero Frozen-Schema Changes & Zero New Dependencies**:
   - `src/video_scribe/schemas/*`, `src/video_scribe/state/store.py`, and `pyproject.toml` remain completely untouched.

### Non-Goals
- Silently deleting or rewriting malformed LaTeX equations (always preserve text and surface risk warnings for human/agent revision).
- Automatically re-sorting paragraphs on suspected two-column inversions (flag reliably rather than risking silent document corruption).

---

## 2. Frozen Invariants (Must NOT Change)

- `src/video_scribe/schemas/*` (untouched)
- `src/video_scribe/state/store.py` (untouched)
- `pyproject.toml` (untouched)
- Offline report invariants: zero `innerHTML`, zero `"eval"` substring anywhere in `inspection_report.html` (CSS, HTML, JS, i18n), zero network calls under `file://`.

---

## 3. Pillar 1: Multi-Page Long Table Alignment & Consolidation (`src/video_scribe/stitching/healer.py` & `pipeline.py`)

### 3.1 Column Normalization (`normalize_table_columns`)
Signature in `src/video_scribe/stitching/healer.py`:
```python
def normalize_table_columns(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> tuple[list[str], list[list[str]]]:
```
Rules:
1. Copy `headers` to `list[str]` and `rows` to `list[list[str]]` (never mutating caller lists).
2. If both `headers` and `rows` are empty: return `([], [])`.
3. Compute `raw_width = max([len(headers), *(len(r) for r in rows)], default=0)`.
4. **Strip phantom all-empty trailing columns**: while `raw_width > 0` and column `raw_width - 1` is empty/whitespace across `headers` (if `len(headers) >= raw_width`) AND across every row in `rows` (where `len(r) >= raw_width`), decrement `raw_width` and slice `headers[:raw_width]` / `[r[:raw_width] for r in rows]`.
5. **Determine canonical `col_count`**:
   - If `headers` is non-empty: start with `col_count = len(headers)`. For any row with `len(r) > col_count`, trim only trailing empty/whitespace cells down to `col_count`; if non-empty overflow cells remain, expand `col_count = max(col_count, len(r))` (NEVER discard non-empty cell data!).
   - Else (`headers` is empty): `col_count = max((len(r) for r in rows), default=0)`.
6. Pad `headers` (if non-empty) with `""` to `col_count`, and pad every row with `""` to `col_count`.

### 3.2 Conservative Header Matching & Continuation Compatibility (`_headers_match`, `_tables_compatible`)
1. **Cell normalization (`_norm_header_cell`)**:
   - Apply `unicodedata.normalize("NFKC", cell)` (so full-width `（）` / `：` match ASCII `()` / `:`), collapse internal whitespace to single spaces, strip ONLY outer whitespace and trailing colon/semicolon (`:：;；`), and `.casefold()`. Never strip meaningful single symbols like `#`, `*`, `%`, `+`, `-` so `"#"` vs `"*"` never collapse to `""`.
2. **`_headers_match(left_headers: Sequence[str], right_headers: Sequence[str]) -> bool`**:
   - Must have non-empty equal lengths (`n = len(left_headers) == len(right_headers) > 0`).
   - Compute `a = [_norm_header_cell(c) for c in left_headers]` and `b = [_norm_header_cell(c) for c in right_headers]`.
   - **All-empty guard**: if `not any(a) or not any(b)`: return `False`.
   - If `a == b`: return `True`.
   - If `n == 1`: return `False` (1-column tables require exact normalized header match).
   - For `n >= 2`:
     - **Numeric-token mismatch guard**: for each column pair `(ca, cb)`, extract `re.findall(r"\d+(?:\.\d+)?", ca)` and `re.findall(r"\d+(?:\.\d+)?", cb)`. If both contain numeric tokens and their lists differ (e.g. `"Step 1"` vs `"Step 2"`), immediately return `False`.
     - Compute per-column `SequenceMatcher(None, ca, cb).ratio()` (two empty strings -> `1.0`; one empty vs non-empty -> `0.0`).
     - Require ALL THREE:
       - `mean_sim >= 0.85`, AND
       - `sum(1 for s in col_sims if s >= 0.80) >= math.ceil(0.75 * n)`, AND
       - **every column similarity `>= 0.65`** (rejects `"输入"` vs `"输出"` `0.50` and `"Input"` vs `"Output"` `0.545` at all column counts!).
3. **Compatibility check (`_tables_compatible(left, right)`)**:
   - Run `normalize_table_columns` on both `left` and `right` before counting columns.
   - Require `left_cols > 0 and right_cols > 0 and left_cols == right_cols`.
   - If both `left_hdr` and `right_hdr` are non-empty: require `_headers_match(left_hdr, right_hdr)`.
4. **Continuation trigger (`_can_merge_table_pair(left, right, *, allow_implicit: bool)`)**:
   - Requires `left.block_type == BlockType.TABLE and right.block_type == BlockType.TABLE` and `_tables_compatible(left, right)`.
   - **Explicit continuation**: returns `True` if `(left.truncated_bottom and (right.truncated_top or right.continued_from_prev))` OR `right.continued_from_prev`.
   - **Implicit multi-page continuation** (when `allow_implicit=True`):
     - **Single-frame same-page guard** (compatible with `openai_vlm.py` stamping all batch `frame_ids` onto every block in a multi-frame batch!):
       - Let `left_fids = left.provenance.frame_ids if left.provenance else []` and `right_fids = right.provenance.frame_ids if right.provenance else []`.
       - Block implicit merging ONLY when provenance proves both sit on the exact same single frame:
         `(len(left_fids) == 1 and len(right_fids) == 1 and left_fids[0] == right_fids[0])` OR `(len(right_fids) == 1 and len(left_fids) >= 1 and right_fids[0] == left_fids[-1])`.
       - Shared multi-frame batch siblings (`len(left_fids) >= 2 and len(right_fids) >= 2`), advancing frames, and absent-provenance continuations are allowed!
     - Qualifies if EITHER:
       - Both `left_hdr` and `right_hdr` (normalized) are non-empty with `len >= 2` and `_headers_match(left_hdr, right_hdr)` is `True`, OR
       - `left.truncated_bottom` is `True` and `not right_hdr` (continuation page omitted headers completely).
5. **Has-new-rows check (`_table_has_unshared_rows(left, right) -> bool`)**:
   - Normalize both tables, strip any leading repeated header row from `right_rows` matching `headers`, and check whether `right_rows` contains at least one normalized row NOT present in `left_rows` (or whether `len(right_rows) > overlap_k` where `overlap_k` is the suffix-prefix row overlap).
   - Used at batch seams so an **identical duplicate table** on an overlapping frame (`_table_has_unshared_rows == False`) is NOT hijacked by implicit healing and continues cleanly to Level 2 `align_overlap()` (`EXACT_DEDUP` / `FUZZY_DEDUP`), while an **unflagged continuation table with overlapping + new rows** IS healed in Level 1 BEFORE `align_overlap()` can drop its new rows or escalate to the LLM arbiter!
6. **`_heal_table(left, right)` upgrades**:
   - Normalize both `left` and `right` via `normalize_table_columns`.
   - Choose `headers = left_hdr if left_hdr else right_hdr`.
   - Strip leading repeated header row from `right_rows` when `headers and right_rows and _headers_match(headers, right_rows[0])`.
   - Deduplicate row-level suffix-prefix overlap (`left_rows[-k:] == right_rows[:k]` using normalized cell tuples).
   - Run `normalize_table_columns(headers, merged_rows)` on the merged output and regenerate `_format_gfm_table(headers, merged_rows)` escaping cells identically to `export/markdown.py:_escape_cell` (`cell.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>").strip()`).

### 3.3 Seam-Level + Post-Stitch Consolidation (`heal_boundary` & `merge_adjacent_tables`)
- In `heal_boundary(left_blocks, right_blocks, *, allow_implicit_table_merge: bool = False)`:
  - Existing default (`allow_implicit_table_merge=False`) preserves 100% backward compatibility for direct unit tests of `heal_boundary()`.
  - When `allow_implicit_table_merge=True` (passed by `DocumentStitcher.stitch()` when `self.config.merge_multipage_tables` is `True`): if `left` and `right` are `TABLE` blocks satisfying `_can_merge_table_pair(left, right, allow_implicit=True)` AND `_table_has_unshared_rows(left, right)`, heals them in Level 1 (`HEALED_SPLIT`) before `align_overlap()` runs!
- `merge_adjacent_tables(blocks: Sequence[DocumentBlock]) -> tuple[list[DocumentBlock], int]`:
  - Iterates `blocks` left-to-right; whenever `out[-1]` and `curr` satisfy `_can_merge_table_pair(out[-1], curr, allow_implicit=True)`, merges `out[-1] = _heal_table(out[-1], curr)` and increments `merged_count`.
  - Called in `DocumentStitcher.stitch()` right AFTER the batch stitching loop and BEFORE `normalize_document_blocks(...)` when `self.config.merge_multipage_tables` is `True`; adds `merged_count` to `healed_boundaries`.

---

## 4. Pillar 2: Static LaTeX Syntax Validation & Report Highlighting (`src/video_scribe/stitching/validators.py`)

### 4.1 `validate_latex_syntax(latex: str) -> tuple[bool, str]`
Single-pass deterministic lexer/validator with exact TeX control-symbol vs control-word tokenization:
1. Strip outer whitespace; if empty -> `(False, "Empty LaTeX equation")`.
2. Reject markdown fences (```` ``` ````) -> `(False, "Unexpected markdown code fence inside LaTeX")`.
3. Strip matching outer `$$...$$` or `$...$` delimiters (once, matching `export/markdown.py:_render_equation`). If stripped body is empty -> `(False, "Empty LaTeX equation")`.
4. **Exact TeX tokenization pass**:
   - Token types: `LBRACE` (`{`), `RBRACE` (`}`), `DOLLAR` (`$`), `CMD` (`\` + `[A-Za-z]+`), `CTRL_SYM` (`\` + single non-letter char such as `\\`, `\{`, `\}`, `\%`, `\$`, `\|`, `\,`, `\;`, `\ `), `CHAR` (any other non-whitespace char), `SPACE` (whitespace).
   - On `\`:
     - If at EOF -> return `(False, "Dangling trailing backslash")` immediately!
     - If next char is ASCII letter -> emit `CMD` consuming `[A-Za-z]+`.
     - Else -> emit `CTRL_SYM` consuming exact 2 chars `s[i : i + 2]`. (Thus `\\{` tokenizes as `CTRL_SYM("\\")` + `LBRACE("{")`, and `\\%` tokenizes as `CTRL_SYM("\\")` + comment `%` — NEVER misparsed as escaped `\{` or `\%`!)
   - On unescaped `%` (not preceded by odd backslash, which is already consumed as `CTRL_SYM("\\%")`): skip until `\n` or EOF.
5. **Structural validation pass over tokens**:
   - Track `brace_depth`, `env_stack`, `left_depth`, and `text_mode_stack` (recording the `brace_depth` at which each `\text{...}`, `\mbox{...}`, `\hbox{...}`, `\textrm{...}`, `\textbf{...}`, `\textit{...}` group opened) plus `text_inline_math_open` (boolean toggling on `$` inside a text-mode group).
   - On `LBRACE`: `brace_depth += 1`.
   - On `RBRACE`:
     - If `brace_depth == 0` -> `(False, "Unmatched closing brace '}'")`.
     - If `text_mode_stack` is non-empty and `brace_depth == text_mode_stack[-1]`:
       - If `text_inline_math_open`: return `(False, "Unclosed '$' inside \\text{...}")`.
       - Pop `text_mode_stack`.
     - `brace_depth -= 1`.
   - On `DOLLAR`:
     - If `text_mode_stack` is non-empty (inside `\text{...}`/`\mbox{...}`): toggle `text_inline_math_open`.
     - Else: return `(False, "Unescaped '$' inside equation body")`.
   - On `CMD`:
     - Text-mode commands (`\text`, `\mbox`, `\hbox`, `\textrm`, `\textbf`, `\textit`): if the next non-space token is `LBRACE`, mark it so `text_mode_stack.append(brace_depth + 1)` when entered.
     - **`\begin` / `\end`**: require next non-space token is `LBRACE` followed by non-empty environment name chars up to matching `RBRACE` (else `(False, "Malformed \\begin or \\end environment")`). Push on `\begin`; on `\end`, verify `env_stack` non-empty and `env_stack[-1] == env` (else `(False, f"Mismatched environment \\end{{{env}}}")`).
     - **`\left` / `\right`**: inspect next non-space token as delimiter:
       - Valid delimiters: `CHAR` in `{"(", ")", "[", "]", "|", ".", "/", "<", ">"}`, `CTRL_SYM` in `{"\\{", "\\}", "\\|"}`, or `CMD` in `{"\\langle", "\\rangle", "\\lfloor", "\\rfloor", "\\lceil", "\\rceil", "\\vert", "\\Vert", "\\lvert", "\\rvert", "\\lVert", "\\rVert", "\\backslash", "\\uparrow", "\\downarrow", "\\updownarrow", "\\Uparrow", "\\Downarrow", "\\Updownarrow", "\\lbrace", "\\rbrace", "\\lbrack", "\\rbrack"}`.
       - Missing/invalid delimiter -> `(False, "Missing or invalid delimiter after \\left/\\right")`.
       - `\left` increments `left_depth`; `\right` decrements `left_depth` (at `0` -> `(False, "Unmatched \\right delimiter")`).
     - **Binary required-argument commands** (`\frac`, `\dfrac`, `\tfrac`, `\binom`, `\dbinom`, `\tbinom`):
       - Run **non-consuming** lookahead `_has_two_latex_args(tokens, next_idx)` verifying 2 valid argument atoms follow (each atom is either a balanced `{...}` group, a non-structural `CMD`/`CTRL_SYM` excluding `{"\\end", "\\right", "\\\\", "\\cr", "\\hline", "\\item", "\\begin", "\\left"}`, or a `CHAR` excluding `{"&", "^", "_"}`). Missing argument -> `(False, f"Command {cmd} missing required argument(s)")`.
6. At EOF:
   - `brace_depth > 0` -> `(False, f"Unclosed brace '{{' ({brace_depth} remaining)")`.
   - `env_stack` non-empty -> `(False, f"Unclosed environment \\begin{{{env_stack[-1]}}}")`.
   - `left_depth > 0` -> `(False, f"Unclosed \\left delimiter ({left_depth} remaining)")`.
7. Otherwise return `(True, "")`.

### 4.2 Integration with `normalizer.py`, `report.py`, and `inspection_report.html`
- `normalize_document_blocks(..., validate_latex: bool = True)`:
  - When `validate_latex=True`, validates every `BlockType.EQUATION` block via `validate_latex_syntax(block.text)`. If invalid, appends `f"Invalid LaTeX syntax on {block.block_id}: {reason}"` to `warnings` (never clears or mutates `block.text`).
- `export/report.py`:
  - `_RISK_TAG_ORDER` adds `"latex_syntax"` and `"reading_order"`.
  - In `_build_blocks`:
    - For every `BlockType.EQUATION`, runs `validate_latex_syntax(block.text)`; if `not ok`, appends `"latex_syntax"` to `risk_tags` and sets `"latex_error": reason` on the block dict (`None` otherwise).
- `export/templates/inspection_report.html`:
  - Add `latex_syntax` (`"公式语法异常"` / `"LaTeX syntax"`) and `reading_order` (`"阅读序异常"` / `"reading order"`) to `I18N.zh.riskTag` / `I18N.en.riskTag`.
  - Style `.tag.r-latex_syntax` (rose) and `.tag.r-reading_order` (amber).
  - Under `case "equation": case "math":` render `h("div", { class: "fig-note math-err", text: ... })` (strictly `textContent`, zero `innerHTML`, zero `"eval"` substring anywhere in CSS/HTML/JS/i18n) when `b.latex_error` is non-empty!

---

## 5. Pillar 3: Reading-Order / Multi-Column Anomaly Detection (`src/video_scribe/stitching/validators.py`)

### 5.1 `detect_reading_order_anomalies(blocks: Sequence[DocumentBlock]) -> list[ReadingOrderAnomaly]`
```python
@dataclass(frozen=True, slots=True)
class ReadingOrderAnomaly:
    block_index: int
    block_id: str
    kind: Literal["heading_numbering_inversion", "interleaved_sentence"]
    detail: str
```
Two conservative deterministic detectors:
1. **Heading Section-Numbering Inversion (`heading_numbering_inversion`)**:
   - Dotted-integer regex: `_DOTTED_SECTION_RE = re.compile(r"^(\d+(?:\.\d+)+)$")`.
   - For each `HEADING` block:
     - First validate `block.heading_numbering.strip()` against `_DOTTED_SECTION_RE` (if set).
     - Else if `block.heading_numbering` is None/empty, check leading `^(\d+(?:\.\d+)+)(?=[\s、:：\-—–)）]|$)` in `block.text.strip()`.
     - Require all integer parts `0 < part < 200` (eliminates years, version strings, and non-numeric appendix IDs).
     - **Part / Appendix Reset**: if `block` is an unnumbered H1 (`block.heading_level == 1` and no dotted section tuple extracted — e.g. `"Appendix A"` or `"Part II"`), reset `prev_num = None` so independent parts/appendices restarting at `1.1` never trigger false inversions!
     - Compare `curr_num` against `prev_num`: if `prev_num is not None` and `curr_num < prev_num`:
       - Emit `ReadingOrderAnomaly(idx, block.block_id, "heading_numbering_inversion", f"Section numbering regressed from {prev_str} to {curr_str}")`.
     - Update `prev_num = curr_num`.
2. **Mid-Sentence Interleaving (`interleaved_sentence`)**:
   - Scan triples `(blocks[i], blocks[i+1], blocks[i+2])`:
     - `blocks[i]` is `PARAGRAPH` (not `truncated_bottom`), `len(text) >= 20`, ends with an ASCII letter or `,`/`;` (not sentence-terminal punctuation `.!?。！？:：;；)）」】"'”’`).
     - `blocks[i+1]` is `HEADING`, `TABLE`, or `FIGURE`.
     - `blocks[i+2]` is `PARAGRAPH` (not `continued_from_prev`), `len(text) >= 15`, starts with lowercase ASCII letter `a-z`.
     - Emit `ReadingOrderAnomaly(i + 2, blocks[i+2].block_id, "interleaved_sentence", ...)`.

### 5.2 Integration with `normalizer.py` & `export/report.py`
- `normalize_document_blocks(..., check_reading_order: bool = True)`:
  - Calls `detect_reading_order_anomalies(blocks)` after `block_id` assignment and appends `f"Possible reading-order anomaly on {a.block_id}: {a.detail}"` to `warnings`.
- `export/report.py` (`_build_blocks`):
  - Calls `detect_reading_order_anomalies(doc.blocks)` and indexes anomalies by **`a.block_index`** (matching `order` in `enumerate(doc.blocks)` so even synthetic documents with empty/duplicate `block_id` get tagged accurately!), attaching `"reading_order"` to `risk_tags`.

---

## 6. Pillar 4: Config & Expanded Synthetic Benchmarks (`config.py` & `benchmark.py`)

### 6.1 `StitchingConfig` (`src/video_scribe/config.py`)
Add 3 backward-compatible boolean flags (all default `True`):
- `merge_multipage_tables: bool = True`
- `validate_latex: bool = True`
- `check_reading_order: bool = True`

### 6.2 `BENCHMARK_SCENARIOS` (`src/video_scribe/benchmark.py`)
Extend `BENCHMARK_SCENARIOS` to 6 scenarios:
```python
BENCHMARK_SCENARIOS: tuple[str, ...] = (
    "page_flip_cursor",
    "scroll_sticky_chrome",
    "scroll_backtrack",
    "segmented_resume_long",
    "photo_sequence_moire",
    "complex_doc_multipage",
)
```
1. **`"photo_sequence_moire"`**:
   - Synthesizes 5 sequential document photos (tilted sheet on dark desk + simulated RGB chroma moire + 1 injected blurry burst retake -> 6 raw input PNGs) and runs `VideoScribePipeline.extract_images(..., dedup_burst=True, dewarp="auto", photo_enhance="auto")` with `batch_size_page=2` and a deterministic ground-truth recognizer covering headings, paragraphs, a 2-page repeated-header table, and a valid LaTeX equation.
   - Verifies 0 burst leaks (`len(result.keyframes) == 5`), multi-page table merged into 1 table (`table_count == 1`), `expected_section_coverage == 1.0`, `duplication_rate == 0.0`, and gates `BenchmarkMetrics.passed` on those checks.
2. **`"complex_doc_multipage"`**:
   - Synthesizes a 4-page complex document image sequence with `batch_size_page = 2` (so the 3-page long table genuinely crosses a batch seam AND merges within a batch!) exercising:
     - A 3-page long table with repeated fuzzy header (`"Parameter"` / `"Description (Notes)"` vs `"Description（Notes）"`) + phantom empty trailing column -> consolidated into 1 uniform table.
     - Valid + intentionally malformed LaTeX (`\begin{cases} x & x > 0`) -> verifies `"Invalid LaTeX syntax"` warning emitted without dropping block text.
     - Deliberate two-column heading numbering inversion (`2.2` before `2.1`) -> verifies `"reading-order anomaly"` warning emitted.
   - Runs `VideoScribePipeline.extract_images(...)` and gates `BenchmarkMetrics.passed` on `expected_section_coverage == 1.0`, `duplication_rate == 0.0`, 1 consolidated table, AND both expected warnings present!

---

## 7. File Ownership Whitelist (Phase 9)

Implementation may touch ONLY:
- `docs/architecture/10-complex-document-contract.md`
- `docs/roadmap.md`
- `src/video_scribe/config.py`
- `src/video_scribe/stitching/validators.py` (new)
- `src/video_scribe/stitching/healer.py`
- `src/video_scribe/stitching/normalizer.py`
- `src/video_scribe/stitching/pipeline.py`
- `src/video_scribe/stitching/__init__.py`
- `src/video_scribe/export/report.py`
- `src/video_scribe/export/templates/inspection_report.html`
- `src/video_scribe/benchmark.py`
- `tests/unit/test_phase9_complex_doc.py` (new)
- `tests/adversarial/test_phase9_adversarial.py` (new)

---

## 8. Acceptance Criteria (Definition of Done)

1. Multi-page tables spanning 2–3+ pages (within a multi-frame batch AND across batch seams, even without `continued_from_prev` and with overlapping rows, NFKC/slight OCR header differences, or phantom trailing empty columns) merge cleanly into 1 uniform table with zero duplicate header rows and zero data loss; identical duplicate tables on overlapping frames preserve `EXACT_DEDUP`; distinct tables on the same single frame or separated by captions/headings or with differing headers (`输入`/`输出`, `Step 1`/`Step 2`) are NEVER falsely merged.
2. `validate_latex_syntax` uses exact control-symbol tokenization (`\\{`, `\\%`), catches unclosed/unmatched braces, mismatched/unclosed `\begin`/`\end`, unmatched/missing-delimiter `\left`/`\right` (accepting `\lvert`/`\rvert`/`\lVert`/`\rVert`), stray `$` outside `\text{}`/`\mbox{}`, dangling `\`, and incomplete `\frac`/`\binom` via non-consuming lookahead, while accepting valid math including half-open intervals `[0, 1)`, `$...$` inside `\text{...}`, and `\\` line breaks.
3. Invalid LaTeX blocks and reading-order anomalies (with H1 part/appendix reset and `block_index` report mapping) emit clear warnings in `MergedDocument.warnings` AND receive `latex_syntax` / `reading_order` risk tags + localized badges and `.math-err` notice in `inspection_report.html` (zero `innerHTML`, zero `"eval"` substring).
4. Both new benchmark scenarios (`photo_sequence_moire`, `complex_doc_multipage`) run fast (`< 5s`) and return `passed=True` with `expected_section_coverage == 1.0`, `duplication_rate == 0.0`, and verified expected warnings/merges.
5. `ruff check src tests` and full `pytest tests/unit tests/adversarial tests/integration` pass 100% with zero frozen-schema changes.
6. Hydrogen independent cold-context code review returns `APPROVE (0 P0, 0 P1)`.
