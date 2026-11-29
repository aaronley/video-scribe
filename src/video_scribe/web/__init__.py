"""Lightweight zero-CLI loopback Web Studio for Video-Scribe (Phase 11.1)."""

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
