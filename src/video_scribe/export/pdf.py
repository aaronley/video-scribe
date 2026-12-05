"""Offline high-fidelity PDF export via headless Chromium/Edge print-to-PDF."""

from __future__ import annotations

import html
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

from video_scribe.cancellation import CancelToken, run_cancellable_subprocess
from video_scribe.export.markdown import (
    _privacy_source_id,
    _render_list,
    format_heading_text,
    output_stem,
    should_prepend_title,
)
from video_scribe.export.mermaid_render import (
    _is_valid_mermaid,
    _should_disable_browser_sandbox,
    find_headless_browser,
)
from video_scribe.export.privacy_export import privacy_view_banner_text
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.schemas.document_ir import (
    BlockType,
    DiagramMode,
    DocumentBlock,
    MergedDocument,
)
from video_scribe.schemas.export import ExportArtifact, ExportFormat, ExportOptions

_PDF_TIMEOUT_SEC = 60.0
_LIST_ITEM_RE = re.compile(r"^\s*(?:(?P<number>\d{1,3})[.)]|[-*+•·–—])\s+")
_LANG_SLUG_RE = re.compile(r"[^A-Za-z0-9_+-]+")
_UNSAFE_URI_PREFIXES = ("http:", "https:", "javascript:", "data:", "vbscript:", "file:")

_PRINT_CSS = """
@page {
  size: A4;
  margin: 18mm 16mm 20mm 16mm;
}
* {
  box-sizing: border-box;
}
html, body {
  margin: 0;
  padding: 0;
  background: #ffffff;
  color: #1f2328;
  font-family: "Noto Serif CJK SC", "Source Han Sans SC", "Microsoft YaHei",
    "PingFang SC", "Hiragino Sans GB", -apple-system, BlinkMacSystemFont,
    "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  font-size: 10.5pt;
  line-height: 1.65;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}
main.document {
  max-width: 100%;
}
h1, h2, h3, h4, h5, h6 {
  color: #111827;
  font-weight: 700;
  line-height: 1.3;
  margin-top: 1.25em;
  margin-bottom: 0.45em;
  break-after: avoid;
  page-break-after: avoid;
}
h1 {
  font-size: 20pt;
  margin-top: 0;
  padding-bottom: 6pt;
  border-bottom: 1.5pt solid #e5e7eb;
}
h2 { font-size: 15pt; }
h3 { font-size: 12.5pt; }
h4 { font-size: 11pt; }
p {
  margin: 0.55em 0;
  orphans: 3;
  widows: 3;
}
ul, ol {
  margin: 0.5em 0 0.7em;
  padding-left: 1.6em;
}
li {
  margin: 0.25em 0;
}
nav.toc {
  margin: 12pt 0 16pt;
  padding: 10pt 14pt;
  background: #f8fafc;
  border: 1pt solid #e2e8f0;
  border-radius: 6pt;
  break-inside: avoid;
  page-break-inside: avoid;
}
nav.toc h2 {
  margin: 0 0 6pt;
  font-size: 11.5pt;
}
nav.toc ul {
  margin: 0;
  padding-left: 0;
  list-style: none;
}
nav.toc li {
  margin: 2pt 0;
  font-size: 9.5pt;
}
nav.toc a {
  color: #1d4ed8;
  text-decoration: none;
}
.code-block {
  margin: 10pt 0;
  border: 1pt solid #d0d7de;
  border-left: 3.5pt solid #4f6bed;
  border-radius: 5pt;
  background: #f6f8fa;
  overflow: hidden;
  break-inside: avoid;
  page-break-inside: avoid;
}
.code-lang {
  padding: 3pt 10pt;
  font-size: 8pt;
  font-weight: 600;
  color: #4b5563;
  background: #eef2f6;
  border-bottom: 1pt solid #d0d7de;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
pre {
  margin: 0;
  padding: 8pt 10pt;
  background: #f6f8fa;
  font-family: "JetBrains Mono", "Cascadia Code", Consolas, "Courier New",
    "Microsoft YaHei", monospace;
  font-size: 8.8pt;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
  break-inside: avoid;
  page-break-inside: avoid;
}
code {
  font-family: "JetBrains Mono", "Cascadia Code", Consolas, "Courier New",
    "Microsoft YaHei", monospace;
}
table {
  width: 100%;
  border-collapse: collapse;
  margin: 10pt 0;
  font-size: 9.5pt;
}
thead {
  display: table-header-group;
}
tr {
  break-inside: avoid;
  page-break-inside: avoid;
}
th, td {
  border: 1pt solid #d0d7de;
  padding: 5pt 7pt;
  text-align: left;
  vertical-align: top;
  word-break: break-word;
}
thead th {
  background: #f3f4f6;
  font-weight: 600;
  color: #111827;
}
tbody tr:nth-child(even) td {
  background: #fafbfc;
}
.equation {
  margin: 10pt 0;
  padding: 8pt 12pt;
  background: #f8fafc;
  border: 1pt solid #e2e8f0;
  border-radius: 5pt;
  font-family: "Cambria Math", "STIX Two Math", "Times New Roman", serif;
  font-size: 10.5pt;
  overflow-wrap: anywhere;
  break-inside: avoid;
  page-break-inside: avoid;
}
.equation-display {
  text-align: center;
}
figure.figure-card {
  margin: 12pt 0;
  padding: 8pt;
  border: 1pt solid #e5e7eb;
  border-radius: 6pt;
  background: #ffffff;
  text-align: center;
  break-inside: avoid;
  page-break-inside: avoid;
}
figure.figure-card img {
  max-width: 100%;
  max-height: 205mm;
  width: auto;
  height: auto;
  display: block;
  margin: 0 auto;
}
figure.figure-card pre.mermaid-source {
  text-align: left;
  border: 1pt solid #e5e7eb;
  border-radius: 4pt;
}
figure.figure-card figcaption {
  margin-top: 6pt;
  font-size: 9pt;
  color: #4b5563;
  font-style: italic;
}
.figure-placeholder {
  padding: 12pt;
  color: #6b7280;
  font-style: italic;
  background: #f9fafb;
  border-radius: 4pt;
}
aside.callout {
  margin: 10pt 0;
  padding: 8pt 12pt;
  border-left: 3.5pt solid #3b82f6;
  background: #f0f7ff;
  border-radius: 0 5pt 5pt 0;
  break-inside: avoid;
  page-break-inside: avoid;
}
.callout-title {
  font-size: 9pt;
  font-weight: 700;
  color: #1d4ed8;
  margin-bottom: 3pt;
}
aside.callout p {
  margin: 0;
}
.footnotes {
  margin-top: 18pt;
  padding-top: 8pt;
  border-top: 1pt solid #e5e7eb;
  font-size: 8.8pt;
  color: #4b5563;
}
.footnote-item {
  margin: 3pt 0;
}
.provenance-note {
  margin: 2pt 0 8pt;
  font-size: 7.8pt;
  color: #6b7280;
  font-family: Consolas, monospace;
}
.privacy-banner {
  margin: 0 0 14pt;
  padding: 9pt 12pt;
  border: 1.5pt solid #b00020;
  border-left-width: 5pt;
  background: #fff5f6;
  color: #8a0019;
  font-weight: 700;
  font-size: 9.5pt;
  break-inside: avoid;
  page-break-inside: avoid;
}
"""


def pdf_engine_available(
    browser_executable: str | None = None,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` if a headless Chromium/Edge binary is available."""
    try:
        if browser_executable is not None:
            raw = str(browser_executable).strip()
            if not raw or "\x00" in raw:
                return False, "cap.pdf.engine_missing"
            if Path(raw).is_file():
                return True, None
            return False, "cap.pdf.engine_missing"
        browser, _diagnostic = find_headless_browser()
        if browser is not None and browser.is_file():
            return True, None
    except Exception:  # noqa: BLE001 - contract: never raise
        return False, "cap.pdf.engine_missing"
    return False, "cap.pdf.engine_missing"


def resolve_confined_asset(raw_path: str | None, output_dir: Path) -> Path | None:
    """Resolve ``raw_path`` strictly inside ``output_dir``; return ``None`` on escape/missing."""
    if not raw_path:
        return None
    stripped = raw_path.strip()
    if not stripped or "\x00" in stripped:
        return None

    normalized = stripped.replace("\\", "/")
    lowered = normalized.lower()
    if "://" in normalized or lowered.startswith(_UNSAFE_URI_PREFIXES):
        return None

    try:
        root = Path(output_dir).resolve()
        candidate = Path(stripped)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if resolved.is_relative_to(root) and resolved.is_file():
                return resolved
            return None

        resolved = (root / normalized).resolve()
        if not resolved.is_relative_to(root):
            return None
        if resolved.is_file():
            return resolved

        if "/" not in normalized and normalized not in {".", ".."}:
            assets_root = (root / "assets").resolve()
            fallback = (assets_root / normalized).resolve()
            if fallback.is_relative_to(assets_root) and fallback.is_file():
                return fallback
    except OSError:
        return None
    return None


def _escape_with_breaks(text: str) -> str:
    return "<br />".join(html.escape(line, quote=True) for line in text.splitlines())


def _normalize_equation_expr(raw: str) -> str:
    expression = raw.strip()
    if len(expression) >= 4 and expression.startswith("$$") and expression.endswith("$$"):
        return expression[2:-2].strip()
    if len(expression) >= 2 and expression.startswith("$") and expression.endswith("$"):
        return expression[1:-1].strip()
    return expression


def _render_html_list(raw: str) -> str:
    rendered = _render_list(raw)
    if not rendered:
        return ""

    groups: list[tuple[str, list[str]]] = []
    current_tag: str | None = None
    current_items: list[str] = []

    for line in rendered.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _LIST_ITEM_RE.match(stripped)
        tag = "ol" if (match and match.group("number")) else "ul"
        body = stripped[match.end() :].strip() if match else stripped
        if not body:
            continue
        if current_tag != tag:
            if current_items and current_tag is not None:
                groups.append((current_tag, current_items))
            current_tag = tag
            current_items = []
        current_items.append(body)

    if current_items and current_tag is not None:
        groups.append((current_tag, current_items))

    parts: list[str] = []
    for tag, items in groups:
        lis = "".join(f"<li>{html.escape(item, quote=True)}</li>" for item in items)
        parts.append(f"<{tag}>{lis}</{tag}>")
    return "\n".join(parts)


def _render_html_table(block: DocumentBlock) -> str:
    headers = [str(cell) for cell in block.table_headers]
    rows = [[str(cell) for cell in row] for row in block.table_rows]
    width = max([len(headers), *(len(row) for row in rows)], default=0)
    if width == 0:
        fallback = block.text.strip()
        return f"<p>{_escape_with_breaks(fallback)}</p>" if fallback else ""

    padded_headers = headers + [""] * (width - len(headers))
    padded_rows = [row + [""] * (width - len(row)) for row in rows]

    head_cells = "".join(
        f"<th>{_escape_with_breaks(cell.strip())}</th>" for cell in padded_headers
    )
    body_rows = []
    for row in padded_rows:
        cells = "".join(f"<td>{_escape_with_breaks(cell.strip())}</td>" for cell in row)
        body_rows.append(f"<tr>{cells}</tr>")
    return (
        "<table>"
        f"<thead><tr>{head_cells}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table>"
    )


def _render_html_code(block: DocumentBlock) -> str:
    code_text = block.text.rstrip("\n")
    language = (block.code_language or "").strip()
    lang_slug = _LANG_SLUG_RE.sub("", language.lower()) or "text"
    lang_header = (
        f'<div class="code-lang">{html.escape(language, quote=True)}</div>'
        if language
        else ""
    )
    return (
        '<div class="code-block">'
        f"{lang_header}"
        f'<pre><code class="language-{html.escape(lang_slug, quote=True)}">'
        f"{html.escape(code_text, quote=True)}</code></pre>"
        "</div>"
    )


def _render_html_equation(block: DocumentBlock) -> str:
    expr = _normalize_equation_expr(block.text)
    if not expr:
        return ""
    escaped = html.escape(expr, quote=True)
    if block.equation_display:
        return f'<div class="equation equation-display">$${escaped}$$</div>'
    return f'<p class="equation equation-inline">${escaped}$</p>'


def _select_figure_asset(
    block: DocumentBlock,
    block_index: int,
    output_root: Path,
    mode: DiagramMode,
    mermaid_png_map: Mapping[int, str],
) -> tuple[Path | None, str]:
    """Return ``(resolved_confined_path, source_kind)`` for a figure block."""
    mermaid_path = (
        resolve_confined_asset(mermaid_png_map.get(block_index), output_root)
        if mode != DiagramMode.CROP and block_index in mermaid_png_map
        else None
    )
    crop_path = resolve_confined_asset(block.figure_asset_path, output_root)

    if mode == DiagramMode.CROP:
        if crop_path is not None:
            return crop_path, "crop"
        return None, "none"
    if mermaid_path is not None:
        return mermaid_path, "mermaid_png"
    if crop_path is not None:
        return crop_path, "crop"
    return None, "none"


def _render_html_figure(
    block: DocumentBlock,
    block_index: int,
    output_root: Path,
    mode: DiagramMode,
    mermaid_png_map: Mapping[int, str],
    used_assets: set[Path],
    warnings: list[str] | None = None,
) -> str:
    caption = " ".join(block.text.split())
    alt = caption or (str(block.figure_type) if block.figure_type else "Figure")
    valid_mermaid = _is_valid_mermaid(block.mermaid_code)

    asset_path, _kind = _select_figure_asset(
        block, block_index, output_root, mode, mermaid_png_map
    )
    if asset_path is not None:
        used_assets.add(asset_path)
        uri = html.escape(asset_path.as_uri(), quote=True)
        body_html = f'<img src="{uri}" alt="{html.escape(alt, quote=True)}" />'
    elif valid_mermaid and mode != DiagramMode.CROP:
        code = html.escape((block.mermaid_code or "").strip(), quote=True)
        body_html = (
            '<pre class="mermaid-source">'
            f'<code class="language-mermaid">{code}</code></pre>'
        )
    elif valid_mermaid and block.figure_asset_path:
        if warnings is not None:
            warnings.append(
                f"Figure {block.block_id or block_index}: crop asset rejected or missing; "
                "rendered Mermaid source"
            )
        code = html.escape((block.mermaid_code or "").strip(), quote=True)
        body_html = (
            '<pre class="mermaid-source">'
            f'<code class="language-mermaid">{code}</code></pre>'
        )
    else:
        if warnings is not None and block.figure_asset_path:
            warnings.append(
                f"Figure {block.block_id or block_index}: asset path rejected or missing"
            )
        body_html = (
            '<div class="figure-placeholder">'
            f"[Figure unavailable: {html.escape(alt, quote=True)}]"
            "</div>"
        )

    caption_html = (
        f"<figcaption>{html.escape(caption, quote=True)}</figcaption>"
        if caption
        else ""
    )
    return f'<figure class="figure-card">{body_html}{caption_html}</figure>'


def _build_html_toc(
    doc: MergedDocument,
    heading_ids: Mapping[int, str],
    *,
    skip_opening_h1_index: int | None,
) -> str:
    entries: list[tuple[int, str, str]] = []
    for idx, block in enumerate(doc.blocks):
        if block.block_type != BlockType.HEADING:
            continue
        if skip_opening_h1_index is not None and idx == skip_opening_h1_index:
            continue
        level = max(1, min(6, block.heading_level or 2))
        if level > 4:
            continue
        label = format_heading_text(block).strip()
        anchor = heading_ids.get(idx)
        if label and anchor:
            entries.append((level, label, anchor))
    if not entries:
        return ""

    min_level = min(lvl for lvl, _, _ in entries)
    use_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in doc.title) or any(
        "\u4e00" <= ch <= "\u9fff" for _, lbl, _ in entries for ch in lbl
    )
    toc_title = "目录" if use_cjk else "Table of Contents"

    items_html: list[str] = []
    for level, label, anchor in entries:
        indent_px = 14 * max(0, level - min_level)
        items_html.append(
            f'<li style="padding-left: {indent_px}pt;">'
            f'<a href="#{html.escape(anchor, quote=True)}">'
            f"{html.escape(label, quote=True)}</a></li>"
        )
    return (
        '<nav class="toc">'
        f"<h2>{html.escape(toc_title, quote=True)}</h2>"
        f"<ul>{''.join(items_html)}</ul>"
        "</nav>"
    )


def _render_print_html_internal(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    include_toc: bool = False,
) -> tuple[str, int, list[str]]:
    output_root = Path(output_dir).resolve()
    png_map = mermaid_png_map or {}
    used_assets: set[Path] = set()
    warnings: list[str] = []

    heading_ids: dict[int, str] = {}
    heading_counter = 0
    for idx, block in enumerate(doc.blocks):
        if block.block_type == BlockType.HEADING and format_heading_text(block).strip():
            heading_counter += 1
            heading_ids[idx] = f"sec-{heading_counter}"

    title_text = " ".join(doc.title.split())
    view = doc.privacy_view
    sanitized = view is not None and view.view_kind == "sanitized"
    if sanitized and not title_text:
        doc_title = _privacy_source_id(doc)
    else:
        doc_title = title_text or Path(doc.source_video).stem or "Document"
    prepended_title = should_prepend_title(doc)
    opening_h1_index: int | None = None
    if (
        not prepended_title
        and doc.blocks
        and doc.blocks[0].block_type == BlockType.HEADING
        and (doc.blocks[0].heading_level or 2) == 1
    ):
        opening_h1_index = 0

    toc_html = (
        _build_html_toc(doc, heading_ids, skip_opening_h1_index=opening_h1_index)
        if include_toc
        else ""
    )

    body_parts: list[str] = []
    if prepended_title:
        body_parts.append(f"<h1>{html.escape(title_text, quote=True)}</h1>")

    toc_inserted = False
    if toc_html and (prepended_title or opening_h1_index is None):
        body_parts.append(toc_html)
        toc_inserted = True

    banner = privacy_view_banner_text(doc)
    if banner:
        body_parts.append(
            f'<div class="privacy-banner">{html.escape(banner, quote=True)}</div>'
        )

    footnote_items: list[str] = []
    for idx, block in enumerate(doc.blocks):
        part = ""
        if block.block_type == BlockType.HEADING:
            level = max(1, min(6, block.heading_level or 2))
            heading_line = format_heading_text(block).strip()
            if heading_line:
                anchor = heading_ids.get(idx, f"sec-{idx + 1}")
                part = (
                    f'<h{level} id="{html.escape(anchor, quote=True)}">'
                    f"{html.escape(heading_line, quote=True)}</h{level}>"
                )
        elif block.block_type == BlockType.PARAGRAPH:
            text = block.text.strip()
            if text:
                paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
                part = "\n".join(f"<p>{_escape_with_breaks(p)}</p>" for p in paragraphs)
        elif block.block_type == BlockType.LIST:
            part = _render_html_list(block.text)
        elif block.block_type == BlockType.TABLE:
            part = _render_html_table(block)
        elif block.block_type == BlockType.CODE:
            part = _render_html_code(block)
        elif block.block_type == BlockType.EQUATION:
            part = _render_html_equation(block)
        elif block.block_type == BlockType.FIGURE:
            part = _render_html_figure(
                block,
                idx,
                output_root,
                options.diagram_mode,
                png_map,
                used_assets,
                warnings,
            )
        elif block.block_type == BlockType.CALLOUT:
            text = block.text.strip()
            if text:
                part = (
                    '<aside class="callout">'
                    '<div class="callout-title">Note</div>'
                    f"<p>{_escape_with_breaks(text)}</p>"
                    "</aside>"
                )
        elif block.block_type == BlockType.FOOTNOTE:
            fn_idx = len(footnote_items) + 1
            fn_text = block.text.strip()
            footnote_items.append(
                f'<div class="footnote-item"><strong>[^{fn_idx}]</strong> '
                f"{_escape_with_breaks(fn_text)}</div>"
            )
            if options.include_timestamps and block.provenance is not None:
                prov = block.provenance
                frames = ", ".join(prov.frame_ids[:3])
                footnote_items.append(
                    f'<div class="provenance-note">t={prov.timestamp_start:.2f}s '
                    f"frames={html.escape(frames, quote=True)}</div>"
                )
            continue
        else:  # pragma: no cover - enum is exhaustive
            text = block.text.strip()
            if text:
                part = f"<p>{_escape_with_breaks(text)}</p>"

        if part:
            body_parts.append(part)
            if block.redaction_uncertain:
                body_parts.append(
                    '<aside class="callout redaction-uncertain">'
                    '<div class="callout-title">Redaction uncertain</div>'
                    "<p>Portions of this block overlap a masked region; occluded "
                    "content was not fabricated. Verify against the local original.</p>"
                    "</aside>"
                )
            if options.include_timestamps and block.provenance is not None:
                prov = block.provenance
                frames = ", ".join(prov.frame_ids[:3])
                body_parts.append(
                    f'<div class="provenance-note">t={prov.timestamp_start:.2f}s '
                    f"frames={html.escape(frames, quote=True)}</div>"
                )

        if toc_html and not toc_inserted and idx == opening_h1_index:
            body_parts.append(toc_html)
            toc_inserted = True

    if footnote_items:
        body_parts.append(
            f'<section class="footnotes">{"".join(footnote_items)}</section>'
        )

    lang_attr = (
        "zh-CN"
        if any("\u4e00" <= ch <= "\u9fff" for ch in (doc_title + "".join(body_parts[:3])))
        else "en"
    )
    html_text = (
        "<!DOCTYPE html>\n"
        f'<html lang="{lang_attr}">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta http-equiv="Content-Security-Policy" content="default-src '
        "'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
        'font-src \'self\' data:;" />\n'
        f"<title>{html.escape(doc_title, quote=True)}</title>\n"
        f"<style>{_PRINT_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f'<main class="document">\n{chr(10).join(body_parts)}\n</main>\n'
        "</body>\n"
        "</html>\n"
    )
    return html_text, len(used_assets), warnings


def render_print_html(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    include_toc: bool = False,
) -> str:
    """Render ``doc`` into offline self-contained A4 print HTML."""
    html_text, _assets_count, _warnings = _render_print_html_internal(
        doc,
        output_dir,
        options,
        mermaid_png_map=mermaid_png_map,
        include_toc=include_toc,
    )
    return html_text


def _is_valid_pdf_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        with path.open("rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def _atomic_replace_file(source: Path, target: Path) -> None:
    for attempt in range(4):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))


def _compute_pdf_timeout_sec(
    html_bytes: int, *, base_timeout_sec: float = _PDF_TIMEOUT_SEC
) -> float:
    """Scale the print timeout with HTML size, bounded to ``[base, 300]`` seconds."""
    scaled = 45.0 + (max(0, int(html_bytes)) / 150_000.0) * 10.0
    return min(300.0, max(float(base_timeout_sec), scaled))


def export_pdf(
    doc: MergedDocument,
    output_dir: Path,
    options: ExportOptions,
    *,
    mermaid_png_map: Mapping[int, str] | None = None,
    include_toc: bool = False,
    browser_executable: str | None = None,
    timeout_sec: float | None = None,
    cancel_token: CancelToken | None = None,
) -> ExportArtifact:
    """Export ``doc`` as an A4 PDF via headless Chromium/Edge print-to-PDF."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)

    if browser_executable is not None:
        raw_browser = str(browser_executable).strip()
        if not raw_browser or "\x00" in raw_browser or not Path(raw_browser).is_file():
            raise RuntimeError(
                "PDF export failed: configured browser executable not found "
                "(cap.pdf.engine_missing)"
            )
        browser = Path(raw_browser)
    else:
        found, diagnostic = find_headless_browser()
        if found is None or not found.is_file():
            raise RuntimeError(
                "PDF export failed: no headless Chromium/Edge browser available "
                f"({diagnostic or 'cap.pdf.engine_missing'})"
            )
        browser = found

    html_content, assets_count, warnings = _render_print_html_internal(
        doc,
        output,
        options,
        mermaid_png_map=mermaid_png_map,
        include_toc=include_toc,
    )

    if timeout_sec is not None:
        effective_timeout = float(timeout_sec)
        if not math.isfinite(effective_timeout) or effective_timeout <= 0.0:
            raise ValueError("timeout_sec must be a finite positive number")
    elif _PDF_TIMEOUT_SEC != 60.0:
        effective_timeout = float(_PDF_TIMEOUT_SEC)
    else:
        effective_timeout = _compute_pdf_timeout_sec(len(html_content.encode("utf-8")))

    stem = output_stem(doc)
    final_pdf = output / f"{stem}.pdf"
    temp_parent = output if output.is_dir() else Path(os.environ.get("TEMP") or ".")
    disable_sandbox = _should_disable_browser_sandbox() or (
        sys.platform.startswith("linux")
        and os.environ.get("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", "").strip().lower()
        not in {"0", "false", "no"}
        and hasattr(os, "geteuid")
        and os.geteuid() == 0
    )

    tmp_dir_obj = tempfile.TemporaryDirectory(
        prefix=".vs_pdf_", dir=temp_parent, ignore_cleanup_errors=True
    )
    try:
        tmp_dir = Path(tmp_dir_obj.name)
        html_path = tmp_dir / "print.html"
        html_path.write_text(html_content, encoding="utf-8")
        tmp_pdf = tmp_dir / f"{stem}.pdf"

        last_returncode: int | None = None
        last_stderr = ""
        for idx, headless_flag in enumerate(("--headless", "--headless=new")):
            profile_dir = tmp_dir / f"profile_{idx}"
            profile_dir.mkdir(parents=True, exist_ok=True)
            tmp_pdf.unlink(missing_ok=True)

            cmd = [
                str(browser),
                headless_flag,
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile_dir}",
                f"--print-to-pdf={tmp_pdf}",
                "--no-pdf-header-footer",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--no-proxy-server",
            ]
            if disable_sandbox:
                cmd.extend(["--no-sandbox", "--disable-dev-shm-usage"])
            cmd.append(html_path.as_uri())

            try:
                if cancel_token is None:
                    completed = subprocess.run(
                        cmd,
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=effective_timeout,
                    )
                else:
                    completed = run_cancellable_subprocess(
                        cancel_token,
                        cmd,
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=effective_timeout,
                    )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"Headless browser PDF export timed out after {effective_timeout:g}s"
                ) from exc
            except OSError as exc:
                raise RuntimeError(
                    f"Could not launch headless browser for PDF export: {exc}"
                ) from exc

            last_returncode = completed.returncode
            last_stderr = redact_secrets((completed.stderr or "").strip(), ())
            if _is_valid_pdf_file(tmp_pdf):
                break
        else:
            snippet = last_stderr[:300] if last_stderr else "no stderr output"
            raise RuntimeError(
                "Headless browser did not produce a valid PDF "
                f"(exit={last_returncode}): {snippet}"
            )

        _atomic_replace_file(tmp_pdf, final_pdf)
    finally:
        tmp_dir_obj.cleanup()
        shutil.rmtree(tmp_dir_obj.name, ignore_errors=True)

    return ExportArtifact(
        format=ExportFormat.PDF,
        path=str(final_pdf),
        size_bytes=final_pdf.stat().st_size,
        engine="chromium-pdf",
        assets_count=assets_count,
        warnings=warnings,
    )
