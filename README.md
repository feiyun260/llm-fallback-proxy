# llm-fallback-proxy

[![CI](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml/badge.svg)](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **Language**: **English** | [简体中文 (Chinese README)](README.zh-CN.md)

**A zero-dependency, local OpenAI-compatible LLM fallback gateway built for AI coding agents and automation pipelines.**

Most reverse proxies only fail over when an upstream returns a non-200 HTTP status. In real-world LLM workflows, providers frequently return **HTTP 200** followed by an empty SSE stream, an in-stream `{"error": ...}` frame, a 429 burst, or a 400 error when you send an image to a text-only free model—crashing long-running coding agents mid-task.

`llm-fallback-proxy` sits on `127.0.0.1` and solves this with **pre-commit SSE stream probing**, **per-upstream cooldown circuit breaking**, **capability-aware multimodal skipping**, **quota/expiry window guards**, and **strict no-redirect key protection**—using nothing but the Python 3.10+ standard library.

---

## How It Works

```text
Coding Agent / CLI (OpenCode, Pi, Continue, Cursor, scripts...)
        │  POST /v1/chat/completions  (model: "tier-free")
        ▼
┌────────────────────────────────────────────────────────────────────┐
│                     llm-fallback-proxy (127.0.0.1)                 │
│                                                                    │
│  1. Hot-reload JSON config (atomic last-known-good fallback)       │
│  2. Skip upstreams that are:                                       │
│     • disabled / missing API key / X-Skip-Upstreams                │
│     • expired (expires_at) or paused (pause_until)                 │
│     • text_only when request contains images                       │
│     • cooling down (unless every eligible upstream is cooling)     │
│  3. Normalize payload (strip_reasoning / min_max_tokens / effort)  │
│  4. Send upstream POST with HTTP 3xx redirects blocked             │
│  5. Probe response BEFORE committing HTTP 200 to client:           │
│     • SSE: buffer until real output / reasoning streak / error     │
│     • JSON: reject body errors and empty completions               │
│  6. Fail over transparently on 402/403/429/5xx/empty/stream_error  │
│  7. Relay stream + X-Fallback-Winner header + JSONL audit record   │
└────────────────────────────────────────────────────────────────────┘
        │                    │                    │
        ▼                    ▼                    ▼
  Upstream #1          Upstream #2          Upstream #3
 (Free / Promo)      (Subscription)       (Pay-as-you-go)
```

---

## Why Not a Generic Proxy or Heavy Gateway?

| Capability | Generic HTTP Proxy | Heavy LLM Gateways | `llm-fallback-proxy` |
|---|---|---|---|
| Runtime dependencies | Nginx / Caddy | Docker + DB + Redis + pip tree | **Zero (Python 3.10+ stdlib only)** |
| Fail over on HTTP 200 empty SSE / in-stream `error` | No | Often partial | **Yes (`probe_stream` buffers before committing headers)** |
| Reasoning-model SSE support (`reasoning_content` / `reasoning`) | No | Varies | **Yes (short & long reasoning streams)** |
| Auto-skip text-only models on image requests | No | Rarely | **Yes (recursive multimodal scan)** |
| Promotional credit expiry / quota reset guard | No | Manual | **Yes (`expires_at` & `pause_until` ISO-8601 windows)** |
| Block HTTP 3xx Bearer token leakage | Manual | Varies | **Built-in (`_NoUpstreamRedirect`)** |
| Hot-reload config without restart | Reload required | Restart / Admin API | **Automatic on file change (atomic rollback on error)** |

---

## Quick Start

### 1. Clone or install

```bash
git clone https://github.com/feiyun260/llm-fallback-proxy.git
cd llm-fallback-proxy

# Option A: run directly without installing anything
PYTHONPATH=src python3 -m llm_fallback_proxy --validate --config examples/config.minimal.json

# Option B: install editable CLI command
pip install -e .
llm-fallback-proxy --version
```

### 2. Export API keys and start the proxy

```bash
export OPENROUTER_API_KEY="sk-or-..."
export OPENAI_API_KEY="your-openai-key"

llm-fallback-proxy init --non-interactive --preset minimal --output config.json
# Or copy examples/config.minimal.json to config.json when running without installation.
# If installed with `pip install -e .`:
llm-fallback-proxy --config config.json
# Or without installing:
PYTHONPATH=src python3 -m llm_fallback_proxy --config config.json
# llm-fallback-proxy v0.1.0 listening on http://127.0.0.1:18791/v1
```

### 3. Test with `curl`

```bash
# Check health & active routing chains (API keys are never exposed)
curl -s http://127.0.0.1:18791/health | python3 -m json.tool

# Send a chat completion request against a logical tier
curl -i http://127.0.0.1:18791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "tier-free",
    "messages": [{"role": "user", "content": "Reply with OK"}],
    "stream": true
  }'
```

Look for the `X-Fallback-Winner` response header to see which upstream served the request.

---

## Connecting Coding Agents

Point any OpenAI-compatible tool at `http://127.0.0.1:18791/v1` and use your configured tier names (`tier-free`, `tier-balanced`, `tier-frontier`, etc.) as model IDs.

<details>
<summary>OpenCode (<code>~/.config/opencode/opencode.json</code>)</summary>

```json
{
  "provider": {
    "fallback": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:18791/v1",
        "apiKey": "local"
      },
      "models": {
        "tier-free": { "name": "Fallback Free Tier" },
        "tier-balanced": { "name": "Fallback Balanced Tier" }
      }
    }
  }
}
```
</details>

<details>
<summary>OpenAI Python SDK</summary>

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18791/v1", api_key="local")
resp = client.chat.completions.create(
    model="tier-free",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(resp.choices[0].message.content)
```
</details>

---

## Configuration Reference

See [examples/config.coding-agent.json](examples/config.coding-agent.json) for a full multi-tier template.

### Top-level options

| Field | Type | Default | Description |
|---|---|---|---|
| `host` | string | `"127.0.0.1"` | Bind host (changes require restart; `--validate` shows config file values) |
| `port` | int | `18791` | Bind port (`1..65535`, changes require restart) |
| `default_tier` | string \| null | `null` | Fallback tier when requested model is unknown (`null` or omitted returns HTTP 400) |
| `audit_log` | string \| null | `null` | Optional path to append structured JSONL audit records |
| `max_request_bytes` | int | `10485760` | Maximum POST body size (10 MiB) |
| `max_response_bytes` | int | `16777216` | Maximum non-stream upstream response size (16 MiB) |
| `cooldown.failure_threshold` | int | `3` | Consecutive failures before cooling an upstream |
| `cooldown.cooldown_seconds` | number | `180` | Cooldown duration in seconds |
| `stream_probe.reasoning_lines` | int | `12` | Consecutive reasoning SSE chunks needed to commit early |
| `stream_probe.max_lines` | int | `1500` | Max SSE lines inspected during probing |
| `stream_probe.max_line_bytes` | int | `262144` | Max bytes per SSE line (256 KiB) |
| `stream_probe.max_buffer_bytes` | int | `2097152` | Max total buffered bytes while probing (2 MiB) |
| `upstreams` | object | required | Map of upstream name -> upstream settings |
| `tiers` | object | required | Map of tier name -> ordered list of upstream names |

### Per-upstream options

| Field | Type | Default | Description |
|---|---|---|---|
| `url` | string | required | Full HTTP(S) chat completions endpoint URL |
| `model` | string | required | Target model ID sent to the upstream |
| `api_key` | string | `""` | Supports `${ENV_VAR}`. Missing env var cleanly marks upstream unavailable (`skipped_missing_key`) |
| `requires_key` | bool | `bool(api_key)` | Skip upstream if key is missing instead of sending an empty Bearer token |
| `headers` | object | `{}` | Extra HTTP headers (values also support `${ENV_VAR}`; hop-by-hop headers are rejected) |
| `timeout` | number | `45` | Upstream HTTP timeout in seconds |
| `enabled` | bool | `true` | Quickly disable an upstream without removing it from tiers |
| `text_only` | bool | `false` | Auto-skip when request contains `image_url`, `input_image`, `image`, or `data:image` |
| `expires_at` | ISO-8601 | `null` | Hard stop timestamp with timezone (`now >= expires_at` -> `skipped_expired`) |
| `pause_until` | ISO-8601 | `null` | Temporary pause window with timezone (`now < pause_until` -> `skipped_paused`) |
| `strip_reasoning` | bool | `false` | Remove `reasoning` and `reasoning_effort` fields for incompatible upstreams |
| `min_max_tokens` | int | `null` | Floor `max_tokens` / `max_completion_tokens` up to this minimum |
| `min_reasoning_effort` | string | `null` | Upgrade `"none"` / `"minimal"` `reasoning_effort` to this minimum (e.g. `"low"`) |
| `allow_insecure_http` | bool | `false` | Required to send requests to non-loopback `http://` upstreams |

---

## Config wizard and upstream diagnostics

```bash
llm-fallback-proxy init
llm-fallback-proxy init --non-interactive --preset coding-agent --output config.json
llm-fallback-proxy --config config.json --doctor --doctor-timeout 10 --json
```

`init` asks for the bind host and port, preset, optional JSONL audit log, and destination. Both presets write `${ENV_VAR}` placeholders for keys. `minimal` configures `tier-free`; `coding-agent` adds `tier-balanced` and `tier-frontier`. Enable the paid upstreams explicitly if you want to use them. Use `--force` to replace an existing file.

`--validate` checks the config offline. `--doctor` probes each eligible upstream with a minimal non-streaming `max_tokens=1` probe (subject to the upstream's configured token floor). The probe can consume provider quota but does not affect runtime cooldowns. The timeout is a per-probe socket timeout in seconds. Omit `--json` for a table. The command exits `0` when every configured tier has at least one successful probe, and `1` otherwise.

## Debugging & Observability

### Status dashboard

Open `http://127.0.0.1:18791/ui` or `/` on the running proxy. The offline dashboard refreshes every 5 seconds and shows routing tiers, upstream readiness and cooldowns, and the last 50 completed routing requests. `GET /api/recent` returns those sanitized records in a `requests` array, oldest first. History is in memory, works with disk auditing disabled, and resets on restart. The dashboard reports routing readiness; run `--doctor` for an active upstream check.

![llm-fallback-proxy local status dashboard](docs/assets/dashboard.png)

- **`GET /health`**: Inspect active tier chains, per-upstream readiness (`enabled`, `has_key`, `expired`, `paused`, `cooling`, `failures`, `cooldown_remaining_s`), and `config_reload_error`. Secrets are strictly excluded.
- **`GET /v1/models`**: OpenAI-compatible model listing of configured tiers.
- **`X-Skip-Upstreams` header**: Comma-separated upstream names or target model names to bypass for a single request (great for testing fallback paths).
- **`X-Fallback-Winner` header**: Returned on every successful `/v1/chat/completions` (`200`) response showing which upstream won.
- **JSONL audit log**: Records timestamp, the resolved effective tier (`requested`), winning upstream, whether fallback occurred (`fallback_used`, `false` when exhausted), total latency, winning attempt's first-token latency (`attempt_first_token_ms`), and every attempt's status and duration.

---

## Security Design

- **Loopback-first & browser CSRF protection**: Binds to `127.0.0.1` by default and rejects non-loopback or wrong-port `Host` headers on a loopback bind. Browser `Origin` headers must use HTTP(S), a loopback host, and the proxy's explicit port; rejected requests receive `403`. Intended for local single-user use; place behind an authenticated reverse proxy if exposing beyond loopback.
- **HTTPS by default**: Non-loopback plaintext `http://` upstreams are rejected unless `allow_insecure_http: true` is explicitly configured.
- **No redirect following**: Upstreams returning HTTP `301`/`302`/`307`/`308` are rejected and treated as failover errors so `Authorization: Bearer ...` headers are never forwarded to another host or downgraded from HTTPS to HTTP.
- **Credential handling**: `/health`, `/ui`, `/api/recent`, `/v1/models`, 502 attempt summaries, CLI diagnostics, and audit logs omit API keys and `Authorization` headers.
- **Strict config validation & safe reload**: Unknown config keys (e.g. a typo in `expires_at`), control characters, reserved hop-by-hop headers, URL credentials, non-finite JSON numbers, and invalid schemas are rejected. A broken hot-reload keeps the last known good configuration active.

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## License

[MIT](LICENSE)
