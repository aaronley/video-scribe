# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.4.x   | Yes       |
| 0.3.x   | Yes       |
| 0.2.x   | Yes       |
| 0.1.x   | Yes       |

## Reporting a Vulnerability

Please report security issues **privately** through GitHub Security Advisories:

<https://github.com/aaronley/video-scribe/security/advisories/new>

Do not open a public issue, discussion, or pull request for a suspected vulnerability. Please include the affected version, a description of the impact, and reproduction steps or a proof of concept where possible. You will receive an acknowledgement and updates through the advisory thread.

## Security Boundaries

Video-Scribe runs locally and handles documents, media, and model credentials. The following guarantees define its security posture:

- **API keys are never logged.** VLM credentials are loaded only from environment variables or a local `.env` file, and are not written to logs, reports, job metadata, or test fixtures. Upstream error messages are sanitized before display.
- **The review server is loopback-only.** `video-scribe report --serve` binds strictly to `127.0.0.1`. It validates the `Host` header against DNS rebinding, requires an in-memory per-session token on every `/api/*` request, emits no `Access-Control-Allow-Origin` header (same-origin CSRF protection), and persists review state with atomic file replacement.
- **Offline reports treat content as untrusted.** The generated `inspection_report.html` inserts extracted text via `textContent` / `createTextNode` rather than HTML injection, and sanitizes rendered SVG through a `DOMParser` allowlist before display.

## Scope

This policy covers the code in this repository. Vulnerabilities in third-party dependencies should be reported to their respective maintainers, though we welcome a heads-up if a dependency issue affects Video-Scribe.
