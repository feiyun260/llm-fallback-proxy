"""Generate a local config from a credential-free preset."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .config import ConfigError, load_config

PRESETS = ("minimal", "coding-agent")


def _preset(name):
    upstreams = {
        "openrouter-free": {
            "url": "https://openrouter.ai/api/v1/chat/completions",
            "model": "openrouter/free",
            "api_key": "${OPENROUTER_API_KEY}",
        },
        "openai-fallback": {
            "url": "https://api.openai.com/v1/chat/completions",
            "model": "gpt-4.1-mini",
            "api_key": "${OPENAI_API_KEY}",
            "enabled": False,
        },
    }
    tiers = {"tier-free": ["openrouter-free", "openai-fallback"]}
    if name == "coding-agent":
        upstreams["deepseek-chat"] = {
            "url": "https://api.deepseek.com/v1/chat/completions",
            "model": "deepseek-chat",
            "api_key": "${DEEPSEEK_API_KEY}",
            "strip_reasoning": True,
            "min_max_tokens": 64,
            "enabled": False,
        }
        tiers.update({"tier-balanced": ["deepseek-chat", "openai-fallback"],
                      "tier-frontier": ["openai-fallback", "deepseek-chat"]})
    return {"default_tier": "tier-free", "upstreams": upstreams, "tiers": tiers}


def _ask(label, default):
    return input(f"{label} [{default}]: ").strip() or default


def _write_config(path, raw, force):
    # Validate a staged file first so --force never replaces a working config with invalid JSON.
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
            json.dump(raw, handle, indent=2)
            handle.write("\n")
        load_config(staged)
        if force:
            staged.replace(path)
        else:
            os.link(staged, path)  # Atomic publication without overwriting, including symlinks.
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def run_init(argv):
    parser = argparse.ArgumentParser(prog="llm-fallback-proxy init", description=__doc__)
    parser.add_argument("--output", default="config.json", help="Destination JSON file (default: config.json).")
    parser.add_argument("--preset", choices=PRESETS, default="minimal", help="Config preset (default: minimal).")
    parser.add_argument("--non-interactive", action="store_true", help="Use defaults without reading stdin.")
    parser.add_argument("--force", action="store_true", help="Replace an existing config file.")
    args = parser.parse_args(argv)
    host, port, audit = "127.0.0.1", 18791, False
    preset, output = args.preset, args.output
    if not args.non_interactive:
        try:
            host = _ask("Bind host", host)
            port = int(_ask("Bind port", str(port)))
            preset = _ask("Preset (minimal/coding-agent)", preset).lower()
            audit_answer = _ask("Enable JSONL audit log? (yes/no)", "no").lower()
            output = _ask("Output file", output)
        except (EOFError, KeyboardInterrupt):
            print("Config setup canceled.", file=sys.stderr)
            return 1
        except ValueError:
            print("Bind port must be an integer.", file=sys.stderr)
            return 1
        if preset not in PRESETS or audit_answer not in {"y", "yes", "n", "no"}:
            print("Choose minimal or coding-agent and answer yes or no for audit logging.", file=sys.stderr)
            return 1
        audit = audit_answer in {"y", "yes"}

    raw = {"host": host, "port": port, "audit_log": "./fallback-audit.jsonl" if audit else None, **_preset(preset)}
    try:
        _write_config(Path(output).expanduser(), raw, args.force)
    except FileExistsError:
        print("Output file already exists. Use --force to replace it.", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"Generated configuration is invalid: {exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError):
        print("Cannot write configuration to the output path.", file=sys.stderr)
        return 1
    print(f"Wrote {preset} configuration. Set API keys through the environment variables listed in the file.")
    return 0
