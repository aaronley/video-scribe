"""Native image-sequence / document photo ingestion with O(1) memory and EXIF support."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from video_scribe.ingest.motion import compute_dhash, compute_sharpness, dhash_to_hex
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
class ImageSequenceIngestResult:
    """Result returned by :func:`ingest_image_sequence`."""

    video_meta: VideoMeta
    keyframes: list[KeyframeRecord]
    roi: ROIBox
    detected_mode: MotionMode
    sources_manifest_path: Path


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


def _register_heif_if_needed(paths: Sequence[Path]) -> None:
    if not any(path.suffix.lower() in HEIF_EXTENSIONS for path in paths):
        return
    try:
        import pillow_heif  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "HEIC/HEIF photos require the optional 'pillow-heif' package. "
            "Install it (`pip install pillow-heif`) or convert the photos to JPG/PNG and retry."
        ) from exc
    pillow_heif.register_heif_opener()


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
) -> VideoMeta:
    """Inspect an ordered image sequence without writing to disk."""
    if not image_paths:
        raise ValueError("Image sequence must contain at least one image")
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

    fingerprint_payload = json.dumps(
        [effective_sort, resolved_mode.value, entries],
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


def _atomic_save_png(rgb: Image.Image, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(f".{destination.stem}.{os.getpid()}.tmp.png")
    try:
        rgb.save(tmp_path, format="PNG")
        for attempt in range(3):
            try:
                os.replace(tmp_path, destination)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
    finally:
        tmp_path.unlink(missing_ok=True)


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


def ingest_image_sequence(
    image_paths: Sequence[Path],
    work_dir: Path,
    store: JobStore,
    *,
    meta: VideoMeta,
    requested_mode: MotionMode = MotionMode.PAGE_FLIP,
    progress: Callable[[str], None] | None = None,
) -> ImageSequenceIngestResult:
    """Materialize ordered photos into pristine ``work_dir/keyframes/kf_*.png`` in O(1) memory."""
    if not image_paths:
        raise ValueError("Image sequence must contain at least one image")
    _register_heif_if_needed(image_paths)

    detected_mode = resolve_image_motion_mode(requested_mode)
    notify = progress or (lambda _msg: None)
    work = Path(work_dir)
    keyframes_dir = work / "keyframes"
    keyframes_dir.mkdir(parents=True, exist_ok=True)

    keyframes: list[KeyframeRecord] = []
    source_entries: list[dict[str, Any]] = []
    total = len(image_paths)

    for idx, raw_path in enumerate(image_paths):
        src_path = Path(raw_path).resolve()
        frame_id = f"kf_{idx:05d}"
        dest_path = keyframes_dir / f"{frame_id}.png"
        try:
            file_size = src_path.stat().st_size
            with Image.open(src_path) as raw:
                orientation, exif_dt, _subsec = _read_exif_metadata(raw)
                transposed = ImageOps.exif_transpose(raw)
                try:
                    rgb = _to_clean_rgb(transposed)
                    try:
                        width, height = rgb.size
                        sharpness, dhash_hex = _compute_image_metrics(rgb)
                        _atomic_save_png(rgb, dest_path)
                    finally:
                        rgb.close()
                finally:
                    if transposed is not raw:
                        transposed.close()
        except _DECODE_ERRORS as exc:
            raise ValueError(f"Failed to process image {src_path}: {exc}") from exc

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
        store.upsert_keyframe(record)
        keyframes.append(record)
        source_entries.append(
            {
                "frame_id": frame_id,
                "seq_index": idx,
                "original_path": str(src_path),
                "filename": src_path.name,
                "file_size_bytes": file_size,
                "width": width,
                "height": height,
                "exif_orientation": orientation,
                "exif_datetime": exif_dt,
            }
        )
        if (idx + 1) % 10 == 0 or idx + 1 == total:
            notify(f"Ingested {idx + 1}/{total} image(s) -> {frame_id}.png")

    sources_manifest_path = work / "image_sources.json"
    _write_json_atomic(
        sources_manifest_path,
        {
            "schema_version": IMAGE_SOURCES_SCHEMA,
            "codec": IMAGE_SEQUENCE_CODEC,
            "source_path": meta.path,
            "total_images": len(source_entries),
            "images": source_entries,
        },
    )

    first = keyframes[0]
    roi = ROIBox(x=0, y=0, width=first.width, height=first.height, confidence=1.0)
    return ImageSequenceIngestResult(
        video_meta=meta,
        keyframes=keyframes,
        roi=roi,
        detected_mode=detected_mode,
        sources_manifest_path=sources_manifest_path,
    )
