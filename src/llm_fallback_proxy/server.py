"""HTTP transport for the local OpenAI-compatible LLM fallback gateway."""

from collections import deque
from datetime import datetime, timezone
import http.client
import http.server
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .config import is_loopback_host, safe_upstream_view
from .cooldown import CooldownTracker, effective_chain
from .probing import (
    SSEEventParser,
    completion_kind,
    prepare_payload,
    probe_stream,
    request_has_image,
)
from .ui import DASHBOARD_HTML, DASHBOARD_HEADERS

_RECENT_FIELDS = ("requested", "stream", "winner", "fallback_used", "total_ms")
_ATTEMPT_FIELDS = ("upstream", "status", "ms", "attempt_first_token_ms")

_MAX_RECENT_ATTEMPTS = 20
_AUTHORITY = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.]+)(?::([0-9]{1,5}))?")
_CLIENT_SOCKET_TIMEOUT = 30
_MAX_CONTENT_LENGTH_DIGITS = 18


def _invalid_json_constant(_value):
    raise ValueError("non-finite JSON constant")


def _is_loopback_url(url):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return is_loopback_host(host)


def _loopback_authority_matches(authority, port, *, allow_omitted_port=False):
    match = _AUTHORITY.fullmatch(authority)
    if not match:
        return False
    host, explicit_port = match.groups()
    if host.startswith("[") and ":" not in host:
        return False
    return is_loopback_host(host) and (
        int(explicit_port) == port if explicit_port is not None else allow_omitted_port and port == 80
    )


def _origin_matches(origin, port):
    scheme, _, authority = origin.partition("://")
    return scheme.lower() in {"http", "https"} and _loopback_authority_matches(authority, port)


def _sanitize_recent(entry, ts):
    record = {field: entry.get(field) for field in _RECENT_FIELDS}
    attempts = entry.get("attempts") or []
    record["ts"] = ts
    record["attempts"] = [
        {field: attempt.get(field) for field in _ATTEMPT_FIELDS if field in attempt}
        for attempt in attempts[:_MAX_RECENT_ATTEMPTS]
    ]
    if len(attempts) > _MAX_RECENT_ATTEMPTS:
        record["attempts_truncated"] = len(attempts) - _MAX_RECENT_ATTEMPTS
    return record


class _NoUpstreamRedirect(urllib.request.HTTPRedirectHandler):
    """Reject HTTP 3xx redirects so Bearer keys cannot leak across hosts."""

    def redirect_request(self, *args, **kwargs):
        return None


def _build_upstream_opener(url):
    """Build an opener that blocks 3xx redirects and bypasses env proxies for loopback URLs."""
    handlers = [_NoUpstreamRedirect()]
    if _is_loopback_url(url):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def skip_reason(upstream, view, skip, name, image):
    """Return the skip reason for an upstream, or None if eligible."""
    if name in skip or upstream["model"] in skip:
        return "skipped_by_header"
    for condition, reason in (
        (not view["enabled"], "disabled"),
        (view["expired"], "expired"),
        (view["paused"], "paused"),
        (not view["has_key"], "missing_key"),
        (image and upstream["text_only"], "multimodal"),
    ):
        if condition:
            return f"skipped_{reason}"
    return None


class ThreadedHTTPServer(http.server.ThreadingHTTPServer):
    """Threaded HTTP server carrying hot-reload config, cooldown, and connection cap."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store, audit_log=None, *, clock=time.monotonic, max_concurrent=64):
        self.store = store
        self.audit_log = audit_log
        self._clock = clock
        self._lock = threading.Lock()
        self._audit_file_lock = threading.Lock()
        self._recent = deque(maxlen=50)
        self._policy = None
        self._tracker = None
        self._inflight = threading.BoundedSemaphore(max_concurrent)
        try:
            if ipaddress.ip_address(address[0]).version == 6:
                self.address_family = socket.AF_INET6
        except ValueError:
            pass
        super().__init__(address, FallbackHandler)
        self.loopback_bind = is_loopback_host(self.server_address[0])

    def process_request(self, request, client_address):
        """Enforce max_concurrent BEFORE spawning a worker thread."""
        if not self._inflight.acquire(blocking=False):
            try:
                body = b'{"error":{"message":"Proxy concurrency limit reached"}}'
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Connection: close\r\n\r\n" + body
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._inflight.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._inflight.release()

    def snapshot(self):
        with self._lock:
            config, error = self.store.snapshot()
            if self._policy != config["cooldown"]:
                self._policy = config["cooldown"]
                self._tracker = CooldownTracker(**self._policy, clock=self._clock)
            return config, error, self._tracker

    def recent(self):
        with self._lock:
            return list(self._recent)

    def audit(self, config, entry):
        try:
            ts = datetime.now(timezone.utc).isoformat()
            record = _sanitize_recent(entry, ts)
            with self._lock:
                self._recent.append(record)
            path = self.audit_log or config.get("audit_log")
            if path:
                with self._audit_file_lock:
                    target = Path(path).expanduser()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(dict(entry, ts=ts), ensure_ascii=False) + "\n")
        except Exception:
            # Best-effort telemetry must never interrupt the response.
            pass


class FallbackHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = _CLIENT_SOCKET_TIMEOUT

    def log_message(self, format, *args):  # noqa: A002
        pass

    def send_body(self, status, body, winner=None, *, content_type="application/json", headers=()):
        self.close_connection = True
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for name, value in headers:
                self.send_header(name, value)
            if winner:
                self.send_header("X-Fallback-Winner", winner)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass

    def send_error_json(self, status, message, **extra):
        self.send_body(status, {"error": dict(message=message, **extra)})

    def _reject_cross_origin(self, *, headers=()):
        port = self.server.server_port
        if self.server.loopback_bind:
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or not _loopback_authority_matches(hosts[0].strip(), port, allow_omitted_port=True):
                self.send_body(403, {"error": {"message": "Invalid Host header"}}, headers=headers)
                return True
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or not _origin_matches(origins[0].strip(), port)):
            self.send_body(403, {"error": {"message": "Cross-origin browser requests are forbidden"}}, headers=headers)
            return True
        return False

    def relay_stream(
        self,
        resp,
        buffered,
        winner,
        terminal_status,
        max_line_bytes=262144,
        max_event_bytes=2097152,
        max_event_lines=1500,
    ):
        """Relay probed SSE lines and classify remaining complete SSE events."""
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Fallback-Winner", winner)
            self.end_headers()
            for line in buffered:
                self.wfile.write(line)
            self.wfile.flush()
        except OSError:
            return "client_disconnected"

        if terminal_status is not None:
            return terminal_status

        parser = SSEEventParser(max_event_bytes=max_event_bytes, max_event_lines=max_event_lines)
        while True:
            try:
                line = resp.readline(max_line_bytes + 1)
            except (OSError, http.client.HTTPException):
                return terminal_status or "read_error"
            if not line:
                return terminal_status or "truncated_stream"
            if len(line) > max_line_bytes:
                return terminal_status or "read_error"

            kind = parser.feed(line)
            if kind == "overflow":
                return "read_error"
            if terminal_status is None:
                if kind == "done":
                    terminal_status = "ok"
                elif kind == "stream_error":
                    terminal_status = "stream_error"

            try:
                self.wfile.write(line)
                self.wfile.flush()
            except OSError:
                return terminal_status or "client_disconnected"
            if terminal_status is not None:
                return terminal_status

    def do_GET(self):
        path = urlsplit(self.path).path
        headers = DASHBOARD_HEADERS if path in ("/", "/ui", "/api/recent") else ()
        if self._reject_cross_origin(headers=headers):
            return
        if path in ("/", "/ui"):
            return self.send_body(200, DASHBOARD_HTML, content_type="text/html; charset=utf-8", headers=headers)
        if path == "/api/recent":
            return self.send_body(200, {"requests": self.server.recent()}, headers=headers)
        if path not in ("/models", "/v1/models", "/health"):
            return self.send_error_json(404, "Not found")

        config, error, tracker = self.server.snapshot()
        upstreams = config["upstreams"]
        now = datetime.now(timezone.utc)
        views = {name: safe_upstream_view(u, now) for name, u in upstreams.items()}
        cooling = tracker.snapshot(upstreams)
        chains = {
            tier: effective_chain(
                [
                    name
                    for name in chain
                    if not skip_reason(upstreams[name], views[name], set(), name, False)
                ],
                cooling,
            )
            for tier, chain in config["tiers"].items()
        }
        data = [
            {
                "id": tier,
                "object": "model",
                "created": 1700000000,
                "owned_by": "llm-fallback-proxy",
                "chain": chain,
            }
            for tier, chain in chains.items()
        ]
        result = {"object": "list", "data": data}
        if path == "/health":
            result.update(
                status="ok",
                tiers=chains,
                configured_tiers=config["tiers"],
                config_reload_error="Configuration reload failed; using last valid config." if error else None,
                upstreams={
                    name: {
                        **view,
                        "model": upstreams[name]["model"],
                        "text_only": upstreams[name]["text_only"],
                        "expires_at": (
                            upstreams[name]["expires_at"].isoformat()
                            if upstreams[name]["expires_at"] is not None
                            else None
                        ),
                        "pause_until": (
                            upstreams[name]["pause_until"].isoformat()
                            if upstreams[name]["pause_until"] is not None
                            else None
                        ),
                        "cooling": cooling[name]["cooling"],
                        "failures": cooling[name]["failures"],
                        "cooldown_remaining_s": round(cooling[name]["remaining_seconds"], 2),
                    }
                    for name, view in views.items()
                },
            )
        self.send_body(200, result)

    def do_POST(self):
        if self._reject_cross_origin():
            return
        if urlsplit(self.path).path not in ("/chat/completions", "/v1/chat/completions"):
            return self.send_error_json(404, "Not found")

        config, _, tracker = self.server.snapshot()
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type and content_type != "application/json":
            return self.send_error_json(415, "Content-Type must be application/json")

        cl_values = self.headers.get_all("Content-Length", [])
        if len(cl_values) != 1 or self.headers.get("Transfer-Encoding"):
            return self.send_error_json(400, "Invalid Content-Length")
        cl_raw = cl_values[0].strip()
        if not cl_raw or not cl_raw.isascii() or not cl_raw.isdigit():
            return self.send_error_json(400, "Invalid Content-Length")
        if len(cl_raw) > _MAX_CONTENT_LENGTH_DIGITS:
            return self.send_error_json(413, "Request payload exceeds max_request_bytes")
        length = int(cl_raw)
        if length > config["max_request_bytes"]:
            return self.send_error_json(413, "Request payload exceeds max_request_bytes")

        try:
            raw_req = self.rfile.read(length)
            if len(raw_req) != length:
                return self.send_error_json(400, "Incomplete request body")
            body = json.loads(raw_req.decode("utf-8"), parse_constant=_invalid_json_constant)
            if not isinstance(body, dict) or not isinstance(body.get("model", ""), str):
                raise ValueError
            if "stream" in body and type(body["stream"]) is not bool:
                raise ValueError
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError, OSError):
            return self.send_error_json(400, "Invalid JSON request")

        requested_raw = body.get("model", "")
        tier = requested_raw.split("/")[-1] if requested_raw else ""
        if tier not in config["tiers"]:
            tier = config["default_tier"]
            if tier is None:
                return self.send_error_json(
                    400,
                    f"Unknown model tier: {requested_raw or '<empty>'}",
                    type="invalid_request_error",
                )

        chain = config["tiers"][tier]
        upstreams = config["upstreams"]
        skip = {
            item.strip()
            for item in self.headers.get("X-Skip-Upstreams", "").split(",")
            if item.strip()
        }
        image = request_has_image(body)
        initial_now = datetime.now(timezone.utc)
        initial_eligible = [
            name
            for name in chain
            if not skip_reason(upstreams[name], safe_upstream_view(upstreams[name], initial_now), skip, name, image)
        ]
        active = set(effective_chain(initial_eligible, tracker.snapshot(chain)))
        attempts = []
        stream = bool(body.get("stream", False))
        start = time.monotonic()

        def audit(winner):
            self.server.audit(
                config,
                {
                    "requested": tier,
                    "stream": stream,
                    "winner": winner,
                    "fallback_used": bool(winner and winner != chain[0]),
                    "total_ms": int((time.monotonic() - start) * 1000),
                    "attempts": attempts,
                },
            )

        max_resp_bytes = config["max_response_bytes"]
        max_line_bytes = config["stream_probe"]["max_line_bytes"]

        for name in chain:
            upstream = upstreams[name]
            live_view = safe_upstream_view(upstream, datetime.now(timezone.utc))
            reason = skip_reason(upstream, live_view, skip, name, image) or (
                "skipped_cooldown" if name not in active else None
            )
            if reason:
                attempts.append({"upstream": name, "status": reason})
                continue

            t0 = time.monotonic()

            def record(status, **extra):
                tracker.record(name, status)
                attempts.append(
                    {
                        "upstream": name,
                        "status": status,
                        "ms": int((time.monotonic() - t0) * 1000),
                        **extra,
                    }
                )

            payload = prepare_payload(body, upstream)
            headers = {"Content-Type": "application/json", **upstream["headers"]}
            req = urllib.request.Request(
                upstream["url"],
                data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            opener = _build_upstream_opener(upstream["url"])

            try:
                resp = opener.open(req, timeout=upstream["timeout"])
            except urllib.error.HTTPError as exc:
                record(f"http_{exc.code}")
                exc.close()
                continue
            except (OSError, http.client.HTTPException, ValueError) as exc:
                record("network_error", error=type(exc).__name__)
                continue

            with resp:
                if stream:
                    try:
                        buffered, status, terminal = probe_stream(resp, **config["stream_probe"])
                    except (OSError, http.client.HTTPException) as exc:
                        record("read_error", error=type(exc).__name__)
                        continue
                    if status != "ok":
                        record(status)
                        continue
                    attempt_first_ms = int((time.monotonic() - t0) * 1000)
                    probe_cfg = config["stream_probe"]
                    relay_status = self.relay_stream(
                        resp,
                        buffered,
                        name,
                        terminal,
                        max_line_bytes=max_line_bytes,
                        max_event_bytes=probe_cfg["max_buffer_bytes"],
                        max_event_lines=probe_cfg["max_lines"],
                    )
                    record(relay_status, attempt_first_token_ms=attempt_first_ms)
                    audit(name)
                    return

                try:
                    raw = resp.read(max_resp_bytes + 1)
                    if len(raw) > max_resp_bytes:
                        record("read_error", error="ResponseTooLarge")
                        continue
                    parsed = json.loads(raw.decode("utf-8"))
                    status = completion_kind(parsed)
                except (OSError, http.client.HTTPException, ValueError, UnicodeError, RecursionError) as exc:
                    record("read_error", error=type(exc).__name__)
                    continue

                record(status)
                if status == "ok":
                    audit(name)
                    self.send_body(200, raw, winner=name)
                    return

        audit(None)
        self.send_error_json(
            502,
            f"All fallback upstreams failed for {tier}",
            type="fallback_exhausted",
            attempts=attempts,
        )
