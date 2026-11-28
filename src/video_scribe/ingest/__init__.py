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
from video_scribe.ingest.images import (
    ALL_IMAGE_EXTENSIONS,
    HEIF_EXTENSIONS,
    IMAGE_SEQUENCE_CODEC,
    IMAGE_SORT_MODES,
    SUPPORTED_IMAGE_EXTENSIONS,
    ImageSequenceIngestResult,
    ImageSortMode,
    discover_images,
    ingest_image_sequence,
    probe_image_sequence,
    resolve_image_motion_mode,
    resolve_source_display_path,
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
    "ALL_IMAGE_EXTENSIONS",
    "ExtractionOutcome",
    "FFmpegStreamError",
    "HEIF_EXTENSIONS",
    "IMAGE_SEQUENCE_CODEC",
    "IMAGE_SORT_MODES",
    "ImageSequenceIngestResult",
    "ImageSortMode",
    "ProbeError",
    "SUPPORTED_IMAGE_EXTENSIONS",
    "SegmentPlan",
    "capture_full_res_frame",
    "compute_partial_sha256",
    "discover_images",
    "extract_keyframes",
    "ingest_image_sequence",
    "inspect_video",
    "plan_segments",
    "probe_image_sequence",
    "probe_video",
    "resolve_image_motion_mode",
    "resolve_source_display_path",
    "sample_gray_frames",
    "scan_frame_size",
    "stream_gray_frames",
]
