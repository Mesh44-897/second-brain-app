"""Single source of truth for local Ollama model settings.

Settings resolve in this order (highest wins):
1. Real environment variable (used by isolated tests and one-off overrides)
2. ``config.env`` at the repository root (the normal place to change models)
3. Built-in fallback defaults

Changing the chat model in ``config.env`` takes effect after a restart
(``bash scripts/ops.sh restart``). The launchd plists don't need re-rendering
because the backend reads this file itself at startup.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys
from typing import Mapping

APP_ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = APP_ROOT / "config.env"
LOOPBACK_IP = ".".join(["127", "0", "0", "1"])

DEFAULT_OLLAMA_BASE_URL = f"http://{LOOPBACK_IP}:11434"
DEFAULT_CHAT_MODEL = "qwen3:8b"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_VISION_MODEL = "qwen3-vl:8b"
DEFAULT_NOTES_SYNC_INTERVAL_MINUTES = 15
DEFAULT_NOTES_MCP_TIMEOUT_SECONDS = 900
DEFAULT_CHAT_TIMEOUT_SECONDS = 300.0

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def read_config_file(path: Path | None = None) -> dict[str, str]:
    """Parse a simple ``KEY=value`` env file, ignoring comments/blanks."""
    config_path = CONFIG_FILE if path is None else Path(path)
    values: dict[str, str] = {}
    try:
        lines = config_path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def resolve_setting_with_source(
    name: str,
    default: str,
    *,
    config_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Resolve a setting and return ``(value, human-readable source)``."""
    env = os.environ if environ is None else environ
    env_value = env.get(name)
    if env_value is not None and env_value.strip():
        return env_value.strip(), f"environment variable {name}"

    config_path = CONFIG_FILE if config_file is None else Path(config_file)
    file_value = read_config_file(config_path).get(name)
    if file_value is not None and file_value.strip():
        return file_value.strip(), str(config_path)

    return default, "built-in default"


def resolve_setting(
    name: str,
    default: str,
    *,
    config_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    value, _source = resolve_setting_with_source(
        name, default, config_file=config_file, environ=environ
    )
    return value


def get_ollama_base_url() -> str:
    return resolve_setting("OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL)


def get_chat_model() -> str:
    return resolve_setting("OLLAMA_CHAT_MODEL", DEFAULT_CHAT_MODEL)


def get_embed_model() -> str:
    return resolve_setting("OLLAMA_EMBED_MODEL", DEFAULT_EMBED_MODEL)


def get_vision_model() -> str:
    return resolve_setting("OLLAMA_VISION_MODEL", DEFAULT_VISION_MODEL)


def _get_with_env_override(env_name: str, config_name: str, default: str) -> str:
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip():
        return env_value.strip()
    return resolve_setting(config_name, default)


def get_notes_enabled() -> bool:
    value = _get_with_env_override("SB_NOTES_ENABLED", "NOTES_ENABLED", "true")
    return value.strip().lower() not in {"0", "false", "no", "off"}


def get_notes_attachment_edits_enabled() -> bool:
    value = _get_with_env_override(
        "SB_NOTES_ATTACHMENT_EDITS_ENABLED",
        "NOTES_ATTACHMENT_EDITS_ENABLED",
        "false",
    )
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_notes_mcp_command() -> str:
    default_command = f"{sys.executable} -m backend.notes_server"
    return _get_with_env_override(
        "SB_NOTES_MCP_COMMAND",
        "NOTES_MCP_COMMAND",
        default_command,
    )


def get_notes_sync_interval_minutes() -> int:
    raw = _get_with_env_override(
        "SB_NOTES_SYNC_INTERVAL_MINUTES",
        "NOTES_SYNC_INTERVAL_MINUTES",
        str(DEFAULT_NOTES_SYNC_INTERVAL_MINUTES),
    )
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_NOTES_SYNC_INTERVAL_MINUTES


def get_notes_mcp_timeout_seconds() -> float:
    raw = _get_with_env_override(
        "SB_NOTES_MCP_TIMEOUT_SECONDS",
        "NOTES_MCP_TIMEOUT_SECONDS",
        str(DEFAULT_NOTES_MCP_TIMEOUT_SECONDS),
    )
    try:
        return max(0.1, float(raw))
    except (TypeError, ValueError):
        return float(DEFAULT_NOTES_MCP_TIMEOUT_SECONDS)


def get_chat_timeout_seconds() -> float:
    raw = _get_with_env_override(
        "SB_CHAT_TIMEOUT_SECONDS",
        "CHAT_TIMEOUT_SECONDS",
        str(DEFAULT_CHAT_TIMEOUT_SECONDS),
    )
    try:
        return max(1.0, float(raw))
    except (TypeError, ValueError):
        return float(DEFAULT_CHAT_TIMEOUT_SECONDS)


def update_config_file(
    key: str,
    value: str,
    path: Path | None = None,
) -> Path:
    """Update (or append) ``KEY=value`` in the config file in place."""
    if not _KEY_RE.match(key):
        raise ValueError(f"Invalid config key: {key!r}")
    cleaned_value = str(value).strip()
    if not cleaned_value or "\n" in cleaned_value or "\r" in cleaned_value:
        raise ValueError("Config value must be a non-empty single line.")

    config_path = CONFIG_FILE if path is None else Path(path)
    existing_lines = (
        config_path.read_text(encoding="utf-8").splitlines()
        if config_path.is_file()
        else []
    )
    key_pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")

    updated_lines: list[str] = []
    replaced = False
    for line in existing_lines:
        if key_pattern.match(line):
            if not replaced:
                prefix = "export " if line.lstrip().startswith("export ") else ""
                updated_lines.append(f"{prefix}{key}={cleaned_value}")
                replaced = True
            continue
        updated_lines.append(line)
    if not replaced:
        updated_lines.append(f"{key}={cleaned_value}")

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        "\n".join(updated_lines) + "\n",
        encoding="utf-8",
    )
    return config_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.config",
        description="Show or update the single local model configuration.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("show", help="Show effective model settings and config file.")
    set_chat = subparsers.add_parser(
        "set-chat-model", help="Write OLLAMA_CHAT_MODEL to config.env."
    )
    set_chat.add_argument("model")
    set_vision = subparsers.add_parser(
        "set-vision-model", help="Write OLLAMA_VISION_MODEL to config.env."
    )
    set_vision.add_argument("model")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "show":
        chat_value, chat_source = resolve_setting_with_source(
            "OLLAMA_CHAT_MODEL", DEFAULT_CHAT_MODEL
        )
        embed_value, embed_source = resolve_setting_with_source(
            "OLLAMA_EMBED_MODEL", DEFAULT_EMBED_MODEL
        )
        vision_value, vision_source = resolve_setting_with_source(
            "OLLAMA_VISION_MODEL", DEFAULT_VISION_MODEL
        )
        notes_command = get_notes_mcp_command()
        notes_interval = get_notes_sync_interval_minutes()
        notes_enabled = get_notes_enabled()
        print(f"Config file: {CONFIG_FILE}")
        print(f"Chat model:   {chat_value} ({chat_source})")
        print(f"Embed model:  {embed_value} ({embed_source})")
        print(f"Vision model: {vision_value} ({vision_source})")
        print(f"Apple Notes:  {'enabled' if notes_enabled else 'disabled'}")
        print(f"Notes MCP:    {notes_command}")
        print(f"Notes sync:   every {notes_interval} minute(s)")
        return 0
    if args.command == "set-chat-model":
        try:
            path = update_config_file("OLLAMA_CHAT_MODEL", args.model)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 2
        print(f"OLLAMA_CHAT_MODEL={args.model.strip()} written to {path}")
        return 0
    if args.command == "set-vision-model":
        try:
            path = update_config_file("OLLAMA_VISION_MODEL", args.model)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 2
        print(f"OLLAMA_VISION_MODEL={args.model.strip()} written to {path}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
