"""Heterogeneous adversarial tests for P3.1 (FF-01 / FF-02 / FF-03).

This suite is intentionally hostile: it tries to smuggle protected markers past
the ICC allowlist, to false-positive the visual detectors on ordinary screen
content, and to crash the watermark cleaner with degenerate inputs.
"""

from __future__ import annotations

import io
import struct
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image, PngImagePlugin

from video_scribe.privacy.metadata import (
    inspect_image_metadata,
    strip_image_metadata,
    verify_image_metadata_clean,
)
from video_scribe.privacy.models import VisualDetectionConfig
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.visual_detector import (
    detect_logo_candidates,
    detect_repeated_visual_marks,
)
from video_scribe.privacy.watermark_cleaner import attenuate_faint_watermarks
from video_scribe.schemas.privacy import MarkCategory, ReasonCode, SourceRef

_STANDARD_NOTICE = "Copyright Apple Inc., 2015"
_STANDARD_NOTICES_V2 = (
    "Copyright Apple Inc., 2015",
    "Copyright (c) 1998 Hewlett-Packard Company",
    "Copyright 2000 Adobe Systems Incorporated",
    "Copyright (c) 2016 Google Inc.",
    "No copyright, use freely",
)


# --------------------------------------------------------------------------- helpers
def _source(source_id: str = "src_adv_p31") -> SourceRef:
    return SourceRef(job_id="job_adv_p31", source_id=source_id, frame_id="f_001")


def _protected(findings: list) -> list:
    return [
        finding
        for finding in findings
        if finding.category == MarkCategory.PROTECTED
        and finding.policy_reason == ReasonCode.PROTECTED_MARK
    ]


def _has_icc_metadata(findings: list) -> bool:
    return any(
        finding.category == MarkCategory.IMG_METADATA
        and finding.detector_id == "privacy.metadata.icc"
        for finding in findings
    )


def _tag_body(sig: bytes, body: bytes) -> bytes:
    return sig + b"\x00\x00\x00\x00" + body


def _text_tag(text: bytes) -> bytes:
    return _tag_body(b"text", text + b"\x00")


def _mluc_tag(records: list[str], *, gap: bytes = b"") -> bytes:
    encoded = [record.encode("utf-16-be") for record in records]
    count = len(encoded)
    rec_table_end = 16 + 12 * count
    offset = rec_table_end + len(gap)
    entries: list[bytes] = []
    for raw in encoded:
        entries.append(struct.pack(">2s2sII", b"en", b"US", len(raw), offset))
        offset += len(raw)
    return (
        b"mluc"
        + b"\x00\x00\x00\x00"
        + struct.pack(">II", count, 12)
        + b"".join(entries)
        + gap
        + b"".join(encoded)
    )


def _icc_header(profile_size: int, magic: bytes) -> bytes:
    header = bytearray(128)
    struct.pack_into(">I", header, 0, profile_size)
    header[4:8] = b"\x04\x30\x00\x00"
    header[36:40] = magic
    return bytes(header)


def _build_icc(
    tags: list[tuple[bytes, bytes]],
    *,
    magic: bytes = b"acsp",
    size_override: int | None = None,
    trailing: bytes = b"",
    prefix_body: bytes = b"",
    entry_aliases: dict[bytes, int] | None = None,
) -> bytes:
    count = len(tags)
    table_end = 132 + 12 * count
    entries: list[tuple[bytes, int, int]] = []
    body = bytearray(prefix_body)
    payload_offsets: dict[int, int] = {}
    for sig, payload in tags:
        offset = table_end + len(body)
        entries.append((sig, offset, len(payload)))
        payload_offsets[id(payload)] = offset
        body.extend(payload)
    total = table_end + len(body)
    table = bytearray(struct.pack(">I", count))
    for sig, offset, length in entries:
        table.extend(struct.pack(">4sII", sig, offset, length))
    header = _icc_header(total if size_override is None else size_override, magic)
    return header + bytes(table) + bytes(body) + trailing


def _build_icc_aliased(sig_a: bytes, sig_b: bytes, payload: bytes) -> bytes:
    table_end = 132 + 24
    total = table_end + len(payload)
    table = struct.pack(">I", 2) + b"".join(
        struct.pack(">4sII", sig, table_end, len(payload)) for sig in (sig_a, sig_b)
    )
    return _icc_header(total, b"acsp") + table + payload


def _png_with_icc(icc: bytes) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (210, 220, 230)).save(
        buf, format="PNG", icc_profile=icc
    )
    return buf.getvalue()


def _inspect_png_icc(icc: bytes, source_id: str = "icc_png") -> list:
    return inspect_image_metadata(_png_with_icc(icc), source=_source(source_id))


def _png_icc_is_stripped(icc: bytes) -> bool:
    with Image.open(io.BytesIO(_png_with_icc(icc))) as image:
        stripped = strip_image_metadata(image, image_format="PNG")
    return verify_image_metadata_clean(stripped) == []


def _plain_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 32), (200, 210, 220)).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _app_segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload


def _jpeg_with_segments(*segments: bytes) -> bytes:
    jpeg = _plain_jpeg()
    assert jpeg[:2] == b"\xff\xd8"
    return jpeg[:2] + b"".join(segments) + jpeg[2:]


def _app2_icc_chunk(chunk: bytes, seq: int, total: int) -> bytes:
    payload = b"ICC_PROFILE\x00" + bytes((seq, total)) + chunk
    return _app_segment(0xE2, payload)


def _jpeg_with_icc_chunks(icc: bytes, *, chunks: int = 2) -> bytes:
    size = max(1, (len(icc) + chunks - 1) // chunks)
    parts = [icc[idx : idx + size] for idx in range(0, len(icc), size)]
    segments = [
        _app2_icc_chunk(part, index + 1, len(parts)) for index, part in enumerate(parts)
    ]
    return _jpeg_with_segments(*segments)


def _iptc_app13(text: bytes) -> bytes:
    iim = b"\x1c\x02\x74" + struct.pack(">H", len(text)) + text
    resource = (
        b"8BIM"
        + struct.pack(">H", 0x0404)
        + b"\x00\x00"
        + struct.pack(">I", len(iim))
        + iim
    )
    if len(iim) % 2:
        resource += b"\x00"
    return _app_segment(0xED, b"Photoshop 3.0\x00" + resource)


# ===========================================================================
# FF-01  ICC standard allowlist vs smuggling matrix
# ===========================================================================
@pytest.mark.parametrize("notice", _STANDARD_NOTICES_V2)
def test_icc_v2_standard_notices_are_not_protected(notice: str) -> None:
    icc = _build_icc([(b"cprt", _text_tag(notice.encode("utf-8")))])
    findings = _inspect_png_icc(icc, "icc_v2_ok")
    assert _protected(findings) == [], notice
    assert _has_icc_metadata(findings)
    assert _png_icc_is_stripped(icc)


@pytest.mark.parametrize(
    "records",
    [
        (_STANDARD_NOTICE,),
        (_STANDARD_NOTICE, "Copyright (c) 1998 Hewlett-Packard Company"),
        (_STANDARD_NOTICE, "No copyright, use freely"),
    ],
)
def test_icc_v4_mluc_standard_notices_are_not_protected(records: tuple[str, ...]) -> None:
    icc = _build_icc([(b"cprt", _mluc_tag(list(records)))])
    findings = _inspect_png_icc(icc, "icc_v4_ok")
    assert _protected(findings) == [], records
    assert _has_icc_metadata(findings)
    assert _png_icc_is_stripped(icc)


def test_icc_multichunk_jpeg_app2_reassembled_and_stripped() -> None:
    icc = _build_icc([(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))])
    jpeg = _jpeg_with_icc_chunks(icc, chunks=2)
    findings = inspect_image_metadata(jpeg, source=_source("app2_ok"))
    assert _protected(findings) == []
    assert _has_icc_metadata(findings)

    with Image.open(io.BytesIO(jpeg)) as image:
        stripped = strip_image_metadata(image, image_format="JPEG")
    assert verify_image_metadata_clean(stripped) == []


@pytest.mark.parametrize("secret", ["CONFIDENTIAL", "TOP SECRET", "INTERNAL ONLY", "内部机密"])
@pytest.mark.parametrize("kind", ["v2", "v4"])
def test_icc_cprt_secret_keywords_hard_block(secret: str, kind: str) -> None:
    text = f"{_STANDARD_NOTICE} · {secret}"
    if kind == "v2":
        payload = _text_tag(text.encode("utf-8"))
    else:
        payload = _mluc_tag([_STANDARD_NOTICE, text])
    icc = _build_icc([(b"cprt", payload)])
    findings = _inspect_png_icc(icc, f"icc_secret_{kind}")
    assert len(_protected(findings)) >= 1, (secret, kind)


@pytest.mark.parametrize(
    "notice",
    [
        "Copyright Apple Inc., 2015 — Proprietary Acme Secret Doc",
        "Copyright Apple Inc., 2015 / Copyright Acme Corp",
        "Copyright 2026 Acme Confidential Press",
        "Copyright 2026 FooBar Publishing",
    ],
)
@pytest.mark.parametrize("kind", ["v2", "v4"])
def test_icc_cprt_substring_and_nonstandard_hard_block(notice: str, kind: str) -> None:
    if kind == "v2":
        payload = _text_tag(notice.encode("utf-8"))
    else:
        payload = _mluc_tag([notice])
    icc = _build_icc([(b"cprt", payload)])
    findings = _inspect_png_icc(icc, f"icc_nonstd_{kind}")
    assert len(_protected(findings)) >= 1, (notice, kind)


@pytest.mark.parametrize(
    "body",
    [
        b"Copyright Apple Inc., 2015\x00CONFIDENTIAL\x00",
        b"Copyright Apple Inc., 2015\x00Copyright EvilCorp\x00",
    ],
)
def test_icc_cprt_post_nul_smuggling_hard_block(body: bytes) -> None:
    icc = _build_icc([(b"cprt", _tag_body(b"text", body))])
    findings = _inspect_png_icc(icc, "icc_post_nul")
    assert len(_protected(findings)) >= 1


@pytest.mark.parametrize("secret", ["Copyright SecretCorp 2026", "内部机密", "TOP SECRET"])
def test_icc_mluc_multirecord_smuggling_hard_block(secret: str) -> None:
    icc = _build_icc([(b"cprt", _mluc_tag([_STANDARD_NOTICE, secret]))])
    findings = _inspect_png_icc(icc, "icc_mluc_multi")
    assert len(_protected(findings)) >= 1


@pytest.mark.parametrize(
    "gap",
    [
        b"CONFIDENTIAL",
        "CONFIDENTIAL".encode("utf-16-be"),
        b"Q" + "CONFIDENTIAL".encode("utf-16-be"),
        "绝密".encode("utf-16-be"),
        b"Q" + "绝密".encode("utf-16-be"),
    ],
)
def test_icc_unreferenced_interior_gap_hard_block(gap: bytes) -> None:
    icc = _build_icc(
        [(b"cprt", _mluc_tag([_STANDARD_NOTICE]))],
        prefix_body=gap,
    )
    findings = _inspect_png_icc(icc, "icc_interior_gap")
    assert len(_protected(findings)) >= 1


@pytest.mark.parametrize(
    "body",
    [
        "CONFIDENTIAL".encode("utf-16-be"),
        b"\x00" + "CONFIDENTIAL".encode("utf-16-be"),
        "绝密".encode("utf-16-be"),
        b"\x00" + "绝密".encode("utf-16-be"),
    ],
)
def test_icc_utf16_desc_smuggling_hard_block(body: bytes) -> None:
    icc = _build_icc(
        [
            (b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8"))),
            (b"desc", _tag_body(b"desc", body)),
        ]
    )
    findings = _inspect_png_icc(icc, "icc_desc")
    assert len(_protected(findings)) >= 1


@pytest.mark.parametrize(
    "trailing",
    [
        b"CONFIDENTIAL",
        "CONFIDENTIAL".encode("utf-16-be"),
        b"Q" + "CONFIDENTIAL".encode("utf-16-be"),
        "绝密".encode("utf-16-be"),
        b"Q" + "绝密".encode("utf-16-be"),
    ],
)
def test_icc_trailing_bytes_past_profile_size_hard_block(trailing: bytes) -> None:
    icc = _build_icc(
        [(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))],
        trailing=trailing,
    )
    findings = _inspect_png_icc(icc, "icc_trailing")
    assert len(_protected(findings)) >= 1


def test_icc_tag_directory_drm_signature_hard_block() -> None:
    icc = _build_icc(
        [
            (b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8"))),
            (b"DRM ", _text_tag(b"x")),
        ]
    )
    findings = _inspect_png_icc(icc, "icc_drm_sig")
    assert len(_protected(findings)) >= 1


def test_icc_tag_alias_overlap_still_scanned() -> None:
    payload = _text_tag(_STANDARD_NOTICE.encode("utf-8"))
    icc = _build_icc_aliased(b"cprt", b"desc", payload)
    findings = _inspect_png_icc(icc, "icc_alias")
    assert len(_protected(findings)) >= 1


@pytest.mark.parametrize(
    "mutate",
    ["non_acsp", "truncated", "corrupted_size"],
)
def test_icc_fail_closed_non_acsp_truncated_corrupted(mutate: str) -> None:
    icc = _build_icc([(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))])
    if mutate == "non_acsp":
        icc = _build_icc(
            [(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))],
            magic=b"XXXX",
        )
    elif mutate == "truncated":
        icc = icc[:-10]
    else:
        icc = _build_icc(
            [(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))],
            size_override=9_000_000,
        )
    findings = _inspect_png_icc(icc, f"icc_failclosed_{mutate}")
    assert len(_protected(findings)) >= 1, mutate


@pytest.mark.parametrize("mode", ["incomplete", "duplicate", "mismatched_total"])
def test_icc_malformed_multichunk_app2_fail_closed(mode: str) -> None:
    icc = _build_icc([(b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8")))])
    if mode == "incomplete":
        jpeg = _jpeg_with_segments(_app2_icc_chunk(icc, 1, 2))
    elif mode == "duplicate":
        jpeg = _jpeg_with_segments(
            _app2_icc_chunk(icc, 1, 2), _app2_icc_chunk(icc, 1, 2)
        )
    else:
        jpeg = _jpeg_with_segments(
            _app2_icc_chunk(icc, 1, 2), _app2_icc_chunk(b"tail", 2, 3)
        )
    findings = inspect_image_metadata(jpeg, source=_source(f"app2_{mode}"))
    assert len(_protected(findings)) >= 1, mode


def test_non_icc_copyright_metadata_is_never_exempted() -> None:
    # EXIF Copyright (0x8298)
    exif = Image.Exif()
    exif[0x8298] = _STANDARD_NOTICE
    buf = io.BytesIO()
    Image.new("RGB", (40, 32), (200, 210, 220)).save(
        buf, format="JPEG", exif=exif.tobytes(), quality=92
    )
    assert len(_protected(inspect_image_metadata(buf.getvalue(), source=_source("exif")))) >= 1

    # PNG tEXt copyright
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Copyright", _STANDARD_NOTICE)
    buf = io.BytesIO()
    Image.new("RGB", (40, 32), (200, 210, 220)).save(
        buf, format="PNG", pnginfo=pnginfo
    )
    assert len(_protected(inspect_image_metadata(buf.getvalue(), source=_source("png_text")))) >= 1

    # XMP dc:rights
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_itxt(
        "XML:com.adobe.xmp",
        f'<x:xmpmeta><rdf:Description dc:rights="{_STANDARD_NOTICE}"/></x:xmpmeta>',
    )
    buf = io.BytesIO()
    Image.new("RGB", (40, 32), (200, 210, 220)).save(
        buf, format="PNG", pnginfo=pnginfo
    )
    assert len(_protected(inspect_image_metadata(buf.getvalue(), source=_source("xmp")))) >= 1

    # IPTC (2, 116)
    jpeg = _jpeg_with_segments(_iptc_app13(_STANDARD_NOTICE.encode("utf-8")))
    assert len(_protected(inspect_image_metadata(jpeg, source=_source("iptc")))) >= 1


def test_icc_unpaired_utf16_surrogates_do_not_crash() -> None:
    garbage = b"\xd8\x00" * 6 + b"\x00\xd8" * 6 + b"\xdc"
    icc = _build_icc(
        [
            (b"cprt", _text_tag(_STANDARD_NOTICE.encode("utf-8"))),
            (b"desc", _tag_body(b"desc", garbage)),
        ]
    )
    findings = _inspect_png_icc(icc, "icc_surrogate")
    assert isinstance(findings, list)
    assert findings


# ===========================================================================
# FF-02  Visual detector adversarial matrix
# ===========================================================================
def _screen_photo_scene() -> np.ndarray:
    canvas = np.full((900, 1200, 3), 195, dtype=np.uint8)
    ys = np.arange(900, dtype=np.float32)[:, None, None]
    canvas = np.clip(canvas.astype(np.float32) + 4.0 * np.cos(ys / 900.0 * np.pi), 0, 255).astype(
        np.uint8
    )
    # Dark screen bezel borders (cx=0 / cy=0).
    canvas[:14, :] = 40
    canvas[-14:, :] = 40
    canvas[:, :12] = 40
    canvas[:, -12:] = 40
    lines = (
        "Photographed screen paragraph one about the quarterly plan",
        "Second distinct row with different words and punctuation",
        "Third row mentions deployment windows and rollback safety",
        "Fourth row lists owners and review checkpoints explicitly",
        "Fifth row closes with outstanding action items for next week",
    )
    for idx, line in enumerate(lines):
        cv2.putText(
            canvas,
            line,
            (70, 170 + idx * 90),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (60, 60, 60),
            2,
            cv2.LINE_AA,
        )
    return canvas


def test_screen_photo_no_false_repeats_on_text_or_bezel() -> None:
    scene = Image.fromarray(cv2.cvtColor(_screen_photo_scene(), cv2.COLOR_BGR2RGB))
    assert detect_repeated_visual_marks(scene, source=_source("photo_clean")) == []


def _heading_scene(colors: tuple[tuple[int, int, int], ...]) -> np.ndarray:
    canvas = np.full((900, 1200, 3), 250, dtype=np.uint8)
    for idx, color in enumerate(colors):
        x = 120 + idx * 80
        cv2.rectangle(canvas, (x, 30), (x + 46, 70), color, -1)
    # Dark corner bezel strips touching the frame border.
    cv2.rectangle(canvas, (0, 0), (180, 18), (30, 30, 30), -1)
    cv2.rectangle(canvas, (1020, 882), (1200, 900), (30, 30, 30), -1)
    return canvas


def test_logo_no_false_positives_on_horizontal_headings_or_bezel() -> None:
    mono = Image.fromarray(
        cv2.cvtColor(_heading_scene(((45, 45, 45),) * 5), cv2.COLOR_BGR2RGB)
    )
    assert detect_logo_candidates(mono, source=_source("heading_mono")) == []

    colored = Image.fromarray(
        cv2.cvtColor(
            _heading_scene(
                ((40, 60, 220), (60, 210, 60), (220, 80, 40), (40, 200, 220), (200, 60, 180))
            ),
            cv2.COLOR_BGR2RGB,
        )
    )
    assert detect_logo_candidates(colored, source=_source("heading_color")) == []


def _sparse_decor_scene() -> np.ndarray:
    canvas = np.full((900, 1200, 3), 252, dtype=np.uint8)
    for idx, line in enumerate(("Sparse note", "Few words only", "Mostly blank")):
        cv2.putText(
            canvas,
            line,
            (80, 110 + idx * 44),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (32, 32, 32),
            2,
            cv2.LINE_AA,
        )
    tile = np.zeros((36, 110), dtype=np.uint8)
    cv2.putText(tile, "DECOR", (4, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, 255, 2, cv2.LINE_AA)
    mask = tile > 60
    alpha = 0.47
    tint = (150, 90, 210)  # BGR, colored so body-text-row filtering must not eat it
    x = int(0.945 * 1200) - 110
    for y in (180, 360, 540, 720):
        region = canvas[y : y + 36, x : x + 110].astype(np.float32)
        for ch in range(3):
            channel = region[:, :, ch]
            channel[mask] = (1.0 - alpha) * channel[mask] + alpha * float(tint[ch])
        canvas[y : y + 36, x : x + 110] = np.clip(region, 0, 255).astype(np.uint8)
    return canvas


def test_sparse_page_right_margin_decor_watermarks_still_detected() -> None:
    sparse = Image.fromarray(cv2.cvtColor(_sparse_decor_scene(), cv2.COLOR_BGR2RGB))
    dark_pixels = np.count_nonzero(cv2.cvtColor(np.asarray(sparse), cv2.COLOR_RGB2GRAY) < 90)
    assert dark_pixels / float(sparse.width * sparse.height) < 0.01

    hits = detect_repeated_visual_marks(sparse, source=_source("sparse_decor"))
    assert len(hits) >= 3
    assert all(finding.category == MarkCategory.VIS_REPEAT for finding in hits)
    assert all(finding.bbox_norm is not None for finding in hits)
    assert all(finding.bbox_norm.x1 >= 0.80 for finding in hits)  # type: ignore[union-attr]


def _make_watermark_tile(text: str = "INTERNAL", angle: float = 28.0) -> np.ndarray:
    tile = np.zeros((110, 220, 3), dtype=np.uint8)
    cv2.putText(
        tile,
        text,
        (16, 70),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.1,
        (255, 255, 255),
        3,
        cv2.LINE_AA,
    )
    center = (tile.shape[1] / 2.0, tile.shape[0] / 2.0)
    rot = cv2.getRotationMatrix2D(center, angle, 1.0)
    return cv2.warpAffine(tile, rot, (tile.shape[1], tile.shape[0]))


def _overlay_tiled_watermark(
    canvas: np.ndarray,
    *,
    alpha: float = 0.22,
    tint: tuple[int, int, int] = (170, 120, 120),
) -> np.ndarray:
    base = canvas.astype(np.float32).copy()
    mask_tile = _make_watermark_tile()[:, :, 0] > 40
    th, tw = mask_tile.shape
    for px, py in ((120, 130), (680, 130), (380, 410), (120, 680), (680, 680)):
        y2 = min(base.shape[0], py + th)
        x2 = min(base.shape[1], px + tw)
        sub_mask = mask_tile[: y2 - py, : x2 - px]
        for ch in range(3):
            region = base[py:y2, px:x2, ch]
            region[sub_mask] = (1.0 - alpha) * region[sub_mask] + alpha * float(tint[ch])
    return np.clip(base, 0, 255).astype(np.uint8)


def _dark_page(with_watermark: bool) -> Image.Image:
    dark = np.full((900, 1200, 3), 28, dtype=np.uint8)
    for idx, line in enumerate(
        (
            "Dark mode heading with bright text",
            "Second bright line with unique wording",
            "Third bright line about local pipelines",
            "Fourth bright line closing the section",
        )
    ):
        cv2.putText(
            dark,
            line,
            (120, 120 + idx * 52),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.62,
            (225, 225, 225),
            2,
            cv2.LINE_AA,
        )
    if with_watermark:
        dark = _overlay_tiled_watermark(dark, alpha=0.25, tint=(110, 110, 140))
    return Image.fromarray(cv2.cvtColor(dark, cv2.COLOR_BGR2RGB))


def test_dark_theme_white_text_no_false_repeat_but_watermark_detected() -> None:
    clean = _dark_page(with_watermark=False)
    assert detect_repeated_visual_marks(clean, source=_source("dark_text_only")) == []

    watermarked = _dark_page(with_watermark=True)
    hits = detect_repeated_visual_marks(watermarked, source=_source("dark_wm"))
    assert len(hits) >= 3
    assert all(finding.category == MarkCategory.VIS_REPEAT for finding in hits)


def test_genuine_corner_emblems_still_detected() -> None:
    mono = np.full((900, 1200, 3), 250, dtype=np.uint8)
    cv2.rectangle(mono, (60, 60), (106, 106), (30, 30, 30), -1)
    mono_findings = detect_logo_candidates(
        Image.fromarray(cv2.cvtColor(mono, cv2.COLOR_BGR2RGB)),
        source=_source("emblem_mono"),
    )
    assert any(finding.category == MarkCategory.VIS_LOGO for finding in mono_findings)
    assert all(finding.bbox_norm is not None for finding in mono_findings)

    colored = np.full((900, 1200, 3), 250, dtype=np.uint8)
    cv2.circle(colored, (1080, 90), 34, (20, 90, 210), -1)
    cv2.putText(
        colored, "A", (1068, 104), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 3
    )
    colored_findings = detect_logo_candidates(
        Image.fromarray(cv2.cvtColor(colored, cv2.COLOR_BGR2RGB)),
        source=_source("emblem_color"),
    )
    assert any(finding.category == MarkCategory.VIS_LOGO for finding in colored_findings)


def test_logo_template_match_and_protected_ocr_upgrade(tmp_path: Path) -> None:
    emblem = np.full((72, 72, 3), 252, dtype=np.uint8)
    cv2.rectangle(emblem, (10, 10), (62, 62), (20, 50, 190), 4)
    cv2.circle(emblem, (36, 36), 14, (210, 80, 20), -1)

    scene = np.full((900, 1200, 3), 252, dtype=np.uint8)
    scene[30:102, 40:112] = emblem
    template_path = tmp_path / "emblem.png"
    Image.fromarray(cv2.cvtColor(emblem, cv2.COLOR_BGR2RGB)).save(template_path)

    cfg = VisualDetectionConfig(logo_template_paths=(str(template_path),))
    findings = detect_logo_candidates(
        Image.fromarray(cv2.cvtColor(scene, cv2.COLOR_BGR2RGB)),
        source=_source("logo_tmpl"),
        config=cfg,
    )
    assert any(
        finding.detector_id == "privacy.visual.logo_template"
        and finding.bbox_norm is not None
        for finding in findings
    )

    # Repeated watermark + PROTECTED OCR overlap upgrade.
    doc = np.full((900, 1200, 3), 252, dtype=np.uint8)
    cv2.putText(
        doc,
        "Engineering review",
        (120, 100),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.9,
        (20, 20, 20),
        2,
    )
    watermarked = Image.fromarray(
        cv2.cvtColor(_overlay_tiled_watermark(doc), cv2.COLOR_BGR2RGB)
    )
    repeat_hits = detect_repeated_visual_marks(watermarked, source=_source("repeat_prot"))
    assert len(repeat_hits) >= 3
    first_box = repeat_hits[0].bbox_norm
    assert first_box is not None
    upgraded = detect_repeated_visual_marks(
        watermarked,
        source=_source("repeat_prot_up"),
        ocr_boxes=(OcrTextBox(text="CONFIDENTIAL", bbox_norm=first_box, confidence=0.95),),
    )
    assert any(
        finding.category == MarkCategory.PROTECTED
        and finding.policy_reason == ReasonCode.PROTECTED_MARK
        for finding in upgraded
    )


# ===========================================================================
# FF-03  Watermark cleaner extreme edge cases
# ===========================================================================
def test_watermark_cleaner_degenerate_inputs_never_crash() -> None:
    rng = np.random.default_rng(20261204)
    inputs: list[tuple[str, np.ndarray]] = [
        ("tiny_1x1_black", np.zeros((1, 1, 3), dtype=np.uint8)),
        ("tiny_1x1_white", np.full((1, 1, 3), 255, dtype=np.uint8)),
        ("tiny_16x16_white", np.full((16, 16, 3), 255, dtype=np.uint8)),
        ("tiny_16x16_black", np.zeros((16, 16, 3), dtype=np.uint8)),
        ("solid_white", np.full((200, 240, 3), 255, dtype=np.uint8)),
        ("solid_black", np.zeros((200, 240, 3), dtype=np.uint8)),
        ("pure_noise", rng.integers(0, 256, size=(200, 240, 3), dtype=np.uint8)),
        ("gray_2d", rng.integers(0, 256, size=(160, 200), dtype=np.uint8)),
        ("gray_3d", rng.integers(0, 256, size=(160, 200, 1), dtype=np.uint8)),
        ("bgra", rng.integers(0, 256, size=(140, 180, 4), dtype=np.uint8)),
        (
            "float_unit",
            rng.random((96, 128, 3)).astype(np.float32),
        ),
    ]

    for label, source in inputs:
        for mode in ("off", "auto", "on"):
            first = attenuate_faint_watermarks(source, mode=mode)
            second = attenuate_faint_watermarks(source, mode=mode)
            assert first.image.shape == source.shape, (label, mode)
            assert first.image.dtype == np.uint8, (label, mode)
            assert np.array_equal(first.image, second.image), (label, mode)
            assert first.applied == second.applied, (label, mode)
            assert 0.0 <= first.ink_retention_ratio <= 1.0, (label, mode)

            if mode == "off" or min(source.shape[:2]) < 24:
                assert first.applied is False, (label, mode)
                assert first.detected_faint_watermark is False, (label, mode)

        if source.ndim == 3 and source.shape[2] == 4:
            result = attenuate_faint_watermarks(source, mode="auto")
            assert np.array_equal(result.image[:, :, 3], source[:, :, 3])

    # 2D grayscale must stay 2D; BGRA must keep 4 channels.
    assert attenuate_faint_watermarks(inputs[7][1], mode="auto").image.ndim == 2
    assert attenuate_faint_watermarks(inputs[9][1], mode="auto").image.shape[2] == 4


def test_watermark_cleaner_float_input_is_scaled_and_contiguous() -> None:
    source = np.linspace(0.0, 1.0, 48 * 64 * 3, dtype=np.float32).reshape(48, 64, 3)
    result = attenuate_faint_watermarks(source, mode="off")
    assert result.image.dtype == np.uint8
    assert result.image.shape == source.shape
    assert int(result.image.min()) <= 1
    assert int(result.image.max()) >= 253
    assert result.image.flags["C_CONTIGUOUS"]
