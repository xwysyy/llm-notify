"""On-disk presence, sessions, pending notifications and decision log."""

import fcntl
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from uuid import uuid4

from .config import PROJECT_DIR

STATE_DIR = os.environ.get("LLM_NOTIFY_STATE_DIR") or os.path.join(PROJECT_DIR, "state")
SESSIONS_DIR = os.path.join(STATE_DIR, "sessions")
QUEUE_DIR = os.path.join(STATE_DIR, "queue")
PRESENCE_PATH = os.path.join(STATE_DIR, "presence.json")
LOG_PATH = os.path.join(STATE_DIR, "log.jsonl")
STATE_LOCK = os.path.join(STATE_DIR, "state.lock")
SESSION_ENTRY_KINDS = ("completion", "intervention", "reminder")
LOG_MAX_BYTES = 1024 * 1024
LOG_KEEP_LINES = 2000
SESSION_GC_AGE = 7 * 86400


def now_ts():
    return time.time()


@contextmanager
def state_lock():
    """Serialize session updates and queue changes across hooks and watcher."""
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd = os.open(STATE_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json_atomic(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".llm-notify-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def log_decision(decision, **fields):
    record = {"ts": round(now_ts(), 3), "decision": decision, **fields}
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    try:
        if os.path.getsize(LOG_PATH) > LOG_MAX_BYTES:
            with open(LOG_PATH, encoding="utf-8", errors="replace") as stream:
                tail = stream.readlines()[-LOG_KEEP_LINES:]
            with open(LOG_PATH, "w", encoding="utf-8") as stream:
                stream.writelines(tail)
    except FileNotFoundError:
        pass
    fd = os.open(LOG_PATH, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def session_path(tool, session_id):
    name = re.sub(r"[^a-zA-Z0-9_.@+-]", "_", f"{tool}__{session_id}")[:160]
    return os.path.join(SESSIONS_DIR, name + ".json")


def load_session(tool, session_id):
    data = read_json(session_path(tool, session_id), {})
    return {
        "tool": tool,
        "session_id": session_id,
        "last_input_at": 0,
        "last_activity_at": 0,
        "last_intervention_sent_at": 0,
        "last_sent_turn": 0,
        "last_sent_reminder_at": 0,
        "closed_at": 0,
        "turn": None,
        **data,
    }


def save_session(session):
    write_json_atomic(session_path(session["tool"], session["session_id"]), session)


def gc_sessions():
    if not os.path.isdir(SESSIONS_DIR):
        return
    cutoff = now_ts() - SESSION_GC_AGE
    for name in os.listdir(SESSIONS_DIR):
        if name.endswith(".json"):
            path = os.path.join(SESSIONS_DIR, name)
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)


def queue_entries():
    if not os.path.isdir(QUEUE_DIR):
        return []
    entries = [
        read_json(os.path.join(QUEUE_DIR, name))
        for name in os.listdir(QUEUE_DIR) if name.endswith(".json")
    ]
    return sorted(
        (entry for entry in entries if entry is not None),
        key=lambda entry: entry["created_at"],
    )


def queue_entry_path(entry_id):
    return os.path.join(QUEUE_DIR, entry_id + ".json")


def remove_entry(entry_id):
    try:
        os.unlink(queue_entry_path(entry_id))
    except FileNotFoundError:
        pass


def save_entry(entry):
    write_json_atomic(queue_entry_path(entry["id"]), entry)


def queue_entry(kind, state, tool, session_id, project, created_at, expires_at, **timing):
    return {
        "id": uuid4().hex,
        "kind": kind,
        "state": state,
        "tool": tool,
        "session_id": session_id,
        "project": project,
        "created_at": created_at,
        "expires_at": expires_at,
        "attempts": 0,
        **timing,
    }


def cancel_session_entries(tool, session_id, kinds, reason):
    for entry in queue_entries():
        if (
            entry["tool"] == tool
            and entry["session_id"] == session_id
            and entry["kind"] in kinds
        ):
            remove_entry(entry["id"])
            log_decision("cancelled", kind=entry["kind"], tool=tool, session=session_id, reason=reason)
