"""Offline Mermaid rendering to high-DPI PNG and sanitized SVG.

Rendering uses the bundled MIT ``mermaid@11.17.2`` runtime
(``export/templates/vendor/mermaid.min.js``) inside a ``file://`` harness page
driven by a system headless Edge/Chrome.  There is no Node.js, no Playwright,
no CDN and no network access of any kind.
"""

from __future__ import annotations

import base64
import binascii
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from video_scribe.cancellation import (
    CancelToken,
    JobCancelledError,
    run_cancellable_subprocess,
)
from video_scribe.schemas.document_ir import BlockType, DocumentBlock, MergedDocument

MERMAID_VENDOR_PATH = (
    Path(__file__).resolve().parent / "templates" / "vendor" / "mermaid.min.js"
)
MERMAID_CHUNK_SIZE = 16

_MERMAID_KEYWORDS = {
    "graph",
    "flowchart",
    "sequencediagram",
    "classdiagram",
    "statediagram",
    "statediagram-v2",
    "erdiagram",
    "journey",
    "gantt",
    "pie",
    "quadrantchart",
    "requirementdiagram",
    "gitgraph",
    "c4context",
    "mindmap",
    "timeline",
    "zenuml",
    "sankey-beta",
    "xychart-beta",
    "block-beta",
    "packet-beta",
    "architecture-beta",
    "kanban",
    "radar-beta",
    "treemap-beta",
}

_FORBIDDEN_SVG_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "animate",
        "animatemotion",
        "animatetransform",
        "animatecolor",
        "set",
        "handler",
    }
)
_UNSAFE_SCHEMES = ("javascript:", "data:", "vbscript:")
_SCHEME_NOISE_RE = re.compile(
    "[\x00-\x20\x7f\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+"
)
_CSS_IMPORT_RE = re.compile(r"@import", re.IGNORECASE)
_CSS_EXTERNAL_URL_RE = re.compile(r"url\(\s*(['\"]?)(?!#)", re.IGNORECASE)
_ASSET_STEM_RE = re.compile(r"[^A-Za-z0-9_-]+")
_RESULT_BLOCK_RE = re.compile(
    r'<pre[^>]*id="vs-mmd-result"[^>]*>(.*?)</pre>', re.DOTALL | re.IGNORECASE
)
_IMAGE_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    SyntaxError,
    Image.DecompressionBombError,
)


@dataclass(frozen=True, slots=True)
class MermaidRenderItem:
    block_index: int
    block_id: str
    code: str
    filename_stem: str


@dataclass(frozen=True, slots=True)
class MermaidRenderOutput:
    block_index: int
    ok: bool
    png_bytes: bytes | None = None
    svg_text: str | None = None
    width: int = 0
    height: int = 0
    error: str | None = None


MermaidRendererFn = Callable[
    [Sequence[MermaidRenderItem]], Mapping[int, MermaidRenderOutput]
]


def _is_valid_mermaid(code: str | None) -> bool:
    """True when ``code`` is a plausible Mermaid diagram source block."""
    if not code:
        return False
    stripped = code.strip()
    if len(stripped) < 8 or len(stripped) > 50_000:
        return False
    first_line = stripped.splitlines()[0].strip()
    token = first_line.split()[0].rstrip(";:").lower()
    return token in _MERMAID_KEYWORDS


def find_headless_browser() -> tuple[Path | None, str | None]:
    """Locate a system Edge/Chrome/Chromium binary, never silently guessing."""
    raw = os.environ.get("VIDEO_SCRIBE_BROWSER", "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_file():
            return candidate, None
        return None, f"VIDEO_SCRIBE_BROWSER points to missing file: {raw}"

    if os.name == "nt":
        roots = [
            os.environ.get("ProgramFiles(x86)", ""),
            os.environ.get("ProgramFiles", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        relative_candidates = [
            Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
            Path("Google") / "Chrome" / "Application" / "chrome.exe",
        ]
        for root in roots:
            if not root:
                continue
            for relative in relative_candidates:
                candidate = Path(root) / relative
                if candidate.is_file():
                    return candidate, None

    for name in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return Path(found), None

    mac_candidates = [
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]
    for candidate in mac_candidates:
        if candidate.is_file():
            return candidate, None

    return None, "No headless Edge/Chrome/Chromium browser found"


def _safe_json_for_script(value: object) -> str:
    """Serialise JSON for inline <script> use without allowing tag breakout."""
    serialized = json.dumps(value, ensure_ascii=False)
    return (
        serialized.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_HARNESS_JS = """
(function () {
  "use strict";
  var items = __ITEMS_JSON__;
  var SCALE = __SCALE__;
  var PADDING = __PADDING__;
  var MAX_DIM = __MAX_DIM__;
  var FORBIDDEN_TAGS = {
    script: true, foreignobject: true, iframe: true, object: true, embed: true,
    animate: true, animatemotion: true, animatetransform: true, animatecolor: true,
    set: true, handler: true
  };
  var UNSAFE_SCHEMES = ["javascript:", "data:", "vbscript:"];
  var NOISE = /[\\s\\u0000-\\u001f\\u007f\\ufeff\\u200b\\u2060]+/g;
  var SVG_NS = "http://www.w3.org/2000/svg";

  function localName(node) { return String(node.localName || node.tagName || "").toLowerCase(); }
  function hasTag(doc, tag) {
    var wanted = String(tag).toLowerCase();
    var nodes = doc.getElementsByTagName("*");
    for (var i = 0; i < nodes.length; i += 1) {
      if (localName(nodes[i]) === wanted) { return true; }
    }
    return false;
  }
  function compact(value) { return String(value || "").replace(NOISE, "").toLowerCase(); }
  function unsafeScheme(value) {
    var clean = compact(value);
    for (var i = 0; i < UNSAFE_SCHEMES.length; i += 1) {
      if (clean.indexOf(UNSAFE_SCHEMES[i]) === 0) { return true; }
    }
    return false;
  }
  function unsafeCss(text) {
    return /@import/i.test(text) || /url\\(\\s*['"]?(?!#)/i.test(text);
  }
  function scrubCss(text) {
    return String(text || "")
      .replace(/@import[^;]*;?/gi, "")
      .replace(/url\\(\\s*(['"]?)(?!#)[^)]*\\)/gi, "none");
  }

  function sanitize(doc) {
    var nodes = Array.prototype.slice.call(doc.getElementsByTagName("*"));
    for (var i = 0; i < nodes.length; i += 1) {
      var el = nodes[i];
      var name = localName(el);
      if (FORBIDDEN_TAGS[name] || name.indexOf("animate") === 0) {
        if (el.parentNode) { el.parentNode.removeChild(el); }
        continue;
      }
      var attrs = Array.prototype.slice.call(el.attributes || []);
      for (var j = 0; j < attrs.length; j += 1) {
        var attr = attrs[j];
        var attrName = String(attr.localName || attr.name || "").toLowerCase();
        var value = attr.value || "";
        if (attrName.indexOf("on") === 0) { el.removeAttributeNode(attr); continue; }
        if (attrName === "href" || attrName === "xlink:href" || attrName === "src") {
          if (unsafeScheme(value)) { el.removeAttributeNode(attr); continue; }
          if (name === "use" && compact(value).charAt(0) !== "#") {
            if (el.parentNode) { el.parentNode.removeChild(el); }
            break;
          }
        }
        if (attrName === "style" && unsafeCss(value)) { el.removeAttributeNode(attr); }
      }
      if (name === "style" && unsafeCss(el.textContent || "")) {
        el.textContent = scrubCss(el.textContent || "");
      }
    }
  }

  function ensureViewport(doc) {
    var svg = doc.documentElement;
    var rawViewBox = String(svg.getAttribute("viewBox") || "").trim();
    var minX = 0;
    var minY = 0;
    var vbW = 0;
    var vbH = 0;
    if (rawViewBox) {
      var parts = rawViewBox.split(/[\\s,]+/).map(Number);
      if (
        parts.length === 4 &&
        parts.every(function (value) { return Number.isFinite(value); }) &&
        parts[2] > 0 &&
        parts[3] > 0
      ) {
        minX = parts[0];
        minY = parts[1];
        vbW = parts[2];
        vbH = parts[3];
      }
    }
    if (vbW <= 0 || vbH <= 0) {
      var widthAttr = parseFloat(String(svg.getAttribute("width") || ""));
      var heightAttr = parseFloat(String(svg.getAttribute("height") || ""));
      if (
        Number.isFinite(widthAttr) && widthAttr > 0 &&
        Number.isFinite(heightAttr) && heightAttr > 0
      ) {
        minX = 0; minY = 0; vbW = widthAttr; vbH = heightAttr;
      } else {
        minX = 0; minY = 0; vbW = 800; vbH = 400;
      }
    }
    var w = Math.ceil(vbW);
    var h = Math.ceil(vbH);
    if (!(w >= 1) || !(h >= 1)) { throw new Error("Mermaid SVG has degenerate dimensions"); }

    var rect = doc.createElementNS(SVG_NS, "rect");
    rect.setAttribute("x", String(minX));
    rect.setAttribute("y", String(minY));
    rect.setAttribute("width", String(w));
    rect.setAttribute("height", String(h));
    rect.setAttribute("fill", "#ffffff");

    var children = Array.prototype.slice.call(svg.children || []);
    var anchor = null;
    for (var i = 0; i < children.length; i += 1) {
      var name = localName(children[i]);
      if (name === "style" || name === "defs" || name === "title" || name === "desc") {
        continue;
      }
      anchor = children[i];
      break;
    }
    if (anchor) { svg.insertBefore(rect, anchor); } else { svg.appendChild(rect); }

    svg.setAttribute("xmlns", SVG_NS);
    svg.setAttribute("width", String(w));
    svg.setAttribute("height", String(h));
    svg.removeAttribute("style");
    return { svg: svg, w: w, h: h };
  }

  function parseSvg(raw) {
    var doc = new DOMParser().parseFromString(raw, "image/svg+xml");
    if (hasTag(doc, "parsererror")) {
      throw new Error("Mermaid emitted malformed SVG");
    }
    if (!doc.documentElement || localName(doc.documentElement) !== "svg") {
      throw new Error("Mermaid output root is not <svg>");
    }
    if (hasTag(doc, "foreignobject")) {
      throw new Error("Mermaid diagram emitted unsupported foreignObject labels");
    }
    return doc;
  }

  function rasterize(svgText, w, h) {
    var totalW = w + PADDING * 2;
    var totalH = h + PADDING * 2;
    var effectiveScale = Math.min(SCALE, MAX_DIM / Math.max(totalW, totalH));
    var cw = Math.floor(totalW * effectiveScale);
    var ch = Math.floor(totalH * effectiveScale);
    if (!(cw >= 1 && cw <= MAX_DIM && ch >= 1 && ch <= MAX_DIM)) {
      throw new Error("Mermaid canvas size out of bounds: " + cw + "x" + ch);
    }
    var canvas = document.createElement("canvas");
    canvas.width = cw;
    canvas.height = ch;
    var ctx = canvas.getContext("2d");
    if (!ctx) { throw new Error("Canvas 2D context unavailable"); }
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, cw, ch);
    return new Promise(function (resolve, reject) {
      var image = new Image();
      image.onload = function () {
        try {
          ctx.drawImage(
            image,
            PADDING * effectiveScale,
            PADDING * effectiveScale,
            w * effectiveScale,
            h * effectiveScale
          );
          var dataUrl = canvas.toDataURL("image/png");
          var comma = dataUrl.indexOf(",");
          if (comma < 0) { throw new Error("Canvas PNG export failed"); }
          resolve({ png: dataUrl.slice(comma + 1), width: cw, height: ch });
        } catch (error) {
          reject(error);
        }
      };
      image.onerror = function () { reject(new Error("SVG rasterization failed")); };
      image.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svgText);
    });
  }

  async function main() {
    var results = {};
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      theme: "default",
      htmlLabels: false,
      flowchart: { htmlLabels: false },
      class: { htmlLabels: false },
      state: { htmlLabels: false },
      secure: [
        "secure",
        "securityLevel",
        "startOnLoad",
        "htmlLabels",
        "flowchart",
        "class",
        "state"
      ],
      themeVariables: {
        fontFamily: '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", sans-serif'
      }
    });
    for (var i = 0; i < items.length; i += 1) {
      var item = items[i];
      var key = String(item.block_index);
      try {
        var renderId =
          "vs-mmd-" + String(i + 1) + "-" + Math.random().toString(36).slice(2, 8);
        var rendered = await mermaid.render(renderId, item.code);
        var rawSvg = (rendered && rendered.svg) || "";
        if (!rawSvg) { throw new Error("Mermaid returned an empty SVG"); }
        var doc = parseSvg(rawSvg);
        sanitize(doc);
        var viewport = ensureViewport(doc);
        sanitize(doc);
        var svgText = new XMLSerializer().serializeToString(viewport.svg);
        var raster = await rasterize(svgText, viewport.w, viewport.h);
        results[key] = {
          ok: true,
          png: raster.png,
          svg: svgText,
          width: raster.width,
          height: raster.height
        };
      } catch (error) {
        results[key] = { ok: false, error: String((error && error.message) || error) };
      }
    }
    document.getElementById("vs-mmd-result").textContent = JSON.stringify(results);
  }

  main().catch(function (error) {
    var node = document.getElementById("vs-mmd-result");
    if (node) {
      node.textContent = JSON.stringify({ __error__: String((error && error.message) || error) });
    }
  });
})();
"""

_HARNESS_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; script-src 'self' 'unsafe-inline';
               style-src 'unsafe-inline'; img-src 'self' data:;
               font-src 'self' data:; connect-src 'none';" />
<title>video-scribe mermaid harness</title>
<script src="mermaid.min.js"></script>
<style>
  html, body {{ margin: 0; padding: 0; background: #ffffff; }}
</style>
</head>
<body>
<pre id="vs-mmd-result"></pre>
<script>
{script}
</script>
</body>
</html>
"""


def _build_harness_html(
    items: Sequence[MermaidRenderItem],
    *,
    scale: float,
    padding: int,
    max_dim: int,
) -> str:
    payload = [
        {
            "block_index": item.block_index,
            "block_id": item.block_id,
            "code": item.code,
        }
        for item in items
    ]
    script = (
        _HARNESS_JS.replace("__ITEMS_JSON__", _safe_json_for_script(payload))
        .replace("__SCALE__", repr(float(scale)))
        .replace("__PADDING__", str(int(padding)))
        .replace("__MAX_DIM__", str(int(max_dim)))
    )
    return _HARNESS_TEMPLATE.format(script=script)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _strip_scheme_noise(value: str) -> str:
    return _SCHEME_NOISE_RE.sub("", value).lower()


def _is_unsafe_css(text: str) -> bool:
    return bool(_CSS_IMPORT_RE.search(text)) or bool(_CSS_EXTERNAL_URL_RE.search(text))


def _validate_sanitized_svg(svg_text: str | None) -> tuple[str | None, str | None]:
    """Validate sanitized SVG text; return ``(svg_text, error)``."""
    if not svg_text or not svg_text.strip():
        return None, "Empty sanitized SVG"
    lowered = svg_text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        return None, "Sanitized SVG rejected: DTD/entity declarations are forbidden"
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        return None, f"Sanitized SVG is not well-formed XML: {exc}"
    if _local_name(root.tag) != "svg":
        return None, "Sanitized SVG root element is not <svg>"
    for element in root.iter():
        tag = _local_name(element.tag)
        if tag in _FORBIDDEN_SVG_TAGS or tag.startswith("animate"):
            return None, f"Sanitized SVG contains forbidden element <{tag}>"
        for attribute, value in element.attrib.items():
            name = _local_name(attribute)
            if name.startswith("on"):
                return None, f"Sanitized SVG contains unsafe event attribute {name!r}"
            if name in {"href", "src", "xlink:href"}:
                clean = _strip_scheme_noise(value)
                if any(clean.startswith(scheme) for scheme in _UNSAFE_SCHEMES):
                    return None, f"Sanitized SVG contains unsafe {name} value"
                if tag == "use" and not value.strip().startswith("#"):
                    return None, "Sanitized SVG contains an external <use> reference"
            if name == "style" and _is_unsafe_css(value):
                return None, "Sanitized SVG contains CSS @import or external url()"
        if tag == "style" and _is_unsafe_css(element.text or ""):
            return None, "Sanitized SVG contains CSS @import or external url()"
    return svg_text, None


def _validate_and_reencode_png(
    png_b64: str | None,
    *,
    max_dim: int,
    dpi: int,
) -> tuple[bytes | None, int, int, str | None]:
    """Decode, bound-check and re-encode a rendered PNG with print DPI metadata."""
    if not png_b64:
        return None, 0, 0, "Mermaid PNG payload missing"
    try:
        raw = base64.b64decode(png_b64.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        return None, 0, 0, f"Invalid base64 PNG payload: {exc}"
    if not raw:
        return None, 0, 0, "Empty PNG payload"
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format != "PNG":
                return None, 0, 0, f"Rendered image is not PNG ({image.format})"
            width, height = image.size
            if not (0 < width <= max_dim) or not (0 < height <= max_dim):
                return None, 0, 0, f"PNG dimensions out of bounds: {width}x{height}"
            if width * height > max_dim * max_dim:
                return None, 0, 0, "PNG pixel count out of bounds"
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            width, height = image.size
            buffer = io.BytesIO()
            image.save(buffer, format="PNG", dpi=(dpi, dpi))
            clean = buffer.getvalue()
    except _IMAGE_ERRORS as exc:
        return None, 0, 0, f"Corrupt or unsafe PNG: {exc.__class__.__name__}"
    if not clean:
        return None, 0, 0, "PNG re-encode produced no bytes"
    return clean, width, height, None


def _extract_result_payload(stdout: str) -> dict[str, object] | str | None:
    match = _RESULT_BLOCK_RE.search(stdout or "")
    if match is None:
        return None
    text = html.unescape(match.group(1)).strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict):
        return payload
    return None


def _failure(
    items: Sequence[MermaidRenderItem], message: str
) -> dict[int, MermaidRenderOutput]:
    return {
        item.block_index: MermaidRenderOutput(
            block_index=item.block_index, ok=False, error=message
        )
        for item in items
    }


def _should_disable_browser_sandbox() -> bool:
    """Return True when headless Chromium needs --no-sandbox (Linux containers or opt-in)."""
    raw = os.environ.get("VIDEO_SCRIBE_BROWSER_NO_SANDBOX", "").strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    return sys.platform.startswith("linux") and (
        Path("/.dockerenv").exists() or bool(os.environ.get("container"))
    )


def _render_temp_dir(temp_root: Path | None) -> tempfile.TemporaryDirectory:
    """Create a render workspace, preferring ``temp_root`` over the system temp dir."""
    if temp_root is not None:
        try:
            root = Path(temp_root)
            root.mkdir(parents=True, exist_ok=True)
            return tempfile.TemporaryDirectory(
                prefix=".vs_mmd_", dir=str(root), ignore_cleanup_errors=True
            )
        except OSError:
            pass
    return tempfile.TemporaryDirectory(prefix="vs_mmd_", ignore_cleanup_errors=True)


def render_mermaid_batch(
    items: Sequence[MermaidRenderItem],
    *,
    scale: float = 2.5,
    padding: int = 16,
    max_dim: int = 4096,
    dpi: int = 240,
    timeout_sec: float | None = None,
    browser_path: Path | None = None,
    chunk_size: int = MERMAID_CHUNK_SIZE,
    temp_root: Path | None = None,
    cancel_token: CancelToken | None = None,
) -> dict[int, MermaidRenderOutput]:
    """Render Mermaid diagrams offline, chunking large batches across browser runs."""
    batch = list(items)
    if not batch:
        return {}
    if not MERMAID_VENDOR_PATH.is_file():
        return _failure(batch, "Bundled mermaid.min.js missing")

    effective_chunk = int(chunk_size) if chunk_size is not None else 0
    if effective_chunk >= 1 and len(batch) > effective_chunk:
        merged: dict[int, MermaidRenderOutput] = {}
        for start in range(0, len(batch), effective_chunk):
            chunk = batch[start : start + effective_chunk]
            merged.update(
                render_mermaid_batch(
                    chunk,
                    scale=scale,
                    padding=padding,
                    max_dim=max_dim,
                    dpi=dpi,
                    timeout_sec=timeout_sec,
                    browser_path=browser_path,
                    chunk_size=effective_chunk,
                    temp_root=temp_root,
                    cancel_token=cancel_token,
                )
            )
        return merged

    if browser_path is None:
        browser, diagnostic = find_headless_browser()
    else:
        candidate = Path(browser_path)
        if candidate.is_file():
            browser, diagnostic = candidate, None
        else:
            browser, diagnostic = None, f"Browser executable not found: {candidate}"
    if browser is None:
        return _failure(batch, diagnostic or "No headless Edge/Chrome/Chromium browser found")

    budget_ms = min(60000, max(10000, 6000 + 2500 * len(batch)))
    effective_timeout = (
        float(timeout_sec)
        if timeout_sec is not None
        else min(180.0, max(30.0, 20.0 + 5.0 * len(batch)))
    )

    try:
        with _render_temp_dir(temp_root) as temporary:
            workspace = Path(temporary)
            shutil.copy2(MERMAID_VENDOR_PATH, workspace / "mermaid.min.js")
            harness_path = workspace / "harness.html"
            harness_path.write_text(
                _build_harness_html(batch, scale=scale, padding=padding, max_dim=max_dim),
                encoding="utf-8",
            )
            profile = workspace / "profile"
            profile.mkdir(exist_ok=True)
            command = [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile}",
                f"--virtual-time-budget={budget_ms}",
                "--dump-dom",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--no-proxy-server",
            ]
            if _should_disable_browser_sandbox():
                command.extend(["--no-sandbox", "--disable-dev-shm-usage"])
            command.append(harness_path.as_uri())
            if cancel_token is None:
                completed = subprocess.run(
                    command,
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
                    command,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=effective_timeout,
                )
            stdout = completed.stdout or ""
            returncode = completed.returncode
    except subprocess.TimeoutExpired:
        return _failure(
            batch, f"Mermaid render timed out after {effective_timeout:.0f}s"
        )
    except OSError as exc:
        return _failure(batch, f"Could not launch headless browser: {exc}")

    payload = _extract_result_payload(stdout)
    if not isinstance(payload, dict):
        return _failure(
            batch,
            "Headless browser returned no Mermaid results "
            f"(exit {returncode})",
        )
    harness_error = payload.get("__error__")
    if isinstance(harness_error, str) and harness_error:
        return _failure(batch, f"Mermaid harness failed: {harness_error}")

    results: dict[int, MermaidRenderOutput] = {}
    for item in batch:
        raw = payload.get(str(item.block_index))
        if not isinstance(raw, dict):
            results[item.block_index] = MermaidRenderOutput(
                block_index=item.block_index,
                ok=False,
                error="Headless browser produced no result for this diagram",
            )
            continue
        if not raw.get("ok"):
            error = str(raw.get("error") or "Mermaid render failed")
            results[item.block_index] = MermaidRenderOutput(
                block_index=item.block_index, ok=False, error=error
            )
            continue
        svg_text, svg_error = _validate_sanitized_svg(
            raw.get("svg") if isinstance(raw.get("svg"), str) else None
        )
        png_bytes, width, height, png_error = _validate_and_reencode_png(
            raw.get("png") if isinstance(raw.get("png"), str) else None,
            max_dim=max_dim,
            dpi=dpi,
        )
        if svg_text is None or png_bytes is None:
            message = "; ".join(
                part for part in (svg_error, png_error) if part
            ) or "Mermaid output failed security validation"
            results[item.block_index] = MermaidRenderOutput(
                block_index=item.block_index, ok=False, error=message
            )
            continue
        results[item.block_index] = MermaidRenderOutput(
            block_index=item.block_index,
            ok=True,
            png_bytes=png_bytes,
            svg_text=svg_text,
            width=width,
            height=height,
        )
    return results


def _sanitize_stem(raw: str) -> str:
    return _ASSET_STEM_RE.sub("_", raw).strip("_")[:64].strip("_")


def _derive_filename_stem(
    block: DocumentBlock, block_index: int, used: set[str]
) -> str:
    stem = ""
    raw_path = (block.figure_asset_path or "").strip()
    if raw_path:
        stem = _sanitize_stem(Path(raw_path.replace("\\", "/")).stem)
    if not stem:
        stem = _sanitize_stem(block.block_id or "")
    if not stem:
        stem = f"fig_{block_index + 1:03d}"
    candidate = stem
    counter = 2
    while candidate.lower() in used:
        candidate = f"{stem}_{counter}"
        counter += 1
    used.add(candidate.lower())
    return candidate


def collect_mermaid_items(doc: MergedDocument) -> list[MermaidRenderItem]:
    """Collect every FIGURE block with valid Mermaid source, in document order."""
    used_stems: set[str] = set()
    collected: list[MermaidRenderItem] = []
    for index, block in enumerate(doc.blocks):
        if block.block_type != BlockType.FIGURE:
            continue
        if not _is_valid_mermaid(block.mermaid_code):
            continue
        collected.append(
            MermaidRenderItem(
                block_index=index,
                block_id=block.block_id or "",
                code=(block.mermaid_code or "").strip(),
                filename_stem=_derive_filename_stem(block, index, used_stems),
            )
        )
    return collected


def _atomic_write_bytes(target: Path, data: bytes, warnings: list[str]) -> bool:
    temporary = target.with_name(f"{target.name}.tmp")
    last_error: BaseException | None = None
    for attempt in range(3):
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target)
            return True
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            last_error = exc
            break
    temporary.unlink(missing_ok=True)
    warnings.append(
        f"Could not write Mermaid asset {target.name} "
        f"({last_error.__class__.__name__ if last_error else 'unknown error'})"
    )
    return False


def _asset_target(assets_dir: Path, filename: str, warnings: list[str]) -> Path | None:
    target = (assets_dir / filename).resolve()
    try:
        contained = target.is_relative_to(assets_dir.resolve())
    except OSError:  # pragma: no cover - defensive
        contained = False
    if not contained:
        warnings.append(f"Rejected Mermaid asset path outside assets directory: {filename}")
        return None
    return target


def materialize_mermaid_assets(
    doc: MergedDocument,
    output_dir: Path,
    *,
    write_png: bool,
    write_svg: bool,
    renderer: MermaidRendererFn | None = None,
    warnings: list[str] | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Render and atomically persist Mermaid PNG/SVG assets.

    Returns ``(png_map, svg_map)`` keyed by the 0-based ``block_index``.
    """
    collected_warnings = warnings if warnings is not None else []
    png_map: dict[int, str] = {}
    svg_map: dict[int, str] = {}
    if not write_png and not write_svg:
        return png_map, svg_map

    items = collect_mermaid_items(doc)
    if not items:
        return png_map, svg_map

    output = Path(output_dir)
    assets_dir = output / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    try:
        results: Mapping[int, MermaidRenderOutput]
        if renderer is None:
            if cancel_token is not None:
                results = render_mermaid_batch(
                    items, temp_root=output, cancel_token=cancel_token
                )
            else:
                results = render_mermaid_batch(items, temp_root=output)
        else:
            results = renderer(items)
    except JobCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - renderer isolation
        collected_warnings.append(
            f"Mermaid batch render failed ({exc.__class__.__name__}): {exc}"
        )
        return png_map, svg_map

    for item in items:
        label = item.block_id or item.filename_stem
        result = results.get(item.block_index)
        if result is None or not result.ok:
            reason = (
                result.error
                if result is not None and result.error
                else "Mermaid render failed"
            )
            collected_warnings.append(
                f"Figure {label}: {reason}; falling back to crop/source"
            )
            continue
        if write_png:
            if not result.png_bytes:
                collected_warnings.append(
                    f"Figure {label}: renderer produced no PNG; falling back"
                )
            else:
                target = _asset_target(
                    assets_dir, f"{item.filename_stem}_mermaid.png", collected_warnings
                )
                if target is not None and _atomic_write_bytes(
                    target, result.png_bytes, collected_warnings
                ):
                    png_map[item.block_index] = f"assets/{target.name}"
        if write_svg:
            svg_text, svg_error = _validate_sanitized_svg(result.svg_text)
            if svg_text is None:
                collected_warnings.append(
                    f"Figure {label}: {svg_error or 'invalid SVG'}; falling back"
                )
                continue
            target = _asset_target(
                assets_dir, f"{item.filename_stem}_mermaid.svg", collected_warnings
            )
            if target is not None and _atomic_write_bytes(
                target, svg_text.encode("utf-8"), collected_warnings
            ):
                svg_map[item.block_index] = f"assets/{target.name}"
    return png_map, svg_map
