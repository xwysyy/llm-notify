#!/usr/bin/env python3
"""Black-box tests for the llm-notify command and agent hook protocols.

Runs the public CLI with isolated config, state, and pinned presence.
Feishu is mocked by a local HTTP server.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "llm-notify")


class FeishuMock(BaseHTTPRequestHandler):
    received = []
    # HTTP/1.1 keep-alive avoids a close-race with the client that
    # sporadically surfaces as ECONNRESET under HTTP/1.0.
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        FeishuMock.received.append(json.loads(self.rfile.read(length)))
        body = b'{"code": 0}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def texts():
    return [m["content"]["text"] for m in FeishuMock.received]


class LlmNotifyBehaviorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FeishuMock)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.webhook = f"http://127.0.0.1:{cls.server.server_port}/hook"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FeishuMock.received.clear()
        temp = tempfile.TemporaryDirectory(prefix="lnt-test-", dir=REPO)
        self.addCleanup(temp.cleanup)
        self.tmp = temp.name
        self.state = os.path.join(self.tmp, "state")
        self.config_path = os.path.join(self.tmp, "config.json")
        self.project = os.path.basename(self.tmp)
        self.write_config()

    def write_config(self, **over):
        cfg = {
            "webhook": self.webhook,
            "keyword": "[AI通知]",
            "presence": {"away_threshold": 120, "system_input": False},
            "notify": {
                "min_elapsed": 0,
                "queue_ttl": 1800,
                "intervention_cooldown": 600,
                "debounce": 0,
                "seen_grace": 180,
                # off by default in tests: pending reminders keep the watcher
                # alive, which would hang tests that drain the queue
                "reply_reminders": [],
            },
        }
        for key, value in over.items():
            if isinstance(value, dict):
                cfg.setdefault(key, {}).update(value)
            else:
                cfg[key] = value
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def run_cmd(self, args, payload=None, idle=0, stdin=None):
        env = dict(
            os.environ,
            LLM_NOTIFY_CONFIG=self.config_path,
            LLM_NOTIFY_STATE_DIR=self.state,
            LLM_NOTIFY_NO_SPAWN="1",
            LLM_NOTIFY_FAKE_IDLE=str(idle),
            LLM_NOTIFY_POLL="1",
            no_proxy="127.0.0.1",
        )
        if stdin is None:
            stdin = json.dumps(payload if payload is not None else {})
        return subprocess.run(
            [sys.executable, SCRIPT, *args],
            input=stdin,
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )

    def run_init(self, reminders=""):
        answers = [self.webhook, "", "", "120", reminders]
        return self.run_cmd(["init"], stdin="\n".join(answers) + "\n")

    def read_config(self):
        with open(self.config_path, encoding="utf-8") as f:
            return json.load(f)

    def event(self, payload, idle=0, tool="claude", hint=None):
        args = ["event"]
        if tool is not None:
            args.append(tool)
        if hint is not None:
            args.append(hint)
        result = self.run_cmd(args, payload, idle)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        return result

    def watch(self, idle=999):
        result = self.run_cmd(["watch"], None, idle)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        return result

    def queue(self):
        qdir = os.path.join(self.state, "queue")
        if not os.path.isdir(qdir):
            return []
        entries = []
        for name in sorted(os.listdir(qdir)):
            if name.endswith(".json"):
                with open(os.path.join(qdir, name), encoding="utf-8") as f:
                    entries.append(json.load(f))
        return entries

    def prompt(self, sid="s1", text="do something", idle=0, cwd=None):
        self.event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": sid,
                "prompt": text,
                "cwd": cwd or self.tmp,
            },
            idle=idle,
        )

    def stop(self, sid="s1", idle=0):
        self.event({"hook_event_name": "Stop", "session_id": sid, "cwd": self.tmp}, idle=idle)

    # --- Init configuration ---

    def test_init_defaults_to_four_reply_reminders(self):
        result = self.run_init()
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        config = self.read_config()
        self.assertEqual(config["notify"]["reply_reminders"], [1500, 2100, 2700, 3300])
        self.assertIs(config["presence"]["system_input"], True)

    def test_init_accepts_custom_reply_reminder_minutes(self):
        result = self.run_init("10,20,30")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(
            self.read_config()["notify"]["reply_reminders"],
            [600, 1200, 1800],
        )

    def test_init_can_disable_reply_reminders(self):
        result = self.run_init("none")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(self.read_config()["notify"]["reply_reminders"], [])

    def test_init_rejects_invalid_reply_reminder_minutes(self):
        result = self.run_init("35,25")
        self.assertEqual(result.returncode, 1)
        self.assertIn("未回复提醒必须是", result.stderr)

    # --- Stop decisions ---

    def test_short_turn_is_silent_even_when_away(self):
        self.write_config(notify={"min_elapsed": 3600})
        self.prompt()
        self.stop(idle=999)
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    def test_stop_always_queues_watcher_is_sole_sender(self):
        self.prompt()
        self.stop(idle=999)
        self.assertEqual(FeishuMock.received, [])
        entries = self.queue()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "completion")
        self.watch(idle=999)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 完成"])
        self.assertEqual(self.queue(), [])

    def test_message_is_single_line_without_agent_or_paths(self):
        self.prompt()
        self.stop(idle=999)
        self.watch(idle=999)
        text = texts()[0]
        self.assertNotIn("\n", text)
        self.assertNotIn("Claude", text)
        self.assertNotIn(self.tmp, text)  # basename only, never the absolute path

    def test_explicit_request_sends_even_when_present(self):
        self.prompt(text="跑完测试后通知我")
        self.stop(idle=0)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 完成"])

    def test_new_prompt_cancels_queued_completion(self):
        self.prompt()
        self.stop(idle=0)
        self.assertEqual(len(self.queue()), 1)
        self.prompt(text="next request")
        self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])

    # --- Watcher ---

    def test_watcher_aggregates_multiple_projects_into_one_line(self):
        proj_a = os.path.join(self.tmp, "proj-a")
        proj_b = os.path.join(self.tmp, "proj-b")
        os.makedirs(proj_a)
        os.makedirs(proj_b)
        for sid, cwd in (("s1", proj_a), ("s2", proj_b)):
            self.prompt(sid=sid, cwd=cwd)
            self.event({"hook_event_name": "Stop", "session_id": sid, "cwd": cwd}, idle=0)
        self.assertEqual(len(self.queue()), 2)
        self.watch(idle=999)
        self.assertEqual(len(FeishuMock.received), 1)
        text = texts()[0]
        self.assertNotIn("\n", text)
        self.assertIn("proj-a 完成", text)
        self.assertIn("proj-b 完成", text)
        self.assertIn(" · ", text)
        self.assertEqual(self.queue(), [])

    def test_same_project_same_state_collapses_to_one_part(self):
        for sid in ("s1", "s2"):
            self.prompt(sid=sid)
            self.stop(sid=sid, idle=0)
        self.watch(idle=999)
        self.assertEqual(len(FeishuMock.received), 1)
        self.assertEqual(texts()[0].count("完成"), 1)

    def test_expired_entries_are_dropped_not_sent(self):
        self.write_config(notify={"queue_ttl": 0})
        self.prompt()
        self.stop(idle=0)
        self.assertEqual(len(self.queue()), 1)
        self.watch(idle=999)
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    def test_completion_watched_past_seen_grace_is_dropped(self):
        self.write_config(notify={"seen_grace": 0})
        self.prompt()
        self.stop(idle=0)
        self.assertEqual(len(self.queue()), 1)
        # user is present at the poll and the grace window has passed: seen
        self.watch(idle=0)
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    def test_sent_turn_is_never_resent(self):
        self.prompt()
        self.stop(idle=999)
        entry = self.queue()[0]
        self.watch(idle=999)
        self.assertEqual(len(FeishuMock.received), 1)
        # resurrect the already-sent entry (simulates a lost-update race)
        qdir = os.path.join(self.state, "queue")
        with open(os.path.join(qdir, entry["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(entry, f)
        self.watch(idle=999)
        self.assertEqual(len(FeishuMock.received), 1, "same turn must not be sent twice")
        self.assertEqual(self.queue(), [])

    # --- Interventions ---

    def test_permission_prompt_present_queues_then_tool_activity_clears(self):
        self.prompt()
        self.event(
            {
                "hook_event_name": "Notification",
                "session_id": "s1",
                "notification_type": "permission_prompt",
                "cwd": self.tmp,
            },
            idle=0,
        )
        self.assertEqual(FeishuMock.received, [])
        entries = self.queue()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "intervention")
        self.assertEqual(entries[0]["state"], "需确认")
        self.event(
            {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Bash"},
            idle=0,
        )
        self.assertEqual(self.queue(), [])

    def test_permission_prompt_away_sends_once_with_cooldown(self):
        self.prompt()
        payload = {
            "hook_event_name": "Notification",
            "session_id": "s1",
            "notification_type": "permission_prompt",
            "cwd": self.tmp,
        }
        self.event(payload, idle=999)
        self.assertEqual(FeishuMock.received, [])
        self.watch(idle=999)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 需确认"])
        self.event(payload, idle=999)
        self.watch(idle=999)
        self.assertEqual(len(FeishuMock.received), 1, "cooldown should suppress the second send")

    def test_idle_prompt_notifications_are_ignored(self):
        self.prompt()
        self.event(
            {"hook_event_name": "Notification", "session_id": "s1", "notification_type": "idle_prompt"},
            idle=999,
        )
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    # --- Reply reminders ---

    def session_files(self):
        sdir = os.path.join(self.state, "sessions")
        return [os.path.join(sdir, name) for name in os.listdir(sdir) if name.endswith(".json")]

    def session(self, sid):
        for path in self.session_files():
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if data["session_id"] == sid:
                return data
        self.fail(f"no state file for {sid}")

    def decisions(self):
        path = os.path.join(self.state, "log.jsonl")
        with open(path, encoding="utf-8") as f:
            return [(record["decision"], record.get("reason")) for record in map(json.loads, f)]

    def last_human_input(self):
        path = os.path.join(self.state, "presence.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)["global_last_human_input_at"]

    def patch_sessions(self, **fields):
        for path in self.session_files():
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data.update(fields)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)

    def test_stop_schedules_reply_reminders(self):
        self.write_config(notify={"reply_reminders": [2400, 3000]})
        self.prompt()
        self.stop(idle=0)
        reminders = [e for e in self.queue() if e["kind"] == "reminder"]
        self.assertEqual(len(reminders), 2)
        self.assertEqual(
            {r["state"] for r in reminders}, {"40分钟未回复", "50分钟未回复"}
        )
        offsets = sorted(r["fire_at"] - r["created_at"] for r in reminders)
        self.assertEqual(offsets, [2400.0, 3000.0])

    def test_intervention_schedules_reply_reminders(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.prompt()
        self.event(
            {
                "hook_event_name": "Notification",
                "session_id": "s1",
                "notification_type": "permission_prompt",
                "cwd": self.tmp,
            },
            idle=0,
        )
        kinds = sorted(e["kind"] for e in self.queue())
        self.assertEqual(kinds, ["intervention", "reminder"])

    def test_new_prompt_cancels_reminders(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.prompt()
        self.stop(idle=0)
        self.assertTrue(any(e["kind"] == "reminder" for e in self.queue()))
        self.prompt(text="reply arrived")
        self.assertEqual([e for e in self.queue() if e["kind"] == "reminder"], [])

    def test_tool_activity_cancels_reminders_via_sweep(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.prompt()
        self.event(
            {
                "hook_event_name": "Notification",
                "session_id": "s1",
                "notification_type": "permission_prompt",
                "cwd": self.tmp,
            },
            idle=0,
        )
        self.event(
            {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Bash"},
            idle=0,
        )
        self.watch(idle=0)
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    def test_due_reminder_sends_even_when_present(self):
        self.write_config(notify={"reply_reminders": [0], "min_elapsed": 3600})
        self.prompt()
        self.stop(idle=0)
        self.assertEqual([e["kind"] for e in self.queue()], ["reminder"])
        # idle=0: user is at the keyboard, yet the reminder must go out
        self.watch(idle=0)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 0分钟未回复"])
        self.assertEqual(self.queue(), [])

    def test_session_end_cancels_all_pending_entries(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.prompt()
        self.stop(idle=0)
        self.assertNotEqual(self.queue(), [])
        self.event(
            {
                "hook_event_name": "SessionEnd",
                "session_id": "s1",
                "reason": "prompt_input_exit",
                "cwd": self.tmp,
            }
        )
        self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])

    def test_dead_claude_process_cancels_reminder(self):
        self.write_config(notify={"reply_reminders": [0], "min_elapsed": 3600})
        self.prompt()
        self.stop(idle=0)
        # live pid but wrong start time: the recorded process is gone (pid reused)
        self.patch_sessions(agent_pid=os.getpid(), agent_pid_start="0")
        self.watch(idle=0)
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.queue(), [])

    def test_live_claude_process_keeps_reminder(self):
        self.write_config(notify={"reply_reminders": [0], "min_elapsed": 3600})
        self.prompt()
        self.stop(idle=0)
        pid = os.getpid()
        proc_stat = f"/proc/{pid}/stat"
        if sys.platform.startswith("linux") and os.path.isfile(proc_stat):
            with open(proc_stat, encoding="utf-8") as f:
                start = f.read().rpartition(")")[2].split()[19]
        else:
            start = subprocess.check_output(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                text=True,
                env=dict(os.environ, LC_ALL="C"),
            ).strip()
        self.assertTrue(start)
        self.patch_sessions(agent_pid=pid, agent_pid_start=start)
        self.watch(idle=0)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 0分钟未回复"])

    def test_sent_reminder_is_never_resent(self):
        self.write_config(notify={"reply_reminders": [0], "min_elapsed": 3600})
        self.prompt()
        self.stop(idle=0)
        entry = self.queue()[0]
        self.watch(idle=0)
        self.assertEqual(len(FeishuMock.received), 1)
        qdir = os.path.join(self.state, "queue")
        with open(os.path.join(qdir, entry["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(entry, f)
        self.watch(idle=0)
        self.assertEqual(len(FeishuMock.received), 1, "same reminder must not be sent twice")
        self.assertEqual(self.queue(), [])

    def test_codex_sessions_get_no_reminders(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "c1",
                "prompt": "do something",
                "cwd": self.tmp,
            },
            tool="codex",
        )
        self.event(
            {"hook_event_name": "Stop", "session_id": "c1", "cwd": self.tmp},
            tool="codex",
        )
        self.assertEqual([e["kind"] for e in self.queue()], ["completion"])

    def test_stopfailure_reports_error_state(self):
        self.prompt()
        self.event(
            {"hook_event_name": "StopFailure", "session_id": "s1", "error": "rate limit exceeded"},
            idle=999,
        )
        self.assertEqual(FeishuMock.received, [])
        self.watch(idle=999)
        self.assertEqual(texts(), [f"[AI通知] {self.project} 出错"])

    # --- Claude Code hooks ---

    def test_claude_additional_notification_types(self):
        for notification_type, state in (
            ("elicitation_dialog", "需确认"),
            ("elicitation_url_dialog", "需确认"),
            ("agent_needs_input", "需确认"),
            ("quota_auto_resume_stale", "需确认"),
            ("quota_auto_resume_disabled", "出错"),
            ("quota_auto_resume_fired", None),
        ):
            with self.subTest(notification_type=notification_type):
                result = self.event(
                    {
                        "hook_event_name": "Notification",
                        "session_id": notification_type,
                        "notification_type": notification_type,
                        "cwd": self.tmp,
                        "message": "Private question from Claude Code",
                    },
                    idle=999,
                )
                self.assertEqual(result.stdout, "")
                self.assertEqual(FeishuMock.received, [])
                if state is None:
                    self.assertEqual(self.queue(), [])
                    self.assertEqual(self.decisions()[-1][0], "ignored")
                else:
                    self.watch()
                    self.assertEqual(texts(), [f"[AI通知] {self.project} {state}"])
                    FeishuMock.received.clear()

    def test_optional_claude_intervention_hooks_keep_stdout_empty(self):
        self.prompt()
        for event_name in ("PermissionRequest", "Elicitation"):
            with self.subTest(event_name=event_name):
                payload = {"hook_event_name": event_name, "session_id": "s1", "cwd": self.tmp}
                self.assertEqual(self.event(payload).stdout, "")
                self.assertEqual([entry["state"] for entry in self.queue()], ["需确认"])
                payload["hook_event_name"] = "PostToolUseFailure"
                self.assertEqual(self.event(payload).stdout, "")
                self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])

    def test_claude_stop_with_background_tasks_keeps_turn_active(self):
        self.write_config(notify={"reply_reminders": [2400]})
        self.prompt()
        turn = self.session("s1")["turn"]
        payload = {
            "hook_event_name": "Stop",
            "session_id": "s1",
            "cwd": self.tmp,
            "last_assistant_message": "Private response",
            "background_tasks": [
                {"id": "task-001", "type": "shell", "status": "running", "command": "private"}
            ],
        }
        self.assertEqual(self.event(payload, idle=999).stdout, "")
        self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])
        self.assertEqual(self.session("s1")["turn"], turn)
        self.assertIn(("suppressed", "background_tasks"), self.decisions())
        payload["background_tasks"] = []
        self.assertEqual(self.event(payload, idle=999).stdout, "")
        self.assertIsNone(self.session("s1")["turn"])
        self.assertEqual(sorted(entry["kind"] for entry in self.queue()), ["completion", "reminder"])

    # --- Codex CLI hooks ---

    def codex(self, name, sid="thr_123", **fields):
        payload = {"hook_event_name": name, "session_id": sid, "cwd": self.tmp, **fields}
        result = self.event(payload, tool="codex")
        self.assertEqual(result.stdout, "")

    def test_codex_approval_and_input_hooks(self):
        self.write_config(notify={"intervention_cooldown": 0})
        self.codex("UserPromptSubmit", prompt="Make a change", turn_id="t1")
        self.codex("PreToolUse", turn_id="t1", tool_name="Bash", tool_input={"command": "private"})
        self.assertEqual(self.queue(), [])
        for name, tool_name, tool_input in (
            ("PreToolUse", "request_user_input", {"questions": [{"question": "Private question"}]}),
            ("PermissionRequest", "Bash", {"command": "private", "description": "Private reason"}),
        ):
            with self.subTest(name=name):
                self.codex(name, turn_id="t1", tool_name=tool_name, tool_input=tool_input)
                self.assertEqual([entry["state"] for entry in self.queue()], ["需确认"])
                self.assertEqual(FeishuMock.received, [])
                self.watch()
                self.assertEqual(texts(), [f"[AI通知] {self.project} 需确认"])
                FeishuMock.received.clear()
        self.codex("PreToolUse", turn_id="t1", tool_name="request_user_input")
        self.codex("PostToolUse", turn_id="t1", tool_name="request_user_input")
        self.assertEqual(self.queue(), [])

    def test_codex_interrupt_records_input_and_clears_active_turn(self):
        self.codex("UserPromptSubmit", sid="other", prompt="Finish work")
        self.codex("Stop", sid="other", turn_id="t-other")
        self.codex("UserPromptSubmit", turn_id="t1", prompt="Start work")
        self.codex("PreToolUse", turn_id="t1", tool_name="request_user_input")
        previous_input = self.last_human_input()
        self.codex("Interrupt", turn_id="t1", permission_mode="default")
        after = self.session("thr_123")
        self.assertGreater(self.last_human_input(), previous_input)
        self.assertEqual(after["last_input_at"], self.last_human_input())
        self.assertIsNone(after["turn"])
        self.assertIn("interrupted", [decision for decision, _ in self.decisions()])
        self.codex("PreToolUse", turn_id="t1", tool_name="request_user_input")
        self.codex("Stop", turn_id="t1")
        self.assertEqual([(e["session_id"], e["kind"]) for e in self.queue()], [("other", "completion")])
        self.assertEqual(FeishuMock.received, [])

    def test_codex_session_end_closes_session_and_cancels_pending_entries(self):
        self.codex("UserPromptSubmit", prompt="Do work")
        self.codex("Stop", turn_id="t1")
        self.codex("PermissionRequest", tool_name="Bash", turn_id="t1")
        self.assertEqual(sorted(e["kind"] for e in self.queue()), ["completion", "intervention"])
        self.codex("SessionEnd", reason="other")
        self.assertGreater(self.session("thr_123")["closed_at"], 0)
        self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])

    # --- Antigravity hooks ---

    def agy(self, name, sid="agy-conversation", tool=None, hint=None, **fields):
        payload = {
            "conversationId": sid,
            "workspacePaths": [self.tmp],
            "transcriptPath": os.path.join(self.tmp, "transcript_full.jsonl"),
            "modelName": "gemini-4-hydrogen-high",
            "lastUserInput": "Run the private task",
            **fields,
        }
        if name is not None:
            payload["hookEventName"] = name
        return json.loads(self.event(payload, tool=tool, hint=hint).stdout)

    def test_antigravity_invocation_tool_and_stop_lifecycle(self):
        self.write_config(notify={"reply_reminders": [2400]})
        sid = "agy-conversation"
        self.assertEqual(self.agy("SessionStart"), {})
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.agy("PreInvocation", invocationNum=0, initialNumSteps=1), {})
        started = self.session(sid)
        self.assertEqual(started["turn"]["cwd"], self.tmp)
        self.assertEqual(
            self.agy("PreToolUse", toolCall={"name": "run_command", "args": {"command": "private"}}),
            {"decision": "allow"},
        )
        self.assertEqual(self.queue(), [])
        self.assertEqual(
            self.agy("PreToolUse", toolCall={"name": "ask_question", "args": {"questions": []}}),
            {"decision": "allow"},
        )
        self.assertEqual(self.agy("PostInvocation", invocationNum=0), {})
        self.assertEqual([e["state"] for e in self.queue()], ["需确认"])
        previous_input = self.last_human_input()
        self.assertEqual(self.agy(None, invocationNum=1), {})
        continued = self.session(sid)
        self.assertEqual(continued["turn"], started["turn"])
        self.assertEqual(continued["last_input_at"], started["last_input_at"])
        self.assertEqual(self.last_human_input(), previous_input)
        self.assertGreater(continued["last_activity_at"], started["last_activity_at"])
        self.assertEqual(self.queue(), [])
        self.assertEqual(
            self.agy(None, toolCall={"name": "ask_permission", "args": {}}),
            {"decision": "allow"},
        )
        self.assertEqual([e["state"] for e in self.queue()], ["需确认"])
        self.assertEqual(self.agy(None, toolCall={"name": "write_file", "args": {}}, error=""), {})
        self.assertGreater(self.session(sid)["last_activity_at"], continued["last_activity_at"])
        self.assertEqual(self.queue(), [])

        self.assertEqual(
            self.agy(None, fullyIdle=False, terminationReason="NO_TOOL_CALL"),
            {"decision": "stop"},
        )
        self.assertIn(("suppressed", "background_tasks"), self.decisions())
        self.assertEqual(self.session(sid)["turn"], continued["turn"])
        self.assertEqual(self.queue(), [])
        self.assertEqual(
            self.agy("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"),
            {"decision": "stop"},
        )
        self.assertIsNone(self.session(sid)["turn"])
        self.assertEqual([e["kind"] for e in self.queue()], ["completion"])
        self.assertEqual(FeishuMock.received, [])
        self.watch()
        self.assertEqual(texts(), [f"[AI通知] {self.project} 完成"])

    def test_antigravity_nonzero_first_invocation_can_start_explicit_notify_turn(self):
        self.write_config(notify={"min_elapsed": 3600})
        self.assertEqual(
            self.agy("PreInvocation", tool="agy", invocationNum=2, lastUserInput="Notify me when done"),
            {},
        )
        self.assertEqual(
            self.agy("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"),
            {"decision": "stop"},
        )
        self.assertEqual(texts(), [f"[AI通知] {self.project} 完成"])
        self.assertEqual(self.queue(), [])

    def test_antigravity_user_canceled_clears_turn_and_intervention(self):
        self.agy("PreInvocation", invocationNum=0, lastUserInput="Notify me when done")
        self.agy("PreToolUse", toolCall={"name": "ask_question"})
        previous_input = self.last_human_input()
        self.assertEqual(
            self.agy("Stop", fullyIdle=True, terminationReason="USER_CANCELED", error="User canceled"),
            {"decision": "stop"},
        )
        after = self.session("agy-conversation")
        self.assertIsNone(after["turn"])
        self.assertGreater(self.last_human_input(), previous_input)
        self.assertEqual(after["last_input_at"], self.last_human_input())
        self.assertIn("user_canceled", [reason for _, reason in self.decisions()])
        self.assertEqual(self.queue(), [])
        self.assertEqual(FeishuMock.received, [])

    def test_antigravity_stop_error_supersedes_pending_confirmation(self):
        for reason, error in (("ERROR", ""), ("NO_TOOL_CALL", "Private error details")):
            with self.subTest(reason=reason):
                self.agy("PreInvocation", sid=reason, invocationNum=0)
                self.agy("PreToolUse", sid=reason, toolCall={"name": "ask_question"})
                self.assertEqual(
                    self.agy("Stop", sid=reason, fullyIdle=True, terminationReason=reason, error=error),
                    {"decision": "stop"},
                )
                self.assertIsNone(self.session(reason)["turn"])
                self.assertEqual([e["state"] for e in self.queue()], ["出错"])
                self.assertEqual(FeishuMock.received, [])
                self.watch()
                self.assertEqual(texts(), [f"[AI通知] {self.project} 出错"])
                FeishuMock.received.clear()

    def test_antigravity_pre_tool_use_fails_open(self):
        with self.subTest(case="malformed stdin"):
            result = self.run_cmd(["event", "antigravity", "PreToolUse"], stdin="{broken")
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(json.loads(result.stdout), {"decision": "allow"})
        with self.subTest(case="missing event field"):
            self.assertEqual(self.agy(None, tool="agy", hint="PreToolUse"), {"decision": "allow"})
        with self.subTest(case="missing config"):
            os.unlink(self.config_path)
            self.assertEqual(
                self.agy("PreToolUse", toolCall={"name": "ask_question"}),
                {"decision": "allow"},
            )
        with self.subTest(case="state write fails"):
            self.write_config()
            self.state = os.path.join(self.tmp, "state-file")
            with open(self.state, "w", encoding="utf-8") as f:
                f.write("state path is a regular file")
            self.assertEqual(
                self.agy("PreToolUse", toolCall={"name": "ask_question"}),
                {"decision": "allow"},
            )
        self.assertEqual(FeishuMock.received, [])

    # --- Installation ---

    def install_snippets(self, *args):
        result = self.run_cmd(["install", *args])
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("/hooks", result.stdout)
        decoder = json.JSONDecoder()
        snippets = [
            decoder.raw_decode(result.stdout, offset.start())[0]
            for offset in re.finditer(r"(?m)^\{", result.stdout)
        ]
        self.assertEqual(len(snippets), 3)
        return snippets

    def test_install_generates_three_hook_configs(self):
        claude, codex, agy = self.install_snippets()
        self.assertEqual(
            set(claude["hooks"]),
            {
                "UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Notification",
                "StopFailure", "Stop", "SessionEnd",
            },
        )
        self.assertIs(claude["hooks"]["Stop"][0]["hooks"][0]["async"], True)
        self.assertEqual(claude["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 5)

        self.assertEqual(
            set(codex["hooks"]),
            {
                "UserPromptSubmit", "PreToolUse", "PermissionRequest", "PostToolUse",
                "Interrupt", "Stop", "SessionEnd",
            },
        )
        self.assertEqual(codex["hooks"]["PreToolUse"][0]["matcher"], "request_user_input")
        self.assertEqual(codex["hooks"]["PermissionRequest"][0]["hooks"][0]["timeout"], 5)
        self.assertEqual(codex["hooks"]["Stop"][0]["hooks"][0]["timeout"], 10)
        for name in ("SessionEnd", "Interrupt"):
            self.assertLessEqual(codex["hooks"][name][0]["hooks"][0]["timeout"], 3)
        for name in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
            self.assertIs(codex["hooks"][name][0]["hooks"][0]["async"], True)

        for agent, snippet in (("claude", claude), ("codex", codex)):
            for groups in snippet["hooks"].values():
                self.assertEqual(shlex.split(groups[0]["hooks"][0]["command"]), [SCRIPT, "event", agent])
        group = agy["llm-notify"]
        self.assertIs(group["enabled"], True)
        for name in ("PreInvocation", "Stop"):
            self.assertEqual(
                shlex.split(group[name][0]["command"]), [SCRIPT, "event", "antigravity", name]
            )
        for name, matcher in (("PreToolUse", "ask_question|ask_permission"), ("PostToolUse", "*")):
            handler_group = group[name][0]
            self.assertEqual(handler_group["matcher"], matcher)
            self.assertEqual(
                shlex.split(handler_group["hooks"][0]["command"]), [SCRIPT, "event", "antigravity", name]
            )

    def test_install_quotes_custom_script_path(self):
        script = os.path.join(self.tmp, "my 'notification script'")
        claude, codex, agy = self.install_snippets("--script", script)
        for name, hook in (
            ("claude", claude["hooks"]["Stop"][0]["hooks"][0]),
            ("codex", codex["hooks"]["Stop"][0]["hooks"][0]),
            ("antigravity", agy["llm-notify"]["Stop"][0]),
        ):
            with self.subTest(name=name):
                self.assertEqual(shlex.split(hook["command"])[0], script)


if __name__ == "__main__":
    unittest.main(verbosity=2)
