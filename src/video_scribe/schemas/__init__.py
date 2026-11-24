"""Single Source of Truth Pydantic v2 schemas for Video-Scribe."""

from video_scribe.schemas.document_ir import (
    BatchAnchorContext,
    BatchRecognitionResult,
    BlockType,
    DiagramMode,
    DocumentBlock,
    FigureType,
    MergedDocument,
    NormBBox,
    ProvenanceRef,
)
from video_scribe.schemas.export import (
    ExportArtifact,
    ExportFormat,
    ExportOptions,
    ExportResult,
)
from video_scribe.schemas.pipeline import (
    BenchmarkMetrics,
    InspectReport,
    JobManifest,
    JobStatus,
    StageName,
    StitchDecision,
    StitchDecisionKind,
)
from video_scribe.schemas.video import (
    DetectorCheckpoint,
    FrameTriggerKind,
    KeyframeRecord,
    MotionMode,
    MotionObservation,
    ROIBox,
    VideoMeta,
)

__all__ = [
    "BatchAnchorContext",
    "BatchRecognitionResult",
    "BenchmarkMetrics",
    "BlockType",
    "DetectorCheckpoint",
    "DiagramMode",
    "DocumentBlock",
    "ExportArtifact",
    "ExportFormat",
    "ExportOptions",
    "ExportResult",
    "FigureType",
    "FrameTriggerKind",
    "InspectReport",
    "JobManifest",
    "JobStatus",
    "KeyframeRecord",
    "MergedDocument",
    "MotionMode",
    "MotionObservation",
    "NormBBox",
    "ProvenanceRef",
    "ROIBox",
    "StageName",
    "StitchDecision",
    "StitchDecisionKind",
    "VideoMeta",
]
