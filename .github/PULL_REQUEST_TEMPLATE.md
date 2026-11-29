## Summary

<!-- What does this pull request change, and why? -->

## Related Issue

<!-- Link the issue this addresses, e.g. "Closes #123". Write "N/A" if none. -->

## Type of Change

- [ ] Bug fix
- [ ] New feature
- [ ] Documentation update
- [ ] Refactor or performance improvement
- [ ] Test or benchmark improvement
- [ ] Other (describe below)

## Verification

- [ ] `uv run ruff check src tests`
- [ ] `uv run pytest tests/unit tests/adversarial tests/integration`
- [ ] `uv run video-scribe benchmark --json`

## Invariants Checked

- [ ] O(1) streaming memory for video ingest (no unbounded frame loading)
- [ ] No secrets, real API keys, or personal data in code, logs, tests, or fixtures
- [ ] Windows and UTF-8 compatibility preserved (list subprocess args, explicit encoding, safe pipe handling)
