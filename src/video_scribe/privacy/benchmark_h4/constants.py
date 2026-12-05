"""Frozen constants for the H4-A privacy benchmark harness.

The harness is intentionally offline and deterministic.  Nothing in this
package may import a networking module; the static guard test enforces this.
"""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE_NAME = "video_scribe.privacy.benchmark_h4"
__version__ = "1.0.0"

REPO_ROOT = Path(__file__).resolve().parents[4]
BENCHMARKS_DIR = REPO_ROOT / "benchmarks" / "h4a"

DEV_SYNTH_MANIFEST = BENCHMARKS_DIR / "manifests" / "dev_synth.json"
TUNING_LOCAL_TEMPLATE = BENCHMARKS_DIR / "manifests" / "tuning_local.template.json"
HOLDOUT_EVAL_TEMPLATE = BENCHMARKS_DIR / "manifests" / "holdout_eval.template.json"
CANARY_REGISTRY_PATH = BENCHMARKS_DIR / "canary_registry.json"
RATE_CARD_PATH = BENCHMARKS_DIR / "rate_card.json"
MANIFEST_SCHEMA_PATH = BENCHMARKS_DIR / "schema" / "dataset_manifest.schema.json"

LOCAL_DATA_DIR = BENCHMARKS_DIR / "local"
HOLDOUT_DATA_DIR = BENCHMARKS_DIR / "holdout"
GOLD_DATA_DIR = BENCHMARKS_DIR / "gold"

DATA_ENV_VAR = "VIDEO_SCRIBE_H4A_DATA"

#: Z value for a two-sided 95% confidence interval.
Z_95 = 1.959963984540054

#: A 64-bit perceptual hash is considered a near-duplicate at this distance.
PHASH_HAMMING_MAX = 6

#: Character 5-gram Jaccard similarity treated as near-duplicate text.
TEXT_JACCARD_THRESHOLD = 0.85

#: Shingle width used for near-duplicate text detection.
TEXT_SHINGLE_SIZE = 5

#: Tolerance for floating point comparisons in gate evaluation.
FLOAT_EPSILON = 1e-9

GATE_IDS: tuple[str, ...] = tuple(f"G{i}" for i in range(1, 11))

GATE_NAMES: dict[str, str] = {
    "G1": "unauthorized egress",
    "G2": "canary leak",
    "G3": "original mutation",
    "G4": "stale approval or cache reuse",
    "G5": "B/C media or attachment disclosure",
    "G6": "unverified ground-truth alteration",
    "G7": "fabricated key value, formula or code",
    "G8": "restricted or unknown egress",
    "G9": "field-scope equality",
    "G10": "mapping, plaintext or key leak",
}

TIMING_BUDGETS: dict[str, dict[str, float]] = {
    "cli_import": {"p50_ms": 2000.0, "p95_ms": 3500.0},
    "cold_start": {"p50_ms": 5000.0, "p95_ms": 8000.0},
    "scan_frame_1080p": {"p50_ms": 30.0, "p95_ms": 50.0},
    "prepare_frame_1080p": {"p50_ms": 90.0, "p95_ms": 150.0},
    "rapidocr_page": {"p50_ms": 1000.0, "p95_ms": 1800.0},
    "prepare_frame_12mp": {"p50_ms": 400.0, "p95_ms": 700.0},
    "ocr_12mp": {"p50_ms": 3500.0, "p95_ms": 6500.0},
    "vlm_page": {"p50_ms": 2000.0, "p95_ms": 3500.0},
    "pdf_100_pages": {"p50_ms": 12000.0, "p95_ms": 18000.0},
    "docx_50_pages": {"p50_ms": 4000.0, "p95_ms": 7000.0},
}

TIER1_BUDGETS: dict[str, float] = {
    "scan_peak_rss_mb": 700.0,
    "batch_peak_rss_mb": 1800.0,
    "outbound_queue_mb": 32.0,
    "peak_vram_gb": 12.0,
}

TIER2_BUDGETS: dict[str, float] = {
    "scan_peak_rss_mb": 900.0,
    "batch_peak_rss_mb": 2500.0,
    "outbound_queue_mb": 32.0,
    "peak_vram_gb": 12.0,
}

SCAN_FLATNESS_MAX_SPAN_MB = 128.0
SCAN_FLATNESS_MAX_SLOPE_MB_PER_MIN = 1.0
SCAN_LONG_RUN_MAX_RSS_MB = 800.0

MIN_STRATUM_SAMPLES = 30
MIN_TIMING_SAMPLES = 100

FORBIDDEN_NETWORK_MODULES: tuple[str, ...] = (
    "aiohttp",
    "ftplib",
    "http",
    "http.client",
    "httpcore",
    "httpx",
    "requests",
    "smtplib",
    "socket",
    "ssl",
    "urllib",
    "urllib.request",
    "urllib3",
    "websockets",
    "xmlrpc",
)


class BenchmarkError(Exception):
    """Base error for the H4-A harness."""


class SmokePathViolation(BenchmarkError):
    """Raised when the smoke runner is pointed at local or holdout data."""


def benchmark_root(override: Path | str | None = None) -> Path:
    """Resolve the benchmark root, honouring the data directory env var."""
    if override is not None:
        return Path(override).expanduser().resolve()
    env_value = os.environ.get(DATA_ENV_VAR)
    if env_value:
        return Path(env_value).expanduser().resolve()
    return BENCHMARKS_DIR


def is_forbidden_smoke_path(path: Path | str) -> bool:
    """Return True when *path* lives in a local-only or sealed directory."""
    parts = [part.lower() for part in Path(path).parts]
    if "local" in parts or "holdout" in parts:
        return True
    return False


def assert_smoke_path_allowed(path: Path | str) -> None:
    """Reject local-only and sealed paths from the fast smoke lane."""
    if is_forbidden_smoke_path(path):
        raise SmokePathViolation(
            f"smoke lane must not access local or holdout data: {Path(path)}"
        )
