# llm-notify Roadmap

![llm-notify banner](./assets/llm-notify-banner.svg)

## Current Design

`llm-notify` sends presence-gated one-line alerts from Claude Code, Codex CLI, and Google Antigravity to a Feishu custom webhook. Routine alerts wait until the user is away, and a completion that the user had time to see is discarded.

Hooks provide session events. Each message contains the configured keyword and one or more items consisting of the directory basename and a state word (`完成`, `需确认`, `出错`, or `N分钟未回复`). A singleton watcher drains the queue and exits. Future Claude Code reply reminders keep it running until they fire, expire, or are cancelled.

### Presence Gate

The watcher combines the timestamp of the last human input with `/dev/pts` access times on Linux and WSL2, `GetLastInputInfo` under WSL2, or `HIDIdleTime` on macOS. An unavailable signal drops out. A macOS screen lock detected through `IOConsoleLocked` makes the user immediately away. Otherwise, the most recent activity must be at least `presence.away_threshold` seconds old (120 by default). The macOS and Windows probes are controlled by `presence.system_input`.

### Decision Table

| Client | Event or condition | Behavior |
|:-------|:-------------------|:---------|
| All | New user prompt | Record input, cancel pending entries for the session, and start a turn |
| All | Tool activity after an intervention | Refresh session activity and cancel stale interventions |
| All | Normal Stop with an explicit notification request in the prompt | Send `完成` immediately |
| All | Normal Stop after at least `notify.min_elapsed` seconds | Queue `完成` |
| All | Short normal Stop | Skip the completion alert |
| Claude Code | Stop with in-flight `background_tasks` | Keep the current turn active |
| Claude Code | Permission, elicitation, agent input, or stale quota recovery notification | Queue `需确认` |
| Claude Code | `quota_auto_resume_disabled` notification or `StopFailure` | Queue `出错` |
| Claude Code | Normal Stop or an intervention | Schedule the Claude Code reply reminders |
| Claude Code and Codex CLI | `SessionEnd` | Close the session and cancel its queued entries |
| Codex CLI | `PermissionRequest` or `PreToolUse` for `request_user_input` | Queue `需确认` |
| Codex CLI | `Interrupt` | Record input, clear the turn, and cancel pending alerts |
| Antigravity | Later `PreInvocation` with an active turn | Refresh activity and clear stale interventions while keeping the turn start time |
| Antigravity | `PreToolUse` for `ask_question` or `ask_permission` | Queue `需确认` and always respond with `{"decision": "allow"}` |
| Antigravity | Stop with `fullyIdle: false` | Keep the current turn active |
| Antigravity | Final Stop after user cancellation | Record input, clear the turn, and cancel pending alerts |
| Antigravity | Final Stop with an error | Clear the turn and queue `出错` |

`llm-notify install` generates the appropriate JSON for each client. Claude Code uses `~/.claude/settings.json`. Codex CLI uses `~/.codex/hooks.json` and requires reviewing and trusting hooks through `/hooks`. Antigravity uses a named group in `~/.gemini/config/hooks.json` or `.agents/hooks.json`. Its tool events use matcher groups, and its invocation and stop events use flat handler arrays.

### Delivery

Hooks record activity and queue alerts, with an immediate send on normal Stop when the prompt explicitly asked to be notified. While the user is present, the watcher drops completions older than `notify.seen_grace`. When the user is away, the watcher coalesces alerts using `notify.debounce` and sends the pending entries in one line with identical items collapsed.

### Reply Reminders (cache expiry)

Only Claude Code schedules reply reminders. When it stops or waits for input,
llm-notify schedules one reminder per `notify.reply_reminders` tier (25, 35,
45, and 55 minutes by default) so the user can reply before the
`notify.cache_ttl` window closes (3600 seconds by default).

A reminder is cancelled if, before it fires, the session sees a new prompt or
tool activity, a `SessionEnd` hook marks it closed, or the Claude process
recorded at prompt time is gone. The process check walks the ancestors with
`ps` on macOS or `/proc/<pid>` on Linux and WSL2. It compares the PID and start
time to detect PID reuse and handles process exits that skip `SessionEnd`. When
the process cannot be identified at prompt time, reminder eligibility depends
on session activity and closure.

Due reminders bypass the presence gate. The watcher records the last sent
reminder timestamp in the session so it can discard an entry already recorded
as sent.

### Duplicate Suppression

- A new prompt in a session cancels its queued entries; tool activity cancels queued interventions.
- Session state records the start time of the last turn whose completion was sent so the watcher can discard a stale completion entry.
- A send timeout counts as delivered because the webhook may already have received it. Connection errors can be retried.
- Entries expire unsent after `notify.queue_ttl`.

Every decision is appended to `state/log.jsonl`, and `llm-notify status` shows presence readings, the queue, the watcher state, and recent decisions.

### Project Structure

The executable root launcher delegates to the `llm_notify/` package. `cli.py` implements the public commands, `adapters.py` handles the hook protocols, and `engine.py` applies events to local state. `watcher.py` checks queued entries and coordinates delivery, `presence.py` handles platform probes, and `config.py`, `state.py`, and `feishu.py` handle configuration, persistence, and the webhook. The package uses Python 3.8 or newer and the standard library.

## Not Planned

- Message bodies, task summaries, or any session content in messages.
- Feishu interactive cards: the push preview only shows title text, which the single line already fills.
- Transcript or JSONL parsing.
- Remote terminal or streaming output.
- Web dashboard, account system, summary API.
- Long-running daemon.
