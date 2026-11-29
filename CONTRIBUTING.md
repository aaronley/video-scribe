# Contributing to Video-Scribe

Thanks for your interest in Video-Scribe! Bug reports, documentation fixes, and pull requests are all welcome.

Please read this guide before opening a PR. It covers the local setup, the checks we run, and the few engineering invariants that keep long-running extraction reliable.

## Development Environment

Video-Scribe requires **Python 3.11–3.12** and [`uv`](https://docs.astral.sh/uv/).

```bash
# Install the project with development dependencies
uv sync --extra dev

# Create a local environment file (never commit it)
cp .env.example .env        # Windows PowerShell: copy .env.example .env
```

Then edit `.env` and fill in `VIDEO_SCRIBE_VLM_BASE_URL`, `VIDEO_SCRIBE_VLM_API_KEY`, and `VIDEO_SCRIBE_VLM_MODEL` if you want to run a real extraction. Most tests do not need these values.

Optional external tools, needed only for the corresponding features:

- `ffmpeg` / `ffprobe` — video ingest and audio extraction
- `pandoc` — native editable OMML equations in `.docx` (falls back to `python-docx`)
- A local Chromium / Edge / Chrome — rendering Mermaid diagrams into `.docx`

See [README.md](README.md) for installation details and usage examples.

## Running Checks

Run these before opening a pull request:

```bash
# Lint
uv run ruff check src tests

# Unit, adversarial, and integration tests
uv run pytest tests/unit tests/adversarial tests/integration

# Zero-API synthetic regression benchmark
uv run video-scribe benchmark --json
```

The test suite generates synthetic videos and fixtures into temporary directories, so it does not require real recordings or API credits.

## Core Engineering Invariants

These constraints are non-negotiable; changes that violate them will not be merged.

- **O(1) streaming memory for video ingest.** Process frames through FFmpeg streaming pipes. Never load a whole video, or an unbounded frame set, into memory.
- **Atomic checkpoints before paid VLM calls.** Persist recognition results transactionally to SQLite (or the job working directory) before the next call, so an interrupted run resumes with zero duplicate API usage.
- **No secrets in code, logs, tests, or fixtures.** API keys come from the environment or `.env` only. Never print them, and never commit a real `.env`.
- **Windows and UTF-8 compatibility.** Pass subprocess arguments as lists (`shell=False`), set explicit `utf-8` encoding, drain child pipes to avoid deadlocks, and use `pathlib.Path` for paths.
- **Schema-first changes.** Cross-module data structures live in `src/video_scribe/schemas/` and are documented in the architecture contracts. Do not silently change an interface; propose the contract change in an issue or PR first.

The full standards are in [docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md), and the pipeline design is in [docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md).

## Commit and Pull Request Workflow

1. Fork the repository and create a focused branch.
2. Make your change, add or update tests, and run the checks above.
3. Commit using [Conventional Commits](https://www.conventionalcommits.org/):

   ```text
   <type>(<scope>): <summary>
   ```

   Common types are `feat`, `fix`, `docs`, `test`, `refactor`, and `chore`. For example:

   ```text
   fix(stitching): preserve split tables across page boundaries
   ```

4. Open a pull request against `main`, fill in the PR template, and link the related issue. Keep each PR small enough to review.

If you are unsure whether a change fits, open an issue first. Early discussion is cheaper than a large rewrite.

## Maintainer Multi-Agent Scaffolding

You may notice files such as [`AGENTS.md`](AGENTS.md), [`docs/governance/`](docs/governance/), [`config/agent-routing.yaml`](config/agent-routing.yaml), [`paseo.json`](paseo.json), and [`.worktreeinclude`](.worktreeinclude) in the repository. These are kept transparently as the maintainer's multi-agent engineering scaffolding: role definitions, review rules, and worktree configuration used to develop Video-Scribe.

**External contributors do not need Paseo, Orca, or any multi-agent harness to contribute.** A normal fork, branch, commit, and pull request is always welcome, and a conventional pull request is reviewed on its merits like any other.

## Security

Please do not report security vulnerabilities in a public issue. Follow [SECURITY.md](SECURITY.md) instead.

## Release History

See [CHANGELOG.md](CHANGELOG.md) for what has shipped.

## Releasing to PyPI (Maintainers)

Releases are published via PyPI Trusted Publishing (OIDC) by [`.github/workflows/release.yml`](.github/workflows/release.yml).

1. **One-time PyPI Trusted Publisher setup** on `https://pypi.org/manage/account/publishing/`:
   - **PyPI Project Name:** `video-scribe`
   - **Owner:** `aaronley`
   - **Repository name:** `video-scribe`
   - **Workflow name:** `release.yml`
   - **Environment name:** `pypi` (configure a matching `pypi` environment in GitHub repository settings)
2. **Release steps:**
   1. Bump `version` in `pyproject.toml` and update `CHANGELOG.md`.
   2. Commit the changes on `main`.
   3. Tag the release: `git tag -a vX.Y.Z -m "Video-Scribe vX.Y.Z"`.
   4. Push `main` and the tag: `git push origin main vX.Y.Z`.
