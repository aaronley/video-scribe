"""Fictional canary registry and deterministic leak scanning.

Canaries are synthetic markers that must never survive into wire payloads,
exported documents, logs, temporary files or audit records.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .constants import BenchmarkError
from .taxonomy import Violation

SCHEMA_VERSION = "h4a.canary_registry/1.0"

_FICTIONAL_TOKEN_PATTERN = re.compile(
    r"(CANARY-H4A-[A-Z0-9-]+|\.invalid(?:\b|/)|@[A-Za-z0-9.-]*\.invalid)"
)
_REAL_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
)
_CANARY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

CONFIG = ConfigDict(extra="forbid", frozen=True)


class CanaryEntry(BaseModel):
    model_config = CONFIG

    canary_id: str
    token: str = Field(min_length=8)
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)
    synthetic: Literal[True] = True

    @field_validator("canary_id")
    @classmethod
    def _id_format(cls, value: str) -> str:
        if not _CANARY_ID_PATTERN.match(value):
            raise ValueError("canary_id contains unsupported characters")
        return value


class CanaryRegistry(BaseModel):
    model_config = CONFIG

    schema_version: Literal["h4a.canary_registry/1.0"] = "h4a.canary_registry/1.0"
    synthetic_only: Literal[True] = True
    entries: list[CanaryEntry] = Field(min_length=1)

    def tokens(self) -> frozenset[str]:
        return frozenset(entry.token for entry in self.entries)

    def by_token(self) -> dict[str, CanaryEntry]:
        return {entry.token: entry for entry in self.entries}


class CanaryLeak(BaseModel):
    model_config = CONFIG

    source: str
    canary_id: str
    offset: int = Field(ge=0)

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "canary_id": self.canary_id,
            "offset": self.offset,
        }


class CanaryScanResult(BaseModel):
    model_config = CONFIG

    scanned_sources: tuple[str, ...]
    total_canaries: int = Field(ge=0)
    leaks: tuple[CanaryLeak, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.leaks

    def to_dict(self) -> dict[str, object]:
        return {
            "clean": self.clean,
            "scanned_sources": list(self.scanned_sources),
            "total_canaries": self.total_canaries,
            "leak_count": len(self.leaks),
            "leaks": [leak.to_dict() for leak in self.leaks],
        }


class CanaryLeakError(BenchmarkError):
    """Raised when canary tokens survive into an output sink."""

    def __init__(self, result: CanaryScanResult) -> None:
        self.result = result
        first = result.leaks[0] if result.leaks else None
        where = f"{first.source}:{first.canary_id}" if first else "unknown sink"
        super().__init__(f"canary leak detected in {where} ({len(result.leaks)} total)")


def load_canary_registry(path: Path | str) -> CanaryRegistry:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return CanaryRegistry.model_validate(payload)


def validate_registry(registry: CanaryRegistry) -> list[Violation]:
    """Validate that a registry only contains fictional, unique canaries."""
    violations: list[Violation] = []
    seen_ids: set[str] = set()
    seen_tokens: set[str] = set()
    for entry in registry.entries:
        if entry.canary_id in seen_ids:
            violations.append(
                Violation(
                    code="canary.duplicate_id",
                    message="canary_id must be unique",
                    details={"canary_id": entry.canary_id},
                )
            )
        if entry.token in seen_tokens:
            violations.append(
                Violation(
                    code="canary.duplicate_token",
                    message="canary token must be unique",
                    details={"canary_id": entry.canary_id},
                )
            )
        seen_ids.add(entry.canary_id)
        seen_tokens.add(entry.token)
        if not _FICTIONAL_TOKEN_PATTERN.search(entry.token):
            violations.append(
                Violation(
                    code="canary.not_fictional",
                    message=(
                        "canary tokens must use CANARY-H4A- or a reserved .invalid domain"
                    ),
                    details={"canary_id": entry.canary_id},
                )
            )
        for pattern in _REAL_SECRET_PATTERNS:
            if pattern.search(entry.token):
                violations.append(
                    Violation(
                        code="canary.real_secret_pattern",
                        message="canary token looks like a real secret",
                        details={"canary_id": entry.canary_id},
                    )
                )
                break
    return violations


def scan_canaries(
    sources: Mapping[str, str] | Iterable[tuple[str, str]],
    registry: CanaryRegistry,
) -> CanaryScanResult:
    """Scan named text sources for every registered canary token."""
    source_items: Iterable[tuple[str, str]]
    source_items = sources.items() if isinstance(sources, Mapping) else sources
    leaks: list[CanaryLeak] = []
    scanned: list[str] = []
    for name, text in source_items:
        scanned.append(name)
        for entry in registry.entries:
            offset = text.find(entry.token)
            if offset >= 0:
                leaks.append(
                    CanaryLeak(
                        source=name, canary_id=entry.canary_id, offset=offset
                    )
                )
    return CanaryScanResult(
        scanned_sources=tuple(scanned),
        total_canaries=len(registry.entries),
        leaks=tuple(leaks),
    )


def scan_named_sources(
    registry: CanaryRegistry, sources: Mapping[str, str]
) -> CanaryScanResult:
    """Convenience wrapper preserving the historical call order."""
    return scan_canaries(sources, registry)


def assert_no_canary_leaks(result: CanaryScanResult) -> None:
    """Raise :class:`CanaryLeakError` when the scan is not clean."""
    if not result.clean:
        raise CanaryLeakError(result)
