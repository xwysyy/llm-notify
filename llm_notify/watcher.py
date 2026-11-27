"""Drain the notification queue with at most one watcher per state directory."""

import fcntl
import os
import subprocess
import sys
import time

from .config import load_config
from .feishu import render_message, try_send
from .presence import agent_alive, is_away
from .state import (
    STATE_DIR,
    gc_sessions,
    load_session,
    log_decision,
    now_ts,
    queue_entries,
    remove_entry,
    save_entry,
    save_session,
    state_lock,
)

WATCHER_LOCK = os.path.join(STATE_DIR, "watcher.lock")
DEBOUNCE_CAP = 300


def watcher_running():
    try:
        with open(WATCHER_LOCK, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def spawn_watcher(script_path):
    if os.environ.get("LLM_NOTIFY_NO_SPAWN") == "1" or watcher_running():
        return
    subprocess.Popen(
        [sys.executable, script_path, "watch"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def sweep_queue(config, present):
    """Drop stale or expired entries and return the pending entries."""
    pending = []
    now = now_ts()
    sessions = {}
    liveness = {}
    for entry in queue_entries():
        key = (entry["tool"], entry["session_id"])
        if key not in sessions:
            sessions[key] = load_session(*key)
        session = sessions[key]
        created = entry["created_at"]
        kind = entry["kind"]
        reason = None

        if session["closed_at"] > created:
            reason = "session_closed"
        elif kind == "completion":
            if session["last_input_at"] > created:
                reason = "session_continued"
            elif session["last_sent_turn"] == entry["turn_started_at"]:
                reason = "already_sent"
            elif present and now - created >= config["notify"]["seen_grace"]:
                reason = "seen"
        elif kind == "intervention" and session["last_activity_at"] > created:
            reason = "session_active"
        elif kind == "reminder":
            if session["last_activity_at"] > created:
                reason = "session_active"
            elif session["last_sent_reminder_at"] >= entry["fire_at"]:
                reason = "already_sent"
            else:
                if key not in liveness:
                    liveness[key] = agent_alive(session)
                if not liveness[key]:
                    reason = "session_gone"

        if reason:
            remove_entry(entry["id"])
            log_decision("cancelled", kind=kind, session=entry["session_id"], reason=reason)
        elif now >= entry["expires_at"]:
            remove_entry(entry["id"])
            log_decision("expired", kind=kind, session=entry["session_id"])
        else:
            pending.append(entry)
    return pending


def select_batch(entries, config, away):
    now = now_ts()
    # Cache-expiry reminders are due regardless of presence.
    due = [entry for entry in entries if entry["kind"] == "reminder" and now >= entry["fire_at"]]
    if due:
        return due
    if not away:
        return []
    waiting = [entry for entry in entries if entry["kind"] != "reminder"]
    if waiting:
        newest = max(entry["created_at"] for entry in waiting)
        oldest = min(entry["created_at"] for entry in waiting)
        if now - newest >= config["notify"]["debounce"] or now - oldest >= DEBOUNCE_CAP:
            return waiting
    return []


def finish_batch(entries, delivered, ambiguous):
    if ambiguous:
        log_decision("send_ambiguous", count=len(entries))
    if delivered:
        for entry in entries:
            session = load_session(entry["tool"], entry["session_id"])
            kind = entry["kind"]
            if kind == "intervention":
                session["last_intervention_sent_at"] = now_ts()
            elif kind == "reminder":
                session["last_sent_reminder_at"] = max(
                    session["last_sent_reminder_at"], entry["fire_at"]
                )
            else:
                session["last_sent_turn"] = max(session["last_sent_turn"], entry["turn_started_at"])
            save_session(session)
            remove_entry(entry["id"])
        fields = {"kind": "reminder"} if entries[0]["kind"] == "reminder" else {}
        log_decision("sent_batch", count=len(entries), **fields)
        return

    # Hooks can cancel queued notifications while a webhook request is in
    # flight. Only update entries that still exist after a failed send.
    submitted = {entry["id"] for entry in entries}
    for entry in queue_entries():
        if entry["id"] not in submitted:
            continue
        entry["attempts"] += 1
        if entry["attempts"] > 3:
            remove_entry(entry["id"])
            log_decision("failed", kind=entry["kind"], session=entry["session_id"])
        else:
            save_entry(entry)


def cmd_watch():
    config = load_config()
    if not config["webhook"]:
        return
    poll_seconds = max(1, int(os.environ.get("LLM_NOTIFY_POLL") or 30))
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd = os.open(WATCHER_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        with state_lock():
            gc_sessions()
        while True:
            away = is_away(config)
            with state_lock():
                entries = sweep_queue(config, present=not away)
                if not entries:
                    # Release the watcher lock before producers can enqueue.
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return
                batch = select_batch(entries, config, away)
            if not batch:
                time.sleep(poll_seconds)
                continue

            delivered, ambiguous = try_send(config, render_message(batch))
            with state_lock():
                finish_batch(batch, delivered, ambiguous)
            if not delivered:
                time.sleep(max(poll_seconds, 60))
    finally:
        os.close(fd)
