"""Shared secure-document adapter plumbing (Phase 15 / Track 3B).

The helpers in this module deliberately avoid third-party document parsers so
that path validation, archive hardening, and format sniffing remain available
even when the optional PDF/PPTX extras are not installed.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lxml import etree

from video_scribe.cancellation import CancelToken
from video_scribe.privacy._shared import is_link_or_reparse
from video_scribe.privacy.models import (
    DocumentAdapterResult,
    PolicyEvaluatorProtocol,
)
from video_scribe.privacy.semantic_engines import (
    CompositeSemanticDetector,
    SemanticDetectionContext,
)
from video_scribe.schemas.document_ir import DocumentBlock, NormBBox
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    MarkCategory,
    PrivacyDecision,
    PrivacyFinding,
    PrivacyMode,
    ReasonCode,
    SourceClassification,
    SourceRef,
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
    "InspectionContext",
    "archive_rejected_result",
    "detector_unavailable_result",
    "inspect_and_project_document",
    "parse_hardened_xml",
    "sniff_document_format",
    "validate_document_path",
    "validate_zip_archive_safety",
]

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_ENTRY_BYTES = 25 * 1024 * 1024
MAX_TOTAL_DECOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_DEPTH = 16
MAX_COMPRESSION_RATIO = 100.0
MAX_PDF_PAGES = 500
_ZIP_CHUNK_BYTES = 64 * 1024
_RATIO_CHECK_BYTES = 1024 * 1024

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]{1,20}:")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_NESTED_ARCHIVE_SUFFIXES = frozenset({".zip", ".docx", ".pptx", ".xlsx", ".docm", ".pptm"})
_TEXT_SUFFIXES = frozenset(
    {
        ".txt",
        ".text",
        ".md",
        ".markdown",
        ".rst",
        ".log",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".tex",
        ".html",
        ".htm",
        "",
    }
)
_DOCUMENT_SUFFIXES = frozenset(
    {".pdf", ".docx", ".pptx", ".docm", ".pptm", ".doc", ".ppt", ".xlsx"}
)
_DETECTOR_VERSION = "1.0.0"

_DECISION_SEVERITY: dict[PrivacyDecision, int] = {
    PrivacyDecision.ALLOW: 0,
    PrivacyDecision.REVIEW: 1,
    PrivacyDecision.LOCAL_ONLY: 2,
    PrivacyDecision.BLOCK: 3,
}


def merge_decisions(*decisions: PrivacyDecision) -> PrivacyDecision:
    """Return the most restrictive privacy decision."""
    worst = PrivacyDecision.ALLOW
    for decision in decisions:
        if _DECISION_SEVERITY[decision] > _DECISION_SEVERITY[worst]:
            worst = decision
    return worst


@dataclass(slots=True)
class _ZipBudget:
    """Shared mutable archive budget consumed across nested archives."""

    remaining_entries: int = MAX_ZIP_ENTRIES
    remaining_total_bytes: int = MAX_TOTAL_DECOMPRESSED_BYTES


def _raise_unsupported(message: str) -> None:
    from video_scribe.privacy.models import PrivacyValidationError

    raise PrivacyValidationError(
        message,
        reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        decision=PrivacyDecision.BLOCK,
    )


def validate_document_path(path: Path) -> Path:
    """Validate a local document path before any bytes are read."""
    raw = str(path)
    if "\x00" in raw:
        _raise_unsupported("document path contains a NUL byte")
    if _URI_SCHEME_RE.match(raw):
        _raise_unsupported("document path must not use a URI scheme")
    if raw.startswith(("\\\\", "//")):
        _raise_unsupported("UNC document paths are not permitted")
    candidate = Path(path)
    if str(candidate.drive).startswith("\\\\"):
        _raise_unsupported("UNC document paths are not permitted")
    if is_link_or_reparse(candidate):
        _raise_unsupported("symlink or reparse-point document paths are not permitted")
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise _privacy_validation_error("document path cannot be resolved", exc) from exc
    if not resolved.is_file():
        _raise_unsupported("document path is not an existing regular file")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise _privacy_validation_error("document path cannot be inspected", exc) from exc
    if size > MAX_DOCUMENT_BYTES:
        _raise_unsupported(
            f"document exceeds the {MAX_DOCUMENT_BYTES} byte safety limit"
        )
    return resolved


def _privacy_validation_error(message: str, exc: Exception) -> Any:
    from video_scribe.privacy.models import PrivacyValidationError

    return PrivacyValidationError(
        f"{message}: {exc.__class__.__name__}",
        reason_codes=(ReasonCode.UNSUPPORTED_FORMAT,),
        decision=PrivacyDecision.BLOCK,
    )


def _read_prefix(path: Path, length: int = 8192) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(length)
    except OSError as exc:
        raise _privacy_validation_error("document cannot be read", exc) from exc


def sniff_document_format(path: Path) -> str:
    """Sniff PDF/OOXML/text by magic bytes and enforce extension consistency."""
    suffix = path.suffix.casefold()
    prefix = _read_prefix(path)
    if prefix.startswith(_OLE2_MAGIC):
        _raise_unsupported("legacy OLE2 (doc/ppt/xls) documents are not supported")
    if prefix.startswith(_PDF_MAGIC):
        if suffix != ".pdf":
            _raise_unsupported("PDF content does not match its file extension")
        return "pdf"
    if prefix.startswith(_ZIP_MAGIC):
        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
        except (OSError, zipfile.BadZipFile) as exc:
            raise _privacy_validation_error("OOXML archive cannot be opened", exc) from exc
        if "[Content_Types].xml" not in names:
            _raise_unsupported("ZIP container is not a valid OOXML document")
        has_word = any(name.startswith("word/") for name in names)
        has_ppt = any(name.startswith("ppt/") for name in names)
        if has_word and not has_ppt:
            if suffix not in {".docx", ".docm"}:
                _raise_unsupported("DOCX content does not match its file extension")
            return "docx"
        if has_ppt and not has_word:
            if suffix not in {".pptx", ".pptm"}:
                _raise_unsupported("PPTX content does not match its file extension")
            return "pptx"
        _raise_unsupported("ZIP container does not contain a supported OOXML document")
    if b"\x00" in prefix:
        _raise_unsupported("binary content is not supported by the text adapter")
    if suffix in _DOCUMENT_SUFFIXES:
        _raise_unsupported("document content does not match its file extension")
    return "text"


def _normalize_zip_name(name: str) -> str:
    return name.replace("\\", "/").lstrip("/").casefold()


def _validate_zip_entry(info: zipfile.ZipInfo, seen_names: set[str]) -> None:
    name = info.filename
    if not name or "\x00" in name:
        _raise_unsupported("ZIP entry has an invalid name")
    if name.startswith(("/", "\\")) or _DRIVE_RE.match(name):
        _raise_unsupported("ZIP entry uses an absolute or drive-qualified path")
    normalized = name.replace("\\", "/")
    parts = normalized.split("/")
    if any(part == ".." for part in parts):
        _raise_unsupported("ZIP entry escapes its archive root")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        _raise_unsupported("ZIP entry is a Unix symlink")
    key = _normalize_zip_name(name)
    if key in seen_names:
        _raise_unsupported("ZIP archive contains duplicate normalized entry names")
    seen_names.add(key)


def _is_entity_node(node: Any) -> bool:
    entity_tag = getattr(etree, "Entity", None)
    entity_cls = getattr(etree, "_Entity", None)
    if entity_tag is not None and node.tag is entity_tag:
        return True
    return entity_cls is not None and isinstance(node, entity_cls)


def parse_hardened_xml(data: bytes, *, label: str = "XML") -> Any:
    """Parse XML without DTD/entity resolution and reject any DOCTYPE/entity."""
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(data, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        _raise_unsupported(f"{label} entry is not well-formed XML")
        raise AssertionError from exc
    if root is None:
        _raise_unsupported(f"{label} entry is empty")
    if bool(root.getroottree().docinfo.doctype):
        _raise_unsupported(f"{label} entry contains a DOCTYPE declaration")
    for node in root.iter():
        if _is_entity_node(node):
            _raise_unsupported(f"{label} entry contains an XML entity reference")
    return root


def _guard_finding(message: str) -> PrivacyFinding:
    return PrivacyFinding(
        finding_id="zip_guard_unsupported",
        source=SourceRef(job_id="document_zip_guard", source_id="zip_archive"),
        category=MarkCategory.UNKNOWN_MARK,
        confidence=1.0,
        detector_id="privacy.documents.zip",
        detector_version=_DETECTOR_VERSION,
        policy_reason=ReasonCode.UNSUPPORTED_FORMAT,
    )


def _fail_zip(message: str, findings: list[PrivacyFinding]) -> None:
    findings.append(_guard_finding(message))
    _raise_unsupported(message)


def _scan_zip_data(
    data: bytes,
    *,
    depth: int,
    max_depth: int,
    budget: _ZipBudget,
    seen_names: set[str],
    all_names: list[str],
    findings: list[PrivacyFinding],
    cancel_token: CancelToken | None,
    label: str,
) -> None:
    if depth > max_depth:
        _fail_zip("nested archive depth exceeds the safety limit", findings)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (OSError, zipfile.BadZipFile):
        _fail_zip(f"{label} is not a valid ZIP archive", findings)
        return
    with archive:
        for info in archive.infolist():
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            _validate_zip_entry(info, seen_names)
            all_names.append(info.filename)
            budget.remaining_entries -= 1
            if budget.remaining_entries < 0:
                _fail_zip("ZIP archive contains too many entries", findings)
            if info.is_dir():
                continue
            lowered = info.filename.casefold()
            collect = lowered.endswith((".xml", ".rels")) or lowered.endswith(
                tuple(_NESTED_ARCHIVE_SUFFIXES)
            )
            collected = bytearray()
            actual = 0
            try:
                with archive.open(info) as entry:
                    while True:
                        if cancel_token is not None:
                            cancel_token.raise_if_cancelled()
                        chunk = entry.read(_ZIP_CHUNK_BYTES)
                        if not chunk:
                            break
                        actual += len(chunk)
                        if actual > MAX_ENTRY_BYTES:
                            _fail_zip(
                                "ZIP entry exceeds the per-entry decompression limit",
                                findings,
                            )
                        budget.remaining_total_bytes -= len(chunk)
                        if budget.remaining_total_bytes < 0:
                            _fail_zip(
                                "ZIP archive exceeds the global decompression budget",
                                findings,
                            )
                        if collect:
                            collected.extend(chunk)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                _fail_zip(f"ZIP entry cannot be decompressed ({exc.__class__.__name__})", findings)
            if (
                actual > _RATIO_CHECK_BYTES
                and actual / max(1, int(info.compress_size)) > MAX_COMPRESSION_RATIO
            ):
                _fail_zip("ZIP entry exceeds the compression-ratio safety limit", findings)
            if not collect:
                continue
            payload = bytes(collected)
            if lowered.endswith((".xml", ".rels")):
                parse_hardened_xml(payload, label=info.filename)
            if lowered.endswith(tuple(_NESTED_ARCHIVE_SUFFIXES)):
                _scan_zip_data(
                    payload,
                    depth=depth + 1,
                    max_depth=max_depth,
                    budget=budget,
                    seen_names=set(),
                    all_names=all_names,
                    findings=findings,
                    cancel_token=cancel_token,
                    label=info.filename,
                )


def validate_zip_archive_safety(
    path_or_bytes: Path | bytes | bytearray | memoryview,
    *,
    max_depth: int = MAX_ZIP_DEPTH,
    budget: _ZipBudget | None = None,
    cancel_token: CancelToken | None = None,
) -> tuple[list[str], list[PrivacyFinding]]:
    """Stream-validate a ZIP/OOXML archive against bombs, traversal, and XXE."""
    findings: list[PrivacyFinding] = []
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        data = bytes(path_or_bytes)
    else:
        path = validate_document_path(Path(path_or_bytes))
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise _privacy_validation_error("ZIP archive cannot be read", exc) from exc
    shared_budget = budget if budget is not None else _ZipBudget()
    names: list[str] = []
    _scan_zip_data(
        data,
        depth=0,
        max_depth=max_depth,
        budget=shared_budget,
        seen_names=set(),
        all_names=names,
        findings=findings,
        cancel_token=cancel_token,
        label="ZIP archive",
    )
    return names, findings


def _policy_config(policy_engine: PolicyEvaluatorProtocol) -> Any:
    return getattr(policy_engine, "config", None)


def _is_strict_or_offline(policy_engine: PolicyEvaluatorProtocol) -> bool:
    mode = getattr(_policy_config(policy_engine), "mode", PrivacyMode.STANDARD)
    return mode in {PrivacyMode.STRICT, PrivacyMode.OFFLINE}


def detector_unavailable_result(
    source_format: str,
    dependency: str,
    *,
    job_id: str,
    source_id: str,
    policy_engine: PolicyEvaluatorProtocol,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
) -> DocumentAdapterResult:
    """Build a fail-closed result when an optional document detector is missing."""
    source = SourceRef(job_id=job_id, source_id=source_id)
    finding = PrivacyFinding(
        finding_id=f"{source_id}_detector_unavailable",
        source=source,
        category=MarkCategory.UNKNOWN_MARK,
        confidence=0.0,
        detector_id="privacy.documents.detector",
        detector_version=_DETECTOR_VERSION,
        policy_reason=ReasonCode.DETECTOR_UNAVAILABLE,
    )
    decision = (
        PrivacyDecision.LOCAL_ONLY
        if _is_strict_or_offline(policy_engine)
        else PrivacyDecision.REVIEW
    )
    return DocumentAdapterResult(
        source_format=source_format,
        blocks=(),
        findings=(finding,),
        decision=decision,
        reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,),
        metadata_summary={"missing_dependency": dependency},
        hidden_content_types=(),
        detector_unavailable=True,
    )


@dataclass(slots=True)
class InspectionContext:
    """Per-document finding and projection accumulator."""

    job_id: str
    source_id: str
    policy_engine: PolicyEvaluatorProtocol
    source_classification: SourceClassification = SourceClassification.UNKNOWN
    authorization: AuthorizationRecord | None = None
    findings: list[PrivacyFinding] = field(default_factory=list)
    hidden_content_types: list[str] = field(default_factory=list)
    metadata_summary: dict[str, str] = field(default_factory=dict)
    _counter: int = 0

    def source(self, page_index: int | None = None) -> SourceRef:
        return SourceRef(
            job_id=self.job_id,
            source_id=self.source_id,
            page_index=page_index,
        )

    def _next_finding_id(self) -> str:
        self._counter += 1
        return f"{self.source_id}_doc_{self._counter:04d}"

    def add_finding(
        self,
        category: MarkCategory,
        *,
        detector_id: str,
        reason: ReasonCode | None = None,
        confidence: float | None = 0.98,
        page_index: int | None = None,
        bbox_norm: NormBBox | None = None,
        text_span: tuple[int, int] | None = None,
        hidden_type: str | None = None,
    ) -> PrivacyFinding:
        finding = PrivacyFinding(
            finding_id=self._next_finding_id(),
            source=self.source(page_index),
            category=category,
            confidence=confidence,
            detector_id=detector_id,
            detector_version=_DETECTOR_VERSION,
            bbox_norm=bbox_norm,
            text_span=text_span,
            policy_reason=reason,
        )
        self.findings.append(finding)
        if hidden_type is not None:
            self.add_hidden_type(hidden_type)
        return finding

    def add_hidden_type(self, hidden_type: str) -> None:
        if hidden_type and hidden_type not in self.hidden_content_types:
            self.hidden_content_types.append(hidden_type)

    def absorb(
        self,
        finding: PrivacyFinding,
        *,
        source: SourceRef | None = None,
        detector_prefix: str | None = None,
    ) -> PrivacyFinding:
        updates: dict[str, Any] = {"finding_id": self._next_finding_id()}
        if source is not None:
            updates["source"] = source
        if detector_prefix is not None:
            updates["detector_id"] = f"{detector_prefix}:{finding.detector_id}"
        clone = finding.model_copy(update=updates)
        self.findings.append(clone)
        return clone

    def evaluate(self) -> tuple[PrivacyDecision, tuple[ReasonCode, ...]]:
        evaluation = self.policy_engine.evaluate_findings(
            self.findings,
            source_classification=self.source_classification,
            authorization=self.authorization,
        )
        return evaluation.decision, evaluation.reason_codes

    def finalize(
        self,
        source_format: str,
        blocks: Iterable[DocumentBlock] = (),
        *,
        force_block: bool = False,
        review_floor: bool = False,
        extra_reason: ReasonCode | None = None,
    ) -> DocumentAdapterResult:
        decision, reasons = self.evaluate()
        reason_list = list(reasons)
        if force_block:
            decision = merge_decisions(decision, PrivacyDecision.BLOCK)
        if review_floor:
            decision = merge_decisions(decision, PrivacyDecision.REVIEW)
        if extra_reason is not None and extra_reason not in reason_list:
            reason_list.append(extra_reason)
        projected = tuple(blocks)
        if decision == PrivacyDecision.BLOCK:
            projected = ()
        return DocumentAdapterResult(
            source_format=source_format,
            blocks=projected,
            findings=tuple(self.findings),
            decision=decision,
            reason_codes=tuple(dict.fromkeys(reason_list)),
            metadata_summary=dict(self.metadata_summary),
            hidden_content_types=tuple(dict.fromkeys(self.hidden_content_types)),
        )


def semantic_context_from_policy(
    policy_engine: PolicyEvaluatorProtocol,
) -> SemanticDetectionContext:
    config = _policy_config(policy_engine)
    semantic = getattr(config, "semantic", None)
    checks = getattr(config, "checks", None)
    multilingual = bool(getattr(checks, "multilingual_semantic", True))
    languages = (
        tuple(getattr(semantic, "enabled_languages", ()) or ()) if multilingual else ()
    )
    raw_conf = getattr(semantic, "min_confidence_for_auto_redact", 0.75)
    return SemanticDetectionContext(
        semantic_policy=semantic,
        dictionary=None,
        enabled_languages=languages,
        multilingual_enabled=multilingual,
        min_confidence_for_auto_redact=float(0.75 if raw_conf is None else raw_conf),
    )


_SEMANTIC_DETECTOR = CompositeSemanticDetector()


def detect_and_absorb_text(
    context: InspectionContext,
    detector: CompositeSemanticDetector,
    text: str,
    *,
    source: SourceRef,
) -> None:
    """Run the composite semantic detector over projected visible text."""
    if not text.strip():
        return
    findings = detector.detect_text_findings(
        text,
        source=source,
        context=semantic_context_from_policy(context.policy_engine),
    )
    for finding in findings:
        context.absorb(finding, source=source, detector_prefix="privacy.documents")


def archive_rejected_result(
    context: InspectionContext,
    source_format: str,
    exc: BaseException,
) -> DocumentAdapterResult:
    """Fail closed when archive hardening rejects an OOXML container."""
    context.add_finding(
        MarkCategory.UNKNOWN_MARK,
        detector_id="privacy.documents.zip",
        reason=ReasonCode.UNSUPPORTED_FORMAT,
        confidence=1.0,
    )
    return context.finalize(
        source_format,
        (),
        force_block=True,
        extra_reason=ReasonCode.UNSUPPORTED_FORMAT,
    )


def _unsupported_format_result(
    context: InspectionContext,
    source_format: str,
    message: str,
    *,
    review_only: bool = False,
) -> DocumentAdapterResult:
    context.add_finding(
        MarkCategory.UNKNOWN_MARK,
        detector_id="privacy.documents.format",
        reason=ReasonCode.UNSUPPORTED_FORMAT,
        confidence=1.0,
    )
    return context.finalize(
        source_format,
        (),
        force_block=not review_only,
        review_floor=review_only,
        extra_reason=ReasonCode.UNSUPPORTED_FORMAT,
    )


def inspect_and_project_document(
    path: Path,
    *,
    job_id: str,
    source_id: str,
    policy_engine: PolicyEvaluatorProtocol,
    source_classification: SourceClassification = SourceClassification.UNKNOWN,
    authorization: AuthorizationRecord | None = None,
    cancel_token: CancelToken | None = None,
) -> DocumentAdapterResult:
    """Secure native document inspection and whitelist text projection entrypoint."""
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    context = InspectionContext(
        job_id=job_id,
        source_id=source_id,
        policy_engine=policy_engine,
        source_classification=source_classification,
        authorization=authorization,
    )
    source_format = "unknown"
    try:
        validated = validate_document_path(Path(path))
        source_format = sniff_document_format(validated)
    except Exception as exc:
        reason = getattr(exc, "reason_codes", ())
        if ReasonCode.UNSUPPORTED_FORMAT not in reason:
            raise
        return _unsupported_format_result(context, source_format, str(exc))
    if source_format == "pdf":
        from video_scribe.privacy.adapters import pdf as pdf_adapter

        return pdf_adapter.inspect_pdf(
            validated,
            context=context,
            cancel_token=cancel_token,
        )
    if source_format == "docx":
        from video_scribe.privacy.adapters import docx as docx_adapter

        return docx_adapter.inspect_docx(
            validated,
            context=context,
            cancel_token=cancel_token,
        )
    if source_format == "pptx":
        from video_scribe.privacy.adapters import pptx as pptx_adapter

        return pptx_adapter.inspect_pptx(
            validated,
            context=context,
            cancel_token=cancel_token,
        )
    from video_scribe.privacy.adapters import text as text_adapter

    return text_adapter.inspect_text(
        validated,
        context=context,
        cancel_token=cancel_token,
    )


def make_block(
    *,
    block_id: str,
    block_type: Any,
    text: str = "",
    heading_level: int | None = None,
    table_headers: Sequence[str] = (),
    table_rows: Sequence[Sequence[str]] = (),
    code_language: str | None = None,
) -> DocumentBlock:
    """Construct a deterministic projected block."""
    return DocumentBlock(
        block_id=block_id,
        block_type=block_type,
        text=text,
        heading_level=heading_level,
        table_headers=list(table_headers),
        table_rows=[list(row) for row in table_rows],
        code_language=code_language,
    )
