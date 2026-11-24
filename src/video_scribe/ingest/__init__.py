"""Video ingestion: probing, streaming, segmented extraction, and inspection.

Track A modules (``roi`` / ``motion``) are imported lazily inside functions so
this package remains importable and testable before Track A lands.
"""

from video_scribe.ingest.extractor import (
    ExtractionOutcome,
    SegmentPlan,
    extract_keyframes,
    inspect_video,
    plan_segments,
)
from video_scribe.ingest.probe import ProbeError, compute_partial_sha256, probe_video
from video_scribe.ingest.stream import (
    FFmpegStreamError,
    capture_full_res_frame,
    sample_gray_frames,
    scan_frame_size,
    stream_gray_frames,
)

__all__ = [
    "ExtractionOutcome",
    "FFmpegStreamError",
    "ProbeError",
    "SegmentPlan",
    "capture_full_res_frame",
    "compute_partial_sha256",
    "extract_keyframes",
    "inspect_video",
    "plan_segments",
    "probe_video",
    "sample_gray_frames",
    "scan_frame_size",
    "stream_gray_frames",
]
