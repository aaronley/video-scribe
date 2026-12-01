"""Native image-sequence / document photo ingestion with O(1) memory and EXIF support."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from video_scribe.cancellation import CancelToken, raise_if_cancelled
from video_scribe.ingest.dewarp import DEWARP_MODES, DewarpMode, dewarp_pil_image
from video_scribe.ingest.motion import (
    _extract_aligned_overlap,
    compute_dhash,
    compute_sharpness,
    compute_ssim,
    dhash_to_hex,
    hamming_distance,
)
from video_scribe.schemas.video import (
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    ROIBox,
    VideoMeta,
)
from video_scribe.state.store import JobStore

IMAGE_SEQUENCE_CODEC = "image_sequence"
IMAGE_SOURCES_SCHEMA = "video-scribe-image-sources/1.0"
SUPPORTED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
)
HEIF_EXTENSIONS: frozenset[str] = frozenset({".heic", ".heif"})
ALL_IMAGE_EXTENSIONS: frozenset[str] = SUPPORTED_IMAGE_EXTENSIONS | HEIF_EXTENSIONS
IMAGE_SORT_MODES: tuple[str, ...] = ("auto", "natural", "input", "mtime", "exif")
ImageSortMode = Literal["auto", "natural", "input", "mtime", "exif"]
DEFAULT_BURST_DHASH_THRESHOLD = 10
DEFAULT_BURST_SSIM_THRESHOLD = 0.80
DEFAULT_BURST_MAX_SHIFT_RATIO = 0.08
KEYFRAME_FORMATS: frozenset[str] = frozenset({"png", "jpg", "webp"})
_BURST_ALIGN_SIZE = 240

_ALPHA_MODES = frozenset({"RGBA", "LA", "PA", "RGBa", "La"})
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_PARTIAL_HASH_BYTES = 64 * 1024
_METRIC_MAX_EDGE = 480
_EXIF_IFD_TAG = 0x8769
_EXIF_ORIENTATION_TAG = 274
_EXIF_DATETIME_TAG = 306
_EXIF_DATETIME_ORIGINAL_TAG = 36867
_EXIF_DATETIME_DIGITIZED_TAG = 36868
_EXIF_SUBSEC_ORIGINAL_TAG = 37521
_DECODE_ERRORS = (
    OSError,
    UnidentifiedImageError,
    Image.DecompressionBombError,
    SyntaxError,
    EOFError,
    ValueError,
)


@dataclass(slots=True)
class DroppedDuplicateRecord:
    """Provenance record for a burst-duplicate photo pruned in favor of a sharper shot."""

    original_path: str
    filename: str
    kept_original_path: str
    kept_frame_id: str
    dhash_distance: int
    aligned_ssim: float
    sharpness: float
    kept_sharpness: float
    reason: str = "burst_duplicate"


@dataclass(slots=True)
class BurstFilterResult:
    """Result returned by :func:`filter_burst_duplicates`."""

    kept_paths: list[Path]
    dropped: list[DroppedDuplicateRecord]


@dataclass(slots=True)
class ImageSequenceIngestResult:
    """Result returned by :func:`ingest_image_sequence`."""

    video_meta: VideoMeta
    keyframes: list[KeyframeRecord]
    roi: ROIBox
    detected_mode: MotionMode
    sources_manifest_path: Path
    dropped_duplicates: list[DroppedDuplicateRecord] = field(default_factory=list)
    dewarped_count: int = 0


def resolve_image_motion_mode(requested_mode: MotionMode) -> MotionMode:
    """Resolve ``AUTO`` -> ``PAGE_FLIP`` while preserving explicit ``PAGE_FLIP``/``SCROLL``."""
    return MotionMode.SCROLL if requested_mode == MotionMode.SCROLL else MotionMode.PAGE_FLIP


def _natural_key(text: str) -> tuple[tuple[int, int | str], ...]:
    parts = _NATURAL_SPLIT_RE.split(text.casefold())
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return tuple(key)


def _normcase_str(path: Path) -> str:
    return os.path.normcase(str(path))


def _dedup_token(path: Path) -> tuple[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return ("path", _normcase_str(path))
    if st.st_ino:
        return ("ino", (st.st_dev, st.st_ino))
    return ("path", _normcase_str(path))


def _has_hidden_segment(relative_parts: Sequence[str]) -> bool:
    return any(part.startswith(".") for part in relative_parts)


_HEIF_REGISTER_LOCK = threading.Lock()
_REGISTERED_HEIF_MODULE: Any = None


def _register_heif_if_needed(paths: Sequence[Path]) -> None:
    global _REGISTERED_HEIF_MODULE
    if not any(path.suffix.lower() in HEIF_EXTENSIONS for path in paths):
        return
    try:
        import pillow_heif  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "HEIC/HEIF photos require the optional 'pillow-heif' package. "
            'Install it (`pip install "video-scribe[heic]"` or `pip install pillow-heif`) '
            "or convert the photos to JPG/PNG and retry."
        ) from exc
    with _HEIF_REGISTER_LOCK:
        if _REGISTERED_HEIF_MODULE is not pillow_heif:
            pillow_heif.register_heif_opener()
            _REGISTERED_HEIF_MODULE = pillow_heif


def _clean_exif_string(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = str(raw)
    cleaned = text.replace("\x00", "").strip()
    return cleaned or None


def _read_exif_metadata(img: Image.Image) -> tuple[int | None, str | None, str]:
    """Read (orientation, datetime_str, subsec_str) from IFD0 + Exif sub-IFD."""
    orientation: int | None = None
    dt_str: str | None = None
    subsec = ""
    try:
        exif = img.getexif()
    except Exception:
        return None, None, ""
    if not exif:
        return None, None, ""

    raw_orient = exif.get(_EXIF_ORIENTATION_TAG)
    if isinstance(raw_orient, int):
        orientation = raw_orient

    exif_ifd: Any = {}
    try:
        exif_ifd = exif.get_ifd(_EXIF_IFD_TAG) or {}
    except Exception:
        exif_ifd = {}

    for candidate in (
        exif_ifd.get(_EXIF_DATETIME_ORIGINAL_TAG),
        exif_ifd.get(_EXIF_DATETIME_DIGITIZED_TAG),
        exif.get(_EXIF_DATETIME_ORIGINAL_TAG),
        exif.get(_EXIF_DATETIME_DIGITIZED_TAG),
        exif.get(_EXIF_DATETIME_TAG),
    ):
        cleaned = _clean_exif_string(candidate)
        if cleaned:
            dt_str = cleaned
            break

    raw_subsec = _clean_exif_string(exif_ifd.get(_EXIF_SUBSEC_ORIGINAL_TAG))
    if raw_subsec and raw_subsec.isdigit():
        subsec = raw_subsec
    return orientation, dt_str, subsec


def _parse_exif_datetime(raw: str | None) -> tuple[int, int, int, int, int, int] | None:
    if not raw:
        return None
    text = raw.strip()
    if not text or text.startswith("0000:00:00") or text.startswith("0000-00-00"):
        return None
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S%z"):
        try:
            parsed = datetime.strptime(text, fmt)
            if parsed.year < 1900:
                return None
            return (
                parsed.year,
                parsed.month,
                parsed.day,
                parsed.hour,
                parsed.minute,
                parsed.second,
            )
        except ValueError:
            continue
    try:
        parsed_iso = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed_iso.year < 1900:
        return None
    return (
        parsed_iso.year,
        parsed_iso.month,
        parsed_iso.day,
        parsed_iso.hour,
        parsed_iso.minute,
        parsed_iso.second,
    )


def _exif_sort_key(path: Path) -> tuple[Any, ...]:
    tie = (_natural_key(path.name), _natural_key(_normcase_str(path)))
    dt_tuple: tuple[int, int, int, int, int, int] | None = None
    subsec = ""
    try:
        with Image.open(path) as img:
            _orient, dt_str, subsec = _read_exif_metadata(img)
            dt_tuple = _parse_exif_datetime(dt_str)
    except Exception:
        dt_tuple = None
    if dt_tuple is not None:
        return (0, dt_tuple, subsec, tie)
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    return (1, mtime_ns, "", tie)


def _scan_directory(directory: Path, *, recursive: bool) -> list[Path]:
    dir_root = directory.resolve()
    candidates: list[tuple[str, Path]] = []

    if not recursive:
        for child in directory.iterdir():
            if child.name.startswith("."):
                continue
            if child.is_symlink():
                try:
                    resolved = child.resolve()
                except (OSError, RuntimeError):
                    continue
                if not resolved.is_file() or not resolved.is_relative_to(dir_root):
                    continue
                target = resolved
            else:
                if not child.is_file():
                    continue
                target = child.resolve()
            if target.suffix.lower() in ALL_IMAGE_EXTENSIONS:
                candidates.append((child.name, target))
    else:
        for root_str, dirnames, filenames in os.walk(dir_root, followlinks=False):
            root_path = Path(root_str)
            # Prune hidden directories and symlinked subdirectories to prevent loops/escapes.
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".") and not (root_path / d).is_symlink()
            )
            rel_root = root_path.relative_to(dir_root)
            if _has_hidden_segment(rel_root.parts):
                continue
            for filename in sorted(filenames):
                if filename.startswith("."):
                    continue
                candidate = root_path / filename
                if candidate.is_symlink():
                    try:
                        resolved = candidate.resolve()
                    except (OSError, RuntimeError):
                        continue
                    if not resolved.is_file() or not resolved.is_relative_to(dir_root):
                        continue
                    target = resolved
                else:
                    if not candidate.is_file():
                        continue
                    target = candidate.resolve()
                if target.suffix.lower() in ALL_IMAGE_EXTENSIONS:
                    rel_posix = (rel_root / filename).as_posix()
                    candidates.append((rel_posix, target))

    candidates.sort(key=lambda item: (_natural_key(item[0]), _natural_key(_normcase_str(item[1]))))
    return [target for _, target in candidates]


def discover_images(
    inputs: Sequence[Path],
    *,
    sort_mode: ImageSortMode = "auto",
    recursive: bool = False,
) -> tuple[list[Path], str]:
    """Resolve image files from files/directories and return ``(ordered_paths, effective_sort)``."""
    if not inputs:
        raise ValueError("At least one image file or directory must be provided")
    if sort_mode not in IMAGE_SORT_MODES:
        raise ValueError(
            f"Unsupported sort mode {sort_mode!r}; use {', '.join(IMAGE_SORT_MODES)}"
        )

    saw_directory = False
    single_recursive_root: Path | None = None
    raw_paths: list[Path] = []
    seen_tokens: set[tuple[str, Any]] = set()
    seen_normcase: set[str] = set()

    def _add(resolved: Path) -> None:
        token = _dedup_token(resolved)
        norm = _normcase_str(resolved)
        if token in seen_tokens or norm in seen_normcase:
            return
        seen_tokens.add(token)
        seen_normcase.add(norm)
        raw_paths.append(resolved)

    for raw_entry in inputs:
        raw_str = str(raw_entry)
        if "\x00" in raw_str:
            raise ValueError(f"Invalid image input path containing null byte: {raw_str!r}")
        entry = Path(raw_entry)
        if not entry.exists():
            raise FileNotFoundError(f"Image input not found: {entry}")
        if entry.is_dir():
            saw_directory = True
            if len(inputs) == 1 and recursive:
                single_recursive_root = entry.resolve()
            for found in _scan_directory(entry, recursive=recursive):
                _add(found)
        elif entry.is_file():
            resolved = entry.resolve()
            if resolved.suffix.lower() not in ALL_IMAGE_EXTENSIONS:
                raise ValueError(
                    f"Unsupported image file extension for {entry}: "
                    f"expected one of {', '.join(sorted(ALL_IMAGE_EXTENSIONS))}"
                )
            _add(resolved)
        else:
            raise ValueError(f"Unsupported non-file image input: {entry}")

    if not raw_paths:
        raise ValueError("No supported image files found in the provided input(s)")

    _register_heif_if_needed(raw_paths)

    effective_sort = (
        ("natural" if saw_directory else "input") if sort_mode == "auto" else sort_mode
    )

    if effective_sort == "input":
        ordered = list(raw_paths)
    elif effective_sort == "natural":
        if single_recursive_root is not None:
            ordered = sorted(
                raw_paths,
                key=lambda p: (
                    _natural_key(p.relative_to(single_recursive_root).as_posix()),
                    _natural_key(_normcase_str(p)),
                ),
            )
        else:
            ordered = sorted(
                raw_paths,
                key=lambda p: (_natural_key(p.name), _natural_key(_normcase_str(p))),
            )
    elif effective_sort == "mtime":
        ordered = sorted(
            raw_paths,
            key=lambda p: (
                p.stat().st_mtime_ns,
                _natural_key(p.name),
                _natural_key(_normcase_str(p)),
            ),
        )
    else:  # exif
        ordered = sorted(raw_paths, key=_exif_sort_key)

    return ordered, effective_sort


def resolve_source_display_path(
    inputs: Sequence[Path],
    ordered_paths: Sequence[Path],
) -> Path:
    """Compute a stable display path for ``VideoMeta.path`` across Windows/POSIX."""
    if len(inputs) == 1:
        return Path(inputs[0]).resolve()
    if len(ordered_paths) == 1:
        return Path(ordered_paths[0]).resolve()
    try:
        common = os.path.commonpath([str(path.resolve()) for path in ordered_paths])
        return Path(common)
    except ValueError:
        return Path(ordered_paths[0]).resolve().parent


def _file_partial_sha256(path: Path) -> tuple[int, str]:
    size = path.stat().st_size
    head_len = min(size, _PARTIAL_HASH_BYTES)
    tail_len = min(size - head_len, _PARTIAL_HASH_BYTES)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        digest.update(handle.read(head_len))
        if tail_len > 0:
            handle.seek(size - tail_len)
            digest.update(handle.read(tail_len))
    digest.update(str(size).encode("ascii"))
    return size, digest.hexdigest()[:16]


def probe_image_sequence(
    image_paths: Sequence[Path],
    *,
    source_display_path: Path,
    effective_sort: str,
    requested_mode: MotionMode = MotionMode.PAGE_FLIP,
    dedup_burst: bool = False,
    dewarp_mode: DewarpMode = "auto",
    burst_dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD,
    burst_ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD,
) -> VideoMeta:
    """Inspect an ordered image sequence without writing to disk."""
    if not image_paths:
        raise ValueError("Image sequence must contain at least one image")
    if dewarp_mode not in DEWARP_MODES:
        raise ValueError(
            f"Unsupported dewarp mode {dewarp_mode!r}; use {', '.join(DEWARP_MODES)}"
        )
    _register_heif_if_needed(image_paths)

    first_path = Path(image_paths[0])
    try:
        with Image.open(first_path) as raw:
            transposed = ImageOps.exif_transpose(raw)
            try:
                width, height = transposed.size
            finally:
                if transposed is not raw:
                    transposed.close()
    except _DECODE_ERRORS as exc:
        raise ValueError(f"Failed to decode image {first_path}: {exc}") from exc

    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions {width}x{height} in {first_path}")

    resolved_mode = resolve_image_motion_mode(requested_mode)
    total_bytes = 0
    entries: list[list[Any]] = []
    for idx, image_path in enumerate(image_paths):
        p = Path(image_path)
        try:
            size, partial = _file_partial_sha256(p)
        except OSError as exc:
            raise ValueError(f"Failed to read image {p}: {exc}") from exc
        total_bytes += size
        entries.append([idx, p.name, size, partial])

    fingerprint_obj: list[Any] = [effective_sort, resolved_mode.value, entries]
    if dedup_burst or dewarp_mode != "auto":
        opts: dict[str, Any] = {
            "dedup_burst": bool(dedup_burst),
            "dewarp": dewarp_mode,
        }
        if dedup_burst:
            opts["burst_dhash_threshold"] = int(burst_dhash_threshold)
            opts["burst_ssim_threshold"] = round(float(burst_ssim_threshold), 4)
        fingerprint_obj.append(opts)

    fingerprint_payload = json.dumps(
        fingerprint_obj,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    sha256_head = hashlib.sha256(fingerprint_payload).hexdigest()[:16]

    return VideoMeta(
        path=str(Path(source_display_path).resolve()),
        duration_sec=float(max(0, len(image_paths) - 1)),
        width=width,
        height=height,
        fps=1.0,
        avg_fps=1.0,
        is_vfr=False,
        codec=IMAGE_SEQUENCE_CODEC,
        file_size_bytes=total_bytes,
        sha256_head=sha256_head,
    )


def _to_clean_rgb(img: Image.Image) -> Image.Image:
    """Convert any PIL image mode into an opaque white-backed 8-bit RGB image."""
    has_alpha = (
        img.mode in _ALPHA_MODES
        or "A" in img.getbands()
        or (img.mode == "P" and "transparency" in img.info)
    )
    if has_alpha:
        rgba = img.convert("RGBA")
        try:
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=rgba.getchannel("A"))
            return canvas
        finally:
            rgba.close()

    if img.mode.startswith("I;16") or img.mode == "I":
        arr = np.asarray(img)
        scaled = (np.clip(arr, 0, 65535).astype(np.uint32) >> 8).astype(np.uint8)
        gray = Image.fromarray(scaled)
        try:
            return gray.convert("RGB")
        finally:
            gray.close()

    if img.mode == "RGB":
        return img.copy()
    return img.convert("RGB")


def _compute_image_metrics(rgb: Image.Image) -> tuple[float, str]:
    """Compute (sharpness, dhash_hex) using ``motion.py`` helpers on a <=480px copy."""
    thumb = rgb.copy()
    try:
        thumb.thumbnail((_METRIC_MAX_EDGE, _METRIC_MAX_EDGE), Image.Resampling.BILINEAR)
        gray_img = thumb.convert("L")
        try:
            gray_arr = np.asarray(gray_img, dtype=np.uint8)
            sharpness = compute_sharpness(gray_arr)
            dhash_hex = dhash_to_hex(compute_dhash(gray_arr))
            return sharpness, dhash_hex
        finally:
            gray_img.close()
    finally:
        thumb.close()


def _atomic_save_image(
    image: Image.Image, dest_path: Path, fmt: str, *, quality: int = 92
) -> None:
    """Atomically save ``image`` as PNG/JPG/WebP, leaving no ``.tmp`` on failure."""
    normalized = fmt.strip().lower()
    if normalized not in KEYFRAME_FORMATS:
        raise ValueError(
            f"Unsupported keyframe format {fmt!r}; use {', '.join(sorted(KEYFRAME_FORMATS))}"
        )
    clamped_quality = max(1, min(100, int(quality)))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(
        f".{dest_path.stem}.{os.getpid()}.tmp.{normalized}"
    )

    save_image: Image.Image = image
    converted = False
    if normalized == "jpg" and image.mode not in {"RGB", "L"}:
        save_image = image.convert("RGB")
        converted = True

    if normalized == "webp":
        pil_format = "WEBP"
        save_kwargs: dict[str, Any] = {"quality": clamped_quality, "method": 4}
    elif normalized == "jpg":
        pil_format = "JPEG"
        save_kwargs = {"quality": clamped_quality, "optimize": True}
    else:
        pil_format = "PNG"
        save_kwargs = {"optimize": True}

    try:
        save_image.save(tmp_path, format=pil_format, **save_kwargs)
        for attempt in range(3):
            try:
                os.replace(tmp_path, dest_path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
    finally:
        if converted:
            save_image.close()
        tmp_path.unlink(missing_ok=True)


def _atomic_save_png(rgb: Image.Image, destination: Path) -> None:
    """Backward-compatible PNG wrapper around :func:`_atomic_save_image`."""
    _atomic_save_image(rgb, destination, "png")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
    finally:
        tmp_path.unlink(missing_ok=True)


def _load_burst_metrics(path: Path) -> tuple[int, float, np.ndarray]:
    """Read one photo in O(1) memory and return ``(dhash_int, sharpness, gray_240)``."""
    try:
        with Image.open(path) as raw:
            transposed = ImageOps.exif_transpose(raw)
            try:
                rgb = _to_clean_rgb(transposed)
                try:
                    rgb.thumbnail(
                        (_METRIC_MAX_EDGE, _METRIC_MAX_EDGE), Image.Resampling.BILINEAR
                    )
                    gray_img = rgb.convert("L")
                    try:
                        gray_480 = np.asarray(gray_img, dtype=np.uint8)
                        sharpness = compute_sharpness(gray_480)
                        dhash_int = compute_dhash(gray_480)
                        gray_240 = cv2.resize(
                            gray_480,
                            (_BURST_ALIGN_SIZE, _BURST_ALIGN_SIZE),
                            interpolation=cv2.INTER_AREA,
                        )
                        return dhash_int, sharpness, gray_240
                    finally:
                        gray_img.close()
                finally:
                    rgb.close()
            finally:
                if transposed is not raw:
                    transposed.close()
    except _DECODE_ERRORS as exc:
        raise ValueError(f"Failed to process image {path}: {exc}") from exc


def filter_burst_duplicates(
    ordered_paths: Sequence[Path],
    *,
    dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD,
    ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD,
    max_shift_ratio: float = DEFAULT_BURST_MAX_SHIFT_RATIO,
    progress: Callable[[str], None] | None = None,
) -> BurstFilterResult:
    """Prune consecutive near-duplicate/blurry burst retakes in O(1) memory."""
    if not ordered_paths:
        raise ValueError("Image sequence must contain at least one image")
    if not (0 <= dhash_threshold <= 64):
        raise ValueError(f"dhash_threshold must be in [0, 64]; got {dhash_threshold}")
    if not (0.0 < ssim_threshold <= 1.0):
        raise ValueError(f"ssim_threshold must be in (0, 1]; got {ssim_threshold}")
    if not (0.0 <= max_shift_ratio <= 0.4):
        raise ValueError(f"max_shift_ratio must be in [0.0, 0.4]; got {max_shift_ratio}")

    _register_heif_if_needed(ordered_paths)
    resolved_paths = [Path(p).resolve() for p in ordered_paths]
    if len(resolved_paths) == 1:
        return BurstFilterResult(kept_paths=resolved_paths, dropped=[])

    notify = progress or (lambda _msg: None)
    hann_240 = cv2.createHanningWindow(
        (_BURST_ALIGN_SIZE, _BURST_ALIGN_SIZE), cv2.CV_32F
    )
    max_shift_px = float(_BURST_ALIGN_SIZE) * float(max_shift_ratio)
    blur_dhash_gate = max(4, dhash_threshold // 2)

    kept_paths: list[Path] = []
    dropped: list[DroppedDuplicateRecord] = []

    first_path = resolved_paths[0]
    anchor_dhash, anchor_sharpness, anchor_g240 = _load_burst_metrics(first_path)
    best_path = first_path
    best_sharpness = anchor_sharpness
    # Cluster members: (path, sharpness, dhash_dist_to_anchor, aligned_ssim_to_anchor)
    cluster: list[tuple[Path, float, int, float]] = [(first_path, anchor_sharpness, 0, 1.0)]

    def _flush_cluster() -> None:
        kept_paths.append(best_path)
        kept_frame_id = f"kf_{len(kept_paths) - 1:05d}"
        for member_path, member_sharp, dist_val, ssim_val in cluster:
            if member_path == best_path:
                continue
            dropped.append(
                DroppedDuplicateRecord(
                    original_path=str(member_path),
                    filename=member_path.name,
                    kept_original_path=str(best_path),
                    kept_frame_id=kept_frame_id,
                    dhash_distance=int(dist_val),
                    aligned_ssim=round(float(ssim_val), 4),
                    sharpness=round(float(member_sharp), 2),
                    kept_sharpness=round(float(best_sharpness), 2),
                )
            )

    for curr_path in resolved_paths[1:]:
        curr_dhash, curr_sharpness, curr_g240 = _load_burst_metrics(curr_path)
        dist = hamming_distance(anchor_dhash, curr_dhash)
        is_dup = False
        eff_ssim = 0.0

        if dist <= dhash_threshold:
            if float(np.std(anchor_g240)) < 1.0 or float(np.std(curr_g240)) < 1.0:
                dx, dy = 0.0, 0.0
            else:
                a_zm = anchor_g240.astype(np.float32) - float(np.mean(anchor_g240))
                c_zm = curr_g240.astype(np.float32) - float(np.mean(curr_g240))
                (raw_dx, raw_dy), _conf = cv2.phaseCorrelate(a_zm, c_zm, hann_240)
                # Negate OpenCV phaseCorrelate sign to match _extract_aligned_overlap.
                dx = -float(raw_dx)
                dy = -float(raw_dy)

            if (
                math.isfinite(dx)
                and math.isfinite(dy)
                and abs(dx) <= max_shift_px
                and abs(dy) <= max_shift_px
            ):
                ov = _extract_aligned_overlap(anchor_g240, curr_g240, dx, dy)
                patch_a, patch_b = ov if ov is not None else (anchor_g240, curr_g240)
                eff_ssim = compute_ssim(patch_a, patch_b)
                # Blurry-first / sharp-second equalization fallback:
                max_sh = max(anchor_sharpness, curr_sharpness)
                min_sh = min(anchor_sharpness, curr_sharpness)
                if (
                    eff_ssim < ssim_threshold
                    and dist <= blur_dhash_gate
                    and max_sh > 0.0
                    and min_sh < 0.4 * max_sh
                ):
                    blur_a = cv2.GaussianBlur(patch_a, (5, 5), 1.2)
                    blur_b = cv2.GaussianBlur(patch_b, (5, 5), 1.2)
                    eff_ssim = max(eff_ssim, compute_ssim(blur_a, blur_b))
                is_dup = eff_ssim >= ssim_threshold

        if is_dup:
            cluster.append((curr_path, curr_sharpness, dist, eff_ssim))
            if curr_sharpness > best_sharpness:
                best_path = curr_path
                best_sharpness = curr_sharpness
        else:
            _flush_cluster()
            anchor_dhash = curr_dhash
            anchor_sharpness = curr_sharpness
            anchor_g240 = curr_g240
            best_path = curr_path
            best_sharpness = curr_sharpness
            cluster = [(curr_path, curr_sharpness, 0, 1.0)]

    _flush_cluster()
    if dropped:
        notify(
            f"Burst dedup: kept {len(kept_paths)}/{len(resolved_paths)} photo(s) "
            f"(pruned {len(dropped)} duplicate/blurry retake(s))"
        )
    return BurstFilterResult(kept_paths=kept_paths, dropped=dropped)


def ingest_image_sequence(
    image_paths: Sequence[Path],
    work_dir: Path,
    store: JobStore,
    *,
    meta: VideoMeta,
    requested_mode: MotionMode = MotionMode.PAGE_FLIP,
    dedup_burst: bool = False,
    dewarp_mode: DewarpMode = "auto",
    burst_dhash_threshold: int = DEFAULT_BURST_DHASH_THRESHOLD,
    burst_ssim_threshold: float = DEFAULT_BURST_SSIM_THRESHOLD,
    keyframe_format: Literal["png", "jpg", "webp"] = "webp",
    image_quality: int = 92,
    db_batch_size: int = 50,
    progress: Callable[[str], None] | None = None,
    cancel_token: CancelToken | None = None,
) -> ImageSequenceIngestResult:
    """Materialize ordered photos into ``work_dir/keyframes/kf_*.<fmt>`` in O(1) memory."""
    if not image_paths:
        raise ValueError("Image sequence must contain at least one image")
    if dewarp_mode not in DEWARP_MODES:
        raise ValueError(
            f"Unsupported dewarp mode {dewarp_mode!r}; use {', '.join(DEWARP_MODES)}"
        )
    if keyframe_format not in KEYFRAME_FORMATS:
        raise ValueError(
            f"Unsupported keyframe format {keyframe_format!r}; "
            f"use {', '.join(sorted(KEYFRAME_FORMATS))}"
        )
    if db_batch_size < 1:
        raise ValueError("db_batch_size must be >= 1")
    _register_heif_if_needed(image_paths)

    detected_mode = resolve_image_motion_mode(requested_mode)
    notify = progress or (lambda _msg: None)
    work = Path(work_dir)
    keyframes_dir = work / "keyframes"
    keyframes_dir.mkdir(parents=True, exist_ok=True)

    dropped_duplicates: list[DroppedDuplicateRecord] = []
    if dedup_burst:
        burst_res = filter_burst_duplicates(
            image_paths,
            dhash_threshold=burst_dhash_threshold,
            ssim_threshold=burst_ssim_threshold,
            progress=notify,
        )
        active_paths = burst_res.kept_paths
        dropped_duplicates = burst_res.dropped
    else:
        active_paths = [Path(p).resolve() for p in image_paths]

    keyframes: list[KeyframeRecord] = []
    pending_records: list[KeyframeRecord] = []
    source_entries: list[dict[str, Any]] = []
    dewarped_count = 0
    total = len(active_paths)

    raise_if_cancelled(cancel_token)
    for idx, src_path in enumerate(active_paths):
        if cancel_token is not None and cancel_token.is_cancelled:
            # Flush already-materialized records before unwinding so a resume
            # never loses work that is already on disk.
            if pending_records:
                store.upsert_keyframes(pending_records)
                pending_records = []
            cancel_token.raise_if_cancelled()
        frame_id = f"kf_{idx:05d}"
        dest_path = keyframes_dir / f"{frame_id}.{keyframe_format}"
        try:
            file_size = src_path.stat().st_size
            with Image.open(src_path) as raw:
                orientation, exif_dt, _subsec = _read_exif_metadata(raw)
                transposed = ImageOps.exif_transpose(raw)
                try:
                    rgb = _to_clean_rgb(transposed)
                    try:
                        orig_w, orig_h = rgb.size
                        dewarped_rgb, dewarp_res = dewarp_pil_image(rgb, mode=dewarp_mode)
                        try:
                            width, height = dewarped_rgb.size
                            sharpness, dhash_hex = _compute_image_metrics(dewarped_rgb)
                            _atomic_save_image(
                                dewarped_rgb,
                                dest_path,
                                keyframe_format,
                                quality=image_quality,
                            )
                        finally:
                            dewarped_rgb.close()
                    finally:
                        rgb.close()
                finally:
                    if transposed is not raw:
                        transposed.close()
        except _DECODE_ERRORS as exc:
            raise ValueError(f"Failed to process image {src_path}: {exc}") from exc

        if dewarp_res.applied:
            dewarped_count += 1

        if idx == 0:
            trigger = FrameTriggerKind.INITIAL
        elif detected_mode == MotionMode.SCROLL:
            trigger = FrameTriggerKind.SCROLL_STRIDE
        else:
            trigger = FrameTriggerKind.PAGE_FLIP

        record = KeyframeRecord(
            frame_id=frame_id,
            seq_index=idx,
            timestamp_sec=float(idx),
            trigger_kind=trigger,
            image_path=str(dest_path),
            width=width,
            height=height,
            sharpness=sharpness,
            dhash_hex=dhash_hex,
            segment_index=0,
        )
        pending_records.append(record)
        if len(pending_records) >= db_batch_size:
            store.upsert_keyframes(pending_records)
            pending_records = []
        keyframes.append(record)
        source_entries.append(
            {
                "frame_id": frame_id,
                "seq_index": idx,
                "original_path": str(src_path),
                "filename": src_path.name,
                "file_size_bytes": file_size,
                "original_width": orig_w,
                "original_height": orig_h,
                "width": width,
                "height": height,
                "dewarped": dewarp_res.applied,
                "dewarp_corners": (
                    [list(pt) for pt in dewarp_res.corners]
                    if dewarp_res.corners is not None
                    else None
                ),
                "exif_orientation": orientation,
                "exif_datetime": exif_dt,
            }
        )
        if (idx + 1) % 10 == 0 or idx + 1 == total:
            notify(f"Ingested {idx + 1}/{total} image(s) -> {frame_id}.{keyframe_format}")

    if pending_records:
        store.upsert_keyframes(pending_records)
        pending_records = []

    sources_manifest_path = work / "image_sources.json"
    _write_json_atomic(
        sources_manifest_path,
        {
            "schema_version": IMAGE_SOURCES_SCHEMA,
            "codec": IMAGE_SEQUENCE_CODEC,
            "source_path": meta.path,
            "total_input_images": len(image_paths),
            "total_images": len(source_entries),
            "dedup_burst": bool(dedup_burst),
            "dewarp_mode": dewarp_mode,
            "dewarped_count": dewarped_count,
            "dropped_duplicates": [
                {
                    "original_path": d.original_path,
                    "filename": d.filename,
                    "kept_original_path": d.kept_original_path,
                    "kept_frame_id": d.kept_frame_id,
                    "dhash_distance": d.dhash_distance,
                    "aligned_ssim": d.aligned_ssim,
                    "sharpness": d.sharpness,
                    "kept_sharpness": d.kept_sharpness,
                    "reason": d.reason,
                }
                for d in dropped_duplicates
            ],
            "images": source_entries,
        },
    )

    first = keyframes[0]
    final_meta = meta.model_copy(
        update={
            "width": first.width,
            "height": first.height,
            "duration_sec": float(max(0, len(keyframes) - 1)),
        }
    )
    roi = ROIBox(x=0, y=0, width=first.width, height=first.height, confidence=1.0)
    return ImageSequenceIngestResult(
        video_meta=final_meta,
        keyframes=keyframes,
        roi=roi,
        detected_mode=detected_mode,
        sources_manifest_path=sources_manifest_path,
        dropped_duplicates=dropped_duplicates,
        dewarped_count=dewarped_count,
    )
