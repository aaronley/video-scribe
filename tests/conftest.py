"""Host isolation for the whole test session.

Prevents developer machines' real ``~/VideoScribe`` settings or
``~/.video-scribe/studio_pointer.json`` from leaking into test results.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")


@pytest.fixture(autouse=True, scope="session")
def _disable_host_studio_fallback() -> None:
    os.environ.setdefault("VIDEO_SCRIBE_NO_STUDIO_FALLBACK", "1")
    yield
