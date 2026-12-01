"""End-to-end tests using real local HTTP/SSE mock upstreams."""

from datetime import datetime, timedelta, timezone
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from llm_fallback_proxy.cli import main as cli_main
from llm_fallback_proxy.config import ConfigStore
from llm_fallback_proxy.server import ThreadedHTTPServer


class _MockUpstreamState:
    def __init__(self):
        self.behaviors = {}
        self.requests = []
        self.lock = threading.Lock()

    def set(self, path, behavior):
        with self.lock:
            self.behaviors[path] = behavior

    def record(self, method, path, headers, body):
        with self.lock:
            self.requests.append({"method": method, "path": path, "headers": dict(headers), "body": body})


def _make_mock_handler(state):
    class MockHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):
            state.record("GET", self.path, self.headers, None)
            body = json.dumps({"error": "unexpected GET"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            state.record("POST", self.path, self.headers, body)

            with state.lock:
                behavior = state.behaviors.get(self.path, {"status": 200, "json": {"choices": [{"message": {"content": "default"}}]}})
            if callable(behavior):
                behavior = behavior(body, self.headers)

            if "sse" in behavior:
                self.send_response(behavior.get("status", 200))
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for line in behavior["sse"]:
                    self.wfile.write(line.encode("utf-8") if isinstance(line, str) else line)
                    self.wfile.flush()
                return

            status = behavior.get("status", 200)
            payload = behavior.get("raw")
            if payload is None:
                payload = json.dumps(behavior.get("json", {})).encode("utf-8")
            self.send_response(status)
            for k, v in behavior.get("headers", {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

    return MockHandler


class TestServerEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mock_state = _MockUpstreamState()
        self.mock_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_mock_handler(self.mock_state)
        )
        self.mock_port = self.mock_server.server_address[1]
        self.mock_thread = threading.Thread(target=self.mock_server.serve_forever, daemon=True)
        self.mock_thread.start()

        self.audit_path = Path(self.tmp.name) / "audit.jsonl"
        self.config_path = Path(self.tmp.name) / "config.json"
        self._env_backup = dict(os.environ)
        os.environ["TEST_KEY_PRIMARY"] = "super-secret-primary-key"
        os.environ["TEST_KEY_BACKUP"] = "super-secret-backup-key"
        os.environ.pop("TEST_KEY_MISSING", None)

        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()

        self.base_cfg = {
            "host": "127.0.0.1",
            "port": 18791,
            "default_tier": "tier-main",
            "audit_log": str(self.audit_path),
            "max_request_bytes": 4096,
            "cooldown": {"failure_threshold": 2, "cooldown_seconds": 120},
            "stream_probe": {"reasoning_lines": 3, "max_lines": 100},
            "upstreams": {
                "text-only-promo": {
                    "url": f"http://127.0.0.1:{self.mock_port}/text-only",
                    "model": "promo-text-v1",
                    "api_key": "${TEST_KEY_PRIMARY}",
                    "text_only": True,
                    "timeout": 5,
                },
                "expired-upstream": {
                    "url": f"http://127.0.0.1:{self.mock_port}/expired",
                    "model": "expired-v1",
                    "api_key": "${TEST_KEY_PRIMARY}",
                    "expires_at": past,
                    "timeout": 5,
                },
                "paused-upstream": {
                    "url": f"http://127.0.0.1:{self.mock_port}/paused",
                    "model": "paused-v1",
                    "api_key": "${TEST_KEY_PRIMARY}",
                    "pause_until": future,
                    "timeout": 5,
                },
                "missing-key-upstream": {
                    "url": f"http://127.0.0.1:{self.mock_port}/missing-key",
                    "model": "missing-v1",
                    "api_key": "${TEST_KEY_MISSING}",
                    "timeout": 5,
                },
                "primary": {
                    "url": f"http://127.0.0.1:{self.mock_port}/primary",
                    "model": "primary-model",
                    "api_key": "${TEST_KEY_PRIMARY}",
                    "strip_reasoning": True,
                    "min_max_tokens": 64,
                    "timeout": 5,
                },
                "backup": {
                    "url": f"http://127.0.0.1:{self.mock_port}/backup",
                    "model": "backup-model",
                    "api_key": "${TEST_KEY_BACKUP}",
                    "min_reasoning_effort": "low",
                    "timeout": 5,
                },
            },
            "tiers": {
                "tier-main": ["primary", "backup"],
                "tier-guarded": [
                    "expired-upstream",
                    "paused-upstream",
                    "missing-key-upstream",
                    "text-only-promo",
                    "backup",
                ],
            },
        }
        self.config_path.write_text(json.dumps(self.base_cfg), encoding="utf-8")

        self.store = ConfigStore(self.config_path)
        self.proxy = ThreadedHTTPServer(("127.0.0.1", 0), self.store)
        self.proxy_port = self.proxy.server_address[1]
        self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.proxy_thread.start()

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.mock_server.shutdown()
        self.mock_server.server_close()
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.tmp.cleanup()

    def _request(self, method, path, body=None, headers=None):
        url = f"http://127.0.0.1:{self.proxy_port}{path}"
        data = None
        req_headers = dict(headers or {})
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            hdrs = dict(exc.headers)
            exc.close()
            return exc.code, hdrs, raw

    def test_health_and_models_never_leak_api_keys(self):
        status, _, raw = self._request("GET", "/health")
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertNotIn("super-secret-primary-key", text)
        self.assertNotIn("super-secret-backup-key", text)
        data = json.loads(text)
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["upstreams"]["expired-upstream"]["expired"])
        self.assertTrue(data["upstreams"]["paused-upstream"]["paused"])
        self.assertFalse(data["upstreams"]["missing-key-upstream"]["has_key"])
        self.assertEqual(data["tiers"]["tier-guarded"], ["text-only-promo", "backup"])

        m_status, _, m_raw = self._request("GET", "/v1/models")
        self.assertEqual(m_status, 200)
        m_data = json.loads(m_raw)
        ids = {item["id"] for item in m_data["data"]}
        self.assertEqual(ids, {"tier-main", "tier-guarded"})

    def test_non_stream_primary_success_and_payload_normalization(self):
        self.mock_state.set(
            "/primary",
            {"status": 200, "json": {"choices": [{"message": {"content": "hello from primary"}}]}},
        )
        status, headers, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {
                "model": "fallback/tier-main",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 10,
                "reasoning_effort": "high",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "primary")
        self.assertIn(b"hello from primary", raw)

        sent = self.mock_state.requests[-1]["body"]
        self.assertEqual(sent["model"], "primary-model")
        self.assertEqual(sent["max_tokens"], 64)
        self.assertNotIn("reasoning_effort", sent)

    def test_failover_on_429_402_403_500_and_audit_log_written(self):
        _, _, tracker = self.proxy.snapshot()
        for code in (429, 402, 403, 500):
            tracker.record("primary", "ok")  # isolate each HTTP status test from cooldown
            self.mock_state.set("/primary", {"status": code, "json": {"error": {"message": "fail"}}})
            self.mock_state.set(
                "/backup",
                {"status": 200, "json": {"choices": [{"message": {"content": f"saved-{code}"}}]}},
            )
            before_primary = sum(1 for r in self.mock_state.requests if r["path"] == "/primary")
            status, headers, raw = self._request(
                "POST",
                "/v1/chat/completions",
                {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("X-Fallback-Winner"), "backup")
            self.assertIn(f"saved-{code}".encode(), raw)
            after_primary = sum(1 for r in self.mock_state.requests if r["path"] == "/primary")
            self.assertEqual(after_primary, before_primary + 1)

        lines = self.audit_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertGreaterEqual(len(lines), 4)
        entry = json.loads(lines[-1])
        self.assertEqual(entry["winner"], "backup")
        self.assertTrue(entry["fallback_used"])
        self.assertNotIn("super-secret", self.audit_path.read_text(encoding="utf-8"))

    def test_blocks_3xx_redirect_and_fails_over_without_following(self):
        self.mock_state.set(
            "/primary",
            {"status": 302, "headers": {"Location": f"http://127.0.0.1:{self.mock_port}/stolen"}, "json": {}},
        )
        self.mock_state.set(
            "/backup",
            {"status": 200, "json": {"choices": [{"message": {"content": "safe-backup"}}]}},
        )
        status, headers, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "secret"}]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "backup")
        self.assertIn(b"safe-backup", raw)
        paths_hit = [req["path"] for req in self.mock_state.requests]
        self.assertNotIn("/stolen", paths_hit)

    def test_sse_empty_stream_and_stream_error_failover_transparently(self):
        self.mock_state.set(
            "/primary",
            {
                "sse": [
                    'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            },
        )
        self.mock_state.set(
            "/backup",
            {
                "sse": [
                    'data: {"choices":[{"delta":{"content":"streamed-ok"}}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            },
        )
        status, headers, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "backup")
        self.assertIn(b"streamed-ok", raw)

        # In-stream error on primary also triggers transparent failover.
        self.mock_state.set(
            "/primary",
            {"sse": ['data: {"error":{"message":"overloaded"}}\n\n']},
        )
        status2, headers2, raw2 = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        self.assertEqual(status2, 200)
        self.assertEqual(headers2.get("X-Fallback-Winner"), "backup")
        self.assertIn(b"streamed-ok", raw2)

    def test_guarded_tier_skips_expired_paused_missing_key_and_multimodal(self):
        self.mock_state.set(
            "/text-only",
            {"status": 200, "json": {"choices": [{"message": {"content": "text-only-ok"}}]}},
        )
        self.mock_state.set(
            "/backup",
            {"status": 200, "json": {"choices": [{"message": {"content": "vision-ok"}}]}},
        )

        # Plain text hits text-only-promo after skipping expired, paused, missing-key.
        s1, h1, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-guarded", "messages": [{"role": "user", "content": "plain text"}]},
        )
        self.assertEqual(s1, 200)
        self.assertEqual(h1.get("X-Fallback-Winner"), "text-only-promo")

        # Multimodal request skips text-only-promo and lands on backup.
        s2, h2, raw2 = self._request(
            "POST",
            "/v1/chat/completions",
            {
                "model": "tier-guarded",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "read screenshot"},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(s2, 200)
        self.assertEqual(h2.get("X-Fallback-Winner"), "backup")
        self.assertIn(b"vision-ok", raw2)

        hit_paths = {req["path"] for req in self.mock_state.requests}
        self.assertNotIn("/expired", hit_paths)
        self.assertNotIn("/paused", hit_paths)
        self.assertNotIn("/missing-key", hit_paths)

    def test_x_skip_upstreams_header_and_exhausted_502(self):
        self.mock_state.set(
            "/backup",
            {"status": 200, "json": {"choices": [{"message": {"content": "from-backup"}}]}},
        )
        status, headers, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Skip-Upstreams": "primary"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "backup")

        # Skip all -> 502 with structured attempts.
        s502, _, raw502 = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Skip-Upstreams": "primary,backup"},
        )
        self.assertEqual(s502, 502)
        err = json.loads(raw502)
        self.assertEqual(err["error"]["type"], "fallback_exhausted")
        self.assertEqual(len(err["error"]["attempts"]), 2)

    def test_non_stream_body_error_and_empty_completion_failover(self):
        self.mock_state.set("/primary", {"status": 200, "json": {"error": {"message": "soft error"}}})
        self.mock_state.set(
            "/backup",
            {"status": 200, "json": {"choices": [{"message": {"content": "recovered"}}]}},
        )
        s1, h1, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(s1, 200)
        self.assertEqual(h1.get("X-Fallback-Winner"), "backup")

        self.mock_state.set("/primary", {"status": 200, "json": {"choices": [{"message": {"content": ""}}]}})
        s2, h2, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(s2, 200)
        self.assertEqual(h2.get("X-Fallback-Winner"), "backup")

    def test_invalid_json_oversized_payload_and_unknown_route(self):
        s400, _, _ = self._request("POST", "/v1/chat/completions", b"{bad json")
        self.assertEqual(s400, 400)

        s_nan, _, _ = self._request("POST", "/v1/chat/completions", b'{"model":"tier-main","temp":NaN}')
        self.assertEqual(s_nan, 400)

        s_sur, _, _ = self._request("POST", "/v1/chat/completions", b'{"model":"tier-main","x":"\\ud800"}')
        self.assertEqual(s_sur, 400)

        s_stream, _, _ = self._request("POST", "/v1/chat/completions", {"model": "tier-main", "stream": "yes"})
        self.assertEqual(s_stream, 400)

        s_origin, _, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main"},
            headers={"Origin": "https://evil.example.invalid"},
        )
        self.assertEqual(s_origin, 403)

        oversized = json.dumps({"model": "tier-main", "pad": "x" * 5000}).encode("utf-8")
        s413, _, _ = self._request("POST", "/v1/chat/completions", oversized)
        self.assertEqual(s413, 413)

        s404, _, _ = self._request("GET", "/unknown")
        self.assertEqual(s404, 404)

    def test_cli_validate_exit_codes(self):
        self.assertEqual(cli_main(["--validate", "--config", str(self.config_path)]), 0)
        bad_path = Path(self.tmp.name) / "bad.json"
        bad_path.write_text('{"upstreams": {}, "tiers": {}}', encoding="utf-8")
        self.assertEqual(cli_main(["--validate", "--config", str(bad_path)]), 1)

    def test_cooldown_skips_failing_primary_then_falls_back_when_all_cooled(self):
        self.mock_state.set("/primary", {"status": 429, "json": {"error": {"message": "limit"}}})
        self.mock_state.set(
            "/backup",
            {"status": 200, "json": {"choices": [{"message": {"content": "backup-ok"}}]}},
        )
        # failure_threshold is 2 -> after 2 failures primary enters cooldown.
        for _ in range(2):
            s, h, _ = self._request(
                "POST",
                "/v1/chat/completions",
                {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(s, 200)
            self.assertEqual(h.get("X-Fallback-Winner"), "backup")

        before_count = sum(1 for r in self.mock_state.requests if r["path"] == "/primary")
        s3, h3, _ = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(s3, 200)
        self.assertEqual(h3.get("X-Fallback-Winner"), "backup")
        after_count = sum(1 for r in self.mock_state.requests if r["path"] == "/primary")
        self.assertEqual(before_count, after_count)  # primary was skipped due to cooldown

        # Now make backup fail twice too -> both cooled -> all-cooled fallback still tries primary in order.
        self.mock_state.set("/backup", {"status": 503, "json": {"error": {"message": "down"}}})
        for _ in range(2):
            s_fail, _, _ = self._request(
                "POST",
                "/v1/chat/completions",
                {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(s_fail, 502)

        self.mock_state.set(
            "/primary",
            {"status": 200, "json": {"choices": [{"message": {"content": "primary-recovered"}}]}},
        )
        s_rec, h_rec, raw_rec = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(s_rec, 200)
        self.assertEqual(h_rec.get("X-Fallback-Winner"), "primary")
        self.assertIn(b"primary-recovered", raw_rec)

    def test_unknown_model_without_default_tier_returns_400(self):
        cfg = json.loads(json.dumps(self.base_cfg))
        del cfg["default_tier"]
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        st = self.config_path.stat()
        os.utime(self.config_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

        status, _, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "does-not-exist", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 400)
        self.assertIn(b"Unknown model tier", raw)

    def test_sse_short_reasoning_stream_relays_cleanly(self):
        self.mock_state.set(
            "/primary",
            {
                "sse": [
                    'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n',
                    'data: {"choices":[{"delta":{"reasoning_content":"step 2"}}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            },
        )
        status, headers, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "think"}], "stream": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "primary")
        self.assertIn(b"step 2", raw)
        self.assertIn(b"[DONE]", raw)

    def test_loopback_upstream_bypasses_env_http_proxy(self):
        self.mock_state.set(
            "/primary",
            {"status": 200, "json": {"choices": [{"message": {"content": "direct-loopback"}}]}},
        )
        old_http_proxy = os.environ.get("HTTP_PROXY")
        old_no_proxy = os.environ.get("NO_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ.pop("NO_PROXY", None)
        try:
            status, headers, raw = self._request(
                "POST",
                "/v1/chat/completions",
                {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            if old_http_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_http_proxy
            if old_no_proxy is not None:
                os.environ["NO_PROXY"] = old_no_proxy

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "primary")
        self.assertIn(b"direct-loopback", raw)

    def test_sse_truncated_output_before_blank_line_fails_over(self):
        self.mock_state.set(
            "/primary",
            {"sse": ['data: {"choices":[{"delta":{"content":"partial-cut"}}]}\n']},
        )
        self.mock_state.set(
            "/backup",
            {
                "sse": [
                    'data: {"choices":[{"delta":{"content":"complete-backup"}}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            },
        )
        status, headers, raw = self._request(
            "POST",
            "/v1/chat/completions",
            {"model": "tier-main", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Fallback-Winner"), "backup")
        self.assertIn(b"complete-backup", raw)


if __name__ == "__main__":
    unittest.main()
