"""Local input signals and Claude process identity."""

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, Optional, Tuple

from .state import PRESENCE_PATH, STATE_DIR, now_ts, read_json, write_json_atomic

WIN_IDLE_CACHE = os.path.join(STATE_DIR, "win_idle.json")
WIN_IDLE_CACHE_TTL = 15
WIN_IDLE_PS = (
    "Add-Type 'using System;using System.Runtime.InteropServices;"
    "public class LNIdle{"
    "[DllImport(\"user32.dll\")]public static extern bool GetLastInputInfo(ref LNLast l);"
    "[StructLayout(LayoutKind.Sequential)]public struct LNLast{public uint cbSize;public uint dwTime;}"
    "public static uint Get(){LNLast l=new LNLast();"
    "l.cbSize=(uint)Marshal.SizeOf(typeof(LNLast));"
    "if(!GetLastInputInfo(ref l)){throw new InvalidOperationException();}"
    "return ((uint)Environment.TickCount-l.dwTime)/1000u;}}'"
    ";[LNIdle]::Get()"
)
MACOS_LOCK_RE = re.compile(r'"IOConsoleLocked"\s*=\s*(Yes|No)\b')
MACOS_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)\b')
PS_PARENT_RE = re.compile(r"^\s*(\d+)\s+(\S+\s+\S+\s+\d+\s+\S+\s+\d+)\s+(.+?)\s*$")


@dataclass
class PresenceReading:
    idle: float
    sources: Dict[str, float]
    locked: Optional[bool] = None


def _probe(command, timeout, env=None) -> Optional[str]:
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, errors="replace", timeout=timeout, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


@lru_cache(maxsize=1)
def is_wsl() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open("/proc/version", encoding="utf-8", errors="replace") as version:
            return "microsoft" in version.read().lower()
    except OSError:
        return False


def platform_label() -> str:
    if sys.platform == "darwin":
        return "macOS"
    if is_wsl():
        return "WSL2"
    if sys.platform.startswith("linux"):
        return "Linux"
    return sys.platform


def input_last_active() -> float:
    data = read_json(PRESENCE_PATH, {}) or {}
    try:
        return float(data.get("global_last_human_input_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def record_human_input(ts: float) -> None:
    write_json_atomic(PRESENCE_PATH, {"global_last_human_input_at": ts})


def tty_last_active() -> float:
    latest = 0.0
    try:
        names = os.listdir("/dev/pts")
    except OSError:
        return latest
    for name in names:
        if not name.isdigit():
            continue
        try:
            atime = os.stat(os.path.join("/dev/pts", name)).st_atime
        except OSError:
            continue
        latest = max(latest, atime)
    return latest


def windows_last_active() -> float:
    now = now_ts()
    cache = read_json(WIN_IDLE_CACHE, {}) or {}
    checked = float(cache.get("checked_at") or 0)
    if now - checked < WIN_IDLE_CACHE_TTL:
        idle = cache.get("idle_seconds")
        return checked - float(idle) if idle is not None else 0.0

    exe = shutil.which("powershell.exe")
    output = _probe([exe, "-NoProfile", "-NonInteractive", "-Command", WIN_IDLE_PS], 3) if exe else None
    try:
        idle = int(output.strip()) if output is not None else None
    except ValueError:
        idle = None
    write_json_atomic(WIN_IDLE_CACHE, {"checked_at": now, "idle_seconds": idle})
    return now - idle if idle is not None else 0.0


def macos_screen_locked() -> Optional[bool]:
    output = _probe(["ioreg", "-n", "Root", "-d", "1"], 1)
    match = MACOS_LOCK_RE.search(output or "")
    return match.group(1) == "Yes" if match else None


def macos_last_active() -> float:
    now = now_ts()
    output = _probe(["ioreg", "-c", "IOHIDSystem"], 1)
    match = MACOS_IDLE_RE.search(output or "")
    return now - int(match.group(1)) / 1_000_000_000 if match else 0.0


def read_presence(config: dict) -> PresenceReading:
    """Read activity timestamps (zero when unavailable) and the effective idle time."""
    sources = {"input": input_last_active()}
    fake = os.environ.get("LLM_NOTIFY_FAKE_IDLE")
    if fake is not None:
        return PresenceReading(float(fake), sources)

    system_input = config["presence"]["system_input"]
    locked = None
    if sys.platform == "darwin" and system_input:
        locked = macos_screen_locked()
        if locked:
            # Locking the screen itself registers as recent input.
            return PresenceReading(float("inf"), sources, locked)
        sources["macos"] = macos_last_active()
    elif sys.platform.startswith("linux"):
        sources["tty"] = tty_last_active()
        if system_input and is_wsl():
            sources["windows"] = windows_last_active()

    last = max(sources.values())
    idle = max(0.0, now_ts() - last) if last > 0 else float("inf")
    return PresenceReading(idle, sources, locked)


def is_away(config: dict) -> bool:
    return read_presence(config).idle >= config["presence"]["away_threshold"]


def _linux_proc_available() -> bool:
    return sys.platform.startswith("linux") and os.path.isfile("/proc/self/stat")


def _proc_stat_fields(pid: int) -> list:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as stat:
        # comm can contain spaces and parentheses. The last ')' ends that field.
        return stat.read().rpartition(")")[2].split()


def _ps(pid: int, columns: str) -> Optional[str]:
    # Keep weekday and month names consistent across hooks and watcher processes.
    return _probe(["ps", "-o", columns, "-p", str(pid)], 1, dict(os.environ, LC_ALL="C"))


def process_start_identity(pid: int) -> Optional[str]:
    """Return the native start time for a live PID, or None when it is gone."""
    if _linux_proc_available():
        try:
            return _proc_stat_fields(pid)[19]
        except (OSError, IndexError):
            return None
    return (_ps(pid, "lstart=") or "").strip() or None


def find_agent_pid() -> Optional[Tuple[int, str]]:
    """Find the Claude process above the hook and record its process start time."""
    pid = os.getppid()
    use_proc = _linux_proc_available()
    for _ in range(10):
        if pid <= 1:
            return None
        if use_proc:
            try:
                fields = _proc_stat_fields(pid)
                with open(f"/proc/{pid}/cmdline", "rb") as command:
                    name = command.read().split(b"\0", 1)[0].decode("utf-8", "replace")
                parent, start = int(fields[1]), fields[19]
            except (OSError, IndexError, ValueError):
                return None
        else:
            match = PS_PARENT_RE.match(_ps(pid, "ppid=,lstart=,comm=") or "")
            if not match:
                return None
            ppid, start, name = match.groups()
            parent = int(ppid)
        if os.path.basename(name) == "claude":
            return pid, start
        pid = parent
    return None


def agent_alive(session: dict) -> bool:
    pid = session.get("agent_pid")
    if not pid:
        return True  # Rely on SessionEnd when the hook could not find its Claude process.
    start = process_start_identity(pid)
    return start is not None and start == session.get("agent_pid_start")
