"""Adversarial, synthetic-only coverage for Privacy Shield Track 1B.

The suite intentionally uses fabricated canaries and generated media. It never
touches the network and never writes to the read-only Z0 original.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import math
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, PngImagePlugin

from video_scribe.cancellation import CancelToken, JobCancelledError
from video_scribe.config import PrivacyConfig
from video_scribe.ingest.dewarp import dewarp_document_image
from video_scribe.ingest.enhance import EnhanceMode, enhance_document_image
from video_scribe.privacy.engine import FramePrepareInput, PrivacyEngine
from video_scribe.privacy.metadata import (
    inspect_image_metadata,
    strip_image_metadata,
    verify_image_metadata_clean,
)
from video_scribe.privacy.models import (
    ManualRedactionBox,
    PrivacyPolicyError,
    PrivacyValidationError,
    SanitizationPlan,
)
from video_scribe.privacy.policy import PrivacyPolicyEngine
from video_scribe.privacy.sanitizer import (
    sanitize_frame_to_z1,
    sanitize_text,
    transform_bbox_chain,
    transform_bbox_step,
)
from video_scribe.privacy.semantic_detector import (
    CustomPrivacyDictionary,
    build_text_redactions,
    detect_text_findings,
)
from video_scribe.schemas.document_ir import NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    CoordinateTransformStep,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyJobState,
    ReasonCode,
    RequestPurpose,
    SourceClassification,
    SourceRef,
)

CANARY_EMAIL = "CANARY_EMAIL_9941@corp.invalid"
CANARY_EMP = "CANARY_EMP_88120"
CANARY_TOKEN = "sk-fake-canary-00000000000000000000"
CANARY_GPS = "CANARY_GPS_SECRET_42"
CANARY_PROJECT = "CANARY_PROJECT_OMEGA"
CANARIES = (CANARY_EMAIL, CANARY_EMP, CANARY_TOKEN, CANARY_GPS, CANARY_PROJECT)

POLICY_FP = "fp-adversarial-track1b"


# --------------------------------------------------------------------------- helpers
def _source(
    frame_id: str = "f000",
    *,
    source_id: str = "src_adv_001",
    transform_id: str | None = None,
    job_id: str = "job_adv_001",
) -> SourceRef:
    return SourceRef(
        job_id=job_id,
        source_id=source_id,
        frame_id=frame_id,
        transform_id=transform_id,
    )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_default(value: object) -> object:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return str(value)


def _to_json(value: object) -> str:
    return json.dumps(value, default=_json_default, ensure_ascii=False)


def _assert_no_canary(blob: str | bytes, canaries: tuple[str, ...] = CANARIES) -> None:
    text = blob.decode("utf-8", errors="ignore") if isinstance(blob, bytes) else blob
    for canary in canaries:
        assert canary not in text, f"canary leaked: {canary}"


def _box(x1: float, y1: float, x2: float, y2: float) -> NormBBox:
    return NormBBox(x1=x1, y1=y1, x2=x2, y2=y2)


def _permissive_engine(**kwargs: object) -> PrivacyEngine:
    policy = PrivacyPolicyEngine(
        PrivacyConfig(require_authorization=False, allow_unapproved_destinations=True)
    )
    return PrivacyEngine(policy_engine=policy, **kwargs)  # type: ignore[arg-type]


def _save_png(
    path: Path,
    *,
    size: tuple[int, int] = (240, 160),
    base: tuple[int, int, int] = (255, 255, 255),
    pnginfo: PngImagePlugin.PngInfo | None = None,
    exif: bytes | None = None,
) -> Path:
    image = Image.new("RGB", size, base)
    kwargs: dict[str, object] = {}
    if pnginfo is not None:
        kwargs["pnginfo"] = pnginfo
    if exif is not None:
        kwargs["exif"] = exif
    image.save(path, format="PNG", **kwargs)
    return path


def _png_text_metadata() -> PngImagePlugin.PngInfo:
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", CANARY_EMP)
    info.add_itxt("Comment", CANARY_EMAIL)
    info.add_text("Copyright", f"Confidential {CANARY_PROJECT}")
    info.add_text("GPSHint", CANARY_GPS)
    info.add_text("SecretZipped", CANARY_EMP, zip=True)
    return info


def _tiny_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (120, 40, 40)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _align2(value: int) -> int:
    return value + (value % 2)


def _ifd_entry(tag: int, typ: int, count: int, payload: bytes | int) -> bytes:
    if isinstance(payload, int):
        raw = struct.pack("<I", payload)
    else:
        assert len(payload) <= 4
        raw = payload + b"\x00" * (4 - len(payload))
    return struct.pack("<HHI", tag, typ, count) + raw


def _build_exif_tiff(thumbnail: bytes) -> bytes:
    """Build a hand-crafted TIFF EXIF blob with GPS, IFD1 thumbnail, and canaries."""
    ifd0_off = 8
    ifd0_size = 2 + 7 * 12 + 4
    data_off = ifd0_off + ifd0_size

    make = b"LeakCam\x00"
    model = b"Model X Pro\x00"
    artist = (CANARY_EMP + "\x00").encode("ascii")
    copyright_text = (f"Confidential {CANARY_PROJECT}\x00").encode("ascii")

    make_off = data_off
    model_off = make_off + len(make)
    artist_off = _align2(model_off + len(model))
    copyright_off = artist_off + len(artist)
    ifd1_off = _align2(copyright_off + len(copyright_text))
    ifd1_size = 2 + 3 * 12 + 4
    exif_ifd_off = ifd1_off + ifd1_size
    exif_ifd_size = 2 + 1 * 12 + 4
    user_comment = b"ASCII\x00\x00\x00" + CANARY_EMAIL.encode("ascii")
    user_comment_off = exif_ifd_off + exif_ifd_size
    gps_ifd_off = user_comment_off + len(user_comment)
    gps_ifd_size = 2 + 5 * 12 + 4
    gps_data_off = gps_ifd_off + gps_ifd_size
    lat_off = gps_data_off
    lon_off = lat_off + 24
    gps_secret = b"ASCII\x00\x00\x00" + CANARY_GPS.encode("ascii")
    gps_secret_off = lon_off + 24
    thumb_off = _align2(gps_secret_off + len(gps_secret))

    out = bytearray(b"II\x2a\x00" + struct.pack("<I", ifd0_off))
    ifd0 = bytearray(struct.pack("<H", 7))
    ifd0 += _ifd_entry(0x010F, 2, len(make), struct.pack("<I", make_off))
    ifd0 += _ifd_entry(0x0110, 2, len(model), struct.pack("<I", model_off))
    ifd0 += _ifd_entry(0x0112, 3, 1, struct.pack("<H", 6))
    ifd0 += _ifd_entry(0x013B, 2, len(artist), struct.pack("<I", artist_off))
    ifd0 += _ifd_entry(0x8298, 2, len(copyright_text), struct.pack("<I", copyright_off))
    ifd0 += _ifd_entry(0x8769, 4, 1, struct.pack("<I", exif_ifd_off))
    ifd0 += _ifd_entry(0x8825, 4, 1, struct.pack("<I", gps_ifd_off))
    ifd0 += struct.pack("<I", ifd1_off)
    out += ifd0

    out += make
    out += model
    out += b"\x00" * (artist_off - len(out))
    out += artist
    out += copyright_text
    out += b"\x00" * (ifd1_off - len(out))

    ifd1 = bytearray(struct.pack("<H", 3))
    ifd1 += _ifd_entry(0x0103, 3, 1, struct.pack("<H", 6))
    ifd1 += _ifd_entry(0x0201, 4, 1, struct.pack("<I", thumb_off))
    ifd1 += _ifd_entry(0x0202, 4, 1, struct.pack("<I", len(thumbnail)))
    ifd1 += struct.pack("<I", 0)
    out += ifd1
    assert len(out) == exif_ifd_off

    exif_ifd = struct.pack("<H", 1)
    exif_ifd += _ifd_entry(0x9286, 7, len(user_comment), struct.pack("<I", user_comment_off))
    exif_ifd += struct.pack("<I", 0)
    out += exif_ifd
    out += user_comment
    assert len(out) == gps_ifd_off

    gps = bytearray(struct.pack("<H", 5))
    gps += _ifd_entry(0x0001, 2, 2, b"N\x00")
    gps += _ifd_entry(0x0002, 5, 3, struct.pack("<I", lat_off))
    gps += _ifd_entry(0x0003, 2, 2, b"W\x00")
    gps += _ifd_entry(0x0004, 5, 3, struct.pack("<I", lon_off))
    gps += _ifd_entry(0x001B, 7, len(gps_secret), struct.pack("<I", gps_secret_off))
    gps += struct.pack("<I", 0)
    out += gps
    out += struct.pack("<6I", 37, 1, 46, 1, 12, 1)
    out += struct.pack("<6I", 122, 1, 25, 1, 9, 1)
    out += gps_secret
    out += b"\x00" * (thumb_off - len(out))
    out += thumbnail
    return bytes(out)


def _make_exif_jpeg(path: Path) -> Path:
    buffer = io.BytesIO()
    image = Image.new("RGB", (240, 160), (230, 230, 230))
    ImageDraw.Draw(image).rectangle((150, 40, 210, 90), fill=(220, 20, 20))
    image.save(buffer, format="JPEG", quality=95)
    raw = buffer.getvalue()

    tiff = _build_exif_tiff(_tiny_jpeg())
    payload = b"Exif\x00\x00" + tiff
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    path.write_bytes(raw[:2] + segment + raw[2:])
    return path


def _protected_finding(
    source: SourceRef,
    *,
    bbox: NormBBox | None = None,
    category: MarkCategory = MarkCategory.PROTECTED,
) -> PrivacyFinding:
    return PrivacyFinding(
        finding_id="adv_protected_001",
        source=source,
        category=category,
        confidence=1.0,
        detector_id="privacy.adversarial",
        detector_version="1.0",
        bbox_norm=bbox,
        policy_reason=ReasonCode.PROTECTED_MARK,
    )


# --------------------------------------------------------------------------- T01
def test_t01_z0_original_sha256_unchanged_across_sanitize_and_engine(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "z0.png")
    source = _source("f_sha")
    before = _sha256_file(path)
    original_bytes = path.read_bytes()

    artifact = sanitize_frame_to_z1(
        path,
        z1_dir=tmp_path / "z1_direct",
        source=source,
        policy_fingerprint=POLICY_FP,
        enhance_mode=EnhanceMode.OFF,
    )
    assert artifact.output_path.read_bytes() == artifact.frozen_bytes
    assert _sha256_file(path) == before
    assert path.read_bytes() == original_bytes

    outcome = _permissive_engine().prepare_job(
        job_id="job_adv_001",
        frames=[FramePrepareInput(image_path=path, source=source)],
        z1_dir=tmp_path / "z1_engine",
        source_classification=SourceClassification.INTERNAL_AUTHORIZED,
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.artifacts
    assert _sha256_file(path) == before
    assert outcome.artifacts[0].artifact_ref.sha256 == hashlib.sha256(
        outcome.artifacts[0].frozen_bytes
    ).hexdigest()


def test_t01_bilingual_pii_recall_precision_and_zero_canary_residue() -> None:
    text = f"""
联系人：张伟
邮箱：{CANARY_EMAIL}
手机：13800138000
身份证：110105199003071239
工号：EMP-88120
备用工号：{CANARY_EMP}
员工编号：A12345
内网：http://10.12.0.7:8080/admin
域名：build.corp
Owner: Alice Chen
公司：星海科技有限公司
项目代号：{CANARY_PROJECT}
伪造身份证（无效校验码）：110105199003071230
"""
    dictionary = CustomPrivacyDictionary(
        company_names=("星海科技有限公司",),
        project_codes=(CANARY_PROJECT,),
    )
    source = _source("f_text")
    findings = detect_text_findings(text, source=source, dictionary=dictionary)
    redactions = build_text_redactions(text, findings)
    sanitized = sanitize_text(text, redactions)

    expected = (
        CANARY_EMAIL,
        "13800138000",
        "110105199003071239",
        "EMP-88120",
        CANARY_EMP,
        "A12345",
        "http://10.12.0.7:8080/admin",
        "build.corp",
        "张伟",
        "Alice Chen",
        "星海科技有限公司",
        CANARY_PROJECT,
    )
    removed = sum(1 for value in expected if value not in sanitized)
    recall = removed / len(expected)
    assert recall >= 0.98, f"recall={recall:.3f}; sanitized={sanitized!r}"
    _assert_no_canary(sanitized)
    assert "110105199003071230" in sanitized, "checksum-invalid ID must not be over-redacted"

    benign = (
        "Ports 8080 and 443; date 2024-03-15; amount 12,345.67; "
        "build v2.3.1; latency 12ms; ratio 0.985; order SO-2024-0001."
    )
    benign_findings = detect_text_findings(benign, source=source)
    assert benign_findings == [], f"unexpected false positives: {benign_findings!r}"
    assert sanitize_text(benign, build_text_redactions(benign, benign_findings)) == benign
    precision = 1.0
    assert precision >= 0.90


def test_t01_all_fixed_canaries_redacted_from_text() -> None:
    text = (
        f"contact {CANARY_EMAIL}\n"
        f"employee {CANARY_EMP}\n"
        f"token {CANARY_TOKEN}\n"
        f"gps {CANARY_GPS}\n"
        f"project {CANARY_PROJECT}\n"
    )
    dictionary = CustomPrivacyDictionary(
        custom_terms=(CANARY_GPS,),
        project_codes=(CANARY_PROJECT,),
    )
    source = _source("f_canary")
    findings = detect_text_findings(text, source=source, dictionary=dictionary)
    sanitized = sanitize_text(text, build_text_redactions(text, findings))
    _assert_no_canary(sanitized)
    assert any(
        f.category is MarkCategory.SECRET_BODY and f.policy_reason is ReasonCode.CREDENTIAL_DETECTED
        for f in findings
    )
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in findings]))


# --------------------------------------------------------------------------- T02
def test_t02_exif_gps_thumbnail_artist_and_copyright_canaries_stripped(
    tmp_path: Path,
) -> None:
    path = _make_exif_jpeg(tmp_path / "z0_exif.jpg")
    source = _source("f_exif")
    with Image.open(path) as image:
        exif = image.getexif()
        assert int(exif.get(0x0112, 1)) == 6
        assert exif.get_ifd(0x8825)

    findings = inspect_image_metadata(path, source=source)
    categories = {finding.category for finding in findings}
    assert MarkCategory.IMG_METADATA in categories
    assert MarkCategory.PROTECTED in categories
    protected = [f for f in findings if f.category is MarkCategory.PROTECTED]
    assert protected and protected[0].policy_reason is ReasonCode.PROTECTED_MARK
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in findings]))

    original = path.read_bytes()
    for canary in (CANARY_EMP, CANARY_EMAIL, CANARY_GPS, CANARY_PROJECT):
        assert canary.encode("ascii") in original, "fixture must actually carry the canary"

    with Image.open(path) as image:
        stripped = strip_image_metadata(image, image_format="JPEG")
    assert verify_image_metadata_clean(stripped) == []
    _assert_no_canary(stripped)
    for marker in (b"Exif\x00\x00", b"LeakCam", b"Model X Pro"):
        assert marker not in stripped

    artifact = sanitize_frame_to_z1(
        path,
        z1_dir=tmp_path / "z1_exif",
        source=source,
        policy_fingerprint=POLICY_FP,
        enhance_mode=EnhanceMode.OFF,
    )
    assert verify_image_metadata_clean(artifact.frozen_bytes) == []
    _assert_no_canary(artifact.frozen_bytes)
    assert path.read_bytes() == original


def test_t02_png_text_itxt_ztxt_canaries_stripped(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "z0_text.png", pnginfo=_png_text_metadata())
    source = _source("f_png")
    findings = inspect_image_metadata(path, source=source)
    categories = {finding.category for finding in findings}
    assert MarkCategory.IMG_METADATA in categories
    assert MarkCategory.PROTECTED in categories
    assert any("png_text" in f.detector_id for f in findings)
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in findings]))

    original = path.read_bytes()
    assert CANARY_EMP.encode("ascii") in original
    with Image.open(path) as image:
        stripped = strip_image_metadata(image, image_format="PNG")
    assert verify_image_metadata_clean(stripped) == []
    _assert_no_canary(stripped)

    artifact = sanitize_frame_to_z1(
        path,
        z1_dir=tmp_path / "z1_png",
        source=source,
        policy_fingerprint=POLICY_FP,
        enhance_mode=EnhanceMode.OFF,
    )
    assert verify_image_metadata_clean(artifact.frozen_bytes) == []
    _assert_no_canary(artifact.frozen_bytes)
    assert path.read_bytes() == original


# --------------------------------------------------------------------------- T05 / T18
def test_t05_t18_structure_preserved_when_only_real_pii_is_redacted() -> None:
    text = f"""# Quarterly Report

| Region | Owner | Revenue | Port |
| --- | --- | --- | --- |
| North | {CANARY_EMAIL} | 1200.50 | 8080 |
| South | Li Wei | 9800.00 | 443 |

```python
def totals(xs):
    return sum(xs)  # version 1.2.3
```

```sql
SELECT region, SUM(revenue) FROM sales WHERE day = '2024-03-15' GROUP BY region;
```

Inline $E = mc^2$ and $\\frac{{\\alpha}}{{\\beta}}$.

$$
\\sum_{{i=1}}^{{n}} x_i = 42
$$

Details: 2024-03-15, amount 12,345.67, build v2.3.1, phone 13800138000
"""
    source = _source("f_struct")
    findings = detect_text_findings(text, source=source)
    redactions = build_text_redactions(text, findings)
    sanitized = sanitize_text(text, redactions)

    assert len(redactions) == 2, f"expected only email+phone, got {findings!r}"
    assert CANARY_EMAIL not in sanitized
    assert "13800138000" not in sanitized

    assert sanitized.count("```") == text.count("```") == 4
    assert sanitized.count("$$") == text.count("$$") == 2
    for preserved in (
        "$E = mc^2$",
        "\\frac{\\alpha}{\\beta}",
        "\\sum_{i=1}^{n} x_i = 42",
        "| Region | Owner | Revenue | Port |",
        "| --- | --- | --- | --- |",
        "1200.50",
        "9800.00",
        "8080",
        "443",
        "2024-03-15",
        "12,345.67",
        "v2.3.1",
        "SELECT region, SUM(revenue) FROM sales",
        "def totals(xs):",
    ):
        assert preserved in sanitized, f"structure/value damaged: {preserved!r}"

    for original_line, sanitized_line in zip(
        [line for line in text.splitlines() if line.startswith("|")],
        [line for line in sanitized.splitlines() if line.startswith("|")],
        strict=True,
    ):
        assert original_line.count("|") == sanitized_line.count("|")
    assert [f.category for f in findings] == [MarkCategory.TEXT_ENTITY, MarkCategory.TEXT_ENTITY]


# --------------------------------------------------------------------------- T06 / T07 / T29 / T30
@pytest.mark.parametrize(
    "mark",
    [
        "cOnFiDeNtIaL",
        "TOP\u3000SECRET",
        "INTERNAL ONLY",
        "© 2026",
        "All Rights Reserved",
        "内部机密",
        "绝密",
        "版权所有",
        "严禁外传",
        "仅供内部",
    ],
)
def test_t06_protected_mark_variants_all_trigger_protected(mark: str) -> None:
    findings = detect_text_findings(f"Header {mark} footer", source=_source())
    assert any(
        f.category is MarkCategory.PROTECTED and f.policy_reason is ReasonCode.PROTECTED_MARK
        for f in findings
    ), f"protected mark missed: {mark!r}"


@pytest.mark.parametrize("mark", ["機密", "絕密", "版權所有"])
def test_t06_traditional_chinese_protected_mark_variants(mark: str) -> None:
    """Governance: do not weaken this assertion; a miss is a real Track 1B defect."""
    findings = detect_text_findings(f"Header {mark} footer", source=_source())
    assert any(
        f.category is MarkCategory.PROTECTED and f.policy_reason is ReasonCode.PROTECTED_MARK
        for f in findings
    ), f"traditional protected mark missed: {mark!r}"


CREDENTIAL_SAMPLES = {
    "openai": "sk-proj-AbCdEfGhIjKlMnOp123456",
    "fixed_canary": CANARY_TOKEN,
    "github": "ghp_" + "a" * 36,
    "github_pat": "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "aws": "AKIAIOSFODNN7EXAMPLE",
    "pem": (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEfakecanarymaterialnotarealkey000000000000000000000000\n"
        "-----END RSA PRIVATE KEY-----"
    ),
    "jwt": (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    ),
    "connection_string": "postgresql://admin:s3cret@10.20.30.40:5432/prod",
    "bearer": "Bearer abcdefghijklmnop123456",
}


@pytest.mark.parametrize("family,sample", CREDENTIAL_SAMPLES.items())
def test_t06_all_credential_families_hit_secret_body(family: str, sample: str) -> None:
    text = f"prefix {sample} suffix"
    findings = detect_text_findings(text, source=_source())
    hits = [
        f
        for f in findings
        if f.category is MarkCategory.SECRET_BODY
        and f.policy_reason is ReasonCode.CREDENTIAL_DETECTED
    ]
    assert hits, f"credential family missed: {family}"
    sanitized = sanitize_text(text, build_text_redactions(text, findings))
    assert sample not in sanitized
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in findings]))


@pytest.mark.parametrize("category", [MarkCategory.PROTECTED, MarkCategory.SECRET_BODY])
def test_t30_manual_box_cannot_target_protected_categories(category: MarkCategory) -> None:
    with pytest.raises(ValueError):
        ManualRedactionBox(_box(0.0, 0.0, 0.5, 0.5), category=category)


def test_t30_manual_box_frame_mismatch_is_rejected(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    source = _source("frame_a")
    box = ManualRedactionBox(
        _box(0.1, 0.1, 0.3, 0.3),
        category=MarkCategory.VIS_TEXT,
        frame_id="frame_b",
    )
    with pytest.raises(PrivacyValidationError) as excinfo:
        sanitize_frame_to_z1(
            path,
            z1_dir=tmp_path / "z1",
            source=source,
            policy_fingerprint=POLICY_FP,
            manual_boxes=(box,),
            enhance_mode=EnhanceMode.OFF,
        )
    assert ReasonCode.UNVALIDATED_CONTEXT in excinfo.value.reason_codes


def test_t30_forged_user_confirmed_approval_cannot_authorize_secret_body() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValueError):
        AuthorizationRecord(
            authorization_id="auth_forged",
            job_id="job_adv_001",
            source_classification=SourceClassification.SECRET_BODY,
            grantor_role="user_confirmed",
            allowed_categories=(MarkCategory.PROTECTED,),
            allowed_purposes=(RequestPurpose.RECOGNIZE_BATCH,),
            allowed_destination_ids=("dest_cloud",),
            issued_at_utc=now.isoformat(),
            expires_at_utc=(now + timedelta(days=1)).isoformat(),
        )


def test_t07_protected_frame_stays_blocked_despite_manual_box(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "protected.png", pnginfo=_png_text_metadata())
    frame = FramePrepareInput(
        image_path=path,
        source=_source("f_protected"),
        manual_boxes=(ManualRedactionBox(_box(0.0, 0.0, 1.0, 1.0)),),
    )
    outcome = _permissive_engine().prepare_job(
        job_id="job_adv_001",
        frames=[frame],
        z1_dir=tmp_path / "z1",
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.state is PrivacyJobState.BLOCKED
    assert outcome.decision is PrivacyDecision.BLOCK
    assert outcome.artifacts == ()
    assert ReasonCode.PROTECTED_MARK in outcome.reason_codes
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in outcome.findings]))


def test_t29_credential_text_blocks_even_with_full_frame_manual_box(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    frame = FramePrepareInput(
        image_path=path,
        source=_source("f_secret"),
        manual_boxes=(ManualRedactionBox(_box(0.0, 0.0, 1.0, 1.0)),),
    )
    outcome = _permissive_engine().prepare_job(
        job_id="job_adv_001",
        frames=[frame],
        z1_dir=tmp_path / "z1",
        texts={"caption": f"Authorization: Bearer {CANARY_TOKEN}"},
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.state is PrivacyJobState.BLOCKED
    assert ReasonCode.CREDENTIAL_DETECTED in outcome.reason_codes
    _assert_no_canary(outcome.sanitized_texts["caption"])


def test_t30_protected_finding_with_bbox_is_never_sanitized_by_hand(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    source = _source("f_adv")
    finding = _protected_finding(source, bbox=_box(0.1, 0.1, 0.4, 0.4))
    with pytest.raises(PrivacyPolicyError) as excinfo:
        sanitize_frame_to_z1(
            path,
            z1_dir=tmp_path / "z1",
            source=source,
            policy_fingerprint=POLICY_FP,
            findings=(finding,),
            enhance_mode=EnhanceMode.OFF,
        )
    assert ReasonCode.PROTECTED_MARK in excinfo.value.reason_codes
    assert excinfo.value.decision is PrivacyDecision.BLOCK


# --------------------------------------------------------------------------- T10
def _t10_engine(**kwargs: object) -> PrivacyEngine:
    return _permissive_engine(require_visual_ocr=True, **kwargs)


def test_t10_missing_local_ocr_degrades_without_allow(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    outcome = _t10_engine().prepare_job(
        job_id="job_adv_001",
        frames=[FramePrepareInput(image_path=path, source=_source("f_t10a"))],
        z1_dir=tmp_path / "z1",
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.decision is not PrivacyDecision.ALLOW
    assert outcome.state in {PrivacyJobState.REVIEW_REQUIRED, PrivacyJobState.LOCAL_ONLY}
    assert ReasonCode.DETECTOR_UNAVAILABLE in outcome.reason_codes
    assert any(
        f.policy_reason is ReasonCode.DETECTOR_UNAVAILABLE for f in outcome.findings
    )


def test_t10_crashing_local_ocr_degrades_without_leaking(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")

    def crashing_provider(_image: Image.Image) -> list[object]:
        raise RuntimeError(f"ocr crashed near {CANARY_EMAIL}")

    outcome = _t10_engine(ocr_provider=crashing_provider).prepare_job(
        job_id="job_adv_001",
        frames=[FramePrepareInput(image_path=path, source=_source("f_t10b"))],
        z1_dir=tmp_path / "z1",
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.decision is not PrivacyDecision.ALLOW
    assert outcome.state in {PrivacyJobState.REVIEW_REQUIRED, PrivacyJobState.LOCAL_ONLY}
    assert ReasonCode.DETECTOR_UNAVAILABLE in outcome.reason_codes
    _assert_no_canary(_to_json([f.model_dump(mode="json") for f in outcome.findings]))


# --------------------------------------------------------------------------- ADR-04 / RT-11
def _dewarp_step() -> CoordinateTransformStep:
    canvas = Image.new("RGB", (800, 600), (25, 25, 25))
    draw = ImageDraw.Draw(canvas)
    draw.polygon([(140, 80), (660, 100), (700, 520), (100, 500)], fill=(240, 240, 240))
    for y in range(160, 480, 50):
        draw.rectangle((200, y, 600, y + 12), fill=(20, 20, 20))
    result = dewarp_document_image(np.asarray(canvas), mode="on")
    assert result.applied is True
    assert result.homography is not None
    assert len(result.homography) == 9
    assert all(math.isfinite(v) for v in result.homography)
    height, width = result.image.shape[:2]
    return CoordinateTransformStep(
        transform_id="dewarp_adv",
        kind="dewarp_homography",
        src_size=(800, 600),
        dst_size=(int(width), int(height)),
        matrix=tuple(float(v) for v in result.homography),
    )


def _enhance_step() -> CoordinateTransformStep:
    canvas = Image.new("RGB", (700, 500), (245, 245, 245))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((100, 60, 600, 440), fill=(250, 250, 250), outline=(0, 0, 0))
    for y in range(100, 420, 40):
        draw.rectangle((140, y, 560, y + 8), fill=(25, 25, 25))
    rotated = canvas.rotate(3.0, resample=Image.Resampling.BICUBIC, fillcolor=(240, 240, 240))
    result = enhance_document_image(np.asarray(rotated), mode=EnhanceMode.ON)
    assert result.applied is True
    assert result.deskew_matrix is not None
    assert len(result.deskew_matrix) == 6
    assert all(math.isfinite(v) for v in result.deskew_matrix)
    height, width = result.image.shape[:2]
    return CoordinateTransformStep(
        transform_id="deskew_adv",
        kind="enhance_deskew",
        src_size=(int(width), int(height)),
        dst_size=(int(width), int(height)),
        matrix=tuple(float(v) for v in result.deskew_matrix),
        params={"skew_angle_deg": float(result.skew_angle_deg or 0.0)},
    )


def _assert_bbox_contract(bbox: NormBBox | None) -> None:
    if bbox is None:
        return
    values = (bbox.x1, bbox.y1, bbox.x2, bbox.y2)
    assert all(math.isfinite(value) for value in values)
    assert 0.0 <= bbox.x1 < bbox.x2 <= 1.0
    assert 0.0 <= bbox.y1 < bbox.y2 <= 1.0


def test_adr04_composite_transform_chain_stays_in_unit_square() -> None:
    dewarp = _dewarp_step()
    for orientation in (3, 6, 8):
        exif = CoordinateTransformStep(
            transform_id=f"exif_{orientation}",
            kind="exif_rotate",
            src_size=(400, 300),
            dst_size=(300, 400) if orientation in (6, 8) else (400, 300),
            params={"orientation": orientation},
        )
        crop = CoordinateTransformStep(
            transform_id="roi_adv",
            kind="roi_crop",
            src_size=dewarp.src_size,
            dst_size=(400, 300),
            params={"crop_box_px": [150.0, 100.0, 650.0, 500.0]},
        )
        deskew = CoordinateTransformStep(
            transform_id="deskew_angle_adv",
            kind="enhance_deskew",
            src_size=(400, 300),
            dst_size=(400, 300),
            params={"angle_deg": -2.75},
        )
        resize = CoordinateTransformStep(
            transform_id="resize_adv",
            kind="resize",
            src_size=(400, 300),
            dst_size=(200, 150),
            params={"scale": 0.5},
        )
        figure = CoordinateTransformStep(
            transform_id="figure_adv",
            kind="figure_crop",
            src_size=(200, 150),
            dst_size=(100, 80),
            params={"crop_box_px": [10, 10, 190, 140]},
        )
        chain = (exif, dewarp, crop, deskew, resize, figure)
        for bbox in (_box(0.0, 0.0, 1.0, 1.0), _box(0.4, 0.4, 0.5, 0.5)):
            result = transform_bbox_chain(bbox, chain)
            _assert_bbox_contract(result)
            assert result is not None


def test_adr04_degenerate_transforms_return_none_without_crashing() -> None:
    degenerate = CoordinateTransformStep(
        transform_id="degenerate_h",
        kind="dewarp_homography",
        src_size=(100, 100),
        dst_size=(100, 100),
        matrix=(0.0,) * 9,
    )
    assert transform_bbox_step(_box(0.0, 0.0, 1.0, 1.0), degenerate) is None
    assert transform_bbox_chain(_box(0.0, 0.0, 1.0, 1.0), (degenerate,)) is None

    zero_crop = CoordinateTransformStep(
        transform_id="zero_crop",
        kind="roi_crop",
        src_size=(100, 100),
        dst_size=(100, 100),
        params={"crop_box_px": [20.0, 20.0, 20.0, 80.0]},
    )
    assert transform_bbox_step(_box(0.0, 0.0, 1.0, 1.0), zero_crop) is None


def test_adr04_real_dewarp_and_deskew_matrices_are_usable_steps() -> None:
    dewarp = _dewarp_step()
    deskew = _enhance_step()
    for step in (dewarp, deskew):
        mapped = transform_bbox_step(_box(0.1, 0.1, 0.6, 0.6), step)
        _assert_bbox_contract(mapped)
        chained = transform_bbox_chain(_box(0.1, 0.1, 0.6, 0.6), (step,))
        _assert_bbox_contract(chained)


def test_adr04_exif_rotate_plus_resize_masks_target_pixels_only(tmp_path: Path) -> None:
    raw = Image.new("RGB", (240, 160), (255, 255, 255))
    ImageDraw.Draw(raw).rectangle((150, 40, 210, 90), fill=(230, 20, 20))
    exif = Image.Exif()
    exif[0x0112] = 6
    path = tmp_path / "rotated.png"
    raw.save(path, format="PNG", exif=exif.tobytes())
    with Image.open(path) as check:
        assert check.size == (240, 160)
        assert int(check.getexif().get(0x0112, 1)) == 6

    target = NormBBox.from_raw(150 / 240, 40 / 160, 210 / 240, 90 / 160)
    assert target is not None
    artifact = sanitize_frame_to_z1(
        path,
        z1_dir=tmp_path / "z1_pixels",
        source=_source("f_pixels"),
        policy_fingerprint=POLICY_FP,
        redaction_boxes=(target,),
        image_format="PNG",
        enhance_mode=EnhanceMode.OFF,
        max_image_long_edge=120,
    )
    with Image.open(io.BytesIO(artifact.frozen_bytes)) as output:
        assert output.size == (80, 120)
        pixels = np.asarray(output.convert("RGB"))

    red = (pixels[:, :, 0] > 180) & (pixels[:, :, 1] < 110) & (pixels[:, :, 2] < 110)
    assert not red.any(), "the original red patch survived sanitization"
    assert tuple(int(v) for v in pixels[95, 45]) == (0, 0, 0)
    assert tuple(int(v) for v in pixels[10, 10]) == (255, 255, 255)
    assert tuple(int(v) for v in pixels[115, 75]) == (255, 255, 255)
    kinds = [step.kind for step in artifact.transform_chain]
    assert "exif_rotate" in kinds and "resize" in kinds
    assert verify_image_metadata_clean(artifact.frozen_bytes) == []


# --------------------------------------------------------------------------- T23
def test_t23_serialized_outputs_never_contain_canaries(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    dictionary = CustomPrivacyDictionary(
        custom_terms=(CANARY_GPS,),
        project_codes=(CANARY_PROJECT,),
    )
    outcome = _permissive_engine(dictionary=dictionary).prepare_job(
        job_id="job_adv_001",
        frames=[FramePrepareInput(image_path=path, source=_source("f_t23"))],
        z1_dir=tmp_path / "z1",
        texts={
            "anchor": (
                f"{CANARY_EMAIL} {CANARY_EMP} {CANARY_TOKEN} "
                f"{CANARY_GPS} {CANARY_PROJECT}"
            )
        },
        known_canaries=CANARIES,
        enhance_mode=EnhanceMode.OFF,
    )
    assert outcome.artifacts
    for text in outcome.sanitized_texts.values():
        _assert_no_canary(text)
    for artifact in outcome.artifacts:
        _assert_no_canary(_to_json(artifact.plan))
        _assert_no_canary(_to_json(artifact.artifact_ref.model_dump(mode="json")))
    payload = {
        "findings": [finding.model_dump(mode="json") for finding in outcome.findings],
        "texts": outcome.sanitized_texts,
        "validation": (
            outcome.validation.model_dump(mode="json") if outcome.validation is not None else None
        ),
    }
    _assert_no_canary(_to_json(payload))
    assert isinstance(outcome.artifacts[0].plan, SanitizationPlan)


def test_t23_cancel_token_mid_job_stops_before_next_frame(tmp_path: Path) -> None:
    paths = [_save_png(tmp_path / f"frame_{idx}.png") for idx in range(3)]
    token = CancelToken()
    calls: list[int] = []

    def cancelling_provider(_image: Image.Image) -> list[object]:
        calls.append(1)
        token.cancel(reason="shutdown", message="adversarial cancel")
        return []

    frames = [
        FramePrepareInput(image_path=path, source=_source(f"f_cancel_{idx}"))
        for idx, path in enumerate(paths)
    ]
    z1_dir = tmp_path / "z1_cancel"
    with pytest.raises(JobCancelledError):
        _t10_engine(ocr_provider=cancelling_provider).prepare_job(
            job_id="job_adv_001",
            frames=frames,
            z1_dir=z1_dir,
            cancel_token=token,
            enhance_mode=EnhanceMode.OFF,
        )
    assert len(calls) == 1, "job continued processing frames after cancellation"
    assert not z1_dir.exists() or not list(z1_dir.iterdir())


def test_t23_pre_cancelled_token_is_honoured_before_any_work(tmp_path: Path) -> None:
    path = _save_png(tmp_path / "plain.png")
    token = CancelToken()
    token.cancel(reason="shutdown")
    calls: list[int] = []

    def provider(_image: Image.Image) -> list[object]:
        calls.append(1)
        return []

    with pytest.raises(JobCancelledError):
        _t10_engine(ocr_provider=provider).prepare_job(
            job_id="job_adv_001",
            frames=[FramePrepareInput(image_path=path, source=_source("f_pre"))],
            z1_dir=tmp_path / "z1_pre",
            cancel_token=token,
            enhance_mode=EnhanceMode.OFF,
        )
    assert calls == []
