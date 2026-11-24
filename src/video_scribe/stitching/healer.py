"""Level 1 boundary truncation healing for split paragraphs, tables, and code blocks."""

from __future__ import annotations

from dataclasses import dataclass

from video_scribe.schemas.document_ir import BlockType, DocumentBlock, ProvenanceRef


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


def _norm_row(row: list[str]) -> tuple[str, ...]:
    return tuple(" ".join(cell.split()).strip().lower() for cell in row)


def _format_gfm_table(headers: list[str], rows: list[list[str]]) -> str:
    if not headers and not rows:
        return ""
    col_count = max(
        [len(headers), *(len(r) for r in rows)],
        default=0,
    )
    if col_count == 0:
        return ""
    hdr = headers if headers else [""] * col_count
    hdr_padded = hdr + [""] * (col_count - len(hdr))
    lines = [
        "| " + " | ".join(hdr_padded) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in rows:
        padded = row + [""] * (col_count - len(row))
        lines.append("| " + " | ".join(padded) + " |")
    return "\n".join(lines)


def _heal_table(left: DocumentBlock, right: DocumentBlock) -> DocumentBlock:
    headers = list(left.table_headers) if left.table_headers else list(right.table_headers)
    left_rows = [list(r) for r in left.table_rows]
    right_rows = [list(r) for r in right.table_rows]

    if headers and right_rows and _norm_row(right_rows[0]) == _norm_row(headers):
        right_rows = right_rows[1:]

    overlap_k = 0
    max_k = min(len(left_rows), len(right_rows))
    for k in range(max_k, 0, -1):
        if [_norm_row(r) for r in left_rows[-k:]] == [_norm_row(r) for r in right_rows[:k]]:
            overlap_k = k
            break

    merged_rows = left_rows + right_rows[overlap_k:]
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
    )


def _table_col_count(block: DocumentBlock) -> int:
    if block.table_headers:
        return len(block.table_headers)
    return max((len(r) for r in block.table_rows), default=0)


def _tables_compatible(left: DocumentBlock, right: DocumentBlock) -> bool:
    if left.table_headers and right.table_headers:
        if _norm_row(left.table_headers) != _norm_row(right.table_headers):
            return False
    left_cols = _table_col_count(left)
    right_cols = _table_col_count(right)
    if left_cols > 0 and right_cols > 0 and left_cols != right_cols:
        return False
    return True


def _can_heal_pair(left: DocumentBlock, right: DocumentBlock) -> bool:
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
    if left.block_type == BlockType.TABLE and not _tables_compatible(left, right):
        return False
    if left.truncated_bottom and (right.truncated_top or right.continued_from_prev):
        return True
    if left.block_type == BlockType.TABLE and right.continued_from_prev:
        return True
    return False


def heal_boundary(
    left_blocks: list[DocumentBlock],
    right_blocks: list[DocumentBlock],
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
    if not _can_heal_pair(left, right):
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
        )
        detail = f"Healed split {left.block_type.value}"

    return HealBoundaryResult(
        healed=True,
        healed_block=merged,
        remaining_right_blocks=list(right_blocks[1:]),
        detail=detail,
    )
