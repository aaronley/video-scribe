"""Unit, security, i18n parity, and headless browser tests for Phase 13 Web Studio v3 UI."""

from __future__ import annotations

import html as html_mod
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from video_scribe.export.mermaid_render import find_headless_browser
from video_scribe.web import STUDIO_TEMPLATE_PATH, WebStudioServer

_I18N_BLOCK_RE = re.compile(r"var\s+I18N\s*=\s*(\{.*?\n  \});", re.DOTALL)


def _extract_i18n_dicts(html_text: str) -> dict[str, dict[str, str]]:
    match = _I18N_BLOCK_RE.search(html_text)
    assert match is not None, "Could not locate var I18N = {...}; in studio.html"
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def test_studio_v3_zero_external_urls_and_dom_hygiene() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    lowered = html.lower()
    assert "http://" not in lowered, "studio.html must not contain literal http://"
    assert "https://" not in lowered, "studio.html must not contain literal https://"
    assert "innerhtml" not in lowered, "studio.html must not use innerHTML"
    assert "outerhtml" not in lowered, "studio.html must not use outerHTML"
    assert "eval(" not in html, "studio.html must not use eval("
    assert "X-VS-Token" in html


def test_studio_v3_i18n_zh_en_exact_key_parity() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    i18n = _extract_i18n_dicts(html)
    assert set(i18n.keys()) == {"zh", "en"}
    zh_keys = set(i18n["zh"].keys())
    en_keys = set(i18n["en"].keys())
    missing_in_en = sorted(zh_keys - en_keys)
    missing_in_zh = sorted(en_keys - zh_keys)
    assert not missing_in_en, f"Keys in zh missing from en: {missing_in_en}"
    assert not missing_in_zh, f"Keys in en missing from zh: {missing_in_zh}"
    for locale, mapping in i18n.items():
        for key, value in mapping.items():
            assert isinstance(value, str) and value.strip(), (
                f"Empty translation for {locale}.{key}"
            )
            assert "http://" not in value.lower()
            assert "https://" not in value.lower()


def test_studio_v3_anti_clutter_and_accessibility_invariants() -> None:
    html = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    # 5-stage panes
    for stage in ("compose", "scanning", "frame_picker", "extracting", "done"):
        assert f'data-pane="{stage}"' in html

    # Native <dialog> elements for ROI & Lightbox
    assert '<dialog id="roiModal"' in html
    assert '<dialog id="lightbox"' in html

    # Setup drawer tabs (AI, Storage, MCP)
    for tab in ("ai", "storage", "mcp"):
        assert f'id="tab-{tab}"' in html
        assert f'id="panel-{tab}"' in html

    # API key input hygiene: password + new-password + never prefilled
    ai_key_match = re.search(r'<input\b[^>]*id="aiKey"[^>]*>', html)
    assert ai_key_match is not None
    ai_key_tag = ai_key_match.group(0)
    assert 'type="password"' in ai_key_tag
    assert 'autocomplete="new-password"' in ai_key_tag
    assert "value=" not in ai_key_tag

    # Theme tokens & WCAG contrast ink variables
    assert '[data-theme="light"]' in html
    assert '[data-theme="dark"]' in html
    for token in ("--warn-ink", "--ok-ink", "--err-ink"):
        assert token in html

    # Zero-tutorial Compose flow CTAs & no forced first-run tour
    assert 'id="ctaScan"' in html
    assert 'id="ctaDirect"' in html
    assert 'id="aiBanner"' in html
    assert 'id="ctaConfirm"' in html
    assert 'data-drawer="closed"' in html


def test_headless_browser_studio_v3_interactive_stages(tmp_path: Path) -> None:
    browser, diagnostic = find_headless_browser()
    if browser is None:
        pytest.skip(f"Headless Edge/Chrome unavailable: {diagnostic}")

    work_root = tmp_path / "work"
    output_root = tmp_path / "output"
    work_root.mkdir(parents=True, exist_ok=True)
    output_root.mkdir(parents=True, exist_ok=True)

    # Pre-boot fetch shim for mocked v3 endpoints (frame_picker / storage / mcp)
    # while letting real GET / and GET /api/config hit the live WebStudioServer.
    raw_template = STUDIO_TEMPLATE_PATH.read_text(encoding="utf-8")
    tiny_png = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0k"
        "AAAAEklEQVR42mP8z8BQzwAEjDAGACfUAwX5u29CAAAAAElFTkSuQmCC"
    )
    head_shim = (
        "\n<script>\n(function () {\n"
        "  var origFetch = window.fetch.bind(window);\n"
        f"  var tinyPng = {json.dumps(tiny_png)};\n"
        "  function jsonResp(obj) {\n"
        "    return Promise.resolve(new Response(JSON.stringify(obj), {\n"
        '      status: 200, headers: { "Content-Type": "application/json" }\n'
        "    }));\n"
        "  }\n"
        "  window.fetch = function (input, init) {\n"
        '    var url = typeof input === "string" ? input : (input && input.url) || "";\n'
        '    if (url.indexOf("/api/storage/drives") !== -1) {\n'
        "      return jsonResp({\n"
        "        drives: [\n"
        '          { root: "C:\\\\", label: "System", total_bytes: 256e9,\n'
        '            free_bytes: 40e9, is_system: true, kind: "fixed",\n'
        '            writable: true, level: "ok" },\n'
        '          { root: "E:\\\\", label: "Data", total_bytes: 1000e9,\n'
        '            free_bytes: 600e9, is_system: false, kind: "fixed",\n'
        '            writable: true, level: "ok" }\n'
        "        ],\n"
        "        roots: {\n"
        '          work_root: { path: "C:\\\\VS\\\\work", drive: "C:\\\\",\n'
        "            exists: true, writable: true },\n"
        '          output_root: { path: "C:\\\\VS\\\\out", drive: "C:\\\\",\n'
        "            exists: true, writable: true }\n"
        "        },\n"
        '        suggestion: { drive: "E:\\\\", work_root: "E:\\\\VSData\\\\work",\n'
        '          output_root: "E:\\\\VSData\\\\output" },\n'
        '        hint: "c_drive", locked: false\n'
        "      });\n"
        "    }\n"
        '    if (url.indexOf("/api/storage/cache") !== -1) {\n'
        "      return jsonResp({ bytes: 1048576, reclaimable_bytes: 524288,\n"
        "        older_than_days: 30 });\n"
        "    }\n"
        '    if (url.indexOf("/api/mcp/clients") !== -1) {\n'
        "      return jsonResp({\n"
        '        default_data_root: "E:\\\\VideoScribeData",\n'
        "        clients: [\n"
        '          { id: "claude_desktop", label: "Claude Desktop",\n'
        '            status: "not_configured",\n'
        '            config_path_hint: "~\\\\Claude\\\\config.json" },\n'
        '          { id: "cursor", label: "Cursor", status: "configured",\n'
        '            config_path_hint: "~\\\\.cursor\\\\mcp.json" }\n'
        "        ]\n"
        "      });\n"
        "    }\n"
        '    if (url.indexOf("/api/jobs/mock_pick_job/frames") !== -1) {\n'
        "      return jsonResp({\n"
        '        job_id: "mock_pick_job", mode: "single", total: 3,\n'
        "        summary: { recommended_keep: 2, batch_size: 6 },\n"
        "        frames: [\n"
        '          { id: "f_0001", idx: 0, t_ms: 10000, label: "00:10",\n'
        "            thumb_url: tinyPng, full_url: tinyPng, width: 1280,\n"
        '            height: 720, quality: "sharp", recommended_keep: true },\n'
        '          { id: "f_0002", idx: 1, t_ms: 25000, label: "00:25",\n'
        "            thumb_url: tinyPng, full_url: tinyPng, width: 1280,\n"
        '            height: 720, quality: "blur", recommended_keep: false },\n'
        '          { id: "f_0003", idx: 2, t_ms: 40000, label: "00:40",\n'
        "            thumb_url: tinyPng, full_url: tinyPng, width: 1280,\n"
        '            height: 720, quality: "sharp", recommended_keep: true }\n'
        "        ],\n"
        "        roi: { current: [0, 0, 1, 1], suggested_trim: [0, 0.06, 1, 0.94],\n"
        '          representative_frame_id: "f_0001" }\n'
        "      });\n"
        "    }\n"
        '    if (url.indexOf("/api/jobs/mock_pick_job") !== -1) {\n'
        "      return jsonResp({\n"
        '        job_id: "mock_pick_job", source_display: "lesson01.mp4",\n'
        '        status: "awaiting_pick", stage: "awaiting_pick",\n'
        '        formats: ["md", "docx"], updated_at: "2026-11-29T00:00:00Z"\n'
        "      });\n"
        "    }\n"
        '    if (url.indexOf("/api/jobs") !== -1 && (!init || !init.method ||\n'
        '        init.method === "GET")) {\n'
        "      return origFetch(input, init).then(function (resp) {\n"
        "        return resp.json().then(function (d) {\n"
        "          var jobs = (d && d.jobs) || [];\n"
        '          jobs.unshift({ job_id: "mock_pick_job",\n'
        '            source_display: "lesson01.mp4", status: "awaiting_pick",\n'
        '            updated_at: "2026-11-29T00:00:00Z" });\n'
        "          return jsonResp({ jobs: jobs });\n"
        "        });\n"
        "      });\n"
        "    }\n"
        "    return origFetch(input, init);\n"
        "  };\n"
        "})();\n</script>\n"
    )
    driver_js = r"""
<script>
window.addEventListener("load", function () {
  var results = [];
  function check(name, ok, detail) {
    results.push({ name: name, ok: !!ok, detail: detail ? String(detail) : "" });
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  (async function () {
    for (var i = 0; i < 30; i += 1) {
      if (document.documentElement.getAttribute("data-booted") === "true") break;
      await sleep(50);
    }
    var studio = document.getElementById("studio");
    var stage0 = studio.getAttribute("data-stage");
    check("booted", document.documentElement.getAttribute("data-booted") === "true");
    check("initial-compose", stage0 === "compose", stage0);
    check("drawer-initially-closed", studio.getAttribute("data-drawer") === "closed");

    // Open Setup Drawer -> AI tab
    document.getElementById("settingsBtn").click();
    await sleep(60);
    check("drawer-open-ai", studio.getAttribute("data-drawer") === "ai");
    check("ai-key-empty", document.getElementById("aiKey").value === "");
    check("main-inert", document.getElementById("main").inert === true);

    // Switch to Storage tab -> verify drives rendered
    document.getElementById("tab-storage").click();
    await sleep(100);
    check("drawer-tab-storage", studio.getAttribute("data-drawer") === "storage");
    check("drives-rendered", document.querySelectorAll("#drives .drive").length === 2);

    // Switch to MCP tab -> verify clients rendered
    document.getElementById("tab-mcp").click();
    await sleep(100);
    check("drawer-tab-mcp", studio.getAttribute("data-drawer") === "mcp");
    check("mcp-rendered", document.querySelectorAll("#mcpClients .mcp-item").length === 2);

    // Close drawer via Esc
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await sleep(60);
    check("drawer-closed-esc", studio.getAttribute("data-drawer") === "closed");
    check("main-uninert", document.getElementById("main").inert === false);

    // Language & Theme toggles
    document.getElementById("langToggleBtn").click();
    await sleep(40);
    check("lang-en", document.documentElement.lang === "en");
    var ctaTxt = document.querySelector("#ctaScan span").textContent;
    check("cta-en", ctaTxt.indexOf("Preview pages") !== -1, ctaTxt);
    document.getElementById("themeToggleBtn").click();
    await sleep(40);
    check("theme-dark", document.documentElement.getAttribute("data-theme") === "dark");
    document.getElementById("langToggleBtn").click();
    document.getElementById("themeToggleBtn").click();
    await sleep(40);
    check("lang-zh-restored", document.documentElement.lang === "zh-CN");
    check("theme-light-restored", document.documentElement.getAttribute("data-theme") === "light");

    // Refresh recent jobs to pick up mock_pick_job and enter frame_picker
    document.getElementById("refreshJobsBtn").click();
    await sleep(100);
    var pickBtn = document.querySelector("#recentList .recent-item");
    check("recent-has-pick-job", !!pickBtn);
    if (pickBtn) {
      pickBtn.click();
      await sleep(200);
      var fpStage = studio.getAttribute("data-stage");
      check("stage-frame-picker", fpStage === "frame_picker", fpStage);
      check("frames-rendered", document.querySelectorAll("#frameGrid .frame").length === 3);
      var sumTxt = document.getElementById("fpSummary").textContent;
      check("summary-initial", sumTxt.indexOf("2") !== -1, sumTxt);

      // Open ROI modal, pick preset, apply
      document.querySelector('[data-action="open-roi"]').click();
      await sleep(80);
      var roiModal = document.getElementById("roiModal");
      check("roi-modal-open", roiModal.open === true);
      document.querySelector('[data-action="roi-preset"][data-preset="center"]').click();
      await sleep(40);
      var roTxt = document.getElementById("roiReadout").textContent;
      check("roi-readout-updated", roTxt.indexOf("0.120") !== -1, roTxt);
      document.querySelector('[data-action="roi-apply"]').click();
      await sleep(60);
      check("roi-modal-closed", roiModal.open === false);
      check("roi-rescan-hint-shown", document.getElementById("roiRescanHint").hidden === false);
    }

    var errCnt = document.documentElement.getAttribute("data-js-errors");
    check("zero-js-errors", errCnt === "0", errCnt);

    var out = document.createElement("pre");
    out.id = "vs-v3-ui-results";
    out.textContent = JSON.stringify(results);
    document.body.appendChild(out);
  })();
});
</script>
"""
    harness_html = raw_template.replace("</head>", head_shim + "\n</head>", 1).replace(
        "</body>", driver_js + "\n</body>", 1
    )
    harness_path = tmp_path / "studio_v3_harness.html"
    harness_path.write_text(harness_html, encoding="utf-8")

    profile_dir = tmp_path / "edge_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    with WebStudioServer(
        work_root=work_root,
        output_root=output_root,
        lang="zh",
        template_path=harness_path,
    ) as server:
        completed = subprocess.run(
            [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile_dir}",
                "--virtual-time-budget=5000",
                "--dump-dom",
                server.url,
            ],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=45.0,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        match = re.search(
            r'<pre id="vs-v3-ui-results">(.*?)</pre>',
            completed.stdout,
            re.DOTALL,
        )
        assert match is not None, completed.stdout[-2000:]
        results: list[dict[str, Any]] = json.loads(html_mod.unescape(match.group(1)))
        failures = [entry for entry in results if not entry["ok"]]
        assert not failures, f"Headless Studio v3 checks failed: {failures}"
