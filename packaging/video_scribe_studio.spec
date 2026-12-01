# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 6 onedir spec for the portable Video-Scribe Studio Windows bundle."""

from __future__ import annotations

a = Analysis(
    ["studio_entry.py"],
    pathex=["../src"],
    binaries=[],
    datas=[
        ("../src/video_scribe/web/templates/studio.html", "video_scribe/web/templates"),
        (
            "../src/video_scribe/export/templates/inspection_report.html",
            "video_scribe/export/templates",
        ),
        (
            "../src/video_scribe/export/templates/vendor/mermaid.min.js",
            "video_scribe/export/templates/vendor",
        ),
        (
            "../src/video_scribe/export/templates/vendor/LICENSE-mermaid.txt",
            "video_scribe/export/templates/vendor",
        ),
        ("../LICENSE", "."),
        ("../config/default.yaml", "config"),
        ("../config/local_ollama.yaml", "config"),
        ("../config/local_sidecar.yaml", "config"),
    ],
    hiddenimports=[
        "pillow_heif",
        "lxml.html",
        "lxml.etree",
        "docx",
        "video_scribe.web.server",
        "video_scribe.web.launcher",
        "video_scribe.web.settings_store",
        "video_scribe.recognition.sidecar",
        "video_scribe.mcp.server",
        "video_scribe.mcp.installer",
        "video_scribe.export.pdf",
        "video_scribe.export.knowledge_base",
        "video_scribe.export.mermaid_render",
        "video_scribe.export.review_server",
        "video_scribe.presets",
        "video_scribe.cancellation",
        "video_scribe.export.registry",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "ruff",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Video-Scribe-Studio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Video-Scribe-Studio",
)
