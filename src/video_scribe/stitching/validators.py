"""Deterministic static LaTeX syntax validation and reading-order anomaly detection."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from video_scribe.schemas.document_ir import BlockType, DocumentBlock

_TEXT_MODE_CMDS: frozenset[str] = frozenset(
    {
        "\\text",
        "\\mbox",
        "\\hbox",
        "\\textrm",
        "\\textbf",
        "\\textit",
    }
)

_LEFT_RIGHT_CHAR_DELIMS: frozenset[str] = frozenset(
    {"(", ")", "[", "]", "|", ".", "/", "<", ">"}
)

_LEFT_RIGHT_CTRL_DELIMS: frozenset[str] = frozenset(
    {"\\{", "\\}", "\\|"}
)

_LEFT_RIGHT_CMD_DELIMS: frozenset[str] = frozenset(
    {
        "\\langle",
        "\\rangle",
        "\\lfloor",
        "\\rfloor",
        "\\lceil",
        "\\rceil",
        "\\vert",
        "\\Vert",
        "\\lvert",
        "\\rvert",
        "\\lVert",
        "\\rVert",
        "\\backslash",
        "\\uparrow",
        "\\downarrow",
        "\\updownarrow",
        "\\Uparrow",
        "\\Downarrow",
        "\\Updownarrow",
        "\\lbrace",
        "\\rbrace",
        "\\lbrack",
        "\\rbrack",
    }
)

_BINARY_ARG_CMDS: frozenset[str] = frozenset(
    {"\\frac", "\\dfrac", "\\tfrac", "\\binom", "\\dbinom", "\\tbinom"}
)

_ARG_STRUCTURAL_TERMINATORS: frozenset[str] = frozenset(
    {"\\end", "\\right", "\\\\", "\\cr", "\\hline", "\\item", "\\begin", "\\left"}
)

_ARG_INVALID_CHARS: frozenset[str] = frozenset({"&", "^", "_"})

_DOTTED_SECTION_RE = re.compile(r"^(\d+(?:\.\d+)+)$")
_LEADING_DOTTED_SECTION_RE = re.compile(r"^(\d+(?:\.\d+)+)(?=[\s、:：\-—–)）]|$)")
_TERMINAL_PUNCT: frozenset[str] = frozenset(".!?。！？:：;；)）」】\"'”’")

_Token = tuple[str, str]


@dataclass(frozen=True, slots=True)
class ReadingOrderAnomaly:
    """Deterministic reading-order / multi-column inversion finding."""

    block_index: int
    block_id: str
    kind: Literal["heading_numbering_inversion", "interleaved_sentence"]
    detail: str


def _tokenize_latex(body: str) -> tuple[list[_Token] | None, str]:
    """Tokenize a LaTeX math body with exact control-word vs control-symbol rules."""
    tokens: list[_Token] = []
    n = len(body)
    i = 0
    while i < n:
        ch = body[i]
        if ch == "%":
            nl = body.find("\n", i + 1)
            if nl == -1:
                break
            i = nl + 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                return None, "Dangling trailing backslash"
            nxt = body[i + 1]
            if nxt.isascii() and nxt.isalpha():
                j = i + 2
                while j < n and body[j].isascii() and body[j].isalpha():
                    j += 1
                tokens.append(("CMD", body[i:j]))
                i = j
            else:
                tokens.append(("CTRL_SYM", body[i : i + 2]))
                i += 2
            continue
        if ch == "{":
            tokens.append(("LBRACE", "{"))
        elif ch == "}":
            tokens.append(("RBRACE", "}"))
        elif ch == "$":
            tokens.append(("DOLLAR", "$"))
        elif ch.isspace():
            tokens.append(("SPACE", ch))
        else:
            tokens.append(("CHAR", ch))
        i += 1
    return tokens, ""


def _next_non_space(tokens: Sequence[_Token], start: int) -> int | None:
    idx = start
    n = len(tokens)
    while idx < n:
        if tokens[idx][0] != "SPACE":
            return idx
        idx += 1
    return None


def _consume_one_latex_arg(tokens: Sequence[_Token], start: int) -> int | None:
    """Non-mutating lookahead consuming one valid LaTeX argument atom."""
    pos = _next_non_space(tokens, start)
    if pos is None:
        return None
    kind, val = tokens[pos]
    if kind == "LBRACE":
        depth = 1
        k = pos + 1
        n = len(tokens)
        while k < n:
            tk = tokens[k][0]
            if tk == "LBRACE":
                depth += 1
            elif tk == "RBRACE":
                depth -= 1
                if depth == 0:
                    return k + 1
            k += 1
        return None
    if kind in {"RBRACE", "DOLLAR"}:
        return None
    if kind in {"CMD", "CTRL_SYM"}:
        if val in _ARG_STRUCTURAL_TERMINATORS:
            return None
        return pos + 1
    if kind == "CHAR":
        if val in _ARG_INVALID_CHARS:
            return None
        return pos + 1
    return None


def _has_two_latex_args(tokens: Sequence[_Token], start: int) -> bool:
    first_end = _consume_one_latex_arg(tokens, start)
    if first_end is None:
        return False
    second_end = _consume_one_latex_arg(tokens, first_end)
    return second_end is not None


def validate_latex_syntax(latex: str) -> tuple[bool, str]:
    """Perform deterministic single-pass static syntax validation on a LaTeX equation."""
    stripped = latex.strip()
    if not stripped:
        return False, "Empty LaTeX equation"
    if "```" in stripped:
        return False, "Unexpected markdown code fence inside LaTeX"

    body = stripped
    if body.startswith("$$") and body.endswith("$$") and len(body) >= 4:
        body = body[2:-2].strip()
    elif (
        body.startswith("$")
        and body.endswith("$")
        and len(body) >= 2
        and not body.startswith("$$")
    ):
        body = body[1:-1].strip()
    if not body:
        return False, "Empty LaTeX equation"

    tokens, tok_err = _tokenize_latex(body)
    if tokens is None:
        return False, tok_err

    brace_depth = 0
    env_stack: list[str] = []
    left_depth = 0
    # Each entry: [open_brace_depth, inline_math_open_bool]
    text_mode_stack: list[list[int | bool]] = []
    pending_text_mode = False

    idx = 0
    n = len(tokens)
    while idx < n:
        kind, val = tokens[idx]
        if kind == "SPACE":
            idx += 1
            continue

        if kind == "LBRACE":
            brace_depth += 1
            if pending_text_mode:
                text_mode_stack.append([brace_depth, False])
                pending_text_mode = False
            idx += 1
            continue

        pending_text_mode = False

        if kind == "RBRACE":
            if brace_depth == 0:
                return False, "Unmatched closing brace '}'"
            if text_mode_stack and text_mode_stack[-1][0] == brace_depth:
                if text_mode_stack[-1][1]:
                    return False, "Unclosed '$' inside \\text{...}"
                text_mode_stack.pop()
            brace_depth -= 1
            idx += 1
            continue

        if kind == "DOLLAR":
            if text_mode_stack:
                text_mode_stack[-1][1] = not bool(text_mode_stack[-1][1])
                idx += 1
                continue
            return False, "Unescaped '$' inside equation body"

        if kind == "CMD":
            if val in _TEXT_MODE_CMDS:
                nxt = _next_non_space(tokens, idx + 1)
                if nxt is not None and tokens[nxt][0] == "LBRACE":
                    pending_text_mode = True
                idx += 1
                continue

            if val in {"\\begin", "\\end"}:
                open_idx = _next_non_space(tokens, idx + 1)
                if open_idx is None or tokens[open_idx][0] != "LBRACE":
                    return False, "Malformed \\begin or \\end environment"
                chars: list[str] = []
                k = open_idx + 1
                closed = False
                while k < n:
                    tk, tv = tokens[k]
                    if tk == "RBRACE":
                        closed = True
                        break
                    if tk in {"CHAR", "SPACE"}:
                        chars.append(tv)
                    else:
                        return False, "Malformed \\begin or \\end environment"
                    k += 1
                env_name = "".join(chars).strip()
                if not closed or not env_name or any(c.isspace() for c in env_name):
                    return False, "Malformed \\begin or \\end environment"
                if val == "\\begin":
                    env_stack.append(env_name)
                else:
                    if not env_stack or env_stack[-1] != env_name:
                        return False, f"Mismatched environment \\end{{{env_name}}}"
                    env_stack.pop()
                idx = k + 1
                continue

            if val in {"\\left", "\\right"}:
                delim_idx = _next_non_space(tokens, idx + 1)
                if delim_idx is None:
                    return False, "Missing or invalid delimiter after \\left/\\right"
                dk, dv = tokens[delim_idx]
                valid_delim = (
                    (dk == "CHAR" and dv in _LEFT_RIGHT_CHAR_DELIMS)
                    or (dk == "CTRL_SYM" and dv in _LEFT_RIGHT_CTRL_DELIMS)
                    or (dk == "CMD" and dv in _LEFT_RIGHT_CMD_DELIMS)
                )
                if not valid_delim:
                    return False, "Missing or invalid delimiter after \\left/\\right"
                if val == "\\left":
                    left_depth += 1
                else:
                    if left_depth == 0:
                        return False, "Unmatched \\right delimiter"
                    left_depth -= 1
                idx = delim_idx + 1
                continue

            if val in _BINARY_ARG_CMDS:
                if not _has_two_latex_args(tokens, idx + 1):
                    return False, f"Command {val} missing required argument(s)"
                idx += 1
                continue

        idx += 1

    if brace_depth > 0:
        return False, f"Unclosed brace '{{' ({brace_depth} remaining)"
    if env_stack:
        return False, f"Unclosed environment \\begin{{{env_stack[-1]}}}"
    if left_depth > 0:
        return False, f"Unclosed \\left delimiter ({left_depth} remaining)"
    return True, ""


def _extract_dotted_section(block: DocumentBlock) -> tuple[tuple[int, ...], str] | None:
    """Extract a validated dotted-integer section number from heading metadata or text."""
    raw_num = (block.heading_numbering or "").strip()
    if raw_num:
        match = _DOTTED_SECTION_RE.match(raw_num)
        if not match:
            return None
        num_str = match.group(1)
    else:
        match = _LEADING_DOTTED_SECTION_RE.match(block.text.strip())
        if not match:
            return None
        num_str = match.group(1)

    parts = tuple(int(p) for p in num_str.split("."))
    if not all(0 < part < 200 for part in parts):
        return None
    return parts, num_str


def detect_reading_order_anomalies(
    blocks: Sequence[DocumentBlock],
) -> list[ReadingOrderAnomaly]:
    """Detect conservative deterministic reading-order or multi-column inversions."""
    anomalies: list[ReadingOrderAnomaly] = []

    # 1. Heading section-numbering inversions (with H1 unnumbered part/appendix reset)
    prev_num: tuple[int, ...] | None = None
    prev_str = ""
    for idx, block in enumerate(blocks):
        if block.block_type != BlockType.HEADING:
            continue
        extracted = _extract_dotted_section(block)
        if extracted is None:
            if block.heading_level == 1:
                prev_num = None
                prev_str = ""
            continue
        curr_num, curr_str = extracted
        if prev_num is not None and curr_num < prev_num:
            anomalies.append(
                ReadingOrderAnomaly(
                    block_index=idx,
                    block_id=block.block_id,
                    kind="heading_numbering_inversion",
                    detail=f"Section numbering regressed from {prev_str} to {curr_str}",
                )
            )
        prev_num = curr_num
        prev_str = curr_str

    # 2. Mid-sentence paragraph interleaving across an intervening heading/table/figure
    intervening_types = {BlockType.HEADING, BlockType.TABLE, BlockType.FIGURE}
    for i in range(len(blocks) - 2):
        left = blocks[i]
        mid = blocks[i + 1]
        right = blocks[i + 2]
        if (
            left.block_type != BlockType.PARAGRAPH
            or left.truncated_bottom
            or mid.block_type not in intervening_types
            or right.block_type != BlockType.PARAGRAPH
            or right.continued_from_prev
        ):
            continue
        left_text = left.text.strip()
        right_text = right.text.strip()
        if len(left_text) < 20 or len(right_text) < 15:
            continue
        last_ch = left_text[-1]
        if last_ch in _TERMINAL_PUNCT:
            continue
        ends_mid_sentence = (last_ch.isascii() and last_ch.isalpha()) or last_ch == ","
        starts_continuation = right_text[0].isascii() and right_text[0].islower()
        if ends_mid_sentence and starts_continuation:
            anomalies.append(
                ReadingOrderAnomaly(
                    block_index=i + 2,
                    block_id=right.block_id,
                    kind="interleaved_sentence",
                    detail=(
                        "Paragraph starts mid-sentence after intervening "
                        f"{mid.block_type.value}"
                    ),
                )
            )

    return anomalies
