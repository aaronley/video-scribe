"""Deterministic unit tests for the optional ``rapidocr-onnxruntime`` adapter."""

from __future__ import annotations

import math
import sys
import time
import types
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from video_scribe.config import PrivacyConfig
from video_scribe.privacy.engine import PrivacyEngine
from video_scribe.privacy.models import PrivacyValidationError
from video_scribe.privacy.ocr_adapter import (
    RapidOcrLocalProvider,
    create_local_ocr_provider,
    is_rapidocr_available,
    resolve_local_ocr_provider,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.schemas.privacy import MarkCategory, ReasonCode, SourceRef

_POLY = [(10, 10), (110, 10), (110, 40), (10, 40)]


def _ocr_item(
    points: list[tuple[float, float]] | list[list[float]],
    text: str = "text",
    score: float = 0.9,
) -> list[object]:
    return [points, text, score]


def _result_engine(*items: object) -> object:
    def call(_image: np.ndarray) -> object:
        return (list(items), [0.01])

    return call


def _rgb_image(width: int = 200, height: int = 100) -> Image.Image:
    return Image.new("RGB", (width, height), (255, 255, 255))


def test_polygon_normalization_and_clamping() -> None:
    engine = _result_engine(
        _ocr_item(_POLY, "hello", 0.9),
        _ocr_item([(-20, -10), (300, 10), (250, 150), (-5, 120)], "edge", 0.8),
        _ocr_item([(150, 10), (190, 40), (20, 90), (0, 60)], "斜向水印", 0.7),
    )
    boxes = RapidOcrLocalProvider(engine=engine)(_rgb_image())

    assert [box.text for box in boxes] == ["hello", "edge", "斜向水印"]

    hello = boxes[0].bbox_norm
    assert (hello.x1, hello.y1, hello.x2, hello.y2) == (
        pytest.approx(0.05),
        pytest.approx(0.1),
        pytest.approx(0.55),
        pytest.approx(0.4),
    )

    edge = boxes[1].bbox_norm
    assert (edge.x1, edge.y1, edge.x2, edge.y2) == (0.0, 0.0, 1.0, 1.0)

    diagonal = boxes[2].bbox_norm
    assert diagonal.x1 == pytest.approx(0.0)
    assert diagonal.y1 == pytest.approx(0.1)
    assert diagonal.x2 == pytest.approx(0.95)
    assert diagonal.y2 == pytest.approx(0.9)
    for box in boxes:
        assert 0.0 <= box.bbox_norm.x1 < box.bbox_norm.x2 <= 1.0
        assert 0.0 <= box.bbox_norm.y1 < box.bbox_norm.y2 <= 1.0


def test_confidence_filtering_and_clamping() -> None:
    engine = _result_engine(
        _ocr_item(_POLY, "below", 0.59),
        _ocr_item(_POLY, "boundary", 0.6),
        _ocr_item(_POLY, "high", 1.5),
        _ocr_item(_POLY, "negative", -0.2),
    )
    boxes = RapidOcrLocalProvider(engine=engine, min_confidence=0.6)(_rgb_image())

    assert [box.text for box in boxes] == ["boundary", "high"]
    assert boxes[0].confidence == pytest.approx(0.6)
    assert boxes[1].confidence == pytest.approx(1.0)


def test_malformed_items_are_skipped_safely() -> None:
    engine = _result_engine(
        None,
        "not-an-item",
        [[(0, 0), (10, 0), (10, 10)]],
        [_POLY, 42, 0.9],
        [_POLY, "   ", 0.9],
        [[(0, 0), "x"], "bad polygon", 0.9],
        [[(0, 0), (math.nan, 0), (10, 10), (0, 10)], "nan", 0.9],
        [[(0, 0), (10, 0), (10, 10), (0, 10)], "nan-score", math.nan],
        [[(5, 5), (5, 5), (5, 5), (5, 5)], "degenerate", 0.9],
        [_POLY, "ok", 0.9],
    )
    boxes = RapidOcrLocalProvider(engine=engine)(_rgb_image())

    assert [box.text for box in boxes] == ["ok"]


def test_tiny_and_empty_images_return_empty_without_calling_engine() -> None:
    calls: list[np.ndarray] = []

    def engine(image: np.ndarray) -> object:
        calls.append(image)
        return ([], [0.01])

    provider = RapidOcrLocalProvider(engine=engine)
    assert provider(Image.new("RGB", (1, 1))) == ()
    assert provider(Image.new("RGB", (1, 50))) == ()
    assert provider(Image.new("RGB", (50, 1))) == ()
    assert calls == []


def test_rgba_composited_on_white_without_mutating_input() -> None:
    image = Image.new("RGBA", (40, 20), (10, 20, 30, 128))
    image.putpixel((0, 0), (255, 0, 0, 0))
    before = image.tobytes()
    seen: dict[str, np.ndarray] = {}

    def engine(array: np.ndarray) -> object:
        seen["array"] = array.copy()
        return ([_ocr_item([(0, 0), (40, 0), (40, 20), (0, 20)], "rgba", 0.9)], [0.01])

    boxes = RapidOcrLocalProvider(engine=engine)(image)

    assert [box.text for box in boxes] == ["rgba"]
    assert image.mode == "RGBA"
    assert image.tobytes() == before
    array = seen["array"]
    assert array.shape == (20, 40, 3)
    assert array.dtype == np.uint8
    assert tuple(int(channel) for channel in array[0, 0]) == (255, 255, 255)


def test_grayscale_mode_converted_without_mutating_input() -> None:
    image = Image.new("L", (32, 16), 128)
    before = image.tobytes()
    seen: dict[str, np.ndarray] = {}

    def engine(array: np.ndarray) -> object:
        seen["array"] = array.copy()
        return ([_ocr_item([(0, 0), (32, 0), (32, 16), (0, 16)], "gray", 0.9)], [0.01])

    boxes = RapidOcrLocalProvider(engine=engine)(image)

    assert [box.text for box in boxes] == ["gray"]
    assert image.mode == "L"
    assert image.tobytes() == before
    assert seen["array"].shape == (16, 32, 3)
    assert bool(np.all(seen["array"] == 128))


def test_palette_transparency_composited_on_white() -> None:
    image = Image.new("P", (16, 8), 0)
    image.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    image.info["transparency"] = 0
    before = image.tobytes()
    seen: dict[str, np.ndarray] = {}

    def engine(array: np.ndarray) -> object:
        seen["array"] = array.copy()
        return ([_ocr_item([(0, 0), (16, 0), (16, 8), (0, 8)], "palette", 0.9)], [0.01])

    boxes = RapidOcrLocalProvider(engine=engine)(image)

    assert [box.text for box in boxes] == ["palette"]
    assert image.tobytes() == before
    assert seen["array"].shape == (8, 16, 3)
    assert bool(np.all(seen["array"] == 255))


def test_engine_result_shapes_are_normalized() -> None:
    image = _rgb_image()

    direct = RapidOcrLocalProvider(engine=lambda _im: [_ocr_item(_POLY, "direct", 0.9)])(
        image
    )
    assert [box.text for box in direct] == ["direct"]

    canonical = RapidOcrLocalProvider(
        engine=lambda _im: ([_ocr_item(_POLY, "tuple", 0.9)], [0.01])
    )(image)
    assert [box.text for box in canonical] == ["tuple"]

    nothing = RapidOcrLocalProvider(engine=lambda _im: None)(image)
    assert nothing == ()

    two_items = RapidOcrLocalProvider(
        engine=lambda _im: (
            _ocr_item(_POLY, "first", 0.9),
            _ocr_item(_POLY, "second", 0.8),
        )
    )(image)
    assert [box.text for box in two_items] == ["first", "second"]


@pytest.mark.parametrize("bad", [-0.01, 1.01, math.nan, math.inf])
def test_min_confidence_validation(bad: float) -> None:
    with pytest.raises(ValueError):
        RapidOcrLocalProvider(min_confidence=bad)


def test_configurable_engine_is_used_directly() -> None:
    provider = RapidOcrLocalProvider(engine=_result_engine(_ocr_item(_POLY, "injected")))
    boxes = provider(_rgb_image())
    assert [box.text for box in boxes] == ["injected"]


def test_is_rapidocr_available_true_when_importable(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("rapidocr_onnxruntime")
    module.RapidOCR = object()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", module)
    assert is_rapidocr_available() is True


def test_is_rapidocr_available_false_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    assert is_rapidocr_available() is False


def test_is_rapidocr_available_false_when_symbol_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules,
        "rapidocr_onnxruntime",
        types.ModuleType("rapidocr_onnxruntime"),
    )
    assert is_rapidocr_available() is False


def test_missing_dependency_raises_detector_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    provider = RapidOcrLocalProvider()

    with pytest.raises(PrivacyValidationError) as excinfo:
        provider(_rgb_image())

    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes


def test_create_local_ocr_provider_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: True
    )
    provider = create_local_ocr_provider("auto", min_confidence=0.4)

    assert isinstance(provider, RapidOcrLocalProvider)
    assert provider.min_confidence == pytest.approx(0.4)


def test_create_local_ocr_provider_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    assert create_local_ocr_provider() is None

    with pytest.raises(PrivacyValidationError) as excinfo:
        create_local_ocr_provider("rapidocr", require_available=True)

    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes


def test_create_local_ocr_provider_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError):
        create_local_ocr_provider("tesseract")  # type: ignore[arg-type]


def test_lazy_initialization_is_thread_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    counter = {"instances": 0}

    class FakeRapidOcr:
        def __init__(self) -> None:
            counter["instances"] += 1
            time.sleep(0.02)

        def __call__(self, _array: np.ndarray) -> object:
            return ([_ocr_item(_POLY, "threaded", 0.9)], [0.01])

    module = types.ModuleType("rapidocr_onnxruntime")
    module.RapidOCR = FakeRapidOcr
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", module)

    provider = RapidOcrLocalProvider()
    image = _rgb_image()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: provider(image), range(16)))

    assert counter["instances"] == 1
    assert all([box.text for box in boxes] == ["threaded"] for boxes in results)


def test_provider_feeds_protected_watermark_into_privacy_findings(tmp_path: Path) -> None:
    image_path = tmp_path / "watermarked.png"
    Image.new("RGB", (200, 100), (250, 250, 250)).save(image_path, format="PNG")

    def fake_engine(_array: np.ndarray) -> object:
        return (
            [[[(20, 10), (180, 10), (180, 40), (20, 40)], "机密文件 严禁外传", 0.95]],
            [0.01],
        )

    engine = PrivacyEngine(
        policy_engine=PrivacyPolicyEngine(PrivacyConfig.strict_default()),
        ocr_provider=RapidOcrLocalProvider(engine=fake_engine),
    )
    source = SourceRef(job_id="job_ocr", source_id="src_ocr", frame_id="f_0001")
    findings = engine.inspect_frame(image_path, source=source)

    protected = [
        finding
        for finding in findings
        if finding.category == MarkCategory.PROTECTED
        and finding.detector_id.startswith("privacy.visual.ocr")
    ]
    assert protected, [finding.detector_id for finding in findings]

    finding = protected[0]
    assert finding.bbox_norm is not None
    assert finding.bbox_norm.x1 == pytest.approx(0.1)
    assert finding.bbox_norm.y1 == pytest.approx(0.1)
    assert finding.bbox_norm.x2 == pytest.approx(0.9)
    assert finding.bbox_norm.y2 == pytest.approx(0.4)
    assert finding.policy_reason == ReasonCode.PROTECTED_MARK
    assert finding.confidence is not None and finding.confidence <= 0.95

def test_resolve_local_ocr_provider_mode_off_returns_none() -> None:
    assert resolve_local_ocr_provider("off") is None


def test_resolve_local_ocr_provider_explicit_provider_always_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    explicit = RapidOcrLocalProvider(engine=lambda _im: None)
    assert resolve_local_ocr_provider("off", explicit_provider=explicit) is explicit
    assert resolve_local_ocr_provider("on", explicit_provider=explicit) is explicit


def test_resolve_local_ocr_provider_invalid_mode_raises() -> None:
    with pytest.raises(ValueError):
        resolve_local_ocr_provider("sometimes")
    with pytest.raises(ValueError):
        resolve_local_ocr_provider("")


def test_resolve_local_ocr_provider_auto_respects_deep_scan_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: True
    )
    assert resolve_local_ocr_provider("auto", ocr_deep_scan=False) is None


def test_resolve_local_ocr_provider_on_missing_dependency_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: False
    )
    with pytest.raises(PrivacyValidationError) as excinfo:
        resolve_local_ocr_provider("on")
    assert ReasonCode.DETECTOR_UNAVAILABLE in excinfo.value.reason_codes
    assert resolve_local_ocr_provider("auto") is None


def test_resolve_local_ocr_provider_auto_returns_cached_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRapidOcr:
        def __init__(self) -> None:
            pass

        def __call__(self, _array: np.ndarray) -> object:
            return ([], [0.01])

    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter.is_rapidocr_available", lambda: True
    )
    monkeypatch.setattr(
        "video_scribe.privacy.ocr_adapter._load_rapidocr_class", lambda: FakeRapidOcr
    )

    first = resolve_local_ocr_provider("auto", min_confidence=0.3)
    second = resolve_local_ocr_provider("auto", min_confidence=0.3)
    other = resolve_local_ocr_provider("on", min_confidence=0.5)

    assert isinstance(first, RapidOcrLocalProvider)
    assert first is second
    assert other is not first
    assert first.min_confidence == pytest.approx(0.3)
    assert other is not None and other.min_confidence == pytest.approx(0.5)


@pytest.mark.parametrize(
    "bad_confidence",
    [1.5, -0.1, math.nan, math.inf, -math.inf, "high", None],
)
def test_resolve_local_ocr_provider_validates_min_confidence_before_any_exit(
    bad_confidence: object,
) -> None:
    """P2-1: invalid confidence fails before off/explicit short-circuits."""
    with pytest.raises(ValueError):
        resolve_local_ocr_provider("off", min_confidence=bad_confidence)  # type: ignore[arg-type]

    explicit = RapidOcrLocalProvider(engine=lambda _im: None)
    with pytest.raises(ValueError):
        resolve_local_ocr_provider(
            "off",
            explicit_provider=explicit,
            min_confidence=bad_confidence,  # type: ignore[arg-type]
        )


def test_resolve_local_ocr_provider_cache_isolates_classes_without_id_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1: weak, class-keyed cache never aliases distinct engine classes."""
    from video_scribe.privacy import ocr_adapter

    class FirstBackend:
        def __init__(self) -> None:
            pass

        def __call__(self, _array: np.ndarray) -> object:
            return ([], [0.01])

    class SecondBackend(FirstBackend):
        pass

    monkeypatch.setattr(ocr_adapter, "is_rapidocr_available", lambda: True)
    monkeypatch.setattr(ocr_adapter, "_load_rapidocr_class", lambda: FirstBackend)
    first = resolve_local_ocr_provider("on", min_confidence=0.2)
    again = resolve_local_ocr_provider("on", min_confidence=0.2)
    monkeypatch.setattr(ocr_adapter, "_load_rapidocr_class", lambda: SecondBackend)
    second = resolve_local_ocr_provider("on", min_confidence=0.2)

    assert first is again
    assert isinstance(first, RapidOcrLocalProvider)
    assert second is not first
    assert isinstance(ocr_adapter._SHARED_PROVIDERS, weakref.WeakKeyDictionary)
    assert FirstBackend in ocr_adapter._SHARED_PROVIDERS
    assert SecondBackend in ocr_adapter._SHARED_PROVIDERS


def test_resolve_local_ocr_provider_degrades_for_non_weakrefable_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1: non-weakrefable test doubles are never cached and never raise."""
    from video_scribe.privacy import ocr_adapter

    dummy = object()  # object instances do not support weak references.
    monkeypatch.setattr(ocr_adapter, "is_rapidocr_available", lambda: True)
    monkeypatch.setattr(ocr_adapter, "_load_rapidocr_class", lambda: dummy)

    first = resolve_local_ocr_provider("on", min_confidence=0.2)
    second = resolve_local_ocr_provider("on", min_confidence=0.2)

    assert isinstance(first, RapidOcrLocalProvider)
    assert isinstance(second, RapidOcrLocalProvider)
    assert first is not second


def test_rapidocr_provider_forwards_thread_pinning_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from video_scribe.privacy import ocr_adapter

    captured: dict[str, object] = {}

    class ThreadAwareFakeEngine:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def __call__(self, _array: np.ndarray) -> object:
            return ([], [0.01])

    monkeypatch.setattr(ocr_adapter, "is_rapidocr_available", lambda: True)
    monkeypatch.setattr(ocr_adapter, "_load_rapidocr_class", lambda: ThreadAwareFakeEngine)

    provider = create_local_ocr_provider(
        intra_op_num_threads=2,
        inter_op_num_threads=1,
    )
    assert isinstance(provider, RapidOcrLocalProvider)
    assert provider(_rgb_image()) == ()
    assert captured == {"intra_op_num_threads": 2, "inter_op_num_threads": 1}

    with pytest.raises(ValueError, match="intra_op_num_threads"):
        RapidOcrLocalProvider(intra_op_num_threads=0)
    with pytest.raises(ValueError, match="inter_op_num_threads"):
        RapidOcrLocalProvider(inter_op_num_threads=0)
