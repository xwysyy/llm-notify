"""Send privacy-preserving text to a custom Feishu webhook."""

import base64
import hashlib
import hmac
import json
import os
import socket
import sys
import time
import urllib.request
from http.client import HTTPException


def project_label(cwd):
    basename = os.path.basename(os.path.normpath(cwd)) if cwd else ""
    return " ".join(basename.splitlines()) or "unknown"


def render_message(entries):
    parts = [f"{entry['project']} {entry['state']}" for entry in entries]
    return " · ".join(dict.fromkeys(parts))


def send_feishu(config, text):
    keyword = " ".join(config["keyword"].splitlines())
    if keyword and keyword not in text:
        text = f"{keyword} {text}"
    body = {"msg_type": "text", "content": {"text": text}}

    if config["secret"]:
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{config['secret']}".encode("utf-8")
        signature = hmac.new(key, b"", hashlib.sha256).digest()
        body["timestamp"] = timestamp
        body["sign"] = base64.b64encode(signature).decode("ascii")

    request = urllib.request.Request(
        config["webhook"],
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("Webhook response must be a JSON object")
    return result.get("code", 0) == 0


def try_send(config, text):
    """Return (delivered, ambiguous); a timeout may already have delivered."""
    if not config["webhook"]:
        return False, False
    for attempt in range(2):
        try:
            return send_feishu(config, text), False
        except (OSError, ValueError, HTTPException) as exc:
            if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
                getattr(exc, "reason", None), (TimeoutError, socket.timeout)
            ):
                return True, True
            if attempt == 0:
                time.sleep(1)
            else:
                print(f"llm-notify: webhook request failed ({type(exc).__name__})", file=sys.stderr)
    return False, False
