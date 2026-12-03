"""Unit tests for Phase 15 Track 1B image metadata inspection and stripping."""

from __future__ import annotations

import hashlib
import io
import struct
from pathlib import Path

from PIL import ExifTags, Image, PngImagePlugin

from video_scribe.privacy.metadata import (
    inspect_image_metadata,
    strip_image_metadata,
    verify_image_metadata_clean,
)
from video_scribe.schemas.privacy import MarkCategory, ReasonCode, SourceRef


def _source(source_id: str = "src_001") -> SourceRef:
    return SourceRef(job_id="job_meta_01", source_id=source_id, frame_id="f_0001")


def test_inspect_jpeg_exif_gps_thumbnail_and_protected_keyword(tmp_path: Path) -> None:
    img = Image.new("RGB", (120, 80), (240, 240, 240))
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"  # Make
    exif[0x0110] = "Model-X99"  # Model
    exif[0x0131] = "PrivateEditor 2.0"  # Software
    exif[0x0132] = "2026:12:03 10:00:00"  # DateTime
    exif[0x013B] = "Alice SecretAuthor"  # Artist
    exif[0x8298] = "Acme Corp"  # Copyright
    exif.get_ifd(ExifTags.IFD.GPSInfo)[2] = (37.0, 46.0, 12.0)
    exif.get_ifd(ExifTags.IFD.Exif)[0x9286] = b"ASCII\x00\x00\x00Internal Confidential Note"

    jpeg_path = tmp_path / "photo_with_exif.jpg"
    img.save(jpeg_path, format="JPEG", exif=exif.tobytes(), quality=90)
    before_sha = hashlib.sha256(jpeg_path.read_bytes()).hexdigest()

    findings = inspect_image_metadata(jpeg_path, source=_source())
    after_sha = hashlib.sha256(jpeg_path.read_bytes()).hexdigest()
    assert after_sha == before_sha  # PR-001: read-only

    categories = {f.category for f in findings}
    detectors = {f.detector_id for f in findings}
    assert MarkCategory.IMG_METADATA in categories
    assert MarkCategory.PROTECTED in categories
    assert "privacy.metadata.exif" in detectors
    assert any(
        f.category == MarkCategory.PROTECTED and f.policy_reason == ReasonCode.PROTECTED_MARK
        for f in findings
    )

    # Zero plaintext secret leakage into PrivacyFinding
    serialized = " ".join(f.model_dump_json() for f in findings)
    for secret in ("SecretCam", "Model-X99", "SecretAuthor", "Acme Corp", "Confidential"):
        assert secret not in serialized

    # Verify real EXIF IFD1 embedded thumbnail detection
    thumb_img = Image.new("RGB", (16, 16), (255, 0, 0))
    tb = io.BytesIO()
    thumb_img.save(tb, format="JPEG")
    thumb_bytes = tb.getvalue()
    ifd0 = struct.pack("<HHHI4sI", 1, 0x010F, 2, 4, b"Cam\x00", 26)
    ifd1 = struct.pack("<HHHIIHHIII", 2, 0x0201, 4, 1, 56, 0x0202, 4, 1, len(thumb_bytes), 0)
    thumb_exif = b"Exif\x00\x00II*\x00\x08\x00\x00\x00" + ifd0 + ifd1 + thumb_bytes
    thumb_buf = io.BytesIO()
    img.save(thumb_buf, format="JPEG", exif=thumb_exif)
    thumb_findings = inspect_image_metadata(thumb_buf.getvalue(), source=_source("src_thumb"))
    assert "privacy.metadata.thumbnail" in {f.detector_id for f in thumb_findings}


def test_inspect_png_text_chunks_xmp_and_icc(tmp_path: Path) -> None:
    img = Image.new("RGB", (64, 64), (200, 210, 220))
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Author", "Bob Canary")
    pnginfo.add_text("Description", "机密文档截图 - 版权所有")
    pnginfo.add_itxt("XML:com.adobe.xmp", "<x:xmpmeta>DRM protected</x:xmpmeta>")
    icc_fake = b"FakeICCProfileMonitorName12345"

    png_path = tmp_path / "meta.png"
    img.save(png_path, format="PNG", pnginfo=pnginfo, icc_profile=icc_fake)

    findings = inspect_image_metadata(png_path, source=_source("src_png"))
    detectors = {f.detector_id for f in findings}
    assert "privacy.metadata.png_text" in detectors
    assert "privacy.metadata.xmp" in detectors
    assert "privacy.metadata.icc" in detectors
    assert any(
        f.category == MarkCategory.PROTECTED and f.policy_reason == ReasonCode.PROTECTED_MARK
        for f in findings
    )

    serialized = " ".join(f.model_dump_json() for f in findings)
    assert "Bob Canary" not in serialized
    assert "机密文档截图" not in serialized


def test_inspect_webp_metadata_bytes() -> None:
    img = Image.new("RGB", (48, 48), (120, 130, 140))
    exif = Image.Exif()
    exif[0x010F] = "WebPCam"
    buf = io.BytesIO()
    img.save(buf, format="WEBP", exif=exif.tobytes(), xmp=b"<x:xmpmeta>Top Secret</x:xmpmeta>")

    findings = inspect_image_metadata(
        buf.getvalue(),
        source=_source("src_webp"),
        original_filename="capture.webp",
    )
    assert any(f.category == MarkCategory.IMG_METADATA for f in findings)
    assert any(
        f.category == MarkCategory.PROTECTED and f.policy_reason == ReasonCode.PROTECTED_MARK
        for f in findings
    )


def test_strip_image_metadata_all_formats_clean() -> None:
    src = Image.new("RGBA", (80, 60), (25, 140, 210, 200))
    exif = Image.Exif()
    exif[0x010F] = "Canon"
    exif[0x013B] = "SensitiveOwner"
    src.info["exif"] = exif.tobytes()
    src.info["icc_profile"] = b"MonitorICC"
    src.info["xmp"] = b"<x:xmpmeta>secret</x:xmpmeta>"

    for fmt in ("PNG", "JPEG", "WEBP"):
        stripped = strip_image_metadata(src, image_format=fmt, quality=90)
        residual = verify_image_metadata_clean(stripped)
        assert residual == [], f"Format {fmt} had residual metadata: {residual}"
        assert inspect_image_metadata(stripped, source=_source(f"clean_{fmt}")) == []
