"""Command line entry point for the H4-A benchmark harness."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .canaries import CanaryRegistry, load_canary_registry
from .constants import BenchmarkError
from .manifest import (
    DatasetManifest,
    ManifestValidationError,
    load_manifest,
    manifest_sha256,
    validate_manifest,
)
from .runners.holdout import (
    HoldoutAccessError,
    run_holdout,
)
from .runners.local import run_local
from .runners.smoke import run_smoke
from .splits import SplitLeakageError, check_isolation
from .taxonomy import Violation

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_REFUSED = 2


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def emit_json(payload: Any) -> None:
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=_json_default,
            allow_nan=False,
        )
    )


def _violations_payload(violations: list[Violation]) -> list[dict[str, Any]]:
    return [violation.to_dict() for violation in violations]


def _load_registry(path: Path | str | None) -> CanaryRegistry | None:
    if path is None:
        return None
    return load_canary_registry(path)


def _cmd_smoke(args: argparse.Namespace) -> int:
    payload = run_smoke(
        work_dir=args.work_dir,
        benchmarks_dir=args.benchmarks_dir,
    )
    if args.json:
        emit_json(payload)
    else:
        counts = payload["gate_counts"]
        print(f"smoke status: {payload['status']}")
        print(
            "gates: "
            f"{counts['PASS']} PASS / {counts['FAIL']} FAIL / "
            f"{counts['BLOCKED']} BLOCKED"
        )
        summary = payload["detection_summary"]
        print(f"canary leaks: {summary['canary_leak_count']}")
        print(f"residual leak rate: {summary['residual_leak_rate']}")
        print(f"elapsed_ms: {payload['elapsed_ms']:.1f}")
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    registry = _load_registry(args.registry)
    violations = validate_manifest(manifest, registry=registry)
    payload: dict[str, Any] = {
        "status": "ok" if not violations else "invalid",
        "manifest": str(Path(args.manifest)),
        "dataset_id": manifest.dataset_id,
        "item_count": len(manifest.items),
        "manifest_sha256": manifest_sha256(manifest),
        "failure_count": len(violations),
        "violations": _violations_payload(violations),
    }
    if args.json:
        emit_json(payload)
    elif violations:
        print(f"manifest invalid: {len(violations)} violation(s)")
        for violation in violations:
            print(f"- {violation.code}: {violation.message}")
    else:
        print(
            f"manifest ok: {manifest.dataset_id} "
            f"({len(manifest.items)} items)"
        )
    return EXIT_OK if not violations else EXIT_FAILURE


def _cmd_check_splits(args: argparse.Namespace) -> int:
    manifests = [load_manifest(path) for path in args.manifests]
    report = check_isolation(manifests)
    payload = report.to_dict()
    if args.json:
        emit_json(payload)
    elif report.ok:
        print(f"split isolation ok: {report.checked_items} items checked")
    else:
        print(f"split leakage: {len(report.violations)} violation(s)")
        for violation in report.violations:
            print(
                f"- {violation.dimension}: {violation.item_a} vs "
                f"{violation.item_b} ({violation.split_a}/{violation.split_b})"
            )
    return EXIT_OK if report.ok else EXIT_FAILURE


def _cmd_holdout(args: argparse.Namespace) -> int:
    if not args.allow_holdout:
        print(
            "refused: sealed holdout requires --allow-holdout",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    if not args.attestation:
        print(
            "refused: sealed holdout requires --attestation",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    attestation_payload = json.loads(
        Path(args.attestation).read_text(encoding="utf-8")
    )
    isolation_manifests: list[DatasetManifest] = [
        load_manifest(path) for path in args.isolation
    ]
    report = run_holdout(
        args.manifest,
        allow_holdout=True,
        attestation=attestation_payload,
        isolation_manifests=isolation_manifests,
        consumed_marker=args.consumed_marker,
    )
    payload = report.to_dict()
    if args.json:
        emit_json(payload)
    else:
        print(
            f"holdout ok: {payload['item_count']} items evaluated by "
            f"{payload['evaluator_id']}"
        )
    return EXIT_OK


def _cmd_local(args: argparse.Namespace) -> int:
    payload = run_local(
        args.manifest,
        allow_holdout=args.allow_holdout,
        allow_local_only=args.allow_local_only,
        extra_manifests=args.extra,
    )
    if args.json:
        emit_json(payload)
    else:
        print(f"local manifest status: {payload['status']}")
    return EXIT_OK if payload["status"] == "ok" else EXIT_FAILURE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m video_scribe.privacy.benchmark_h4",
        description="Offline H4-A privacy benchmark harness (synthetic CI lane).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    smoke = subparsers.add_parser("smoke", help="run the fast synthetic smoke lane")
    smoke.add_argument("--json", action="store_true", help="emit JSON only")
    smoke.add_argument(
        "--benchmarks-dir",
        type=Path,
        default=None,
        help="override the benchmark artifact root",
    )
    smoke.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="optional directory for smoke output artifacts",
    )
    smoke.set_defaults(handler=_cmd_smoke)

    validate = subparsers.add_parser(
        "validate-manifest", help="validate a dataset manifest"
    )
    validate.add_argument("manifest", type=Path)
    validate.add_argument("--registry", type=Path, default=None)
    validate.add_argument("--json", action="store_true")
    validate.set_defaults(handler=_cmd_validate)

    splits = subparsers.add_parser(
        "check-splits", help="check FR-03 isolation across manifests"
    )
    splits.add_argument("manifests", type=Path, nargs="+")
    splits.add_argument("--json", action="store_true")
    splits.set_defaults(handler=_cmd_check_splits)

    holdout = subparsers.add_parser(
        "holdout", help="run the sealed holdout (requires attestation)"
    )
    holdout.add_argument("--manifest", type=Path, required=True)
    holdout.add_argument("--attestation", type=Path, default=None)
    holdout.add_argument("--isolation", type=Path, nargs="*", default=[])
    holdout.add_argument("--allow-holdout", action="store_true")
    holdout.add_argument("--consumed-marker", type=Path, default=None)
    holdout.add_argument("--json", action="store_true")
    holdout.set_defaults(handler=_cmd_holdout)

    local = subparsers.add_parser(
        "local", help="validate a local tuning manifest"
    )
    local.add_argument("--manifest", type=Path, required=True)
    local.add_argument("--allow-holdout", action="store_true")
    local.add_argument("--allow-local-only", action="store_true")
    local.add_argument("--extra", type=Path, nargs="*", default=[])
    local.add_argument("--json", action="store_true")
    local.set_defaults(handler=_cmd_local)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except HoldoutAccessError as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except SplitLeakageError as error:
        print(f"split leakage: {error}", file=sys.stderr)
        return EXIT_FAILURE
    except ManifestValidationError as error:
        print(f"manifest invalid: {error}", file=sys.stderr)
        return EXIT_FAILURE
    except (BenchmarkError, FileNotFoundError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
