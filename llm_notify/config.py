"""Local configuration and defaults."""

import json
import os

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.environ.get("LLM_NOTIFY_CONFIG") or os.path.join(PROJECT_DIR, "config.json")


def default_config():
    return {
        "webhook": "",
        "secret": "",
        "keyword": "[AI通知]",
        "presence": {"away_threshold": 120, "system_input": True},
        "notify": {
            "min_elapsed": 45,
            "queue_ttl": 1800,
            "intervention_cooldown": 600,
            "debounce": 60,
            "seen_grace": 180,
            "cache_ttl": 3600,
            "reply_reminders": [1500, 2100, 2700, 3300],
        },
    }


def load_config():
    defaults = default_config()
    try:
        with open(CONFIG_PATH, encoding="utf-8") as stream:
            config = json.load(stream)
    except FileNotFoundError:
        return defaults

    if not isinstance(config, dict):
        raise ValueError("Configuration must be a JSON object")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass  # A readable config may be owned or mounted read-only by the caller.
    for key in ("webhook", "secret", "keyword"):
        config.setdefault(key, defaults[key])
        if not isinstance(config[key], str):
            raise ValueError(f"{key} must be a string")

    presence = config.setdefault("presence", {})
    notify = config.setdefault("notify", {})
    if not isinstance(presence, dict) or not isinstance(notify, dict):
        raise ValueError("presence and notify must be JSON objects")
    presence.setdefault(
        "system_input", presence.get("windows_input", defaults["presence"]["system_input"])
    )
    if not isinstance(presence["system_input"], bool):
        raise ValueError("presence.system_input must be a boolean")
    presence["away_threshold"] = int(
        presence.get("away_threshold", defaults["presence"]["away_threshold"])
    )
    for key, value in defaults["notify"].items():
        raw = notify.get(key, value)
        if key == "reply_reminders":
            if not isinstance(raw, list):
                raise ValueError("notify.reply_reminders must be an array")
            notify[key] = [int(offset) for offset in raw]
        else:
            notify[key] = int(raw)
    return config
