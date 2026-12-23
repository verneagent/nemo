"""Concrete CodingAgent implementation backed by Claude Agent SDK."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, cast

from .channel import Channel
from .cards import CARD_RENDERING_HINT
from .claude_turn import PrefillMemoryGuardError
from .coding_agent import CodingAgent, EffortOptions, EndpointConfig, ForkWorkspaceSpec
from .db import Database
from .permissions import build_ask_user_question_handler, build_permission_handler
from .sdk_thread import SDKThread
from .sessions import DIGEST_TASK_INTRO, claude_project_slug
from .turn import (
  BackgroundTaskDoneEvent,
  CompactNoticeEvent,
  CompactStartedEvent,
  TaskDoneEvent,
  TaskStartedEvent,
  TurnEvent,
)
from .types import JsonObject

# Env vars Claude Code / claude-agent-sdk honor for endpoint overrides
# and model routing. We passthrough whichever the host shell already exports
# so users can configure entirely via env without touching nemo flags;
# explicit --base-url/--api-key flags overlay on top.
_CLAUDE_ENDPOINT_ENV_KEYS = (
  "ANTHROPIC_BASE_URL",
  "ANTHROPIC_AUTH_TOKEN",
  "ANTHROPIC_API_KEY",
  "ANTHROPIC_MODEL",
  "ANTHROPIC_DEFAULT_OPUS_MODEL",
  "ANTHROPIC_DEFAULT_SONNET_MODEL",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL",
  "CLAUDE_CODE_SUBAGENT_MODEL",
)

log = logging.getLogger(__name__)


def _claude_base_url(base_url: str) -> str:
  """Normalize an anthropic-protocol base URL for the claude CLI.

  The CLI appends ``/v1/messages`` to ``ANTHROPIC_BASE_URL``, so a base
  that already ends in ``/v1`` (configs written for SDKs that expect the
  version prefix included, e.g. the opencode.ai/zen/go gateway) would
  double the version segment and 404. Strip a trailing ``/v1``; drop any
  trailing slash so the append stays single-segment.
  """
  stripped = base_url.rstrip("/")
  if stripped.endswith("/v1"):
    return stripped[:-3]
  return stripped


def _nemo_script_dir() -> str:
  """Directory holding nemo's sibling console scripts (nemo-vision / nemo-send).

  The agent subprocess inherits the daemon's PATH. When the daemon was launched
  from a non-interactive/login shell, that PATH can omit the pip ``--user``
  scripts dir (e.g. ``~/Library/Python/3.14/bin``) — it lives only in an
  interactive rc file. Then ``nemo-vision`` is not found and a text-only model,
  told to run it, silently falls back to guessing an image's contents. Return
  the dir that actually contains ``nemo-vision`` so ``_build_env`` can prepend
  it to PATH, or ``""`` if none is found.
  """
  candidates: list[str] = []
  argv0 = sys.argv[0] if sys.argv else ""
  if argv0:
    candidates.append(os.path.dirname(os.path.abspath(argv0)))
  script_dir = sysconfig.get_path("scripts")
  if script_dir:
    candidates.append(script_dir)
  for d in candidates:
    if d and os.path.isfile(os.path.join(d, "nemo-vision")):
      return d
  return ""


def _cli_version(path: str) -> tuple[int, ...]:
  """Return ``claude --version`` as a comparable tuple, () if undeterminable."""
  try:
    proc = subprocess.run(
      [path, "--version"], capture_output=True, text=True, timeout=60, check=False)
  except (OSError, subprocess.SubprocessError) as exc:
    log.warning("claude CLI version probe failed for %s: %s", path, exc)
    return ()
  m = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
  if not m:
    log.warning(
      "claude CLI at %s reported no parseable version: %r", path, proc.stdout)
    return ()
  return tuple(int(g) for g in m.groups())


@dataclass(frozen=True)
class ClaudeCliSelection:
  path: str = ""
  version: tuple[int, ...] = ()
  source: str = "SDK auto-discovery"


@functools.lru_cache(maxsize=1)
def resolve_claude_cli() -> ClaudeCliSelection:
  """Pick the newest available Claude Code CLI, or let the SDK choose.

  claude-agent-sdk's ``_find_cli`` returns its own bundled binary
  unconditionally, before it ever looks at PATH. That bundle only refreshes
  when the SDK is upgraded, so a machine with a current ``claude`` install
  can still run a months-old CLI — and a CLI that predates the running
  model mis-describes it: the model-name table has no entry for the new
  slug, so the system prompt degrades to the bare id while the same prompt
  hardcodes an older "most recent model family" hint (the model then guesses
  its own name wrong), and the git-commit ``Co-Authored-By`` trailer is
  filled from that same stale table. Compare versions and pass the winner
  as ``cli_path`` so the SDK's preference is overridden when it is older.
  """
  import claude_agent_sdk

  candidates: list[tuple[str, str]] = []
  # A namespace/synthetic module has no __file__ — then there is no bundle to
  # consider and only the installed CLIs are candidates.
  sdk_file = getattr(claude_agent_sdk, "__file__", None)
  if sdk_file:
    bundled = Path(sdk_file).parent / "_bundled" / (
      "claude.exe" if sys.platform == "win32" else "claude")
    if bundled.is_file():
      candidates.append((str(bundled), "SDK bundle"))
  # PATH first, then the locations the SDK itself falls back to — a daemon
  # launched from a non-interactive shell can have ~/.local/bin missing from
  # PATH even though the newest CLI lives there.
  if which := shutil.which("claude"):
    candidates.append((which, "PATH"))
  for p in (Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude"):
    if p.is_file():
      candidates.append((str(p), "local install"))

  selected = ClaudeCliSelection()
  seen: set[str] = set()
  for path, source in candidates:
    real = os.path.realpath(path)
    if real in seen:
      continue
    seen.add(real)
    ver = _cli_version(path)
    if ver > selected.version:
      selected = ClaudeCliSelection(path, ver, source)
  if selected.path:
    log.info("Claude CLI selected: %s (v%s, %s)", selected.path,
             ".".join(map(str, selected.version)), selected.source)
  return selected


_CLI_VERSION_ERROR = re.compile(
  r"requires? (?:a )?newer version of Claude Code"
  r"|Claude Code version [^\n]+ (?:is unsupported in the Agent SDK|is too old)"
  r"|requires? Claude Code(?: version)? v?\d[\d.]* or (?:later|newer|higher)",
  re.IGNORECASE,
)
_SDK_VERSION_ERROR = re.compile(
  r"requires? (?:a )?newer version of (?:the )?Claude Agent SDK"
  r"|(?:Claude Agent SDK|claude-agent-sdk)(?: version)? [^\n]+ is too old"
  r"|requires? (?:the )?(?:Claude Agent SDK|claude-agent-sdk)"
  r"(?: version)? v?\d[\d.]* or (?:later|newer|higher)",
  re.IGNORECASE,
)


def _version_recovery(message: str) -> str:
  if _SDK_VERSION_ERROR.search(message):
    return ("This operation requires a newer Claude Agent SDK. Run "
            "`/upgrade check` to check for a Nemo release with a newer SDK.")
  if _CLI_VERSION_ERROR.search(message):
    return ("This operation requires a newer Claude Code CLI. Update your "
            "local Claude Code installation, then restart Nemo. If Nemo uses "
            "the SDK bundle, run `/upgrade check` for a newer Nemo release.")
  return ""


class _ClaudeVersionError(RuntimeError):
  """An explicit CLI or SDK version requirement reported by Claude."""


# claude-agent-sdk exposes a native `effort` literal on ClaudeAgentOptions.
# Pass it through directly; the SDK forwards to the Messages API's effort
# parameter. The host triggers a reconnect (with resume) when the user
# changes effort so the new value lands on the next turn.
_CLAUDE_EFFORT_LEVELS = frozenset({"low", "medium", "high", "max"})


# Session jsonl size thresholds for the /clear reminder. The Claude CLI
# appends every user/assistant/tool message to ~/.claude/projects/<slug>/
# <session_id>.jsonl. When this file grows past ~30MB the resumed context
# starts pressuring the CLI: we've seen it wedge in silent retry loops
# (SystemMessage every ~50s, no real progress) around 100MB. We nudge the
# user to /clear well before that cliff. Sizes are in bytes.
_SESSION_SIZE_NUDGE = 30 * 1024 * 1024
_SESSION_SIZE_STRONG = 60 * 1024 * 1024


# Appended after the main system prompt for `/btw` side questions.
_BTW_DIRECTIVE = (
  "SIDE QUESTION MODE: The user asked a quick out-of-band question with "
  "`/btw`. Answer ONLY from the conversation context you already have. "
  "You have NO tools — do not attempt to read files, run commands, or "
  "search. Give one short, direct answer (a few sentences at most). Do "
  "not resume or comment on the main task; this exchange is ephemeral "
  "and will not be part of the conversation."
)

# Appended after the main system prompt for `/fork` read-only branches.
# The OS sandbox physically blocks writes to the project (cwd is a private
# scratch dir, the project lives outside the writable workspace), but the
# model still needs to be told where the project is and that it is read-only,
# otherwise it operates in the empty scratch dir.
_FORK_DIRECTIVE = (
  "FORK MODE — read-only branch. You are a forked side-conversation. "
  "{context} This branch is ephemeral — nothing you do is written back to the "
  "main conversation. The project under review is "
  "at {project} — treat it as STRICTLY READ-ONLY: you may read files, grep, "
  "and run read-only commands or tests, but you CANNOT modify any file there "
  "(an OS sandbox blocks all writes outside your scratch dir, so write "
  "attempts will fail with 'operation not permitted'). Use absolute paths "
  "under {project} to read project files. Your working directory is a private "
  "scratch space ({scratch}) — put any temporary scripts or output there."
)

# Appended after the main system prompt for a WRITABLE `/fork` branch.
# The project directory is still physically read-only (it is neither the cwd
# nor an added writable dir), so the fork writes into its own snapshot —
# `nemo.fork_workspace` builds it, the daemon commits and reports it.
_FORK_WRITE_DIRECTIVE = (
  "FORK MODE — writable isolated branch. You are a forked "
  "side-conversation. {context} You MAY write files, run "
  "tests and run builds — but ONLY inside your workspace at {workspace}, "
  "{tracking}. The project at {project} is STRICTLY READ-ONLY for you: an OS "
  "sandbox blocks every write there, so read it with absolute paths for "
  "reference but never edit it and never run a mutating git command against "
  "it. Do all of your work in the workspace, and verify it there (the "
  "workspace is a complete checkout, not just the changed files). When you "
  "finish, report which files you changed and how you verified the change. "
  "Do NOT merge into the project or the main branch yourself — the host "
  "commits the workspace when this branch closes and reports the branch to "
  "the user."
)

# The settings sources a MAIN turn loads. A default `/fork` inherits them
# (see `_build_fork_options`); one constant so the two builders cannot drift.
_MAIN_SETTING_SOURCES = ("user", "project")

# Appended after the main system prompt for the DEFAULT `/fork` branch, which
# inherits the parent session's settings: same permission mode, same sandbox
# (none for the usual `bypassPermissions` main session), same settings
# sources. The branch has the main chat's reach; only this instruction keeps
# it off the live project.
_FORK_INHERIT_DIRECTIVE = (
  "FORK MODE — writable branch inheriting this session's settings. You are "
  "a forked side-conversation. {context} You run with the SAME permissions "
  "and sandbox as the main session (normally no OS sandbox), so you may "
  "write files and run commands anywhere the main session can — caches, "
  "`~/.nemo`, system sockets, global installs — and there is no per-command "
  "approval. Do your WORK in your own "
  "checkout at {workspace}, {tracking}. The project at {project} is the "
  "user's LIVE tree — your checkout is only a snapshot of it: never write "
  "it, and never run a mutating git command against it (that includes "
  "{project}/.git: its refs, hooks and config are the user's real "
  "repository) — a write there lands in the main workspace and races the "
  "main conversation. You may commit inside your own checkout, but never "
  "touch a branch other than yours. When you finish, report "
  "which files you changed and how you verified the change. Do NOT merge "
  "into the project or the main branch yourself — the host commits the "
  "workspace when this branch closes and reports the branch to the user."
)
# What a fork is told about its context. A `--fresh` branch carries no parent
# transcript, so telling it that it "branched from the main session's context"
# would make it invent history it never saw.
_FORK_CONTEXT_INHERITED = "You branched from the main session's context."
_FORK_CONTEXT_FRESH = (
  "You started with NO prior conversation — the task below is all the "
  "context you have, so read the project to orient yourself.")

# Tools every fork may use: everything investigative, plus Bash (an isolated
# fork's OS sandbox is what limits its writes, so it can still run tests /
# git / grep). A writable default branch additionally gets _FORK_WRITE_TOOLS
# (unconfined); an isolated one reaches Write/Edit through the path guard.
_FORK_ALLOWED_TOOLS = [
  "Bash", "BashOutput", "KillShell",
  "Read", "Grep", "Glob", "WebSearch", "WebFetch", "TodoWrite",
]
_FORK_WRITE_TOOLS = ["Write", "Edit", "NotebookEdit"]
# Always denied in a fork, writable or not (escape hatches / unwired UI).
_FORK_DENIED_TOOLS = [
  "Agent", "Skill", "AskUserQuestion", "mcp__*",
]
# A DEFAULT (inheriting) branch is meant to do what the chat can, so the
# capabilities the main turn has come along: skills and MCP servers load from
# the same settings sources. `Agent` and `AskUserQuestion` stay out even
# here: a nested agent's lifecycle is the fork's to own and a branch thread
# cannot render the interactive question UI. `Monitor`/`WebSearch` are handled
# by PreToolUse hooks instead (see `_on_fork_tool_use`): a default branch's
# Monitor is handed to the daemon's fork-scoped watch manager, an isolated
# branch's is denied, and WebSearch is denied on non-Anthropic upstreams.
_FORK_INHERIT_TOOLS = ["Skill", "mcp__*"]
_FORK_INHERIT_DENIED_TOOLS = ["Agent", "AskUserQuestion"]

# File-mutating tools and the input field that names their target. These are
# gated by the PERMISSION layer, not by the OS bash sandbox (see
# `_build_fork_write_guard`) — that asymmetry is why a writable fork must be
# in `default` permission mode: under `bypassPermissions` the CLI would
# auto-approve a Write straight into the main project.
_FORK_WRITE_INPUT_FIELDS = {
  "Write": "file_path",
  "Edit": "file_path",
  "NotebookEdit": "notebook_path",
}

# Tools a writable fork may use untouched. Everything else reaching the guard
# (i.e. not pre-approved above and not denied) is refused: the callback is the
# last gate before a tool runs, so its default must be DENY, not allow.
_FORK_PASSTHROUGH_TOOLS = frozenset({
  "Read", "Grep", "Glob", "Bash", "BashOutput", "KillShell", "TodoWrite",
  "WebFetch", "WebSearch",
})

# The CLI's bash sandbox asks the permission callback before a sandboxed
# command may reach a host that is not already allowlisted. It is not a tool
# (no tool input, just `{"host": ...}`), and a fork loads NO settings sources,
# so its sandbox allowlist is EMPTY and EVERY outbound connection asks. The
# write guard's fail-closed default denied that ask, and the sandbox reports
# it to the command as `CONNECT tunnel failed, response 403` +
# `deny network-outbound <host>:<port> (user denied)` — so every fork was
# offline (search API, api.github.com, git clone) while the main chat, which
# runs `bypassPermissions`, reached the same hosts (2026-12-10,
# oc_9d7ad8e2…). Egress is not what this guard confines: its job is file
# writes, which Bash reaches only through the OS sandbox either way.
_SANDBOX_NETWORK_TOOL = "SandboxNetworkAccess"


def _path_within(path: str, root: str) -> bool:
  """True if `path` resolves inside `root` (symlinks resolved, both sides)."""
  real = os.path.realpath(path)
  real_root = os.path.realpath(root)
  return real == real_root or real.startswith(real_root + os.sep)


def _build_fork_write_guard(
  workspace: str, project: str,
) -> "Callable[[str, JsonObject, object], Awaitable[object]]":
  """Permission callback that confines a writable fork's file edits.

  The OS bash sandbox already confines Bash to the workspace; Write/Edit
  bypass it, so they are checked here instead. Anything outside the workspace
  — the main project above all — is DENIED with an explanation, so the model
  learns the rule instead of silently mutating the wrong tree.
  """
  async def _can_use_tool(
    tool_name: str, tool_input: JsonObject, context: object,
  ) -> object:
    del context
    if tool_name == _SANDBOX_NETWORK_TOOL:
      # The sandbox's own egress question (see _SANDBOX_NETWORK_TOOL). It
      # carries no file write, and denying it silently put every fork offline.
      return _PermissionAllow()
    field = _FORK_WRITE_INPUT_FIELDS.get(tool_name)
    if field is None:
      # Bash normally never reaches this callback (it is pre-approved), but
      # the OS sandbox is what confines it — a call asking to disable the
      # sandbox would bypass that entirely, so it is refused outright.
      if tool_name == "Bash" and tool_input.get("dangerouslyDisableSandbox"):
        return _PermissionDeny(
          "Bash 不能在分支里关闭沙箱（dangerouslyDisableSandbox）。"
          f"分支的写操作只能发生在 {workspace} 里。这是 `--isolated` 分支；"
          "如果任务需要完整机器权限（写缓存、访问系统 socket、动 ~/.nemo、"
          "全局安装等），请在主聊天里用不带 `--isolated` 的 `/fork <prompt>` "
          "重开这个分支（默认会继承本 session 的设置）。")
      if tool_name in _FORK_PASSTHROUGH_TOOLS:
        return _PermissionAllow()
      # Fail closed: an unknown tool is not provably confined to the workspace.
      return _PermissionDeny(
        f"{tool_name} 在分支里不可用。分支只能使用受限的文件与 shell 工具，"
        f"写操作仅限于 {workspace}。")
    target = tool_input.get(field)
    if not isinstance(target, str) or not target:
      # Fail closed: an unparseable edit target is not provably safe.
      return _PermissionDeny(
        f"{tool_name} needs a file path; write inside {workspace}.")
    if not os.path.isabs(target):
      # A relative path is relative to the FORK's cwd, not the daemon's.
      # realpath() on the raw value would resolve it against the daemon's
      # working directory and deny a perfectly valid in-workspace write.
      target = os.path.join(workspace, target)
    if _path_within(target, project) or not _path_within(target, workspace):
      return _PermissionDeny(
        f"{tool_name} can only modify files inside the fork's workspace "
        f"({workspace}). {target} is outside it — the main project is "
        f"read-only for this branch.")
    return _PermissionAllow()
  return _can_use_tool


def _PermissionAllow() -> object:
  from claude_agent_sdk import PermissionResultAllow
  return PermissionResultAllow()


def _PermissionDeny(message: str) -> object:
  from claude_agent_sdk import PermissionResultDeny
  return PermissionResultDeny(message=message)
# Claude Code's cron tools are REPL-only ("jobs fire while the REPL is idle").
# This daemon runs the CLI headless under the Agent SDK, so a job registers
# successfully and then never ticks (2026-10-27: a group was promised a
# 15-minute progress report; the job id appears exactly once in the
# transcript, and no query was ever driven at any scheduled minute). Every
# session here runs the same way, so deny them everywhere — otherwise the
# model makes a promise nothing in this process can keep. Recurring work has
# exactly one working shape: a background task (Monitor / background Bash)
# whose completion the idle drainer surfaces as a real follow-up turn.
_CRON_DISALLOWED_TOOLS = [
  "CronCreate", "CronList", "CronDelete", "ScheduleWakeup",
]

# Read-only fork: the file mutators are denied outright because they bypass
# the bash sandbox. (A writable fork gets _FORK_WRITE_TOOLS allowed and keeps
# only _FORK_DENIED_TOOLS + cron denied.)
_FORK_DISALLOWED_TOOLS = [
  *_FORK_WRITE_TOOLS, *_FORK_DENIED_TOOLS, *_CRON_DISALLOWED_TOOLS,
]

# How many Monitors may be live at once in one conversation. Each one is a
# real child process that keeps burning resources until it exits (and on the
# Mac Studio a pile of idle shells has already contributed to port
# exhaustion), while the marginal watch adds little. Enforced with a
# PreToolUse hook, not a prompt line: the model can arm several in one
# response, so a soft instruction loses the race — see ``_on_pre_tool_use``.
MAX_LIVE_MONITORS = 3


def _deny_tool(reason: str) -> dict[str, object]:
  """A PreToolUse denial whose reason the model reads verbatim."""
  return {
    "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "deny",
      "permissionDecisionReason": reason,
    },
  }


# Hard ceiling so a wedged side query can't hang the chat indefinitely.
_BTW_TIMEOUT = 120

# `/session recall` digest: a throwaway read-only session reads a past
# transcript and returns a compact summary (see ``digest_transcript``).
# Transcripts can be multi-MB, so it gets a longer ceiling and more turns
# than `/btw` (it reads the file in chunks via the Read tool).
_DIGEST_TIMEOUT = 240
_DIGEST_MAX_TURNS = 24

# System prompt for the digest session — keep it lean (no nemo-host preamble:
# this session never talks to the user, it only reads a file and returns text).
_DIGEST_DIRECTIVE = (
  "TRANSCRIPT DIGEST MODE: You are a throwaway, read-only session whose only "
  "job is to read a past coding session's transcript file and summarise it for "
  "another agent. You are NOT resuming that session and must not act on, "
  "re-run, or continue anything it describes. Only Read/Grep/Glob are "
  "available. Produce the requested summary, then stop."
)

# The digest task prompt — filled with the transcript path + on-disk format
# hint. Asks for a compact, fixed-section briefing so the recall prompt that
# carries it into the main agent's context stays small and predictable.
_DIGEST_TASK = (
  DIGEST_TASK_INTRO + "\n\n"
  "  {path}\n\n"
  "On-disk format: {fmt}\n\n"
  "The file may be large. Prefer the TAIL — the most recent turns are usually "
  "the most relevant; for big files use Read with an offset/limit rather than "
  "loading the whole thing. Skim tool calls; don't quote them verbatim.\n\n"
  "Reply with ONLY this markdown (no preamble), each section a few terse "
  "bullets, and omit any section that would be empty:\n\n"
  "### Working on\n### Done\n### Open / not done\n### Key files\n### Watch out\n\n"
  "Keep the whole summary under ~400 words."
)

# Why not 1: the side query exposes NO tools, but an agentic model
# (notably non-Claude models resumed into a tool-heavy coding session)
# will still *attempt* tool calls before answering in prose. Each blocked
# attempt burns a turn; with max_turns=1 the turn ends as `error_max_turns`
# before any text block is produced and `/btw` comes back blank (observed
# on deepseek-v4-pro). A few turns let the model recover and answer after
# its tool calls are denied. Read-only is still guaranteed by the empty
# allow-list — extra turns can't execute anything; well-behaved models
# answer on turn 1 regardless, so this adds no latency to the common path.
_BTW_MAX_TURNS = 6


# The Claude CLI's project-dir → transcript-dir slug. ``_seed_fork_transcript``
# copies a parent transcript into a fork's slug dir, and the CLI only finds it
# if the slug matches byte-for-byte; see ``claude_project_slug`` for the rule.
_project_slug = claude_project_slug


def _session_jsonl_path(project_dir: str, sdk_session_id: str) -> str:
  """Compute the absolute path to a Claude session's jsonl transcript."""
  config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
  return os.path.join(
    config_dir, "projects", _project_slug(project_dir), f"{sdk_session_id}.jsonl")


_NOTIFICATION_TASK_ID_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>")


def _task_notification_row_id(line: bytes) -> str:
  """Task id of one transcript row, if it is an injected notification.

  The CLI records every background notification it injects into the model's
  context as a ``user`` row with ``origin.kind == "task-notification"`` — one
  row per spontaneous turn, written before that turn runs. That row is the
  only exact record of which watch a between-turn answer belongs to (see
  ``ClaudeCodingAgent._next_idle_fire_task_id``). Anything else — tool
  results, the model's own rows, malformed lines — yields "".
  """
  try:
    row: object = json.loads(line)
  except ValueError:
    return ""
  if not isinstance(row, dict) or row.get("type") != "user":
    return ""
  origin = row.get("origin")
  if not isinstance(origin, dict) or origin.get("kind") != "task-notification":
    return ""
  message = row.get("message")
  content = message.get("content") if isinstance(message, dict) else None
  if isinstance(content, str):
    text = content
  elif isinstance(content, list):
    text = "".join(
      block["text"] for block in content
      if isinstance(block, dict) and isinstance(block.get("text"), str))
  else:
    return ""
  match = _NOTIFICATION_TASK_ID_RE.search(text)
  return match.group(1) if match else ""


def _short_error(exc: BaseException) -> str:
  """One-line summary suitable for a log breadcrumb."""
  return str(exc).split("\n")[0][:200]


def _unconsumed_steers(
    rows: list[JsonObject], texts: list[str]) -> list[str]:
  """Pure detection core for ``ClaudeCodingAgent.unconsumed_steers``.

  Thin wrapper over ``_steer_fold_state`` — see it for the full detection
  contract (content-anchored claiming, the two fold shapes, and why FIFO
  replay is forbidden).
  """
  return _steer_fold_state(rows, texts)[0]


def _steer_fold_state(
    rows: list[JsonObject], texts: list[str]) -> tuple[list[str], list[int]]:
  """Classify each steered text against the session transcript.

  Returns ``(unconsumed, fold_user_rows)``:

  - ``unconsumed`` — the subset of ``texts`` the turn never folded in
    (stranded), for the host to re-queue;
  - ``fold_user_rows`` — transcript row indexes of the ``user`` rows that
    consumed steers via the user-row fold (the dequeue path). Each such row
    marks a steer the CLI injected as its own follow-on continuation, which
    ends with its OWN ResultMessage — callers use this to know how many
    extra Results the live turn stream still owes
    (see ``_steer_continuation_batches``).

  ``rows`` are the parsed session-transcript jsonl events; ``texts`` are the
  follow-ups steered into the just-finished turn. Returns the subset whose
  injection the turn never folded in (stranded by an end-of-turn / reconnect
  race), so the host can re-queue them.

  Detection is content-anchored, NOT queue-FIFO based. An earlier version
  replayed the CLI's ``enqueue``/``dequeue``/``remove`` stream as a FIFO to
  attribute the content-less ``dequeue``/``remove`` rows back to their
  enqueues. Real long sessions desync that FIFO permanently (concurrent
  steers + host re-queues leave phantom pending entries), after which every
  terminal op is attributed to the wrong text and *consumed* steers get
  re-queued — the bot answers the user's previous message twice.

  Two fold shapes exist in real transcripts (both verified against live
  session jsonls):

  - **user-row fold** — the CLI appends a ``user`` row whose text equals the
    injected content (classic path, and the ``dequeue`` path seen on
    DeepSeek-compatible sessions);
  - **remove fold** — the injection is absorbed straight into the assistant
    continuation with NO user row: the enqueue is followed by a ``remove``
    and then assistant output (e.g. "好的，两个任务一起推进…" acting on the
    steer's content).

  So, per steered text:

  - claim its most-recent unclaimed ``enqueue`` row (most-recent because the
    same text may have been steered in an earlier turn); no enqueue at all
    means the injection never happened → unconsumed, re-queue to be safe;
  - consumed if an unclaimed matching ``user`` row appears after that
    enqueue (host re-queues wrap texts in a synthetic banner, so the
    exact-equality match cannot false-positive on a later replay);
  - else consumed if the first queue-op after that enqueue is a ``remove``
    followed by an assistant row before the next queue-op — the remove-fold
    shape, attributed *locally* to this enqueue rather than via global FIFO
    (dequeue is deliberately excluded here: observed dequeue folds always
    write a user row, and a desync-phantom dequeue landing right after a
    stranded enqueue must not mask the strand).
  """
  def _user_text(row: JsonObject) -> str:
    if row.get("type") != "user":
      return ""
    message = row.get("message")
    if not isinstance(message, dict):
      return ""
    content = message.get("content")
    if isinstance(content, str):
      return content
    if not isinstance(content, list):
      return ""
    parts: list[str] = []
    for item in content:
      if not isinstance(item, dict):
        continue
      text = item.get("text")
      if isinstance(text, str):
        parts.append(text)
    return "\n".join(parts)

  enqueues: list[tuple[int, str]] = []  # (row index, content)
  user_rows: list[tuple[int, str]] = []  # (row index, text)
  for i, r in enumerate(rows):
    if r.get("type") == "queue-operation":
      if r.get("operation") == "enqueue":
        enqueues.append((i, str(r.get("content") or "")))
    else:
      text = _user_text(r)
      if text:
        user_rows.append((i, text))

  enq_used = [False] * len(enqueues)
  user_used = [False] * len(user_rows)
  unconsumed: list[str] = []
  fold_user_rows: list[int] = []
  for t in texts:
    enq_idx = None
    for k in range(len(enqueues) - 1, -1, -1):
      if not enq_used[k] and enqueues[k][1] == t:
        enq_idx = k
        break
    if enq_idx is None:
      unconsumed.append(t)  # never injected → re-queue to be safe
      continue
    enq_used[enq_idx] = True
    enq_row = enqueues[enq_idx][0]
    consumed = False
    for k, (row_idx, text) in enumerate(user_rows):
      if not user_used[k] and row_idx > enq_row and text == t:
        user_used[k] = True
        fold_user_rows.append(row_idx)
        consumed = True
        break
    if not consumed:
      consumed = _remove_folded(rows, enq_row)
    if not consumed:
      unconsumed.append(t)
  return unconsumed, fold_user_rows


def _steer_continuation_batches(
    rows: list[JsonObject], texts: list[str]) -> int:
  """Number of steer CONTINUATIONS the CLI has started for ``texts``.

  A user-row fold means the CLI dequeued the steer at a Result boundary and
  is running it as a follow-on turn that will end with its own
  ResultMessage. The live turn stream must therefore consume
  ``1 + batches`` Results before the turn is really over — ending earlier
  strands the continuation in the receive buffer and every later turn
  replies to the PREVIOUS message (+1 turn lag; incident 2026-07-16 18:33).

  Steers dequeued together are injected into ONE continuation (one extra
  Result), so adjacent fold user rows with no assistant row between them
  count as a single batch. Remove-folds and still-pending steers add no
  extra Result and are not counted.
  """
  fold_rows = sorted(_steer_fold_state(rows, texts)[1])
  if not fold_rows:
    return 0
  batches = 1
  for prev, cur in zip(fold_rows, fold_rows[1:]):
    if any(rows[j].get("type") == "assistant" for j in range(prev + 1, cur)):
      batches += 1
  return batches


def _remove_folded(rows: list[JsonObject], enq_row: int) -> bool:
  """True if the enqueue at ``enq_row`` was absorbed via the remove-fold
  shape: the first queue-op after it is a ``remove``, and an assistant row
  follows that remove before the next queue-op."""
  remove_row = None
  for j in range(enq_row + 1, len(rows)):
    if rows[j].get("type") != "queue-operation":
      continue
    if rows[j].get("operation") == "remove":
      remove_row = j
    break  # only the FIRST queue-op after the enqueue counts
  if remove_row is None:
    return False
  for j in range(remove_row + 1, len(rows)):
    tj = rows[j].get("type")
    if tj == "queue-operation":
      return False
    if tj == "assistant":
      return True
  return False


def _stderr_tail(lines: "deque[str] | list[str]", limit: int = 20) -> str:
  """Last few CLI stderr lines, flattened to one log-friendly breadcrumb."""
  tail = [ln.strip() for ln in list(lines)[-limit:] if ln.strip()]
  return " ⏎ ".join(tail) if tail else "(empty)"


_EXIT_1_PATTERN = re.compile(r"\bexit code 1\b", re.IGNORECASE)
_NO_SESSION_PATTERN = re.compile(r"\bno session\b", re.IGNORECASE)


def _is_resume_unrecoverable(exc: BaseException) -> bool:
  """True if the SDK connect failure looks like a stale resume target.

  The bundled claude CLI exits 1 when it can't materialise a session
  from its local jsonl. The SDK reports that as a chained
  ProcessError("Command failed with exit code 1") wrapped by SDKThread's
  RuntimeError. We walk the cause chain looking for the exit code so
  we don't false-positive on real init bugs (network, CLI missing,
  etc.). When we can't decide, return False — better to surface a
  genuine bug than to silently lose conversation context.
  """
  if isinstance(exc, _ClaudeVersionError):
    return False
  cur: BaseException | None = exc
  while cur is not None:
    name = type(cur).__name__
    msg = str(cur)
    if name == "ProcessError":
      code = getattr(cur, "exit_code", None)
      if code == 1:
        return True
    # Some SDK versions surface the same failure as a plain
    # RuntimeError with text only — match exit code 1 (with word
    # boundary so "exit code 137" doesn't trigger) or "no session".
    if _EXIT_1_PATTERN.search(msg) or _NO_SESSION_PATTERN.search(msg):
      return True
    cur = cur.__cause__ or cur.__context__
  return False


def _format_size_warning(size_bytes: int) -> str:
  """Return a markdown note for an oversized session, or '' if under threshold."""
  if size_bytes < _SESSION_SIZE_NUDGE:
    return ""
  mb = size_bytes / 1024 / 1024
  marker = "⚠️⚠️" if size_bytes >= _SESSION_SIZE_STRONG else "⚠️"
  return (
    f"\n\n---\n{marker} 当前会话上下文已 {mb:.0f} MB，"
    "建议发送 `/clear` 重置，避免响应变慢或卡死。"
  )


@dataclass
class _OneShotResult:
  """Outcome of a one-shot ``query()`` (see ``_run_oneshot_query``).

  ``text`` is the concatenated assistant text (possibly empty — the caller
  decides how to render an empty answer). ``error`` is a short breadcrumb
  when the worker thread itself failed (so the caller can surface or
  swallow it); it stays "" on the normal path.
  """
  text: str = ""
  timed_out: bool = False
  n_assistant: int = 0
  result_subtype: str | None = None
  result_is_error: bool | None = None
  error: str = ""


class ClaudeCodingAgent(CodingAgent):
  """CodingAgent adapter for the Claude Agent SDK."""

  # Class-level defaults: the PreToolUse hook reads these, and tests build
  # instances with ``__new__`` (no __init__), where instance attributes set
  # in __init__ do not exist.
  _watch_armer: Callable[
    [dict[str, object]], Awaitable[tuple[bool, str]]] | None = None
  _host_loop: asyncio.AbstractEventLoop | None = None
  # Writable fork snapshot; None for a non-fork agent (and for tests that
  # build an agent with __new__ and never set it).
  _workspace: ForkWorkspaceSpec | None = None

  def __init__(
    self,
    credentials: dict[str, str],
    chat_id: str,
    db: Database,
    channel: Channel,
    permission_mode: str = "bypassPermissions",
    system_prompt: str = "",
    endpoint: EndpointConfig | None = None,
    read_only: bool = False,
    workspace: ForkWorkspaceSpec | None = None,
  ):
    self._credentials = credentials
    self._chat_id = chat_id
    self._db = db
    self._channel = channel
    self._permission_mode = permission_mode
    self._system_prompt = system_prompt
    self._endpoint = endpoint or EndpointConfig()
    # Read-only fork mode (see fork()/_build_options): the project is
    # exposed read-only via an OS sandbox while cwd points at a private
    # scratch dir. _fork_parent_id is the session this fork branched from;
    # it drives fork_session=True on (re)connect until the fork's own
    # session id materialises. `workspace` turns the fork writable: cwd
    # becomes that isolated snapshot (never the project) and the write tools
    # are allowed; _scratch_dir still holds the reply-anchor handoff file.
    self._read_only = read_only
    self._workspace = workspace
    self._scratch_dir = ""
    self._fork_parent_id = ""
    self._sdk = SDKThread()
    self._sdk_started = False
    self._options: object = None
    self._effort = ""
    self._project_dir = ""
    self._model = ""
    # Latest sdk_session_id observed via DoneEvent. Used by the options
    # factory so a mid-turn watchdog reconnect (sdk_thread.run_turn_with_reconnect)
    # resumes the live session instead of starting a fresh one and dropping
    # conversation context.
    self._latest_session_id: str = ""
    # SDK #788 workaround — stale task ids carry across turns inside this
    # adapter. Kept here (not in the abstract CodingAgent interface) because
    # only the Claude SDK exhibits the bug.
    self._stale_tasks: set[str] = set()
    # Monitor tasks armed and not yet finished, across turns (a Monitor
    # outlives the turn that started it). Drives MAX_LIVE_MONITORS in the
    # PreToolUse hook; cleared on reconnect because a closed client takes its
    # child processes — and therefore every running Monitor — with it.
    self._live_monitors: set[str] = set()
    # Live per-turn on_event sink for hook callbacks. Hooks are session-
    # scoped (registered once on ClaudeAgentOptions) but events are
    # per-turn, so the PreCompact hook reads this attribute to find the
    # current turn's callback. Set at the top of run_turn(), cleared on
    # exit. None means no turn is active — we drop the hook event.
    self._current_on_event: Callable[[TurnEvent], None] | None = None
    # Idle-event notifier (between-turn background-task completions / Monitor
    # fires surfaced by the SDKThread idle drainer). Set via set_idle_notifier;
    # None → the drainer consumes the stream (fixing the #788 stale-leak) but
    # discards the events.
    self._on_idle_event: Callable[[TurnEvent], None] | None = None
    # Transcript cursor used to tell WHICH watch a background report belongs
    # to (see _next_idle_fire_task_id). Reset whenever the session changes:
    # rows already in the file were written before this drainer existed.
    self._idle_fire_session: str = ""
    self._idle_fire_offset: int = 0
    self._idle_fire_ids: list[str] = []
    # Daemon-owned watch armer (host-supplied). When set, a ``Monitor`` call
    # is DENIED and its command handed here instead: the daemon spawns the
    # process itself, so report identity is the spawn and lifecycle is the
    # process, instead of being reconstructed from CLI events. Runs on the
    # host loop (the hook executes on the SDK loop), hence the loop handle.
    self._watch_armer: Callable[
      [dict[str, object]], Awaitable[tuple[bool, str]]] | None = None
    self._host_loop: asyncio.AbstractEventLoop | None = None

  def set_watch_armer(
    self,
    armer: Callable[[dict[str, object]], Awaitable[tuple[bool, str]]],
    host_loop: asyncio.AbstractEventLoop,
  ) -> None:
    """Take over ``Monitor`` execution (see nemo/watches.py)."""
    self._watch_armer = armer
    self._host_loop = host_loop

  _native_effort: tuple[str, str] = ("", "")

  def resolve_model(self, project_dir: str, model: str) -> str:
    from .claude_effort import resolve_claude_settings

    self._native_effort = ("", "")
    path = resolve_claude_cli().path
    if not path:
      return model
    env = {**os.environ, **self._build_env(project_dir, model)}
    resolved, effort = resolve_claude_settings(path, project_dir, model, env, _MAIN_SETTING_SOURCES)
    self._native_effort = (resolved, effort)
    return resolved

  def effort_endpoint(self) -> str:
    return self._endpoint.base_url or os.environ.get("ANTHROPIC_BASE_URL", "")

  def effort_options(self, project_dir: str, model: str) -> EffortOptions:
    from .claude_effort import MIN_XHIGH_CLAUDE_CLI, claude_effort_options

    supported = _CLAUDE_EFFORT_LEVELS
    if resolve_claude_cli().version >= MIN_XHIGH_CLAUDE_CLI:
      supported |= {"xhigh"}
    options = claude_effort_options(self._endpoint, model, supported)
    resolved, current = self._native_effort
    return EffortOptions(options.levels, current if resolved == model else "",
                         options.default, options.aliases)

  def set_effort(self, effort: str) -> None:
    self._effort = effort if effort in _CLAUDE_EFFORT_LEVELS or effort == "xhigh" else ""

  def _set_effort_options(self, opts: dict[str, object]) -> None:
    if self._effort == "xhigh":
      # The SDK's older effort type omits xhigh. Its native CLI supports it
      # via --effort, which the picker checks against the selected CLI version.
      opts["extra_args"] = {"effort": self._effort}
    elif self._effort:
      opts["effort"] = self._effort

  def set_endpoint(self, endpoint: EndpointConfig) -> None:
    self._endpoint = endpoint

  def set_idle_notifier(self, handler: Callable[[TurnEvent], None]) -> None:
    """Register the idle-event notifier and arm the between-turn drainer.

    Called by the host once per agent (re)start. The drainer consumes the
    SDK stream while no turn is running and routes surfaced events
    (background-task completions, spontaneous Monitor-fired turns) through
    ``handler``, which runs thread-safely on the SDK thread — the host
    marshals the Lark send to the main loop internally, exactly like the
    per-turn ``on_event``.
    """
    self._on_idle_event = handler
    self._sdk.start_idle_drain(
      self._idle_sink, task_id_source=self._next_idle_fire_task_id)

  _version_stderr = ""

  def _record_stderr(self, label: str, line: str) -> None:
    log.info("[%s] %s", label, line.rstrip())
    if _version_recovery(line):
      self._version_stderr = line.strip()

  def _explain_version_error(self, exc: Exception) -> None:
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
      seen.add(id(cause))
      for evidence in (str(cause), getattr(cause, "stderr", ""), self._version_stderr):
        if isinstance(evidence, str) and (hint := _version_recovery(evidence)):
          detail = f"\n\n{evidence}" if evidence != str(exc) else ""
          raise _ClaudeVersionError(f"{exc}{detail}\n\n{hint}") from exc
      cause = cause.__cause__ or cause.__context__

  async def _connect_with_version_hint(self, *, reconnect: bool = False) -> None:
    self._version_stderr = ""
    connect = self._sdk.reconnect if reconnect else self._sdk.create_client
    try:
      await connect(self._options)
    except Exception as exc:
      self._explain_version_error(exc)
      raise

  async def start(
    self, project_dir: str, model: str, resume: str = "",
    fork_session: bool = False,
  ) -> None:
    if not self._sdk_started:
      self._sdk.start()
      self._sdk_started = True
    # Fresh session — any task ids we thought were stale belong to no
    # session now.
    self._stale_tasks.clear()
    self._project_dir = project_dir
    self._model = model
    self._latest_session_id = resume
    # fork_session=True means "branch from `resume` on first connect". Record
    # the parent id so _build_options re-forks from it on any mid-first-turn
    # reconnect, and stops forking once the fork's own session id arrives.
    self._fork_parent_id = resume if (fork_session and resume) else ""
    if self._read_only and not self._scratch_dir:
      import tempfile
      self._scratch_dir = tempfile.mkdtemp(prefix="nemo_fork_")
    # A fork runs with cwd = its isolated workspace (writable) or, without
    # one, the private scratch dir (read-only). Either way the project stays
    # outside the writable tree. cwd also keys the CLI's transcript slug, so
    # a fork must seed the parent transcript under THAT slug.
    if self._read_only and self._fork_parent_id:
      self._seed_fork_transcript(project_dir, self._fork_parent_id)
    self._options = self._build_options(project_dir, model, resume=resume)
    try:
      await self._connect_with_version_hint()
    except Exception as exc:
      # Resume-id can become unusable between daemon runs: the bundled
      # claude CLI hard-exits 1 if the local session jsonl is missing
      # (process killed mid-turn last time, jsonl never flushed; the
      # session was created on a different machine; the user's
      # `~/.claude/projects/...` got pruned; or some endpoint that
      # speaks Anthropic protocol returned a session id that the
      # SDK's local resume path doesn't materialise into a jsonl).
      # The exit-1 propagates as a ProcessError nested inside the
      # SDKThread retry RuntimeError — same shape as the codex
      # sidecar's "no rollout found" failure, just on the Claude side.
      # Drop the resume id and try once more so the daemon doesn't
      # die. The next DoneEvent will overwrite the stale id in nemo's
      # DB on its way out.
      if not resume or not _is_resume_unrecoverable(exc):
        raise
      log.warning(
        "Claude SDK resume %s unusable (%s) — starting fresh session",
        resume[:8], _short_error(exc),
      )
      self._latest_session_id = ""
      # The unusable id owns no transcript we can cursor over; re-baseline on
      # the fresh session when its first DoneEvent names it.
      self._reset_idle_fire_cursor()
      self._options = self._build_options(project_dir, model, resume="")
      await self._connect_with_version_hint()
    self._reset_idle_fire_cursor()
    # Arm the between-turn idle drainer (if the host registered a notifier
    # before start — otherwise set_idle_notifier arms it on its own).
    self._sdk.start_idle_drain(
      self._idle_sink, task_id_source=self._next_idle_fire_task_id)

  async def _compact_for_prefill_guard(
    self,
    wrapped: Callable[[TurnEvent], None],
    compact_sink: Callable[[TurnEvent], None],
    is_paused: Callable[[], bool],
  ) -> None:
    """Run one native ``/compact`` turn on the current session.

    ``_current_on_event`` is routed through ``compact_sink`` while the compact
    turn runs so the SDK's PreCompact hook (which reads that attribute) also
    lands on the sink instead of the user's card.
    """
    self._current_on_event = compact_sink
    try:
      await self._sdk.run_turn(
        "/compact", compact_sink,
        stale_tasks=self._stale_tasks, is_paused=is_paused)
    finally:
      self._current_on_event = wrapped

  async def run_turn(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    from .turn import DoneEvent

    def _wrapped(ev: TurnEvent) -> None:
      if isinstance(ev, DoneEvent) and ev.session_id:
        if ev.session_id != self._latest_session_id:
          # A session id learned mid-life (the first turn of a fresh session)
          # gives the fire cursor a transcript to baseline against.
          self._latest_session_id = ev.session_id
          self._reset_idle_fire_cursor()
      self._observe_event(ev)
      on_event(ev)

    def _options_factory() -> object:
      return self._build_options(
        self._project_dir, self._model, resume=self._latest_session_id)

    def _is_paused() -> bool:
      # True while an AskUserQuestion / permission prompt is awaiting the
      # user. The SDK is then blocked inside can_use_tool and emits nothing;
      # without this the turn watchdog would treat the wait as a hang and
      # force-reconnect, discarding the in-flight question.
      return bool(getattr(self._channel, "permission_active", False))

    def _compact_sink(ev: TurnEvent) -> None:
      # The internal /compact turn runs on the same card, but only its
      # compaction notices belong there: rewrite the trigger to "auto" and
      # swallow its own answer/done events (the retried prompt produces the
      # real answer and Done).
      if isinstance(ev, CompactStartedEvent):
        _wrapped(CompactStartedEvent(trigger="auto"))
      elif isinstance(ev, CompactNoticeEvent):
        _wrapped(CompactNoticeEvent(
          trigger="auto", pre_tokens=ev.pre_tokens,
          post_tokens=ev.post_tokens, duration_ms=ev.duration_ms))
      else:
        log.debug("auto-compact turn event suppressed: %s", type(ev).__name__)

    self._current_on_event = _wrapped
    self._version_stderr = ""
    auto_compacted = False
    try:
      while True:
        try:
          return await self._sdk.run_turn_with_reconnect(
            prompt, _wrapped,
            stale_tasks=self._stale_tasks,
            options=self._options,
            options_factory=_options_factory,
            is_paused=_is_paused,
            steer_probe=self.steer_continuation_batches)
        except PrefillMemoryGuardError as exc:
          if auto_compacted:
            # Already compacted once this turn — do not loop; surface it.
            raise
          auto_compacted = True
          log.warning(
            "Prefill memory guard rejected the prompt — running one "
            "auto-compact turn and retrying: %s", str(exc)[:200])
          # Route the compact turn (and its PreCompact hook) through the
          # sink so the card gets an accurate "auto" compaction notice.
          try:
            await self._compact_for_prefill_guard(
              _wrapped, _compact_sink, _is_paused)
          except Exception as compact_exc:
            log.warning(
              "Auto-compact after prefill memory guard failed: %s",
              str(compact_exc)[:200])
            raise exc from compact_exc
          if self._sdk.was_cancelled():
            # The user pressed stop while compacting: never fire the
            # original prompt after their stop.
            raise asyncio.CancelledError("SDK turn cancelled")
          # Loop retries the original prompt once with the shrunken context.
    except Exception as exc:
      self._explain_version_error(exc)
      raise
    finally:
      self._current_on_event = None
      # A host-driven turn swallows notification rows the idle drainer will
      # NEVER see: the completion nemo pushes back as a real turn writes one
      # into the transcript, and a user turn that lands while a background
      # task finishes gets one injected into its context. Those rows used to
      # sit at the head of the fire queue forever, so every later report was
      # attributed to its PREDECESSOR's watch — the armed 👀 card never
      # updated while a long-dead watch's card kept growing (2026-11-06,
      # oc_9540cd47…: three reports landed on two finished cards, none on the
      # one the user was watching). Fires only reach the drainer BETWEEN
      # turns, so re-baselining at EOF here is exact: the next fire's row is
      # written after this point, and anything before it belonged to a turn
      # that already consumed it.
      self._reset_idle_fire_cursor()

  def _idle_sink(self, event: TurnEvent) -> None:
    """Drainer sink: track task state, then hand the event to the host."""
    self._observe_event(event)
    if self._on_idle_event is not None:
      self._on_idle_event(event)

  def _observe_event(self, event: TurnEvent) -> None:
    """Track which Monitor tasks are live (runs on the SDK thread).

    Both event paths feed this: the per-turn ``on_event`` and the idle
    notifier. A Monitor outlives the turn that armed it, so the set is
    deliberately owned by the adapter rather than by a turn.
    """
    if isinstance(event, TaskStartedEvent):
      if event.tool_name == "Monitor" and event.task_id:
        self._live_monitors.add(event.task_id)
    elif isinstance(event, TaskDoneEvent):
      self._live_monitors.discard(event.task_id)
    elif isinstance(event, BackgroundTaskDoneEvent):
      self._live_monitors.discard(event.task_id)

  def _upstream_is_anthropic(self) -> bool:
    """True when the request goes to Anthropic's own API.

    Mirrors ``_build_env``: an explicit endpoint wins, otherwise a
    shell-exported ``ANTHROPIC_BASE_URL`` is what the CLI will use.
    """
    base = self._endpoint.base_url or os.environ.get("ANTHROPIC_BASE_URL", "")
    return not base.strip() or "anthropic.com" in base.lower()

  def _on_websearch_call(self) -> dict[str, object]:
    """Deny ``WebSearch`` on endpoints that do not implement it.

    ``WebSearch`` is Anthropic's server tool (``web_search_20250305`` /
    ``web_search_20260209``) — the search runs on the API backend. Any
    other ``ANTHROPIC_BASE_URL`` is a gateway that may not implement it,
    and the failure mode is not an error but FABRICATED results: one query
    came back as the tool call echoed verbatim, another as a submodel's
    prose ("I don't have a web search tool available here") — both shaped
    exactly like real results (2026-11-08, opencode.ai/zen/go). A silent
    wrong answer is worse than a denial, so the call is refused and the
    reason names the client-side replacement.
    """
    if self._upstream_is_anthropic():
      return {}
    log.info("Denied WebSearch: endpoint %s is not Anthropic",
             self._endpoint.base_url or os.environ.get(
               "ANTHROPIC_BASE_URL", "(unset)"))
    return _deny_tool(
      "WebSearch 是 Anthropic 的服务端工具，当前模型上游没有实现它，"
      "调用会返回伪造的搜索结果（看起来和真结果一模一样）。"
      "改用客户端搜索：`nemo-search \"<query>\"`；需要未被审查/更接近 "
      "Google 的结果时用 `nemo-search --backend browser \"<query>\"`；"
      "需要读 JS 渲染的具体页面时用 `nemo-browse <url>`（都在本机跑）。"
    )

  async def _hand_off_monitor(
    self, hook_input: dict[str, object],
  ) -> dict[str, object] | None:
    """Deny a ``Monitor`` call and hand its input to the daemon's armer.

    Returns None when this agent has no armer registered (the caller then
    falls back to its own handling). Shared by the main turn and a default
    (full-access) fork, which gets a fork-scoped armer: the CLI must never
    spawn the watch itself, so the call is denied either way and the model
    reads the daemon's actual outcome as the deny reason.
    """
    armer, host_loop = self._watch_armer, self._host_loop
    if armer is None or host_loop is None:
      return None
    tool_input = hook_input.get("tool_input")
    if not isinstance(tool_input, dict):
      return _deny_monitor(
        "Monitor 的输入无法解析（不是对象），没有挂载任何监控。")
    try:
      future = asyncio.run_coroutine_threadsafe(armer(tool_input), host_loop)
      _, reason = await asyncio.wrap_future(future)
    except Exception as exc:
      log.warning("Monitor arming through the daemon failed: %s", exc)
      return _deny_tool(
        f"监控挂载失败：{exc}。不要原样重试，先告诉用户这次没挂成功。")
    return _deny_tool(reason)

  async def _on_pre_tool_use(
    self,
    hook_input: object,
    tool_use_id: object,
    context: object,
  ) -> dict[str, object]:
    """SDK PreToolUse hook — refuse a 4th concurrent Monitor.

    The model can arm several Monitors in a single response, so a prompt
    line is a race it can lose; denying the call is deterministic and the
    reason goes back to the model, which will merge or drop the extra watch
    instead of silently having it killed.
    """
    del tool_use_id, context
    try:
      if not isinstance(hook_input, dict):
        return {}
      tool_name = hook_input.get("tool_name")
      if tool_name == "WebSearch":
        return self._on_websearch_call()
      if tool_name != "Monitor":
        return {}

      # Daemon-owned execution — see nemo/watches.py. The CLI must NEVER
      # spawn the watch: as its child, identity and lifecycle could only be
      # reconstructed from CLI events, which is what kept producing
      # mis-attributed reports and watches killed by their own notification
      # (2026-11-06, oc_9540cd47…). The call is denied and its input is
      # handed to the daemon instead; the model still decides WHAT to watch.
      handed_off = await self._hand_off_monitor(hook_input)
      if handed_off is not None:
        return handed_off

      live = len(self._live_monitors)
      if live < MAX_LIVE_MONITORS:
        return {}
      log.warning(
        "Denied a Monitor: %d already live (%s)",
        live, ", ".join(sorted(self._live_monitors))[:80])
      return _deny_tool(
        f"同时最多 {MAX_LIVE_MONITORS} 个后台监控，现在已经有 {live} 个在跑。"
        "先停掉不需要的（KillShell），或者把多个观察合并成一条 Monitor "
        "命令，再挂新的。"
      )
    except Exception as exc:  # never block tool use on a bookkeeping error
      log.warning("PreToolUse Monitor hook error: %s", exc)
      return {}

  def _fork_may_watch(self) -> bool:
    """True when this branch may arm daemon-owned watches.

    ONLY a default (``full_access``) fork does — it runs with the main chat's
    privileges and a fork-scoped armer wired by ``ForkManager.open``. An
    ``--isolated`` / read-only branch must not get a watch: the daemon spawns
    watch processes on the HOST, outside the fork's OS sandbox, so allowing
    one would be a sandbox escape (any command the branch cannot run via Bash
    could be run through Monitor). It keeps the plain denial below.
    """
    ws = self._workspace
    return bool(ws is not None and ws.full_access)

  async def _on_fork_tool_use(
    self,
    hook_input: object,
    tool_use_id: object,
    context: object,
  ) -> dict[str, object]:
    """PreToolUse for a FORK: daemon-owned Monitor only when wired, no gateway
    WebSearch.

    A default (full_access) branch has a fork-scoped watch armer (its
    WatchManager entry carries the branch's thread/cwd, so its cards land in
    the branch's thread and its process dies with the branch), so ``Monitor``
    is handed to the daemon exactly like the main turn — the CLI must never
    spawn the watch itself. An isolated / read-only branch has no such armer
    and is refused. ``WebSearch`` is Anthropic's server tool; on any other
    upstream the results are fabricated, so the fork gets the same denial
    (and the same ``nemo-search`` pointer) as the main turn.
    """
    del tool_use_id, context
    if not isinstance(hook_input, dict):
      return {}
    tool_name = hook_input.get("tool_name")
    if tool_name == "WebSearch":
      return self._on_websearch_call()
    if tool_name == "Monitor":
      if self._fork_may_watch():
        handed_off = await self._hand_off_monitor(hook_input)
        if handed_off is not None:
          return handed_off
      return _deny_tool(
        "这个分支里不能挂后台监控（Monitor）：隔离/只读分支没有这个通道"
        "（监控进程由宿主机的 daemon 直接运行，会绕过分支的沙箱）。"
        "请改用普通的后台命令（`cmd &`），或者在回答里说明需要继续"
        "观察什么；需要挂监控时用默认的 `/fork`（不带 `--isolated`）。")
    return {}

  async def _on_pre_compact(
    self,
    hook_input: object,
    tool_use_id: object,
    context: object,
  ) -> dict[str, object]:
    """SDK PreCompact hook — surface a CompactStartedEvent.

    Fires from the SDK's control channel before the CLI begins compaction.
    Returns an empty dict so the SDK's default-allow path runs (returning
    a dict with ``decision: "block"`` would actually block compaction —
    not what we want).
    """
    del tool_use_id, context
    sink = self._current_on_event
    if sink is None:
      log.warning("PreCompact hook fired outside a live turn — dropping")
      return {}
    try:
      trigger = ""
      if isinstance(hook_input, dict):
        trigger = str(hook_input.get("trigger") or "")
      sink(CompactStartedEvent(trigger=trigger))
    except Exception as exc:  # never block compaction on our notice failure
      log.warning("PreCompact hook handler error: %s", exc)
    return {}

  async def interrupt(self) -> None:
    self._sdk.cancel()
    await self._sdk.interrupt()

  def supports_steering(self) -> bool:
    return True

  async def steer(self, text: str) -> bool:
    """Fold a follow-up into the running turn via the SDK's bidirectional
    stream (``client.query`` mid-turn). We only inject while a turn is
    actually live — ``_current_on_event`` is set for exactly the duration of
    ``run_turn`` — otherwise ``query`` would START a brand-new turn (the
    queue's job), so we decline and let the host queue the message.
    """
    text = text.strip()
    if not text:
      return False
    if self._current_on_event is None:
      return False  # no turn running — let the host queue it
    if not await self._sdk.steer(text):
      return False
    log.info("claude-sdk: steered %d chars into running turn", len(text))
    return True

  def unconsumed_steers(self, texts: list[str]) -> list[str]:
    """Report which of ``texts`` the just-finished turn never folded in.

    The CLI records queue lifecycle into the session transcript: a mid-turn
    injection appears as an ``enqueue`` row (with content), and — iff the
    turn actually folded it in — a later ``user`` row with the same text.
    A *stranded* injection (end-of-turn / reconnect race) has the enqueue
    but no matching user row. See ``_unconsumed_steers``.
    """
    if not texts or not self._latest_session_id:
      return list(texts)  # can't introspect → safest is re-queue all
    rows = self._load_transcript_rows(self._latest_session_id)
    if rows is None:
      return list(texts)
    return _unconsumed_steers(rows, texts)

  def steer_continuation_batches(
      self, session_id: str, texts: list[str]) -> int:
    """How many steer continuations (extra Results) the live turn still owes.

    Called by the turn runner at quiescence expiry (see
    ``claude_turn._single_turn``): if the transcript shows a steered text was
    dequeued into a follow-on continuation (user-row fold), the turn must
    keep consuming until that continuation's own ResultMessage instead of
    ending on the 8s silence window — the continuation's first message can
    lag the first Result by well over 8s (observed 15s), and ending early
    strands it in the receive buffer → permanent +1 turn lag.

    Returns 0 on any failure — the caller then falls back to plain
    quiescence, which is the pre-existing behavior.
    """
    sid = session_id or self._latest_session_id
    if not texts or not sid:
      return 0
    rows = self._load_transcript_rows(sid)
    if rows is None:
      return 0
    return _steer_continuation_batches(rows, texts)

  def _reset_idle_fire_cursor(self, session_id: str | None = None) -> None:
    """Baseline the fire cursor at the END of the session transcript.

    Everything already in the file was written before the drainer armed, so
    replaying it would attribute ancient notifications to the next report.
    """
    self._idle_fire_ids = []
    self._idle_fire_session = (
      self._latest_session_id if session_id is None else session_id)
    self._idle_fire_offset = 0
    if not self._idle_fire_session:
      return
    path = _session_jsonl_path(self._project_dir, self._idle_fire_session)
    try:
      self._idle_fire_offset = os.path.getsize(path)
    except OSError as exc:
      # A brand-new session may not have flushed its first row yet: start at
      # 0 so nothing written from now on is missed.
      log.debug("fire cursor: no transcript at %s yet (%s)", path,
                _short_error(exc))

  def _next_idle_fire_task_id(self, session_id: str) -> str:
    """Task id of the background notification the drained turn just answered.

    The SDK stream never carries a fire's identity: the CLI injects the
    ``<task-notification>`` row into the model's context and does not echo it
    back, so ``MonitorCards.sole_live_task_id()`` was the only attribution —
    and it returns "" as soon as two watches are live, which turned EVERY
    report into a red "无法归属" card (2026-10-30, oc_956058b1…, e2e Phase MI).

    The transcript has the missing fact: the CLI records each injected
    notification as a ``user`` row with ``origin.kind == "task-notification"``
    — exactly one per spontaneous turn, written before that turn runs. So one
    row is consumed per drained Result, in order. No guessing, no fallback:
    a Result with no row behind it stays unattributed and the host reports
    that as the fault it is.
    """
    sid = session_id or self._latest_session_id
    if not sid:
      return ""
    if sid != self._idle_fire_session:
      # Never baselined (the session id arrived with a Result, not a Done).
      # Baseline at EOF and leave THIS result unattributed rather than
      # replaying the transcript's history as if it were news.
      log.info("fire cursor: baseline %s (session changed)", sid[:8])
      self._reset_idle_fire_cursor(sid)
      return ""
    self._scan_idle_fires(sid)
    if not self._idle_fire_ids:
      return ""
    return self._idle_fire_ids.pop(0)

  def _scan_idle_fires(self, session_id: str) -> None:
    """Append every newly written notification row's task id, in order."""
    path = _session_jsonl_path(self._project_dir, session_id)
    try:
      with open(path, "rb") as fh:
        fh.seek(self._idle_fire_offset)
        chunk = fh.read()
    except OSError as exc:
      log.warning("fire cursor: cannot read %s: %s", path, _short_error(exc))
      return
    # Only complete rows: the CLI may be mid-write, and consuming half a row
    # would hide the notification it belongs to forever.
    end = chunk.rfind(b"\n")
    if end < 0:
      return
    self._idle_fire_offset += end + 1
    for line in chunk[:end + 1].splitlines():
      task_id = _task_notification_row_id(line)
      if task_id:
        self._idle_fire_ids.append(task_id)

  def _load_transcript_rows(self, session_id: str) -> list[JsonObject] | None:
    """Parse the session transcript jsonl, or None if unreadable."""
    path = _session_jsonl_path(self._fork_cwd() or self._project_dir, session_id)
    try:
      rows: list[JsonObject] = []
      with open(path, encoding="utf-8") as fh:
        for line in fh:
          line = line.strip()
          if line:
            rows.append(json.loads(line))
      return rows
    except (OSError, ValueError) as exc:
      log.warning("cannot read transcript %s: %s", path, _short_error(exc))
      return None

  async def reset(self, project_dir: str, model: str, resume: str = "") -> None:
    # Reconnecting spawns a new CLI / SDK session. Any task ids previously
    # marked stale belong to the old session and will never be delivered
    # on the new one — keeping them would force a pointless drain turn.
    self._stale_tasks.clear()
    # The same reconnect kills every Monitor: they are child processes of the
    # CLI being closed. Forgetting them here is what lets the user arm new
    # ones afterwards instead of hitting MAX_LIVE_MONITORS forever.
    self._live_monitors.clear()
    self._project_dir = project_dir
    self._model = model
    self._latest_session_id = resume
    self._options = self._build_options(project_dir, model, resume=resume)
    try:
      await self._connect_with_version_hint(reconnect=True)
    except Exception as exc:
      if not resume or not _is_resume_unrecoverable(exc):
        raise
      log.warning(
        "Claude SDK resume %s unusable (%s) — starting fresh session",
        resume[:8], _short_error(exc),
      )
      self._latest_session_id = ""
      self._reset_idle_fire_cursor()
      self._options = self._build_options(project_dir, model, resume="")
      await self._connect_with_version_hint(reconnect=True)
    # Re-arm the idle drainer against the freshly connected client. restart=
    # True is required: the old drain task may be parked on a receive future
    # from the client that was just closed, and the lazy path would leave it
    # in place (not done → never replaced), silently ending idle delivery for
    # the rest of this daemon's life.
    self._reset_idle_fire_cursor()
    self._sdk.start_idle_drain(
      self._idle_sink, restart=True,
      task_id_source=self._next_idle_fire_task_id)

  async def side_question(self, question: str, sdk_session_id: str) -> str:
    """Read-only ephemeral side question — see CodingAgent.side_question.

    Implementation: a one-shot ``query()``. When a live session exists
    we ``resume`` it for full context + parent prompt-cache reuse, with
    ``fork_session=True`` so every message it generates lands in a
    throwaway forked transcript — the real session is never touched, so
    the answer can never re-enter conversation history. Before the first
    turn completes there is no session id yet; we still answer, just
    from a fresh ephemeral session (no prior context to draw on, but
    /btw must work as the very first message too — Claude Code's does).
    Read-only is enforced solely by the empty tool allow-list (no tool
    can execute regardless of how many turns run); ``max_turns`` is a few
    (see ``_BTW_MAX_TURNS``) rather than 1 so an agentic model that burns
    turns attempting blocked tool calls still reaches a prose answer
    instead of ending as ``error_max_turns`` with no text.

    Isolation: ``claude_agent_sdk.query()`` drives an internal anyio
    task group whose cancel scopes MUST be entered and exited on the
    same task/loop. Running it on the host's main loop and letting the
    async generator be finalised (timeout-cancel or GC) crashed the
    daemon with "Attempted to exit cancel scope in a different task"
    (anyio), taking the whole chat down. So — exactly like ``SDKThread``
    does for the main client — we run the entire query lifecycle on a
    dedicated worker thread with its own ``asyncio.run`` loop, and
    explicitly ``aclose()`` the generator in-task there. The host only
    ``await``s the worker via ``to_thread``; nothing from the SDK's
    cancel scopes can ever cross back into the main loop, and a
    concurrent main turn is neither blocked nor interrupted.
    """
    if not self._project_dir:
      return ""

    from claude_agent_sdk import ClaudeAgentOptions

    # Reuse the main turn's system prompt verbatim so a forked query
    # hits the parent's cached prefix; the btw directive is a short
    # suffix appended after it.
    agent_prompt = (
      f"{self._build_agent_prompt()}\n\n{_BTW_DIRECTIVE}"
    )
    # Capture the forked CLI's stderr. Without a callback the SDK discards
    # it and a non-zero exit surfaces only as the opaque "Command failed
    # with exit code N (Check stderr output for details)" — leaving no way
    # to tell WHY (`⚠️ btw failed: …`). Bounded so a chatty/wedged CLI
    # can't grow it without limit.
    stderr_lines: deque[str] = deque(maxlen=200)
    opts_kwargs: dict[str, object] = dict(
      stderr=stderr_lines.append,
      allowed_tools=[],
      # Belt-and-suspenders: even with an empty allow-list, name every
      # mutating/IO tool so a preset system prompt can't coax one in.
      disallowed_tools=[
        "Agent", "Skill", "Read", "Write", "Edit", "NotebookEdit",
        "Bash", "BashOutput", "KillShell",
        "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite",
        "AskUserQuestion", "mcp__*",
        *_CRON_DISALLOWED_TOOLS,
      ],
      max_turns=_BTW_MAX_TURNS,
      permission_mode="bypassPermissions",
      cwd=self._project_dir,
      model=None if self._model == "default" else self._model,
      env=self._build_env(self._project_dir, self._model),
      cli_path=resolve_claude_cli().path or None,
      system_prompt={
        "type": "preset",
        "preset": "claude_code",
        "append": agent_prompt,
      },
      max_buffer_size=16 * 1024 * 1024,
    )
    if sdk_session_id:
      # Fork only makes sense with a session to fork; without resume it
      # would be meaningless. With a session: read context + reuse the
      # parent prompt cache, but keep the answer out of real history.
      opts_kwargs["resume"] = sdk_session_id
      opts_kwargs["fork_session"] = True
    opts = ClaudeAgentOptions(**opts_kwargs)
    try:
      res = await self._run_oneshot_query(
        prompt=question, opts=opts, timeout=_BTW_TIMEOUT,
        stderr_lines=stderr_lines, label="btw",
      )
    except Exception as exc:
      log.warning("side_question dispatch failed: %s", _short_error(exc))
      return f"⚠️ btw failed: {_short_error(exc)}"
    if res.error:
      return f"⚠️ btw failed: {res.error}"
    if not res.text:
      # The empty/timeout fallbacks used to return silently, leaving no
      # trace in the daemon log of WHY `/btw` came back blank. Record the
      # shape of the forked turn so the next blank answer is diagnosable
      # (timeout vs. a result with no assistant text vs. an error result).
      log.warning(
        "side_question empty: timed_out=%s assistant_msgs=%d "
        "result_subtype=%s result_is_error=%s model=%s stderr=%s",
        res.timed_out, res.n_assistant, res.result_subtype,
        res.result_is_error, self._model, _stderr_tail(stderr_lines),
      )
      if res.timed_out:
        return "⚠️ btw timed out before an answer came back."
      return "⚠️ btw returned no answer."
    return res.text

  async def _run_oneshot_query(
    self,
    *,
    prompt: str,
    opts: object,
    timeout: int,
    stderr_lines: "deque[str]",
    label: str,
  ) -> _OneShotResult:
    """Drive a one-shot ``claude_agent_sdk.query()`` to completion and
    return the collected assistant text — the anyio-safe execution core
    shared by ``side_question`` and ``digest_transcript``.

    ``query()`` runs an internal anyio task group whose cancel scopes MUST
    be entered and exited on the same task/loop; running it on the host
    loop and letting the generator be finalised cross-task crashes the
    daemon with "Attempted to exit cancel scope in a different task". So
    the entire lifecycle (drive + explicit ``aclose()``) lives on a
    dedicated worker thread with its own ``asyncio.run`` loop; the host
    only ``await``s via ``to_thread`` and nothing from the SDK's scopes
    crosses back. See ``side_question``'s docstring for the full rationale.

    Never raises for an in-query failure: a worker-thread exception is
    captured into ``_OneShotResult.error`` (with the CLI stderr tail
    logged) so callers choose whether to surface or swallow it.
    """
    from claude_agent_sdk import (
      AssistantMessage,
      ResultMessage,
      TextBlock,
      query,
    )

    async def _amain() -> _OneShotResult:
      # Enforce the timeout INSIDE this loop with a monotonic deadline
      # instead of cancelling from outside: cancelling the SDK generator
      # across tasks is precisely what corrupts the anyio scope. We close
      # the generator explicitly, in this task, in the finally.
      loop = asyncio.get_running_loop()
      deadline = loop.time() + timeout
      out = _OneShotResult()
      parts: list[str] = []
      gen = query(prompt=prompt, options=opts)
      try:
        async for msg in gen:
          if isinstance(msg, AssistantMessage):
            out.n_assistant += 1
            for block in msg.content:
              if isinstance(block, TextBlock) and block.text:
                parts.append(block.text)
          elif isinstance(msg, ResultMessage):
            out.result_subtype = getattr(msg, "subtype", None)
            out.result_is_error = getattr(msg, "is_error", None)
            # Deliberately NO `break` here. Breaking out of the async-for
            # leaves the SDK generator suspended at its yield; the
            # subsequent aclose() then finalises it from a different task
            # than the one that entered its anyio task group, raising
            # "Attempted to exit cancel scope in a different task than it
            # was entered in" — the crash class this whole isolation
            # exists to prevent. Letting the loop run on to
            # StopAsyncIteration makes the SDK close its own task group on
            # THIS worker task; the one-shot ``query()`` stops right after
            # its final ResultMessage, and the deadline below still bounds it.
          if loop.time() >= deadline:
            out.timed_out = True
            break
      finally:
        # On the normal path the generator is already exhausted, so this
        # is a harmless no-op; only the timeout-break leaves it suspended,
        # where closing it here (in-task) is the safe place to do so. Any
        # late anyio trip is swallowed so it can't escape the worker loop.
        aclose = getattr(gen, "aclose", None)
        if aclose is not None:
          try:
            await aclose()
          except (Exception, asyncio.CancelledError) as exc:
            log.warning("%s generator close: %s", label, _short_error(exc))
      out.text = "".join(parts).strip()
      return out

    def _run() -> _OneShotResult:
      # Fresh loop, own thread — the SDK's anyio scopes live and die
      # entirely here, never touching the host loop.
      try:
        return asyncio.run(_amain())
      except BaseException as exc:  # nothing may propagate to the host
        # The SDK's ProcessError says only "Command failed with exit code
        # N (Check stderr output for details)" — the CLI's real stderr is
        # the only thing that explains it, so log the captured tail.
        tail = _stderr_tail(stderr_lines)
        log.warning("%s worker failed: %s; cli stderr: %s",
                    label, _short_error(exc), tail)
        return _OneShotResult(error=_short_error(exc))

    return await asyncio.to_thread(_run)

  async def digest_transcript(self, transcript_path: str, fmt_hint: str) -> str:
    """Summarise a past transcript in a fresh, context-free session.

    See ``CodingAgent.digest_transcript``. Implementation mirrors
    ``side_question``'s one-shot ``query()`` but with NO ``resume`` /
    ``fork_session`` (a blank session — the transcript itself is the only
    context) and a read-only Read/Grep/Glob tool set so it can open the
    JSONL at ``transcript_path``. Returns "" on any failure / empty result
    so the caller falls back to the inline "read the file yourself" recall.
    """
    if not self._project_dir or not self._model:
      return ""

    from claude_agent_sdk import ClaudeAgentOptions

    stderr_lines: deque[str] = deque(maxlen=200)
    opts = ClaudeAgentOptions(
      stderr=stderr_lines.append,
      # Read is what opens the transcript; Grep/Glob help seek inside a
      # large one. Everything mutating/agentic is denied so a blank
      # session can't be coaxed into doing more than reading the file.
      allowed_tools=["Read", "Grep", "Glob"],
      disallowed_tools=[
        "Write", "Edit", "NotebookEdit", "Bash", "BashOutput", "KillShell",
        "Agent", "Skill", "AskUserQuestion", "WebSearch", "WebFetch",
        "TodoWrite", "mcp__*",
        *_CRON_DISALLOWED_TOOLS,
      ],
      max_turns=_DIGEST_MAX_TURNS,
      permission_mode="bypassPermissions",
      cwd=self._project_dir,
      model=None if self._model == "default" else self._model,
      env=self._build_env(self._project_dir, self._model),
      cli_path=resolve_claude_cli().path or None,
      system_prompt=_DIGEST_DIRECTIVE,
      max_buffer_size=16 * 1024 * 1024,
    )
    task = _DIGEST_TASK.format(
      path=transcript_path, fmt=fmt_hint or "One JSON event per line.")
    try:
      res = await self._run_oneshot_query(
        prompt=task, opts=opts, timeout=_DIGEST_TIMEOUT,
        stderr_lines=stderr_lines, label="recall-digest",
      )
    except Exception as exc:
      log.warning("digest_transcript dispatch failed: %s", _short_error(exc))
      return ""
    if res.error:
      log.warning("digest_transcript worker error: %s", res.error)
      return ""
    if not res.text:
      log.warning(
        "digest_transcript empty: timed_out=%s assistant_msgs=%d "
        "result_subtype=%s model=%s stderr=%s",
        res.timed_out, res.n_assistant, res.result_subtype,
        self._model, _stderr_tail(stderr_lines),
      )
      return ""
    return res.text

  def trailing_note(self, sdk_session_id: str) -> str:
    if not sdk_session_id or not self._project_dir:
      return ""
    path = _session_jsonl_path(self._project_dir, sdk_session_id)
    try:
      size = os.path.getsize(path)
    except OSError:
      return ""
    return _format_size_warning(size)

  def _fork_cwd(self) -> str:
    """cwd a fork runs in: its writable workspace, else the read-only
    scratch dir (empty for a non-fork agent)."""
    return self._workspace.path if self._workspace else self._scratch_dir

  def _seed_fork_transcript(self, parent_project_dir: str, parent_sid: str) -> None:
    """Copy the parent session jsonl into the fork's cwd slug.

    Claude stores transcripts at ``<config>/projects/<cwd-slug>/<sid>.jsonl``.
    Resume/fork look them up by the *current* cwd's slug, so a fork running in
    a workspace/scratch cwd can only branch the parent if the parent
    transcript also exists under that slug. Best-effort: if the source isn't
    there yet (parent never flushed), resume falls back to a fresh session,
    same as the main agent's start() path.
    """
    import shutil
    src = _session_jsonl_path(parent_project_dir, parent_sid)
    dst = _session_jsonl_path(self._fork_cwd(), parent_sid)
    try:
      if os.path.exists(src) and src != dst:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as e:
      log.warning("fork transcript seed failed (%s) — fork starts fresh", e)

  def supports_fork(self) -> bool:
    return True

  def full_access_refusal(self) -> str:
    """A session that asks for approval cannot hand its settings to a branch.

    Only `bypassPermissions` has no approval gate to lose. Under `default`,
    `acceptEdits` or `plan`, a branch would have to run unapproved — strictly
    more privilege than the parent — because a fork turn owns no channel of
    its own to post an approval card to (the main turn's handler reads the
    main queue, which a concurrent fork would race). Refused, never
    downgraded silently: `/fork --isolated` needs no approval and is offered
    by name.
    """
    if self._permission_mode == "bypassPermissions":
      return ""
    return (
      f"This session runs `--permission-mode {self._permission_mode}`: tools "
      "need your approval, and a branch thread cannot show approval cards, "
      "so a default `/fork` could only run unapproved — more privilege than "
      "this chat. Use `/fork --isolated` (sandboxed; no approval needed) or "
      "do the work in this chat.")

  async def fork(
    self, parent_session_id: str, project_dir: str, model: str,
    workspace: ForkWorkspaceSpec | None = None,
  ) -> "CodingAgent | None":
    """Spawn a started Claude fork — see CodingAgent.fork.

    Branches from ``parent_session_id`` (fork_session=True) so the fork sees
    the current context but writes to a throwaway transcript. With a
    ``workspace`` it may edit files there — inheriting this session's
    settings by default, or confined by the OS sandbox when the workspace
    says ``--isolated``; without one it is read-only against the scratch cwd.
    Inherits this agent's credentials / endpoint / effort / system prompt so
    the fork hits the same model routing (and the parent's cached prefix).
    """
    if workspace is not None and workspace.full_access:
      # Defence in depth for the gate in `ForkManager.open`: an inheriting
      # branch is only honest when this session has no approval gate to
      # lose, and the options builder has no way to add one back. A direct
      # caller (not the /fork command) must not skip that check.
      refusal = self.full_access_refusal()
      if refusal:
        raise RuntimeError(refusal)
    fork = ClaudeCodingAgent(
      self._credentials, self._chat_id, self._db, self._channel,
      permission_mode="bypassPermissions",
      system_prompt=self._system_prompt,
      endpoint=self._endpoint,
      read_only=True,
      workspace=workspace,
    )
    fork.set_effort(self._effort)
    await fork.start(
      project_dir, model, resume=parent_session_id,
      fork_session=bool(parent_session_id),
    )
    return fork

  def _reply_anchor_path(self) -> str:
    """Path of the fork's reply-anchor handoff file (in the scratch dir).
    Shared by _build_env (exports it to nemo-send) and bind_reply_anchor
    (writes it). Empty when this agent has no scratch dir (not a fork)."""
    if not self._scratch_dir:
      return ""
    return os.path.join(self._scratch_dir, ".nemo_reply_thread")

  async def bind_reply_anchor(self, anchor_msg_id: str) -> None:
    """Record the fork's sub-thread anchor so `nemo-send image/file` replies
    into the thread (see CodingAgent.bind_reply_anchor). Writes the anchor to
    the scratch-dir file that _build_env exported as NEMO_REPLY_THREAD_FILE.
    No-op without a scratch dir (i.e. not a read-only fork)."""
    path = self._reply_anchor_path()
    if not path:
      return
    try:
      with open(path, "w", encoding="utf-8") as f:
        f.write(anchor_msg_id)
    except OSError as e:
      log.warning("fork: failed to write reply anchor %s: %s", path, e)

  async def stop(self) -> None:
    await self._sdk.close_client()
    self._sdk.stop_idle_drain()
    if self._sdk_started:
      self._sdk.stop()
      self._sdk_started = False
    fork_cwd = self._fork_cwd()
    if self._scratch_dir:
      import shutil
      shutil.rmtree(self._scratch_dir, ignore_errors=True)
    # Also drop the fork's per-cwd transcript dir (seeded parent copy + the
    # fork's own throwaway jsonl) so ~/.claude/projects doesn't grow a dead
    # slug per fork. The workspace itself belongs to the caller (it is the
    # fork's output), so it is never removed here.
    if fork_cwd:
      import shutil
      slug_dir = os.path.dirname(_session_jsonl_path(fork_cwd, "x"))
      shutil.rmtree(slug_dir, ignore_errors=True)
    self._scratch_dir = ""

  def _build_agent_prompt(self) -> str:
    agent_prompt = (
      "You are running inside Nemo, a Lark-connected coding agent daemon. "
      "Users interact with you through Lark mobile app. "
      "Process one message at a time. Return your response as text, "
      "the agent process sends it to Lark for you.\n\n"
      "Keep responses concise (mobile reading). Use 2-space indentation in code blocks.\n\n"
      f"{CARD_RENDERING_HINT}\n\n"
      "The Nemo host process handles these slash commands (not you):\n"
      "- /guest add <name> [coowner] — add a group member as guest or coowner\n"
      "- /guest remove <name> — remove a guest\n"
      "- /guest list — list all guests\n"
      "- /norm add <name> <text> — add a group norm\n"
      "- /norm remove <name> — remove a norm\n"
      "- /mention on|off — toggle @mention requirement\n"
      "- /name <name> — rename the current group\n"
      "- /model [filter] — pick a model (text filters the list)\n"
      "When users ask to do these things in natural language, tell them "
      "the exact slash command to use. Do NOT try to execute them yourself.\n\n"
      "Chat history is stored in a SQLite DB. To find past messages:\n"
      "  sqlite3 \"$NEMO_DB\" \"SELECT direction, text, datetime(sent_at, 'unixepoch', 'localtime') FROM messages ORDER BY id DESC LIMIT 20;\"\n\n"
      "To send an image or file to the user:\n"
      "  nemo-send image /path/to/screenshot.png\n"
      "  nemo-send file /path/to/document.pdf\n\n"
      "Web search: run `nemo-search \"<query>\"` (optionally `--count N`) and "
      "read its stdout — one block per result with title, URL and snippet. "
      "Its default backend is the local SearXNG (fast, but the proxy's exit "
      "IP gets censored Bing / CAPTCHA'd Google). For uncensored results or "
      "when a page needs JS, the local browser service is there: "
      "`nemo-search --backend browser \"<query>\"` (engine=startpage is "
      "Google's index) and `nemo-browse <url>` to read a rendered page. "
      "The WebSearch tool only works on Anthropic's own API; on a "
      "third-party model endpoint it is denied because the gateway answers "
      "with FABRICATED results that look real. Do not work around that "
      "denial (no retries, no invented results); use nemo-search, and "
      "WebFetch when you need the full text of one specific page.\n\n"
      "Scheduling: never use CronCreate / CronList / CronDelete / "
      "ScheduleWakeup. This daemon runs the CLI headless under the Agent SDK, "
      "where the cron scheduler never ticks — the job registers successfully "
      "and then never fires. For a recurring progress report, arm a background "
      "task instead (Monitor polling the log, or a background Bash loop that "
      "sleeps and echoes); Nemo wakes a real turn when it completes. If no "
      "background task can do the job, say plainly that you cannot schedule it."
      "\n\n"
      "Watching: to watch / monitor / 盯着 something, ARM a watch in this "
      "same turn — `Monitor` is deferred, so load it with ToolSearch "
      "(\"select:Monitor\") and call it now. A watch you did not arm does not "
      "exist: never write `我盯着` / `有消息告诉你` / `一有变化就叫你` without "
      "calling it, because nothing wakes you by itself and the user just "
      "hears silence. Nemo runs the command itself as a daemon-owned "
      "process: your Monitor call is intercepted and denied, output streams "
      "to one 👀 card, and you must NOT relay poll output. Write a loop that "
      "prints one line per iteration and sleeps for the promised interval: "
      "ONE POLL = ONE REPORT — never gate the echo behind a counter "
      "(`% 10`), because the card reports the LAST `sleep` in the command. "
      "The `description` becomes the card title: keep it short and stable. "
      f"At most {MAX_LIVE_MONITORS} run at once; stop one with "
      "`touch ~/.nemo/watches/<watch_id>.stop`. Watches survive /clear and "
      "CLI reconnects but die with a daemon restart. When one ends you get "
      "one automatic turn: report if there is news, otherwise say in one "
      "line there is nothing new, and never repeat work you already did. If "
      "asked whether a watch is live, check; re-arm only when asked again."
    )
    # Standing nemo-vision note for text-only models (deepseek/kimi). Computed
    # from the live model so it refreshes on each reconnect / /model switch;
    # empty for vision models or when no helper is configured.
    from .agent_factory import model_media_vision
    from . import vision_cli
    vision_note = vision_cli.standing_hint(
      model_media_vision("claude", self._model).image)
    if vision_note:
      agent_prompt = f"{agent_prompt}\n\n{vision_note}"
    if self._system_prompt:
      agent_prompt = f"{agent_prompt}\n\n{self._system_prompt}"
    return agent_prompt

  def _build_env(self, project_dir: str, model: str) -> dict[str, str]:
    """Build the SDK subprocess env. Shared by main turns and side
    questions so a forked side-question subprocess sees the same
    endpoint/model routing (→ parent prompt-cache reuse)."""
    from .db import _db_path
    db_path = _db_path(project_dir)

    # Prepend nemo's own console-scripts dir so the agent can always find
    # nemo-vision / nemo-send even if the daemon's inherited PATH omits the
    # pip --user scripts dir (see _nemo_script_dir).
    path = os.environ.get("PATH", "/usr/bin:/bin")
    script_dir = _nemo_script_dir()
    if script_dir and script_dir not in path.split(os.pathsep):
      path = f"{script_dir}{os.pathsep}{path}"

    env = {
      "PATH": path,
      "HOME": os.environ.get("HOME", ""),
      "USER": os.environ.get("USER", ""),
      "NEMO_CHAT_ID": self._chat_id,
      "NEMO_DB": db_path,
      "CLAUDE_ENABLE_STREAM_WATCHDOG": "1",
      "CLAUDE_STREAM_IDLE_TIMEOUT_MS": "90000",
    }
    # Read-only fork: media from `nemo-send` must land in the fork's Lark
    # sub-thread, not the main chat. The thread doesn't exist yet (it's created
    # after this subprocess starts), so we point nemo-send at a file in the
    # scratch dir; bind_reply_anchor fills it with the thread anchor once Lark
    # assigns the thread. stop()'s rmtree of the scratch dir reaps it.
    if self._read_only and self._scratch_dir:
      env["NEMO_REPLY_THREAD_FILE"] = self._reply_anchor_path()
    for key in ("http_proxy", "https_proxy", "all_proxy"):
      val = os.environ.get(key)
      if val:
        env[key] = val

    # Endpoint passthrough: shell-exported ANTHROPIC_*/CLAUDE_CODE_* vars
    # need to reach the SDK subprocess, since this env dict starts blank
    # rather than inheriting os.environ.
    for key in _CLAUDE_ENDPOINT_ENV_KEYS:
      val = os.environ.get(key)
      if val:
        env[key] = val

    # Explicit --base-url / --api-key flags overlay on top of shell env.
    if self._endpoint.base_url:
      env["ANTHROPIC_BASE_URL"] = _claude_base_url(self._endpoint.base_url)
    if self._endpoint.api_key:
      # Most Anthropic-compatible endpoints accept Bearer (AUTH_TOKEN), but
      # some gateways (opencode.ai/zen/go) only accept `x-api-key` — the
      # preset declares that via `anthropic_auth: "api_key"`.
      if self._endpoint.anthropic_auth == "api_key":
        env["ANTHROPIC_API_KEY"] = self._endpoint.api_key
        # Drop a shell-stale Bearer token from the previous endpoint: when
        # both env vars are set the CLI sends both headers, and zen/go
        # rejects the Bearer with 401 even though x-api-key is correct.
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
      else:
        env["ANTHROPIC_AUTH_TOKEN"] = self._endpoint.api_key
        env.pop("ANTHROPIC_API_KEY", None)
    if self._endpoint.disable_prompt_caching:
      # Per-endpoint escape hatch: a gateway that rejects the `cache_control`
      # blocks the CLI attaches to message content gets them stripped. Cost is
      # NOT the reason to set it — a gateway that prefix-caches keeps doing so
      # with the flag on (opencode.ai, 2026-11-17: 16.6k tokens cached either
      # way), so this exists only for an endpoint that 400s on the blocks.
      env["DISABLE_PROMPT_CACHING"] = "1"
    else:
      # The SDK builds the CLI's env as {**os.environ, **options.env}, so a
      # DISABLE_PROMPT_CACHING* left in the daemon's environment wins unless
      # this dict overrides it. That happens when the daemon is started from
      # inside another chat whose endpoint opts out (env_sanitize scrubs that
      # path) or from a stale shell export. Claude Code treats any non-empty
      # value as off, so an empty string re-enables caching for THIS endpoint
      # without touching the daemon env (2026-12-13: the local Qwen chat
      # reported cr 0 on every card for exactly this reason).
      env["DISABLE_PROMPT_CACHING"] = ""
      for key in list(os.environ):
        if key.startswith("DISABLE_PROMPT_CACHING_"):
          env[key] = ""

    # When pointing at a third-party Anthropic-compatible endpoint, the
    # remote almost certainly does not understand the canonical Claude
    # slugs ("claude-opus-4-7", etc.) — neither for the primary request
    # nor for Claude Code's internal subagent / tier routing. Fan the
    # user-supplied --model out to every routing knob so all internal
    # paths use the same third-party slug. setdefault preserves any
    # explicit overrides the user already set in their shell env.
    if self._endpoint.base_url and model and model != "default":
      env.setdefault("ANTHROPIC_MODEL", model)
      env.setdefault("ANTHROPIC_DEFAULT_OPUS_MODEL", model)
      env.setdefault("ANTHROPIC_DEFAULT_SONNET_MODEL", model)
      env.setdefault("ANTHROPIC_DEFAULT_HAIKU_MODEL", model)
      env.setdefault("CLAUDE_CODE_SUBAGENT_MODEL", model)
    return env

  def _build_fork_options(
    self, project_dir: str, model: str, resume: str = "",
  ) -> object:
    """Options for a branch (see _FORK_DIRECTIVE and friends).

    cwd is the fork's own workspace (or, read-only, a private scratch dir) —
    never the project. A DEFAULT (`full_access`) branch inherits the parent
    session's settings: the same permission mode, settings sources and no OS
    sandbox, so it can do whatever the main chat can while working in its own
    checkout; the project is read-only to it by INSTRUCTION (the directive).
    An `/fork --isolated` branch re-enables the OS sandbox (the project is
    physically read-only; reads/Read/Grep/Glob still work on absolute project
    paths), permission-gates Write/Edit with `_build_fork_write_guard` (so it
    runs `default` mode) and loads NO settings sources — a user-level
    permission allowlist must not be able to pre-approve its way past that
    guard. In both modes the extra writable root is this worktree's own git
    dir — never the repo's shared objects/refs/logs (a fork could rewrite a
    real branch) and never its hooks or config.
    """
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
    from claude_agent_sdk.types import PermissionMode

    ws = self._workspace
    writable = ws is not None
    full_access = bool(ws is not None and ws.full_access)
    # `resume` is the transcript this connect actually continues: empty for a
    # `--fresh` branch (and for a branch `/clear`, which starts blank), the
    # parent id on an inherited fork's first connect, the fork's own id after.
    context = (_FORK_CONTEXT_INHERITED if (self._fork_parent_id and resume)
               else _FORK_CONTEXT_FRESH)
    if self._workspace is not None:
      tracking = (
        f"on branch `{self._workspace.branch}`"
        if self._workspace.branch else
        "(no git branch — this project is not a git repository)")
      template = (
        _FORK_INHERIT_DIRECTIVE if self._workspace.full_access
        else _FORK_WRITE_DIRECTIVE)
      fork_note = template.format(
        project=project_dir, workspace=self._workspace.path,
        tracking=tracking, context=context)
    else:
      fork_note = _FORK_DIRECTIVE.format(
        project=project_dir, scratch=self._scratch_dir, context=context)

    agent_prompt = f"{self._build_agent_prompt()}\n\n{fork_note}"

    def _stderr_handler(line: str) -> None:
      self._record_stderr("fork-stderr", line)

    allowed = list(_FORK_ALLOWED_TOOLS)
    if full_access:
      # A DEFAULT branch works like the main chat, so the file mutators are
      # ordinary tools rather than guarded ones, and the capabilities the
      # chat has (skills, MCP servers) are there too.
      allowed.extend(_FORK_WRITE_TOOLS)
      allowed.extend(_FORK_INHERIT_TOOLS)
    if writable:
      denied = [*(_FORK_INHERIT_DENIED_TOOLS if full_access
                  else _FORK_DENIED_TOOLS), *_CRON_DISALLOWED_TOOLS]
    else:
      denied = list(_FORK_DISALLOWED_TOOLS)
    opts: dict[str, object] = dict(
      allowed_tools=allowed,
      disallowed_tools=denied,
      # A branch cannot render an interactive permission prompt, so it runs
      # with no approval gate. That is only honest when the parent had none
      # either: `full_access_refusal()` refuses an inheriting branch in a
      # session that asks for approval, so a `default`/`plan` parent never
      # reaches this line with `full_access` set. `bypassPermissions` is also
      # what makes the inherited (unguarded) Write/Edit work.
      permission_mode=cast(PermissionMode, "bypassPermissions"),
      # An ISOLATED branch loads NO settings sources: a user-level
      # `permissions.allow: ["Write"]` would pre-approve Write and the call
      # would never reach can_use_tool — the path guard is the ONLY thing
      # confining its edits. The default branch inherits the main turn's
      # settings sources, like the rest of its settings.
      setting_sources=(
        list(_MAIN_SETTING_SOURCES) if full_access else []),
      system_prompt={
        "type": "preset",
        "preset": "claude_code",
        "append": agent_prompt,
      },
      cwd=self._fork_cwd(),
      model=None if model == "default" else model,
      env=self._build_env(project_dir, model),
      cli_path=resolve_claude_cli().path or None,
      stderr=_stderr_handler,
      hooks={
        # Every fork needs these matchers: without the WebSearch one the
        # gateway would FAKE results, and without the Monitor one the CLI
        # would spawn the watch as its own child instead of the daemon owning
        # it. A default branch's armer is installed by ForkManager.open; an
        # isolated / read-only branch has none and is denied there.
        "PreToolUse": [
          HookMatcher(matcher="Monitor", hooks=[self._on_fork_tool_use]),
          HookMatcher(matcher="WebSearch", hooks=[self._on_fork_tool_use]),
        ],
        "PreCompact": [HookMatcher(hooks=[self._on_pre_compact])],
      },
      max_buffer_size=16 * 1024 * 1024,
    )
    if writable and not full_access:
      # `/fork --isolated`: Write/Edit are NOT pre-approved — they must reach
      # can_use_tool so the path guard can confine them to the workspace, and
      # `default` (rather than bypass) is what makes the CLI consult it.
      opts["permission_mode"] = cast(PermissionMode, "default")
      opts["can_use_tool"] = _build_fork_write_guard(
        self._workspace.path, project_dir)
    if not full_access:
      # `--isolated` (and the read-only /consult): the OS sandbox IS the
      # confinement, so declare it, with Bash auto-approved inside it.
      opts["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True}
    # A DEFAULT branch passes NO `sandbox` key at all — exactly like the main
    # turn (`_build_options`). Passing `{"enabled": False}` would not be
    # inheritance: the SDK turns the key into inline `--settings`, which
    # OVERRIDES a user/project `sandbox.enabled: true`, so a branch would run
    # unsandboxed while its parent (run with that settings file) is
    # sandboxed. Omit it and whatever the inherited settings say applies.
    if writable and self._workspace is not None and self._workspace.add_dirs:
      # The worktree's own git dir (its index/HEAD/locks) must be writable
      # for `git status`-style commands. The repo's shared refs/objects are
      # read-only to the fork on purpose: they are the user's history.
      opts["add_dirs"] = list(self._workspace.add_dirs)
    if resume:
      opts["resume"] = resume
      # Branch from the parent transcript on first connect (and on any
      # reconnect that still resumes the parent); once the fork's own
      # session id materialises, resume != parent and we stop re-forking.
      if self._fork_parent_id and resume == self._fork_parent_id:
        opts["fork_session"] = True
    self._set_effort_options(opts)
    # What this branch ACTUALLY runs with. `mode=` (logged by ForkManager)
    # reports the flag the user typed; this reports the SDK options those
    # flags produced, so a regression that drops the sandbox key or flips the
    # permission mode is visible to `e2e --fork` on the live path instead of
    # only to a unit test.
    log.info(
      "fork confinement: sandbox=%s permission=%s settings=%s",
      "on" if opts.get("sandbox") else "inherited",
      opts.get("permission_mode"),
      ",".join(cast(list[str], opts.get("setting_sources") or [])) or "none")
    return ClaudeAgentOptions(**opts)

  def _build_options(self, project_dir: str, model: str, resume: str = "") -> object:
    if self._read_only:
      return self._build_fork_options(project_dir, model, resume=resume)

    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
    from claude_agent_sdk.types import PermissionMode

    agent_prompt = self._build_agent_prompt()

    env = self._build_env(project_dir, model)

    from claude_agent_sdk import PermissionResultAllow

    # AskUserQuestion is a built-in tool with shouldDefer=true,
    # requiresUserInteraction=true. Without a can_use_tool hook in headless
    # SDK mode it executes with empty `answers` and the model gets nothing —
    # which is the "skill silently exits without asking" failure mode.
    # We always attach an askq handler so AskUserQuestion can render to Lark
    # regardless of permission_mode. In bypass mode the dispatcher allows
    # everything else; in non-bypass mode it delegates to the regular
    # permission handler.
    askq_handler = build_ask_user_question_handler(
      self._credentials, self._chat_id, self._channel)
    perm_handler = None
    if self._permission_mode != "bypassPermissions":
      perm_handler = build_permission_handler(
        self._credentials, self._chat_id, self._db, self._channel)

    async def _can_use_tool(
      tool_name: str,
      tool_input: JsonObject,
      context: object,
    ) -> object:
      if tool_name == "AskUserQuestion":
        return await cast(Awaitable[object], askq_handler(tool_name, tool_input, context))
      if perm_handler is not None:
        return await cast(Awaitable[object], perm_handler(tool_name, tool_input, context))
      return PermissionResultAllow()

    def _stderr_handler(line: str) -> None:
      self._record_stderr("sdk-stderr", line)

    opts: dict[str, object] = dict(
      allowed_tools=[
        "Agent", "Skill", "Read", "Write", "Edit", "NotebookEdit",
        "Bash", "BashOutput", "KillShell",
        "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite",
        "AskUserQuestion",
        "mcp__*",
      ],
      disallowed_tools=list(_CRON_DISALLOWED_TOOLS),
      setting_sources=list(_MAIN_SETTING_SOURCES),
      permission_mode=cast(PermissionMode, self._permission_mode),
      system_prompt={
        "type": "preset",
        "preset": "claude_code",
        "append": agent_prompt,
      },
      cwd=project_dir,
      model=None if model == "default" else model,
      env=env,
      cli_path=resolve_claude_cli().path or None,
      stderr=_stderr_handler,
      # PreCompact fires before the CLI starts summarising context. Without
      # it, the user sees a silent 10-60s working-card stall mid-turn; with
      # it we surface CompactStartedEvent and the host can render a banner.
      # The matching completion arrives on the message stream as
      # SystemMessage(subtype="compact_boundary"); see turn.py.
      hooks={
        "PreCompact": [HookMatcher(hooks=[self._on_pre_compact])],
        # Cap concurrent Monitors at MAX_LIVE_MONITORS. The matcher keeps the
        # callback off every other tool call, so ordinary Bash/Read traffic
        # pays nothing.
        "PreToolUse": [
          HookMatcher(matcher="Monitor", hooks=[self._on_pre_tool_use]),
          HookMatcher(matcher="WebSearch", hooks=[self._on_pre_tool_use]),
        ],
      },
      can_use_tool=_can_use_tool,
      # Single stream_json messages can exceed the SDK's 1 MB default when
      # a tool result (large file read, heavy bash output) lands in one chunk.
      # Raise to 16 MB so the reader doesn't kill the turn with a decode error.
      max_buffer_size=16 * 1024 * 1024,
      # Stage C (CARDKIT_PLAN.md): forward the model's token stream so the
      # answer can be shown as it is ACTUALLY produced (AnswerDeltaEvent →
      # channel.live_turn_answer). This adds no latency: the host consumes
      # the same stream it already reads, and a gateway that ignores the
      # flag just yields no StreamEvents — the answer then lands in one step.
      include_partial_messages=True,
    )
    if resume:
      opts["resume"] = resume
    self._set_effort_options(opts)

    return ClaudeAgentOptions(**opts)
