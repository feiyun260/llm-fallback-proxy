"""Inspect responses before committing a winner; adapt outgoing payloads."""

import json

_OUTPUT = ("content", "tool_calls", "function_call")
_REASONING = ("reasoning_content", "reasoning")


def request_has_image(body):
    try:
        if isinstance(body, dict):
            for key, value in body.items():
                if key in ("image_url", "input_image", "image") or request_has_image(value):
                    return True
            return False
        if isinstance(body, list):
            return any(request_has_image(item) for item in body)
        if isinstance(body, str):
            return body.strip().startswith("data:image")
        return False
    except Exception:
        return True


def prepare_payload(orig_body, upstream):
    body = dict(orig_body, model=upstream["model"])
    if upstream.get("strip_reasoning"):
        body.pop("reasoning_effort", None)
        body.pop("reasoning", None)
    floor = upstream.get("min_max_tokens")
    if floor:
        for field in ("max_tokens", "max_completion_tokens"):
            if type(body.get(field)) is int and body[field] < floor:
                body[field] = floor
    effort = upstream.get("min_reasoning_effort")
    if effort and body.get("reasoning_effort") in ("none", "minimal"):
        body["reasoning_effort"] = effort
    return body


def _first_choice(obj):
    choices = obj.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return choices[0]
    return {}


def _has_reasoning(message):
    for field in _REASONING:
        value = message.get(field)
        if value.strip() if isinstance(value, str) else value:
            return True
    return False


def completion_kind(obj):
    if not isinstance(obj, dict) or obj.get("error"):
        return "body_error"
    message = _first_choice(obj).get("message")
    if isinstance(message, dict) and (any(message.get(field) for field in _OUTPUT) or _has_reasoning(message)):
        return "ok"
    return "empty_completion"


def classify_sse_payload(payload):
    """Classify an assembled SSE `data:` payload bytes object."""
    if payload == b"[DONE]":
        return "done"
    if not payload:
        return "framing"
    try:
        obj = json.loads(payload)
    except (ValueError, RecursionError):
        return "other"
    if not isinstance(obj, dict):
        return "other"
    if obj.get("error"):
        return "stream_error"
    choice = _first_choice(obj)
    delta = choice.get("delta") or choice.get("message") or {}
    if not isinstance(delta, dict):
        return "other"
    if any(delta.get(field) for field in _OUTPUT):
        return "output"
    return "reasoning" if _has_reasoning(delta) else "other"


def sse_line_kind(line):
    """Classify a single SSE line."""
    line = line.strip()
    if not line.startswith(b"data:"):
        return "framing"
    return classify_sse_payload(line[5:].strip())


class SSEEventParser:
    """Assemble complete blank-line-delimited SSE events (including multi-line data:)."""

    def __init__(self, max_event_bytes=2097152, max_event_lines=1500):
        self._parts = []
        self._bytes = 0
        self._lines = 0
        self._max_event_bytes = max_event_bytes
        self._max_event_lines = max_event_lines

    def feed(self, line):
        """Feed one raw SSE line; return event kind once true blank line arrives, or 'overflow'."""
        stripped_eol = line.rstrip(b"\r\n")
        if stripped_eol == b"":
            self._lines = 0
            if not self._parts:
                return None
            payload = b"\n".join(self._parts).strip()
            self._parts.clear()
            self._bytes = 0
            return classify_sse_payload(payload)
        self._lines += 1
        if self._lines > self._max_event_lines:
            self._parts.clear()
            self._bytes = 0
            self._lines = 0
            return "overflow"
        if stripped_eol.startswith(b"data:"):
            piece = stripped_eol[5:]
            if piece.startswith(b" "):
                piece = piece[1:]
            self._bytes += len(piece)
            if self._bytes > self._max_event_bytes:
                self._parts.clear()
                self._bytes = 0
                self._lines = 0
                return "overflow"
            self._parts.append(piece)
        return None


def probe_stream(
    resp,
    reasoning_lines=12,
    max_lines=1500,
    max_line_bytes=262144,
    max_buffer_bytes=2097152,
):
    """Buffer SSE lines until a complete event makes it safe to commit or fail over.

    Returns (buffered_lines, probe_status, terminal_status).
    Never commits a winner until the event's blank-line delimiter is received,
    preventing truncated partial events from locking in a broken upstream.
    """
    buffered = []
    total_bytes = 0
    reasoning_streak = 0
    saw_reasoning = False
    parser = SSEEventParser(max_event_bytes=max_buffer_bytes, max_event_lines=max_lines)

    for _ in range(max_lines):
        line = resp.readline(max_line_bytes + 1)
        if not line:
            return buffered, "empty_stream", None

        if len(line) > max_line_bytes:
            return buffered, "read_error", None
        total_bytes += len(line)
        if total_bytes > max_buffer_bytes:
            return buffered, "read_error", None

        buffered.append(line)
        kind = parser.feed(line)
        if kind is None:
            continue
        if kind == "overflow":
            return buffered, "read_error", None
        if kind == "stream_error":
            return buffered, "stream_error", None
        if kind == "done":
            return buffered, "ok" if saw_reasoning else "empty_stream", "ok"
        if kind == "output":
            return buffered, "ok", None
        if kind == "reasoning":
            saw_reasoning = True
            reasoning_streak += 1
            if reasoning_streak >= reasoning_lines:
                return buffered, "ok", None
        elif kind != "framing":
            reasoning_streak = 0

    return buffered, "read_error", None
