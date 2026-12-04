"""Level 1 boundary truncation healing for split paragraphs, tables, and code blocks."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from video_scribe.schemas.document_ir import BlockType, DocumentBlock, ProvenanceRef

_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")
_FUZZY_OVERLAP_MIN_NORM_CHARS = 28
_FUZZY_OVERLAP_MIN_SIMILARITY = 0.88


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Strip whitespace/punctuation noise while mapping each normalized char back to ``text``."""
    chars: list[str] = []
    pos_map: list[int] = []
    for idx, ch in enumerate(text):
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("P", "S", "C")):
            continue
        for fc in ch.casefold():
            chars.append(fc)
            pos_map.append(idx)
    return "".join(chars), pos_map


def _find_fuzzy_suffix_prefix_overlap(
    left_text: str,
    right_text: str,
) -> int | None:
    """Return the cut index in ``right_text`` when a long suffix of ``left_text``
    overlaps a prefix of ``right_text`` (tolerating minor OCR punctuation drift).

    Strict safety guards prevent deleting distinct numbered items or non-suffix
    interior matches:
    1. Only a tiny clipped-line fragment (<= 6 normalized chars) may precede the
       matched anchor at the start of ``right_text``, and it must not introduce
       any numeric token missing from the matched suffix of ``left_text``.
    2. The matched region must reach the suffix end of ``left_text`` (at most 4
       trailing normalized chars of OCR drift).
    3. Numeric tokens across the full overlapping prefix ``right_text[:r_orig_end]``
       must match the corresponding suffix of ``left_text`` exactly.
    """
    if len(left_text.strip()) < 40 or len(right_text.strip()) < 40:
        return None
    left_norm, left_map = _normalize_with_map(left_text)
    right_norm, right_map = _normalize_with_map(right_text)
    if (
        len(left_norm) < _FUZZY_OVERLAP_MIN_NORM_CHARS
        or len(right_norm) < _FUZZY_OVERLAP_MIN_NORM_CHARS
    ):
        return None

    anchor_len = 14
    max_r_start = min(6, len(right_norm) - _FUZZY_OVERLAP_MIN_NORM_CHARS)
    best_cut: int | None = None
    best_overlap_len = 0

    for r_start in range(0, max_r_start + 1):
        anchor = right_norm[r_start : r_start + anchor_len]
        if len(anchor) < anchor_len:
            break
        search_from = max(0, len(left_norm) - len(right_norm) - 120)
        pos = left_norm.find(anchor, search_from)
        while pos != -1:
            left_rem = len(left_norm) - pos
            right_rem = len(right_norm) - r_start
            # Match must actually reach the suffix end of left_norm (not an interior hit).
            if left_rem >= _FUZZY_OVERLAP_MIN_NORM_CHARS and left_rem <= right_rem + 4:
                # If right_norm has a tiny leading fragment before r_start, verify it
                # either matches the immediately preceding chars of left_norm or is a
                # tiny non-numeric orphan fragment (<= 4 chars, e.g., half-clipped CJK tail).
                if r_start > 0:
                    prefix_ok = (
                        pos >= r_start and left_norm[pos - r_start : pos] == right_norm[:r_start]
                    ) or (
                        pos > 0
                        and r_start <= 4
                        and not any(ch.isdigit() for ch in right_norm[:r_start])
                    )
                    if not prefix_ok:
                        pos = left_norm.find(anchor, pos + 1)
                        continue
                # Compare left suffix against right prefix window (with small drift slack).
                right_win_len = min(right_rem, left_rem + 6)
                left_seg = left_norm[pos:]
                right_seg = right_norm[r_start : r_start + right_win_len]
                matcher = SequenceMatcher(None, left_seg, right_seg)
                blocks = [b for b in matcher.get_matching_blocks() if b.size > 0]
                if blocks:
                    last_blk = blocks[-1]
                    # Confirm alignment reaches near the true end of left_seg.
                    left_tail_gap = len(left_seg) - (last_blk.a + last_blk.size)
                    if left_tail_gap <= 4:
                        aligned_r_len = last_blk.b + last_blk.size
                        sim = SequenceMatcher(
                            None, left_seg, right_seg[:aligned_r_len]
                        ).ratio()
                        if (
                            aligned_r_len >= _FUZZY_OVERLAP_MIN_NORM_CHARS
                            and sim >= _FUZZY_OVERLAP_MIN_SIMILARITY
                        ):
                            l_orig_start = left_map[max(0, pos - r_start)]
                            r_end_norm = r_start + aligned_r_len
                            r_orig_end = (
                                right_map[r_end_norm]
                                if r_end_norm < len(right_map)
                                else len(right_text)
                            )
                            # Numeric guard checks from index 0 of right_text so distinct
                            # leading numbers ("Step 1:" vs "Step 2:") can never be bypassed.
                            l_nums = _NUM_TOKEN_RE.findall(left_text[l_orig_start:])
                            r_nums = _NUM_TOKEN_RE.findall(right_text[:r_orig_end])
                            if (not l_nums and not r_nums) or l_nums == r_nums:
                                if aligned_r_len > best_overlap_len:
                                    best_overlap_len = aligned_r_len
                                    best_cut = r_orig_end
            pos = left_norm.find(anchor, pos + 1)

    return best_cut


def _merge_fuzzy_overlapping_paragraph(left_text: str, right_text: str, cut_index: int) -> str:
    """Merge ``left_text`` with the non-overlapping tail ``right_text[cut_index:]``."""
    a = left_text.rstrip()
    tail = right_text[cut_index:]
    # Strip leading orphan punctuation/footnote superscripts left right at the seam.
    tail_stripped = tail.lstrip(" \t.,;:!?。，；：！？^")
    if not tail_stripped:
        return a
    if tail.startswith("\n") or tail_stripped.startswith("\n"):
        return f"{a}\n\n{tail_stripped.lstrip()}"
    if a and a[-1] in "。！？":
        return f"{a}\n\n{tail_stripped}"
    if a and _is_cjk(a[-1]) and _is_cjk(tail_stripped[0]):
        return a + tail_stripped
    return f"{a} {tail_stripped}"


@dataclass(slots=True)
class HealBoundaryResult:
    healed: bool
    healed_block: DocumentBlock | None
    remaining_right_blocks: list[DocumentBlock]
    detail: str = ""


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def merge_provenance(
    left: ProvenanceRef | None,
    right: ProvenanceRef | None,
) -> ProvenanceRef | None:
    """Merge two ProvenanceRef instances while preserving frame order and timestamp span."""
    if left is None and right is None:
        return None
    if left is None:
        return right.model_copy(deep=True) if right is not None else None
    if right is None:
        return left.model_copy(deep=True)

    seen: set[str] = set()
    frame_ids: list[str] = []
    for fid in [*left.frame_ids, *right.frame_ids]:
        if fid not in seen:
            seen.add(fid)
            frame_ids.append(fid)

    return ProvenanceRef(
        frame_ids=frame_ids,
        timestamp_start=min(left.timestamp_start, right.timestamp_start),
        timestamp_end=max(left.timestamp_end, right.timestamp_end),
        batch_id=left.batch_id or right.batch_id,
    )


def _merge_overlapping_text(left_text: str, right_text: str, *, separator: str = " ") -> str:
    a = left_text.rstrip()
    b = right_text.lstrip()
    if not a:
        return b
    if not b:
        return a

    max_k = min(len(a), len(b))
    min_k = 6 if max_k >= 6 else max_k
    for k in range(max_k, min_k - 1, -1):
        if a[-k:] == b[:k]:
            return a + b[k:]

    # Also check whitespace-normalized tail/head overlap on word boundaries.
    a_words = a.split()
    b_words = b.split()
    max_w = min(len(a_words), len(b_words))
    for k in range(max_w, 1, -1):
        if a_words[-k:] == b_words[:k]:
            tail = " ".join(b_words[k:])
            return f"{a} {tail}".strip() if tail else a

    if separator == " " and _is_cjk(a[-1]) and _is_cjk(b[0]):
        return a + b
    if separator == " " and a.endswith("-") and b[0].islower():
        return a[:-1] + b
    return f"{a}{separator}{b}"


def _norm_row(row: Sequence[str]) -> tuple[str, ...]:
    return tuple(" ".join(cell.split()).strip().lower() for cell in row)


def _escape_gfm_cell(cell: str) -> str:
    return cell.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>").strip()


def normalize_table_columns(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> tuple[list[str], list[list[str]]]:
    """Trim phantom trailing empty columns and pad ragged rows without dropping non-empty cells."""
    hdr = [str(c) for c in headers]
    body = [[str(c) for c in row] for row in rows]
    if not hdr and not body:
        return [], []

    raw_width = max([len(hdr), *(len(r) for r in body)], default=0)
    while raw_width > 0:
        col_idx = raw_width - 1
        hdr_empty = len(hdr) < raw_width or not hdr[col_idx].strip()
        rows_empty = all(len(r) < raw_width or not r[col_idx].strip() for r in body)
        if hdr_empty and rows_empty:
            raw_width -= 1
            hdr = hdr[:raw_width]
            body = [r[:raw_width] for r in body]
        else:
            break

    if hdr:
        col_count = len(hdr)
        trimmed_body: list[list[str]] = []
        for row in body:
            r = list(row)
            while len(r) > col_count and not r[-1].strip():
                r.pop()
            if len(r) > col_count:
                col_count = len(r)
            trimmed_body.append(r)
        body = trimmed_body
        hdr = hdr + [""] * (col_count - len(hdr))
    else:
        col_count = max((len(r) for r in body), default=0)

    padded_body = [r + [""] * (col_count - len(r)) for r in body]
    return hdr, padded_body


def _norm_header_cell(cell: str) -> str:
    """Normalize a header cell via NFKC, whitespace collapse, and trailing colon strip."""
    nfkc = unicodedata.normalize("NFKC", str(cell))
    collapsed = " ".join(nfkc.split())
    stripped = collapsed.strip().rstrip(":：;；").strip()
    return stripped.casefold()


def _headers_match(
    left_headers: Sequence[str],
    right_headers: Sequence[str],
) -> bool:
    """Conservatively determine whether two table headers represent the same schema."""
    n = len(left_headers)
    if n == 0 or n != len(right_headers):
        return False
    a = [_norm_header_cell(c) for c in left_headers]
    b = [_norm_header_cell(c) for c in right_headers]
    if not any(a) or not any(b):
        return False
    if a == b:
        return True
    if n == 1:
        return False

    col_sims: list[float] = []
    for ca, cb in zip(a, b, strict=True):
        nums_a = _NUM_TOKEN_RE.findall(ca)
        nums_b = _NUM_TOKEN_RE.findall(cb)
        if nums_a and nums_b and nums_a != nums_b:
            return False
        if not ca and not cb:
            sim = 1.0
        elif not ca or not cb:
            sim = 0.0
        else:
            sim = SequenceMatcher(None, ca, cb).ratio()
        if sim < 0.65:
            return False
        col_sims.append(sim)

    mean_sim = sum(col_sims) / float(n)
    strong_cols = sum(1 for s in col_sims if s >= 0.80)
    return mean_sim >= 0.85 and strong_cols >= math.ceil(0.75 * n)


def _format_gfm_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    norm_headers, norm_rows = normalize_table_columns(headers, rows)
    if not norm_headers and not norm_rows:
        return ""
    col_count = len(norm_headers) if norm_headers else max((len(r) for r in norm_rows), default=0)
    if col_count == 0:
        return ""
    hdr = norm_headers if norm_headers else [""] * col_count
    lines = [
        "| " + " | ".join(_escape_gfm_cell(c) for c in hdr) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in norm_rows:
        lines.append("| " + " | ".join(_escape_gfm_cell(c) for c in row) + " |")
    return "\n".join(lines)


def _heal_table(left: DocumentBlock, right: DocumentBlock) -> DocumentBlock:
    left_hdr, left_rows = normalize_table_columns(left.table_headers, left.table_rows)
    right_hdr, right_rows = normalize_table_columns(right.table_headers, right.table_rows)
    headers = left_hdr if left_hdr else right_hdr

    if headers and right_rows and _headers_match(headers, right_rows[0]):
        right_rows = right_rows[1:]

    overlap_k = 0
    max_k = min(len(left_rows), len(right_rows))
    for k in range(max_k, 0, -1):
        if [_norm_row(r) for r in left_rows[-k:]] == [_norm_row(r) for r in right_rows[:k]]:
            overlap_k = k
            break

    merged_rows = left_rows + right_rows[overlap_k:]
    headers, merged_rows = normalize_table_columns(headers, merged_rows)
    if headers or merged_rows:
        merged_text = _format_gfm_table(headers, merged_rows)
    else:
        merged_text = _merge_overlapping_text(left.text, right.text, separator="\n")

    return DocumentBlock(
        block_id=left.block_id,
        block_type=BlockType.TABLE,
        text=merged_text,
        table_headers=headers,
        table_rows=merged_rows,
        truncated_top=left.truncated_top,
        truncated_bottom=right.truncated_bottom,
        continued_from_prev=left.continued_from_prev,
        provenance=merge_provenance(left.provenance, right.provenance),
        confidence=min(left.confidence, right.confidence),
        redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
    )


def _heal_code(left: DocumentBlock, right: DocumentBlock) -> DocumentBlock:
    left_lines = left.text.splitlines()
    right_lines = right.text.splitlines()

    overlap_k = 0
    max_k = min(len(left_lines), len(right_lines))
    for k in range(max_k, 0, -1):
        if [ln.rstrip() for ln in left_lines[-k:]] == [ln.rstrip() for ln in right_lines[:k]]:
            overlap_k = k
            break

    merged_lines = left_lines + right_lines[overlap_k:]
    return DocumentBlock(
        block_id=left.block_id,
        block_type=BlockType.CODE,
        text="\n".join(merged_lines),
        code_language=left.code_language or right.code_language,
        truncated_top=left.truncated_top,
        truncated_bottom=right.truncated_bottom,
        continued_from_prev=left.continued_from_prev,
        provenance=merge_provenance(left.provenance, right.provenance),
        confidence=min(left.confidence, right.confidence),
        redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
    )


def _normalized_table_col_count(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> int:
    if headers:
        return len(headers)
    return max((len(r) for r in rows), default=0)


def _tables_compatible(left: DocumentBlock, right: DocumentBlock) -> bool:
    left_hdr, left_rows = normalize_table_columns(left.table_headers, left.table_rows)
    right_hdr, right_rows = normalize_table_columns(right.table_headers, right.table_rows)
    left_cols = _normalized_table_col_count(left_hdr, left_rows)
    right_cols = _normalized_table_col_count(right_hdr, right_rows)
    if left_cols <= 0 or right_cols <= 0 or left_cols != right_cols:
        return False
    if left_hdr and right_hdr and not _headers_match(left_hdr, right_hdr):
        return False
    return True


def _is_same_single_frame(left: DocumentBlock, right: DocumentBlock) -> bool:
    left_fids = left.provenance.frame_ids if left.provenance else []
    right_fids = right.provenance.frame_ids if right.provenance else []
    if len(left_fids) == 1 and len(right_fids) == 1 and left_fids[0] == right_fids[0]:
        return True
    if len(right_fids) == 1 and len(left_fids) >= 1 and right_fids[0] == left_fids[-1]:
        return True
    return False


def _can_merge_table_pair(
    left: DocumentBlock,
    right: DocumentBlock,
    *,
    allow_implicit: bool,
) -> bool:
    if left.block_type != BlockType.TABLE or right.block_type != BlockType.TABLE:
        return False
    if not _tables_compatible(left, right):
        return False
    if (left.truncated_bottom and (right.truncated_top or right.continued_from_prev)) or (
        right.continued_from_prev
    ):
        return True
    if not allow_implicit:
        return False
    if _is_same_single_frame(left, right):
        return False

    left_hdr, _ = normalize_table_columns(left.table_headers, left.table_rows)
    right_hdr, _ = normalize_table_columns(right.table_headers, right.table_rows)
    if left_hdr and right_hdr and len(left_hdr) >= 2 and _headers_match(left_hdr, right_hdr):
        return True
    if left.truncated_bottom and not right_hdr:
        return True
    return False


def _table_has_unshared_rows(left: DocumentBlock, right: DocumentBlock) -> bool:
    """Return True if ``right`` contributes at least one data row not already in ``left``."""
    left_hdr, left_rows = normalize_table_columns(left.table_headers, left.table_rows)
    right_hdr, right_rows = normalize_table_columns(right.table_headers, right.table_rows)
    headers = left_hdr if left_hdr else right_hdr
    if headers and right_rows and _headers_match(headers, right_rows[0]):
        right_rows = right_rows[1:]
    if not right_rows:
        return False
    left_norm_set = {_norm_row(r) for r in left_rows}
    return any(_norm_row(r) not in left_norm_set for r in right_rows)


def _can_heal_pair(
    left: DocumentBlock,
    right: DocumentBlock,
    *,
    allow_implicit_table_merge: bool = False,
) -> bool:
    if left.block_type != right.block_type:
        return False
    healable_types = {
        BlockType.PARAGRAPH,
        BlockType.CALLOUT,
        BlockType.FOOTNOTE,
        BlockType.LIST,
        BlockType.TABLE,
        BlockType.CODE,
        BlockType.EQUATION,
    }
    if left.block_type not in healable_types:
        return False
    if left.block_type == BlockType.TABLE:
        if _can_merge_table_pair(left, right, allow_implicit=False):
            return True
        if allow_implicit_table_merge:
            return _can_merge_table_pair(
                left, right, allow_implicit=True
            ) and _table_has_unshared_rows(left, right)
        return False
    if left.truncated_bottom and (right.truncated_top or right.continued_from_prev):
        return True
    return False


def heal_boundary(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    allow_implicit_table_merge: bool = False,
) -> HealBoundaryResult:
    """Attempt Level 1 healing between left_blocks[-1] and right_blocks[0]."""
    if not left_blocks or not right_blocks:
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )

    left = left_blocks[-1]
    right = right_blocks[0]
    if not _can_heal_pair(
        left, right, allow_implicit_table_merge=allow_implicit_table_merge
    ):
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )

    if left.block_type == BlockType.TABLE:
        merged = _heal_table(left, right)
        detail = f"Healed split table ({len(merged.table_rows)} rows)"
    elif left.block_type == BlockType.CODE:
        merged = _heal_code(left, right)
        detail = f"Healed split code block ({left.code_language or 'plain'})"
    else:
        sep = "\n" if left.block_type in {BlockType.LIST, BlockType.EQUATION} else " "
        merged_text = _merge_overlapping_text(left.text, right.text, separator=sep)
        merged = DocumentBlock(
            block_id=left.block_id,
            block_type=left.block_type,
            text=merged_text,
            equation_display=left.equation_display,
            truncated_top=left.truncated_top,
            truncated_bottom=right.truncated_bottom,
            continued_from_prev=left.continued_from_prev,
            provenance=merge_provenance(left.provenance, right.provenance),
            confidence=min(left.confidence, right.confidence),
            redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
        )
        detail = f"Healed split {left.block_type.value}"

    return HealBoundaryResult(
        healed=True,
        healed_block=merged,
        remaining_right_blocks=list(right_blocks[1:]),
        detail=detail,
    )


def heal_implicit_paragraph_overlap(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
) -> HealBoundaryResult:
    """Fallback overlap seam trimmer when VLM omits truncation flags on long merged blocks."""
    if not left_blocks or not right_blocks:
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )
    left = left_blocks[-1]
    right = right_blocks[0]
    if left.block_type != right.block_type or left.block_type not in {
        BlockType.PARAGRAPH,
        BlockType.CALLOUT,
    }:
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )
    fuzzy_cut = _find_fuzzy_suffix_prefix_overlap(left.text, right.text)
    if fuzzy_cut is None:
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )
    merged_text = _merge_fuzzy_overlapping_paragraph(left.text, right.text, fuzzy_cut)
    merged = DocumentBlock(
        block_id=left.block_id,
        block_type=left.block_type,
        text=merged_text,
        truncated_top=left.truncated_top,
        truncated_bottom=right.truncated_bottom,
        continued_from_prev=left.continued_from_prev,
        provenance=merge_provenance(left.provenance, right.provenance),
        confidence=min(left.confidence, right.confidence),
        redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
    )
    return HealBoundaryResult(
        healed=True,
        healed_block=merged,
        remaining_right_blocks=list(right_blocks[1:]),
        detail=f"Trimmed overlapping {left.block_type.value} prefix across boundary",
    )


def merge_adjacent_tables(
    blocks: Sequence[DocumentBlock],
) -> tuple[list[DocumentBlock], int]:
    """Consolidate adjacent multi-page table blocks left-to-right."""
    out: list[DocumentBlock] = []
    merged_count = 0
    for block in blocks:
        if out and _can_merge_table_pair(out[-1], block, allow_implicit=True):
            out[-1] = _heal_table(out[-1], block)
            merged_count += 1
        else:
            out.append(block.model_copy(deep=True))
    return out, merged_count
