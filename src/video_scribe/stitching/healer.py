"""Level 1 boundary truncation healing for split paragraphs, tables, and code blocks."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from video_scribe.schemas.document_ir import BlockType, DocumentBlock, ProvenanceRef

_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)*")
_FUZZY_OVERLAP_MIN_NORM_CHARS = 28
_FUZZY_OVERLAP_MIN_SIMILARITY = 0.88
_MULTI_OVERLAP_MAX_BLOCKS = 6
_SINGLE_OVERLAP_ANCHOR_TYPES = frozenset({BlockType.PARAGRAPH, BlockType.CALLOUT})
_MULTI_OVERLAP_WINDOW_TYPES = frozenset(
    {
        BlockType.PARAGRAPH,
        BlockType.CALLOUT,
        BlockType.HEADING,
        BlockType.FOOTNOTE,
    }
)
_SENTENCE_END_CHARS = frozenset("。！？.!?")
_SEAM_NOISE_CHARS = frozenset(" \t.,;:!?。，；：！？^")
_CJK_NEGATION_CHARS = frozenset("不非无未没勿别反否莫無沒別")


def _combine_confidence(left: float | None, right: float | None) -> float | None:
    """Combine optional confidences conservatively without fabricating certainty."""
    if left is None and right is None:
        return None
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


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


def _safe_right_orig_end(right_text: str, right_map: list[int], r_end_norm: int) -> int:
    """Map normalized end offset back to ``right_text`` without splitting casefold expansions."""
    n_map = len(right_map)
    if r_end_norm >= n_map:
        return len(right_text)
    if r_end_norm > 0 and right_map[r_end_norm] == right_map[r_end_norm - 1]:
        prev_orig = right_map[r_end_norm - 1]
        while r_end_norm < n_map and right_map[r_end_norm] == prev_orig:
            r_end_norm += 1
        if r_end_norm >= n_map:
            return len(right_text)
    return right_map[r_end_norm]


def _splits_numeric_token(text: str, idx: int) -> bool:
    """Return True if slicing ``text`` at ``idx`` splits a numeric or version token."""
    if idx <= 0 or idx >= len(text):
        return False
    if text[idx - 1].isdigit() and text[idx].isdigit():
        return True
    if (
        text[idx - 1].isdigit()
        and text[idx] == "."
        and idx + 1 < len(text)
        and text[idx + 1].isdigit()
    ):
        return True
    if (
        text[idx - 1] == "."
        and text[idx].isdigit()
        and idx >= 2
        and text[idx - 2].isdigit()
    ):
        return True
    return any(m.start() < idx < m.end() for m in _NUM_TOKEN_RE.finditer(text))


def _has_adjacent_decimal_continuation(text: str, idx: int) -> bool:
    """Return True if ``idx`` sits right before or after a ``.digit`` continuation."""
    if idx < 0 or idx > len(text):
        return False
    if idx + 1 < len(text) and text[idx] == "." and text[idx + 1].isdigit():
        return True
    if 0 < idx < len(text) and text[idx - 1] == "." and text[idx].isdigit():
        return True
    return False


def _splits_ascii_word(text: str, idx: int) -> bool:
    """Return True if ``idx`` splits inside a contiguous ASCII alphanumeric word."""
    return (
        0 < idx < len(text)
        and text[idx - 1].isascii()
        and text[idx - 1].isalnum()
        and text[idx].isascii()
        and text[idx].isalnum()
    )


def _lstrip_seam_noise(tail: str) -> str:
    """Strip leading seam whitespace/punctuation while preserving leading ``.digit`` decimals."""
    idx = 0
    n = len(tail)
    while idx < n and tail[idx] in _SEAM_NOISE_CHARS:
        if tail[idx] == "." and idx + 1 < n and tail[idx + 1].isdigit():
            break
        idx += 1
    return tail[idx:]


def _find_fuzzy_suffix_prefix_overlap_span(
    left_text: str,
    right_text: str,
) -> tuple[int, int, int] | None:
    """Return ``(l_orig_start, r_orig_end, r_start_norm)`` when a long suffix of
    ``left_text`` overlaps a prefix of ``right_text`` (tolerating minor OCR drift).

    Strict safety guards prevent deleting distinct numbered items, negation/label
    prefixes, or non-suffix interior matches:
    1. Only a tiny clipped-line fragment (<= 6 normalized chars) may precede the
       matched anchor at the start of ``right_text``, and it must match
       ``left_norm`` directly (with a narrow fallback only for repeated/adjacent
       non-negation CJK clipped fragments <= 3 chars).
    2. The matched region must reach the suffix end of ``left_text`` (at most 4
       trailing normalized chars of OCR drift).
    3. Numeric/version tokens across the full overlapping prefix
       ``right_text[:r_orig_end]`` must match ``left_text[l_orig_start:]``
       exactly, and cut offsets may never split a multi-segment number or touch
       a ``.digit`` continuation.
    4. Unicode ``casefold()`` multi-char expansions never produce invalid or
       mid-character slice offsets.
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
    best_span: tuple[int, int, int] | None = None
    best_overlap_len = 0

    def _evaluate_candidate(pos: int, r_start: int, *, require_head_sim: bool = False) -> None:
        nonlocal best_span, best_overlap_len
        left_rem = len(left_norm) - pos
        right_rem = len(right_norm) - r_start
        len_slack = min(12, max(4, int(left_rem * 0.02)))
        # Match must actually reach the suffix end of left_norm (not an interior hit).
        if left_rem < _FUZZY_OVERLAP_MIN_NORM_CHARS or left_rem > right_rem + len_slack:
            return
        if r_start > 0:
            lead = right_norm[:r_start]
            exact_lead = pos >= r_start and left_norm[pos - r_start : pos] == lead
            # Only allow non-exact lead for narrow CJK clipped scroll fragments
            # already present near the seam in left_norm (never Latin/Roman/negations).
            cjk_clip_ok = (
                pos > 0
                and r_start <= 3
                and all(_is_cjk(ch) for ch in lead)
                and not any(ch in _CJK_NEGATION_CHARS for ch in lead)
                and (
                    (
                        right_norm[r_start : r_start * 2] == lead
                        and lead in left_norm[max(0, pos - 16) : pos + r_start]
                    )
                    or lead in left_norm[max(0, pos - 16) : pos]
                )
            )
            if not (exact_lead or cjk_clip_ok):
                return
        drift_slack = min(24, max(6, int(left_rem * 0.03)))
        right_win_len = min(right_rem, left_rem + drift_slack)
        left_seg = left_norm[pos:]
        right_seg = right_norm[r_start : r_start + right_win_len]
        if require_head_sim:
            head_matcher = SequenceMatcher(
                None, left_seg[:anchor_len], right_seg[:anchor_len]
            )
            if head_matcher.ratio() < 0.75:
                return
            head_blocks = [b for b in head_matcher.get_matching_blocks() if b.size > 0]
            if (
                not head_blocks
                or head_blocks[0].a > 1
                or head_blocks[0].b > 1
                or head_blocks[0].a != head_blocks[0].b
                or head_blocks[0].size < 4
            ):
                return
        matcher = SequenceMatcher(None, left_seg, right_seg)
        blocks = [b for b in matcher.get_matching_blocks() if b.size > 0]
        if not blocks:
            return
        last_blk = blocks[-1]
        left_tail_gap = len(left_seg) - (last_blk.a + last_blk.size)
        if left_tail_gap > 4:
            return
        aligned_r_len = last_blk.b + last_blk.size
        if aligned_r_len < _FUZZY_OVERLAP_MIN_NORM_CHARS:
            return
        sim = SequenceMatcher(None, left_seg, right_seg[:aligned_r_len]).ratio()
        if sim < _FUZZY_OVERLAP_MIN_SIMILARITY:
            return
        l_orig_start = left_map[max(0, pos - r_start)]
        if require_head_sim and _splits_ascii_word(left_text, l_orig_start):
            return
        r_end_norm = r_start + aligned_r_len
        r_orig_end = _safe_right_orig_end(right_text, right_map, r_end_norm)
        if (
            _splits_numeric_token(left_text, l_orig_start)
            or _splits_numeric_token(right_text, r_orig_end)
            or _has_adjacent_decimal_continuation(left_text, l_orig_start)
            or _has_adjacent_decimal_continuation(right_text, r_orig_end)
        ):
            return
        # Numeric guard checks from index 0 of right_text so distinct
        # leading numbers ("Step 1:" vs "Step 2:") can never be bypassed.
        l_nums = _NUM_TOKEN_RE.findall(left_text[l_orig_start:])
        r_nums = _NUM_TOKEN_RE.findall(right_text[:r_orig_end])
        if l_nums == r_nums:
            if aligned_r_len > best_overlap_len:
                best_overlap_len = aligned_r_len
                best_span = (l_orig_start, r_orig_end, r_start)

    search_from = max(0, len(left_norm) - len(right_norm) - 120)
    for r_start in range(0, max_r_start + 1):
        anchor = right_norm[r_start : r_start + anchor_len]
        if len(anchor) < anchor_len:
            break
        pos = left_norm.find(anchor, search_from)
        while pos != -1:
            _evaluate_candidate(pos, r_start)
            pos = left_norm.find(anchor, pos + 1)

    # Secondary anchor probe tolerates a minor 1-3 char OCR typo inside the
    # opening 14 chars while still enforcing full prefix-from-0 alignment.
    if best_span is None and len(right_norm) >= anchor_len * 2:
        probe = anchor_len
        anchor2 = right_norm[probe : probe + anchor_len]
        pos2 = left_norm.find(anchor2, search_from)
        while pos2 != -1:
            if pos2 >= probe:
                _evaluate_candidate(pos2 - probe, 0, require_head_sim=True)
            pos2 = left_norm.find(anchor2, pos2 + 1)

    return best_span


def _find_fuzzy_suffix_prefix_overlap(
    left_text: str,
    right_text: str,
) -> int | None:
    """Return the cut index in ``right_text`` when a long suffix of ``left_text``
    overlaps a prefix of ``right_text`` (tolerating minor OCR punctuation drift)."""
    span = _find_fuzzy_suffix_prefix_overlap_span(left_text, right_text)
    return span[1] if span is not None else None


def _merge_fuzzy_overlapping_paragraph(left_text: str, right_text: str, cut_index: int) -> str:
    """Merge ``left_text`` with the non-overlapping tail ``right_text[cut_index:]``."""
    a = left_text.rstrip()
    tail = right_text[cut_index:]
    # Strip leading orphan punctuation/footnote superscripts left right at the seam.
    tail_stripped = _lstrip_seam_noise(tail)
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
    replaced_left_count: int = 1
    replacement_left_blocks: list[DocumentBlock] | None = None
    dropped_right_blocks: int = 1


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
        confidence=_combine_confidence(left.confidence, right.confidence),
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
        confidence=_combine_confidence(left.confidence, right.confidence),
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
            confidence=_combine_confidence(left.confidence, right.confidence),
            redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
        )
        detail = f"Healed split {left.block_type.value}"

    return HealBoundaryResult(
        healed=True,
        healed_block=merged,
        remaining_right_blocks=list(right_blocks[1:]),
        detail=detail,
    )


def _join_blocks_with_spans(
    blocks: Sequence[DocumentBlock],
) -> tuple[str, list[tuple[int, int]]]:
    """Concatenate block texts with ``\\n\\n`` and return exact ``[start, end)`` spans."""
    parts: list[str] = []
    spans: list[tuple[int, int]] = []
    cursor = 0
    for idx, blk in enumerate(blocks):
        if idx > 0:
            parts.append("\n\n")
            cursor += 2
        start = cursor
        parts.append(blk.text)
        cursor += len(blk.text)
        spans.append((start, cursor))
    return "".join(parts), spans


def _collect_left_prose_window(
    left_blocks: Sequence[DocumentBlock],
    *,
    max_blocks: int,
) -> list[DocumentBlock]:
    window: list[DocumentBlock] = []
    for blk in reversed(left_blocks):
        if len(window) >= max_blocks:
            break
        if blk.block_type not in _MULTI_OVERLAP_WINDOW_TYPES:
            break
        window.append(blk)
    window.reverse()
    return window


def _collect_right_prose_window(
    right_blocks: Sequence[DocumentBlock],
    *,
    max_blocks: int,
) -> list[DocumentBlock]:
    window: list[DocumentBlock] = []
    for blk in right_blocks:
        if len(window) >= max_blocks:
            break
        if blk.block_type not in _MULTI_OVERLAP_WINDOW_TYPES:
            break
        window.append(blk)
    return window


def _is_clean_left_cut(left_text: str, l_orig_start: int) -> bool:
    if l_orig_start <= 0:
        return True
    prefix = left_text[:l_orig_start]
    if prefix.endswith("\n"):
        return True
    stripped = prefix.rstrip()
    return not stripped or stripped[-1] in _SENTENCE_END_CHARS


def _heal_many_left_to_one_right(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    max_window_blocks: int,
) -> HealBoundaryResult | None:
    right = right_blocks[0]
    if right.block_type not in _SINGLE_OVERLAP_ANCHOR_TYPES or len(left_blocks) < 2:
        return None
    left_win = _collect_left_prose_window(left_blocks, max_blocks=max_window_blocks)
    if len(left_win) < 2 or not any(
        b.block_type in _SINGLE_OVERLAP_ANCHOR_TYPES for b in left_win
    ):
        return None
    left_cat, left_spans = _join_blocks_with_spans(left_win)
    span = _find_fuzzy_suffix_prefix_overlap_span(left_cat, right.text)
    if span is None:
        return None
    l_orig_start, cut_idx, _r_start = span
    first_idx = len(left_win) - 1
    for idx, (_s, end) in enumerate(left_spans):
        if l_orig_start < end:
            first_idx = idx
            break
    # Must span >= 2 left blocks (1-to-1 is handled by the single-block path).
    if first_idx >= len(left_win) - 1:
        return None

    matched_count = len(left_win) - first_idx
    replacement = [blk.model_copy(deep=True) for blk in left_win[first_idx:]]
    for blk in replacement:
        blk.provenance = merge_provenance(blk.provenance, right.provenance)
        blk.redaction_uncertain = blk.redaction_uncertain or right.redaction_uncertain

    tail = right.text[cut_idx:]
    tail_stripped = _lstrip_seam_noise(tail)
    if tail_stripped:
        last_left = replacement[-1]
        last_text = last_left.text.rstrip()
        ends_sentence = bool(last_text) and last_text[-1] in _SENTENCE_END_CHARS
        if (
            last_left.block_type in _SINGLE_OVERLAP_ANCHOR_TYPES
            and not tail.startswith("\n")
            and not tail_stripped.startswith("\n")
            and not ends_sentence
        ):
            last_left.text = _merge_fuzzy_overlapping_paragraph(
                last_left.text, right.text, cut_idx
            )
            last_left.truncated_bottom = right.truncated_bottom
            last_left.confidence = _combine_confidence(last_left.confidence, right.confidence)
        else:
            remainder = right.model_copy(deep=True)
            remainder.text = tail_stripped.lstrip()
            remainder.truncated_top = False
            remainder.continued_from_prev = False
            replacement.append(remainder)

    return HealBoundaryResult(
        healed=True,
        healed_block=replacement[-1],
        remaining_right_blocks=list(right_blocks[1:]),
        detail=(
            f"Trimmed overlapping {right.block_type.value} prefix across "
            f"{matched_count} trailing blocks"
        ),
        replaced_left_count=matched_count,
        replacement_left_blocks=replacement,
        dropped_right_blocks=1,
    )


def _heal_one_left_to_many_right(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    max_window_blocks: int,
) -> HealBoundaryResult | None:
    left = left_blocks[-1]
    if left.block_type not in _SINGLE_OVERLAP_ANCHOR_TYPES or len(right_blocks) < 2:
        return None
    right_win = _collect_right_prose_window(right_blocks, max_blocks=max_window_blocks)
    if len(right_win) < 2 or not any(
        b.block_type in _SINGLE_OVERLAP_ANCHOR_TYPES for b in right_win
    ):
        return None
    right_cat, right_spans = _join_blocks_with_spans(right_win)
    span = _find_fuzzy_suffix_prefix_overlap_span(left.text, right_cat)
    if span is None:
        return None
    l_orig_start, cut_idx, r_start = span
    last_idx = -1
    for idx, (start, _end) in enumerate(right_spans):
        if start < cut_idx:
            last_idx = idx
    # Must span >= 2 right blocks.
    if last_idx < 1:
        return None

    # Prefer keeping the cleaner multi-block right structure when the overlap
    # starts cleanly at index 0 of right_win[0] and at a clean boundary in left.
    if r_start == 0 and _is_clean_left_cut(left.text, l_orig_start):
        replacement: list[DocumentBlock] = []
        left_prefix = left.text[:l_orig_start].rstrip()
        if left_prefix:
            trimmed_left = left.model_copy(deep=True)
            trimmed_left.text = left_prefix
            trimmed_left.truncated_bottom = False
            replacement.append(trimmed_left)
        for idx in range(last_idx + 1):
            r_copy = right_win[idx].model_copy(deep=True)
            r_copy.provenance = merge_provenance(left.provenance, r_copy.provenance)
            r_copy.redaction_uncertain = (
                left.redaction_uncertain or r_copy.redaction_uncertain
            )
            if not replacement:
                r_copy.block_id = left.block_id
            replacement.append(r_copy)
        return HealBoundaryResult(
            healed=True,
            healed_block=replacement[-1],
            remaining_right_blocks=list(right_blocks[last_idx + 1 :]),
            detail=(
                f"Resolved 1-to-{last_idx + 1} overlapping {left.block_type.value} "
                "boundary (preserved structured right blocks)"
            ),
            replaced_left_count=1,
            replacement_left_blocks=replacement,
            dropped_right_blocks=last_idx + 1,
        )

    # Otherwise keep left intact (never slice mid-sentence) and trim covered right blocks.
    merged_left = left.model_copy(deep=True)
    for idx in range(last_idx + 1):
        merged_left.provenance = merge_provenance(
            merged_left.provenance, right_win[idx].provenance
        )
        merged_left.redaction_uncertain = (
            merged_left.redaction_uncertain or right_win[idx].redaction_uncertain
        )
        merged_left.confidence = _combine_confidence(
            merged_left.confidence, right_win[idx].confidence
        )

    last_right = right_win[last_idx]
    local_cut = max(0, min(len(last_right.text), cut_idx - right_spans[last_idx][0]))
    local_tail = last_right.text[local_cut:]
    local_tail_stripped = _lstrip_seam_noise(local_tail)
    remaining = list(right_blocks[last_idx + 1 :])
    dropped_count = last_idx + 1

    if local_tail_stripped:
        left_stripped = merged_left.text.rstrip()
        ends_sentence = bool(left_stripped) and left_stripped[-1] in _SENTENCE_END_CHARS
        if (
            last_right.block_type in _SINGLE_OVERLAP_ANCHOR_TYPES
            and not local_tail.startswith("\n")
            and not local_tail_stripped.startswith("\n")
            and not ends_sentence
        ):
            merged_left.text = _merge_fuzzy_overlapping_paragraph(
                merged_left.text, last_right.text, local_cut
            )
            merged_left.truncated_bottom = last_right.truncated_bottom
        else:
            trimmed_right = last_right.model_copy(deep=True)
            trimmed_right.text = local_tail_stripped.lstrip()
            trimmed_right.truncated_top = False
            trimmed_right.continued_from_prev = False
            remaining.insert(0, trimmed_right)
            dropped_count = last_idx
    else:
        merged_left.truncated_bottom = last_right.truncated_bottom

    return HealBoundaryResult(
        healed=True,
        healed_block=merged_left,
        remaining_right_blocks=remaining,
        detail=(
            f"Trimmed {last_idx + 1} overlapping right blocks against "
            f"{left.block_type.value} suffix"
        ),
        replaced_left_count=1,
        replacement_left_blocks=[merged_left],
        dropped_right_blocks=dropped_count,
    )


def heal_implicit_paragraph_overlap(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
    *,
    max_window_blocks: int = _MULTI_OVERLAP_MAX_BLOCKS,
) -> HealBoundaryResult:
    """Fallback overlap seam trimmer when VLM omits truncation flags on long merged blocks.

    Supports 1-to-1 single-block overlap as well as multi-block window overlap
    (many trailing blocks vs. one merged right block, and one merged left block
    vs. multiple leading right blocks).
    """
    if not left_blocks or not right_blocks:
        return HealBoundaryResult(
            healed=False,
            healed_block=None,
            remaining_right_blocks=list(right_blocks),
        )
    left = left_blocks[-1]
    right = right_blocks[0]
    if (
        left.block_type == right.block_type
        and left.block_type in _SINGLE_OVERLAP_ANCHOR_TYPES
    ):
        fuzzy_cut = _find_fuzzy_suffix_prefix_overlap(left.text, right.text)
        if fuzzy_cut is not None:
            merged_text = _merge_fuzzy_overlapping_paragraph(
                left.text, right.text, fuzzy_cut
            )
            merged = DocumentBlock(
                block_id=left.block_id,
                block_type=left.block_type,
                text=merged_text,
                truncated_top=left.truncated_top,
                truncated_bottom=right.truncated_bottom,
                continued_from_prev=left.continued_from_prev,
                provenance=merge_provenance(left.provenance, right.provenance),
                confidence=_combine_confidence(left.confidence, right.confidence),
                redaction_uncertain=left.redaction_uncertain or right.redaction_uncertain,
            )
            return HealBoundaryResult(
                healed=True,
                healed_block=merged,
                remaining_right_blocks=list(right_blocks[1:]),
                detail=f"Trimmed overlapping {left.block_type.value} prefix across boundary",
                replaced_left_count=1,
                replacement_left_blocks=None,
                dropped_right_blocks=1,
            )

    many_to_one = _heal_many_left_to_one_right(
        left_blocks, right_blocks, max_window_blocks=max_window_blocks
    )
    if many_to_one is not None:
        return many_to_one

    one_to_many = _heal_one_left_to_many_right(
        left_blocks, right_blocks, max_window_blocks=max_window_blocks
    )
    if one_to_many is not None:
        return one_to_many

    return HealBoundaryResult(
        healed=False,
        healed_block=None,
        remaining_right_blocks=list(right_blocks),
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
