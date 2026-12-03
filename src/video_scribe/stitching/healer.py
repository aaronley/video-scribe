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
