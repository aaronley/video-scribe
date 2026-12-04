"""Image metadata inspection, protected-keyword detection, and pure-pixel stripping."""

from __future__ import annotations

import hashlib
import io
import re
import struct
import threading
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image, ImageFile, IptcImagePlugin, UnidentifiedImageError

from video_scribe.privacy.models import PrivacyValidationError
from video_scribe.schemas.privacy import (
    MarkCategory,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
)

__all__ = [
    "inspect_image_metadata",
    "strip_image_metadata",
    "verify_image_metadata_clean",
]

_DETECTOR_VERSION = "1.0.0"
_HEIF_EXTENSIONS = frozenset({".heic", ".heif"})
_HEIF_LOCK = threading.Lock()
_HEIF_REGISTERED = False

# Benign structural/decoder info keys emitted by Pillow on clean images.
_BENIGN_INFO_KEYS = frozenset(
    {
        "jfif",
        "jfif_version",
        "jfif_unit",
        "jfif_density",
        "dpi",
        "gamma",
        "chromaticity",
        "srgb",
        "aspect",
        "transparency",
        "background",
        "loop",
        "duration",
        "compression",
        "interlace",
        "progressive",
        "adobe",
        "adobe_transform",
        "bits",
        "primary",
    }
)

_PROTECTED_METADATA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcopyright\b", re.IGNORECASE),
    re.compile(r"\ball\s+rights\s+reserved\b", re.IGNORECASE),
    re.compile(r"©"),
    re.compile(r"\bconfidential\b", re.IGNORECASE),
    re.compile(r"\btop\s+secret\b", re.IGNORECASE),
    re.compile(r"\brestricted\b", re.IGNORECASE),
    re.compile(r"\binternal\s+only\b", re.IGNORECASE),
    re.compile(r"\bproprietary\b", re.IGNORECASE),
    re.compile(r"\bdo\s+not\s+distribute\b", re.IGNORECASE),
    re.compile(r"\bdrm\b", re.IGNORECASE),
    re.compile(r"版权所有|版權所有"),
    re.compile(r"受版权保护|受版權保護"),
    re.compile(r"绝密|絕密"),
    re.compile(r"机密|機密"),
    re.compile(r"内部机密|內部機密"),
    re.compile(r"严禁外传|嚴禁外傳"),
    re.compile(r"禁止外发|禁止外發"),
    re.compile(r"仅供内部|僅供內部"),
)

_EXIF_COPYRIGHT_TAG = 0x8298
_EXIF_XP_TAGS = frozenset({0x9C9B, 0x9C9C, 0x9C9D, 0x9C9E, 0x9C9F})
_EXIF_USER_COMMENT_TAG = 0x9286

_EXIF_TAG_NAMES: dict[int, str] = {int(k): str(v) for k, v in ExifTags.TAGS.items()}
_GPS_TAG_NAMES: dict[int, str] = {int(k): str(v) for k, v in ExifTags.GPSTAGS.items()}


def _maybe_register_heif(
    image_source: Path | bytes,
    original_filename: str | None,
) -> None:
    suffixes: list[str] = []
    if isinstance(image_source, Path):
        suffixes.append(image_source.suffix.lower())
    if original_filename:
        suffixes.append(Path(original_filename).suffix.lower())
    if not any(suf in _HEIF_EXTENSIONS for suf in suffixes):
        return

    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    with _HEIF_LOCK:
        if _HEIF_REGISTERED:
            return
        try:
            import pillow_heif
        except ImportError:
            return
        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True


def _decode_metadata_value(value: Any, *, tag_id: int | None = None) -> str:
    """Decode metadata value strictly in-memory for local protected-keyword matching."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip("\x00 ")
    if isinstance(value, bytes):
        raw = value
        if tag_id == _EXIF_USER_COMMENT_TAG and len(raw) >= 8:
            prefix = raw[:8]
            payload = raw[8:]
            if prefix.startswith(b"UNICODE"):
                for enc in ("utf-16-le", "utf-16-be", "utf-8"):
                    try:
                        return payload.decode(enc, errors="strict").strip("\x00 ")
                    except UnicodeDecodeError:
                        continue
            elif prefix.startswith(b"ASCII"):
                return payload.decode("utf-8", errors="replace").strip("\x00 ")
        if tag_id in _EXIF_XP_TAGS:
            try:
                return raw.decode("utf-16-le", errors="strict").strip("\x00 ")
            except UnicodeDecodeError:
                pass
        for enc in ("utf-8", "utf-16-le", "latin-1"):
            try:
                return raw.decode(enc, errors="strict").strip("\x00 ")
            except UnicodeDecodeError:
                continue
        return raw.decode("latin-1", errors="replace").strip("\x00 ")
    if isinstance(value, (list, tuple)):
        return " ".join(_decode_metadata_value(item) for item in value)
    return str(value)


def _contains_protected_keyword(text: str) -> bool:
    if not text:
        return False
    return any(pattern.search(text) is not None for pattern in _PROTECTED_METADATA_PATTERNS)


def _opaque_evidence_ref(source: SourceRef, kind: str, detail_key: str) -> str:
    raw = f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|{kind}|{detail_key}"
    digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"ev_meta_{digest}"


def _make_finding(
    *,
    index: int,
    source: SourceRef,
    category: MarkCategory,
    detector_id: str,
    detail_key: str,
    policy_reason: ReasonCode | None = None,
) -> PrivacyFinding:
    raw = (
        f"{source.job_id}|{source.source_id}|{source.frame_id or ''}|"
        f"{index}|{detector_id}|{detail_key}"
    )
    finding_hash = hashlib.sha256(raw.encode()).hexdigest()[:12]
    return PrivacyFinding(
        finding_id=f"meta_{finding_hash}_{index:03d}",
        source=source,
        category=category,
        confidence=1.0,
        detector_id=detector_id,
        detector_version=_DETECTOR_VERSION,
        policy_reason=policy_reason,
        evidence_ref_id=_opaque_evidence_ref(source, detector_id, detail_key),
    )


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_TEXT_CHUNKS = frozenset({b"tEXt", b"iTXt", b"zTXt"})
_PNG_METADATA_CHUNKS = frozenset({b"eXIf", b"tEXt", b"iTXt", b"zTXt", b"iCCP"})


def _png_scan_metadata_chunks(img: Image.Image) -> tuple[bool, bool, bool] | None:
    """Scan PNG chunk headers without decompressing IDAT.

    Returns ``(has_exif_chunk, has_text_chunk, has_post_idat_metadata)`` when
    ``img`` is backed by a seekable PNG stream, or ``None`` to fall back to
    full Pillow loading.
    """
    if img.format != "PNG":
        return None
    fp = getattr(img, "fp", None)
    if (
        fp is None
        or not callable(getattr(fp, "seek", None))
        or not callable(getattr(fp, "tell", None))
    ):
        return None
    try:
        orig_pos = fp.tell()
    except Exception:
        return None

    has_exif = False
    has_text = False
    has_post_idat_meta = False
    seen_idat = False
    seen_iend = False
    try:
        fp.seek(0)
        sig = fp.read(8)
        if sig != _PNG_SIGNATURE:
            return None
        while True:
            hdr = fp.read(8)
            if len(hdr) < 8:
                return None
            length, chunk_type = struct.unpack(">I4s", hdr)
            if chunk_type == b"eXIf":
                has_exif = True
            elif chunk_type in _PNG_TEXT_CHUNKS:
                has_text = True
            if chunk_type == b"IDAT":
                seen_idat = True
            elif seen_idat and chunk_type in _PNG_METADATA_CHUNKS:
                has_post_idat_meta = True
            if chunk_type == b"IEND":
                seen_iend = True
                break
            fp.seek(length + 4, io.SEEK_CUR)
        return (has_exif, has_text, has_post_idat_meta) if seen_iend else None
    except Exception:
        return None
    finally:
        try:
            fp.seek(orig_pos)
        except Exception:
            pass


def _collect_exif_details(
    img: Image.Image,
    *,
    png_scan: tuple[bool, bool, bool] | None = None,
) -> tuple[list[tuple[str, str]], bool]:
    """Return ([(tag_label, decoded_text)], has_thumbnail)."""
    items: list[tuple[str, str]] = []
    has_thumbnail = False
    if png_scan is not None and not png_scan[0] and not png_scan[2] and "exif" not in img.info:
        exif = None
    else:
        exif = img.getexif()

    if exif:
        for tag_id, value in exif.items():
            tag_name = _EXIF_TAG_NAMES.get(int(tag_id), f"tag_{int(tag_id):#x}")
            decoded = _decode_metadata_value(value, tag_id=int(tag_id))
            if int(tag_id) == _EXIF_COPYRIGHT_TAG and decoded:
                items.append((f"exif:{tag_name}", f"Copyright {decoded}"))
            else:
                items.append((f"exif:{tag_name}", decoded))

        for ifd_enum in (
            ExifTags.IFD.Exif,
            ExifTags.IFD.GPSInfo,
            ExifTags.IFD.Interop,
            ExifTags.IFD.MakerNote,
        ):
            try:
                sub = exif.get_ifd(ifd_enum)
            except Exception:
                sub = {}
            if not sub:
                continue
            if ifd_enum == ExifTags.IFD.GPSInfo:
                items.append(("exif:GPSInfo", ""))
                for g_id, g_val in sub.items():
                    g_name = _GPS_TAG_NAMES.get(int(g_id), f"gps_{int(g_id):#x}")
                    items.append((f"exif:GPSInfo.{g_name}", _decode_metadata_value(g_val)))
            else:
                for sub_id, sub_val in sub.items():
                    sub_name = _EXIF_TAG_NAMES.get(int(sub_id), f"tag_{int(sub_id):#x}")
                    decoded = _decode_metadata_value(sub_val, tag_id=int(sub_id))
                    items.append((f"exif:{ifd_enum.name}.{sub_name}", decoded))

        try:
            thumb_ifd = exif.get_ifd(ExifTags.IFD.IFD1)
        except Exception:
            thumb_ifd = {}
        if thumb_ifd:
            has_thumbnail = True

    raw_exif = img.info.get("exif")
    if isinstance(raw_exif, (bytes, bytearray)) and len(raw_exif) > 0:
        if not items:
            items.append(("exif:raw", _decode_metadata_value(bytes(raw_exif))))
        if b"\xff\xd8\xff" in raw_exif:
            has_thumbnail = True

    return items, has_thumbnail


def _inspect_opened_image(img: Image.Image) -> tuple[list[tuple[str, str, str]], bool]:
    """Return ([(detector_id, field_key, decoded_text)], protected_hit).

    Note: ``decoded_text`` stays strictly inside this module for keyword matching
    and is NEVER propagated into returned ``PrivacyFinding`` objects.
    """
    records: list[tuple[str, str, str]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(detector_id: str, field_key: str, text: str = "") -> None:
        key = (detector_id, field_key)
        if key not in seen_keys:
            seen_keys.add(key)
            records.append((detector_id, field_key, text))

    png_scan = _png_scan_metadata_chunks(img)

    # 1. EXIF + sub-IFDs + embedded EXIF thumbnail
    exif_items, has_thumbnail = _collect_exif_details(img, png_scan=png_scan)
    for field_key, decoded_text in exif_items:
        _add("privacy.metadata.exif", field_key, decoded_text)
    if has_thumbnail:
        _add("privacy.metadata.thumbnail", "exif:IFD1.thumbnail", "")

    # 2. PNG text chunks (tEXt / iTXt / zTXt)
    # Accessing PngImageFile.text forces full IDAT decompression to look for
    # post-IDAT text chunks; skip it when header scan confirms zero text chunks.
    if png_scan is not None and not png_scan[1] and not png_scan[2]:
        png_text = None
    else:
        png_text = getattr(img, "text", None)
    if isinstance(png_text, dict):
        for k, v in png_text.items():
            key_str = str(k)
            val_text = _decode_metadata_value(v)
            if key_str == "XML:com.adobe.xmp" or key_str.lower() == "xmp":
                _add("privacy.metadata.xmp", f"png:{key_str}", val_text)
            else:
                _add("privacy.metadata.png_text", f"png:{key_str}", val_text)

    # 3. Info dictionary (XMP / IPTC / ICC / JPEG comment / WebP / HEIC metadata)
    for info_key, info_val in img.info.items():
        key_str = str(info_key)
        lowered = key_str.lower()
        if lowered in _BENIGN_INFO_KEYS or lowered == "exif":
            continue
        if isinstance(png_text, dict) and key_str in png_text:
            continue
        decoded = _decode_metadata_value(info_val)
        if lowered in {"xmp", "xml:com.adobe.xmp"}:
            _add("privacy.metadata.xmp", f"info:{key_str}", decoded)
        elif lowered in {"iptc", "photoshop", "app13"}:
            _add("privacy.metadata.iptc", f"info:{key_str}", decoded)
        elif lowered == "icc_profile":
            if isinstance(info_val, (bytes, bytearray)) and len(info_val) > 0:
                _add("privacy.metadata.icc", "info:icc_profile", decoded)
        elif lowered == "thumbnails":
            if info_val:
                _add("privacy.metadata.thumbnail", "heif:thumbnails", "")
        elif lowered == "comment":
            _add("privacy.metadata.comment", "info:comment", decoded)
        elif lowered in {"metadata", "nclx_profile", "depth_images"}:
            if info_val:
                _add("privacy.metadata.container", f"info:{key_str}", decoded)
        else:
            _add("privacy.metadata.container", f"info:{key_str}", decoded)

    # 4. IPTC (Photoshop APP13) via Pillow plugin
    iptc = None
    if isinstance(img, ImageFile.ImageFile):
        try:
            iptc = IptcImagePlugin.getiptcinfo(img)
        except Exception:
            iptc = None
    if iptc:
        for iptc_key, iptc_val in iptc.items():
            decoded = _decode_metadata_value(iptc_val)
            if iptc_key == (2, 116) and decoded:
                decoded = f"Copyright {decoded}"
            _add("privacy.metadata.iptc", f"iptc:{iptc_key}", decoded)

    # 5. JPEG APP / COM markers not already mapped into info
    applist = getattr(img, "applist", None)
    if isinstance(applist, list):
        for idx, entry in enumerate(applist):
            if not isinstance(entry, tuple) or len(entry) != 2:
                continue
            marker, payload = entry
            if marker == "APP0":
                continue
            if not isinstance(payload, (bytes, bytearray)):
                continue
            decoded = _decode_metadata_value(bytes(payload))
            if marker == "COM":
                _add("privacy.metadata.comment", f"jpeg:COM_{idx}", decoded)
            elif marker == "APP1" and (
                b"ns.adobe.com/xap/" in payload or b"<x:xmpmeta" in payload
            ):
                _add("privacy.metadata.xmp", f"jpeg:APP1_xmp_{idx}", decoded)
            elif marker == "APP13":
                _add("privacy.metadata.iptc", f"jpeg:APP13_{idx}", decoded)
            elif marker == "APP2" and b"ICC_PROFILE" in payload:
                _add("privacy.metadata.icc", f"jpeg:APP2_icc_{idx}", decoded)
            elif marker != "APP1":
                _add("privacy.metadata.container", f"jpeg:{marker}_{idx}", decoded)

    protected_hit = any(_contains_protected_keyword(text) for _, _, text in records)
    return records, protected_hit


def inspect_image_metadata(
    image_source: Path | bytes,
    *,
    source: SourceRef,
    original_filename: str | None = None,
) -> list[PrivacyFinding]:
    """Read-only inspection of EXIF, thumbnails, XMP, IPTC, ICC, PNG text, WebP/HEIC metadata.

    Never mutates the source file and never places plaintext metadata values
    into returned ``PrivacyFinding`` objects.
    """
    if not isinstance(image_source, (Path, bytes, bytearray, memoryview)):
        raise TypeError("image_source must be a Path or bytes-like object")

    _maybe_register_heif(image_source, original_filename)

    try:
        if isinstance(image_source, Path):
            ctx = Image.open(image_source)
        else:
            ctx = Image.open(io.BytesIO(bytes(image_source)))
        with ctx as img:
            records, protected_hit = _inspect_opened_image(img)
    except (UnidentifiedImageError, OSError) as exc:
        raise PrivacyValidationError(
            "Unable to decode image metadata: unsupported or corrupted image",
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        ) from exc

    findings: list[PrivacyFinding] = []
    emitted_detectors: set[str] = set()
    for detector_id, field_key, _text in records:
        if detector_id in emitted_detectors:
            continue
        emitted_detectors.add(detector_id)
        findings.append(
            _make_finding(
                index=len(findings),
                source=source,
                category=MarkCategory.IMG_METADATA,
                detector_id=detector_id,
                detail_key=field_key,
                policy_reason=None,
            )
        )

    if protected_hit:
        findings.append(
            _make_finding(
                index=len(findings),
                source=source,
                category=MarkCategory.PROTECTED,
                detector_id="privacy.metadata.protected_keyword",
                detail_key="protected_metadata_keyword",
                policy_reason=ReasonCode.PROTECTED_MARK,
            )
        )

    return findings


def strip_image_metadata(
    image: Image.Image,
    *,
    image_format: str = "PNG",
    quality: int = 92,
) -> bytes:
    """Re-encode an image from a pure RGB pixel buffer with zero metadata chunks."""
    fmt = image_format.strip().upper()
    if fmt == "JPG":
        fmt = "JPEG"
    if fmt not in {"PNG", "JPEG", "WEBP"}:
        raise PrivacyValidationError(
            f"Unsupported output image format: {image_format!r}",
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        )

    if image.mode == "RGB":
        rgb = image
    elif image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        rgba.close()
        rgb = background
    else:
        rgb = image.convert("RGB")

    # Copy only the raw pixel surface and clear all metadata dicts so zero ancillary chunks survive.
    clean = rgb.copy()
    clean.info.clear()
    if hasattr(clean, "_exif"):
        clean._exif = None
    if rgb is not image:
        rgb.close()

    buf = io.BytesIO()
    try:
        if fmt == "PNG":
            clean.save(buf, format="PNG", compress_level=1)
        elif fmt == "JPEG":
            clean.save(buf, format="JPEG", quality=int(quality), optimize=False)
        else:
            clean.save(buf, format="WEBP", quality=int(quality))
    finally:
        clean.close()

    return buf.getvalue()


def verify_image_metadata_clean(image_bytes: bytes) -> list[str]:
    """Independently re-decode frozen image bytes and return any residual metadata keys."""
    if not image_bytes:
        return ["empty_image_bytes"]
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            records, _ = _inspect_opened_image(img)
    except (UnidentifiedImageError, OSError) as exc:
        raise PrivacyValidationError(
            "Cannot verify metadata cleanliness on undecodable bytes",
            reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        ) from exc

    return [field_key for _, field_key, _ in records]
