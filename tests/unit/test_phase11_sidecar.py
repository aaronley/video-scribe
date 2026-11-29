"""Offline unit and adversarial tests for Phase 11.3 OCR / layout Sidecar adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from video_scribe.config import RecognitionConfig, load_config
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.recognition.base import RecognizerBackend
from video_scribe.recognition.batcher import BatchRecognizer
from video_scribe.recognition.openai_vlm import VLMResponseError, is_local_endpoint
from video_scribe.recognition.sidecar import (
    SIDECAR_REQUEST_SCHEMA,
    SidecarRecognizer,
    check_sidecar_endpoint,
    normalize_sidecar_response,
    normalize_sidecar_root_url,
    parse_html_table_to_markdown,
)
from video_scribe.schemas.document_ir import BlockType, FigureType
from video_scribe.schemas.video import FrameTriggerKind, KeyframeRecord, MotionMode
from video_scribe.state.store import JobStore


def _make_keyframe(
    tmp_path: Path,
    name: str = "kf_00000.png",
    *,
    seq_index: int = 0,
    timestamp_sec: float = 1.0,
    size: tuple[int, int] = (320, 240),
) -> KeyframeRecord:
    path = tmp_path / name
    img = Image.new("RGB", size, color=(245, 245, 245))
    img.save(path, format="PNG")
    return KeyframeRecord(
        frame_id=Path(name).stem,
        seq_index=seq_index,
        timestamp_sec=timestamp_sec,
        trigger_kind=FrameTriggerKind.PAGE_FLIP,
        image_path=str(path),
        width=size[0],
        height=size[1],
    )


class TestConfigAndUrlNormalization:
    def test_bundled_local_sidecar_yaml_loads_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "VIDEO_SCRIBE_VLM_PROVIDER",
            "VIDEO_SCRIBE_VLM_BASE_URL",
            "VIDEO_SCRIBE_VLM_API_KEY",
            "VIDEO_SCRIBE_VLM_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)

        template = Path("config/local_sidecar.yaml")
        assert template.is_file()
        cfg = load_config(template)
        assert cfg.recognition.provider == "sidecar"
        assert cfg.recognition.base_url == "http://127.0.0.1:8100"
        assert cfg.recognition.model == "sidecar-ocr"
        assert cfg.recognition.image_detail == "omit"
        assert is_local_endpoint(cfg.recognition.base_url) is True

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("http://127.0.0.1:8100", "http://127.0.0.1:8100"),
            ("http://127.0.0.1:8100/", "http://127.0.0.1:8100"),
            ("http://127.0.0.1:8100/v1", "http://127.0.0.1:8100"),
            ("  http://127.0.0.1:8100/v1/  ", "http://127.0.0.1:8100"),
            ("http://127.0.0.1:8100/ocr/v1/", "http://127.0.0.1:8100/ocr"),
            ("http://127.0.0.1:8100/apiv1", "http://127.0.0.1:8100/apiv1"),
            ("", ""),
        ],
    )
    def test_normalize_sidecar_root_url(self, raw: str, expected: str) -> None:
        assert normalize_sidecar_root_url(raw) == expected

    def test_zero_heavy_ml_imports(self) -> None:
        import video_scribe.recognition.sidecar as sidecar_mod

        assert isinstance(sidecar_mod.SIDECAR_REQUEST_SCHEMA, str)
        for forbidden in ("torch", "paddle", "paddleocr", "mineru"):
            assert forbidden not in sys.modules or sys.modules[forbidden] is None


class TestHtmlTableParsing:
    def test_colspan_rowspan_pipe_escaping_and_whitespace(self) -> None:
        html = """
        <table>
          <thead>
            <tr>
              <th rowspan="2">Metric</th>
              <th colspan="2">Latency (ms)<br>P50 | P99</th>
            </tr>
            <tr>
              <th>CPU</th>
              <th>GPU</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td rowspan="2">OCR\n  Batch</td>
              <td>120 | fast</td>
              <td>18</td>
            </tr>
            <tr>
              <td>135</td>
              <td>21</td>
            </tr>
          </tbody>
        </table>
        """
        md = parse_html_table_to_markdown(html)
        lines = md.splitlines()
        assert lines[0] == "| Metric | Latency (ms) P50 \\| P99 | Latency (ms) P50 \\| P99 |"
        assert lines[1] == "| --- | --- | --- |"
        assert lines[2] == "| Metric | CPU | GPU |"
        assert lines[3] == "| OCR Batch | 120 \\| fast | 18 |"
        assert lines[4] == "| OCR Batch | 135 | 21 |"

    def test_headerless_table_promotes_first_row_to_headers(
        self, tmp_path: Path
    ) -> None:
        kf = _make_keyframe(tmp_path)
        payload = {
            "pages": [
                {
                    "content_list": [
                        {
                            "type": "table",
                            "table_body": (
                                "<table>"
                                "<tr><td>Alpha | 1</td><td>10</td></tr>"
                                "<tr><td>Beta</td><td>20</td></tr>"
                                "</table>"
                            ),
                        }
                    ]
                }
            ]
        }
        res = normalize_sidecar_response(payload, keyframes=[kf], batch_id="batch_0000")
        assert len(res.blocks) == 1
        tbl = res.blocks[0]
        assert tbl.block_type == BlockType.TABLE
        assert tbl.table_headers == ["Alpha | 1", "10"]
        assert tbl.table_rows == [["Beta", "20"]]
        assert "Alpha \\| 1" in tbl.text
        assert "| --- | --- |" in tbl.text


class TestSidecarNormalizationFormats:
    def test_format_a_native_ir(self, tmp_path: Path) -> None:
        kf = _make_keyframe(tmp_path, timestamp_sec=2.5)
        payload = {
            "blocks": [
                {"type": "heading", "text": "Overview", "heading_level": 1, "numbering": "1"},
                {"type": "paragraph", "text": "Body text."},
                {"type": "code", "language": "Python", "text": "```python\nprint(1)\n```"},
                {"type": "equation", "latex": "$$E = mc^2$$"},
                {
                    "type": "figure",
                    "figure_type": "architecture",
                    "description": "System diagram",
                    "bbox": [0.1, 0.2, 0.8, 0.9],
                },
            ]
        }
        res = normalize_sidecar_response(
            payload, keyframes=[kf], batch_id="batch_0000", batch_index=0, model_name="ir-1"
        )
        assert res.model_name == "ir-1"
        assert len(res.blocks) == 5
        assert res.blocks[0].block_type == BlockType.HEADING
        assert res.blocks[0].heading_level == 1
        assert res.blocks[0].heading_numbering == "1"
        assert res.blocks[2].code_language == "python"
        assert res.blocks[2].text == "print(1)"
        assert res.blocks[3].text == "E = mc^2"
        fig = res.blocks[4]
        assert fig.block_type == BlockType.FIGURE
        assert fig.figure_type == FigureType.ARCHITECTURE
        assert fig.figure_frame_id == kf.frame_id
        assert fig.figure_bbox is not None
        assert fig.figure_bbox.x1 == pytest.approx(0.1)

    def test_format_b_mineru_norm1000_clamping_degenerate_and_captions(
        self, tmp_path: Path
    ) -> None:
        kf = _make_keyframe(tmp_path, timestamp_sec=4.0)
        payload = {
            "pages": [
                {
                    "content_list": [
                        {"type": "title", "text": "Doc Title", "text_level": 9},
                        {"type": "header", "text": "Sub Section", "text_level": 0},
                        {"type": "interline_equation", "text": "$$a^2 + b^2 = c^2$$"},
                        {
                            "type": "table",
                            "table_body": (
                                "<table><thead><tr><th colspan='2'>Summary</th></tr></thead>"
                                "<tbody><tr><td>A | B</td><td>42</td></tr></tbody></table>"
                            ),
                        },
                        {
                            "type": "image",
                            "bbox": [-50, 200, 1100, 800],
                            "img_caption": ["Fig 1: Pipeline", "Stage view"],
                            "image_footnote": "Source: bench",
                        },
                        {
                            "type": "figure",
                            "bbox": [1100, 100, 1200, 200],
                            "img_caption": "Degenerate out-of-range box",
                        },
                    ]
                }
            ]
        }
        res = normalize_sidecar_response(payload, keyframes=[kf], batch_id="batch_0001")
        assert len(res.blocks) == 6
        assert res.blocks[0].heading_level == 6
        assert res.blocks[1].heading_level == 1
        assert res.blocks[2].text == "a^2 + b^2 = c^2"
        assert res.blocks[3].table_headers == ["Summary", "Summary"]
        assert res.blocks[3].table_rows == [["A | B", "42"]]
        assert "A \\| B" in res.blocks[3].text

        fig_ok = res.blocks[4]
        assert fig_ok.text == "Fig 1: Pipeline\nStage view\nSource: bench"
        assert fig_ok.figure_bbox is not None
        assert fig_ok.figure_bbox.x1 == pytest.approx(0.0)
        assert fig_ok.figure_bbox.y1 == pytest.approx(0.2)
        assert fig_ok.figure_bbox.x2 == pytest.approx(1.0)
        assert fig_ok.figure_bbox.y2 == pytest.approx(0.8)
        assert fig_ok.figure_frame_id == kf.frame_id

        fig_bad = res.blocks[5]
        assert fig_bad.figure_bbox is None
        assert fig_bad.figure_frame_id is None
        assert any("degenerate bbox" in w for w in res.warnings)

    def test_format_c_paddleocr_vl_pixel_4k_downscaled_and_explicit_overrides(
        self, tmp_path: Path
    ) -> None:
        kf = _make_keyframe(tmp_path, size=(3840, 2160), timestamp_sec=10.0)
        encoded_sizes = {kf.frame_id: (2048, 1152)}
        payload = {
            "pages": [
                {
                    "elements": [
                        {"label": "doc_title", "content": "Main Report"},
                        {"label": "paragraph_title", "markdown": "Details"},
                        {"label": "list", "text": "- first item"},
                        {"label": "display_formula", "content": "\\int_0^1 x dx"},
                        {"label": "figure_title", "content": "Figure 2: Throughput"},
                        {
                            "label": "chart",
                            "content": "Latency chart",
                            "bbox": [512, 288, 1536, 864],
                        },
                        {
                            "label": "figure",
                            "text": "Explicit norm1000 override",
                            "bbox_unit": "norm1000",
                            "bbox": [250, 250, 750, 750],
                        },
                        {
                            "label": "diagram",
                            "text": "Explicit pixel with page_size override",
                            "bbox_unit": "pixel",
                            "page_size": [1000, 500],
                            "bbox": [200, 100, 800, 400],
                        },
                    ]
                }
            ]
        }
        res = normalize_sidecar_response(
            payload,
            keyframes=[kf],
            batch_id="batch_0002",
            encoded_frame_sizes=encoded_sizes,
        )
        assert len(res.blocks) == 8
        assert res.blocks[0].block_type == BlockType.HEADING and res.blocks[0].heading_level == 1
        assert res.blocks[1].block_type == BlockType.HEADING and res.blocks[1].heading_level == 2
        assert res.blocks[2].block_type == BlockType.PARAGRAPH
        assert res.blocks[3].block_type == BlockType.EQUATION
        assert res.blocks[4].block_type == BlockType.PARAGRAPH

        chart = res.blocks[5]
        assert chart.block_type == BlockType.FIGURE
        assert chart.figure_type == FigureType.CHART
        assert chart.figure_bbox is not None
        assert chart.figure_bbox.x1 == pytest.approx(512 / 2048)
        assert chart.figure_bbox.y1 == pytest.approx(288 / 1152)
        assert chart.figure_bbox.x2 == pytest.approx(1536 / 2048)
        assert chart.figure_bbox.y2 == pytest.approx(864 / 1152)

        fig_override = res.blocks[6]
        assert fig_override.figure_bbox is not None
        assert fig_override.figure_bbox.x1 == pytest.approx(0.25)
        assert fig_override.figure_bbox.y2 == pytest.approx(0.75)

        diag_override = res.blocks[7]
        assert diag_override.figure_type == FigureType.DIAGRAM
        assert diag_override.figure_bbox is not None
        assert diag_override.figure_bbox.x1 == pytest.approx(0.2)
        assert diag_override.figure_bbox.y1 == pytest.approx(0.2)
        assert diag_override.figure_bbox.x2 == pytest.approx(0.8)
        assert diag_override.figure_bbox.y2 == pytest.approx(0.8)

    def test_explicit_norm_and_nonfinite_bbox_rejection(self, tmp_path: Path) -> None:
        kf = _make_keyframe(tmp_path)
        payload = {
            "bbox_unit": "norm",
            "pages": [
                {
                    "elements": [
                        {
                            "label": "figure",
                            "text": "Nan box",
                            "bbox": [0.1, float("nan"), 0.5, 0.6],
                        },
                        {"label": "figure", "text": "Valid norm", "bbox": [0.1, 0.2, 0.3, 0.4]},
                    ]
                }
            ],
        }
        res = normalize_sidecar_response(payload, keyframes=[kf], batch_id="batch_nan")
        assert len(res.blocks) == 2
        assert res.blocks[0].figure_bbox is None
        assert any("non-finite" in w for w in res.warnings)
        assert res.blocks[1].figure_bbox is not None
        assert res.blocks[1].figure_bbox.x2 == pytest.approx(0.3)

    def test_multiframe_pages_provenance_binding_and_unknown_frame_id(
        self, tmp_path: Path
    ) -> None:
        kf0 = _make_keyframe(tmp_path, "kf_00000.png", seq_index=0, timestamp_sec=1.5)
        kf1 = _make_keyframe(tmp_path, "kf_00001.png", seq_index=1, timestamp_sec=6.25)

        payload = {
            "pages": [
                {
                    "frame_id": "kf_00001",
                    "elements": [
                        {
                            "label": "figure",
                            "text": "Second frame fig",
                            "bbox": [0.1, 0.1, 0.5, 0.5],
                        }
                    ],
                },
                {
                    "elements": [
                        {"label": "paragraph", "text": "Positional frame 1"}
                    ]
                },
                {
                    "elements": [
                        {"label": "paragraph", "text": "Extra page fallback"}
                    ]
                },
            ]
        }
        res = normalize_sidecar_response(
            payload, keyframes=[kf0, kf1], batch_id="batch_multi"
        )
        assert len(res.blocks) == 3
        assert res.blocks[0].provenance is not None
        assert res.blocks[0].provenance.frame_ids == ["kf_00001"]
        assert res.blocks[0].provenance.timestamp_start == pytest.approx(6.25)
        assert res.blocks[0].figure_frame_id == "kf_00001"
        assert res.blocks[1].provenance is not None
        assert res.blocks[1].provenance.frame_ids == ["kf_00001"]
        assert res.blocks[2].provenance is not None
        assert res.blocks[2].provenance.frame_ids == ["kf_00001"]
        assert any("exceeded keyframe count" in w for w in res.warnings)

        bad_payload = {
            "pages": [
                {
                    "frame_id": "kf_nonexistent",
                    "elements": [{"label": "text", "content": "Oops"}],
                }
            ]
        }
        with pytest.raises(ValueError, match="unknown frame_id"):
            normalize_sidecar_response(
                bad_payload, keyframes=[kf0, kf1], batch_id="batch_bad"
            )


class TestSidecarRecognizerClient:
    def test_recognizer_protocol_4k_resize_url_normalization_and_batcher(
        self, tmp_path: Path
    ) -> None:
        kf = _make_keyframe(
            tmp_path, "kf_4k.png", seq_index=0, timestamp_sec=3.0, size=(3840, 2160)
        )
        original_bytes = Path(kf.image_path).read_bytes()
        seen_urls: list[str] = []
        seen_headers: dict[str, str] = {}
        seen_payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            seen_headers.update(dict(request.headers))
            req_json = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(req_json)
            return httpx.Response(
                200,
                json={
                    "pages": [
                        {
                            "elements": [
                                {"label": "doc_title", "content": "4K OCR Title"},
                                {
                                    "label": "figure",
                                    "content": "Scaled figure",
                                    "bbox": [512, 288, 1024, 576],
                                },
                            ]
                        }
                    ]
                },
            )

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="http://127.0.0.1:8100/v1/",
            max_image_long_edge=2048,
            photo_enhance="on",
        )
        recognizer = SidecarRecognizer(cfg, transport=httpx.MockTransport(handler))
        assert isinstance(recognizer, RecognizerBackend)

        store = JobStore(tmp_path / "work_job")
        batcher = BatchRecognizer(
            recognizer,
            store,
            cfg,
            detected_mode=MotionMode.PAGE_FLIP,
        )
        results = batcher.run([kf])

        assert seen_urls == ["http://127.0.0.1:8100/v1/recognize-batch"]
        assert "authorization" not in {k.lower() for k in seen_headers}
        assert len(seen_payloads) == 1
        req = seen_payloads[0]
        assert req["schema"] == SIDECAR_REQUEST_SCHEMA
        frame_req = req["frames"][0]
        assert frame_req["width"] == 2048
        assert frame_req["height"] == 1152
        assert frame_req["source_width"] == 3840
        assert frame_req["source_height"] == 2160

        decoded = Image.open(BytesIO(base64.b64decode(frame_req["image_base64"])))
        assert decoded.size == (2048, 1152)
        assert Path(kf.image_path).read_bytes() == original_bytes

        assert len(results) == 1
        assert results[0].cost_usd == 0.0
        fig = results[0].blocks[1]
        assert fig.figure_bbox is not None
        assert fig.figure_bbox.x1 == pytest.approx(512 / 2048)
        assert fig.figure_bbox.y1 == pytest.approx(288 / 1152)
        assert fig.figure_bbox.x2 == pytest.approx(1024 / 2048)
        assert fig.figure_bbox.y2 == pytest.approx(576 / 1152)

    def test_retries_transient_503_and_redacts_secret_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _no_sleep(_delay: float) -> None:
            return None

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        kf = _make_keyframe(tmp_path)
        attempts = 0

        def retry_then_ok(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                return httpx.Response(503, text="busy")
            return httpx.Response(
                200, json={"blocks": [{"type": "paragraph", "text": "Recovered"}]}
            )

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="https://sidecar.example.com/v1",
            api_key="sk-sidecar-secret-999",
            max_retries=2,
        )
        recognizer = SidecarRecognizer(cfg, transport=httpx.MockTransport(retry_then_ok))
        res = asyncio.run(recognizer.recognize_batch("batch_0000", 0, [kf]))
        asyncio.run(recognizer.aclose())
        assert attempts == 2
        assert res.blocks[0].text == "Recovered"

        def fail_400(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                text="Invalid request with Bearer sk-sidecar-secret-999 token",
            )

        recognizer_err = SidecarRecognizer(
            cfg, transport=httpx.MockTransport(fail_400)
        )
        with pytest.raises(VLMResponseError) as exc_info:
            asyncio.run(recognizer_err.recognize_batch("batch_0000", 0, [kf]))
        asyncio.run(recognizer_err.aclose())
        assert "sk-sidecar-secret-999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
        assert "sk-sidecar-secret-999" not in redact_secrets(
            str(exc_info.value), ["sk-sidecar-secret-999"]
        )


class TestCheckSidecarEndpoint:
    def test_health_ok_and_v1_root_normalization(self) -> None:
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            return httpx.Response(200, json={"status": "ready", "models": ["paddleocr-vl"]})

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="http://127.0.0.1:8100/v1/",
            model="paddleocr-vl",
        )
        res = check_sidecar_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert seen_paths == ["/health"]
        assert res.configured is True
        assert res.reachable is True
        assert res.model_found is True
        assert res.available_models == ["paddleocr-vl"]
        assert res.error is None

    @pytest.mark.parametrize("status_str", ["degraded", "error", "starting", ""])
    def test_health_non_ok_status_marked_unreachable(self, status_str: str) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"status": status_str, "detail": "key sk-secret-abc failed"},
            )

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="http://127.0.0.1:8100",
            api_key="sk-secret-abc",
        )
        res = check_sidecar_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert res.configured is True
        assert res.reachable is False
        assert res.error is not None
        assert "sk-secret-abc" not in res.error

    def test_health_404_falls_back_to_v1_models(self) -> None:
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            if request.url.path == "/health":
                return httpx.Response(404, text="not found")
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "mineru-v2"}]})
            return httpx.Response(500)

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="http://127.0.0.1:8100/v1",
            model="mineru-v2",
        )
        res = check_sidecar_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert seen_paths == ["/health", "/v1/models"]
        assert res.reachable is True
        assert res.model_found is True
        assert res.available_models == ["mineru-v2"]

    def test_health_500_does_not_fallback_to_models(self) -> None:
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            return httpx.Response(503, text="overloaded")

        cfg = RecognitionConfig(provider="sidecar", base_url="http://127.0.0.1:8100")
        res = check_sidecar_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert seen_paths == ["/health"]
        assert res.reachable is False

    def test_unconfigured_remote_sidecar_performs_zero_network_io(self) -> None:
        called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={"status": "ok"})

        cfg = RecognitionConfig(
            provider="sidecar",
            base_url="https://remote-sidecar.example.com/v1",
            api_key="",
        )
        res = check_sidecar_endpoint(cfg, transport=httpx.MockTransport(handler))
        assert called is False
        assert res.configured is False
        assert res.reachable is False
        assert res.error == "Endpoint is not configured"
