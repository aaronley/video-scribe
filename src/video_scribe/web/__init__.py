"""Lightweight zero-CLI loopback Web Studio for Video-Scribe (Phase 11.1)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from video_scribe.web.server import (
        STUDIO_TEMPLATE_PATH,
        StudioJobManager,
        StudioJobRecord,
        WebStudioServer,
    )

__all__ = [
    "STUDIO_TEMPLATE_PATH",
    "StudioJobManager",
    "StudioJobRecord",
    "WebStudioServer",
]

_LAZY_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        from video_scribe.web import server

        value = getattr(server, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_EXPORTS)
