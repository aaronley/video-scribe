"""3-stage Document Block IR stitching engine."""

from video_scribe.stitching.aligner import align_overlap
from video_scribe.stitching.healer import (
    HealBoundaryResult,
    heal_boundary,
    merge_adjacent_tables,
    merge_provenance,
    normalize_table_columns,
)
from video_scribe.stitching.normalizer import (
    crop_figure_assets,
    normalize_document_blocks,
    normalize_heading_hierarchy,
    validate_mermaid_syntax,
)
from video_scribe.stitching.pipeline import BoundaryArbiterFn, DocumentStitcher
from video_scribe.stitching.validators import (
    ReadingOrderAnomaly,
    detect_reading_order_anomalies,
    validate_latex_syntax,
)

__all__ = [
    "BoundaryArbiterFn",
    "DocumentStitcher",
    "HealBoundaryResult",
    "ReadingOrderAnomaly",
    "align_overlap",
    "crop_figure_assets",
    "detect_reading_order_anomalies",
    "heal_boundary",
    "merge_adjacent_tables",
    "merge_provenance",
    "normalize_document_blocks",
    "normalize_heading_hierarchy",
    "normalize_table_columns",
    "validate_latex_syntax",
    "validate_mermaid_syntax",
]
