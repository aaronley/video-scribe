"""Video subtitle parsing (.srt/.vtt/Whisper JSON), cached ASR, and footnote alignment."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx

from video_scribe.ingest.probe import compute_partial_sha256
from video_scribe.schemas.document_ir import (
    BlockType,
    DocumentBlock,
    MergedDocument,
    ProvenanceRef,
)

AudioTranscriberFn = Callable[[Path, str], list["SubtitleCue"]]

SUBTITLE_EXTENSIONS: frozenset[str] = frozenset({".srt", ".vtt", ".json"})
_SIDECAR_SUFFIXES: tuple[str, ...] = (
    ".srt",
    ".vtt",
    ".asr.json",
    ".zh.srt",
    ".zh-CN.srt",
    ".en.srt",
    ".zh.vtt",
    ".en.vtt",
)
_STDERR_CAP = 64 * 1024

_SRT_TIME_RE = re.compile(
    r"^\s*(?P<sh>\d{1,2}):(?P<sm>\d{2}):(?P<ss>\d{2})[,.](?P<sms>\d{1,3})"
    r"\s*-->\s*"
    r"(?P<eh>\d{1,2}):(?P<em>\d{2}):(?P<es>\d{2})[,.](?P<ems>\d{1,3})"
)
_VTT_TIME_RE = re.compile(
    r"^\s*(?:(?P<sh>\d{1,2}):)?(?P<sm>\d{2}):(?P<ss>\d{2})[.,](?P<sms>\d{1,3})"
    r"\s*-->\s*"
    r"(?:(?P<eh>\d{1,2}):)?(?P<em>\d{2}):(?P<es>\d{2})[.,](?P<ems>\d{1,3})"
)
# Only strip VTT inline timestamps and known HTML/WebVTT formatting tags so math
# comparisons such as `x < y and y > z` are NEVER corrupted.
_VTT_INLINE_TS_RE = re.compile(r"<\d{2}:\d{2}(?::\d{2})?\.\d{3}>")
_KNOWN_CUE_TAG_RE = re.compile(
    r"</?(?:i|b|u|c|v|ruby|rt|lang|font|span|div|br)(?:\.[^>\s]*|\s[^>]*)?>",
    re.IGNORECASE,
)
_SILENT_STREAM_MARKERS: tuple[str, ...] = (
    "does not contain any stream",
    "matches no streams",
    "output file #0 does not contain any stream",
)


@dataclass(frozen=True, slots=True)
class SubtitleCue:
    """Single timestamped speech/subtitle cue."""

    start_sec: float
    end_sec: float
    text: str


def _parse_ms(raw: str) -> float:
    padded = (raw + "000")[:3]
    return int(padded) / 1000.0


def _strip_cue_markup(text: str) -> str:
    cleaned = _VTT_INLINE_TS_RE.sub("", text)
    cleaned = _KNOWN_CUE_TAG_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def parse_srt(content: str) -> list[SubtitleCue]:
    """Parse SubRip (.srt) subtitle text into ordered SubtitleCue records."""
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized.strip())
    cues: list[SubtitleCue] = []
    for raw_block in blocks:
        lines = [ln for ln in raw_block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        ts_idx: int | None = None
        match: re.Match[str] | None = None
        for idx, line in enumerate(lines[:2]):
            m = _SRT_TIME_RE.match(line)
            if m is not None:
                ts_idx = idx
                match = m
                break
        if ts_idx is None or match is None:
            continue
        start = (
            int(match.group("sh")) * 3600
            + int(match.group("sm")) * 60
            + int(match.group("ss"))
            + _parse_ms(match.group("sms"))
        )
        end = (
            int(match.group("eh")) * 3600
            + int(match.group("em")) * 60
            + int(match.group("es"))
            + _parse_ms(match.group("ems"))
        )
        body = _strip_cue_markup(" ".join(lines[ts_idx + 1 :]))
        if not body:
            continue
        cues.append(
            SubtitleCue(
                start_sec=round(start, 3),
                end_sec=round(max(start, end), 3),
                text=body,
            )
        )
    cues.sort(key=lambda c: (c.start_sec, c.end_sec))
    return cues


def parse_vtt(content: str) -> list[SubtitleCue]:
    """Parse WebVTT (.vtt) subtitle text, skipping WEBVTT/NOTE/STYLE/REGION blocks."""
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized.strip())
    cues: list[SubtitleCue] = []
    for raw_block in blocks:
        lines = [ln for ln in raw_block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        head_upper = lines[0].strip().upper()
        if (
            head_upper.startswith("WEBVTT")
            or head_upper.startswith("NOTE")
            or head_upper.startswith("STYLE")
            or head_upper.startswith("REGION")
        ):
            continue
        ts_idx: int | None = None
        match: re.Match[str] | None = None
        for idx, line in enumerate(lines[:2]):
            m = _VTT_TIME_RE.match(line)
            if m is not None:
                ts_idx = idx
                match = m
                break
        if ts_idx is None or match is None:
            continue
        sh = int(match.group("sh")) if match.group("sh") is not None else 0
        eh = int(match.group("eh")) if match.group("eh") is not None else 0
        start = (
            sh * 3600
            + int(match.group("sm")) * 60
            + int(match.group("ss"))
            + _parse_ms(match.group("sms"))
        )
        end = (
            eh * 3600
            + int(match.group("em")) * 60
            + int(match.group("es"))
            + _parse_ms(match.group("ems"))
        )
        body = _strip_cue_markup(" ".join(lines[ts_idx + 1 :]))
        if not body:
            continue
        cues.append(
            SubtitleCue(
                start_sec=round(start, 3),
                end_sec=round(max(start, end), 3),
                text=body,
            )
        )
    cues.sort(key=lambda c: (c.start_sec, c.end_sec))
    return cues


def parse_whisper_json(content: str) -> list[SubtitleCue]:
    """Parse Whisper verbose JSON (``{\"segments\": [...]}`` or list of segment dicts)."""
    raw = json.loads(content.lstrip("\ufeff"))
    if isinstance(raw, dict):
        segments = raw.get("segments", [])
    elif isinstance(raw, list):
        segments = raw
    else:
        return []
    if not isinstance(segments, list):
        return []

    cues: list[SubtitleCue] = []
    for item in segments:
        if not isinstance(item, dict):
            continue
        raw_start = item.get("start")
        raw_end = item.get("end")
        raw_text = item.get("text")
        if not isinstance(raw_start, (int, float)) or isinstance(raw_start, bool):
            continue
        if not isinstance(raw_end, (int, float)) or isinstance(raw_end, bool):
            continue
        if not isinstance(raw_text, str):
            continue
        start = max(0.0, float(raw_start))
        end = max(start, float(raw_end))
        text = _strip_cue_markup(raw_text)
        if not text:
            continue
        cues.append(SubtitleCue(start_sec=round(start, 3), end_sec=round(end, 3), text=text))
    cues.sort(key=lambda c: (c.start_sec, c.end_sec))
    return cues


def load_subtitles(path: Path) -> list[SubtitleCue]:
    """Load subtitles from an ``.srt``, ``.vtt``, or Whisper ``.json`` file."""
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix not in SUBTITLE_EXTENSIONS:
        raise ValueError(
            f"Unsupported subtitle format {target.suffix!r}; expected .srt, .vtt, or .json"
        )
    text = target.read_text(encoding="utf-8-sig")
    if suffix == ".srt":
        return parse_srt(text)
    if suffix == ".vtt":
        return parse_vtt(text)
    return parse_whisper_json(text)


def discover_sidecar_subtitles(video_path: Path) -> Path | None:
    """Discover a sidecar subtitle file beside ``video_path`` strictly inside its parent dir."""
    video = Path(video_path)
    parent = video.parent.resolve()
    stem = video.stem
    for suffix in _SIDECAR_SUFFIXES:
        candidate = parent / f"{stem}{suffix}"
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(parent):
                continue
            if resolved.is_file():
                return resolved
        except OSError:
            continue
    return None


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace any configured secret strings or Bearer tokens with ``[REDACTED]``."""
    out = text
    for secret in secrets:
        token = secret.strip()
        if len(token) >= 4:
            out = out.replace(token, "[REDACTED]")
    out = re.sub(r"(?i)(Bearer\s+)[^\s\"',;]+", r"\1[REDACTED]", out)
    return out


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{id(payload)}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(data, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def _video_has_audio_stream(video_path: Path) -> bool | None:
    """Return True if an audio stream exists, False if silent, or None if ffprobe unavailable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _extract_mono_audio(video_path: Path, target_mp3: Path) -> bool:
    """Extract mono 16 kHz audio via FFmpeg. Returns False if the video has no audio track."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg executable not found on PATH; cannot extract audio for ASR")
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "48k",
            str(target_mp3),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=False,
    )
    stderr_text = (proc.stderr or b"")[:_STDERR_CAP].decode("utf-8", errors="replace")
    if proc.returncode != 0:
        lowered = stderr_text.lower()
        if any(marker in lowered for marker in _SILENT_STREAM_MARKERS):
            return False
        raise RuntimeError(
            f"FFmpeg audio extraction failed (exit {proc.returncode}): {stderr_text.strip()[:400]}"
        )
    return target_mp3.is_file() and target_mp3.stat().st_size > 0


def _save_asr_cache(
    cache_path: Path,
    *,
    video_sha256_head: str,
    model: str,
    language: str,
    cues: Sequence[SubtitleCue],
) -> None:
    _atomic_write_json(
        cache_path,
        {
            "schema_version": "video-scribe-asr-cache/1.0",
            "video_sha256_head": video_sha256_head,
            "model": model,
            "language": language,
            "segments": [
                {"start": c.start_sec, "end": c.end_sec, "text": c.text} for c in cues
            ],
        },
    )


def transcribe_video_audio(
    video_path: Path,
    *,
    cache_dir: Path,
    base_url: str,
    api_key: str = "",
    model: str = "whisper-1",
    language: str | None = None,
    timeout_sec: float = 300.0,
    transcriber_fn: AudioTranscriberFn | None = None,
) -> tuple[list[SubtitleCue], bool]:
    """Transcribe video audio with atomic disk caching (0 duplicate ASR calls on resume)."""
    video = Path(video_path)
    cache_path = Path(cache_dir) / "asr_transcript.json"
    sha_head = compute_partial_sha256(video)
    norm_lang = (language or "").strip()

    if cache_path.is_file():
        try:
            raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(raw_cache, dict)
                and raw_cache.get("video_sha256_head") == sha_head
                and raw_cache.get("model") == model
                and str(raw_cache.get("language") or "") == norm_lang
            ):
                cached_cues = parse_whisper_json(json.dumps(raw_cache))
                return cached_cues, True
        except (OSError, ValueError):
            pass

    if transcriber_fn is not None:
        cues = list(transcriber_fn(video, model))
        _save_asr_cache(
            cache_path,
            video_sha256_head=sha_head,
            model=model,
            language=norm_lang,
            cues=cues,
        )
        return cues, False

    has_audio = _video_has_audio_stream(video)
    if has_audio is False:
        _save_asr_cache(
            cache_path,
            video_sha256_head=sha_head,
            model=model,
            language=norm_lang,
            cues=[],
        )
        return [], False

    cleaned_url = base_url.strip().rstrip("/")
    cleaned_key = api_key.strip()
    if not cleaned_url:
        raise RuntimeError("ASR base_url is not configured")
    from video_scribe.recognition.openai_vlm import is_local_endpoint

    if not cleaned_key and not is_local_endpoint(cleaned_url):
        raise RuntimeError(
            "ASR endpoint requires an API key (non-local base_url); "
            "set VIDEO_SCRIBE_VLM_API_KEY / OPENAI_API_KEY or use a local ASR endpoint"
        )

    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".vs_asr_", suffix=".mp3", dir=str(cache_dir))
    os.close(fd)
    tmp_mp3 = Path(tmp_name)
    try:
        extracted = _extract_mono_audio(video, tmp_mp3)
        if not extracted:
            _save_asr_cache(
                cache_path,
                video_sha256_head=sha_head,
                model=model,
                language=norm_lang,
                cues=[],
            )
            return [], False

        headers: dict[str, str] = {}
        if cleaned_key:
            headers["Authorization"] = f"Bearer {cleaned_key}"
        form_data: dict[str, str] = {
            "model": model,
            "response_format": "verbose_json",
        }
        if norm_lang:
            form_data["language"] = norm_lang

        endpoint = f"{cleaned_url}/audio/transcriptions"
        try:
            with (
                tmp_mp3.open("rb") as audio_fh,
                httpx.Client(timeout=timeout_sec) as client,
            ):
                response = client.post(
                    endpoint,
                    headers=headers,
                    data=form_data,
                    files={"file": (f"{video.stem}.mp3", audio_fh, "audio/mpeg")},
                )
                response.raise_for_status()
                body_text = response.text
        except Exception as exc:
            safe_msg = redact_secrets(str(exc), [cleaned_key])
            raise RuntimeError(
                f"ASR transcription request failed ({exc.__class__.__name__}): {safe_msg}"
            ) from None
    finally:
        tmp_mp3.unlink(missing_ok=True)

    cues = parse_whisper_json(body_text)
    _save_asr_cache(
        cache_path,
        video_sha256_head=sha_head,
        model=model,
        language=norm_lang,
        cues=cues,
    )
    return cues, False


def _format_timestamp_label(seconds: float) -> str:
    """Format seconds as ``MM:SS.d`` (or ``H:MM:SS.d`` when >= 3600s)."""
    total = round(max(0.0, float(seconds)), 1)
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total - hours * 3600 - minutes * 60
    if hours:
        return f"{hours}:{minutes:02d}:{secs:04.1f}"
    return f"{minutes:02d}:{secs:04.1f}"


def _norm_compare_text(text: str) -> str:
    return " ".join(text.split()).strip().casefold()


def _block_compare_corpus(block: DocumentBlock) -> str:
    parts = [block.text]
    if block.table_headers:
        parts.extend(block.table_headers)
    for row in block.table_rows:
        parts.extend(row)
    return _norm_compare_text(" ".join(parts))


def _cue_is_redundant(cue_text: str, slot_corpora: Sequence[str], threshold: float) -> bool:
    norm_cue = _norm_compare_text(cue_text)
    if not norm_cue:
        return True
    for corpus in slot_corpora:
        if not corpus:
            continue
        if norm_cue in corpus:
            return True
        if SequenceMatcher(None, norm_cue, corpus).ratio() >= threshold:
            return True
    return False


def align_subtitles_to_document(
    document: MergedDocument,
    cues: Sequence[SubtitleCue],
    *,
    video_duration_sec: float | None = None,
    footnote_prefix: str = "讲师补充",
    max_chars_per_footnote: int = 500,
    dedup_similarity_threshold: float = 0.85,
) -> tuple[MergedDocument, int]:
    """Align non-redundant subtitle cues onto document blocks as timestamped footnotes.

    Operates purely in memory on a deep copy of ``document`` so persisted IR stays clean.
    """
    del video_duration_sec  # Final slot extends cleanly to +inf so trailing cues are preserved.
    doc_copy = document.model_copy(deep=True)
    clean_cues = [
        SubtitleCue(
            start_sec=max(0.0, float(c.start_sec)),
            end_sec=max(max(0.0, float(c.start_sec)), float(c.end_sec)),
            text=" ".join(c.text.split()).strip(),
        )
        for c in cues
        if c.text and c.text.strip()
    ]
    if not clean_cues:
        return doc_copy, 0

    anchorable_indices = [
        idx
        for idx, blk in enumerate(doc_copy.blocks)
        if blk.block_type != BlockType.FOOTNOTE and blk.provenance is not None
    ]
    if not anchorable_indices:
        return doc_copy, 0

    # Group anchorable blocks into monotonic timestamp slots.
    slot_map: dict[float, list[int]] = {}
    for idx in anchorable_indices:
        prov = doc_copy.blocks[idx].provenance
        assert prov is not None
        ts = round(float(prov.timestamp_start), 4)
        slot_map.setdefault(ts, []).append(idx)

    slot_starts = sorted(slot_map.keys())
    slot_anchor: list[int] = []
    slot_corpora: list[list[str]] = []
    for ts in slot_starts:
        indices = slot_map[ts]
        non_headings = [i for i in indices if doc_copy.blocks[i].block_type != BlockType.HEADING]
        slot_anchor.append(non_headings[-1] if non_headings else indices[-1])
        slot_corpora.append([_block_compare_corpus(doc_copy.blocks[i]) for i in indices])

    cues_by_anchor: dict[int, list[SubtitleCue]] = {}
    num_slots = len(slot_starts)
    for cue in sorted(clean_cues, key=lambda c: (c.start_sec, c.end_sec)):
        mid = 0.5 * (cue.start_sec + cue.end_sec)
        chosen_slot = num_slots - 1
        for s_idx in range(num_slots - 1):
            if mid < slot_starts[s_idx + 1]:
                chosen_slot = s_idx
                break
        if _cue_is_redundant(cue.text, slot_corpora[chosen_slot], dedup_similarity_threshold):
            continue
        cues_by_anchor.setdefault(slot_anchor[chosen_slot], []).append(cue)

    if not cues_by_anchor:
        return doc_copy, 0

    new_blocks: list[DocumentBlock] = []
    footnotes_added = 0
    for idx, block in enumerate(doc_copy.blocks):
        new_blocks.append(block)
        attached = cues_by_anchor.get(idx)
        if not attached:
            continue
        assert block.provenance is not None

        chunks: list[list[SubtitleCue]] = []
        current_chunk: list[SubtitleCue] = []
        current_len = 0
        for cue in attached:
            add_len = len(cue.text) + (1 if current_chunk else 0)
            if current_chunk and current_len + add_len > max_chars_per_footnote:
                chunks.append(current_chunk)
                current_chunk = [cue]
                current_len = len(cue.text)
            else:
                current_chunk.append(cue)
                current_len += add_len
        if current_chunk:
            chunks.append(current_chunk)

        for chunk in chunks:
            start_ts = chunk[0].start_sec
            end_ts = max(c.end_sec for c in chunk)
            start_lbl = _format_timestamp_label(start_ts)
            end_lbl = _format_timestamp_label(end_ts)
            merged_speech = " ".join(c.text for c in chunk)
            fn_block = DocumentBlock(
                block_type=BlockType.FOOTNOTE,
                text=f"[{footnote_prefix} {start_lbl}–{end_lbl}] {merged_speech}",
                provenance=ProvenanceRef(
                    frame_ids=list(block.provenance.frame_ids),
                    timestamp_start=start_ts,
                    timestamp_end=max(start_ts, end_ts),
                    batch_id=block.provenance.batch_id,
                ),
                confidence=1.0,
            )
            new_blocks.append(fn_block)
            footnotes_added += 1

    for seq, blk in enumerate(new_blocks, start=1):
        blk.block_id = f"blk_{seq:05d}"
    doc_copy.blocks = new_blocks
    return doc_copy, footnotes_added
