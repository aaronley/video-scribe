# H4-A privacy benchmark artifacts

This directory holds the **frozen, public-safe** artifacts for the H4-A privacy
benchmark defined by FR-03 and H-ADR-11. Nothing here contains real corporate
documents, personal data, production screenshots or API keys.

## Splits

| Split | Storage | Purpose |
| --- | --- | --- |
| `dev_synth` | committed | Deterministic synthetic descriptors used by the fast CI lane. |
| `tuning_local` | gitignored (`benchmarks/h4a/local/`) | Private local tuning data. |
| `holdout_eval` | sealed (`benchmarks/h4a/holdout/`) | Independent H4-B evaluation data. |

FR-03 isolation is asserted **per dimension** across `source_document_id`,
`template_family_id`, `capture_device_id` and `scene_id`, plus file hashes,
pHash Hamming distance (`<= 6`) and 5-gram text Jaccard (`>= 0.85`). A
different composite hash is never accepted as evidence of isolation.

## Contents

- `manifests/dev_synth.json` — ten synthetic descriptors, one per leakage
  control L1..L10.
- `manifests/tuning_local.template.json` — empty template for private tuning
  data.
- `manifests/holdout_eval.template.json` — empty template for sealed data.
- `canary_registry.json` — fictional canary tokens only; every token uses
  `CANARY-H4A-` or a reserved `.invalid` domain.
- `rate_card.json` — synthetic model rates for H7 cost comparisons, not a
  vendor quote.
- `schema/dataset_manifest.schema.json` — descriptive JSON Schema; the Python
  validator is authoritative.

Local, holdout and gold directories are ignored by git:

```
benchmarks/h4a/local/
benchmarks/h4a/holdout/
benchmarks/h4a/gold/
```

## Commands

```bash
python -m video_scribe.privacy.benchmark_h4 smoke --json
python -m video_scribe.privacy.benchmark_h4 validate-manifest benchmarks/h4a/manifests/dev_synth.json
python -m video_scribe.privacy.benchmark_h4 check-splits \
  benchmarks/h4a/manifests/dev_synth.json \
  benchmarks/h4a/manifests/tuning_local.template.json \
  benchmarks/h4a/manifests/holdout_eval.template.json
python -m video_scribe.privacy.benchmark_h4 holdout --help
```

The smoke lane is offline, deterministic, reads only the synthetic dev split,
and must finish in under five seconds. It never opens `benchmarks/h4a/local/`
or `benchmarks/h4a/holdout/`.

## Gates

Hard gates G1..G10 are reported as `PASS`, `FAIL` or `BLOCKED`. A gate is never
reported as `PASS` when it was not executed or when the required real dataset
is absent; it stays `BLOCKED` until a sealed H4-B evaluation supplies evidence.

Statistical results for strata with fewer than 30 units are marked
`INSUFFICIENT_SAMPLE`. Abstentions and execution errors remain in every
applicable denominator and are never silently excluded.

## Governance

- H4-A data and metrics are frozen before downstream H2/H3/H6/H7 work.
- `dev_synth` is synthetic only. Real samples may appear only in the local or
  sealed splits.
- Sealed holdout access requires `allow_holdout=True`, an evaluator
  attestation whose implemented and evaluated subsystems are disjoint, and a
  passing FR-03 isolation check against the dev and tuning splits.
- Owners: DeepSeek authors `src/video_scribe/privacy/benchmark_h4/` and these
  artifacts; Hydrogen reviews and signs H4-A. The H4-B evaluator must not be an
  implementer of the evaluated track.
