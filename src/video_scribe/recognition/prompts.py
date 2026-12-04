"""VLM prompt engineering and sequential-anchor context construction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
)
from video_scribe.schemas.video import KeyframeRecord

SYSTEM_PROMPT = """\
You are Video-Scribe's document recognition engine. You receive several ordered keyframe \
images captured from ONE screen recording or an ordered sequence of document photos/screenshots \
showing a single document. Transcribe every readable document block into strict JSON.

OUTPUT CONTRACT
Return EXACTLY one JSON object and nothing else. No markdown fences, no commentary.
{"blocks": [ ... ]}

Each block is one of:
- {"type":"heading","text":"Section title","heading_level":1,"numbering":"2.1"|null}
- {"type":"paragraph","text":"..."}
- {"type":"list","text":"- item one\\n- item two"}   // keep Markdown list markers
- {"type":"table","headers":["A","B"],"rows":[["1","2"]],
   "truncated_top":false,"truncated_bottom":false}
- {"type":"code","language":"python","text":"raw source without fences"}
- {"type":"equation","latex":"raw LaTeX without $ delimiters","display":true}
- {"type":"figure","figure_type":"flowchart|chart|diagram|screenshot",
   "description":"what the figure shows","bbox":[x1,y1,x2,y2],"frame_index":0,
   "mermaid_code":"optional Mermaid source"|null}
- {"type":"callout","text":"..."}
- {"type":"footnote","text":"..."}

HARD RULES
1. Reading order: top-to-bottom, left-to-right through the document, never the UI chrome.
2. Ignore browser tabs, address bars, taskbars, menus, scrollbars, cursors, clocks, \
notifications, camera bezels, paper borders, desk surfaces, shadows, and repeated book/PDF \
running page headers or footers. Never transcribe them and never let them become blocks.
3. Never invent content that is not visibly readable. If a character is ambiguous, use the \
most plausible reading and lower the optional "confidence" value (0.0-1.0).
4. Scrolling overlap: the same paragraph, table row or code line may appear in consecutive \
frames. Emit each logical block ONCE. Do not repeat content listed in the anchor context.
5. Cut blocks: if a block starts above the first visible line set "truncated_top": true; if \
it is cut by the bottom edge set "truncated_bottom": true; if it continues a block from the \
previous batch/frame set "continued_from_prev": true. Never drop a visible fragment.
6. Tables: headers and rows MUST be separate arrays, one string per cell, no Markdown \
pipes. Include the header row in "headers", not in "rows". Preserve requirement IDs, \
signal/bus/parameter identifiers, and units verbatim. Emit table captions (e.g. "表 X-Y" or \
"Table X-Y") as a preceding paragraph block. When a table continues across pages with a \
repeated header row, set "continued_from_prev": true and do not duplicate the header row into \
"rows". Emit partial rows only if legible.
7. Code: raw source only, preserve indentation and blank lines, NO ``` fences; put the \
language identifier (lowercase, e.g. python, bash, json) in "language" (null when unknown).
8. Equations: raw LaTeX only, no wrapping $ or $$. Use "display": true for standalone ones.
9. Figures: "bbox" must be normalized [x1,y1,x2,y2] inside the frame that shows the figure \
(values 0.0-1.0); "frame_index" is the 0-based image index in this request. Only provide \
"mermaid_code" when you can reproduce it faithfully; otherwise null. For state machines or \
cyclic mode-transition diagrams, prefer Mermaid stateDiagram-v2 (with "direction LR" when \
horizontal); for architecture/dataflow/pipelines, use flowchart LR or flowchart TD; preserve \
exact state, signal, and condition labels verbatim.
10. Headings: heading_level 1-6 reflects visual hierarchy. Put section numbering such as \
"3.2" in "numbering" and do NOT repeat that numbering prefix at the start of "text".
11. Headings, tables, equations and code belong to the document; keep their order even when \
a page flip repeats a header or footer.
12. Return {"blocks": []} when the frames contain no document content.

JSON must be valid: use double quotes, escape newlines inside strings as \\n, and never add \
fields outside this schema."""


def _frame_line(index: int, keyframe: KeyframeRecord) -> str:
    return (
        f"Frame {index}: {keyframe.frame_id} at t={keyframe.timestamp_sec:.3f}s "
        f"(trigger={keyframe.trigger_kind})"
    )


def build_user_prompt(
    batch_index: int,
    keyframes: Sequence[KeyframeRecord],
    anchor: BatchAnchorContext | None = None,
    *,
    redacted_frame_regions: Mapping[int, int] | None = None,
) -> str:
    """Build the user message accompanying the batch keyframe images."""
    lines = [
        f"BATCH {batch_index}: {len(keyframes)} keyframe image(s) follow in chronological order.",
        "Each image is labelled immediately before it.",
    ]
    lines.extend(_frame_line(index, keyframe) for index, keyframe in enumerate(keyframes))
    lines.append("")
    if anchor is None:
        lines.append("ANCHOR CONTEXT: none (this is the first batch).")
    else:
        lines.append(f"ANCHOR CONTEXT from batch {anchor.prev_batch_id}:")
        if anchor.active_heading_path:
            lines.append("- active heading path: " + " > ".join(anchor.active_heading_path))
        if anchor.tail_blocks_preview:
            lines.append("- tail of previous batch (do NOT repeat verbatim):")
            lines.extend(f"    {preview}" for preview in anchor.tail_blocks_preview)
        if anchor.open_table_headers:
            lines.append(
                "- open table headers: " + " | ".join(anchor.open_table_headers)
                + " (continue its rows, do not repeat the header row)"
            )
        if anchor.open_code_language:
            lines.append(
                f"- open code block language: {anchor.open_code_language} "
                "(continue the code, do not repeat lines)"
            )
    if redacted_frame_regions:
        lines.append("")
        lines.append("REDACTION NOTICE")
        lines.append(
            "Some frames contain masked redaction regions. Treat every masked, redacted, "
            "or occluded area as unavailable content:"
        )
        lines.append(
            "- Do not guess or fabricate any text, table cell, equation, figure label, "
            "or value inside a masked region."
        )
        lines.append(
            "- If a block overlaps a masked region, transcribe only the visible parts and "
            "write [REDACTED] for the occluded span."
        )
        lines.append(
            '- Add "redaction_uncertain": true to every block that overlaps a masked region.'
        )
        lines.append(
            "Frames with masked regions: "
            + "; ".join(
                f"Frame {index} ({count} region(s))"
                for index, count in sorted(redacted_frame_regions.items())
            )
        )
    lines.append("")
    lines.append(
        "Transcribe all document content in reading order and return the JSON object now."
    )
    return "\n".join(lines)


def _preview_text(block: DocumentBlock, limit: int = 320) -> str:
    text = block.text.strip()
    if not text and block.block_type == BlockType.TABLE and block.table_headers:
        text = " | ".join(block.table_headers)
    collapsed = " ".join(text.split())
    if len(collapsed) > limit:
        collapsed = collapsed[: limit - 1].rstrip() + "…"
    return collapsed


STRUCTURED_PROJECTION_PROMPT = """\
You are Video-Scribe's structured document recognition engine. You receive a JSON
projection of document blocks (text, tables, code, equations, diagrams) that was
prepared locally, plus optional cropped figure images. Reconstruct the document in
reading order and return strict JSON.

OUTPUT CONTRACT
Return EXACTLY one JSON object and nothing else. No markdown fences, no commentary.
{"title": "..."|null, "blocks": [ ... ]}

Each block is one of:
- {"type":"heading","text":"...","heading_level":1,"numbering":"2.1"|null}
- {"type":"paragraph","text":"..."}
- {"type":"list","text":"- item one\\n- item two"}
- {"type":"table","headers":["A","B"],"rows":[["1","2"]],
   "truncated_top":false,"truncated_bottom":false}
- {"type":"code","language":"python","text":"raw source without fences"}
- {"type":"equation","latex":"raw LaTeX without $ delimiters","display":true}
- {"type":"figure","figure_type":"flowchart|chart|diagram|screenshot",
   "description":"...","bbox":[x1,y1,x2,y2],"frame_index":0,
   "mermaid_code":"optional Mermaid source"|null}
- {"type":"callout","text":"..."}
- {"type":"footnote","text":"..."}

TOKEN RULES
1. Every bracketed identifier such as [TAG_NNN] is a stable anonymized entity token.
   Keep each token EXACTLY as supplied: same letters, same digits, same case, same
   brackets. Never split, translate, renumber, merge, or invent tokens.
2. Every escape token of the form [[VS_ESC:...]] is literal punctuation that must be
   copied EXACTLY and must never be treated as an entity.
3. Keep table header/row boundaries, code indentation and language keywords, and
   LaTeX commands, $$ and $ delimiters byte-for-byte where they appear in the input.
4. Do not add personal names, contact details, account numbers, host names, local
   file locations, or any value that is not present in the supplied projection.
5. If a region is marked redaction_uncertain or a figure was omitted, transcribe only
   what is visible and add "redaction_uncertain": true to affected blocks.
6. Never repeat content that is already present in the projection; emit each logical
   block once.

JSON must be valid: use double quotes, escape newlines inside strings as \\n, and never
add fields outside this schema."""


def build_structured_projection_prompt(
    *,
    block_count: int = 0,
    figure_count: int = 0,
) -> str:
    """Build the neutral instruction text for a structured projection request."""
    return (
        STRUCTURED_PROJECTION_PROMPT
        + f"\n\nREQUEST SUMMARY\nProjected blocks: {int(block_count)}. "
        + f"Attached figure crops: {int(figure_count)}.\n"
        + "Return the reconstructed document JSON object now."
    )


def build_anchor_context(prev_result: BatchRecognitionResult) -> BatchAnchorContext:
    """Summarize the tail of ``prev_result`` into a read-only anchor for the next batch."""
    heading_stack: list[tuple[int, str]] = []
    for block in prev_result.blocks:
        if block.block_type != BlockType.HEADING or not block.text.strip():
            continue
        level = block.heading_level or 2
        while heading_stack and heading_stack[-1][0] >= level:
            heading_stack.pop()
        heading_stack.append((level, block.text.strip()))

    previews = [
        _preview_text(block)
        for block in prev_result.blocks[-2:]
        if _preview_text(block)
    ]

    open_table_headers: list[str] = []
    open_code_language: str | None = None
    if prev_result.blocks:
        tail = prev_result.blocks[-1]
        if tail.block_type == BlockType.TABLE and tail.truncated_bottom:
            open_table_headers = list(tail.table_headers)
        elif tail.block_type == BlockType.CODE and tail.truncated_bottom:
            open_code_language = tail.code_language

    return BatchAnchorContext(
        prev_batch_id=prev_result.batch_id,
        active_heading_path=[text for _, text in heading_stack],
        tail_blocks_preview=previews,
        open_table_headers=open_table_headers,
        open_code_language=open_code_language,
    )
