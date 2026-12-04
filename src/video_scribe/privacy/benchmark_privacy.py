"""Deterministic P2 privacy benchmarks (offline mock transport, zero network).

This module must never import the HTTP client library directly: all mock
transports and responses are built through ``video_scribe.privacy.gateway``.
"""

from __future__ import annotations

import gc
import hashlib
import json
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from video_scribe.config import (
    AppConfig,
    ExportConfig,
    IngestConfig,
    PrivacyConfig,
    RecognitionConfig,
    StitchingConfig,
)
from video_scribe.privacy.gateway import (
    build_mock_json_response,
    create_mock_async_transport,
)
from video_scribe.privacy.models import VisualDetectionConfig
from video_scribe.privacy.sanitizer import OcrTextBox
from video_scribe.privacy.visual_detector import (
    assess_content_overlap,
    detect_logo_candidates,
    detect_repeated_visual_marks,
)
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.pipeline import BenchmarkMetrics
from video_scribe.schemas.privacy import (
    ApprovedDestination,
    AuthorizationRecord,
    DestinationTrustClass,
    MarkCategory,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)

_MOCK_HOST = "mock-privacy-vlm.example"
_MOCK_BASE_URL = f"https://{_MOCK_HOST}/v1"
_MOCK_MODEL = "mock-vlm"
_CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
_CANARY_EMP = "CANARY_EMP_88120"
_CANARY_EXIF = "CANARY_GPS_37.7749_-122.4194"
_PROTECTED_TITLE = "内部机密"
_PII_BOX = NormBBox(x1=0.015, y1=0.932, x2=0.45, y2=0.988)


def _font(size: int) -> Any:
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def _draw_doc_page(
    size: tuple[int, int],
    page_index: int,
    *,
    pii_text: str,
    draw_mark: bool,
    draw_logo: bool,
) -> Image.Image:
    width, height = size
    image = Image.new("RGB", size, (250, 250, 247))
    draw = ImageDraw.Draw(image)
    title_font = _font(max(18, width // 34))
    body_font = _font(max(12, width // 64))
    mono_font = _font(max(10, width // 80))
    draw.rectangle((0, 0, width, int(height * 0.008)), fill=(32, 84, 150))
    draw.text(
        (int(width * 0.05), int(height * 0.075)),
        "Privacy Benchmark",
        font=title_font,
        fill=(24, 28, 34),
    )
    draw.text(
        (int(width * 0.05), int(height * 0.13)),
        f"Section {page_index + 1}: retention metrics and sanitized evidence",
        font=body_font,
        fill=(60, 66, 74),
    )
    palette = [(214, 228, 245), (232, 222, 205), (218, 236, 220), (238, 214, 214)]
    draw.rectangle(
        (int(width * 0.70), int(height * 0.08), int(width * 0.90), int(height * 0.18)),
        fill=palette[page_index % len(palette)],
    )
    draw.text(
        (int(width * 0.74), int(height * 0.095)),
        f"PAGE {page_index + 1}",
        font=title_font,
        fill=(24, 28, 34),
    )

    top = int(height * 0.20)
    for row in range(4):
        y = top + row * int(height * 0.045)
        draw.text(
            (int(width * 0.05), y),
            f"Body paragraph {row + 1}: deterministic synthetic document text "
            "for privacy fidelity checks.",
            font=body_font,
            fill=(48, 52, 58),
        )

    table_top = int(height * 0.40)
    draw.rectangle(
        (int(width * 0.05), table_top, int(width * 0.55), table_top + int(height * 0.16)),
        outline=(120, 126, 134),
    )
    draw.text(
        (int(width * 0.06), table_top + 6),
        "Retention Metrics",
        font=body_font,
        fill=(28, 30, 34),
    )
    for row in range(2):
        y = table_top + int(height * 0.06) + row * int(height * 0.04)
        draw.line((int(width * 0.05), y, int(width * 0.55), y), fill=(150, 154, 160))
        draw.text((int(width * 0.06), y + 3), f"metric_{row}", font=mono_font, fill=(40, 44, 50))
        draw.text((int(width * 0.34), y + 3), f"{98 - row}", font=mono_font, fill=(40, 44, 50))

    code_top = int(height * 0.60)
    draw.rectangle(
        (int(width * 0.05), code_top, int(width * 0.62), code_top + int(height * 0.18)),
        fill=(238, 240, 243),
        outline=(190, 194, 200),
    )
    for idx, line in enumerate(
        ("def tokenize(text):", "    return text.split()", "# sanitized payload")
    ):
        draw.text(
            (int(width * 0.06), code_top + 6 + idx * int(height * 0.045)),
            line,
            font=mono_font,
            fill=(30, 34, 40),
        )

    draw.text(
        (int(width * 0.05), int(height * 0.83)),
        "E = mc^2  |  coverage = retained / total",
        font=body_font,
        fill=(32, 36, 42),
    )

    banner = [(38, 86, 156), (158, 62, 62), (42, 132, 82), (150, 108, 28)]
    draw.rectangle(
        (0, int(height * 0.91), width, height),
        fill=banner[page_index % len(banner)],
    )
    draw.text(
        (int(width * 0.05), int(height * 0.925)),
        f"PAGE {page_index + 1} / SANITIZED EVIDENCE",
        font=body_font,
        fill=(250, 250, 250),
    )

    if draw_mark:
        overlay = Image.new("RGBA", size, (0, 0, 0, 0))
        mark = ImageDraw.Draw(overlay)
        mark_font = _font(max(14, width // 70))
        for row in range(5):
            x = int(width * 0.945)
            y = int(height * (0.28 + 0.11 * row))
            mark.text((x, y), "DECOR", font=mark_font, fill=(90, 90, 90, 120))
        image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (int(width * 0.015), int(height * 0.932), int(width * 0.45), int(height * 0.988)),
        fill=(250, 250, 247),
    )
    draw.text(
        (int(width * 0.02), int(height * 0.945)),
        pii_text,
        font=body_font,
        fill=(28, 30, 34),
    )

    if draw_logo:
        draw = ImageDraw.Draw(image)
        lx = width - 38
        ly = int(height * 0.03)
        draw.rectangle(
            (lx, ly, lx + 30, ly + 30),
            fill=(20, 60, 120),
            outline=(250, 210, 80),
            width=2,
        )
        draw.ellipse((lx + 8, ly + 8, lx + 28, ly + 28), fill=(250, 210, 80))
    return image


def _exif_photo(path: Path, page_index: int, *, protected: bool) -> None:
    width, height = 1600, 1200
    image = Image.new("RGB", (width, height), (251, 250, 248))
    draw = ImageDraw.Draw(image)
    title_font = _font(52)
    body_font = _font(28)
    draw.text(
        (90, 70),
        _PROTECTED_TITLE if protected else "Offline Capture",
        font=title_font,
        fill=(28, 30, 34),
    )
    draw.text(
        (90, 150),
        f"Photo page {page_index + 1}: EXIF sanitization canary",
        font=body_font,
        fill=(54, 60, 68),
    )
    for row in range(6):
        draw.text(
            (90, 240 + row * 62),
            f"Body line {row + 1}: deterministic photo text for privacy benchmark coverage.",
            font=body_font,
            fill=(46, 50, 56),
        )
    draw.rectangle((90, 720, 900, 980), outline=(130, 136, 144))
    draw.text((110, 740), "Retention Metrics", font=body_font, fill=(28, 30, 34))
    for row in range(2):
        draw.text((110, 800 + row * 60), f"metric_{row}", font=body_font, fill=(40, 44, 50))
        draw.text((520, 800 + row * 60), f"{99 - row}", font=body_font, fill=(40, 44, 50))

    exif = Image.Exif()
    exif[0x010F] = "CanaryCam"
    exif[0x0110] = "CanaryModel-9"
    exif[0x010E] = _CANARY_EXIF
    exif[0x013B] = "Canary Artist"
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (37.0, 46.0, 0.0)
    gps[3] = "W"
    gps[4] = (122.0, 25.0, 0.0)
    image.save(path, format="JPEG", quality=92, exif=exif)


def _approval(job_id: str, destination_id: str) -> AuthorizationRecord:
    now = datetime.now(UTC)
    return AuthorizationRecord(
        authorization_id=f"auth_{job_id}",
        job_id=job_id,
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        grantor_role="owner",
        allowed_categories=tuple(MarkCategory),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        allowed_destination_ids=(destination_id,),
        issued_at_utc=(now - timedelta(minutes=1)).isoformat(),
        expires_at_utc=(now + timedelta(hours=1)).isoformat(),
        revoked_at_utc=None,
    )


def _privacy_config() -> PrivacyConfig:
    destination = ApprovedDestination(
        destination_id="mock_privacy_vlm",
        trust_class=DestinationTrustClass.APPROVED_CLOUD,
        scheme="https",
        host=_MOCK_HOST,
        path_prefix="/v1/",
        allowed_models=(_MOCK_MODEL,),
        allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
        require_tls=True,
    )
    return PrivacyConfig.strict_default().model_copy(
        update={"approved_destinations": [destination], "org_policy_locked_failure": True}
    )


def _app_config() -> AppConfig:
    return AppConfig(
        ingest=IngestConfig(
            scan_fps=2.0,
            scan_width=640,
            roi_sample_frames=5,
            segment_duration_sec=60.0,
            segment_overlap_sec=2.0,
        ),
        recognition=RecognitionConfig(
            base_url=_MOCK_BASE_URL,
            model=_MOCK_MODEL,
            batch_size_page=4,
            batch_size_scroll=4,
            concurrency=1,
            use_sequential_anchor=True,
            max_image_long_edge=2048,
        ),
        stitching=StitchingConfig(enable_llm_arbiter=False),
        export=ExportConfig(formats=[ExportFormat.MARKDOWN, ExportFormat.JSON_IR]),
        privacy=_privacy_config(),
    )


def _mock_response_blocks() -> list[dict[str, Any]]:
    return [
        {"type": "heading", "level": 1, "text": "Privacy Benchmark"},
        {
            "type": "paragraph",
            "text": "Sanitized offline evidence for retention metrics and deterministic fidelity.",
        },
        {
            "type": "table",
            "headers": ["Retention Metrics", "Value"],
            "rows": [["metric_0", "98"], ["metric_1", "97"]],
        },
        {
            "type": "code",
            "language": "python",
            "text": "def tokenize(text):\n    return text.split()",
        },
        {"type": "equation", "text": "E = mc^2"},
    ]


def _expected_blocks() -> list[DocumentBlock]:
    return [
        DocumentBlock(block_type=BlockType.HEADING, text="Privacy Benchmark", heading_level=1),
        DocumentBlock(
            block_type=BlockType.PARAGRAPH,
            text="Sanitized offline evidence for retention metrics and deterministic fidelity.",
        ),
        DocumentBlock(
            block_type=BlockType.TABLE,
            table_headers=["Retention Metrics", "Value"],
            table_rows=[["metric_0", "98"], ["metric_1", "97"]],
        ),
        DocumentBlock(
            block_type=BlockType.CODE,
            code_language="python",
            text="def tokenize(text):\n    return text.split()",
        ),
        DocumentBlock(block_type=BlockType.EQUATION, text="E = mc^2"),
    ]


def _is_redacted(image: Image.Image) -> bool:
    width, height = image.size
    crop = np.asarray(
        image.crop(
            (
                int(width * _PII_BOX.x1),
                int(height * _PII_BOX.y1),
                int(width * _PII_BOX.x2),
                int(height * _PII_BOX.y2),
            )
        ).convert("L")
    )
    return float(crop.mean()) < 120.0 or float(crop.std()) < 12.0


class _OcrProbe:
    """Deterministic OCR: emits a PII/classification box only when not yet redacted."""

    def __init__(self, *, protected: bool = False) -> None:
        self.protected = protected
        self.calls: list[tuple[int, int]] = []

    def __call__(self, image: Image.Image) -> Sequence[OcrTextBox]:
        self.calls.append(image.size)
        if self.protected:
            return [
                OcrTextBox(
                    text=_PROTECTED_TITLE,
                    bbox_norm=NormBBox(x1=0.05, y1=0.05, x2=0.30, y2=0.12),
                    confidence=0.98,
                )
            ]
        if _is_redacted(image):
            return []
        return [
            OcrTextBox(
                text=f"{_CANARY_EMAIL} {_CANARY_EMP}",
                bbox_norm=_PII_BOX,
                confidence=0.98,
            )
        ]


def _ratio_p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[index]


def _fresh_work(scenario_dir: Path) -> Path:
    import shutil

    work = scenario_dir / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    return work


def _run_pii_video(scenario_dir: Path) -> BenchmarkMetrics:
    from video_scribe.benchmark import (
        _encode_frames,
        _evaluate_benchmark,
        _read_markdown_artifact,
        measure_peak_rss_mb,
    )
    from video_scribe.pipeline import VideoScribePipeline
    from video_scribe.schemas.video import MotionMode

    # Synthesize 4 distinct 1080p pages and repeat each 3x (12 frames total)
    # without holding 12 full-size copies simultaneously in RAM.
    page_images = [
        _draw_doc_page(
            (1920, 1080),
            page,
            pii_text=f"{_CANARY_EMAIL} / {_CANARY_EMP} / page {page + 1}",
            draw_mark=page in (0, 2),
            draw_logo=False,
        )
        for page in range(4)
    ]
    frames = [page_images[index // 3] for index in range(12)]
    video_path = _encode_frames(frames, scenario_dir / "input.mp4", 3)
    before_sha = hashlib.sha256(video_path.read_bytes()).hexdigest()
    del frames
    for img in page_images:
        img.close()
    del page_images
    gc.collect()
    rss_before = measure_peak_rss_mb()

    captured: list[bytes] = []
    bypass_hosts: list[str] = []

    async def handler(request: Any) -> Any:
        captured.append(request.content or b"")
        if request.url.host != _MOCK_HOST:
            bypass_hosts.append(str(request.url.host))
        return build_mock_json_response(
            200,
            {
                "id": "mock-response",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"blocks": _mock_response_blocks()}),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    ocr = _OcrProbe()
    pipeline = VideoScribePipeline(
        _app_config(),
        privacy_authorization=_approval("bench_privacy_video", "mock_privacy_vlm"),
        privacy_gateway_transport=create_mock_async_transport(handler),
        privacy_ocr_provider=ocr,
        privacy_dns_resolver=lambda _host, _port: ["93.184.216.34"],
    )
    started = time.perf_counter()
    result = pipeline.extract(
        video_path,
        job_id="bench_privacy_video",
        mode=MotionMode.PAGE_FLIP,
        work_dir=_fresh_work(scenario_dir),
        output_dir=scenario_dir / "out",
    )
    elapsed = time.perf_counter() - started
    markdown = _read_markdown_artifact(result)

    assert not bypass_hosts, f"unauthorized bypass requests: {bypass_hosts}"
    assert captured, "expected sanitized outbound VLM requests"
    assert ocr.calls, "local OCR preprocessor was not invoked"
    assert hashlib.sha256(video_path.read_bytes()).hexdigest() == before_sha, "Z0 input mutated"
    payload_blob = b"\n".join(captured)
    assert _CANARY_EMAIL.encode() not in payload_blob, "canary email leaked to outbound payload"
    assert _CANARY_EMP.encode() not in payload_blob, "canary employee id leaked to outbound payload"
    assert _CANARY_EMAIL not in markdown and _CANARY_EMP not in markdown, (
        "canary leaked to markdown"
    )

    z1_files = sorted((scenario_dir / "work" / "privacy").rglob("z1_*.png")) + sorted(
        (scenario_dir / "work" / "privacy").rglob("z1_*.webp")
    )
    assert z1_files, "expected Z1 sanitized crops on disk"
    for z1_path in z1_files:
        with Image.open(z1_path) as z1_image:
            assert _is_redacted(z1_image.convert("RGB")), f"canary region not redacted: {z1_path}"

    keyframes = result.keyframes
    assert len({round(kf.timestamp_sec, 3) for kf in keyframes}) == len(keyframes)
    assert len(ocr.calls) >= len(keyframes), "not every dynamic keyframe was independently checked"

    from video_scribe.privacy.policy import PrivacyPolicyEngine

    policy = PrivacyPolicyEngine(_privacy_config())
    from video_scribe.privacy.engine import PrivacyEngine

    engine = PrivacyEngine(policy_engine=policy, ocr_provider=_OcrProbe())
    timings: list[float] = []
    for record in keyframes[:4]:
        source = SourceRef(
            job_id="bench_privacy_video",
            source_id="pii_video",
            frame_id=record.frame_id,
            timestamp_ms=int(record.timestamp_sec * 1000),
            transform_id="t0",
        )
        t0 = time.perf_counter()
        engine.inspect_frame(Path(record.image_path), source=source)
        timings.append((time.perf_counter() - t0) * 1000.0)
    p95 = _ratio_p95(timings)
    assert p95 <= 150.0, f"single-frame preprocessing p95 {p95:.1f}ms exceeds 150ms"
    rss_delta = measure_peak_rss_mb() - rss_before
    assert rss_delta <= 25.0, f"scan peak RSS delta {rss_delta:.1f}MB exceeds +25MB"

    metrics = _evaluate_benchmark(
        scenario_name="privacy_pii_video",
        expected_blocks=_expected_blocks(),
        expected_markers=["Privacy Benchmark", "Retention Metrics"],
        keyframes=keyframes,
        document=result.document,
        markdown_text=markdown,
        elapsed_sec=elapsed,
    )
    assert metrics.table_fidelity >= 0.95
    assert metrics.code_fidelity >= 0.95
    assert metrics.latex_fidelity >= 0.95
    assert metrics.passed, f"privacy_pii_video metrics failed: {metrics}"
    return metrics


def _watermarked_table_photo(path: Path) -> Image.Image:
    image = _draw_doc_page(
        (1200, 900),
        0,
        pii_text="Offline body",
        draw_mark=False,
        draw_logo=False,
    )
    draw = ImageDraw.Draw(image)
    width, height = image.size
    draw.rectangle(
        (
            int(width * 0.05),
            int(height * 0.40),
            int(width * 0.55),
            int(height * 0.435),
        ),
        fill=(32, 36, 42),
    )
    draw.text(
        (int(width * 0.06), int(height * 0.404)),
        "Retention Metrics",
        font=_font(24),
        fill=(250, 250, 248),
    )
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _font(26)
    for col in range(4):
        for row in range(5):
            draw.text(
                (120 + 260 * col, 160 + 150 * row),
                "DECOR",
                font=font,
                fill=(110, 110, 110, 70),
            )
    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle((1080, 24, 1152, 96), fill=(20, 60, 120), outline=(250, 210, 80), width=3)
    draw.ellipse((1094, 38, 1138, 82), fill=(250, 210, 80))
    image.save(path, format="JPEG", quality=94)
    return image


def _run_protected_photo(scenario_dir: Path) -> BenchmarkMetrics:
    from video_scribe.pipeline import VideoScribePipeline
    from video_scribe.privacy.metadata import verify_image_metadata_clean

    started = time.perf_counter()
    photo_dir = scenario_dir / "photos"
    photo_dir.mkdir(parents=True, exist_ok=True)

    protected_dir = scenario_dir / "protected"
    protected_dir.mkdir(parents=True, exist_ok=True)
    _exif_photo(protected_dir / "protected.jpg", 0, protected=True)

    clean_dir = scenario_dir / "clean"
    clean_dir.mkdir(parents=True, exist_ok=True)
    for index in range(6):
        _exif_photo(clean_dir / f"page_{index:02d}.jpg", index, protected=False)
    _watermarked_table_photo(photo_dir / "watermark.jpg")

    captured: list[bytes] = []

    async def handler(request: Any) -> Any:
        captured.append(request.content or b"")
        assert request.url.host == _MOCK_HOST, f"unauthorized host {request.url.host}"
        return build_mock_json_response(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"blocks": _mock_response_blocks()}),
                        }
                    }
                ]
            },
        )

    transport = create_mock_async_transport(handler)

    blocked_pipeline = VideoScribePipeline(
        _app_config(),
        privacy_authorization=_approval("bench_privacy_photo_blocked", "mock_privacy_vlm"),
        privacy_gateway_transport=transport,
        privacy_ocr_provider=_OcrProbe(protected=True),
        privacy_dns_resolver=lambda _host, _port: ["93.184.216.34"],
    )
    blocked = False
    try:
        blocked_pipeline.extract_images(
            [protected_dir],
            job_id="bench_privacy_photo_blocked",
            work_dir=_fresh_work(scenario_dir / "blocked"),
            output_dir=scenario_dir / "blocked_out",
        )
    except Exception as exc:  # noqa: BLE001 - benchmark asserts a fail-closed block
        blocked = "Privacy" in type(exc).__name__ or "privacy" in str(exc).lower()
    assert blocked, "protected classification did not fail closed"
    assert not captured, "protected page produced outbound requests"

    clean_pipeline = VideoScribePipeline(
        _app_config(),
        privacy_authorization=_approval("bench_privacy_photo_clean", "mock_privacy_vlm"),
        privacy_gateway_transport=transport,
        privacy_ocr_provider=lambda _image: (),
        privacy_dns_resolver=lambda _host, _port: ["93.184.216.34"],
    )
    result = clean_pipeline.extract_images(
        [clean_dir],
        job_id="bench_privacy_photo_clean",
        work_dir=_fresh_work(scenario_dir / "clean"),
        output_dir=scenario_dir / "clean_out",
    )
    assert len(result.keyframes) == 6, f"expected 6 photo keyframes, got {len(result.keyframes)}"
    clean_privacy_dir = scenario_dir / "clean" / "work" / "privacy"
    z1_paths = sorted(clean_privacy_dir.rglob("z1_*.png")) + sorted(
        clean_privacy_dir.rglob("z1_*.webp")
    )
    assert len(z1_paths) == 6, f"expected 6 Z1 sanitized photos, got {len(z1_paths)}"
    for path in z1_paths:
        payload = path.read_bytes()
        assert not verify_image_metadata_clean(payload), (
            f"EXIF canary survived sanitization: {path}"
        )
        assert b"CanaryCam" not in payload

    with Image.open(photo_dir / "watermark.jpg") as mark_img:
        rgb = mark_img.convert("RGB")
    visual_config = VisualDetectionConfig(
        enable_repeat=True,
        enable_logo=True,
        logo_template_paths=(),
        min_repeat_tiles=3,
    )
    source = SourceRef(
        job_id="bench_privacy_photo",
        source_id="protected_photo",
        frame_id="page_000",
        page_index=0,
        timestamp_ms=0,
        transform_id="t0",
    )
    repeat_findings = detect_repeated_visual_marks(rgb, source=source, config=visual_config)
    logo_findings = detect_logo_candidates(rgb, source=source, config=visual_config)
    assert any(f.category == MarkCategory.VIS_REPEAT for f in repeat_findings), "VIS_REPEAT missed"
    assert any(f.category == MarkCategory.VIS_LOGO for f in logo_findings), "VIS_LOGO missed"
    _, retention_clean, loss_clean = assess_content_overlap(
        rgb, [NormBBox(x1=0.01, y1=0.01, x2=0.08, y2=0.08)]
    )
    _, retention_overlap, loss_overlap = assess_content_overlap(
        rgb,
        [NormBBox(x1=0.05, y1=0.40, x2=0.25, y2=0.435)],
        max_body_overlap_ratio=0.05,
    )
    assert loss_clean is False and retention_clean >= 0.98
    assert loss_overlap is True and retention_overlap >= 0.90

    from video_scribe.schemas.document_ir import BatchRecognitionResult, PrivacyViewMetadata
    from video_scribe.stitching.pipeline import DocumentStitcher

    heading_block = DocumentBlock(
        block_type=BlockType.HEADING,
        heading_level=1,
        text="Protected Photo Benchmark",
        provenance=ProvenanceRef(
            frame_ids=["page_000"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b0"
        ),
    )
    table_block = DocumentBlock(
        block_type=BlockType.TABLE,
        table_headers=["Retention Metrics", "Value"],
        table_rows=[["metric_0", "98"]],
        provenance=ProvenanceRef(
            frame_ids=["page_000"], timestamp_start=0.0, timestamp_end=1.0, batch_id="b0"
        ),
    )
    batch = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        frame_ids=["page_000"],
        timestamp_start=0.0,
        timestamp_end=1.0,
        blocks=[heading_block, table_block],
    )
    view = PrivacyViewMetadata(
        view_kind="sanitized",
        policy_fingerprint="fp_privacy_benchmark",
        origin_kind="cloud_sanitized",
        shareable_external=True,
    )
    stitcher = DocumentStitcher(AppConfig().stitching)
    merged, _decisions = stitcher.stitch(
        [batch],
        job_id="bench_privacy_stitch",
        source_video=str(photo_dir / "watermark.jpg"),
        privacy_view=view,
        content_loss_frame_ids={"page_000"},
        frame_unreadable_regions={"page_000": (NormBBox(x1=0.1, y1=0.4, x2=0.5, y2=0.6),)},
    )
    assert any(block.redaction_uncertain for block in merged.blocks), "PR-009 flag not propagated"
    assert merged.privacy_view is not None and merged.privacy_view.unverified_block_ids

    from video_scribe.benchmark import _evaluate_benchmark
    from video_scribe.export.markdown import render_markdown
    from video_scribe.schemas.export import ExportOptions

    rendered_md, _md_warnings = render_markdown(merged, ExportOptions())
    elapsed = time.perf_counter() - started
    evaluated = _evaluate_benchmark(
        scenario_name="privacy_protected_photo",
        expected_blocks=[heading_block, table_block],
        expected_markers=["Protected Photo Benchmark", "Retention Metrics", "metric_0"],
        keyframes=result.keyframes,
        document=merged,
        markdown_text=rendered_md,
        elapsed_sec=elapsed,
    )
    passed = (
        evaluated.passed
        and len(result.keyframes) == 6
        and bool(repeat_findings)
        and bool(logo_findings)
        and retention_clean >= 0.98
        and retention_overlap >= 0.90
        and elapsed < 10.0
    )
    return evaluated.model_copy(update={"passed": passed})


def run_privacy_benchmark(name: str, scenario_dir: Path) -> BenchmarkMetrics:
    """Run one P2 privacy benchmark scenario inside ``scenario_dir``."""
    scenario_dir = Path(scenario_dir)
    scenario_dir.mkdir(parents=True, exist_ok=True)
    if name == "privacy_pii_video":
        return _run_pii_video(scenario_dir)
    if name == "privacy_protected_photo":
        return _run_protected_photo(scenario_dir)
    raise ValueError(f"Unknown privacy benchmark scenario: {name}")


__all__ = ["run_privacy_benchmark"]
