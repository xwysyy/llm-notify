import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from llm_notify import presence

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {"presence": {"system_input": True, "away_threshold": 120}}


class PresenceTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("LLM_NOTIFY_FAKE_IDLE", None)

    def test_macos_hid_nanoseconds_and_latest_activity(self):
        with mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.object(presence, "input_last_active", return_value=800), \
             mock.patch.object(presence, "now_ts", return_value=1000), \
             mock.patch.object(presence, "_probe", side_effect=[
                 '  | "IOConsoleLocked" = No\n',
                 '  | "HIDIdleTime" = 3500000000\n',
             ]) as probe:
            reading = presence.read_presence(CONFIG)
        self.assertEqual(reading.sources, {"input": 800, "macos": 996.5})
        self.assertEqual(reading.idle, 3.5)
        self.assertIs(reading.locked, False)
        self.assertEqual(probe.call_args_list, [
            mock.call(["ioreg", "-n", "Root", "-d", "1"], 1),
            mock.call(["ioreg", "-c", "IOHIDSystem"], 1),
        ])

    def test_macos_lock_overrides_recent_input_and_skips_hid(self):
        with mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.object(presence, "now_ts", return_value=1000), \
             mock.patch.object(presence, "input_last_active", return_value=999), \
             mock.patch.object(presence, "_probe", return_value='"IOConsoleLocked" = Yes') as probe:
            reading = presence.read_presence(CONFIG)
        self.assertIs(reading.locked, True)
        self.assertEqual(reading.idle, float("inf"))
        probe.assert_called_once_with(["ioreg", "-n", "Root", "-d", "1"], 1)

    def test_disabled_system_input_keeps_hook_and_linux_tty_activity(self):
        config = {"presence": {"system_input": False, "away_threshold": 120}}
        with mock.patch.object(presence, "input_last_active", return_value=900), \
             mock.patch.object(presence, "now_ts", return_value=1000), \
             mock.patch.object(presence, "tty_last_active", return_value=990), \
             mock.patch.object(presence, "_probe") as probe:
            with mock.patch.object(sys, "platform", "darwin"):
                self.assertEqual(presence.read_presence(config).idle, 100)
            with mock.patch.object(sys, "platform", "linux"):
                reading = presence.read_presence(config)
                self.assertEqual(reading.sources, {"input": 900, "tty": 990})
                self.assertEqual(reading.idle, 10)
        probe.assert_not_called()

    def test_wsl_windows_activity_cache_preserves_original_timestamp(self):
        cache = {"checked_at": 900, "idle_seconds": 17}
        with mock.patch.object(sys, "platform", "linux"), \
             mock.patch.object(presence, "is_wsl", return_value=True), \
             mock.patch.object(presence, "input_last_active", return_value=100), \
             mock.patch.object(presence, "tty_last_active", return_value=300), \
             mock.patch.object(presence, "read_json", return_value=cache), \
             mock.patch.object(presence, "now_ts", return_value=914), \
             mock.patch.object(presence, "_probe") as probe:
            reading = presence.read_presence(CONFIG)
        self.assertEqual(reading.sources, {"input": 100, "tty": 300, "windows": 883})
        self.assertEqual(reading.idle, 31)
        probe.assert_not_called()

    def test_native_claude_ancestry_and_process_start_identity(self):
        # A symlink gives the real shell process the exact name the hook looks for.
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            claude = Path(directory) / "claude"
            claude.symlink_to("/bin/sh")
            child = (
                "import json, os; "
                "from llm_notify.presence import find_agent_pid, process_start_identity; "
                "parent = os.getppid(); "
                "print(json.dumps([parent, process_start_identity(parent), find_agent_pid()]))"
            )
            result = subprocess.run(
                [str(claude), "-c", '"$1" -c "$2"; exit $?', "claude", sys.executable, child],
                cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True, timeout=5,
            )
        parent, start, capture = json.loads(result.stdout)
        self.assertIsNotNone(start)
        self.assertEqual(capture, [parent, start])
        self.assertFalse(presence.agent_alive({"agent_pid": parent, "agent_pid_start": start}))

        pid = os.getpid()
        self.assertTrue(presence.agent_alive({
            "agent_pid": pid, "agent_pid_start": presence.process_start_identity(pid),
        }))
        self.assertFalse(presence.agent_alive({"agent_pid": pid, "agent_pid_start": "mismatch"}))

    def test_linux_proc_ancestry_uses_starttime_field(self):
        def proc_file(path, mode="r", **kwargs):
            if path == "/proc/42/stat":
                return io.StringIO(
                    "42 (claude (parent)) S 5 42 42 0 -1 4194304 "
                    "184 0 0 0 1 2 0 0 20 0 1 0 301415 100000 99"
                )
            if path == "/proc/42/cmdline":
                return io.BytesIO(b"/opt/bin/claude\0--print\0")
            raise FileNotFoundError(path)

        with mock.patch.object(presence, "_linux_proc_available", return_value=True), \
             mock.patch.object(os, "getppid", return_value=42), \
             mock.patch("builtins.open", side_effect=proc_file):
            self.assertEqual(presence.find_agent_pid(), (42, "301415"))
            self.assertTrue(presence.agent_alive({"agent_pid": 42, "agent_pid_start": "301415"}))
            self.assertFalse(presence.agent_alive({"agent_pid": 42, "agent_pid_start": "301416"}))
            self.assertFalse(presence.agent_alive({"agent_pid": 43, "agent_pid_start": "301415"}))


if __name__ == "__main__":
    unittest.main()
