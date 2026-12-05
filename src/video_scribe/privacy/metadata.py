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
    "detect_c2pa_or_jumbf_marker",
    "inspect_image_metadata",
    "sniff_image_container_format",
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

_COPYRIGHT_ONLY_METADATA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcopyright\b", re.IGNORECASE),
    re.compile(r"\ball\s+rights\s+reserved\b", re.IGNORECASE),
    re.compile(r"©"),
    re.compile(r"版权所有|版權所有"),
    re.compile(r"受版权保护|受版權保護"),
)

_STRICT_SECRET_METADATA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bconfidential\b", re.IGNORECASE),
    re.compile(r"\btop\s+secret\b", re.IGNORECASE),
    re.compile(r"\brestricted\b", re.IGNORECASE),
    re.compile(r"\binternal\s+only\b", re.IGNORECASE),
    re.compile(r"\bproprietary\b", re.IGNORECASE),
    re.compile(r"\bdo\s+not\s+distribute\b", re.IGNORECASE),
    re.compile(r"\bdrm\b", re.IGNORECASE),
    re.compile(r"绝密|絕密"),
    re.compile(r"机密|機密"),
    re.compile(r"内部机密|內部機密"),
    re.compile(r"严禁外传|嚴禁外傳"),
    re.compile(r"禁止外发|禁止外發"),
    re.compile(r"仅供内部|僅供內部"),
)

_PROTECTED_METADATA_PATTERNS: tuple[re.Pattern[str], ...] = (
    _COPYRIGHT_ONLY_METADATA_PATTERNS + _STRICT_SECRET_METADATA_PATTERNS
)

_ICC_YEAR_SPAN_RE = r"(?:19\d{2}|20\d{2})(?:\s*[-–]\s*(?:19\d{2}|20\d{2}))?"
_ICC_COLOR_SPACE_RE = (
    r"(?:Display\s+P3|DCI-P3|sRGB(?:\s+IEC\s*61966-2[.-]1(?::1999)?)?|"
    r"IEC(?:\s+61966(?:-2-1(?::1999)?)?)?|Rec\.\s*709|BT\.2020|ProPhoto\s+RGB)"
)
_ICC_VENDOR_RE = (
    r"(?:"
    r"Apple(?:\s+Computer,?)?\s+Inc\.|Apple\s+Inc\.|Apple|"
    r"Hewlett-Packard(?:\s+Company)?|HP(?:\s+Inc\.)?|"
    r"International\s+Color\s+Consortium|ICC|"
    r"IEC(?:\s+61966(?:-2-1(?::1999)?)?)?|"
    r"sRGB(?:\s+IEC\s*61966-2[.-]1(?::1999)?)?|"
    r"Adobe(?:\s+Systems(?:\s+Incorporated)?|\s+Inc\.)?|"
    r"Google(?:\s+(?:Inc\.|LLC))?|Android|Skia|"
    r"Microsoft(?:\s+Corp(?:\.|oration)?)?|"
    r"Samsung(?:\s+Electronics(?:\s+Co\.,?\s+Ltd\.)?)?|"
    r"Sony(?:\s+Corp(?:\.|oration)?)?|"
    r"Canon(?:\s+Inc\.)?|"
    r"Nikon(?:\s+Corp(?:\.|oration)?)?|"
    r"Fujifilm(?:\s+Corp(?:\.|oration)?)?|"
    r"Eastman\s+Kodak(?:\s+Company)?|Kodak|"
    r"Leica(?:\s+Camera(?:\s+AG)?)?|"
    r"Marti\s+Maria(?:\s+Saguer)?|Little\s*CMS|LCMS|"
    r"Color\.org|X\.Org(?:\s+Foundation)?|GNOME|Oyranos|Argyll(?:CMS)?|"
    r"Display\s+P3|DCI-P3|Rec\.\s*709|BT\.2020|ProPhoto\s+RGB"
    r")"
)
_STANDARD_ICC_COPYRIGHT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?:copyright(?:\s*(?:©|\(c\))\s*|\s+)|(?:©|\(c\))\s*)"
        rf"(?:{_ICC_YEAR_SPAN_RE}\s*,?\s*)?"
        rf"(?:by\s+)?{_ICC_VENDOR_RE}"
        rf"(?:\s*,?\s*{_ICC_COLOR_SPACE_RE})?"
        rf"(?:\s*,?\s*{_ICC_YEAR_SPAN_RE})?"
        rf"(?:\s*[.,]?\s*all\s+rights\s+reserved)?\.?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ICC_COLOR_SPACE_RE}\s*[,-]?\s*"
        rf"(?:copyright(?:\s*(?:©|\(c\))\s*|\s+)|(?:©|\(c\))\s*)"
        rf"(?:{_ICC_YEAR_SPAN_RE}\s*,?\s*)?"
        rf"(?:by\s+)?{_ICC_VENDOR_RE}"
        rf"(?:\s*,?\s*{_ICC_YEAR_SPAN_RE})?"
        rf"(?:\s*[.,]?\s*all\s+rights\s+reserved)?\.?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:this\s+profile\s+is\s+in\s+(?:the\s+)?)?public\s+domain(?:\s*[.,]\s*use\s+freely)?\.?",
        re.IGNORECASE,
    ),
    re.compile(r"no\s+copyright(?:\s*[.,]\s*use\s+freely)?\.?", re.IGNORECASE),
    re.compile(
        r"cc0(?:\s+1\.0(?:\s+(?:universal|public\s+domain\s+dedication))?)?\.?",
        re.IGNORECASE,
    ),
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


def _contains_protected_keyword(
    text: str,
    patterns: tuple[re.Pattern[str], ...] = _PROTECTED_METADATA_PATTERNS,
) -> bool:
    if not text:
        return False
    return any(pattern.search(text) is not None for pattern in patterns)


_NON_ASCII_PRINTABLE_RE = re.compile(r"[^\x20-\x7e]+")


def _scan_icc_bytes_protected(
    data: bytes,
    patterns: tuple[re.Pattern[str], ...] = _PROTECTED_METADATA_PATTERNS,
) -> bool:
    """Scan raw ICC bytes across UTF-8, Latin-1, and even/odd UTF-16-BE/LE views."""
    if not data:
        return False
    base_views: list[str] = [
        data.decode("utf-8", errors="replace"),
        data.decode("latin-1"),
    ]
    views: list[str] = []
    for view in base_views:
        views.append(view)
        views.append(_NON_ASCII_PRINTABLE_RE.sub(" ", view))
    n = len(data)
    utf16_views: list[str] = []
    if n >= 2:
        even_end = (n // 2) * 2
        even_slice = data[:even_end]
        utf16_views.append(even_slice.decode("utf-16-be", errors="replace"))
        utf16_views.append(even_slice.decode("utf-16-le", errors="replace"))
    if n >= 3:
        odd_end = 1 + ((n - 1) // 2) * 2
        odd_slice = data[1:odd_end]
        utf16_views.append(odd_slice.decode("utf-16-be", errors="replace"))
        utf16_views.append(odd_slice.decode("utf-16-le", errors="replace"))
    for view in utf16_views:
        views.append(view)
        # Replace non-ASCII binary UTF-16 code units with spaces so arbitrary
        # preceding bytes (e.g. U+5800) cannot suppress ASCII \\b word boundaries.
        views.append(_NON_ASCII_PRINTABLE_RE.sub(" ", view))
    return any(_contains_protected_keyword(view, patterns) for view in views)


def _is_standard_icc_copyright(text: str) -> bool:
    """Strictly allowlist known public color-profile copyright notices via fullmatch."""
    if not text or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return False
    norm = " ".join(text.split())
    if not (1 <= len(norm) <= 200):
        return False
    if _contains_protected_keyword(norm, _STRICT_SECRET_METADATA_PATTERNS):
        return False
    return any(pattern.fullmatch(norm) is not None for pattern in _STANDARD_ICC_COPYRIGHT_PATTERNS)


def _validate_icc_cprt_tag(raw: bytes) -> bool:
    """Validate an ICC ``cprt`` tag (v2 ``text`` or v4 ``mluc``) against the strict allowlist."""
    if len(raw) < 8 or raw[4:8] != b"\x00\x00\x00\x00":
        return False
    tag_type = raw[:4]
    if tag_type == b"text":
        body = raw[8:]
        if b"\x00" in body:
            head, tail = body.split(b"\x00", 1)
            if tail.strip(b"\x00"):
                return False
        else:
            head = body
        try:
            decoded = head.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return False
        return _is_standard_icc_copyright(decoded)

    if tag_type == b"mluc":
        if len(raw) < 16:
            return False
        record_count, record_size = struct.unpack(">II", raw[8:16])
        if not (1 <= record_count <= 32) or record_size != 12:
            return False
        rec_table_end = 16 + 12 * record_count
        if rec_table_end > len(raw):
            return False
        covered: list[tuple[int, int]] = []
        for idx in range(record_count):
            entry = raw[16 + idx * 12 : 16 + (idx + 1) * 12]
            _, _, str_len, str_off = struct.unpack(">2s2sII", entry)
            if (
                str_len == 0
                or (str_len % 2) != 0
                or str_off < rec_table_end
                or str_off + str_len > len(raw)
            ):
                return False
            try:
                rec_text = raw[str_off : str_off + str_len].decode("utf-16-be", errors="strict")
            except UnicodeDecodeError:
                return False
            if "\x00" in rec_text:
                r_head, r_tail = rec_text.split("\x00", 1)
                if r_tail.strip("\x00"):
                    return False
                rec_text = r_head
            if not _is_standard_icc_copyright(rec_text):
                return False
            covered.append((str_off, str_off + str_len))

        merged: list[tuple[int, int]] = []
        for start, end in sorted(covered):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        cursor = rec_table_end
        for start, end in merged:
            if cursor < start and raw[cursor:start].strip(b"\x00"):
                return False
            cursor = max(cursor, end)
        if cursor < len(raw) and raw[cursor:].strip(b"\x00"):
            return False
        return True

    return False


def _inspect_icc_payload_protected(payload: bytes) -> bool:
    """Return ``True`` if an ICC profile payload contains any unexempted protected keywords."""
    if len(payload) < 132 or payload[36:40] != b"acsp":
        return _scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)

    profile_size = struct.unpack(">I", payload[0:4])[0]
    if profile_size < 132 or profile_size > len(payload):
        return _scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)

    tag_count = struct.unpack(">I", payload[128:132])[0]
    if tag_count > 256:
        return _scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)

    table_end = 132 + 12 * tag_count
    if table_end > profile_size:
        return _scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)

    tags: list[tuple[bytes, int, int]] = []
    for idx in range(tag_count):
        pos = 132 + idx * 12
        sig, offset, size = struct.unpack(">4sII", payload[pos : pos + 12])
        if size == 0 or offset < table_end or offset + size > profile_size:
            return _scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)
        tags.append((sig, offset, size))

    if _scan_icc_bytes_protected(payload[:table_end], _PROTECTED_METADATA_PATTERNS):
        return True
    if profile_size < len(payload) and _scan_icc_bytes_protected(
        payload[profile_size:], _PROTECTED_METADATA_PATTERNS
    ):
        return True

    exempt_cprt_spans: list[tuple[int, int]] = []
    for sig, offset, size in tags:
        raw = payload[offset : offset + size]
        if sig == b"cprt":
            if _validate_icc_cprt_tag(raw):
                exempt_cprt_spans.append((offset, offset + size))
            elif _scan_icc_bytes_protected(raw, _PROTECTED_METADATA_PATTERNS):
                return True
        elif _scan_icc_bytes_protected(raw, _PROTECTED_METADATA_PATTERNS):
            return True

    merged_exempt: list[tuple[int, int]] = []
    for start, end in sorted(exempt_cprt_spans):
        if merged_exempt and start <= merged_exempt[-1][1]:
            merged_exempt[-1] = (merged_exempt[-1][0], max(merged_exempt[-1][1], end))
        else:
            merged_exempt.append((start, end))

    cursor = table_end
    for start, end in merged_exempt:
        if cursor < start and _scan_icc_bytes_protected(
            payload[cursor:start], _PROTECTED_METADATA_PATTERNS
        ):
            return True
        cursor = max(cursor, end)
    if cursor < profile_size and _scan_icc_bytes_protected(
        payload[cursor:profile_size], _PROTECTED_METADATA_PATTERNS
    ):
        return True
    return False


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

    icc_protected_hit = False

    # 3. Info dictionary (XMP / IPTC / ICC / JPEG comment / WebP / HEIC metadata)
    for info_key, info_val in img.info.items():
        key_str = str(info_key)
        lowered = key_str.lower()
        if lowered in _BENIGN_INFO_KEYS or lowered == "exif":
            continue
        if isinstance(png_text, dict) and key_str in png_text:
            continue
        if lowered == "icc_profile":
            if isinstance(info_val, (bytes, bytearray)) and len(info_val) > 0:
                _add("privacy.metadata.icc", "info:icc_profile", "")
                if _inspect_icc_payload_protected(bytes(info_val)):
                    icc_protected_hit = True
            continue
        decoded = _decode_metadata_value(info_val)
        if lowered in {"xmp", "xml:com.adobe.xmp"}:
            _add("privacy.metadata.xmp", f"info:{key_str}", decoded)
        elif lowered in {"iptc", "photoshop", "app13"}:
            _add("privacy.metadata.iptc", f"info:{key_str}", decoded)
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
    icc_app2_chunks: list[tuple[int, int, bytes]] = []
    icc_app2_raw: list[bytes] = []
    icc_app2_malformed = False
    if isinstance(applist, list):
        for idx, entry in enumerate(applist):
            if not isinstance(entry, tuple) or len(entry) != 2:
                continue
            marker, payload = entry
            if marker == "APP0":
                continue
            if not isinstance(payload, (bytes, bytearray)):
                continue
            raw_payload = bytes(payload)
            if marker == "APP2" and raw_payload.startswith(b"ICC_PROFILE\x00"):
                _add("privacy.metadata.icc", f"jpeg:APP2_icc_{idx}", "")
                icc_app2_raw.append(raw_payload)
                if len(raw_payload) < 14:
                    icc_app2_malformed = True
                else:
                    seq_no = raw_payload[12]
                    total_count = raw_payload[13]
                    if total_count == 0 or seq_no < 1 or seq_no > total_count:
                        icc_app2_malformed = True
                    else:
                        icc_app2_chunks.append((seq_no, total_count, raw_payload[14:]))
                continue
            if marker == "APP2" and b"ICC_PROFILE" in raw_payload:
                _add("privacy.metadata.icc", f"jpeg:APP2_icc_{idx}", "")
                if _scan_icc_bytes_protected(raw_payload, _PROTECTED_METADATA_PATTERNS):
                    icc_protected_hit = True
                continue
            decoded = _decode_metadata_value(raw_payload)
            if marker == "COM":
                _add("privacy.metadata.comment", f"jpeg:COM_{idx}", decoded)
            elif marker == "APP1" and (
                b"ns.adobe.com/xap/" in raw_payload or b"<x:xmpmeta" in raw_payload
            ):
                _add("privacy.metadata.xmp", f"jpeg:APP1_xmp_{idx}", decoded)
            elif marker == "APP13":
                _add("privacy.metadata.iptc", f"jpeg:APP13_{idx}", decoded)
            elif marker != "APP1":
                _add("privacy.metadata.container", f"jpeg:{marker}_{idx}", decoded)

    if icc_app2_raw and not icc_protected_hit:
        if icc_app2_malformed or not icc_app2_chunks:
            if any(
                _scan_icc_bytes_protected(chunk, _PROTECTED_METADATA_PATTERNS)
                for chunk in icc_app2_raw
            ):
                icc_protected_hit = True
        else:
            totals = {total for _, total, _ in icc_app2_chunks}
            seq_map: dict[int, bytes] = {}
            duplicate_seq = False
            for seq_no, _total, chunk_data in icc_app2_chunks:
                if seq_no in seq_map:
                    duplicate_seq = True
                    break
                seq_map[seq_no] = chunk_data
            expected_total = next(iter(totals)) if len(totals) == 1 else -1
            if (
                duplicate_seq
                or len(totals) != 1
                or len(seq_map) != expected_total
                or set(seq_map) != set(range(1, expected_total + 1))
            ):
                if any(
                    _scan_icc_bytes_protected(chunk, _PROTECTED_METADATA_PATTERNS)
                    for chunk in icc_app2_raw
                ):
                    icc_protected_hit = True
            else:
                reassembled_icc = b"".join(seq_map[s] for s in range(1, expected_total + 1))
                if _inspect_icc_payload_protected(reassembled_icc):
                    icc_protected_hit = True

    protected_hit = icc_protected_hit or any(
        _contains_protected_keyword(text) for _, _, text in records
    )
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


_C2PA_JUMBF_UUID = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")
_ISOBMFF_CONTAINER_BOXES = frozenset(
    {
        b"meta",
        b"iprp",
        b"ipco",
        b"moov",
        b"udta",
        b"trak",
        b"mdia",
        b"minf",
        b"stbl",
        b"ipro",
    }
)


def sniff_image_container_format(raw: bytes) -> str:
    """Identify image container format using pure-stdlib header checks.

    Returns one of ``"jpeg"``, ``"png"``, ``"webp"``, ``"isobmff"``, or ``"unknown"``.
    """
    data = bytes(raw)
    n = len(data)
    if n < 8:
        return "unknown"
    if data[:2] == b"\xff\xd8":
        return "jpeg"
    if data[:8] == _PNG_SIGNATURE:
        return "png"
    if n >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if n >= 12 and data[4:8] == b"ftyp":
        box_size = struct.unpack(">I", data[0:4])[0]
        if box_size >= 12:
            return "isobmff"
    return "unknown"


def _sniff_jpeg_jumbf(data: bytes) -> tuple[bool, str]:
    n = len(data)
    pos = 2
    while pos < n:
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0x00:
            continue
        if marker in (0xD9, 0xDA):
            break
        if marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2:
            break
        seg_end = min(pos + seg_len, n)
        if marker == 0xEB:
            payload = data[pos + 2 : seg_end]
            if (
                payload.startswith(b"JP")
                or b"jumb" in payload[:32]
                or b"c2pa" in payload[:64]
                or b"JUMBF" in payload[:64]
            ):
                return True, "jpeg_app11_jumbf"
        if pos + seg_len > n:
            break
        pos += seg_len
    return False, "no_c2pa_marker"


def _sniff_png_c2pa(data: bytes) -> tuple[bool, str]:
    n = len(data)
    pos = 8
    while pos + 8 <= n:
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        if chunk_type == b"caBX":
            return True, "png_cabx_chunk"
        if chunk_type in (b"c2pa", b"jumb"):
            return True, f"png_{chunk_type.decode('ascii').lower()}_chunk"
        next_pos = pos + 12 + length
        if next_pos <= pos or next_pos > n:
            break
        if chunk_type == b"IEND":
            break
        pos = next_pos
    return False, "no_c2pa_marker"


def _sniff_webp_c2pa(data: bytes) -> tuple[bool, str]:
    n = len(data)
    pos = 12
    while pos + 8 <= n:
        fourcc = data[pos : pos + 4]
        chunk_size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        if fourcc in (b"C2PA", b"c2pa"):
            return True, "webp_c2pa_chunk"
        if fourcc in (b"JUMB", b"jumb"):
            return True, "webp_jumb_chunk"
        padded = chunk_size + (chunk_size & 1)
        next_pos = pos + 8 + padded
        if next_pos <= pos or next_pos > n:
            break
        pos = next_pos
    return False, "no_c2pa_marker"


def _sniff_isobmff_boxes(data: bytes, start: int, end: int, depth: int = 0) -> tuple[bool, str]:
    if depth > 8:
        return False, "no_c2pa_marker"
    pos = start
    while pos + 8 <= end:
        size32, box_type = struct.unpack(">I4s", data[pos : pos + 8])
        header_len = 8
        if size32 == 1:
            if pos + 16 > end:
                break
            box_size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            header_len = 16
        elif size32 == 0:
            box_size = end - pos
        else:
            box_size = size32
        if box_size < header_len or pos + box_size > end:
            break
        if box_type in (b"jumb", b"c2pa"):
            return True, f"isobmff_{box_type.decode('ascii')}_box"
        if box_type == b"uuid" and box_size >= header_len + 16:
            if data[pos + header_len : pos + header_len + 16] == _C2PA_JUMBF_UUID:
                return True, "isobmff_jumb_uuid_box"
        if box_type in _ISOBMFF_CONTAINER_BOXES:
            child_start = pos + header_len
            box_end = pos + box_size
            if box_type == b"meta" and child_start + 12 <= box_end:
                # ISO 14496-12 meta is a FullBox (+4 version/flags); verify child header fits.
                cand_size = struct.unpack(">I", data[child_start + 4 : child_start + 8])[0]
                if 8 <= cand_size <= (box_end - (child_start + 4)):
                    found, detail = _sniff_isobmff_boxes(
                        data, child_start + 4, box_end, depth + 1
                    )
                    if found:
                        return True, detail
            found, detail = _sniff_isobmff_boxes(data, child_start, box_end, depth + 1)
            if found:
                return True, detail
        pos += box_size
    return False, "no_c2pa_marker"


def detect_c2pa_or_jumbf_marker(raw: bytes) -> tuple[bool, str]:
    """Read-only stdlib binary container sniffer for C2PA / JUMBF markers.

    Detects JPEG ``APP11`` (``0xFF 0xEB``) JUMBF segments, PNG ``caBX``/``c2pa``/
    ``jumb`` chunks, WebP ``C2PA``/``JUMB`` RIFF chunks, and ISOBMFF/HEIF/AVIF
    ``jumb``/``c2pa``/C2PA-UUID boxes.
    """
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise TypeError("raw must be a bytes-like object")
    data = bytes(raw)
    if not data:
        return False, "empty"
    fmt = sniff_image_container_format(data)
    if fmt == "jpeg":
        return _sniff_jpeg_jumbf(data)
    if fmt == "png":
        return _sniff_png_c2pa(data)
    if fmt == "webp":
        return _sniff_webp_c2pa(data)
    if fmt == "isobmff":
        return _sniff_isobmff_boxes(data, 0, len(data))
    return False, "unknown_container"
