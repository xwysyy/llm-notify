"""Apply normalized hook actions to local state and the notification queue."""

from .config import load_config
from .feishu import project_label, try_send
from .presence import find_agent_pid, record_human_input
from .state import (
    SESSION_ENTRY_KINDS,
    cancel_session_entries,
    load_session,
    log_decision,
    now_ts,
    queue_entries,
    queue_entry,
    save_entry,
    save_session,
    state_lock,
)
from .watcher import spawn_watcher


def start_turn(action, session, timestamp, agent):
    record_human_input(timestamp)
    cancel_session_entries(action.tool, action.session_id, SESSION_ENTRY_KINDS, "session_continued")
    session["last_input_at"] = session["last_activity_at"] = timestamp
    session["closed_at"] = 0
    session["turn"] = {
        "started_at": timestamp,
        "cwd": action.cwd,
        "explicit_notify": action.explicit_notify,
    }
    if agent is not None:
        session["agent_pid"], session["agent_pid_start"] = agent
    save_session(session)


def schedule_reply_reminders(config, action, project, anchor):
    if action.tool != "claude" or not config["notify"]["reply_reminders"]:
        return False
    cancel_session_entries(action.tool, action.session_id, ("reminder",), "rescheduled")
    expires = anchor + config["notify"]["cache_ttl"]
    for offset in config["notify"]["reply_reminders"]:
        entry = queue_entry(
            "reminder", f"{offset // 60}分钟未回复", action.tool, action.session_id,
            project, anchor, expires, fire_at=anchor + offset,
        )
        save_entry(entry)
    return True


def enqueue(config, action, kind, state, project, timestamp, **timing):
    entry = queue_entry(
        kind, state, action.tool, action.session_id, project, timestamp,
        timestamp + config["notify"]["queue_ttl"], **timing,
    )
    save_entry(entry)


def queue_intervention(config, action, session, project, timestamp):
    reminder_queued = schedule_reply_reminders(config, action, project, timestamp)
    metadata = {"event": "intervention", "tool": action.tool, "session": action.session_id}
    if timestamp - session["last_intervention_sent_at"] < config["notify"]["intervention_cooldown"]:
        log_decision("suppressed", reason="cooldown", **metadata)
        return reminder_queued

    for entry in queue_entries():
        if (
            entry["kind"] == "intervention"
            and entry["tool"] == action.tool
            and entry["session_id"] == action.session_id
        ):
            if entry["state"] == "出错" or entry["state"] == action.state:
                return reminder_queued
            cancel_session_entries(action.tool, action.session_id, ("intervention",), "superseded")
            break
    enqueue(config, action, "intervention", action.state, project, timestamp)
    log_decision("queued", state=action.state, **metadata)
    return True


def handle_event(action, script_path):
    metadata = {"event": action.event, "tool": action.tool, "session": action.session_id}
    kind = action.kind
    config = load_config() if kind in ("intervention", "error_stop", "stop") else None
    agent = find_agent_pid() if kind == "start" and action.tool == "claude" else None
    with state_lock():
        if kind == "ignore" or not action.session_id:
            reason = action.reason or ("missing_session" if not action.session_id else "")
            log_decision("ignored", reason=reason, **metadata)
            return
        if kind == "suppress":
            log_decision("suppressed", reason=action.reason, **metadata)
            return

        timestamp = now_ts()
        session = load_session(action.tool, action.session_id)
        # Codex's asynchronous hooks can reach us after its synchronous Interrupt.
        if action.turn_id and action.turn_id == session.get("interrupted_turn_id"):
            log_decision("suppressed", reason="interrupted", **metadata)
            return
        turn = session["turn"]
        if kind == "start" or (kind == "resume" and turn is None):
            start_turn(action, session, timestamp, agent)
            return
        if kind in ("activity", "resume"):
            session["last_activity_at"] = timestamp
            save_session(session)
            cancel_session_entries(action.tool, action.session_id, ("intervention",), "session_active")
            return
        if kind == "close":
            cancel_session_entries(action.tool, action.session_id, SESSION_ENTRY_KINDS, "session_closed")
            session["closed_at"] = timestamp
            session["turn"] = None
            save_session(session)
            log_decision("closed", reason=action.reason, **metadata)
            return
        if kind == "cancel":
            record_human_input(timestamp)
            session["last_input_at"] = session["last_activity_at"] = timestamp
            session["turn"] = None
            if action.turn_id:
                session["interrupted_turn_id"] = action.turn_id
            save_session(session)
            cancel_session_entries(action.tool, action.session_id, SESSION_ENTRY_KINDS, action.reason)
            log_decision("interrupted", reason=action.reason, **metadata)
            return

        if session["closed_at"]:
            log_decision("suppressed", reason="session_closed", **metadata)
            return

        project = project_label(turn["cwd"] if turn is not None else action.cwd)
        if kind in ("stop", "error_stop"):
            session["turn"] = None
            session["last_activity_at"] = timestamp
            save_session(session)
            cancel_session_entries(action.tool, action.session_id, ("intervention",), "session_active")

        if kind in ("intervention", "error_stop"):
            if queue_intervention(config, action, session, project, timestamp):
                spawn_watcher(script_path)
            return

        if turn is None:
            log_decision("suppressed", reason="no_turn", **metadata)
            return
        started = turn["started_at"]
        if schedule_reply_reminders(config, action, project, timestamp):
            spawn_watcher(script_path)
        if session["last_sent_turn"] == started:
            log_decision("suppressed", reason="already_sent", **metadata)
            return
        if not turn["explicit_notify"]:
            elapsed = timestamp - started
            if elapsed < config["notify"]["min_elapsed"]:
                log_decision("suppressed", reason="short_turn", elapsed=round(elapsed, 1), **metadata)
                return
            enqueue(config, action, "completion", "完成", project, timestamp, turn_started_at=started)
            spawn_watcher(script_path)
            log_decision("queued", elapsed=round(elapsed, 1), **metadata)
            return

    # The explicit Stop exception can make a network request. Keep hook and
    # watcher state updates available while the transport is waiting.
    delivered, ambiguous = try_send(config, f"{project} 完成")
    with state_lock():
        session = load_session(action.tool, action.session_id)
        if ambiguous:
            log_decision("send_ambiguous", **metadata)
        if delivered:
            session["last_sent_turn"] = max(started, session["last_sent_turn"])
            save_session(session)
            log_decision("sent_now", reason="explicit", **metadata)
        elif not session["closed_at"] and session["last_input_at"] <= started:
            enqueue(config, action, "completion", "完成", project, timestamp, turn_started_at=started)
            spawn_watcher(script_path)
            log_decision("queued", reason="send_failed", **metadata)
