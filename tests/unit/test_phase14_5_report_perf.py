"""Phase 14.5 P2-3: offline report large-document performance guards.

Covers the backend auto-degrade of base64 keyframe embedding above
``EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD`` and the progressive (paged) DOM
rendering of very large reports, including a real headless-browser check when
Edge/Chrome is available.
"""

from __future__ import annotations

import html as html_mod
import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from video_scribe.export.mermaid_render import find_headless_browser
from video_scribe.export.report import (
    EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD,
    export_inspection_report,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import JobManifest, JobStatus, StageName
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)

REPORT_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "video_scribe"
    / "export"
    / "templates"
    / "inspection_report.html"
)

_DATA_RE = re.compile(
    r'<script id="vs-report-data" type="application/json">(.*?)</script>',
    re.DOTALL,
)
#: HTML comments may contain prose such as ``<script src>`` (not real tags).
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

#: Inline runtime only: the JSON payload tag and src= tags are excluded.
_SCRIPT_RE = re.compile(
    r"<script(?![^>]*\bsrc=)(?![^>]*application/json)[^>]*>(.*?)</script>",
    re.DOTALL,
)


# ----------------------------------------------------------------- helpers


def _manifest(tmp_path: Path) -> JobManifest:
    return JobManifest(
        job_id="job_perf",
        video_meta=VideoMeta(
            path=str(tmp_path / "video.mp4"),
            duration_sec=600.0,
            width=1280,
            height=720,
            fps=30.0,
            avg_fps=30.0,
        ),
        current_stage=StageName.DONE,
        status=JobStatus.COMPLETED,
        roi=ROIBox(x=0, y=0, width=1280, height=720, confidence=0.9),
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def _block(
    block_id: str,
    block_type: BlockType,
    *,
    text: str = "",
    frames: tuple[str, ...] = (),
    heading_level: int | None = None,
) -> DocumentBlock:
    return DocumentBlock(
        block_id=block_id,
        block_type=block_type,
        text=text,
        heading_level=heading_level,
        provenance=ProvenanceRef(
            frame_ids=list(frames),
            timestamp_start=0.0,
            timestamp_end=0.0,
            batch_id="batch_0000",
        ),
    )


def _document(blocks: list[DocumentBlock], *, total_keyframes: int) -> MergedDocument:
    return MergedDocument(
        job_id="job_perf",
        title="Perf report",
        source_video="runs/input/long.mp4",
        detected_mode=MotionMode.SCROLL,
        blocks=blocks,
        total_batches=max(1, len(blocks) // 10),
        total_keyframes=total_keyframes,
        deduplicated_blocks=0,
        healed_boundaries=0,
        warnings=[],
    )


def _write_image(path: Path, size: tuple[int, int] = (48, 28)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (240, 240, 236)).save(path)


def _keyframes(count: int, image_path: Path) -> list[KeyframeRecord]:
    return [
        KeyframeRecord(
            frame_id=f"kf_{index:05d}",
            seq_index=index,
            timestamp_sec=index * 2.0,
            trigger_kind=FrameTriggerKind.INITIAL
            if index == 0
            else FrameTriggerKind.SCROLL_STRIDE,
            image_path=str(image_path),
            width=1280,
            height=720,
            sharpness=100.0 + index,
            scroll_dy_from_prev=0.0 if index == 0 else 100.0,
        )
        for index in range(count)
    ]


def _extract_payload(html: str) -> dict[str, Any]:
    match = _DATA_RE.search(html)
    assert match is not None, "report data script tag missing"
    payload: dict[str, Any] = json.loads(match.group(1))
    return payload


def _slice_object(src: str, start: int) -> str:
    """Return the balanced ``{...}`` object starting at ``start`` (string-aware)."""
    assert src[start] == "{"
    depth = 0
    index = start
    quote = ""
    while index < len(src):
        char = src[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return src[start : index + 1]
        index += 1
    raise AssertionError("unbalanced object literal in report template")


def _locale_key_counts(html: str, locale: str) -> Counter[str]:
    anchor = html.index("const I18N = {")
    root = _slice_object(html, html.index("{", anchor))
    at = root.index(f"{locale}: {{")
    block = _slice_object(root, root.index("{", at))
    stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', block)
    stripped = re.sub(r"'(?:[^'\\]|\\.)*'", '""', stripped)
    return Counter(re.findall(r"([A-Za-z_$][\w$]*)\s*:", stripped))


# --------------------------------------------------- backend embed threshold


def test_embed_keyframes_inlines_up_to_threshold(tmp_path: Path) -> None:
    image = tmp_path / "frame.png"
    _write_image(image)
    frames = _keyframes(EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD, image)
    doc = _document(
        [
            _block("b_0", BlockType.HEADING, text="Head", frames=("kf_00000",), heading_level=1),
            _block("b_1", BlockType.PARAGRAPH, text="Body", frames=("kf_00199",)),
        ],
        total_keyframes=len(frames),
    )
    out = tmp_path / "report"

    artifact = export_inspection_report(
        doc,
        out,
        manifest=_manifest(tmp_path),
        keyframes=frames,
        embed_keyframes=True,
        render_mermaid=False,
    )

    assert artifact.embedded_keyframes is True
    assert artifact.thumbs_dir is None
    assert not (out / "report_thumbs").exists()
    assert len(artifact.warnings) == 0

    payload = _extract_payload(artifact.path.read_text(encoding="utf-8"))
    thumb_srcs = [kf["thumb_src"] for kf in payload["keyframes"]]
    assert len(thumb_srcs) == EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD
    assert all(str(src).startswith("data:image/jpeg;base64,") for src in thumb_srcs)


def test_embed_keyframes_auto_degrades_above_threshold(tmp_path: Path) -> None:
    image = tmp_path / "frame.png"
    _write_image(image)
    frames = _keyframes(EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD + 1, image)
    doc = _document(
        [
            _block("b_0", BlockType.HEADING, text="Head", frames=("kf_00000",), heading_level=1),
            _block("b_1", BlockType.PARAGRAPH, text="Body", frames=("kf_00200",)),
        ],
        total_keyframes=len(frames),
    )
    out = tmp_path / "report"

    artifact = export_inspection_report(
        doc,
        out,
        manifest=_manifest(tmp_path),
        keyframes=frames,
        embed_keyframes=True,
        render_mermaid=False,
    )

    assert artifact.embedded_keyframes is False
    assert artifact.thumbs_dir == out / "report_thumbs"
    thumbs_dir = artifact.thumbs_dir
    assert thumbs_dir is not None and thumbs_dir.is_dir()
    assert len(list(thumbs_dir.glob("*.jpg"))) == EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD + 1

    degrade_warnings = [w for w in artifact.warnings if "auto-disabled" in w]
    assert len(degrade_warnings) == 1
    warning = degrade_warnings[0]
    assert str(EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD + 1) in warning
    assert str(EMBED_KEYFRAMES_AUTO_DEGRADE_THRESHOLD) in warning

    payload = _extract_payload(artifact.path.read_text(encoding="utf-8"))
    assert any("auto-disabled" in str(w) for w in payload["warnings"])
    assert artifact.warning_count == len(payload["warnings"])
    for kf in payload["keyframes"]:
        assert str(kf["thumb_src"]).startswith("report_thumbs/")


# ------------------------------------------------- large report / paging / i18n


def _large_document() -> tuple[MergedDocument, list[KeyframeRecord]]:
    blocks = [
        _block("b_0000", BlockType.HEADING, text="Document head", heading_level=1),
    ]
    for index in range(1, 260):
        if index == 250:
            blocks.append(
                _block(
                    "b_0250",
                    BlockType.HEADING,
                    text="Late section",
                    frames=("kf_00000",),
                    heading_level=2,
                )
            )
        elif index == 259:
            blocks.append(
                _block(
                    "b_0259",
                    BlockType.PARAGRAPH,
                    text="uniquetailtoken closing paragraph",
                    frames=("kf_00239",),
                )
            )
        else:
            blocks.append(
                _block(f"b_{index:04d}", BlockType.PARAGRAPH, text=f"Paragraph {index}")
            )
    return _document(blocks, total_keyframes=240), []


def test_large_report_pages_dom_and_keeps_i18n_aligned(tmp_path: Path) -> None:
    image = tmp_path / "frame.png"
    _write_image(image)
    doc, _ = _large_document()
    frames = _keyframes(240, image)
    out = tmp_path / "report"

    artifact = export_inspection_report(
        doc,
        out,
        manifest=_manifest(tmp_path),
        keyframes=frames,
        embed_keyframes=False,
        render_mermaid=False,
    )
    html = artifact.path.read_text(encoding="utf-8")
    assert artifact.block_count == 260
    assert artifact.keyframe_count == 240
    assert artifact.warning_count == 0

    # Progressive rendering constants + lazy hooks are present.
    assert "const BLOCK_PAGE_SIZE = 200" in html
    assert "const FILM_PAGE_SIZE = 200" in html
    assert "function ensureBlockVisible(" in html
    assert "function ensureFrameVisible(" in html
    assert 'id="blocksMore"' in html

    # zh / en dictionaries stay 1:1 (same key names, same occurrences).
    zh_keys = _locale_key_counts(html, "zh")
    en_keys = _locale_key_counts(html, "en")
    assert zh_keys
    assert zh_keys == en_keys
    assert {"loadMore", "loadMoreFrames"} <= set(zh_keys)

    # Inline runtime parses as JavaScript when Node.js is available.
    node = shutil.which("node")
    scripts = [
        body
        for body in _SCRIPT_RE.findall(_HTML_COMMENT_RE.sub("", html))
        if body.strip()
    ]
    assert scripts, "inline runtime script missing"
    for body in scripts:
        assert "</script" not in body
    if node is None:
        pytest.skip("Node.js unavailable; inline JS syntax check skipped")
    script_path = tmp_path / "inline_runtime.js"
    script_path.write_text("\n".join(scripts), encoding="utf-8")
    checked = subprocess.run(
        [node, "--check", str(script_path)],
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr


def _browser_driver() -> str:
    return """
<script>
(function () {
  var results = [];
  function check(name, ok, extra) {
    results.push({ name: name, ok: !!ok, extra: extra == null ? "" : String(extra) });
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  async function run() {
    try {
      var mounted = document.querySelectorAll("#blocks .blk").length;
      check("first-screen-block-cap", mounted === 200, mounted);
      var more = document.getElementById("blocksMore");
      check("load-more-shown", !!more && more.hidden === false);
      var moreText = more ? more.textContent : "";
      var moreBilingual = moreText.indexOf("加载更多") !== -1
        || moreText.indexOf("Load more") !== -1;
      check("load-more-bilingual", moreBilingual, moreText);

      var search = document.getElementById("search");
      search.value = "uniquetailtoken";
      search.dispatchEvent(new Event("input", { bubbles: true }));
      await sleep(320);
      var docCount = document.getElementById("docCount").textContent;
      check("search-counts-full-dataset", docCount.indexOf("1 / 260") === 0, docCount);
      var hits = document.querySelectorAll("#blocks .blk");
      check("search-mounts-match", hits.length === 1, hits.length);
      check("search-match-is-tail", hits.length === 1 && hits[0].dataset.id === "b_0259");

      search.value = "";
      search.dispatchEvent(new Event("input", { bubbles: true }));
      await sleep(320);
      check("paging-restored", document.querySelectorAll("#blocks .blk").length === 200,
        document.querySelectorAll("#blocks .blk").length);

      var toc = document.querySelector('[data-toc-id="b_0250"]');
      check("outline-has-late-section", !!toc);
      if (toc) toc.click();
      await sleep(200);
      var afterToc = document.querySelectorAll("#blocks .blk").length;
      check("outline-jump-mounts-target", afterToc === 260, afterToc);
      var target = document.querySelector('.blk[data-id="b_0250"]');
      check("outline-jump-activates", !!target && target.classList.contains("is-active"));

      var ticks = document.querySelectorAll("#timeline [data-fid]");
      check("timeline-renders-all-frames", ticks.length === 240, ticks.length);
      var filmBefore = document.querySelectorAll("#film [data-fid]").length;
      check("film-first-page", filmBefore === 200, filmBefore);
      if (ticks.length) ticks[ticks.length - 1].click();
      await sleep(250);
      var filmAfter = document.querySelectorAll("#film [data-fid]").length;
      check("film-jump-mounts-target", filmAfter === 240, filmAfter);
      var tail = document.querySelector('.blk[data-id="b_0259"]');
      check("keyframe-link-activates-block", !!tail && tail.classList.contains("is-active"));

      var img = document.querySelector("#film .kf-th img");
      var imgLazy = !img || (img.getAttribute("loading") === "lazy"
        && img.getAttribute("decoding") === "async");
      check("film-img-lazy", imgLazy);
    } catch (err) {
      check("driver-crashed", false, (err && err.message) || err);
    }
    var pre = document.createElement("pre");
    pre.id = "vs-perf-results";
    pre.textContent = JSON.stringify(results);
    document.body.appendChild(pre);
  }
  window.addEventListener("load", function () { setTimeout(run, 250); });
})();
</script>
"""


def test_headless_browser_progressive_rendering(tmp_path: Path) -> None:
    browser, diagnostic = find_headless_browser()
    if browser is None:
        pytest.skip(f"Headless Edge/Chrome unavailable: {diagnostic}")

    image = tmp_path / "frame.png"
    _write_image(image)
    doc, _ = _large_document()
    frames = _keyframes(240, image)
    out = tmp_path / "report"
    artifact = export_inspection_report(
        doc,
        out,
        manifest=_manifest(tmp_path),
        keyframes=frames,
        embed_keyframes=False,
        render_mermaid=False,
    )
    html = artifact.path.read_text(encoding="utf-8")
    harness = html.replace("</body>", _browser_driver() + "\n</body>", 1)
    harness_path = tmp_path / "perf_harness.html"
    harness_path.write_text(harness, encoding="utf-8")

    profile_dir = tmp_path / "edge_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            str(browser),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1440,900",
            f"--user-data-dir={profile_dir}",
            "--virtual-time-budget=9000",
            "--dump-dom",
            harness_path.resolve().as_uri(),
        ],
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=90.0,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    if "<html" not in completed.stdout.lower():
        pytest.skip("Headless browser produced no DOM dump on this machine")
    match = re.search(r'<pre id="vs-perf-results">(.*?)</pre>', completed.stdout, re.DOTALL)
    assert match is not None, completed.stdout[-2000:]
    results: list[dict[str, Any]] = json.loads(html_mod.unescape(match.group(1)))
    failures = [entry for entry in results if not entry["ok"]]
    assert not failures, f"Headless progressive rendering checks failed: {failures}"
