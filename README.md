# Captain Nemo

Lark-connected coding agent daemon. Runs either the Claude Agent SDK (default) or the local Codex App Server as the underlying coding agent.

## Install

```bash
pipx install captain-nemo
```

Or with pip:

```bash
pip install captain-nemo
```

## Upgrade

```bash
pipx upgrade captain-nemo
```

## Setup

Create `~/.nemo/config.json`:

```json
{
  "app_id": "cli_xxx",
  "app_secret": "xxx",
  "email": "your@email.com"
}
```

You need a Lark/Feishu custom app with IM permissions and WebSocket enabled (event subscription mode: long connection).

## Usage

```bash
# Auto-discover chat from workspace tag
nemo

# Specify project directory
nemo --project-dir /path/to/project

# Specify chat directly
nemo --chat-id oc_xxx

# Sidecar mode (ordinary prompts need an @mention or a reply to Nemo)
nemo --sidecar --chat-id oc_xxx

# Use a different model
nemo --model claude-sonnet-5

# Run with Codex instead of Claude
nemo --provider codex
nemo --provider codex --model gpt-5-codex

# Start with a reasoning effort preset
nemo --effort high
nemo --provider codex --effort medium

# Debug logging
nemo -v
```

Slash commands such as `/help` and `/esc` work with or without @-mentioning Nemo,
including when `/mention on` is set. To receive unmentioned commands in a group,
the Lark app needs `im:message.group_msg`. [Lark message permissions](https://open.larkenterprise.com/document/server-docs/im-v1/faq)

### Lark meeting wake phrases

Meetings in chats with `/mention` off pass audio through as usual. With `/mention` on,
Doubao meetings use **豆包 豆包** or **你好 豆包**. For Codex meetings,
Nemo waits for **Hi Nemo**, **Hey Nemo**, **你好 Nemo**, or **Nemo Nemo** using a local detector before
sending meeting audio to Codex. The status video closes its eyes while waiting for a wake phrase
and opens them when the input window starts. Start your request when Nemo opens its eyes or shows
**正在听**. The window closes when you finish speaking your request or after five seconds
without speech. Say any wake phrase again to interrupt or ask another question.
In an active meeting, `/mention on` closes the input until the next wake phrase and
`/mention off` restores direct input on the same call.

Install the optional detector in the same environment as Nemo with
`pip install 'captain-nemo[voice-wake]'` (or `pipx inject captain-nemo 'pocketsphinx>=5.1.1,<6'`).
If the detector is missing, a protected meeting reports the dependency and keeps its audio private.

Once Codex meeting audio connects, the Working card shows **Leave** and **Mute**.
**Mute** keeps Nemo in the meeting, silences its microphone and cues, and keeps
meeting audio out of Codex. For local transcription, install `whisper-cli` on
the Nemo daemon's `PATH` and put the multilingual `ggml-small.bin` model at
`~/.nemo/models/whisper/ggml-small.bin`. All Nemo chats running under that host
account share the model. Set `NEMO_MEETING_WHISPER_MODEL` in a daemon's
environment to use a different local multilingual whisper.cpp model.
Transcribed text goes to the meeting transcript card. Without the local
dependencies, Nemo discards the muted audio and tells the chat. **Unmute**
restores the chat's wake-phrase policy.

### Coding agents

| Agent | Default model | Runtime | Extra requirements |
|---|---|---|---|
| `claude` (default) | Claude Code settings | In-process Claude Agent SDK | `ANTHROPIC_API_KEY` or logged-in Claude credentials |
| `codex` | Codex settings | Local App Server over stdio | Codex CLI 0.180.0 or later on `PATH` and a Codex login or API key. |
| `doubao` | Doubao settings | Local Doubao CLI over ACP v1 | Doubao CLI on `PATH` and an account verified by `doubao auth status --verify`. |

Select a runtime with `--agent` or `/agent`. All agents follow their own CLI or project configuration by default. Set `--model` to choose a model explicitly, or use `/model` to open the model picker and submit a choice. Select `default` to return to the agent's default.

Install Doubao with `npm install -g @bytedance/doubao-cli` and run `doubao login` on the Nemo host. Use `NEMO_DOUBAO_PATH` to select a specific executable. The adapter supports `bypassPermissions` for unattended tasks and `default` or `plan` for restricted tasks. In restricted modes, Nemo declines tool requests that require interactive approval.

### Reasoning effort

Run `/effort` to see the native choices for the current agent, endpoint and model. Text after the command filters the dropdown. Select a level and click **Submit** to apply it to the next turn with the same conversation. Nemo remembers choices per chat, agent, endpoint and model. **Follow backend** clears the override.

Use `--effort LEVEL` to set a native level at startup. For custom endpoints, a model's `anthropic.effort` or `openai.effort` field in `~/.nemo/models.json` can declare the supported levels as an array, for example `["low", "high", "max"]`. An optional `effortAliases` object in the same block maps legacy inputs to native levels.

Codex now sends native `max` on models that support it. Use `--effort high` to retain the effective setting of an older Codex deployment that used `--effort max`.

On first run with `--chat-id`, nemo writes a `workspace:{machine}-{folder}` tag to the group description. Future runs auto-discover the chat without `--chat-id`.

## Commands

Send these in the Lark group:

| Command | Description |
|---|---|
| `/model [filter]` | Pick a model; trailing text filters the list |
| `/effort [filter]` | Pick a native reasoning level |
| `/clear` | Reset conversation |
| `/cd <dir>` | Change working directory |
| `/esc` | Cancel current operation |
| `/change` | Show staged and unstaged tracked changes against HEAD in the current directory as Lark posts |
| `/ping` | Status check |
| `/cost` | Session API cost |
| `/norm add/remove/list` | Manage group norms |
| `/guest add/remove/list` | Manage guests |
| `/diag` | Run diagnostics |
| `/help` | Show help |
| `/exit` | Stop agent, keep group |
| `/dissolve` | Stop agent, dissolve group |
| `autoapprove on/off` | Toggle auto-approve |

## Group Config

Nemo stores persistent group config (guests, autoapprove, norms) in a pinned card titled `__nemo_config__`.

## License

MIT

Codex resumes its saved thread across turns. Follow-ups can steer Codex and Claude Agent SDK turns after their first tool call, including in writable `/fork` branches. Follow-ups in `/consult` queue as new turns. Use `/esc <text>` to stop the active turn and queue a new message in the same conversation. Run `/upgrade check` to check the Codex executable on the daemon's PATH.
