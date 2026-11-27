"""Interpret the agents' hook inputs and produce their stdout responses."""

import os
import re
from dataclasses import dataclass
from typing import Optional

CLAUDE_NOTIFICATIONS = {
    "permission_prompt": "需确认",
    "elicitation_dialog": "需确认",
    "elicitation_url_dialog": "需确认",
    "agent_needs_input": "需确认",
    "quota_auto_resume_stale": "需确认",
    "quota_auto_resume_disabled": "出错",
}
EXPLICIT_NOTIFY = re.compile(
    r"(完成后通知我|飞书提醒|通知我|notify\s+me|notify\s+when\s+done)", re.IGNORECASE
)
TOOL_NAMES = {
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
}


@dataclass(frozen=True)
class HookAction:
    tool: str
    event: str
    session_id: str
    kind: str
    cwd: str
    explicit_notify: bool = False
    state: str = ""
    reason: str = ""
    turn_id: str = ""


def text_field(value):
    return value if isinstance(value, str) else ""


def detect_tool(info, arg_tool):
    if arg_tool in TOOL_NAMES:
        return TOOL_NAMES[arg_tool]
    if (
        any(key in info for key in ("conversationId", "hookEventName", "workspacePaths"))
        or "antigravity" in text_field(info.get("transcriptPath")).lower()
    ):
        return "antigravity"
    source = text_field(info.get("tool") or info.get("source")).lower()
    if source in TOOL_NAMES:
        return TOOL_NAMES[source]
    transcript = text_field(info.get("transcript_path"))
    if (
        any(info.get(key) for key in ("thread_id", "thread-id", "turn_id", "turn-id"))
        or ".codex" in transcript
        or info.get("hook_event_name") == "Interrupt"
    ):
        return "codex"
    if transcript or info.get("permission_mode"):
        return "claude"
    return "unknown"


def event_name(info, tool, hint):
    if tool == "antigravity":
        wire_name = text_field(info.get("hookEventName")) or hint
        if not wire_name:
            if "toolCall" in info:
                return "posttooluse" if "error" in info else "pretooluse"
            if "terminationReason" in info or "fullyIdle" in info:
                return "stop"
            if "invocationNum" in info:
                return "preinvocation"
    else:
        wire_name = info.get("hook_event_name") or info.get("event_name") or info.get("event")
    return re.sub(r"[^a-z0-9]", "", text_field(wire_name).lower())


def hook_response(tool, event) -> Optional[dict]:
    if tool != "antigravity":
        return None
    if event == "pretooluse":
        return {"decision": "allow"}
    if event == "stop":
        return {"decision": "stop"}
    return {}


def adapt_event(info, tool, event) -> HookAction:
    if tool == "antigravity":
        session_id = text_field(info.get("conversationId"))
        cwd = text_field(info.get("cwd"))
        workspaces = info.get("workspacePaths")
        if not cwd and isinstance(workspaces, list) and workspaces:
            cwd = text_field(workspaces[0])
        prompt = text_field(info.get("lastUserInput"))
        kind, state, reason = antigravity_action(info, event)
    else:
        session_id = text_field(
            info.get("session_id") or info.get("session-id")
            or info.get("thread_id") or info.get("thread-id")
        )
        cwd = text_field(info.get("cwd"))
        prompt = text_field(info.get("prompt"))
        if tool == "claude":
            kind, state, reason = claude_action(info, event)
        elif tool == "codex":
            kind, state, reason = codex_action(info, event)
        else:
            kind, state, reason = "ignore", "", "unknown_tool"

    return HookAction(
        tool=tool,
        event=event,
        session_id=session_id,
        kind=kind,
        cwd=os.path.abspath(os.path.expanduser(cwd or os.getcwd())),
        explicit_notify=kind in ("start", "resume") and bool(EXPLICIT_NOTIFY.search(prompt)),
        state=state,
        reason=reason,
        turn_id=text_field(info.get("turn_id")) if tool == "codex" else "",
    )


def claude_action(info, event):
    if event == "userpromptsubmit":
        return "start", "", ""
    if event in ("posttooluse", "posttoolusefailure"):
        return "activity", "", ""
    if event == "notification":
        notification_type = text_field(info.get("notification_type"))
        state = CLAUDE_NOTIFICATIONS.get(notification_type)
        return ("intervention" if state else "ignore"), (state or ""), notification_type
    if event in ("permissionrequest", "elicitation"):
        return "intervention", "需确认", ""
    if event == "stopfailure":
        return "intervention", "出错", ""
    if event == "stop":
        tasks = info.get("background_tasks")
        if isinstance(tasks, list) and tasks:
            return "suppress", "", "background_tasks"
        return "stop", "", ""
    if event == "sessionend":
        return "close", "", text_field(info.get("reason"))
    return "ignore", "", ""


def codex_action(info, event):
    if event == "userpromptsubmit":
        return "start", "", ""
    if event == "permissionrequest" or (
        event == "pretooluse" and info.get("tool_name") == "request_user_input"
    ):
        return "intervention", "需确认", ""
    if event == "posttooluse":
        return "activity", "", ""
    if event == "interrupt":
        return "cancel", "", "interrupted"
    if event == "stop":
        return "stop", "", ""
    if event == "sessionend":
        return "close", "", text_field(info.get("reason"))
    return "ignore", "", ""


def antigravity_action(info, event):
    if event == "preinvocation":
        # ProtoJSON can omit invocationNum when its value is zero.
        return ("start" if info.get("invocationNum", 0) == 0 else "resume"), "", ""
    if event == "pretooluse":
        tool_call = info.get("toolCall")
        if isinstance(tool_call, dict) and tool_call.get("name") in ("ask_question", "ask_permission"):
            return "intervention", "需确认", ""
    if event == "posttooluse":
        return "activity", "", ""
    if event == "stop":
        if info.get("fullyIdle") is False:
            return "suppress", "", "background_tasks"
        termination = text_field(info.get("terminationReason")).upper()
        if termination == "USER_CANCELED":
            return "cancel", "", "user_canceled"
        if termination == "ERROR" or info.get("error"):
            return "error_stop", "出错", ""
        return "stop", "", ""
    return "ignore", "", ""
