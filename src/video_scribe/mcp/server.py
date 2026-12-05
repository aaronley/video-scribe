"""Built-in zero-dependency MCP Server speaking JSON-RPC 2.0 over binary stdio."""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

from video_scribe import __version__
from video_scribe.batch import SUPPORTED_VIDEO_EXTENSIONS
from video_scribe.config import (
    PROVIDER_OR_PRESET_NAMES,
    PROVIDER_PRESETS,
    AppConfig,
    PrivacyConfig,
    RecognitionConfig,
    _clamp_non_media_profile_flags,
    _fail_closed_privacy_config,
    _tightest_processing_profile,
    merge_privacy_configs,
    resolve_provider_or_preset,
    tighten_with_org_policy,
)
from video_scribe.export.report import SUPPORTED_REPORT_LOCALES
from video_scribe.ingest.dewarp import DEWARP_MODES
from video_scribe.ingest.images import ALL_IMAGE_EXTENSIONS, IMAGE_SORT_MODES
from video_scribe.ingest.subtitles import redact_secrets
from video_scribe.pipeline import PipelineError, VideoScribePipeline, _plain_job_dir_name
from video_scribe.privacy import PrivacyGateway, PrivacyPolicyEngine
from video_scribe.privacy.governance import (
    IDENTITY_TRUST_NOTE,
    load_active_org_policy_with_status,
    resolve_identity_trust_tier,
)
from video_scribe.recognition.openai_vlm import check_vlm_endpoint
from video_scribe.schemas.export import ExportFormat
from video_scribe.schemas.privacy import (
    AuthorizationRecord,
    PrivacyDecision,
    ProcessingProfile,
    ReasonCode,
    RequestPurpose,
)
from video_scribe.schemas.video import MotionMode

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MiB

_Framing = Literal["ndjson", "content_length"]
_DRAIN_CHUNK_BYTES = 64 * 1024
_ENHANCE_MODES = ("auto", "on", "off")
_SOURCE_KINDS = ("auto", "video", "images")
_REVISE_MODES = ("plan_only", "apply_patch", "vlm")
_SUBTITLE_MODES = ("off", "auto")


class MCPToolError(RuntimeError):
    """Raised when an MCP tool call receives invalid arguments or hits a policy violation."""


class MCPPrivacyFilter:
    """Redact local paths and gate privacy-job resources for MCP clients."""

    _PATH_KEYS = frozenset(
        {
            "work_dir",
            "output_dir",
            "root_dir",
            "plan_path",
            "keyframe_paths",
            "keyframe_path",
            "roi_preview_path",
            "provenance_path",
            "report_path",
            "manifest_path",
            "source_path",
            "source_inputs",
            "rel_path",
            "path",
        }
    )
    _OPAQUE_KEYS = frozenset(
        {"source_display", "source_name", "title", "chapter_title", "child_job_id"}
    )
    _ABSOLUTE_PATH_RE = re.compile(
        r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|]+"
        r"|\\\\[^\s\"'<>|]+"
        r"|(?<![A-Za-z0-9_.-])/(?:Users|home|tmp|var|etc|root|opt|private|mnt)/[^\s\"'<>|]*)",
        re.IGNORECASE,
    )
    _EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

    def __init__(
        self,
        *,
        config: AppConfig,
        work_root: Path,
        output_root: Path,
        secrets: Sequence[str] = (),
    ) -> None:
        self._config = config
        self._work_root = work_root
        self._output_root = output_root
        self._secrets = tuple(secrets)

    def effective_privacy(self) -> Any:
        """Return the org-locked effective policy (fail closed on corruption)."""
        privacy = self._config.privacy
        try:
            from video_scribe.config import (
                _fail_closed_privacy_config,
                tighten_with_org_policy,
            )
            from video_scribe.privacy.governance import (
                load_active_org_policy_with_status,
            )

            locked, status = load_active_org_policy_with_status()
            if status.locked_failure:
                privacy = _fail_closed_privacy_config()
            elif locked is not None:
                privacy = tighten_with_org_policy(privacy, locked)
        except Exception:
            privacy = _fail_closed_privacy_config()
        return privacy

    @property
    def enabled(self) -> bool:
        privacy = self.effective_privacy()
        return bool(privacy.enabled) or privacy.mode.value == "offline"

    def job_is_private(self, job_id: str) -> bool:
        if not job_id:
            return False
        job_dir = (self._work_root / job_id).resolve()
        if not job_dir.is_relative_to(self._work_root.resolve()):
            return False
        if (job_dir / "privacy").is_dir():
            return True
        items_dir = job_dir / "items"
        if items_dir.is_dir():
            child_ids: set[str] = set()
            manifest_path = job_dir / "batch_manifest.json"
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    manifest = None
                if isinstance(manifest, dict):
                    for item in manifest.get("items") or []:
                        if not isinstance(item, dict):
                            continue
                        child_id = item.get("child_job_id") or item.get("job_id")
                        if isinstance(child_id, str) and child_id:
                            child_ids.add(child_id)
            try:
                child_ids.update(
                    child.name for child in items_dir.iterdir() if child.is_dir()
                )
            except OSError:
                pass
            for child_id in child_ids:
                child_dir = (items_dir / child_id).resolve()
                if not child_dir.is_relative_to(job_dir):
                    continue
                if (child_dir / "privacy").is_dir():
                    return True
                if not (child_dir / "state.db").is_file():
                    continue
                try:
                    from video_scribe.state.store import JobStore

                    if JobStore(child_dir).load_privacy_job(child_id) is not None:
                        return True
                except Exception:
                    continue
        if not (job_dir / "state.db").is_file():
            return False
        try:
            from video_scribe.state.store import JobStore

            return JobStore(job_dir).load_privacy_job(job_id) is not None
        except Exception:
            return False

    def redact_text(self, text: str) -> str:
        cleaned = redact_secrets(text, list(self._secrets))
        if not self.enabled:
            return cleaned
        cleaned = self._EMAIL_RE.sub("[email-redacted]", cleaned)
        lines = []
        for line in cleaned.splitlines():
            if self._ABSOLUTE_PATH_RE.search(line.strip()):
                lines.append("[local content redacted]")
            else:
                lines.append(line)
        return "\n".join(lines)

    def _scrub_value(self, value: Any, *, private: bool) -> Any:
        if isinstance(value, str):
            if private and self._ABSOLUTE_PATH_RE.search(value.strip()):
                return "[local-path-redacted]"
            text = redact_secrets(value, list(self._secrets))
            if private:
                text = self._EMAIL_RE.sub("[email-redacted]", text)
            return text
        if isinstance(value, list):
            return [self._scrub_value(item, private=private) for item in value]
        if isinstance(value, dict):
            scrubbed: dict[str, Any] = {}
            for key, item in value.items():
                key_text = str(key)
                if private and key_text in self._PATH_KEYS:
                    continue
                if private and key_text in self._OPAQUE_KEYS:
                    scrubbed[key_text] = "privacy-protected-source"
                    continue
                scrubbed[key_text] = self._scrub_value(item, private=private)
            return scrubbed
        return value

    def filter_tool_result(self, tool_name: str, result: Any) -> Any:
        job_id = str(result.get("job_id") or "") if isinstance(result, dict) else ""
        is_enabled = self.enabled
        private = is_enabled or (self.job_is_private(job_id) if job_id else False)
        if not is_enabled and not private:
            return result
        if not isinstance(result, dict):
            return self._scrub_value(result, private=False)
        if tool_name == "video_scribe_list_jobs":
            payload = dict(result)
            jobs = []
            for item in payload.get("jobs") or []:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("job_id") or "")
                jobs.append(
                    self._scrub_value(
                        item, private=is_enabled or self.job_is_private(item_id)
                    )
                )
            payload["jobs"] = jobs
            payload.pop("work_root", None)
            return self._scrub_value(payload, private=False)
        if tool_name == "video_scribe_batch_extract":
            private = private or bool(result.get("collection_id"))
        return self._scrub_value(result, private=private)

    def _load_private_document_view(self, job_id: str) -> Any:
        from video_scribe.state.store import JobStore

        try:
            document = JobStore(self._work_root / job_id).load_merged_document()
        except Exception:
            return None
        return document.privacy_view if document is not None else None

    def _authorization_allows_resource_read(self, job_dir: Path, job_id: str) -> bool:
        db_path = job_dir / "state.db"
        if not db_path.is_file():
            return False
        try:
            connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "SELECT payload_json, revoked_at_utc FROM privacy_authorizations "
                    "WHERE job_id = ?",
                    (job_id,),
                ).fetchall()
            finally:
                connection.close()
        except Exception:
            return False
        now = datetime.now(UTC)
        for row in rows:
            if row["revoked_at_utc"]:
                continue
            try:
                record = AuthorizationRecord.model_validate_json(row["payload_json"])
                expires = datetime.fromisoformat(
                    record.expires_at_utc.replace("Z", "+00:00")
                )
            except Exception:
                continue
            if expires.tzinfo is None or expires <= now:
                continue
            if RequestPurpose.MCP_RESOURCE_READ in record.allowed_purposes:
                return True
        return False

    def _resource_gate_error(self, job_id: str) -> str | None:
        job_dir = (self._work_root / job_id).resolve()
        if not job_dir.is_relative_to(self._work_root.resolve()):
            return "AUTHORIZATION_MISSING: invalid job scope"
        try:
            from video_scribe.state.store import JobStore

            record = JobStore(job_dir).load_privacy_job(job_id)
        except Exception:
            return "AUTHORIZATION_MISSING: privacy state unavailable"
        if record is None:
            return "AUTHORIZATION_MISSING: no privacy job record"
        state = str(record.get("state") or "")
        if state not in {
            "COMPLETE",
            "RESPONSE_COMMITTED",
            "APPROVED",
            "CANDIDATE_READY",
        }:
            return f"AUTHORIZATION_MISSING: privacy job state {state}"
        engine = PrivacyPolicyEngine(self.effective_privacy())
        if str(record.get("policy_fingerprint") or "") != engine.policy_fingerprint:
            return "STALE_POLICY: privacy policy fingerprint mismatch"
        view = self._load_private_document_view(job_id)
        if view is not None and str(getattr(view, "origin_kind", "")) == (
            "untrusted_external_import"
        ):
            return "UNTRUSTED_EXTERNAL_IMPORT: imported documents are not readable"
        if not self._authorization_allows_resource_read(job_dir, job_id):
            return "AUTHORIZATION_MISSING: no active MCP resource authorization"
        return None

    def filter_resource(
        self, kind: str, job_id: str | None, text: str
    ) -> str:
        is_enabled = self.enabled
        private = is_enabled or bool(job_id and self.job_is_private(job_id))
        if kind == "jobs":
            try:
                payload = json.loads(text)
            except ValueError:
                return self.redact_text(text)
            if isinstance(payload, dict):
                payload.pop("work_root", None)
                payload["jobs"] = [
                    self._scrub_value(
                        item,
                        private=is_enabled
                        or self.job_is_private(str(item.get("job_id") or "")),
                    )
                    for item in payload.get("jobs") or []
                    if isinstance(item, dict)
                ]
                return json.dumps(
                    self._scrub_value(payload, private=False), ensure_ascii=False, indent=2
                )
            return self.redact_text(text)
        if not private:
            return text
        if self.effective_privacy().mode.value == "offline":
            raise MCPToolError("OFFLINE_MODE: privacy resources are unavailable offline")
        if not job_id:
            raise MCPToolError("AUTHORIZATION_MISSING: job scope is required")
        gate_error = self._resource_gate_error(job_id)
        if gate_error is not None:
            raise MCPToolError(gate_error)
        if kind == "provenance":
            raise MCPToolError("PROTECTED_MARK: provenance is local-restricted")
        view = self._load_private_document_view(job_id)
        if view is None or getattr(view, "view_kind", "") != "sanitized":
            raise MCPToolError("AUTHORIZATION_MISSING: no sanitized privacy view")
        if bool(getattr(view, "restored", False)):
            raise MCPToolError("AUTHORIZATION_MISSING: restored views are local-only")
        if not bool(getattr(view, "shareable_external", False)):
            raise MCPToolError("AUTHORIZATION_MISSING: view is not shareable externally")
        if kind == "manifest":
            return json.dumps(
                {
                    "job_id": job_id,
                    "privacy": "protected",
                    "summary": "Local manifest hidden for privacy job.",
                },
                ensure_ascii=False,
                indent=2,
            )
        if kind == "document":
            return self.redact_text(text)
        return self.redact_text(text)


def _accepts_keyword(func: Callable[..., Any], name: str) -> bool:
    """True when ``func`` declares ``name`` or accepts arbitrary keyword args."""
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _collect_known_secrets(*extra: str) -> list[str]:
    candidates: list[str] = []
    for item in extra:
        cleaned = (item or "").strip()
        if cleaned:
            candidates.append(cleaned)
    for env_key in ("VIDEO_SCRIBE_VLM_API_KEY", "OPENAI_API_KEY"):
        value = os.environ.get(env_key, "").strip()
        if value:
            candidates.append(value)
    return list(dict.fromkeys(candidates))


def _is_valid_jsonrpc_id(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, float))


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _normalize_locale(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(
            f"Unsupported report language {value!r}; supported: "
            f"{', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    norm = value.strip().lower().replace("_", "-").split("-", 1)[0]
    if norm not in SUPPORTED_REPORT_LOCALES:
        raise MCPToolError(
            f"Unsupported report language {value!r}; supported: "
            f"{', '.join(SUPPORTED_REPORT_LOCALES)}"
        )
    return norm


def _normalize_processing_profile(value: Any) -> ProcessingProfile | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(
            "processing_profile must be one of sanitized_media, structured_only, "
            "task_minimal, local_only"
        )
    try:
        return ProcessingProfile(value.strip().lower())
    except ValueError as exc:
        raise MCPToolError(
            "processing_profile must be one of sanitized_media, structured_only, "
            "task_minimal, local_only"
        ) from exc


def _normalize_optional_choice(
    value: Any,
    allowed: Sequence[str],
    field_name: str,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(
            f"Invalid {field_name} {value!r}; expected one of: {', '.join(allowed)}"
        )
    norm = value.strip().lower()
    if norm not in allowed:
        raise MCPToolError(
            f"Invalid {field_name} {value!r}; expected one of: {', '.join(allowed)}"
        )
    return norm


def _normalize_choice(value: Any, allowed: Sequence[str], field_name: str) -> str:
    norm = _normalize_optional_choice(value, allowed, field_name)
    if norm is None:
        raise MCPToolError(
            f"{field_name} is required; expected one of: {', '.join(allowed)}"
        )
    return norm


def _normalize_mode(value: Any) -> MotionMode:
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError("Invalid mode; use auto, page, or scroll")
    try:
        return MotionMode(value.strip().lower())
    except ValueError as exc:
        raise MCPToolError(
            f"Invalid mode {value!r}; use auto, page, or scroll"
        ) from exc


_MAX_RESOURCE_BYTES = 2 * 1024 * 1024  # 2 MiB
_RESOURCE_TRUNCATION_SUFFIX = "\n\n[truncated at 2 MiB]"


def _export_format_values() -> list[str]:
    return [fmt.value for fmt in ExportFormat]


def _normalize_formats(value: Any) -> list[ExportFormat] | None:
    allowed = ", ".join(_export_format_values())
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise MCPToolError(f"formats must be a non-empty list of: {allowed}")
    parsed: list[ExportFormat] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise MCPToolError(f"Invalid export format {item!r}; use one of: {allowed}")
        try:
            parsed.append(ExportFormat(item.strip().lower()))
        except ValueError as exc:
            raise MCPToolError(
                f"Invalid export format {item!r}; use one of: {allowed}"
            ) from exc
    return parsed


def _optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPToolError(f"{field_name} must be a string")
    stripped = value.strip()
    return stripped or None


def _optional_bool(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise MCPToolError(f"{field_name} must be a boolean")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise MCPToolError(f"{field_name} must be a boolean")
    return value


def _to_json_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise MCPToolError(f"Unexpected result type: {type(obj).__name__}")


def _build_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "video_scribe_inspect",
            "description": (
                "Probe video metadata, auto-detect document ROI, motion mode, and "
                "estimate keyframe/batch/token counts without calling a VLM."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "video_path": {
                        "type": "string",
                        "description": "Path to the screen-recording video file.",
                    },
                    "roi_preview_path": {
                        "type": ["string", "null"],
                        "description": "Optional output PNG path for annotated ROI preview.",
                    },
                },
                "required": ["video_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_scan",
            "description": (
                "Run zero-VLM offline keyframe extraction or photo ingestion and "
                "write batches_plan.json."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "source_path": {
                        "type": "string",
                        "description": "Video file, image file, or directory of document photos.",
                    },
                    "source_kind": {
                        "type": "string",
                        "enum": list(_SOURCE_KINDS),
                        "default": "auto",
                    },
                    "job_id": {"type": ["string", "null"]},
                    "mode": {
                        "type": "string",
                        "enum": ["auto", "page", "scroll"],
                        "default": "auto",
                    },
                    "sort": {
                        "type": "string",
                        "enum": list(IMAGE_SORT_MODES),
                        "default": "auto",
                    },
                    "recursive": {"type": "boolean", "default": False},
                    "dedup_burst": {"type": ["boolean", "null"]},
                    "dewarp": {
                        "type": ["string", "null"],
                        "enum": [*DEWARP_MODES, None],
                    },
                },
                "required": ["source_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_extract",
            "description": (
                "Extract structured Markdown/Word/JSON documents from a video or "
                "ordered document photo set, optionally generating the inspection report."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "source_path": {
                        "type": "string",
                        "description": "Video file, image file, or directory of document photos.",
                    },
                    "source_kind": {
                        "type": "string",
                        "enum": list(_SOURCE_KINDS),
                        "default": "auto",
                    },
                    "job_id": {"type": ["string", "null"]},
                    "output_dir": {"type": ["string", "null"]},
                    "mode": {
                        "type": "string",
                        "enum": ["auto", "page", "scroll"],
                        "default": "auto",
                    },
                    "sort": {
                        "type": "string",
                        "enum": list(IMAGE_SORT_MODES),
                        "default": "auto",
                    },
                    "recursive": {"type": "boolean", "default": False},
                    "formats": {
                        "type": ["array", "null"],
                        "items": {"type": "string", "enum": _export_format_values()},
                    },
                    "enhance": {
                        "type": ["string", "null"],
                        "enum": [*_ENHANCE_MODES, None],
                    },
                    "dewarp": {
                        "type": ["string", "null"],
                        "enum": [*DEWARP_MODES, None],
                    },
                    "dedup_burst": {"type": ["boolean", "null"]},
                    "provider": {
                        "type": ["string", "null"],
                        "enum": [*PROVIDER_OR_PRESET_NAMES, None],
                    },
                    "base_url": {"type": ["string", "null"]},
                    "model": {"type": ["string", "null"]},
                    "processing_profile": {
                        "type": ["string", "null"],
                        "description": (
                            "Privacy processing profile: sanitized_media (A, sanitized "
                            "frames may egress), structured_only (B, zero media; "
                            "structured text only), task_minimal (C, zero media; "
                            "minimum task text), local_only (D, offline; no egress)."
                        ),
                        "enum": [
                            "sanitized_media",
                            "structured_only",
                            "task_minimal",
                            "local_only",
                            None,
                        ],
                    },
                    "generate_report": {"type": "boolean", "default": True},
                    "lang": {
                        "type": "string",
                        "enum": list(SUPPORTED_REPORT_LOCALES),
                        "default": "zh",
                    },
                },
                "required": ["source_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_batch_extract",
            "description": (
                "Batch-extract a directory containing videos and/or photo folders "
                "into one unified multi-chapter document and collection provenance."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "input_dir": {
                        "type": "string",
                        "description": "Directory containing videos and/or photo subdirectories.",
                    },
                    "job_id": {"type": ["string", "null"]},
                    "title": {"type": ["string", "null"]},
                    "output_dir": {"type": ["string", "null"]},
                    "recursive": {"type": "boolean", "default": False},
                    "mode": {
                        "type": "string",
                        "enum": ["auto", "page", "scroll"],
                        "default": "auto",
                    },
                    "sort": {
                        "type": "string",
                        "enum": list(IMAGE_SORT_MODES),
                        "default": "auto",
                    },
                    "formats": {
                        "type": ["array", "null"],
                        "items": {"type": "string", "enum": _export_format_values()},
                    },
                    "enhance": {
                        "type": ["string", "null"],
                        "enum": [*_ENHANCE_MODES, None],
                    },
                    "dewarp": {
                        "type": ["string", "null"],
                        "enum": [*DEWARP_MODES, None],
                    },
                    "dedup_burst": {"type": ["boolean", "null"]},
                    "subtitles": {
                        "type": "string",
                        "enum": list(_SUBTITLE_MODES),
                        "default": "off",
                    },
                    "asr_model": {"type": ["string", "null"]},
                    "include_toc": {"type": "boolean", "default": True},
                    "generate_report": {"type": "boolean", "default": True},
                    "lang": {
                        "type": "string",
                        "enum": list(SUPPORTED_REPORT_LOCALES),
                        "default": "zh",
                    },
                    "continue_on_error": {"type": "boolean", "default": False},
                    "provider": {
                        "type": ["string", "null"],
                        "enum": [*PROVIDER_OR_PRESET_NAMES, None],
                    },
                    "base_url": {"type": ["string", "null"]},
                    "model": {"type": ["string", "null"]},
                    "processing_profile": {
                        "type": ["string", "null"],
                        "description": (
                            "Privacy processing profile: sanitized_media (A, sanitized "
                            "frames may egress), structured_only (B, zero media; "
                            "structured text only), task_minimal (C, zero media; "
                            "minimum task text), local_only (D, offline; no egress)."
                        ),
                        "enum": [
                            "sanitized_media",
                            "structured_only",
                            "task_minimal",
                            "local_only",
                            None,
                        ],
                    },
                },
                "required": ["input_dir"],
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_check_vlm",
            "description": (
                "Check that the configured VLM or sidecar endpoint is reachable "
                "and serves the requested model."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "provider": {
                        "type": ["string", "null"],
                        "enum": [*PROVIDER_OR_PRESET_NAMES, None],
                    },
                    "base_url": {"type": ["string", "null"]},
                    "model": {"type": ["string", "null"]},
                    "processing_profile": {
                        "type": ["string", "null"],
                        "description": (
                            "Privacy processing profile: sanitized_media (A, sanitized "
                            "frames may egress), structured_only (B, zero media; "
                            "structured text only), task_minimal (C, zero media; "
                            "minimum task text), local_only (D, offline; no egress)."
                        ),
                        "enum": [
                            "sanitized_media",
                            "structured_only",
                            "task_minimal",
                            "local_only",
                            None,
                        ],
                    },
                    "timeout_sec": {"type": "number", "default": 10.0, "exclusiveMinimum": 0},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_report",
            "description": (
                "Generate the offline interactive inspection_report.html for an "
                "existing extracted job."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": ["string", "null"]},
                    "work_dir": {"type": ["string", "null"]},
                    "output_dir": {"type": ["string", "null"]},
                    "embed_keyframes": {"type": "boolean", "default": False},
                    "lang": {
                        "type": "string",
                        "enum": list(SUPPORTED_REPORT_LOCALES),
                        "default": "zh",
                    },
                    "processing_profile": {
                        "type": ["string", "null"],
                        "description": (
                            "Privacy processing profile: sanitized_media (A, sanitized "
                            "frames may egress), structured_only (B, zero media; "
                            "structured text only), task_minimal (C, zero media; "
                            "minimum task text), local_only (D, offline; no egress)."
                        ),
                        "enum": [
                            "sanitized_media",
                            "structured_only",
                            "task_minimal",
                            "local_only",
                            None,
                        ],
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_revise",
            "description": (
                "Plan a revision, apply an offline revision patch, or run VLM "
                "re-recognition on flagged blocks for an existing single-source job."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": list(_REVISE_MODES),
                    },
                    "job_id": {"type": ["string", "null"]},
                    "work_dir": {"type": ["string", "null"]},
                    "review_path": {"type": ["string", "null"]},
                    "patch_path": {"type": ["string", "null"]},
                    "output_dir": {"type": ["string", "null"]},
                    "formats": {
                        "type": ["array", "null"],
                        "items": {"type": "string", "enum": _export_format_values()},
                    },
                    "no_export": {"type": "boolean", "default": False},
                    "no_report": {"type": "boolean", "default": False},
                    "lang": {
                        "type": "string",
                        "enum": list(SUPPORTED_REPORT_LOCALES),
                        "default": "zh",
                    },
                    "provider": {
                        "type": ["string", "null"],
                        "enum": [*PROVIDER_OR_PRESET_NAMES, None],
                    },
                    "base_url": {"type": ["string", "null"]},
                    "model": {"type": ["string", "null"]},
                    "processing_profile": {
                        "type": ["string", "null"],
                        "description": (
                            "Privacy processing profile: sanitized_media (A, sanitized "
                            "frames may egress), structured_only (B, zero media; "
                            "structured text only), task_minimal (C, zero media; "
                            "minimum task text), local_only (D, offline; no egress)."
                        ),
                        "enum": [
                            "sanitized_media",
                            "structured_only",
                            "task_minimal",
                            "local_only",
                            None,
                        ],
                    },
                },
                "required": ["mode"],
                "additionalProperties": False,
            },
        },
        {
            "name": "video_scribe_list_jobs",
            "description": (
                "List single-source and batch-collection jobs under work_root "
                "read-only without modifying job directories or creating state.db."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "work_root": {"type": ["string", "null"]},
                },
                "additionalProperties": False,
            },
        },
    ]


class VideoScribeMCPServer:
    """Zero-dependency JSON-RPC 2.0 MCP server over binary stdio."""

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        work_root: Path | str = Path("work"),
        output_root: Path | str = Path("output"),
        allowed_roots: Sequence[Path | str] = (),
        stdin_stream: BinaryIO | None = None,
        stdout_stream: BinaryIO | None = None,
        pipeline_factory: Callable[..., Any] | None = None,
        vlm_checker: Callable[..., Any] | None = None,
    ) -> None:
        self._config = config if config is not None else AppConfig()
        self._work_root = Path(work_root)
        self._output_root = Path(output_root)
        self._allowed_roots: tuple[Path, ...] = tuple(
            Path(root).resolve() for root in allowed_roots
        )
        self._stdin: BinaryIO = stdin_stream if stdin_stream is not None else sys.stdin.buffer
        self._stdout: BinaryIO = stdout_stream if stdout_stream is not None else sys.stdout.buffer
        self._active_framing: _Framing | None = None
        self._pipeline_factory = pipeline_factory
        self._vlm_checker = vlm_checker
        self._privacy_filter = MCPPrivacyFilter(
            config=self._config,
            work_root=self._work_root,
            output_root=self._output_root,
            secrets=tuple(self._known_secrets()),
        )
        self._tools = _build_tool_definitions()
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "video_scribe_inspect": self._tool_inspect,
            "video_scribe_scan": self._tool_scan,
            "video_scribe_extract": self._tool_extract,
            "video_scribe_batch_extract": self._tool_batch_extract,
            "video_scribe_check_vlm": self._tool_check_vlm,
            "video_scribe_report": self._tool_report,
            "video_scribe_revise": self._tool_revise,
            "video_scribe_list_jobs": self._tool_list_jobs,
        }

    # ------------------------------------------------------------------ safety & helpers
    def _known_secrets(self) -> list[str]:
        return _collect_known_secrets(self._config.recognition.api_key)

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._known_secrets())

    def _progress_to_stderr(self, message: str) -> None:
        safe = self._privacy_filter.redact_text(self._redact(str(message)))
        sys.stderr.write(safe + "\n")
        sys.stderr.flush()

    def _validate_path(self, raw_path: Any, field_name: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise MCPToolError(f"{field_name} must be a non-empty path string")
        cleaned = raw_path.strip()
        if "\x00" in cleaned:
            raise MCPToolError(f"{field_name} contains null byte")
        try:
            resolved = Path(cleaned).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise MCPToolError(f"Invalid {field_name}: {exc}") from exc
        if self._allowed_roots and not any(
            resolved.is_relative_to(root) for root in self._allowed_roots
        ):
            raise MCPToolError(
                f"path_outside_allowed_roots: {field_name}={resolved} is outside allowed roots"
            )
        return resolved

    def _validate_optional_path(self, raw_path: Any, field_name: str) -> Path | None:
        if raw_path is None:
            return None
        return self._validate_path(raw_path, field_name)

    def _validate_job_id(self, raw_job_id: Any) -> str:
        if not isinstance(raw_job_id, str):
            raise MCPToolError("job_id must be a string")
        try:
            validated = _plain_job_dir_name(raw_job_id)
        except PipelineError as exc:
            raise MCPToolError(str(exc)) from exc
        if ":" in validated or Path(validated).drive:
            raise MCPToolError(
                f"Unsafe job id {raw_job_id!r}: must be a plain directory name"
            )
        return validated

    def _validate_optional_job_id(self, raw_job_id: Any) -> str | None:
        if raw_job_id is None:
            return None
        return self._validate_job_id(raw_job_id)

    def _resolve_job_work_dir(
        self,
        job_id: str | None,
        work_dir: Path | None,
    ) -> Path:
        if work_dir is not None:
            return work_dir
        if job_id is None:
            raise MCPToolError("Provide either job_id or work_dir")
        root = self._work_root.resolve()
        candidate = (root / job_id).resolve()
        if not candidate.is_relative_to(root):
            raise MCPToolError(f"Job work directory escapes work_root: {job_id!r}")
        return candidate

    def _hydrate_job_privacy(
        self,
        job_dir: Path,
        job_id: str,
        job_config: AppConfig,
        processing_profile: str | ProcessingProfile | None = None,
    ) -> AppConfig:
        from types import SimpleNamespace

        from video_scribe.privacy.policy import resolve_effective_job_privacy_config
        from video_scribe.state.store import JobStore

        requested = _normalize_processing_profile(processing_profile)
        store_or_stub: Any = (
            JobStore(job_dir)
            if (job_dir / "state.db").is_file()
            else SimpleNamespace(work_dir=job_dir)
        )
        hydrated = resolve_effective_job_privacy_config(
            store_or_stub, job_id, job_config.privacy
        )
        if requested is not None:
            tightened = _tightest_processing_profile(
                hydrated.effective_processing_profile, requested
            )
            hydrated = hydrated.model_copy(
                update={"enabled": True, "processing_profile": tightened}
            )
            hydrated = _clamp_non_media_profile_flags(hydrated)
        if hydrated != job_config.privacy:
            return job_config.model_copy(update={"privacy": hydrated})
        return job_config

    def _build_job_config(
        self,
        *,
        provider: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        enhance: str | None = None,
        formats: list[ExportFormat] | None = None,
        processing_profile: str | ProcessingProfile | None = None,
    ) -> AppConfig:
        requested_profile = _normalize_processing_profile(processing_profile)
        base_rec = self._config.recognition
        req_base_url = _optional_str(base_url, "base_url")
        req_model = _optional_str(model, "model")
        req_enhance = _normalize_optional_choice(enhance, _ENHANCE_MODES, "enhance")

        if provider is None:
            updates: dict[str, Any] = {}
            if req_base_url is not None:
                updates["base_url"] = req_base_url
                # Do not forward a stored API key to a different host when MCP
                # callers override base_url without changing provider.
                if (
                    req_base_url.strip().rstrip("/").lower()
                    != base_rec.base_url.strip().rstrip("/").lower()
                ):
                    updates["api_key"] = ""
            if req_model is not None:
                updates["model"] = req_model
            new_rec = base_rec.model_copy(update=updates) if updates else base_rec
        else:
            try:
                resolved = resolve_provider_or_preset(provider)
            except ValueError as exc:
                raise MCPToolError(str(exc)) from exc
            provider_changed = resolved.provider != base_rec.provider
            cloud_alias = (
                resolved.preset_id is not None
                and resolved.preset_id not in PROVIDER_PRESETS
            )
            if req_base_url is not None:
                effective_base = req_base_url.strip()
            elif cloud_alias and resolved.base_url:
                effective_base = resolved.base_url
            elif provider_changed:
                effective_base = str(PROVIDER_PRESETS[resolved.provider]["base_url"])
            else:
                effective_base = base_rec.base_url

            model_value = req_model
            if model_value is None:
                if cloud_alias and resolved.model:
                    model_value = resolved.model
                elif provider_changed:
                    model_value = str(PROVIDER_PRESETS[resolved.provider]["model"])
                else:
                    model_value = base_rec.model

            same_target = (
                resolved.provider == base_rec.provider
                and effective_base.strip().rstrip("/").lower()
                == base_rec.base_url.strip().rstrip("/").lower()
            )
            rec_data: dict[str, Any] = {
                "provider": resolved.provider,
                "base_url": effective_base,
                "model": model_value,
            }
            if same_target:
                # Same provider and endpoint: keep the stored key and tunables.
                merged = base_rec.model_dump()
                merged.update(rec_data)
                new_rec = RecognitionConfig.model_validate(merged)
            else:
                new_rec = RecognitionConfig.model_validate(rec_data)

        new_ingest = self._config.ingest
        new_export = self._config.export
        if formats is not None:
            new_export = new_export.model_copy(update={"formats": formats})
        if req_enhance is not None:
            new_rec = new_rec.model_copy(update={"photo_enhance": req_enhance})
            new_ingest = new_ingest.model_copy(update={"photo_enhance": req_enhance})
            new_export = new_export.model_copy(update={"photo_enhance": req_enhance})

        new_privacy = self._config.privacy
        if requested_profile is not None:
            tightened = _tightest_processing_profile(
                new_privacy.effective_processing_profile, requested_profile
            )
            new_privacy = new_privacy.model_copy(
                update={"enabled": True, "processing_profile": tightened}
            )
            new_privacy = _clamp_non_media_profile_flags(
                new_privacy.model_copy(update={"enabled": True})
            )
        locked, org_status = load_active_org_policy_with_status()
        if org_status.locked_failure:
            new_privacy = _fail_closed_privacy_config()
        elif org_status.locked and locked is not None:
            if not new_privacy.enabled:
                new_privacy = PrivacyConfig.strict_default()
            new_privacy = tighten_with_org_policy(new_privacy, locked)
            new_privacy = _clamp_non_media_profile_flags(
                new_privacy.model_copy(update={"enabled": True})
            )

        return self._config.model_copy(
            update={
                "ingest": new_ingest,
                "recognition": new_rec,
                "export": new_export,
                "privacy": new_privacy,
            }
        )

    def _instantiate_pipeline(self, job_config: AppConfig) -> Any:
        factory = self._pipeline_factory
        if factory is None:
            return VideoScribePipeline(
                job_config,
                work_root=self._work_root,
                progress=self._progress_to_stderr,
            )
        kwargs: dict[str, Any] = {}
        if _accepts_keyword(factory, "work_root"):
            kwargs["work_root"] = self._work_root
        if _accepts_keyword(factory, "progress"):
            kwargs["progress"] = self._progress_to_stderr
        return factory(job_config, **kwargs)

    @staticmethod
    def _resolve_source_kind(source_path: Path, source_kind: str) -> Literal["video", "images"]:
        if source_kind in {"video", "images"}:
            return source_kind  # type: ignore[return-value]
        if source_path.is_dir():
            return "images"
        suffix = source_path.suffix.lower()
        if suffix in ALL_IMAGE_EXTENSIONS:
            return "images"
        if suffix in SUPPORTED_VIDEO_EXTENSIONS:
            return "video"
        if source_path.is_file():
            raise MCPToolError(
                f"Cannot infer source_kind for {source_path}; "
                "specify source_kind='video' or 'images'"
            )
        return "video"

    # ------------------------------------------------------------------ 8 MCP tools
    def _tool_inspect(self, args: dict[str, Any]) -> dict[str, Any]:
        video_path = self._validate_path(args.get("video_path"), "video_path")
        roi_preview_path = self._validate_optional_path(
            args.get("roi_preview_path"), "roi_preview_path"
        )
        pipeline = self._instantiate_pipeline(self._config)
        report = pipeline.inspect(video_path, roi_preview_path=roi_preview_path)
        return _to_json_dict(report)

    def _tool_scan(self, args: dict[str, Any]) -> dict[str, Any]:
        source_path = self._validate_path(args.get("source_path"), "source_path")
        raw_kind = _normalize_choice(
            args.get("source_kind", "auto"), _SOURCE_KINDS, "source_kind"
        )
        resolved_kind = self._resolve_source_kind(source_path, raw_kind)
        job_id = self._validate_optional_job_id(args.get("job_id"))
        mode = _normalize_mode(args.get("mode", "auto"))
        sort_mode = _normalize_choice(args.get("sort", "auto"), IMAGE_SORT_MODES, "sort")
        recursive = _require_bool(args.get("recursive", False), "recursive")
        dedup_burst = _optional_bool(args.get("dedup_burst"), "dedup_burst")
        dewarp = _normalize_optional_choice(args.get("dewarp"), DEWARP_MODES, "dewarp")

        pipeline = self._instantiate_pipeline(self._config)
        if resolved_kind == "video":
            result = pipeline.scan(source_path, job_id=job_id, mode=mode)
        else:
            scan_kwargs: dict[str, Any] = {
                "job_id": job_id,
                "mode": mode,
                "sort_mode": sort_mode,
                "recursive": recursive,
            }
            if _accepts_keyword(pipeline.scan_images, "dedup_burst"):
                scan_kwargs["dedup_burst"] = dedup_burst
            if _accepts_keyword(pipeline.scan_images, "dewarp"):
                scan_kwargs["dewarp"] = dewarp
            result = pipeline.scan_images([source_path], **scan_kwargs)

        return {
            "job_id": result.job_id,
            "source_kind": resolved_kind,
            "work_dir": str(result.work_dir),
            "plan_path": str(result.plan_path),
            "keyframe_count": len(result.keyframes),
            "batch_count": result.manifest.total_batches,
            "manifest": _to_json_dict(result.manifest),
        }

    def _tool_extract(self, args: dict[str, Any]) -> dict[str, Any]:
        source_path = self._validate_path(args.get("source_path"), "source_path")
        raw_kind = _normalize_choice(
            args.get("source_kind", "auto"), _SOURCE_KINDS, "source_kind"
        )
        resolved_kind = self._resolve_source_kind(source_path, raw_kind)
        job_id = self._validate_optional_job_id(args.get("job_id"))
        output_dir = self._validate_optional_path(args.get("output_dir"), "output_dir")
        mode = _normalize_mode(args.get("mode", "auto"))
        sort_mode = _normalize_choice(args.get("sort", "auto"), IMAGE_SORT_MODES, "sort")
        recursive = _require_bool(args.get("recursive", False), "recursive")
        formats = _normalize_formats(args.get("formats"))
        enhance = _normalize_optional_choice(args.get("enhance"), _ENHANCE_MODES, "enhance")
        dewarp = _normalize_optional_choice(args.get("dewarp"), DEWARP_MODES, "dewarp")
        dedup_burst = _optional_bool(args.get("dedup_burst"), "dedup_burst")
        generate_report = _require_bool(args.get("generate_report", True), "generate_report")
        lang = _normalize_locale(args.get("lang", "zh"))
        processing_profile = _normalize_processing_profile(args.get("processing_profile"))

        job_config = self._build_job_config(
            provider=args.get("provider"),
            base_url=args.get("base_url"),
            model=args.get("model"),
            enhance=enhance,
            formats=formats,
            processing_profile=processing_profile,
        )
        if job_id is not None:
            existing_dir = self._work_root / job_id
            if existing_dir.is_dir():
                job_config = self._hydrate_job_privacy(
                    existing_dir, job_id, job_config, processing_profile
                )
        pipeline = self._instantiate_pipeline(job_config)

        if resolved_kind == "video":
            extract_kwargs: dict[str, Any] = {
                "job_id": job_id,
                "mode": mode,
                "output_dir": output_dir,
            }
            if _accepts_keyword(pipeline.extract, "photo_enhance"):
                extract_kwargs["photo_enhance"] = enhance
            result = pipeline.extract(source_path, **extract_kwargs)
        else:
            img_kwargs: dict[str, Any] = {
                "job_id": job_id,
                "mode": mode,
                "sort_mode": sort_mode,
                "recursive": recursive,
                "output_dir": output_dir,
                "photo_enhance": enhance,
            }
            if _accepts_keyword(pipeline.extract_images, "dedup_burst"):
                img_kwargs["dedup_burst"] = dedup_burst
            if _accepts_keyword(pipeline.extract_images, "dewarp"):
                img_kwargs["dewarp"] = dewarp
            result = pipeline.extract_images([source_path], **img_kwargs)

        report_artifact = None
        if generate_report:
            report_artifact = pipeline.generate_report(
                result.job_id,
                work_dir=result.work_dir,
                output_dir=output_dir,
                locale=lang,
            )

        return {
            "job_id": result.job_id,
            "source_kind": resolved_kind,
            "detected_mode": str(result.manifest.detected_mode),
            "work_dir": str(result.work_dir),
            "output_dir": str(result.export_result.output_dir),
            "keyframe_count": len(result.keyframes),
            "batch_count": len(result.batches),
            "block_count": len(result.document.blocks),
            "artifacts": [
                {
                    "format": str(a.format),
                    "path": str(a.path),
                    "size_bytes": a.size_bytes,
                    "engine": a.engine,
                }
                for a in result.export_result.artifacts
            ],
            "provenance_path": result.export_result.provenance_path,
            "report_path": (
                str(report_artifact.path) if report_artifact is not None else None
            ),
        }

    def _tool_batch_extract(self, args: dict[str, Any]) -> dict[str, Any]:
        input_dir = self._validate_path(args.get("input_dir"), "input_dir")
        job_id = self._validate_optional_job_id(args.get("job_id"))
        title = _optional_str(args.get("title"), "title")
        output_dir = self._validate_optional_path(args.get("output_dir"), "output_dir")
        recursive = _require_bool(args.get("recursive", False), "recursive")
        mode = _normalize_mode(args.get("mode", "auto"))
        sort_mode = _normalize_choice(args.get("sort", "auto"), IMAGE_SORT_MODES, "sort")
        formats = _normalize_formats(args.get("formats"))
        enhance = _normalize_optional_choice(args.get("enhance"), _ENHANCE_MODES, "enhance")
        dewarp = _normalize_optional_choice(args.get("dewarp"), DEWARP_MODES, "dewarp")
        dedup_burst = _optional_bool(args.get("dedup_burst"), "dedup_burst")
        subtitles = _normalize_choice(
            args.get("subtitles", "off"), _SUBTITLE_MODES, "subtitles"
        )
        asr_model = _optional_str(args.get("asr_model"), "asr_model")
        include_toc = _require_bool(args.get("include_toc", True), "include_toc")
        generate_report = _require_bool(args.get("generate_report", True), "generate_report")
        lang = _normalize_locale(args.get("lang", "zh"))
        continue_on_error = _require_bool(
            args.get("continue_on_error", False), "continue_on_error"
        )
        processing_profile = _normalize_processing_profile(args.get("processing_profile"))

        job_config = self._build_job_config(
            provider=args.get("provider"),
            base_url=args.get("base_url"),
            model=args.get("model"),
            enhance=enhance,
            formats=formats,
            processing_profile=processing_profile,
        )
        if job_id is not None:
            existing_dir = self._work_root / job_id
            if existing_dir.is_dir():
                job_config = self._hydrate_job_privacy(
                    existing_dir, job_id, job_config, processing_profile
                )
        pipeline = self._instantiate_pipeline(job_config)
        export_opts = job_config.export if formats is not None else None

        result = pipeline.batch_extract(
            input_dir,
            collection_id=job_id,
            title=title,
            recursive=recursive,
            mode=mode,
            sort_mode=sort_mode,
            output_dir=output_dir,
            export_options=export_opts,
            photo_enhance=enhance,
            dedup_burst=dedup_burst,
            dewarp=dewarp,
            subtitles=subtitles,
            asr_model=asr_model,
            include_toc=include_toc,
            generate_report=generate_report,
            report_locale=lang,
            continue_on_error=continue_on_error,
        )

        return {
            "collection_id": result.collection_id,
            "title": result.title,
            "root_dir": str(result.root_dir),
            "work_dir": str(result.work_dir),
            "output_dir": str(result.output_dir),
            "manifest_path": str(result.manifest_path),
            "provenance_path": str(result.provenance_path),
            "block_count": len(result.document.blocks),
            "items": [item.to_dict() for item in result.items],
            "artifacts": [
                {
                    "format": str(a.format),
                    "path": str(a.path),
                    "size_bytes": a.size_bytes,
                    "engine": a.engine,
                }
                for a in result.export_result.artifacts
            ],
            "report_path": (
                str(result.report_artifact.path)
                if result.report_artifact is not None
                else None
            ),
            "warnings": [self._redact(str(w)) for w in result.warnings],
        }

    def _tool_check_vlm(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_timeout = args.get("timeout_sec", 10.0)
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
        ):
            raise MCPToolError("timeout_sec must be a positive number")

        processing_profile = _normalize_processing_profile(args.get("processing_profile"))
        job_config = self._build_job_config(
            provider=args.get("provider"),
            base_url=args.get("base_url"),
            model=args.get("model"),
            processing_profile=processing_profile,
        )
        checker = self._vlm_checker if self._vlm_checker is not None else check_vlm_endpoint
        privacy = job_config.privacy
        org_privacy = self._privacy_filter.effective_privacy()
        if org_privacy.enabled or org_privacy.mode.value == "offline":
            privacy = merge_privacy_configs([privacy, org_privacy])
            if privacy != job_config.privacy:
                job_config = job_config.model_copy(update={"privacy": privacy})
        privacy_enabled = bool(privacy.enabled) or privacy.mode.value == "offline"
        kwargs: dict[str, Any] = {}
        gateway = None
        if privacy_enabled:
            engine = PrivacyPolicyEngine(privacy)
            if engine.is_offline or privacy.mode.value == "offline":
                return {
                    "provider": job_config.recognition.provider,
                    "base_url": self._redact(job_config.recognition.base_url),
                    "model": job_config.recognition.model,
                    "configured": bool(job_config.recognition.api_key),
                    "reachable": False,
                    "model_found": None,
                    "available_models": [],
                    "latency_ms": None,
                    "error": "OFFLINE_MODE",
                    "hint": None,
                    "ok": False,
                }
            if privacy.effective_processing_profile == ProcessingProfile.LOCAL_ONLY:
                return {
                    "provider": job_config.recognition.provider,
                    "base_url": self._redact(job_config.recognition.base_url),
                    "model": job_config.recognition.model,
                    "configured": bool(job_config.recognition.api_key),
                    "reachable": False,
                    "model_found": None,
                    "available_models": [],
                    "latency_ms": None,
                    "error": "LOCAL_ONLY",
                    "hint": None,
                    "ok": False,
                }
            try:
                engine.normalize_and_check_destination(
                    job_config.recognition.base_url,
                    model_id=job_config.recognition.model or "default",
                    purpose=RequestPurpose.ENDPOINT_PROBE,
                )
            except Exception as exc:
                return {
                    "provider": job_config.recognition.provider,
                    "base_url": self._redact(job_config.recognition.base_url),
                    "model": job_config.recognition.model,
                    "configured": bool(job_config.recognition.api_key),
                    "reachable": False,
                    "model_found": None,
                    "available_models": [],
                    "latency_ms": None,
                    "error": "UNAPPROVED_DESTINATION",
                    "hint": self._redact(str(exc)),
                    "ok": False,
                }
            from video_scribe.state.store import JobStore

            gateway = PrivacyGateway(
                store=JobStore(self._work_root),
                config=privacy,
                policy_engine=engine,
            )
            if _accepts_keyword(checker, "privacy_config"):
                kwargs["privacy_config"] = privacy
            if _accepts_keyword(checker, "privacy_gateway"):
                kwargs["privacy_gateway"] = gateway
        health = checker(job_config.recognition, timeout_sec=float(raw_timeout), **kwargs)
        payload = _to_json_dict(health)
        payload.pop("api_key", None)
        for text_key in ("error", "hint", "base_url"):
            if payload.get(text_key) is not None:
                payload[text_key] = self._redact(str(payload[text_key]))
        payload["ok"] = bool(
            payload.get("configured")
            and payload.get("reachable")
            and payload.get("model_found") is not False
        )
        return payload

    def _tool_report(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = self._validate_optional_job_id(args.get("job_id"))
        work_dir = self._validate_optional_path(args.get("work_dir"), "work_dir")
        output_dir = self._validate_optional_path(args.get("output_dir"), "output_dir")
        embed_keyframes = _require_bool(args.get("embed_keyframes", False), "embed_keyframes")
        lang = _normalize_locale(args.get("lang", "zh"))

        resolved_work_dir = self._resolve_job_work_dir(job_id, work_dir)
        if not resolved_work_dir.is_dir():
            raise MCPToolError(f"Job directory does not exist: {resolved_work_dir}")
        has_manifest = (resolved_work_dir / "manifest.json").is_file()
        has_merged = (resolved_work_dir / "merged_document.json").is_file()
        if not (has_manifest or has_merged):
            raise MCPToolError(
                f"Job directory {resolved_work_dir} has neither manifest.json nor "
                "merged_document.json"
            )

        hydrated = self._hydrate_job_privacy(
            resolved_work_dir,
            job_id or resolved_work_dir.name,
            self._config,
            _normalize_processing_profile(args.get("processing_profile")),
        )
        pipeline = self._instantiate_pipeline(hydrated)
        artifact = pipeline.generate_report(
            job_id,
            work_dir=resolved_work_dir,
            output_dir=output_dir,
            embed_keyframes=embed_keyframes,
            locale=lang,
        )
        return {
            "job_id": job_id or resolved_work_dir.name,
            "work_dir": str(resolved_work_dir),
            "report_path": str(artifact.path),
            "size_bytes": artifact.size_bytes,
            "keyframe_count": artifact.keyframe_count,
            "block_count": artifact.block_count,
            "seam_count": artifact.seam_count,
            "warning_count": artifact.warning_count,
            "embedded_keyframes": artifact.embedded_keyframes,
            "warnings": [self._redact(str(w)) for w in artifact.warnings],
        }

    def _infer_job_id_from_json(self, path: Path) -> str | None:
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if isinstance(raw, dict) and isinstance(raw.get("job_id"), str) and raw["job_id"].strip():
            return self._validate_job_id(raw["job_id"])
        return None

    def _tool_revise(self, args: dict[str, Any]) -> dict[str, Any]:
        mode = _normalize_choice(args.get("mode"), _REVISE_MODES, "mode")
        job_id = self._validate_optional_job_id(args.get("job_id"))
        work_dir = self._validate_optional_path(args.get("work_dir"), "work_dir")
        review_path = self._validate_optional_path(args.get("review_path"), "review_path")
        patch_path = self._validate_optional_path(args.get("patch_path"), "patch_path")
        output_dir = self._validate_optional_path(args.get("output_dir"), "output_dir")
        formats = _normalize_formats(args.get("formats"))
        no_export = _require_bool(args.get("no_export", False), "no_export")
        no_report = _require_bool(args.get("no_report", False), "no_report")
        lang = _normalize_locale(args.get("lang", "zh"))
        processing_profile = _normalize_processing_profile(args.get("processing_profile"))

        inferred_id = job_id
        if inferred_id is None and work_dir is None:
            if patch_path is not None:
                inferred_id = self._infer_job_id_from_json(patch_path)
            if inferred_id is None and review_path is not None:
                inferred_id = self._infer_job_id_from_json(review_path)

        resolved_work_dir = self._resolve_job_work_dir(inferred_id, work_dir)
        if not resolved_work_dir.is_dir():
            raise MCPToolError(f"Job directory does not exist: {resolved_work_dir}")
        has_batch_manifest = (resolved_work_dir / "batch_manifest.json").is_file()
        has_merged = (resolved_work_dir / "merged_document.json").is_file()
        if has_batch_manifest and not has_merged:
            raise MCPToolError(
                "batch_collection_revision_unsupported: revise individual child "
                "chapters under items/<child_job_id>"
            )
        has_manifest = (resolved_work_dir / "manifest.json").is_file()
        if not (has_merged or has_manifest):
            raise MCPToolError(
                f"Job directory {resolved_work_dir} has neither manifest.json nor "
                "merged_document.json"
            )

        job_config = self._build_job_config(
            provider=args.get("provider"),
            base_url=args.get("base_url"),
            model=args.get("model"),
            formats=formats,
            processing_profile=processing_profile,
        )
        job_config = self._hydrate_job_privacy(
            resolved_work_dir,
            inferred_id or resolved_work_dir.name,
            job_config,
            processing_profile,
        )
        pipeline = self._instantiate_pipeline(job_config)

        if mode == "plan_only":
            plan = pipeline.plan_revision(
                review_path,
                job_id,
                work_dir=resolved_work_dir,
            )
            plan_dict = (
                plan.model_dump(mode="json", by_alias=True)
                if hasattr(plan, "model_dump")
                else _to_json_dict(plan)
            )
            targets = plan_dict.get("targets")
            targets_count = len(targets) if isinstance(targets, list) else 0
            opaque_plan: Any = plan_dict
            effective_job_id = inferred_id or resolved_work_dir.name
            if (
                self._privacy_filter.enabled
                or job_config.privacy.enabled
                or self._privacy_filter.job_is_private(effective_job_id)
            ):
                opaque_plan = {
                    "summary": "privacy-protected-revision-plan",
                    "targets_count": targets_count,
                }
            return {
                "mode": "plan_only",
                "job_id": plan_dict.get("job_id", job_id or resolved_work_dir.name),
                "work_dir": str(plan_dict.get("work_dir", resolved_work_dir)),
                "targets_count": targets_count,
                "plan": opaque_plan,
            }

        export_opts = job_config.export if formats is not None else None
        if mode == "apply_patch":
            if patch_path is None:
                raise MCPToolError("patch_path is required when mode='apply_patch'")
            result = pipeline.apply_revision_patch(
                patch_path,
                job_id,
                work_dir=resolved_work_dir,
                output_dir=output_dir,
                review_path=review_path,
                export_options=export_opts,
                run_export=not no_export,
                generate_report=not no_report,
                report_locale=lang,
            )
        else:
            result = pipeline.revise_with_vlm(
                review_path,
                job_id,
                work_dir=resolved_work_dir,
                output_dir=output_dir,
                export_options=export_opts,
                run_export=not no_export,
                generate_report=not no_report,
                report_locale=lang,
            )

        artifacts = result.export_result.artifacts if result.export_result else []
        return {
            "mode": mode,
            "job_id": result.job_id,
            "work_dir": str(result.work_dir),
            "revision_id": result.revision_id,
            "source": result.source,
            "applied_block_ids": list(result.applied_block_ids),
            "deleted_block_ids": list(result.deleted_block_ids),
            "recropped_block_ids": list(result.recropped_block_ids),
            "cached_block_ids": list(result.cached_block_ids),
            "warnings": [self._redact(str(w)) for w in result.warnings],
            "history_path": (
                str(result.history_path) if result.history_path is not None else None
            ),
            "export_artifacts": [
                {
                    "format": str(a.format),
                    "path": str(a.path),
                    "size_bytes": a.size_bytes,
                }
                for a in artifacts
            ],
            "report_path": (
                str(result.report_artifact.path)
                if result.report_artifact is not None
                else None
            ),
        }

    def _privacy_governance_data(self) -> dict[str, Any]:
        """Expose path-free identity trust and destination vendor governance."""
        _, status = load_active_org_policy_with_status()
        privacy = getattr(self._config, "privacy", None)
        destinations: list[dict[str, Any]] = []
        for destination in getattr(privacy, "approved_destinations", ()) or ():
            governance = destination.vendor_governance
            destinations.append(
                {
                    "destination_id": destination.destination_id,
                    "vendor_governance": {
                        **governance.model_dump(mode="json"),
                        "is_verified": governance.is_verified,
                    },
                }
            )
        return {
            "identity_trust_tier": resolve_identity_trust_tier(status).value,
            "identity_trust_note": IDENTITY_TRUST_NOTE,
            "approved_destinations": destinations,
        }

    def _list_jobs_data(self, root: Path) -> dict[str, Any]:
        if not root.is_dir():
            return {
                "work_root": str(root),
                "jobs": [],
                "privacy_governance": self._privacy_governance_data(),
            }

        jobs: list[dict[str, Any]] = []
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise MCPToolError(f"Could not list work_root {root}: {exc}") from exc

        for entry in entries:
            name = entry.name
            if name == "_uploads" or name.startswith(".") or not entry.is_dir():
                continue
            try:
                _plain_job_dir_name(name)
            except PipelineError:
                continue

            manifest_path = entry / "manifest.json"
            batch_manifest_path = entry / "batch_manifest.json"

            if manifest_path.is_file():
                try:
                    raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict):
                    continue
                raw_vm = raw.get("video_meta")
                video_meta: dict[str, Any] = raw_vm if isinstance(raw_vm, dict) else {}
                codec = str(video_meta.get("codec") or "")
                source_kind = "images" if codec == "image_sequence" else "video"
                has_report = (
                    (entry / "output" / "inspection_report.html").is_file()
                    or (self._output_root / name / "inspection_report.html").is_file()
                )
                raw_err = raw.get("error_message")
                jobs.append(
                    {
                        "job_id": name,
                        "source_kind": source_kind,
                        "status": str(raw.get("status") or "unknown"),
                        "stage": str(raw.get("current_stage") or "unknown"),
                        "created_at": str(raw.get("created_at") or ""),
                        "updated_at": str(raw.get("updated_at") or ""),
                        "total_keyframes": int(raw.get("total_keyframes") or 0),
                        "total_batches": int(raw.get("total_batches") or 0),
                        "work_dir": str(entry),
                        "has_merged_document": (entry / "merged_document.json").is_file(),
                        "has_report": has_report,
                        "error": self._redact(str(raw_err)) if raw_err else None,
                    }
                )
            elif batch_manifest_path.is_file():
                try:
                    raw = json.loads(batch_manifest_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict):
                    continue
                raw_items = raw.get("items")
                item_count = len(raw_items) if isinstance(raw_items, list) else 0
                raw_out = raw.get("output_dir")
                batch_out = (
                    Path(raw_out)
                    if isinstance(raw_out, str) and raw_out
                    else entry / "output"
                )
                has_report = (
                    (batch_out / "inspection_report.html").is_file()
                    or (entry / "output" / "inspection_report.html").is_file()
                    or (self._output_root / name / "inspection_report.html").is_file()
                )
                jobs.append(
                    {
                        "job_id": name,
                        "source_kind": "batch_collection",
                        "title": str(raw.get("title") or name),
                        "status": str(raw.get("status") or "unknown"),
                        "stage": "batch",
                        "created_at": str(raw.get("created_at") or ""),
                        "updated_at": str(raw.get("updated_at") or ""),
                        "item_count": item_count,
                        "work_dir": str(entry),
                        "output_dir": str(batch_out),
                        "has_merged_document": (entry / "merged_document.json").is_file(),
                        "has_report": has_report,
                        "error": None,
                    }
                )

        jobs.sort(
            key=lambda item: (str(item.get("updated_at") or ""), str(item.get("job_id") or "")),
            reverse=True,
        )
        return {
            "work_root": str(root),
            "jobs": jobs,
            "privacy_governance": self._privacy_governance_data(),
        }

    def _tool_list_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        explicit_root = self._validate_optional_path(args.get("work_root"), "work_root")
        root = explicit_root if explicit_root is not None else self._work_root.resolve()
        return self._list_jobs_data(root)

    # ------------------------------------------------------------------ MCP resources
    def _confined_job_dir(self, base_root: Path, job_id: str) -> Path:
        root = base_root.resolve()
        candidate = (root / job_id).resolve()
        if not candidate.is_relative_to(root):
            raise MCPToolError(f"Resource path escapes root directory for job {job_id!r}")
        return candidate

    def _confined_file(self, job_dir: Path, filename: str) -> Path | None:
        candidate = job_dir / filename
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
        if not resolved.is_relative_to(job_dir):
            raise MCPToolError(f"Resource file escapes job directory: {filename!r}")
        return resolved

    def _find_job_document_file(self, job_out_dir: Path) -> Path | None:
        if not job_out_dir.is_dir():
            return None
        doc_default = self._confined_file(job_out_dir, "document.md")
        if doc_default is not None:
            return doc_default
        try:
            md_candidates = sorted(
                (
                    entry
                    for entry in job_out_dir.iterdir()
                    if entry.is_file()
                    and not entry.name.startswith(".")
                    and entry.suffix.lower() == ".md"
                ),
                key=lambda p: p.name,
            )
        except OSError:
            return None
        for candidate in md_candidates:
            resolved = candidate.resolve()
            if resolved.is_relative_to(job_out_dir):
                return resolved
        return None

    def _find_job_provenance_file(self, job_out_dir: Path) -> Path | None:
        if not job_out_dir.is_dir():
            return None
        for name in ("provenance.json", "collection_provenance.json"):
            found = self._confined_file(job_out_dir, name)
            if found is not None:
                return found
        return None

    def _find_job_manifest_file(self, job_work_dir: Path) -> Path | None:
        if not job_work_dir.is_dir():
            return None
        for name in ("manifest.json", "batch_manifest.json"):
            found = self._confined_file(job_work_dir, name)
            if found is not None:
                return found
        return None

    def _read_text_capped(self, path: Path) -> str:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_RESOURCE_BYTES + 1)
        if len(raw) > _MAX_RESOURCE_BYTES:
            suffix_bytes = _RESOURCE_TRUNCATION_SUFFIX.encode("utf-8")
            budget = max(0, _MAX_RESOURCE_BYTES - len(suffix_bytes))
            text = raw[:budget].decode("utf-8", errors="ignore") + _RESOURCE_TRUNCATION_SUFFIX
        else:
            text = raw.decode("utf-8-sig", errors="replace")
        return self._redact(text)

    def _discover_plain_job_ids(self) -> list[str]:
        job_ids: set[str] = set()
        for root in (self._work_root.resolve(), self._output_root.resolve()):
            if not root.is_dir():
                continue
            try:
                entries = root.iterdir()
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if name == "_uploads" or name.startswith(".") or not entry.is_dir():
                    continue
                try:
                    validated = _plain_job_dir_name(name)
                except PipelineError:
                    continue
                if ":" in validated or Path(validated).drive:
                    continue
                job_ids.add(validated)
        return sorted(job_ids)

    def _list_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = [
            {
                "uri": "videoscribe://jobs",
                "name": "Video-Scribe Jobs",
                "description": "JSON summary list of known jobs in work_root and output_root.",
                "mimeType": "application/json",
            }
        ]
        for job_id in self._discover_plain_job_ids():
            try:
                job_out_dir = self._confined_job_dir(self._output_root, job_id)
                job_work_dir = self._confined_job_dir(self._work_root, job_id)
            except MCPToolError:
                continue

            private = self._privacy_filter.job_is_private(job_id)
            if private:
                if self._privacy_filter.effective_privacy().mode.value == "offline":
                    continue
                if self._privacy_filter._resource_gate_error(job_id) is not None:
                    continue
                view = self._privacy_filter._load_private_document_view(job_id)
                if (
                    view is None
                    or getattr(view, "view_kind", "") != "sanitized"
                    or bool(getattr(view, "restored", False))
                    or not bool(getattr(view, "shareable_external", False))
                ):
                    continue

            if self._find_job_document_file(job_out_dir) is not None:
                resources.append(
                    {
                        "uri": f"videoscribe://jobs/{job_id}/document",
                        "name": f"{job_id} Document",
                        "description": f"Extracted Markdown document for job {job_id}.",
                        "mimeType": "text/markdown",
                    }
                )
            if not private and self._find_job_provenance_file(job_out_dir) is not None:
                resources.append(
                    {
                        "uri": f"videoscribe://jobs/{job_id}/provenance",
                        "name": f"{job_id} Provenance",
                        "description": f"Block-to-frame provenance JSON for job {job_id}.",
                        "mimeType": "application/json",
                    }
                )
            if self._find_job_manifest_file(job_work_dir) is not None:
                resources.append(
                    {
                        "uri": f"videoscribe://jobs/{job_id}/manifest",
                        "name": f"{job_id} Manifest",
                        "description": f"Job manifest JSON for job {job_id}.",
                        "mimeType": "application/json",
                    }
                )
        return resources

    def _parse_resource_uri(self, uri: Any) -> tuple[str, str | None]:
        if not isinstance(uri, str) or not uri:
            raise MCPToolError("Invalid params: resources/read requires a non-empty string 'uri'")
        if any(ch in uri for ch in ("\\", "\x00", "%", "?", "#")) or uri != uri.strip():
            raise MCPToolError(f"Invalid resource URI: {uri!r}")
        if uri == "videoscribe://jobs":
            return ("jobs", None)
        prefix = "videoscribe://jobs/"
        if not uri.startswith(prefix):
            raise MCPToolError(f"Unsupported resource URI: {uri!r}")
        rest = uri[len(prefix):]
        parts = rest.split("/")
        if len(parts) != 2:
            raise MCPToolError(f"Invalid resource URI path: {uri!r}")
        raw_job_id, kind = parts
        if kind not in {"document", "provenance", "manifest"}:
            raise MCPToolError(f"Unsupported resource kind {kind!r} in URI {uri!r}")
        validated_job_id = self._validate_job_id(raw_job_id)
        if validated_job_id != raw_job_id:
            raise MCPToolError(f"Invalid job_id in resource URI: {uri!r}")
        return (kind, validated_job_id)

    def _read_private_document_resource(
        self, uri: Any, job_id: str
    ) -> dict[str, Any]:
        """Re-render a sanitized document from IR, never from on-disk Markdown."""
        from video_scribe.export.markdown import render_markdown
        from video_scribe.privacy.validator import PrivacyValidator
        from video_scribe.state.store import JobStore

        self._privacy_filter.filter_resource("document", job_id, "")
        effective_privacy = self._privacy_filter.effective_privacy()
        if (
            effective_privacy.mode.value == "offline"
            or effective_privacy.effective_processing_profile
            == ProcessingProfile.LOCAL_ONLY
        ):
            raise MCPToolError(
                "LOCAL_ONLY: private documents cannot be read by external clients"
            )
        job_work_dir = self._confined_job_dir(self._work_root, job_id)
        store = JobStore(job_work_dir)
        document = store.load_merged_document()
        if document is None:
            raise MCPToolError("AUTHORIZATION_MISSING: no sanitized document IR")
        view = document.privacy_view
        if view is None or view.view_kind != "sanitized":
            raise MCPToolError("AUTHORIZATION_MISSING: no sanitized privacy view")
        if bool(view.restored):
            raise MCPToolError("AUTHORIZATION_MISSING: restored documents are local-only")
        if not bool(view.shareable_external):
            raise MCPToolError("AUTHORIZATION_MISSING: view is not shareable externally")
        if str(view.origin_kind) == "untrusted_external_import":
            raise MCPToolError(
                "UNTRUSTED_EXTERNAL_IMPORT: imported documents are not readable"
            )

        rendered, _warnings = render_markdown(
            document,
            self._config.export,
            asset_names={},
            mermaid_image_map=None,
            replace_crop_with_mermaid_image=True,
            omit_mermaid_source_when_crop_present=False,
            mermaid_crop_fallback=True,
            include_toc=False,
        )
        engine = PrivacyPolicyEngine(effective_privacy)
        validator = PrivacyValidator(engine)
        rank = {
            PrivacyDecision.ALLOW: 0,
            PrivacyDecision.REVIEW: 1,
            PrivacyDecision.LOCAL_ONLY: 2,
            PrivacyDecision.BLOCK: 3,
        }
        worst = PrivacyDecision.ALLOW
        reasons: list[ReasonCode] = []

        def _require(candidate: PrivacyDecision, *codes: ReasonCode) -> None:
            nonlocal worst
            if rank.get(candidate, 3) > rank[worst]:
                worst = candidate
            for code in codes:
                if code not in reasons:
                    reasons.append(code)

        configured_canaries = tuple(
            dict.fromkeys(
                [
                    *effective_privacy.semantic.high_sensitivity_terms,
                    *effective_privacy.semantic.custom_terms,
                    *self._known_secrets(),
                ]
            )
        )
        validator._scan_text(  # noqa: SLF001 - independent pre-dispatch scan
            rendered,
            validator._canaries(configured_canaries),  # noqa: SLF001
            _require,
        )

        def _audit(event_type: str, decision: PrivacyDecision) -> None:
            try:
                if store.load_privacy_job(job_id) is None:
                    return
                store.append_privacy_audit_event(
                    job_id=job_id,
                    event_type=event_type,
                    policy_fingerprint=engine.policy_fingerprint,
                    decision=decision.value,
                    purpose=RequestPurpose.MCP_RESOURCE_READ.value,
                    reason_codes=tuple(reasons),
                )
            except Exception:
                return

        if worst is not PrivacyDecision.ALLOW:
            _audit("DENY", worst)
            codes = ",".join(code.value for code in reasons)
            raise MCPToolError(f"Privacy validation rejected resource ({codes})")
        _audit("DISPATCH", PrivacyDecision.ALLOW)
        return {
            "contents": [
                {
                    "uri": str(uri),
                    "mimeType": "text/markdown",
                    "text": self._privacy_filter.redact_text(rendered),
                }
            ]
        }

    def _read_resource(self, uri: Any) -> dict[str, Any]:
        kind, job_id = self._parse_resource_uri(uri)
        if kind == "jobs":
            payload = self._list_jobs_data(self._work_root.resolve())
            text = self._redact(json.dumps(payload, ensure_ascii=False, indent=2))
            text = self._privacy_filter.filter_resource("jobs", None, text)
            return {
                "contents": [
                    {
                        "uri": "videoscribe://jobs",
                        "mimeType": "application/json",
                        "text": text,
                    }
                ]
            }

        assert job_id is not None
        if kind == "document" and self._privacy_filter.job_is_private(job_id):
            return self._read_private_document_resource(uri, job_id)
        if kind == "document":
            job_out_dir = self._confined_job_dir(self._output_root, job_id)
            target = self._find_job_document_file(job_out_dir)
            mime_type = "text/markdown"
        elif kind == "provenance":
            job_out_dir = self._confined_job_dir(self._output_root, job_id)
            target = self._find_job_provenance_file(job_out_dir)
            mime_type = "application/json"
        else:  # manifest
            job_work_dir = self._confined_job_dir(self._work_root, job_id)
            target = self._find_job_manifest_file(job_work_dir)
            mime_type = "application/json"

        if target is None:
            raise FileNotFoundError(f"Resource not found: {uri}")

        resource_text = self._privacy_filter.filter_resource(
            kind, job_id, self._read_text_capped(target)
        )
        return {
            "contents": [
                {
                    "uri": str(uri),
                    "mimeType": mime_type,
                    "text": resource_text,
                }
            ]
        }

    # ------------------------------------------------------------------ progress notifications
    @staticmethod
    def _extract_progress_token(params_dict: dict[str, Any]) -> str | int | None:
        meta = params_dict.get("_meta")
        if not isinstance(meta, dict):
            return None
        token = meta.get("progressToken")
        if isinstance(token, bool):
            return None
        if isinstance(token, int):
            return token
        if isinstance(token, str) and token.strip():
            return token
        return None

    def _emit_progress(
        self,
        token: str | int | None,
        progress: int | float,
        total: int | float,
        message: str,
    ) -> None:
        if token is None or self._active_framing is None:
            return
        payload = {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": token,
                "progress": progress,
                "total": total,
                "message": self._privacy_filter.redact_text(self._redact(message)),
            },
        }
        self._write_frame(self._active_framing, payload)

    # ------------------------------------------------------------------ JSON-RPC dispatch
    def handle_request(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected a JSON object")

        has_id = "id" in message
        raw_id = message.get("id")
        if has_id and not _is_valid_jsonrpc_id(raw_id):
            return _jsonrpc_error(None, -32600, "Invalid Request: invalid id type")

        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(
                raw_id if has_id else None,
                -32600,
                "Invalid Request: jsonrpc must be '2.0'",
            )

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(
                raw_id if has_id else None,
                -32600,
                "Invalid Request: method must be a non-empty string",
            )

        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return None
            return _jsonrpc_error(raw_id, -32602, "Invalid params: expected an object")
        params_dict: dict[str, Any] = params if isinstance(params, dict) else {}

        # Notifications have no 'id' member and MUST NOT receive a response.
        if not has_id:
            return None

        if method == "initialize":
            client_version = params_dict.get("protocolVersion")
            negotiated = (
                client_version
                if isinstance(client_version, str)
                and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else "2024-11-05"
            )
            return _jsonrpc_result(
                raw_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "video-scribe", "version": __version__},
                },
            )

        if method == "notifications/initialized":
            return _jsonrpc_result(raw_id, {})

        if method == "ping":
            return _jsonrpc_result(raw_id, {})

        if method == "resources/list":
            return _jsonrpc_result(raw_id, {"resources": self._list_resources()})

        if method == "resources/read":
            uri = params_dict.get("uri")
            try:
                return _jsonrpc_result(raw_id, self._read_resource(uri))
            except MCPToolError as exc:
                return _jsonrpc_error(
                    raw_id, -32602, self._privacy_filter.redact_text(str(exc))
                )
            except FileNotFoundError as exc:
                return _jsonrpc_error(
                    raw_id,
                    -32002,
                    self._privacy_filter.redact_text(str(exc)),
                    {"uri": uri} if isinstance(uri, str) else None,
                )

        if method == "tools/list":
            return _jsonrpc_result(raw_id, {"tools": self._tools})

        if method == "tools/call":
            tool_name = params_dict.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(
                    raw_id, -32602, "Invalid params: tools/call requires tool 'name'"
                )
            raw_args = params_dict.get("arguments")
            if raw_args is None:
                tool_args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                tool_args = raw_args
            else:
                return _jsonrpc_error(
                    raw_id, -32602, "Invalid params: 'arguments' must be an object"
                )

            progress_token = self._extract_progress_token(params_dict)
            handler = self._tool_handlers.get(tool_name)
            try:
                if handler is None:
                    raise MCPToolError(f"Unknown tool: {tool_name}")
                self._emit_progress(progress_token, 0, 1, f"Starting {tool_name}")
                with contextlib.redirect_stdout(sys.stderr):
                    result = handler(tool_args)
                result = self._privacy_filter.filter_tool_result(tool_name, result)
                self._emit_progress(progress_token, 1, 1, f"Completed {tool_name}")
                return _jsonrpc_result(
                    raw_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False),
                            }
                        ],
                        "isError": False,
                    },
                )
            except Exception as exc:
                if handler is not None:
                    self._emit_progress(progress_token, 1, 1, f"Failed {tool_name}")
                safe_msg = self._privacy_filter.redact_text(
                    f"{exc.__class__.__name__}: {exc}"
                )
                err_payload = json.dumps({"error": safe_msg}, ensure_ascii=False)
                return _jsonrpc_result(
                    raw_id,
                    {
                        "content": [{"type": "text", "text": err_payload}],
                        "isError": True,
                    },
                )

        return _jsonrpc_error(raw_id, -32601, f"Method not found: {method}")

    # ------------------------------------------------------------------ stdio framing
    def _drain_exact(self, remaining: int) -> None:
        while remaining > 0:
            chunk = self._stdin.read(min(remaining, _DRAIN_CHUNK_BYTES))
            if not chunk:
                return
            remaining -= len(chunk)

    def _read_exact(self, length: int) -> bytes | None:
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self._stdin.read(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _drain_until_newline(self) -> None:
        while True:
            chunk = self._stdin.readline(_DRAIN_CHUNK_BYTES)
            if not chunk or chunk.endswith(b"\n"):
                return

    def _read_next_frame(self) -> tuple[_Framing, bytes | None, dict[str, Any] | None] | None:
        """Read one frame and return ``(framing, body_bytes, immediate_error_response)``."""
        while True:
            first_line = self._stdin.readline(MAX_MESSAGE_BYTES + 1)
            if not first_line:
                return None
            if len(first_line) > MAX_MESSAGE_BYTES:
                if not first_line.endswith(b"\n"):
                    self._drain_until_newline()
                return (
                    "ndjson",
                    None,
                    _jsonrpc_error(
                        None,
                        -32600,
                        f"Invalid Request: message exceeds {MAX_MESSAGE_BYTES} bytes",
                    ),
                )
            stripped = first_line.strip()
            if not stripped:
                continue

            lowered = stripped.lower()
            if lowered.startswith(b"content-length:") or lowered.startswith(b"content-type:"):
                headers: dict[str, str] = {}
                line = first_line
                oversized_header = False
                while True:
                    if len(line) > MAX_MESSAGE_BYTES:
                        oversized_header = True
                        break
                    line_str = line.decode("ascii", errors="replace").strip()
                    if not line_str:
                        break
                    if ":" in line_str:
                        k, v = line_str.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                    line = self._stdin.readline(MAX_MESSAGE_BYTES + 1)
                    if not line:
                        return None

                if oversized_header:
                    return (
                        "content_length",
                        None,
                        _jsonrpc_error(None, -32600, "Invalid Request: header too large"),
                    )

                raw_len = headers.get("content-length")
                if raw_len is None:
                    return (
                        "content_length",
                        None,
                        _jsonrpc_error(None, -32600, "Invalid Request: missing Content-Length"),
                    )
                try:
                    content_length = int(raw_len)
                except ValueError:
                    return (
                        "content_length",
                        None,
                        _jsonrpc_error(None, -32600, "Invalid Request: invalid Content-Length"),
                    )
                if content_length < 0:
                    return (
                        "content_length",
                        None,
                        _jsonrpc_error(None, -32600, "Invalid Request: negative Content-Length"),
                    )
                if content_length > MAX_MESSAGE_BYTES:
                    self._drain_exact(content_length)
                    return (
                        "content_length",
                        None,
                        _jsonrpc_error(
                            None,
                            -32600,
                            f"Invalid Request: message exceeds {MAX_MESSAGE_BYTES} bytes",
                        ),
                    )
                body = self._read_exact(content_length)
                if body is None:
                    return None
                return ("content_length", body, None)

            return ("ndjson", stripped, None)

    def _write_frame(self, framing: _Framing, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if framing == "content_length":
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            self._stdout.write(header + encoded)
        else:
            self._stdout.write(encoded + b"\n")
        self._stdout.flush()

    def serve_forever(self) -> None:
        """Process binary stdio JSON-RPC 2.0 frames until EOF."""
        while True:
            frame = self._read_next_frame()
            if frame is None:
                return
            framing, body, immediate_error = frame
            if immediate_error is not None:
                self._write_frame(framing, immediate_error)
                continue
            assert body is not None
            try:
                message = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._write_frame(
                    framing,
                    _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                )
                continue
            self._active_framing = framing
            try:
                response = self.handle_request(message)
            finally:
                self._active_framing = None
            if response is not None:
                self._write_frame(framing, response)
