"""Command-line interface for llm-notify."""

import argparse
import json
import os
import shlex
import sys
import time
from http.client import HTTPException

from .adapters import adapt_event, detect_tool, event_name, hook_response
from .config import CONFIG_PATH, default_config, load_config
from .engine import handle_event
from .feishu import project_label, send_feishu
from .presence import platform_label, read_presence
from .state import LOG_PATH, now_ts, queue_entries, write_json_atomic
from .watcher import cmd_watch, watcher_running


def show_presence(config):
    platform = platform_label()
    reading = read_presence(config)
    threshold = config["presence"]["away_threshold"]
    print(f"  平台: {platform} (system_input={config['presence']['system_input']})")
    for name, timestamp in reading.sources.items():
        age = f"{max(0, now_ts() - timestamp):.0f}s 前" if timestamp > 0 else "无信号"
        print(f"  {name:8s} 最近活动: {age}")
    if platform == "macOS" and reading.locked is not None:
        print(f"  macos    屏幕: {'已锁定' if reading.locked else '未锁定'}")
    idle = "inf" if reading.idle == float("inf") else f"{reading.idle:.0f}s"
    verdict = "离开" if reading.idle >= threshold else "在场"
    fake = " [FAKE_IDLE]" if "LLM_NOTIFY_FAKE_IDLE" in os.environ else ""
    print(f"  判定: {verdict} (idle={idle}, away_threshold={threshold}s){fake}")


def cmd_init():
    config = default_config()
    print(f"llm-notify 初始化 ({platform_label()})")
    print("在飞书群设置中添加自定义机器人，复制 Webhook URL 和签名密钥。")
    webhook = input("Webhook URL: ").strip()
    if not webhook:
        print("Webhook URL 不能为空", file=sys.stderr)
        return 1
    secret = input("签名密钥 Secret（无则回车跳过）: ").strip()
    keyword = input(f"关键词 [{config['keyword']}]: ").strip() or config["keyword"]
    default_away = config["presence"]["away_threshold"]
    away_raw = input(f"离开阈值，秒 [{default_away}]: ").strip()
    away_threshold = int(away_raw) if away_raw.isdigit() else default_away

    default_minutes = ",".join(str(offset // 60) for offset in config["notify"]["reply_reminders"])
    reminders = input(
        f"未回复提醒分钟数，逗号分隔，输入 none 关闭 [{default_minutes}]: "
    ).strip()
    if reminders.lower() == "none":
        config["notify"]["reply_reminders"] = []
    elif reminders:
        try:
            minutes = [int(value.strip()) for value in reminders.split(",")]
        except ValueError:
            minutes = []
        cache_minutes = config["notify"]["cache_ttl"] // 60
        if (
            not minutes
            or minutes != sorted(set(minutes))
            or any(value <= 0 or value >= cache_minutes for value in minutes)
        ):
            print(
                f"未回复提醒必须是小于 {cache_minutes} 的递增正整数，使用逗号分隔。输入 none 可关闭。",
                file=sys.stderr,
            )
            return 1
        config["notify"]["reply_reminders"] = [value * 60 for value in minutes]

    config.update(webhook=webhook, keyword=keyword, secret=secret)
    config["presence"]["away_threshold"] = away_threshold
    write_json_atomic(CONFIG_PATH, config)
    print(f"\n配置已写入: {CONFIG_PATH}")
    print("\n== presence 自检 ==")
    show_presence(config)
    print("\n运行 llm-notify test 检查飞书连通性。")
    return 0


def cmd_test():
    config = load_config()
    if not config["webhook"]:
        print("请先运行 llm-notify init 配置 webhook。", file=sys.stderr)
        return 1
    try:
        delivered = send_feishu(config, f"{project_label(os.getcwd())} 完成")
    except (OSError, ValueError, HTTPException) as exc:
        print(f"发送失败 ({type(exc).__name__})", file=sys.stderr)
        return 1
    if not delivered:
        print("飞书返回错误，请检查 webhook 和 secret 配置。", file=sys.stderr)
        return 1
    print("测试通知已发送，请检查飞书群。")
    return 0


def hook_handler(script_path, tool, timeout, *, background=False, event=None):
    args = [script_path, "event", tool]
    if event is not None:
        args.append(event)
    handler = {"type": "command", "command": shlex.join(args), "timeout": timeout}
    if background:
        handler["async"] = True
    return handler


def cmd_install(script_path):
    claude = {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [hook_handler(script_path, "claude", 3)]}],
            "PostToolUse": [{"hooks": [hook_handler(script_path, "claude", 3)]}],
            "PostToolUseFailure": [{"hooks": [hook_handler(script_path, "claude", 3)]}],
            "Notification": [{"hooks": [hook_handler(script_path, "claude", 5)]}],
            "StopFailure": [{"hooks": [hook_handler(script_path, "claude", 5)]}],
            "Stop": [{"hooks": [hook_handler(script_path, "claude", 10, background=True)]}],
            "SessionEnd": [{"hooks": [hook_handler(script_path, "claude", 5)]}],
        }
    }
    codex = {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [hook_handler(script_path, "codex", 3, background=True)]}],
            "PreToolUse": [{
                "matcher": "request_user_input",
                "hooks": [hook_handler(script_path, "codex", 3, background=True)],
            }],
            "PermissionRequest": [{"hooks": [hook_handler(script_path, "codex", 5)]}],
            "PostToolUse": [{"hooks": [hook_handler(script_path, "codex", 3, background=True)]}],
            "Interrupt": [{"hooks": [hook_handler(script_path, "codex", 3)]}],
            "Stop": [{"hooks": [hook_handler(script_path, "codex", 10, background=True)]}],
            "SessionEnd": [{"hooks": [hook_handler(script_path, "codex", 3)]}],
        }
    }
    antigravity = {
        "llm-notify": {
            "enabled": True,
            "PreInvocation": [hook_handler(script_path, "antigravity", 5, event="PreInvocation")],
            "PreToolUse": [{
                "matcher": "ask_question|ask_permission",
                "hooks": [hook_handler(script_path, "antigravity", 5, event="PreToolUse")],
            }],
            "PostToolUse": [{
                "matcher": "*",
                "hooks": [hook_handler(script_path, "antigravity", 5, event="PostToolUse")],
            }],
            "Stop": [hook_handler(script_path, "antigravity", 15, event="Stop")],
        }
    }
    for title, snippet in (
        ("Claude Code (~/.claude/settings.json)", claude),
        ("Codex CLI (~/.codex/hooks.json)", codex),
        ("Antigravity (~/.gemini/config/hooks.json 或 .agents/hooks.json)", antigravity),
    ):
        print(title)
        print(json.dumps(snippet, ensure_ascii=False, indent=2))
        print()
    print("在 Codex CLI 中运行 /hooks，检查并信任新加入的 hooks。")


def cmd_status():
    config = load_config()
    print("== presence ==")
    show_presence(config)

    print("\n== queue ==")
    entries = queue_entries()
    if not entries:
        print("  (空)")
    now = now_ts()
    for entry in entries:
        age = now - entry["created_at"]
        remaining = max(0, entry["expires_at"] - now)
        line = (
            f"  {entry['kind']:12s} {entry['project']:20s} {entry['state']:6s} "
            f"等待 {age:5.0f}s，TTL 剩 {remaining:5.0f}s"
        )
        if "fire_at" in entry:
            line += f"，距触发 {max(0, entry['fire_at'] - now):5.0f}s"
        print(line)

    print(f"\n== watcher ==\n  {'运行中' if watcher_running() else '未运行'}")
    print("\n== 最近决策 ==")
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as stream:
            lines = stream.readlines()[-10:]
    except FileNotFoundError:
        lines = []
    if not lines:
        print("  (无记录)")
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(record.pop("ts", 0)))
        decision = record.pop("decision", "?")
        print(f"  {stamp} {decision:10s} {json.dumps(record, ensure_ascii=False)}")


def cmd_event(arg_tool, event_hint, script_path):
    # An explicit Antigravity event hint provides the response even when
    # stdin cannot be decoded. Resolve it before touching config or state.
    tool = detect_tool({}, arg_tool)
    event = event_name({}, tool, event_hint)
    response = hook_response(tool, event)
    try:
        raw = sys.stdin.read()
        info = json.loads(raw) if raw.strip() else {}
        if not isinstance(info, dict):
            raise ValueError("Hook input must be a JSON object")
        tool = detect_tool(info, arg_tool)
        event = event_name(info, tool, event_hint)
        response = hook_response(tool, event)
        handle_event(adapt_event(info, tool, event), script_path)
    except Exception as exc:
        print(f"llm-notify: event failed ({type(exc).__name__})", file=sys.stderr)
    finally:
        if response is not None:
            print(json.dumps(response))


def main(script_path):
    parser = argparse.ArgumentParser(prog="llm-notify")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "test", "status", "watch"):
        commands.add_parser(command)
    install = commands.add_parser("install")
    install.add_argument("--script", help="path to the llm-notify launcher")
    event = commands.add_parser("event")
    event.add_argument("tool", nargs="?")
    event.add_argument("event_hint", nargs="?")
    args = parser.parse_args()

    if args.command == "event":
        cmd_event(args.tool, args.event_hint, script_path)
        return 0
    try:
        if args.command == "install":
            path = os.path.abspath(os.path.expanduser(args.script)) if args.script else script_path
            cmd_install(path)
        elif args.command == "watch":
            cmd_watch()
        elif args.command == "status":
            cmd_status()
        elif args.command == "init":
            return cmd_init()
        elif args.command == "test":
            return cmd_test()
    except (OSError, ValueError, EOFError) as exc:
        print(f"llm-notify: {exc}", file=sys.stderr)
        return 1
    return 0
