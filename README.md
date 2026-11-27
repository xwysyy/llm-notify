<p align="center">
  <img src="./assets/llm-notify-banner.svg" alt="llm-notify banner" />
</p>

<p align="center">
  <h1 align="center">llm-notify</h1>
  <p align="center">
    <b>One-line Feishu alerts for Claude Code, Codex CLI, and Google Antigravity</b>
  </p>
  <p align="center">
    <a href="./README_CN.md">中文文档</a> &nbsp;|&nbsp; English
  </p>
</p>

---

`llm-notify` sends one-line Feishu alerts for Claude Code, Codex CLI, and Google Antigravity. A push preview shows the working directory name and whether the task finished, needs your input, or reported an error through a supported hook.

```text
[AI通知] llm-notify 完成
[AI通知] data-pipeline 需确认
[AI通知] proj-a 完成 · proj-b 出错
```

Routine alerts wait until you are away. If you stay at the machine long enough to see a completion, the watcher drops that alert.

Claude Code reply reminders go out even while you are present. They default to 25, 35, 45, and 55 minutes after the session stops or starts waiting for input, so you can reply before the model cache expires. The default cache lifetime is one hour, after which the model has to process the context again. Replying, closing the session, or exiting the Claude Code process cancels the reminders.

```text
[AI通知] llm-notify 25分钟未回复
```

## How It Works

The watcher uses the freshest available presence signal. You count as away after `presence.away_threshold` seconds of idle time (120 by default), and a detected macOS screen lock counts as away immediately, even if you just typed.

| Signal | Platform | Source |
|:------|:---------|:-------|
| `input` | macOS, Linux, WSL2 | Last human input recorded from hook events |
| `macos` | macOS | Screen lock from `IOConsoleLocked` and keyboard and mouse idle from `HIDIdleTime`, both via `ioreg` |
| `tty` | Linux, WSL2 | Terminal activity from `/dev/pts` access times |
| `windows` | WSL2 | Windows keyboard and mouse idle from PowerShell and `GetLastInputInfo`, cached for 15 seconds |

Hooks record activity and queue alerts. A new prompt clears pending alerts for that session, and tool activity clears stale intervention alerts. A finished turn queues `完成` if it ran for at least `notify.min_elapsed` seconds. If the prompt explicitly asks for a notification, for example with `notify me` or `完成后通知我`, the normal Stop hook sends it immediately. Each session has at most one pending intervention alert, with a cooldown after delivery.

A singleton watcher checks presence every 30 seconds and exits when the queue is empty. While you are present it drops completions after `notify.seen_grace` seconds. When you are away it waits for the `notify.debounce` coalescing window, then sends the pending alerts in one line. Each turn's completion is tracked across repeated events. A send timeout counts as delivered because the webhook may already have received it. Decisions go to `state/log.jsonl`, and `llm-notify status` shows the latest ten.

Before sending a Claude Code reply reminder, the watcher checks that the session has had no new activity and is still open. When a Claude process was identified at prompt time, the watcher also compares its process start time. This uses `ps` on macOS and `/proc` on Linux and WSL2, and catches processes that exit without a `SessionEnd` hook.

## Quick Start

### 1. Install

```bash
git clone https://github.com/xwysyy/llm-notify.git ~/.llm-notify
chmod +x ~/.llm-notify/llm-notify
```

### 2. Create a Feishu Webhook

Use the Feishu desktop app.

1. Create a group chat.
2. Open group settings, go to Bots, and add a custom bot.
3. Enable signature verification.
4. Copy the Webhook URL and Secret.

### 3. Initialize Config

```bash
~/.llm-notify/llm-notify init
```

The prompt asks for the webhook, secret, keyword, away threshold, and reply-reminder minutes, then prints a presence self-check so you can confirm the signals work on your machine. Reply-reminder minutes default to `25,35,45,55`; enter `none` to disable them.

### 4. Test Connectivity

```bash
~/.llm-notify/llm-notify test
```

### 5. Install Hooks

```bash
~/.llm-notify/llm-notify install
```

The command prints three JSON snippets using the absolute path of the launcher you ran. Use `install --script <path>` to point the generated hooks to a different launcher. Merge the snippet for your client into its hook configuration file.

## Configuration

Configuration lives beside the launcher by default. For the quick start above it is `~/.llm-notify/config.json`. A copyable starting point is available in [config.example.json](./config.example.json).

```json
{
  "webhook": "https://open.feishu.cn/open-apis/bot/.../xxxxxxxx",
  "secret": "your-secret",
  "keyword": "[AI通知]",
  "presence": {
    "away_threshold": 120,
    "system_input": true
  },
  "notify": {
    "min_elapsed": 45,
    "queue_ttl": 1800,
    "intervention_cooldown": 600,
    "debounce": 60,
    "seen_grace": 180,
    "cache_ttl": 3600,
    "reply_reminders": [1500, 2100, 2700, 3300]
  }
}
```

| Field | Description |
|:------|:------------|
| `webhook` | Feishu custom bot webhook URL |
| `secret` | Optional signing secret |
| `keyword` | Keyword prefix for Feishu keyword verification |
| `presence.away_threshold` | Seconds of keyboard/mouse silence before you count as away |
| `presence.system_input` | Enable macOS screen lock and HID idle, or Windows input idle under WSL2. Defaults to `true` |
| `notify.min_elapsed` | Minimum turn duration in seconds for a routine completion alert |
| `notify.queue_ttl` | Queued alerts expire unsent after this many seconds |
| `notify.intervention_cooldown` | Minimum seconds between intervention alerts per session |
| `notify.debounce` | Seconds to wait after the newest entry to coalesce nearby alerts before sending |
| `notify.seen_grace` | A completion you stayed present past this many seconds is dropped as already seen |
| `notify.cache_ttl` | Claude Code model cache lifetime in seconds. Unsent reply reminders expire after this interval |
| `notify.reply_reminders` | Reminder offsets in seconds after Claude Code stops or waits for input. Set to `[]` to disable |

## Hook Setup

### Claude Code

Merge the generated `hooks` entries into `~/.claude/settings.json`. The snippet calls `llm-notify event claude` for these events.

```text
UserPromptSubmit
PostToolUse
PostToolUseFailure
Notification
StopFailure
Stop
SessionEnd
```

`Notification` queues `需确认` for `permission_prompt`, `elicitation_dialog`, `elicitation_url_dialog`, `agent_needs_input`, and `quota_auto_resume_stale`. It queues `出错` for `quota_auto_resume_disabled`, as does `StopFailure`. Other notification types, including `idle_prompt`, are ignored. If you wire `PermissionRequest` or `Elicitation` separately, they also queue `需确认` and leave approval to Claude Code.

`Stop` runs asynchronously. If the payload reports work in `background_tasks`, the turn stays active until a later Stop. `SessionEnd` cancels pending entries when the session closes, for example on `/exit`, Ctrl+D, or `/clear`.

### Codex CLI

Merge the generated `hooks` entries into `~/.codex/hooks.json`, or `$CODEX_HOME/hooks.json` if you set `CODEX_HOME`. The snippet calls `llm-notify event codex` for these events.

```text
UserPromptSubmit
PreToolUse
PermissionRequest
PostToolUse
Interrupt
Stop
SessionEnd
```

`PreToolUse` alerts for `request_user_input`. `PermissionRequest` queues `需确认` and leaves the approval prompt to Codex. `Interrupt` records human input and cancels the current turn's alerts. `SessionEnd` clears all pending entries for the session.

Codex hooks are enabled by default. If you previously turned them off, enable them in `~/.codex/config.toml` with the following setting.

```toml
[features]
hooks = true
```

Run `/hooks` in Codex to review and trust the command hooks.

### Google Antigravity

Add the generated top-level `llm-notify` group to `~/.gemini/config/hooks.json` for global hooks or to `.agents/hooks.json` for a workspace. Keep the event name in each command, for example `llm-notify event antigravity PreToolUse`, so the handler can return Antigravity's allow response even if its input cannot be parsed. You can inspect the loaded configuration with `/hooks` in the Antigravity CLI.

| Event | Configuration shape | Behavior |
|:------|:--------------------|:---------|
| `PreInvocation` | Flat handler array | Starts the turn on the first invocation and refreshes activity on later invocations |
| `PreToolUse` | Matcher group for `ask_question\|ask_permission` | Queues `需确认` and allows the tool to proceed |
| `PostToolUse` | Matcher group for `*` | Refreshes activity and clears stale intervention alerts |
| `Stop` | Flat handler array | Keeps the turn active while `fullyIdle` is false, clears alerts on user cancellation, and queues `出错` on errors. Other final stops follow the routine completion policy |

## Message Format

Each item contains the session directory basename, a space, and one state. The states are `完成` for completion, `需确认` for input or approval, `出错` for an error, and `N分钟未回复` for a reply reminder. The configured keyword prefixes the message. Multiple items join into one line with `·`, and identical items appear once.

```text
[AI通知] llm-notify 完成
[AI通知] llm-notify 需确认
[AI通知] llm-notify 出错
[AI通知] llm-notify 25分钟未回复
[AI通知] llm-notify 完成 · data-pipeline 需确认
```

## Commands

| Command | Description |
|:--------|:------------|
| `init` | Create config interactively, with a presence self-check |
| `test` | Send a test alert with the current directory name and `完成` |
| `install [--script <path>]` | Print hook snippets for Claude Code, Codex CLI, and Antigravity |
| `status` | Show platform presence readings, detected macOS lock state, away verdict, queue, watcher state, and the latest ten decisions |
| `event [agent [event_name]]` | Read hook JSON from stdin. Antigravity accepts an event-name hint |
| `watch` | Internal singleton queue watcher, spawned automatically |

## Privacy

The only session data that ever leaves the machine is the directory basename and a state word. Messages contain no prompt text, no model replies, no command text, no output, no diff, no absolute paths, and no hostname. Presence detection reads timestamps and an idle counter, never input content.

## Troubleshooting

| Symptom | Check |
|:--------|:------|
| No alert arrived | Run `llm-notify status` and check the away verdict, queue contents, and recent decisions |
| Alert arrived later than expected | Check the remaining idle threshold and coalescing time. The watcher polls every 30 seconds |
| A completion never arrived | If you stayed at the machine past `notify.seen_grace` seconds, it was dropped as already seen (`cancelled/seen` in the log) |
| A short task finished without an alert | Routine completions require at least `notify.min_elapsed` seconds. An explicit notification request in the prompt can send sooner |
| Reminder arrived for a closed session | Confirm `SessionEnd` is configured. When a terminal exits without the hook, the watcher can cancel the reminder if it captured the Claude process at prompt time (`cancelled/session_gone` in the log) |
| Don't want reply reminders | Set `notify.reply_reminders` to `[]` |
| Codex hook missing | Run `/hooks` review/trust and confirm hooks are enabled |
| Antigravity hook missing | Check the named group in the global or workspace `hooks.json`. In the CLI, use `/hooks` to see whether it loaded |

## Development

The executable `llm-notify` launcher calls the standard-library package in `llm_notify/`. The package groups CLI commands in `cli.py`, hook parsing in `adapters.py`, event handling in `engine.py`, and queue delivery in `watcher.py`. Platform and process probes live in `presence.py`, with configuration, local state, and Feishu requests in `config.py`, `state.py`, and `feishu.py`.

```bash
python3 -m unittest discover -s tests -v
python3 tests/test_behavior.py
```

The behavior tests drive the script through `event` and `watch` against a local mock Feishu server. `LLM_NOTIFY_CONFIG` and `LLM_NOTIFY_STATE_DIR` redirect config and state. For deterministic runs, `LLM_NOTIFY_FAKE_IDLE` sets the input idle time in seconds, `LLM_NOTIFY_NO_SPAWN=1` disables watcher autostart, and `LLM_NOTIFY_POLL` sets the poll interval in seconds.

## Requirements

- Python 3.8 or newer on macOS, Linux, or WSL2. The Python standard library is sufficient.
- Network access to the Feishu webhook for delivery.

## License

[MIT](./LICENSE)
