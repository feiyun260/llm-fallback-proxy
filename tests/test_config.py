"""Unit tests for configuration validation, env expansion, hot-reload, and time windows."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from llm_fallback_proxy.config import (
    ConfigError,
    ConfigStore,
    load_config,
    safe_upstream_view,
    schedule_status,
    validate_config,
)


def _base_config():
    return {
        "host": "127.0.0.1",
        "port": 18791,
        "default_tier": "tier-free",
        "upstreams": {
            "primary": {
                "url": "https://api.example.com/v1/chat/completions",
                "model": "demo-model",
                "api_key": "${DEMO_KEY}",
            }
        },
        "tiers": {"tier-free": ["primary"]},
    }


class TestConfigValidation(unittest.TestCase):
    def test_valid_config_expands_env_key(self):
        cfg = validate_config(_base_config(), env={"DEMO_KEY": "secret-123"})
        up = cfg["upstreams"]["primary"]
        self.assertTrue(up["has_key"])
        self.assertTrue(up["requires_key"])
        self.assertEqual(up["headers"]["authorization"], "Bearer secret-123")

    def test_missing_env_marks_has_key_false_without_sending_bearer(self):
        cfg = validate_config(_base_config(), env={})
        up = cfg["upstreams"]["primary"]
        self.assertFalse(up["has_key"])
        self.assertNotIn("authorization", up["headers"])

    def test_upstream_without_api_key_defaults_requires_key_false(self):
        raw = _base_config()
        del raw["upstreams"]["primary"]["api_key"]
        cfg = validate_config(raw, env={})
        up = cfg["upstreams"]["primary"]
        self.assertFalse(up["requires_key"])
        self.assertTrue(up["has_key"])

    def test_custom_headers_expand_env_and_reject_reserved(self):
        raw = _base_config()
        raw["upstreams"]["primary"]["headers"] = {"X-Org": "${ORG_ID}"}
        cfg = validate_config(raw, env={"DEMO_KEY": "k", "ORG_ID": "acme"})
        self.assertEqual(cfg["upstreams"]["primary"]["headers"]["x-org"], "acme")

        bad = _base_config()
        bad["upstreams"]["primary"]["headers"] = {"Host": "evil.example"}
        with self.assertRaises(ConfigError):
            validate_config(bad, env={"DEMO_KEY": "k"})

        for reserved in ("Proxy-Authorization", "TE", "Keep-Alive"):
            bad2 = _base_config()
            bad2["upstreams"]["primary"]["headers"] = {reserved: "x"}
            with self.assertRaises(ConfigError, msg=reserved):
                validate_config(bad2, env={"DEMO_KEY": "k"})

    def test_rejects_unknown_keys_and_non_loopback_http_by_default(self):
        typo = _base_config()
        typo["upstreams"]["primary"]["expire_at"] = "2027-01-01T00:00:00Z"
        with self.assertRaises(ConfigError):
            validate_config(typo, env={"DEMO_KEY": "k"})

        top_typo = _base_config()
        top_typo["unknown_top"] = 1
        with self.assertRaises(ConfigError):
            validate_config(top_typo, env={"DEMO_KEY": "k"})

        plain_http = _base_config()
        plain_http["upstreams"]["primary"]["url"] = "http://api.example.com/v1/chat/completions"
        with self.assertRaises(ConfigError):
            validate_config(plain_http, env={"DEMO_KEY": "k"})

        plain_http["upstreams"]["primary"]["allow_insecure_http"] = True
        cfg = validate_config(plain_http, env={"DEMO_KEY": "k"})
        self.assertTrue(cfg["upstreams"]["primary"]["allow_insecure_http"])

    def test_accepts_explicit_null_default_tier(self):
        raw = _base_config()
        raw["default_tier"] = None
        cfg = validate_config(raw, env={"DEMO_KEY": "k"})
        self.assertIsNone(cfg["default_tier"])

    def test_rejects_url_with_credentials_or_invalid_scheme(self):
        for bad_url in (
            "ftp://example.com/v1/chat/completions",
            "https://user:pass@example.com/v1/chat/completions",
            "https://example.com/v1/chat/completions#frag",
            "https://example.com/v1/chat completions",
        ):
            raw = _base_config()
            raw["upstreams"]["primary"]["url"] = bad_url
            with self.assertRaises(ConfigError, msg=bad_url):
                validate_config(raw, env={"DEMO_KEY": "k"})

    def test_rejects_unknown_upstream_in_tier(self):
        raw = _base_config()
        raw["tiers"]["tier-free"] = ["nonexistent"]
        with self.assertRaises(ConfigError):
            validate_config(raw, env={})

    def test_rejects_invalid_default_tier(self):
        raw = _base_config()
        raw["default_tier"] = "tier-missing"
        with self.assertRaises(ConfigError):
            validate_config(raw, env={})

    def test_rejects_naive_timestamps(self):
        raw = _base_config()
        raw["upstreams"]["primary"]["expires_at"] = "2027-01-01T00:00:00"
        with self.assertRaises(ConfigError):
            validate_config(raw, env={})

    def test_rejects_invalid_port_and_control_chars(self):
        raw = _base_config()
        raw["port"] = 70000
        with self.assertRaises(ConfigError):
            validate_config(raw, env={})

        raw2 = _base_config()
        raw2["upstreams"]["primary"]["model"] = "bad\nmodel"
        with self.assertRaises(ConfigError):
            validate_config(raw2, env={})

    def test_schedule_windows_expires_at_and_pause_until(self):
        raw = _base_config()
        raw["upstreams"]["primary"]["expires_at"] = "2026-12-31T00:00:00Z"
        raw["upstreams"]["primary"]["pause_until"] = "2026-12-05T12:00:00Z"
        cfg = validate_config(raw, env={"DEMO_KEY": "k"})
        up = cfg["upstreams"]["primary"]

        before_pause = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(schedule_status(up, before_pause), {"expired": False, "paused": True})

        active_window = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(schedule_status(up, active_window), {"expired": False, "paused": False})

        at_expiry = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(schedule_status(up, at_expiry), {"expired": True, "paused": False})

    def test_safe_upstream_view_never_includes_secrets(self):
        cfg = validate_config(_base_config(), env={"DEMO_KEY": "top-secret-token"})
        view = safe_upstream_view(cfg["upstreams"]["primary"])
        serialized = json.dumps(view)
        self.assertNotIn("top-secret-token", serialized)
        self.assertNotIn("api_key", view)
        self.assertNotIn("headers", view)

    def test_load_config_rejects_nan_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nan.json"
            path.write_text('{"port": NaN}', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_config_store_hot_reload_and_last_known_good_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            first = _base_config()
            path.write_text(json.dumps(first), encoding="utf-8")

            store = ConfigStore(path)
            cfg1, err1 = store.snapshot()
            self.assertIsNone(err1)
            self.assertEqual(cfg1["upstreams"]["primary"]["model"], "demo-model")

            # Corrupt file: must preserve last known good config and report error.
            path.write_text("{broken json", encoding="utf-8")
            os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 5_000_000))
            cfg2, err2 = store.snapshot()
            self.assertIsNotNone(err2)
            self.assertEqual(cfg2["upstreams"]["primary"]["model"], "demo-model")

            # Fix file: must recover cleanly and pick up updated model.
            second = _base_config()
            second["upstreams"]["primary"]["model"] = "updated-model"
            path.write_text(json.dumps(second), encoding="utf-8")
            os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 10_000_000))
            cfg3, err3 = store.snapshot()
            self.assertIsNone(err3)
            self.assertEqual(cfg3["upstreams"]["primary"]["model"], "updated-model")


if __name__ == "__main__":
    unittest.main()
