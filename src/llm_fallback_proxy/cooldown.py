"""Thread-safe cooldown state keyed by upstream name."""

import threading
import time

_FAILURES = {
    "http_402", "http_403", "http_429", "network_error", "empty_stream",
    "stream_error", "read_error", "truncated_stream", "empty_completion", "body_error",
} | {f"http_{code}" for code in range(500, 600)}


class CooldownTracker:
    def __init__(self, failure_threshold=3, cooldown_seconds=180, *, clock=time.monotonic):
        self._threshold = failure_threshold
        self._seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._state = {}

    def record(self, name, status):
        if status != "ok" and status not in _FAILURES:
            return
        with self._lock:
            if status == "ok":
                self._state.pop(name, None)
                return
            now = self._clock()
            failures, deadline = self._state.get(name, (0, 0))
            if deadline > now:
                return
            failures = min(failures + 1, self._threshold)
            deadline = now + self._seconds if failures == self._threshold else 0
            self._state[name] = failures, deadline

    def snapshot(self, names):
        with self._lock:
            now = self._clock()
            result = {}
            for name in names:
                failures, deadline = self._state.get(name, (0, 0))
                remaining = max(0, deadline - now)
                result[name] = {"failures": failures, "cooling": remaining > 0, "remaining_seconds": remaining}
            return result


def effective_chain(eligible, snapshot):
    """Ignore cooldown only when all otherwise eligible upstreams are cooling."""
    return [name for name in eligible if not snapshot[name]["cooling"]] or list(eligible)
