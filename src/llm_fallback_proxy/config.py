"""Validated configuration and atomic last-known-good snapshots."""

from datetime import datetime, timezone
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import threading
from urllib.parse import urlsplit

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z_0-9]*)\}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_RESERVED_HEADERS = {
    "connection",
    "content-length",
    "expect",
    "host",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_TOP_KEYS = {
    "host",
    "port",
    "default_tier",
    "audit_log",
    "max_request_bytes",
    "max_response_bytes",
    "cooldown",
    "stream_probe",
    "upstreams",
    "tiers",
}
_COOLDOWN_KEYS = {"failure_threshold", "cooldown_seconds"}
_PROBE_KEYS = {"reasoning_lines", "max_lines", "max_line_bytes", "max_buffer_bytes"}
_UPSTREAM_KEYS = {
    "url",
    "model",
    "api_key",
    "requires_key",
    "headers",
    "timeout",
    "enabled",
    "text_only",
    "expires_at",
    "pause_until",
    "strip_reasoning",
    "min_max_tokens",
    "min_reasoning_effort",
    "allow_insecure_http",
}


class ConfigError(ValueError):
    """A configuration error whose message is safe to display."""


def is_loopback_host(host):
    """Recognize literal loopback addresses and localhost without DNS resolution."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _object(value, field):
    if not isinstance(value, dict):
        raise ConfigError(f"{field} must be an object")
    return value


def _check_known_keys(obj, allowed, scope):
    if set(obj) - allowed:
        raise ConfigError(f"unknown field(s) in {scope}")


def _integer(value, field, minimum=1, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ConfigError(f"{field} must be an integer in range")
    return value


def _positive_number(value, field):
    if type(value) not in (int, float) or not 0 < value <= threading.TIMEOUT_MAX or not math.isfinite(value):
        raise ConfigError(f"{field} must be a positive finite number in range")
    return value


def _string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a non-empty string")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ConfigError(f"{field} must be valid Unicode") from None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError(f"{field} must not contain control characters")
    return value


def _boolean(obj, field, default):
    value = obj.get(field, default)
    if type(value) is not bool:
        raise ConfigError(f"{field} must be a boolean")
    return value


def _expand(value, field, env):
    if not isinstance(value, str):
        raise ConfigError(f"{field} must be a string")
    if any(not env.get(match[1], "").strip() for match in _ENV.finditer(value)):
        return ""
    value = _ENV.sub(lambda match: env[match[1]], value).strip()
    if any(ord(char) < 32 or ord(char) == 127 or ord(char) > 255 for char in value):
        raise ConfigError(f"{field} contains invalid HTTP header characters")
    return value


def _timestamp(obj, field):
    if field not in obj or obj[field] is None:
        return None
    value = _string(obj[field], field)
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        if parsed.utcoffset() is not None:
            return parsed
    except ValueError:
        pass
    raise ConfigError(f"{field} must be an ISO-8601 timestamp with a timezone")


def _upstream(raw, env):
    raw = _object(raw, "upstream")
    _check_known_keys(raw, _UPSTREAM_KEYS, "upstream")
    url = _string(raw.get("url"), "upstream url")
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.fragment
            or any(c.isspace() for c in url)
            or not url.isascii()
            or parts.port == 0
        ):
            raise ValueError
    except ValueError:
        raise ConfigError("upstream url must be an HTTP(S) URL without user info or fragments") from None

    allow_insecure_http = _boolean(raw, "allow_insecure_http", False)
    if parts.scheme == "http" and not is_loopback_host(parts.hostname) and not allow_insecure_http:
        raise ConfigError(
            "non-loopback HTTP upstream requires explicit allow_insecure_http: true"
        )

    raw_key = raw.get("api_key", "")
    key = _expand(raw_key, "api_key", env)
    requires_key = _boolean(raw, "requires_key", bool(raw_key))
    headers = {}
    for name, value in _object(raw.get("headers", {}), "headers").items():
        if not _HEADER.fullmatch(name) or name.lower() in _RESERVED_HEADERS:
            raise ConfigError("headers contains an invalid or reserved name")
        expanded = _expand(value, "header value", env)
        if expanded and (name.lower() != "authorization" or expanded.lower() not in {"bearer", "bearer none"}):
            headers[name.lower()] = expanded
    if key:
        headers["authorization"] = f"Bearer {key}"

    return {
        "url": url,
        "model": _string(raw.get("model"), "upstream model"),
        "api_key": key,
        "requires_key": requires_key,
        "has_key": bool(key) or not requires_key,
        "headers": headers,
        "timeout": _positive_number(raw.get("timeout", 45), "timeout"),
        "enabled": _boolean(raw, "enabled", True),
        "text_only": _boolean(raw, "text_only", False),
        "expires_at": _timestamp(raw, "expires_at"),
        "pause_until": _timestamp(raw, "pause_until"),
        "strip_reasoning": _boolean(raw, "strip_reasoning", False),
        "min_max_tokens": _integer(raw["min_max_tokens"], "min_max_tokens") if raw.get("min_max_tokens") is not None else None,
        "min_reasoning_effort": _string(raw["min_reasoning_effort"], "min_reasoning_effort") if raw.get("min_reasoning_effort") is not None else None,
        "allow_insecure_http": allow_insecure_http,
    }


def validate_config(raw, env=None):
    raw = _object(raw, "configuration")
    _check_known_keys(raw, _TOP_KEYS, "configuration")
    env = os.environ.copy() if env is None else env
    upstreams = _object(raw.get("upstreams"), "upstreams")
    tiers = _object(raw.get("tiers"), "tiers")
    if not upstreams or not tiers:
        raise ConfigError("upstreams and tiers must be non-empty")
    for name in upstreams:
        if not _NAME.fullmatch(name):
            raise ConfigError("invalid upstream name")
    for name, chain in tiers.items():
        if not _NAME.fullmatch(name) or "/" in name:
            raise ConfigError("invalid tier name")
        if not isinstance(chain, list) or not chain or any(not isinstance(u, str) or u not in upstreams for u in chain):
            raise ConfigError("each tier must list at least one known upstream")
    default = raw.get("default_tier")
    if default is not None and (not isinstance(default, str) or default not in tiers):
        raise ConfigError("default_tier must name a configured tier or be null")
    cooldown = _object(raw.get("cooldown", {}), "cooldown")
    _check_known_keys(cooldown, _COOLDOWN_KEYS, "cooldown")
    probe = _object(raw.get("stream_probe", {}), "stream_probe")
    _check_known_keys(probe, _PROBE_KEYS, "stream_probe")
    audit_log = raw.get("audit_log")
    host = _string(raw.get("host", "127.0.0.1"), "host")
    if any(ord(char) < 32 or ord(char) == 127 or char in "/?#@\\%" for char in host):
        raise ConfigError("host must be a hostname or IP address without delimiters")
    if host.startswith("[") or host.endswith("]"):
        try:
            parsed_host = ipaddress.ip_address(host[1:-1])
            if parsed_host.version != 6:
                raise ValueError
            host = str(parsed_host)
        except ValueError:
            raise ConfigError("host must be a hostname or IP address without delimiters") from None
    elif ":" in host:
        try:
            parsed_host = ipaddress.ip_address(host)
            if parsed_host.version != 6:
                raise ValueError
            host = str(parsed_host)
        except ValueError:
            raise ConfigError("host must be a hostname or IP address without delimiters") from None
    elif len(host) > 253 or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") or any(not (char.isascii() and (char.isalnum() or char == "-")) for char in label) for label in host.split(".")):
        raise ConfigError("host must be a hostname or IP address without delimiters")
    return {
        "host": host,
        "port": _integer(raw.get("port", 18791), "port", 1, 65535),
        "default_tier": default,
        "audit_log": _string(audit_log, "audit_log") if audit_log is not None else None,
        "max_request_bytes": _integer(raw.get("max_request_bytes", 10485760), "max_request_bytes"),
        "max_response_bytes": _integer(raw.get("max_response_bytes", 16777216), "max_response_bytes"),
        "cooldown": {
            "failure_threshold": _integer(cooldown.get("failure_threshold", 3), "failure_threshold"),
            "cooldown_seconds": _positive_number(cooldown.get("cooldown_seconds", 180), "cooldown_seconds"),
        },
        "stream_probe": {
            "reasoning_lines": _integer(probe.get("reasoning_lines", 12), "reasoning_lines"),
            "max_lines": _integer(probe.get("max_lines", 1500), "max_lines"),
            "max_line_bytes": _integer(probe.get("max_line_bytes", 262144), "max_line_bytes"),
            "max_buffer_bytes": _integer(probe.get("max_buffer_bytes", 2097152), "max_buffer_bytes"),
        },
        "upstreams": {name: _upstream(value, env) for name, value in upstreams.items()},
        "tiers": {name: tuple(chain) for name, chain in tiers.items()},
    }


def _invalid_constant(_value):
    raise ValueError("non-finite JSON constant")


def load_config(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=_invalid_constant)
    except (OSError, ValueError, RecursionError):
        raise ConfigError("cannot read configuration as JSON") from None
    return validate_config(raw)


class ConfigStore:
    """Treat the returned configuration as read-only for the lifetime of a request."""

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._config = None
        self._signature = None
        self._error = None
        self.snapshot()

    def snapshot(self):
        with self._lock:
            try:
                stat = self.path.stat()
            except OSError:
                self._signature = None
                self._error = "cannot access configuration file"
            else:
                signature = (stat.st_mtime_ns, stat.st_size)
                if signature != self._signature:
                    self._signature = signature
                    try:
                        self._config = load_config(self.path)
                    except ConfigError as exc:
                        self._error = str(exc)
                    else:
                        self._error = None
            if self._config is None:
                raise ConfigError(self._error)
            return self._config, self._error


def schedule_status(upstream, now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    expiry, pause = upstream.get("expires_at"), upstream.get("pause_until")
    return {"expired": expiry is not None and now >= expiry, "paused": pause is not None and now < pause}


def safe_upstream_view(upstream, now=None):
    return {"enabled": upstream["enabled"], "has_key": upstream["has_key"], **schedule_status(upstream, now)}
