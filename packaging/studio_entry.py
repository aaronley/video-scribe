"""PyInstaller entry point for the portable Video-Scribe Studio executable."""

from __future__ import annotations

import multiprocessing

from video_scribe.web.launcher import launch_studio_gui


def main() -> None:
    """Initialize frozen multiprocessing support and launch Video-Scribe Studio."""
    multiprocessing.freeze_support()
    raise SystemExit(launch_studio_gui())


if __name__ == "__main__":
    main()
