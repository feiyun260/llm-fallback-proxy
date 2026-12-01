# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-01

### Added

- Local OpenAI-compatible chat completions and model listing on Python 3.10+ with no third-party runtime dependencies.
- Ordered tier routing and transparent failover for failed upstreams, including JSON body errors, empty completions, and SSE errors detected before response headers are sent. SSE probing supports reasoning and tool calls.
- Per-upstream cooldown, text-only filtering for image requests, expiry and pause windows, request-level upstream skips, and per-provider payload normalization.
- JSON config hot reload with last-known-good recovery, offline validation, and API keys read from environment placeholders.
- Health metadata, the `X-Fallback-Winner` response header, and optional JSONL auditing with timing and attempt outcomes.
- Loopback-first binding, browser origin checks, upstream redirect blocking, loopback proxy bypass, and configurable request, response, and SSE size limits.
- `--doctor` for concurrent upstream probes and per-tier health coverage, with table and JSON reports.
- `init` for interactive or unattended generation of minimal and coding-agent configs with overwrite protection.
- An offline dashboard at `/ui` and `/`, backed by a sanitized, in-memory `/api/recent` history of the last 50 routed requests.
- English and Simplified Chinese setup and observability documentation.

### Fixed

- Enforce loopback `Host` and same-port browser `Origin` checks, support IPv6 loopback, and warn when binding beyond loopback without client authentication.
- Keep audit and doctor failures from interrupting responses or JSON reports; bound recent request history to 20 attempts per entry without truncating disk audit logs.
- Harden the dashboard's content security policy, show configured target models, and keep tables within the viewport.
