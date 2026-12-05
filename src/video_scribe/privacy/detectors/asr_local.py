"""Strict air-gapped local ASR backend (H3-01).

The backend wraps ``faster-whisper`` but never resolves a remote model: the
model directory is validated locally, every optional SHA-256 pin is verified,
and ``local_files_only=True`` is always forwarded.  Any missing dependency,
missing model, or tampered weight yields a fail-closed ``UNAVAILABLE`` result
instead of silently falling back to a hosted transcription service.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.privacy.detectors.protocol import DetectorCapability
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.schemas.privacy import (
    DetectionEvidence,
    MarkCategory,
    ObservationStatus,
    PrivacyFinding,
    ReasonCode,
    SourceRef,
    SupportStatus,
)

__all__ = [
    "FasterWhisperLocalAsrBackend",
    "LocalAsrCue",
    "LocalAsrResult",
]

_DETECTOR_ID = "privacy.asr.faster_whisper"
_DETECTOR_VERSION = "1.0.0"
_REQUIRED_MODEL_FILES = ("config.json", "model.bin")
_DEFAULT_POLICY_FINGERPRINT = "local-asr-airgap-v1"


@dataclass(frozen=True, slots=True)
class LocalAsrCue:
    """One timestamped transcript cue produced entirely on-device."""

    index: int
    start_sec: float
    end_sec: float
    text: str


@dataclass(frozen=True, slots=True)
class LocalAsrResult:
    """Fail-closed outcome of one local transcription pass."""

    support_status: SupportStatus
    cues: tuple[LocalAsrCue, ...] = ()
    findings: tuple[PrivacyFinding, ...] = ()
    evidence: tuple[DetectionEvidence, ...] = ()
    model_digest: str | None = None
    reason: str = ""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_key(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _path_string_digest(path: Path) -> str:
    raw = str(path).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()


def _path_digest(path: Path) -> str:
    try:
        return _sha256_file(path)
    except OSError:
        return _path_string_digest(path)


class FasterWhisperLocalAsrBackend:
    """``DetectorBackend`` for offline faster-whisper transcription."""

    def __init__(
        self,
        model_dir: Path | str | None = None,
        *,
        expected_file_sha256s: Mapping[str, str] | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
        whisper_module: Any | None = None,
        detector_id: str = _DETECTOR_ID,
        detector_version: str = _DETECTOR_VERSION,
        require_pinned_sha256: bool = True,
    ) -> None:
        os.environ["HF_HUB_OFFLINE"] = "1"
        self._model_dir = Path(model_dir) if model_dir is not None else None
        self._expected = dict(expected_file_sha256s or {})
        self._require_pinned_sha256 = require_pinned_sha256
        self._device = device
        self._compute_type = compute_type
        self._whisper_module = whisper_module
        self._detector_id = detector_id
        self._detector_version = detector_version
        self._model_digest: str | None = None
        self._unavailable_reason: str | None = None
        self._validate_model()

    # ---------------------------------------------------------------- capability
    @property
    def capability(self) -> DetectorCapability:
        return DetectorCapability(
            detector_id=self._detector_id,
            detector_version=self._detector_version,
            family="audio",
            supported_modalities=("audio",),
            model_digest=self._model_digest,
            offline_capable=True,
            default_enabled=False,
            support_status=(
                SupportStatus.SUPPORTED
                if self._unavailable_reason is None
                else SupportStatus.UNAVAILABLE
            ),
        )

    def is_available(self) -> bool:
        return self._unavailable_reason is None and self._load_module() is not None

    def health_check(self) -> tuple[SupportStatus, str]:
        if self._unavailable_reason is not None:
            return SupportStatus.UNAVAILABLE, self._unavailable_reason
        if self._load_module() is None:
            return (
                SupportStatus.UNAVAILABLE,
                "faster-whisper is not installed; local ASR disabled",
            )
        return SupportStatus.SUPPORTED, "local faster-whisper model verified"

    # ------------------------------------------------------------- model checks
    def _validate_model(self) -> None:
        self._unavailable_reason = None
        self._model_digest = None
        model_dir = self._model_dir
        if model_dir is None:
            self._unavailable_reason = "local ASR model directory is not configured"
            return
        if self._require_pinned_sha256 and not self._expected:
            self._unavailable_reason = (
                "local ASR model requires SHA-256 pins before it can be used"
            )
            return
        if is_link_or_reparse(model_dir):
            self._unavailable_reason = "local ASR model directory is a link/reparse point"
            return
        if not model_dir.exists() or not model_dir.is_dir():
            self._unavailable_reason = f"local ASR model directory not found: {model_dir}"
            return
        for name in _REQUIRED_MODEL_FILES:
            candidate = model_dir / name
            if is_link_or_reparse(candidate) or not candidate.is_file():
                self._unavailable_reason = f"local ASR model is missing required file: {name}"
                return

        digests: dict[str, str] = {}
        try:
            for path in sorted(model_dir.rglob("*")):
                if not path.is_file():
                    continue
                if is_link_or_reparse(path):
                    self._unavailable_reason = (
                        f"local ASR model contains a link/reparse entry: {path.name}"
                    )
                    return
                digests[_relative_key(path, model_dir)] = _sha256_file(path)
        except OSError as exc:
            self._unavailable_reason = f"local ASR model cannot be read: {exc}"
            return

        for key, expected in self._expected.items():
            normalized = str(key).replace("\\", "/").lstrip("./")
            actual = digests.get(normalized)
            if actual is None:
                self._unavailable_reason = f"pinned ASR model file is missing: {key}"
                return
            if actual.casefold() != str(expected).strip().casefold():
                self._unavailable_reason = f"ASR model file failed SHA-256 pin: {key}"
                return

        payload = "\n".join(f"{name}\0{digests[name]}" for name in sorted(digests))
        self._model_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _load_module(self) -> Any | None:
        if self._whisper_module is not None:
            return self._whisper_module
        try:
            import faster_whisper
        except ImportError:
            return None
        self._whisper_module = faster_whisper
        return faster_whisper

    # ------------------------------------------------------------ transcription
    def transcribe_offline(
        self,
        audio_path: Path | str,
        *,
        job_id: str,
        source_id: str,
        policy_fingerprint: str = _DEFAULT_POLICY_FINGERPRINT,
        language: str | None = None,
        beam_size: int = 5,
    ) -> LocalAsrResult:
        """Transcribe entirely on-device; never fall back to a remote request."""
        source = SourceRef(job_id=job_id, source_id=source_id)
        audio = Path(audio_path)

        if is_link_or_reparse(audio):
            return self._unavailable_result(
                source,
                _path_string_digest(audio),
                policy_fingerprint,
                "audio input is a link/reparse point",
            )
        artifact_sha256 = _path_digest(audio)
        # Close the init-to-use TOCTOU: re-verify the pinned model before every load.
        self._validate_model()
        if self._unavailable_reason is not None:
            return self._unavailable_result(
                source,
                artifact_sha256,
                policy_fingerprint,
                self._unavailable_reason,
            )
        module = self._load_module()
        if module is None:
            return self._unavailable_result(
                source,
                artifact_sha256,
                policy_fingerprint,
                "faster-whisper is not installed; local ASR disabled",
            )
        if not audio.is_file():
            return self._unavailable_result(
                source,
                artifact_sha256,
                policy_fingerprint,
                f"audio input not found: {audio}",
            )

        try:
            assert self._model_dir is not None
            model = module.WhisperModel(
                str(self._model_dir),
                device=self._device,
                compute_type=self._compute_type,
                local_files_only=True,
            )
            segments, _info = model.transcribe(
                str(audio),
                language=language,
                beam_size=beam_size,
                vad_filter=True,
            )
            cues: list[LocalAsrCue] = []
            for index, segment in enumerate(segments):
                text = str(getattr(segment, "text", "") or "").strip()
                if not text:
                    continue
                cues.append(
                    LocalAsrCue(
                        index=index,
                        start_sec=float(getattr(segment, "start", 0.0) or 0.0),
                        end_sec=float(getattr(segment, "end", 0.0) or 0.0),
                        text=text,
                    )
                )
        except Exception as exc:  # pragma: no cover - defensive failure path
            return self._unavailable_result(
                source,
                artifact_sha256,
                policy_fingerprint,
                f"local ASR failed closed: {type(exc).__name__}",
            )

        findings = self._detect_cues(cues, job_id=job_id, source_id=source_id)
        evidence = self._evidence(
            source,
            artifact_sha256,
            policy_fingerprint,
            observation=(
                ObservationStatus.DETECTED if cues else ObservationStatus.NOT_DETECTED
            ),
            reason_codes=(),
        )
        return LocalAsrResult(
            support_status=SupportStatus.SUPPORTED,
            cues=tuple(cues),
            findings=tuple(findings),
            evidence=(evidence,),
            model_digest=self._model_digest,
        )

    # ----------------------------------------------------------------- helpers
    def _detect_cues(
        self,
        cues: list[LocalAsrCue],
        *,
        job_id: str,
        source_id: str,
    ) -> list[PrivacyFinding]:
        detector = CompositeSemanticDetector()
        context = SemanticDetectionContext()
        findings: list[PrivacyFinding] = []
        for cue in cues:
            source = SourceRef(
                job_id=job_id,
                source_id=source_id,
                timestamp_ms=max(0, int(cue.start_sec * 1000)),
            )
            findings.extend(
                detector.detect_text_findings(cue.text, source=source, context=context)
            )
        return findings

    def _evidence(
        self,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
        *,
        observation: ObservationStatus,
        reason_codes: tuple[ReasonCode, ...],
    ) -> DetectionEvidence:
        payload = (
            f"{self._detector_id}|{source.job_id}|{source.source_id}|"
            f"{artifact_sha256}|{observation.value}"
        )
        evidence_id = "asr_" + hashlib.sha256(
            payload.encode("utf-8")
        ).hexdigest()[:24]
        return DetectionEvidence(
            evidence_id=evidence_id,
            source_ref=source,
            artifact_sha256=artifact_sha256,
            detector_id=self._detector_id,
            detector_version=self._detector_version,
            model_digest=self._model_digest,
            policy_fingerprint=policy_fingerprint or _DEFAULT_POLICY_FINGERPRINT,
            mark_category=MarkCategory.AUDIO_ENTITY,
            support_status=(
                SupportStatus.SUPPORTED
                if reason_codes == ()
                else SupportStatus.UNAVAILABLE
            ),
            observation=observation,
            confidence=0.98 if observation == ObservationStatus.DETECTED else 0.0,
            reason_codes=reason_codes,
        )

    def _unavailable_result(
        self,
        source: SourceRef,
        artifact_sha256: str,
        policy_fingerprint: str,
        reason: str,
    ) -> LocalAsrResult:
        evidence = self._evidence(
            source,
            artifact_sha256,
            policy_fingerprint,
            observation=ObservationStatus.INCONCLUSIVE,
            reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
        )
        finding = PrivacyFinding(
            finding_id="asr_unavailable_"
            + hashlib.sha256(
                f"{source.job_id}|{source.source_id}".encode()
            ).hexdigest()[:16],
            source=source,
            category=MarkCategory.UNKNOWN_MARK,
            confidence=0.0,
            detector_id=self._detector_id,
            detector_version=self._detector_version,
            policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
        )
        return LocalAsrResult(
            support_status=SupportStatus.UNAVAILABLE,
            cues=(),
            findings=(finding,),
            evidence=(evidence,),
            model_digest=self._model_digest,
            reason=reason,
        )
