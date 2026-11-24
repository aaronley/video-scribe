"""3-stage Document Block IR stitching engine."""

from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import HealBoundaryResult, heal_boundary, merge_provenance
from video_scribe.stitching.normalizer import (
    crop_figure_assets,
    normalize_document_blocks,
    normalize_heading_hierarchy,
    validate_mermaid_syntax,
)
from video_scribe.stitching.pipeline import BoundaryArbiterFn, DocumentStitcher

__all__ = [
    "BoundaryArbiterFn",
    "DocumentStitcher",
    "HealBoundaryResult",
    "align_overlap",
    "crop_figure_assets",
    "heal_boundary",
    "merge_provenance",
    "normalize_document_blocks",
    "normalize_heading_hierarchy",
    "validate_mermaid_syntax",
]
