<p align="center">
  <img src="./assets/llm-notify-banner.svg" alt="llm-notify banner" />
</p>

<p align="center">
  <h1 align="center">llm-notify</h1>
  <p align="center">
    <b>Claude Code、Codex CLI 和 Google Antigravity 的单行飞书提醒</b>
  </p>
  <p align="center">
    中文文档 &nbsp;|&nbsp; <a href="./README.md">English</a>
  </p>
</p>

---

`llm-notify` 为 Claude Code、Codex CLI 和 Google Antigravity 发送单行飞书提醒。手机推送预览就能看到工作目录名，以及 hook 报告的完成、待确认或出错状态。

```text
[AI通知] llm-notify 完成
[AI通知] data-pipeline 需确认
[AI通知] proj-a 完成 · proj-b 出错
```

普通提醒等你离开电脑后发送。如果任务完成后你还在电脑前停留了一段时间，watcher 会把这条提醒按已看过处理。

Claude Code 的未回复提醒到点就会发，你在电脑前也会收到。会话停下或开始等你确认后，默认在 25、35、45 和 55 分钟各提醒一次，方便你在模型缓存过期前回复。缓存默认按一小时计算，过期后模型需要重新处理上下文。回复、关闭会话或退出 Claude Code 进程都会取消这些提醒。

```text
[AI通知] llm-notify 25分钟未回复
```

## 工作原理

watcher 取可用信号中最近的活动时间。空闲达到 `presence.away_threshold` 秒（默认 120）就视为离开。macOS 一旦检测到锁屏，会立即判定为离开，即使刚有过输入。

| 信号 | 平台 | 来源 |
|:-----|:-----|:-----|
| `input` | macOS、Linux、WSL2 | hook 记录的最近一次人工输入 |
| `macos` | macOS | 通过 `ioreg` 读取锁屏状态 `IOConsoleLocked` 和键鼠空闲时间 `HIDIdleTime` |
| `tty` | Linux、WSL2 | `/dev/pts` 的访问时间，反映终端活动 |
| `windows` | WSL2 | 通过 PowerShell 调用 `GetLastInputInfo` 读取 Windows 键鼠空闲时间，结果缓存 15 秒 |

hook 负责记录活动和安排提醒。新提示会取消该会话排队中的提醒，工具执行完毕时则清除过时的待确认提醒。一轮任务耗时达到 `notify.min_elapsed` 秒，结束时就会排入一条 `完成`。如果提示中明确写了「完成后通知我」或 `notify me`，正常的 Stop hook 会立即发送。一个会话同时只保留一条待发送的待确认或出错提醒，送达后进入冷却期。

同一时间只有一个 watcher。它每 30 秒查看一次在场状态，队列清空后退出。你在场时，完成提醒排队满 `notify.seen_grace` 秒就按已看过处理。你离开后，watcher 通过 `notify.debounce` 合并相近的提醒，再用一行发出。每轮任务都会记录是否发过完成提醒，重复收到事件时也只发一次。发送超时按已送达处理，因为 webhook 可能已经收到。决策写入 `state/log.jsonl`，可用 `llm-notify status` 查看最近十条。

发送 Claude Code 的未回复提醒前，watcher 会检查会话是否仍开着，期间有没有新活动。如果在提交提示时识别到了 Claude Code 进程，还会核对进程启动时间。macOS 用 `ps`，Linux 和 WSL2 用 `/proc`，这样直接关终端时也有机会取消提醒。

## 快速开始

### 1. 安装

```bash
git clone https://github.com/xwysyy/llm-notify.git ~/.llm-notify
chmod +x ~/.llm-notify/llm-notify
```

### 2. 创建飞书 Webhook

需要使用飞书电脑端。

1. 创建一个群聊，可以只有你自己。
2. 打开群设置，在「群机器人」中添加自定义机器人。
3. 安全设置选择签名校验。
4. 复制 Webhook URL 和 Secret。

### 3. 初始化配置

```bash
~/.llm-notify/llm-notify init
```

按提示输入 Webhook URL、Secret、关键词、离开阈值和未回复提醒分钟数，最后会打印一次在场信号自检，确认各信号在你机器上有效。未回复提醒默认填写 `25,35,45,55`，输入 `none` 可关闭。

### 4. 验证连通性

```bash
~/.llm-notify/llm-notify test
```

### 5. 安装 hooks

```bash
~/.llm-notify/llm-notify install
```

命令会打印三段 JSON，默认使用当前启动脚本的绝对路径。若要指向其他位置，可用 `install --script <path>` 指定脚本。按下文说明，将所用客户端的配置片段合并到对应文件。

## 配置

配置默认和启动脚本在同一个目录。按上面的方式安装时，配置路径为 `~/.llm-notify/config.json`。也可以从示例文件开始。[config.example.json](./config.example.json)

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

| 字段 | 说明 |
|:-----|:-----|
| `webhook` | 飞书自定义机器人 Webhook 地址 |
| `secret` | 签名校验密钥，可为空 |
| `keyword` | 飞书关键词安全校验用前缀 |
| `presence.away_threshold` | 键鼠静默多少秒视为离开 |
| `presence.system_input` | 是否在 macOS 读取锁屏状态和键鼠空闲时间，或在 WSL2 读取 Windows 键鼠空闲时间。默认为 `true` |
| `notify.min_elapsed` | 普通完成提醒要求的任务最短耗时，单位为秒 |
| `notify.queue_ttl` | 排队提醒超过该秒数未送出则作废 |
| `notify.intervention_cooldown` | 同一会话两次待确认提醒的最小间隔秒数 |
| `notify.debounce` | 最新条目入队后等待多少秒，用于合并相近的提醒 |
| `notify.seen_grace` | 完成后你继续在场超过该秒数，该条按已看过丢弃 |
| `notify.cache_ttl` | 模型缓存有效期秒数，超过后未发出的未回复提醒作废 |
| `notify.reply_reminders` | Claude Code 停下或开始等你确认后，经过多少秒发送未回复提醒。可配多档，设为 `[]` 即可关闭 |

## Hook 配置

### Claude Code

将生成的 `hooks` 条目合并到 `~/.claude/settings.json`。以下事件会调用 `llm-notify event claude`。

```text
UserPromptSubmit
PostToolUse
PostToolUseFailure
Notification
StopFailure
Stop
SessionEnd
```

`Notification` 收到 `permission_prompt`、`elicitation_dialog`、`elicitation_url_dialog`、`agent_needs_input` 或 `quota_auto_resume_stale` 时安排一条 `需确认`。收到 `quota_auto_resume_disabled` 或触发 `StopFailure` 时安排一条 `出错`。`idle_prompt` 等其他通知类型会被忽略。如果另外配置了 `PermissionRequest` 或 `Elicitation`，也会安排 `需确认`，审批照常由 Claude Code 处理。

`Stop` 异步执行。如果 `background_tasks` 里还有任务，会保留当前轮次，等后续 Stop 再处理。`SessionEnd` 在会话关闭时取消待发送条目，例如执行 `/exit`、按 Ctrl+D 或执行 `/clear` 时。

### Codex CLI

将生成的 `hooks` 条目合并到 `~/.codex/hooks.json`。如果设置过 `CODEX_HOME`，则使用 `$CODEX_HOME/hooks.json`。以下事件会调用 `llm-notify event codex`。

```text
UserPromptSubmit
PreToolUse
PermissionRequest
PostToolUse
Interrupt
Stop
SessionEnd
```

`PreToolUse` 在调用 `request_user_input` 时安排一条 `需确认`。`PermissionRequest` 同样安排提醒，审批照常由 Codex 处理。`Interrupt` 记录人工输入并取消当前轮次的提醒，`SessionEnd` 清除该会话中所有待发送的条目。

Codex 默认启用 hooks。如果之前关闭过，可以在 `~/.codex/config.toml` 中重新启用。

```toml
[features]
hooks = true
```

在 Codex 中运行 `/hooks`，审核并信任这些命令 hooks。

### Google Antigravity

将生成的顶层 `llm-notify` 组添加到全局配置 `~/.gemini/config/hooks.json`，或工作区的 `.agents/hooks.json`。保留命令末尾的事件名，例如 `llm-notify event antigravity PreToolUse`。这样即使输入 JSON 无法解析，处理程序也能返回 Antigravity 要求的放行结果。在 Antigravity CLI 中可用 `/hooks` 查看已加载的配置。

| 事件 | 配置结构 | 行为 |
|:-----|:---------|:-----|
| `PreInvocation` | 直接列出处理程序 | 第一次调用时开始新一轮，后续调用只刷新活动 |
| `PreToolUse` | 匹配 `ask_question\|ask_permission` 的处理组 | 安排一条 `需确认`，允许工具继续运行 |
| `PostToolUse` | 匹配 `*` 的处理组 | 刷新活动并清除过时的待确认提醒 |
| `Stop` | 直接列出处理程序 | `fullyIdle` 为假时保留当前轮次。用户取消时清除提醒，出错时安排 `出错`，其余正常结束按完成提醒规则处理 |

## 消息格式

每个条目由会话工作目录名、空格和状态组成。正常结束用 `完成`，等待输入或审批用 `需确认`，发生错误用 `出错`，未回复提醒用 `N分钟未回复`。消息开头是配置的关键词。多个条目用 `·` 合并为一行，相同内容只保留一次。

```text
[AI通知] llm-notify 完成
[AI通知] llm-notify 需确认
[AI通知] llm-notify 出错
[AI通知] llm-notify 25分钟未回复
[AI通知] llm-notify 完成 · data-pipeline 需确认
```

## 命令

| 子命令 | 说明 |
|:-------|:-----|
| `init` | 交互式生成配置，附带在场信号自检 |
| `test` | 发送一条由当前目录名和 `完成` 组成的测试提醒 |
| `install [--script <path>]` | 打印 Claude Code、Codex CLI 和 Antigravity 的 hooks 配置片段 |
| `status` | 查看当前平台的在场信号、macOS 锁屏状态（可检测时）、在场判定、队列、watcher 状态及最近十条决策 |
| `event [agent [event_name]]` | 从 stdin 读取 hook JSON。Antigravity 可额外指定事件名 |
| `watch` | 内部命令，单例队列 watcher，自动拉起 |

## 隐私策略

离开这台机器的会话数据只有目录名和一个状态词。消息不含 prompt、模型回复、命令文本、输出、diff、绝对路径和 hostname。在场检测只读时间戳和空闲秒数，不读取任何输入内容。

## 常见问题

| 现象 | 排查方法 |
|:-----|:---------|
| 没收到提醒 | 运行 `llm-notify status`，查看在场判定、队列内容和最近决策 |
| 提醒比预期晚 | 查看是否仍在等待空闲阈值或合并窗口。watcher 每 30 秒轮询一次 |
| 某次完成没有提醒 | 完成后你在机器前停留超过 `notify.seen_grace` 秒，该条按已看过丢弃（日志中 `cancelled/seen`） |
| 短任务结束后没有提醒 | 普通完成提醒要求耗时达到 `notify.min_elapsed` 秒。可以在提示中明确要求完成后立即通知 |
| 会话关了还收到未回复提醒 | 确认已配置 `SessionEnd`。直接关终端未触发该 hook 时，如果之前识别到了 Claude Code 进程，watcher 可以在发送前取消提醒（日志为 `cancelled/session_gone`） |
| 不想要未回复提醒 | `notify.reply_reminders` 置为 `[]` |
| Codex hook 未触发 | 运行 `/hooks` 审核并信任命令，同时确认 hooks 已启用 |
| Antigravity hook 未触发 | 检查全局或工作区 `hooks.json` 中的命名组。在 CLI 中可用 `/hooks` 确认是否加载 |

## 开发

根目录的可执行脚本 `llm-notify` 调用 `llm_notify/` 中的 Python 包。`cli.py` 提供命令入口，`adapters.py` 解析各客户端的 hook，`engine.py` 根据事件更新状态，`watcher.py` 处理队列和发送。`presence.py` 探测在场信号和进程存活，`config.py`、`state.py` 和 `feishu.py` 分别管理配置、本地状态和飞书请求。

```bash
python3 -m unittest discover -s tests -v
python3 tests/test_behavior.py
```

行为测试通过 `event` 和 `watch` 子命令运行脚本，请求发往本地模拟飞书服务器。`LLM_NOTIFY_CONFIG` 和 `LLM_NOTIFY_STATE_DIR` 可重定向配置和状态目录。`LLM_NOTIFY_FAKE_IDLE` 可指定模拟的空闲秒数，`LLM_NOTIFY_NO_SPAWN=1` 禁用 watcher 自动启动，`LLM_NOTIFY_POLL` 设置轮询间隔秒数。

## 环境要求

- macOS、Linux 或 WSL2，使用 Python 3.8 或更新版本，依赖仅为 Python 标准库。
- 发送时需要能访问飞书 webhook。

## 许可证

[MIT](./LICENSE)
