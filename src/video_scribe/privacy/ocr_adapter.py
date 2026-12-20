"""Optional pure-local OCR adapter backed by ``rapidocr-onnxruntime``.

The adapter is fully offline: it performs no network access, no dynamic module
loading, and no remote calls of any kind. ``rapidocr-onnxruntime`` is an
optional extra (``video-scribe[ocr]``) and is imported lazily only when an
engine is actually needed.
"""

from __future__ import annotations

import math
import threading
import weakref
from typing import Any, Literal

import numpy as np
from PIL import Image

from video_scribe.privacy.models import PrivacyValidationError
from video_scribe.privacy.sanitizer import LocalOcrProvider, OcrTextBox
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import ReasonCode

__all__ = [
    "RapidOcrLocalProvider",
    "create_local_ocr_provider",
    "is_rapidocr_available",
    "resolve_local_ocr_provider",
]

_SHARED_PROVIDERS_LOCK = threading.Lock()
# Keyed by the RapidOCR class object (not ``id()``) so garbage-collected or
# monkeypatched classes cannot collide with a reused numeric id. Classes that
# do not support weak references simply bypass the cache.
_SHARED_PROVIDERS: weakref.WeakKeyDictionary[
    Any, dict[float, RapidOcrLocalProvider]
] = weakref.WeakKeyDictionary()

_MISSING_DEPENDENCY_MESSAGE = (
    "rapidocr-onnxruntime is not installed; install optional extra 'video-scribe[ocr]'"
)


def is_rapidocr_available() -> bool:
    """Return ``True`` when ``rapidocr_onnxruntime`` can be imported cleanly."""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception:
        return False
    return RapidOCR is not None


def _load_rapidocr_class() -> Any:
    """Lazily import the RapidOCR engine class or fail closed."""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:
        raise PrivacyValidationError(
            _MISSING_DEPENDENCY_MESSAGE,
            reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
        ) from exc
    return RapidOCR


def _to_rgb_array(image: Image.Image) -> np.ndarray:
    """Convert a PIL image to a fresh contiguous RGB ``uint8`` array.

    Transparent modes are composited onto an opaque white background so alpha
    pixels never leak into OCR input. The caller's image is never mutated.
    """
    has_alpha = image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    )
    if has_alpha:
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        rgb_image = canvas
    elif image.mode == "RGB":
        rgb_image = image
    else:
        rgb_image = image.convert("RGB")
    return np.array(rgb_image, dtype=np.uint8, copy=True)


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_number_sequence(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) > 0
        and all(_is_number(item) for item in value)
    )


def _looks_like_ocr_item(value: Any) -> bool:
    """Return ``True`` for a ``(polygon, text, score)`` shaped item."""
    if not isinstance(value, (list, tuple, np.ndarray)) or len(value) < 3:
        return False
    if not isinstance(value[1], str):
        return False
    try:
        return math.isfinite(float(value[2]))
    except (TypeError, ValueError):
        return False


def _as_item_tuple(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return ()


def _iter_ocr_items(raw: Any) -> tuple[Any, ...]:
    """Normalize canonical ``(result, elapse)`` and bare-list engine returns."""
    if raw is None:
        return ()
    if isinstance(raw, tuple) and len(raw) == 2:
        first, second = raw
        # RapidOCR returns ``(result, elapse)`` while test doubles may return a
        # bare result container. A two-item result tuple stays a result because
        # its first element is itself a ``(polygon, text, score)`` item.
        empty_sequence = isinstance(second, (list, tuple)) and len(second) == 0
        if not _looks_like_ocr_item(first) and (
            _is_number(second)
            or _is_number_sequence(second)
            or empty_sequence
            or second is None
        ):
            return _as_item_tuple(first)
    if isinstance(raw, (list, tuple)):
        return tuple(raw)
    return ()


def _polygon_bounds(polygon: Any) -> tuple[float, float, float, float] | None:
    """Return the axis-aligned pixel bounds of an OCR polygon, or ``None``."""
    if polygon is None:
        return None
    try:
        points = np.asarray(polygon, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if points.ndim != 2 or points.shape[0] < 2 or points.shape[1] < 2:
        return None
    if not bool(np.all(np.isfinite(points[:, :2]))):
        return None
    xs = points[:, 0]
    ys = points[:, 1]
    return float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())


def _parse_item(
    item: Any,
    *,
    width: int,
    height: int,
    min_confidence: float,
) -> OcrTextBox | None:
    if not isinstance(item, (list, tuple, np.ndarray)) or len(item) < 3:
        return None
    polygon, text, raw_score = item[0], item[1], item[2]
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(score) or score < min_confidence:
        return None
    bounds = _polygon_bounds(polygon)
    if bounds is None:
        return None
    min_x, min_y, max_x, max_y = bounds
    bbox = NormBBox.from_raw(
        min_x / width,
        min_y / height,
        max_x / width,
        max_y / height,
        min_span=1e-4,
    )
    if bbox is None:
        return None
    confidence = max(0.0, min(1.0, score))
    return OcrTextBox(text=cleaned, bbox_norm=bbox, confidence=confidence)


class RapidOcrLocalProvider:
    """Thread-safe, lazily initialized local OCR provider using RapidOCR."""

    def __init__(
        self,
        engine: Any | None = None,
        min_confidence: float = 0.0,
        *,
        intra_op_num_threads: int | None = None,
        inter_op_num_threads: int | None = None,
    ) -> None:
        min_confidence_value = float(min_confidence)
        if not math.isfinite(min_confidence_value) or not (
            0.0 <= min_confidence_value <= 1.0
        ):
            raise ValueError("min_confidence must be within [0.0, 1.0]")
        if intra_op_num_threads is not None and int(intra_op_num_threads) < 1:
            raise ValueError("intra_op_num_threads must be >= 1")
        if inter_op_num_threads is not None and int(inter_op_num_threads) < 1:
            raise ValueError("inter_op_num_threads must be >= 1")
        self.min_confidence = min_confidence_value
        self.intra_op_num_threads = (
            int(intra_op_num_threads) if intra_op_num_threads is not None else None
        )
        self.inter_op_num_threads = (
            int(inter_op_num_threads) if inter_op_num_threads is not None else None
        )
        self._engine: Any | None = engine
        self._lock = threading.Lock()

    def _resolve_engine(self) -> Any:
        engine = self._engine
        if engine is not None:
            return engine
        with self._lock:
            engine = self._engine
            if engine is None:
                rapidocr_class = _load_rapidocr_class()
                kwargs: dict[str, int] = {}
                if self.intra_op_num_threads is not None:
                    kwargs["intra_op_num_threads"] = self.intra_op_num_threads
                if self.inter_op_num_threads is not None:
                    kwargs["inter_op_num_threads"] = self.inter_op_num_threads
                engine = rapidocr_class(**kwargs) if kwargs else rapidocr_class()
                self._engine = engine
            return engine

    def __call__(self, image: Image.Image) -> tuple[OcrTextBox, ...]:
        if not isinstance(image, Image.Image):
            raise TypeError("RapidOcrLocalProvider expects a PIL.Image.Image input")
        width, height = image.size
        if width < 2 or height < 2:
            return ()

        rgb_array = _to_rgb_array(image)
        raw = self._resolve_engine()(rgb_array)

        boxes: list[OcrTextBox] = []
        for item in _iter_ocr_items(raw):
            parsed = _parse_item(
                item,
                width=width,
                height=height,
                min_confidence=self.min_confidence,
            )
            if parsed is not None:
                boxes.append(parsed)
        return tuple(boxes)


def create_local_ocr_provider(
    backend: Literal["auto", "rapidocr"] = "auto",
    *,
    require_available: bool = False,
    min_confidence: float = 0.0,
    intra_op_num_threads: int | None = None,
    inter_op_num_threads: int | None = None,
) -> LocalOcrProvider | None:
    """Create the optional local OCR provider or return ``None`` when absent."""
    normalized = str(backend).strip().lower()
    if normalized not in {"auto", "rapidocr"}:
        raise ValueError(f"Unsupported local OCR backend: {backend!r}")
    if is_rapidocr_available():
        return RapidOcrLocalProvider(
            min_confidence=min_confidence,
            intra_op_num_threads=intra_op_num_threads,
            inter_op_num_threads=inter_op_num_threads,
        )
    if require_available:
        raise PrivacyValidationError(
            _MISSING_DEPENDENCY_MESSAGE,
            reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
        )
    return None


def resolve_local_ocr_provider(
    mode: Literal["off", "auto", "on"] | str = "auto",
    *,
    explicit_provider: LocalOcrProvider | None = None,
    ocr_deep_scan: bool = True,
    min_confidence: float = 0.0,
) -> LocalOcrProvider | None:
    """Resolve an explicit or cached offline RapidOCR provider for pipeline/CLI entry points.

    - ``explicit_provider`` always wins when supplied by caller/tests.
    - ``mode="off"`` disables automatic local OCR.
    - ``mode="auto"`` reuses a cached ``RapidOcrLocalProvider`` when
      ``ocr_deep_scan`` is enabled and ``rapidocr-onnxruntime`` is installed,
      otherwise returns ``None``.
    - ``mode="on"`` requires ``rapidocr-onnxruntime`` and fails closed with
      ``ReasonCode.DETECTOR_UNAVAILABLE`` when absent.
    """
    try:
        confidence = float(min_confidence)
    except (TypeError, ValueError) as exc:
        raise ValueError("min_confidence must be within [0.0, 1.0]") from exc
    if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
        raise ValueError("min_confidence must be within [0.0, 1.0]")
    if explicit_provider is not None:
        return explicit_provider
    normalized = str(mode).strip().lower()
    if normalized not in {"off", "auto", "on"}:
        raise ValueError(
            f"Invalid local OCR mode {mode!r}; expected 'off', 'auto', or 'on'"
        )
    if normalized == "off":
        return None
    if normalized == "auto" and not ocr_deep_scan:
        return None
    if not is_rapidocr_available():
        if normalized == "on":
            raise PrivacyValidationError(
                _MISSING_DEPENDENCY_MESSAGE,
                reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
            )
        return None
    rapidocr_cls = _load_rapidocr_class()
    with _SHARED_PROVIDERS_LOCK:
        try:
            per_confidence = _SHARED_PROVIDERS.get(rapidocr_cls)
            if per_confidence is None:
                per_confidence = {}
                _SHARED_PROVIDERS[rapidocr_cls] = per_confidence
        except TypeError:
            # A test double or builtin class may not support weak references;
            # degrade safely by returning an uncached instance.
            return RapidOcrLocalProvider(min_confidence=confidence)
        cached = per_confidence.get(confidence)
        if cached is None:
            cached = RapidOcrLocalProvider(min_confidence=confidence)
            per_confidence[confidence] = cached
        return cached
