"""Command-line entry point for llm-fallback-proxy."""

import argparse
from datetime import datetime, timezone
import os
import sys

from . import __version__
from .config import ConfigError, ConfigStore, load_config, safe_upstream_view
from .server import ThreadedHTTPServer


def build_parser():
    parser = argparse.ArgumentParser(
        prog="llm-fallback-proxy",
        description="Zero-dependency local OpenAI-compatible LLM fallback gateway with SSE stream probing.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=os.environ.get("LLM_FALLBACK_CONFIG"),
        help="Path to JSON configuration file (or set LLM_FALLBACK_CONFIG).",
    )
    parser.add_argument("--host", help="Override bind host from config.")
    parser.add_argument("--port", type=int, help="Override bind port from config.")
    parser.add_argument("--audit-log", help="Override JSONL audit log path from config.")
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate configuration and print tier/upstream readiness without starting the server.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _print_validation_summary(config):
    now = datetime.now(timezone.utc)
    print(f"Configuration OK ({len(config['upstreams'])} upstreams, {len(config['tiers'])} tiers)")
    print(f"Bind: http://{config['host']}:{config['port']}/v1")
    if config["default_tier"]:
        print(f"Default tier: {config['default_tier']}")
    print("Tiers:")
    for tier, chain in config["tiers"].items():
        print(f"  - {tier}: {' -> '.join(chain)}")
    print("Upstreams:")
    for name, upstream in config["upstreams"].items():
        view = safe_upstream_view(upstream, now)
        flags = [
            f"key={'present' if view['has_key'] else 'missing'}",
            f"enabled={view['enabled']}",
        ]
        if upstream["text_only"]:
            flags.append("text_only=true")
        if view["expired"]:
            flags.append("expired=true")
        if view["paused"]:
            flags.append("paused=true")
        print(f"  - {name} ({upstream['model']}): {', '.join(flags)}")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.config:
        parser.error("the --config option (or LLM_FALLBACK_CONFIG env var) is required")

    if args.port is not None and not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535")

    if args.validate:
        try:
            config = load_config(args.config)
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 1
        _print_validation_summary(config)
        return 0

    try:
        store = ConfigStore(args.config)
        config, _ = store.snapshot()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    host = args.host or config["host"]
    port = args.port or config["port"]
    srv = ThreadedHTTPServer((host, port), store, audit_log=args.audit_log)
    print(f"llm-fallback-proxy v{__version__} listening on http://{host}:{port}/v1", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
