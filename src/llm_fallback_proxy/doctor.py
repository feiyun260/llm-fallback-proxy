"""Concurrent, sanitized upstream diagnostics without starting the proxy."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import json
import time
import urllib.error
import urllib.request

from .config import safe_upstream_view
from .probing import completion_kind, prepare_payload
from .server import _build_upstream_opener, skip_reason


def _probe_status(upstream, timeout, max_response_bytes):
    payload = prepare_payload(
        {
            "model": upstream["model"],
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": False,
        },
        upstream,
    )
    url = upstream["url"]
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **upstream["headers"]},
            method="POST",
        )
        response = _build_upstream_opener(url).open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        error.close()
        return f"http_{error.code}"
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return "network_error"

    try:
        with response:
            raw = response.read(max_response_bytes + 1)
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return "read_error"
    if len(raw) > max_response_bytes:
        return "read_error"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        return "body_error"
    return completion_kind(parsed)


def _timed_probe(upstream, timeout, max_response_bytes):
    start = time.monotonic()
    try:
        status = _probe_status(upstream, timeout, max_response_bytes)
    except Exception:
        # Isolate unexpected transport and completion-classifier failures to this upstream.
        status = "network_error"
    return {"status": status, "latency_ms": round((time.monotonic() - start) * 1000, 2)}


def diagnose(config, timeout):
    now = datetime.now(timezone.utc)
    upstreams = {}
    pending = {}
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(config["upstreams"])))) as pool:
        for name, upstream in config["upstreams"].items():
            view = safe_upstream_view(upstream, now)
            reason = skip_reason(upstream, view, (), name, False)
            upstreams[name] = dict(view, status=reason, latency_ms=None)
            if reason is None:
                pending[name] = pool.submit(_timed_probe, upstream, timeout, config["max_response_bytes"])
        for name, future in pending.items():
            try:
                upstreams[name].update(future.result())
            except Exception:
                # A failed worker must not interrupt the structured report.
                upstreams[name]["status"] = "network_error"

    tiers = {}
    for name, chain in config["tiers"].items():
        healthy = [upstream for upstream in chain if upstreams[upstream]["status"] == "ok"]
        tiers[name] = {"healthy": bool(healthy), "healthy_upstreams": healthy}
    return {"status": "ok" if all(tier["healthy"] for tier in tiers.values()) else "unhealthy",
            "upstreams": upstreams, "tiers": tiers}


def print_report(report):
    def latency_text(ms):
        return "—" if ms is None else f"{ms:.2f} ms"

    safe = lambda value: value.encode("ascii", "backslashreplace").decode("ascii")
    rows = [("Upstream", "Status", "Latency")]
    rows.extend((safe(name), safe(row["status"]), latency_text(row["latency_ms"])) for name, row in report["upstreams"].items())
    name_width = max(len(row[0]) for row in rows)
    status_width = max(len(row[1]) for row in rows)
    for name, status, latency in rows:
        print(f"{name:<{name_width}}  {status:<{status_width}}  {latency}")
    print("\nTier coverage")
    for name, tier in report["tiers"].items():
        healthy = ", ".join(tier["healthy_upstreams"])
        print(f"  {safe(name)}: {'ok (' + safe(healthy) + ')' if healthy else 'no healthy upstream'}")
