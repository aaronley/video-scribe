"""MIT/BSD native secure-input document adapters (Phase 15 / Track 3B)."""

from __future__ import annotations

from video_scribe.privacy.adapters.base import (
    MAX_COMPRESSION_RATIO,
    MAX_DOCUMENT_BYTES,
    MAX_ENTRY_BYTES,
    MAX_PDF_PAGES,
    MAX_TOTAL_DECOMPRESSED_BYTES,
    MAX_ZIP_DEPTH,
    MAX_ZIP_ENTRIES,
    _ZipBudget,
    detector_unavailable_result,
    inspect_and_project_document,
    validate_document_path,
    validate_zip_archive_safety,
)

__all__ = [
    "MAX_COMPRESSION_RATIO",
    "MAX_DOCUMENT_BYTES",
    "MAX_ENTRY_BYTES",
    "MAX_PDF_PAGES",
    "MAX_TOTAL_DECOMPRESSED_BYTES",
    "MAX_ZIP_DEPTH",
    "MAX_ZIP_ENTRIES",
    "_ZipBudget",
    "detector_unavailable_result",
    "inspect_and_project_document",
    "validate_document_path",
    "validate_zip_archive_safety",
]
