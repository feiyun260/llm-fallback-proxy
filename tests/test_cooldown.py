"""Unit tests for the thread-safe cooldown circuit breaker."""

import unittest

from llm_fallback_proxy.cooldown import CooldownTracker, effective_chain


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestCooldownTracker(unittest.TestCase):
    def test_triggers_cooldown_after_threshold_and_expires(self):
        clock = FakeClock(10.0)
        tracker = CooldownTracker(failure_threshold=3, cooldown_seconds=60, clock=clock)

        tracker.record("u1", "http_429")
        tracker.record("u1", "http_429")
        snap = tracker.snapshot(["u1"])
        self.assertFalse(snap["u1"]["cooling"])
        self.assertEqual(snap["u1"]["failures"], 2)

        tracker.record("u1", "http_503")
        snap = tracker.snapshot(["u1"])
        self.assertTrue(snap["u1"]["cooling"])
        self.assertEqual(snap["u1"]["remaining_seconds"], 60.0)

        clock.advance(61.0)
        snap = tracker.snapshot(["u1"])
        self.assertFalse(snap["u1"]["cooling"])
        self.assertEqual(snap["u1"]["remaining_seconds"], 0)

    def test_does_not_extend_active_cooldown_on_concurrent_failures(self):
        clock = FakeClock(50.0)
        tracker = CooldownTracker(failure_threshold=2, cooldown_seconds=100, clock=clock)
        tracker.record("u1", "http_402")
        tracker.record("u1", "http_403")
        self.assertEqual(tracker.snapshot(["u1"])["u1"]["remaining_seconds"], 100.0)

        clock.advance(40.0)
        tracker.record("u1", "empty_stream")
        self.assertEqual(tracker.snapshot(["u1"])["u1"]["remaining_seconds"], 60.0)

    def test_ok_clears_failures_and_cooldown(self):
        clock = FakeClock(10.0)
        tracker = CooldownTracker(failure_threshold=2, cooldown_seconds=120, clock=clock)
        tracker.record("u1", "network_error")
        tracker.record("u1", "stream_error")
        self.assertTrue(tracker.snapshot(["u1"])["u1"]["cooling"])

        tracker.record("u1", "ok")
        snap = tracker.snapshot(["u1"])
        self.assertFalse(snap["u1"]["cooling"])
        self.assertEqual(snap["u1"]["failures"], 0)

    def test_ignores_client_4xx_errors_like_http_400(self):
        tracker = CooldownTracker(failure_threshold=1, cooldown_seconds=60)
        tracker.record("u1", "http_400")
        tracker.record("u1", "client_disconnected")
        snap = tracker.snapshot(["u1"])
        self.assertFalse(snap["u1"]["cooling"])
        self.assertEqual(snap["u1"]["failures"], 0)

    def test_effective_chain_skips_cooled_unless_all_are_cooled(self):
        clock = FakeClock(10.0)
        tracker = CooldownTracker(failure_threshold=1, cooldown_seconds=60, clock=clock)
        tracker.record("u1", "http_429")
        snap = tracker.snapshot(["u1", "u2"])
        self.assertEqual(effective_chain(["u1", "u2"], snap), ["u2"])

        tracker.record("u2", "http_502")
        snap_all = tracker.snapshot(["u1", "u2"])
        self.assertEqual(effective_chain(["u1", "u2"], snap_all), ["u1", "u2"])


if __name__ == "__main__":
    unittest.main()
