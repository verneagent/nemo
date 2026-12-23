"""Built-in agent commands — dispatched before SDK processing."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .types import JsonObject
from .version import get_version_info as nemo_version_info


_EFFORT_LEVELS = ("low", "medium", "high", "max")


def _package_version(name: str) -> str:
  try:
    return version(name)
  except PackageNotFoundError:
    return "not installed"


def _cli_version(command: str) -> str:
  exe = shutil.which(command)
  if not exe:
    return "not found"
  try:
    result = subprocess.run(
      [exe, "--version"],
      capture_output=True,
      text=True,
      timeout=3,
    )
  except (OSError, subprocess.TimeoutExpired) as exc:
    return f"unavailable ({type(exc).__name__})"
  output = (result.stdout or result.stderr).strip()
  if result.returncode != 0:
    return f"unavailable (exit {result.returncode})"
  return output or "unknown"


def _sidecar_dependency_version(package_json: Path, dependency: str) -> str:
  import json

  try:
    data = json.loads(package_json.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError):
    return "unknown"
  deps = data.get("dependencies", {}) if isinstance(data, dict) else {}
  raw = deps.get(dependency, "") if isinstance(deps, dict) else ""
  return str(raw) if isinstance(raw, str) and raw else "unknown"


def format_version_report() -> str:
  """Return local Nemo/agent runtime versions without touching any LLM."""
  from .claude_agent import resolve_claude_cli

  claude_cli = resolve_claude_cli()
  if claude_cli.path:
    claude_version = ".".join(map(str, claude_cli.version))
    claude_runtime = f"`{claude_version}` ({claude_cli.source}, `{claude_cli.path}`)"
  else:
    claude_runtime = claude_cli.source
  root = Path(__file__).resolve().parent
  codex_package = root / "codex_sidecar" / "package.json"
  opencode_package = root / "opencode_sidecar" / "package.json"
  nemo_info = nemo_version_info()
  metadata_note = ""
  if nemo_info.metadata_version and nemo_info.metadata_version != nemo_info.version:
    metadata_note = f", metadata `{nemo_info.metadata_version}`"
  path_note = f", path `{nemo_info.path}`" if nemo_info.path else ""
  return (
    "**Versions**\n\n"
    f"- Nemo: `{nemo_info.version}` ({nemo_info.source}{path_note}{metadata_note})\n"
    f"- Claude: SDK-selected CLI {claude_runtime}, SDK "
    f"`{_package_version('claude-agent-sdk')}`\n"
    f"- Claude CLI mode: PATH `{_cli_version('claude')}`\n"
    f"- Codex: CLI `{_cli_version('codex')}`, sidecar SDK "
    f"`{_sidecar_dependency_version(codex_package, '@openai/codex-sdk')}`\n"
    f"- OpenCode: CLI `{_cli_version('opencode')}`, sidecar SDK "
    f"`{_sidecar_dependency_version(opencode_package, '@opencode-ai/sdk')}`"
  )


def _format_model_catalog(catalog) -> str:
  """Render a ModelCatalog as a markdown block grouped by visibility + aliases."""
  lines: list[str] = []
  if catalog.visible:
    lines.append("Available: " + ", ".join(f"`{m}`" for m in catalog.visible))
  if getattr(catalog, "api_only", ()):
    lines.append(
      "API-only (ChatGPT account rejects these): "
      + ", ".join(f"`{m}`" for m in catalog.api_only)
    )
  if catalog.hidden:
    lines.append("Legacy: " + ", ".join(f"`{m}`" for m in catalog.hidden))
  if catalog.aliases:
    pairs = ", ".join(f"`{a}` → `{full}`" for a, full in catalog.aliases.items())
    lines.append("Aliases: " + pairs)
  if getattr(catalog, "note", ""):
    lines.append("Note: " + catalog.note)
  return "\n".join(lines) if lines else "(no models configured)"

# What each effort level actually does per agent kind.
_EFFORT_DETAIL: dict[str, dict[str, str]] = {
  "claude": {
    "": "high (SDK default)",
    "low": "low effort",
    "medium": "medium effort",
    "high": "high effort",
    "max": "max effort (no token cap)",
  },
  "codex": {
    "": "medium in Codex",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high (Codex tops out at high)",
  },
  "opencode": {
    "": "normal reasoning",
    "low": "lighter prompt guidance",
    "medium": "default",
    "high": "stronger prompt guidance",
    "max": "stronger prompt guidance (max → high)",
  },
}


class AgentContext:
  """Minimal context for command handlers."""

  def __init__(self, model: str, project_dir: str, start_time: float):
    from .agent_factory import AgentKind
    self.model = model
    self.project_dir = project_dir
    self.start_time = start_time
    self.msg_count = 0
    self.total_cost = 0.0
    self.effort = ""
    self.agent: AgentKind = "claude"
    self.context_usage: JsonObject = {}
    self.context_updated_at = 0.0
    self.context_source = ""
    self.compact_pre_tokens = 0
    self.compact_post_tokens = 0
    self.compact_updated_at = 0.0

  def record_context_usage(
    self,
    usage: JsonObject,
    *,
    source: str = "last completed turn",
    updated_at: float | None = None,
  ) -> None:
    self.context_usage = dict(usage)
    self.context_source = source
    self.context_updated_at = updated_at if updated_at is not None else time.time()

  def record_compact(
    self,
    pre_tokens: int,
    post_tokens: int,
    *,
    updated_at: float | None = None,
  ) -> None:
    self.compact_pre_tokens = pre_tokens
    self.compact_post_tokens = post_tokens
    self.compact_updated_at = updated_at if updated_at is not None else time.time()

  def clear_context_usage(self) -> None:
    self.context_usage = {}
    self.context_updated_at = 0.0
    self.context_source = ""
    self.compact_pre_tokens = 0
    self.compact_post_tokens = 0
    self.compact_updated_at = 0.0


def _int_value(value: object) -> int:
  if isinstance(value, bool):
    return 0
  if isinstance(value, int):
    return value
  if isinstance(value, float):
    return int(value)
  if isinstance(value, str):
    try:
      return int(value)
    except ValueError:
      return 0
  return 0


def _format_token_count(value: int) -> str:
  return f"{value:,}" if value > 0 else "unknown"


def _format_token_snapshot(ctx: AgentContext) -> str:
  if not ctx.context_usage and not ctx.compact_pre_tokens:
    return (
      "Tokens: **unknown**\n\n"
      "No token snapshot has been reported yet. Run one turn first; "
      "Nemo will show the last usage snapshot after the SDK reports it."
    )

  input_tokens = _int_value(ctx.context_usage.get("input_tokens"))
  output_tokens = _int_value(ctx.context_usage.get("output_tokens"))
  # Canonical schema (turn.canonical_usage) reports cache reads as
  # cache_read_input_tokens; fall back to the legacy codex key for old snapshots.
  cached_tokens = (_int_value(ctx.context_usage.get("cache_read_input_tokens"))
                   or _int_value(ctx.context_usage.get("cached_input_tokens")))
  total_tokens = _int_value(ctx.context_usage.get("total_tokens"))
  current_tokens = total_tokens or input_tokens
  context_window = _int_value(ctx.context_usage.get("context_window"))

  lines = ["**Tokens**"]
  lines.append(f"- Current: **{_format_token_count(current_tokens)} tokens**")
  if context_window:
    pct = current_tokens / context_window * 100 if current_tokens else 0
    lines.append(f"- Window: {context_window:,} tokens ({pct:.1f}%)")
  else:
    lines.append("- Window: unknown")
  if input_tokens:
    lines.append(f"- Last input: {input_tokens:,}")
  if output_tokens:
    lines.append(f"- Last output: {output_tokens:,}")
  if cached_tokens:
    lines.append(f"- Cached input: {cached_tokens:,}")
  if ctx.context_source:
    lines.append(f"- Source: {ctx.context_source}")
  if ctx.context_updated_at:
    lines.append(f"- Updated: {time.strftime('%H:%M:%S', time.localtime(ctx.context_updated_at))}")
  if ctx.compact_pre_tokens:
    if ctx.compact_post_tokens:
      lines.append(
        f"- Last compact: {ctx.compact_pre_tokens:,} → "
        f"{ctx.compact_post_tokens:,}"
      )
    else:
      lines.append(f"- Last compact: {ctx.compact_pre_tokens:,}")
  return "\n".join(lines)


# Slash commands an SDK adapter executes NATIVELY when the exact command line
# arrives as a turn prompt. The claude SDK CLI recognises local slash commands
# in its stream-json input pump (the same dispatcher the interactive CLI uses),
# so /compact must reach it verbatim as its own turn instead of being answered
# by the host or steered into a running turn.
_NATIVE_PROMPT_COMMANDS: dict[str, frozenset[str]] = {
  "claude": frozenset({"/compact"}),
}


def _supports_native_prompt_command(agent: str, command: str) -> bool:
  """Whether ``agent`` executes ``command`` itself when it arrives as a prompt."""
  return command in _NATIVE_PROMPT_COMMANDS.get(agent, frozenset())


def native_prompt_command(text: str, agent: str) -> str | None:
  """Return the canonical slash command line if ``text`` is an agent-native
  command the host must deliver verbatim as a turn prompt, else ``None``."""
  candidate = text.strip().lower()
  if candidate and _supports_native_prompt_command(agent, candidate):
    return candidate
  return None


# Each handler returns (handled: bool, response_text: str | None).
# If handled=True the main loop skips SDK processing.
# Special responses starting with __ are action codes handled by agent.py.


def try_dispatch(
  text: str, ctx: AgentContext, *, internal: bool = False,
) -> tuple[bool, str | None]:
  """Check text against all commands. Returns (handled, response).

  ``internal`` marks a message the daemon synthesised itself (the /model
  and /agent pickers push an internal ``/model <name>`` back into the
  loop after Submit). Only an internal ``/model <name>`` is a *selection*;
  a user typing ``/model <text>`` means "filter the picker".
  """
  t = text.strip().lower()
  if not t.startswith("/"):
    return False, None

  # /clear
  if t == "/clear":
    return True, "__clear__"

  # /undo-clear — restore the SDK session id that was active just before
  # the most recent /clear. Only works while the daemon is alive (the
  # previous id is held in process memory; not persisted to DB).
  if t in ("/undo-clear", "/undoclear", "/undo"):
    return True, "__undo_clear__"

  # /model
  if t.startswith("/model"):
    from .agent_factory import is_model_compatible, model_catalog_for_agent
    parts = text.strip().split(None, 1)
    if len(parts) >= 2:
      arg = parts[1].strip()
      if not internal:
        # Trailing text is a FILTER, not a selection: it narrows the
        # picker to matching models instead of switching outright. A
        # partial name used to be rejected as "Unknown model"; now it
        # opens the picker showing what it matches.
        return True, f"__model_picker__:{arg}"
      # Internal synthetic message from the picker's Submit handler —
      # this one really is a selection.
      if not is_model_compatible(ctx.agent, arg, ctx.project_dir):
        catalog = model_catalog_for_agent(ctx.agent, ctx.project_dir)
        listing = _format_model_catalog(catalog)
        return True, (
          f"Unknown model `{arg}` for agent **{ctx.agent}**.\n\n"
          f"{listing}"
        )
      return True, f"__model__:{arg}"
    # No argument — emit an interactive picker card. The main loop
    # builds the option list (so the card stays in sync with whatever
    # model_catalog_for_agent returns at click time) and sends the
    # actual card; here we only signal the action.
    return True, "__model_picker__"

  # /agent
  if t.startswith("/agent"):
    from .agent_factory import AGENT_KINDS, default_model_for_agent
    parts = text.strip().split(None, 1)
    if len(parts) >= 2:
      arg = parts[1].strip().lower()
      if arg not in AGENT_KINDS:
        opts = "|".join(sorted(AGENT_KINDS))
        return True, f"Unknown agent `{arg}`. Use `/agent {opts}`."
      if arg == ctx.agent:
        return True, f"Already on agent **{ctx.agent}**."
      default_model = default_model_for_agent(arg)  # type: ignore[arg-type]
      return True, f"__agent__:{arg}:{default_model}"
    # No argument — emit an interactive picker card (mirrors /model). The main
    # loop builds the option list and sends the actual card; here we only
    # signal the action so the picker stays in sync with whatever the
    # registry exposes at click time.
    return True, "__agent_picker__"

  # /effort
  if t.startswith("/effort"):
    parts = text.strip().split(None, 1)
    if len(parts) >= 2:
      arg = parts[1].strip().lower()
      if arg in ("off", "none", "clear", "default"):
        return True, "__effort__:"
      if arg in _EFFORT_LEVELS:
        return True, f"__effort__:{arg}"
      return True, (
        f"Unknown effort level: `{arg}`. "
        f"Use `/effort low|medium|high|max|default`."
      )
    current = ctx.effort or "default"
    detail_map = _EFFORT_DETAIL.get(ctx.agent, {})
    detail = detail_map.get(ctx.effort, "")
    hint = f" — {detail}" if detail else ""
    return True, (
      f"Current effort: **{current}**{hint}\n\n"
      f"Usage: `/effort low|medium|high|max|default`"
    )

  # /btw <question> — side question. Read-only, single response, runs in a
  # forked copy of the session so it NEVER enters conversation history, and
  # does NOT interrupt a running turn. Mirrors Claude Code's `/btw`.
  # Require the leading slash: bare "btw" is far too common in casual
  # follow-ups ("btw, also fix X") to safely hijack as a command.
  btw_m = re.match(
    r"^/btw(?:\s+(.+))?$",
    text.strip(),
    re.IGNORECASE | re.DOTALL,
  )
  if btw_m:
    question = (btw_m.group(1) or "").strip()
    if not question:
      return True, (
        "Usage: `/btw <question>` — ask a quick, read-only question about "
        "the current work. The answer is ephemeral (never enters "
        "conversation history) and does not interrupt a running turn. "
        "Claude agent only."
      )
    return True, f"__btw__:{question}"

  # /fork <prompt> — open a WRITABLE branch in a Lark sub-thread (Claude or
  # Codex). Writes go into its own git worktree snapshot of the current state,
  # on branch `nemo/fork-<id>`, so it can edit/test without racing the main
  # conversation. Requires a git repository; a non-git project has no branch
  # to review or merge, so it is REFUSED and pointed at /consult (the
  # read-only branch). `/fork close` ends it.
  fork_m = re.match(
    r"^/fork(?:\s+(.+))?$",
    text.strip(),
    re.IGNORECASE | re.DOTALL,
  )
  if fork_m:
    arg = (fork_m.group(1) or "").strip()
    # Flags are stripped BEFORE the `close` check: `/fork --isolated close`
    # must close, not open a branch whose prompt is the word "close" (which
    # is exactly what happened — a worktree and an SDK subprocess for a
    # one-word prompt, the opposite of the request).
    fresh, isolated, arg = strip_branch_flags(arg)
    if arg.lower() == "close":
      return True, "__fork_close__"
    if not arg:
      return True, (
        "Usage: `/fork <prompt>` — open a writable branch in a Lark "
        "sub-thread. It shares the current conversation context and inherits "
        "this session's settings (permission mode, sandbox, tools), and works "
        "in its own git worktree of the project, so it can edit and run "
        "tests without racing your main workspace. Changes stay on branch "
        "`nemo/fork-…` when you close it; nothing is merged automatically. "
        "Requires a git repository — use `/consult` for a read-only branch. "
        "`/fork close` ends it. Claude or Codex agent.\n\n"
        "Prefix `--fresh` to start the branch from a CLEAN context — it gets "
        "the project snapshot but none of this conversation.\n\n"
        "Prefix `--isolated` (alias `--safe`) to put the branch back in the "
        "OS sandbox with edits confined to its checkout — the project stays "
        "read-only by the OS, not just by instruction."
      )
    return True, f"{fork_kind(writable=True, fresh=fresh, isolated=isolated)}:{arg}"

  # /forks — list this chat's branches. Note the plural is a DIFFERENT command:
  # `^/fork(?:\s+(.+))?$` cannot match "/forks" (the "s" is neither whitespace
  # nor the end), so the two never compete for one input.
  if re.match(r"^/forks$", text.strip(), re.IGNORECASE):
    return True, "__forks__"

  # /consult <prompt> — the read-only branch: same context, same tools, but
  # it can only READ the project (no edits, sandboxed). Useful for reviewing,
  # debugging, or a second opinion without giving it write access.
  consult_m = re.match(
    r"^/consult(?:\s+(.+))?$",
    text.strip(),
    re.IGNORECASE | re.DOTALL,
  )
  if consult_m:
    arg = (consult_m.group(1) or "").strip()
    # See `/fork`: a flag-prefixed close still closes.
    fresh, arg = strip_fresh_flag(arg)
    if arg.lower() == "close":
      return True, "__fork_close__"
    if not arg:
      return True, (
        "Usage: `/consult <prompt>` — open a READ-ONLY branch in a Lark "
        "sub-thread. It shares the current conversation context and has "
        "tools, but cannot modify project files (sandboxed). Multi-turn — "
        "keep replying in the thread. `/consult close` ends it. Claude or "
        "Codex agent. Prefix `--fresh` to start it from a clean context "
        "instead of this conversation.")
    # One source for the wire token: `fork_kind` (and `parse_fork_kind`).
    kind = fork_kind(writable=False, fresh=fresh, isolated=False)
    return True, f"{kind}:{arg}"

  # /esc — bare cancels the current turn; with trailing text, cancel then
  # send the text as a new message (case preserved from the original input).
  esc_m = re.match(
    r"^/esc(?:\s+(.+))?$",
    text.strip(),
    re.IGNORECASE | re.DOTALL,
  )
  if esc_m:
    follow_up = (esc_m.group(1) or "").strip()
    if follow_up:
      return True, f"__esc__:{follow_up}"
    return True, "__esc__"

  # /queue <message> — force a follow-up to run after the current turn. During
  # an active turn this explicitly bypasses steering/absorb, even if the
  # current agent supports it.
  queue_m = re.match(
    r"^/queue(?:\s+(.+))?$",
    text.strip(),
    re.IGNORECASE | re.DOTALL,
  )
  if queue_m:
    follow_up = (queue_m.group(1) or "").strip()
    if follow_up:
      return True, f"__queue__:{follow_up}"
    return True, (
      "Usage: `/queue <message>` — run `<message>` after the current turn "
      "instead of steering it into the running turn."
    )

  # /cd
  if t.startswith("/cd "):
    parts = text.strip().split(None, 1)
    if len(parts) >= 2:
      new_dir = os.path.expanduser(parts[1].strip())
      if os.path.isdir(new_dir):
        return True, f"__cd__:{os.path.abspath(new_dir)}"
      return True, f"Directory not found: `{new_dir}`"
    return True, None

  # /ping
  if t == "/ping":
    uptime = int(time.time() - ctx.start_time)
    h, m = divmod(uptime, 3600)
    mins, secs = divmod(m, 60)
    return True, (
      f"🏓 Pong!\n"
      f"- Model: **{ctx.model}**\n"
      f"- Uptime: {h}h {mins}m {secs}s\n"
      f"- Messages: {ctx.msg_count}\n"
      f"- Cost: ${ctx.total_cost:.4f}\n"
      f"- CWD: `{ctx.project_dir}`"
    )

  # /cost
  if t == "/cost":
    return True, (
      f"💰 Session Cost\n"
      f"- Total: **${ctx.total_cost:.4f}**\n"
      f"- Messages: {ctx.msg_count}\n"
      f"- Model: {ctx.model}"
    )

  # /usage
  if t == "/usage":
    # claude-cli drives the real interactive TUI, which has a rich /usage
    # dashboard — forward to it (handled in agent.py via the __forward__ sentinel).
    if ctx.agent == "claude-cli":
      return True, "__forward__:/usage"
    if ctx.agent == "claude":
      return True, "Plan usage: [claude.ai/settings/usage](https://claude.ai/settings/usage)"
    if ctx.agent == "opencode":
      return True, "Usage is agent-specific under OpenCode. Run `opencode stats` locally for totals."
    return True, "Usage is agent-specific. Check the local CLI/account UI for totals."

  # /compact — claude-cli forwards to the live TUI's native command; the SDK
  # `claude` agent runs its CLI in-process and recognises /compact natively
  # when it arrives verbatim as a prompt, so the host lets it through (see
  # native_prompt_command and the main loop's exact-prompt path). Other agents
  # have no equivalent host action.
  if t == "/compact":
    if ctx.agent == "claude-cli":
      return True, "__forward__:/compact"
    if _supports_native_prompt_command(ctx.agent, "/compact"):
      return False, None
    return True, ("`/compact` is only available with the `claude` and "
                  "`claude-cli` agents (they use the Claude CLI's own context "
                  "compaction).")

  # /tokens
  if t == "/tokens":
    return True, _format_token_snapshot(ctx)

  # /version
  if t == "/version":
    return True, "__version__"

  # /pid
  if t == "/pid":
    return True, f"Nemo PID: `{os.getpid()}`"

  # /restart — replace this daemon process with a fresh nemo invocation.
  if t == "/restart":
    return True, "__restart__"

  # /upgrade check — check PyPI without installing.
  if t == "/upgrade check":
    return True, "__upgrade_check__"

  # /upgrade — pipx upgrade captain-nemo, then restart if successful.
  if t == "/upgrade":
    return True, "__upgrade__"

  # /help
  if t == "/help":
    from .agent_factory import AGENT_KINDS
    _agent_opts = "\\|".join(sorted(AGENT_KINDS))
    rows = [
      ("/model", "Pick a model"),
      ("/model <filter>", "Pick a model matching <filter>"),
      ("/agent", "Show current agent"),
      (f"/agent <{_agent_opts}>",
       "Switch coding agent (resets to its default model)"),
      ("/effort", "Show current reasoning effort"),
      ("/effort <low\\|medium\\|high\\|max\\|default>", "Set reasoning effort"),
      ("/clear", "Reset conversation"),
      ("/undo-clear", "Restore session from last `/clear` (in-memory only)"),
      ("/cd <dir>", "Change working directory"),
      ("/esc", "Cancel current operation"),
      ("/esc <text>", "Cancel and send `<text>` as the next message"),
      ("/queue <message>",
       "Queue `<message>` after the current turn; never steer it into a "
       "running turn"),
      ("/btw <question>",
       "Read-only side question; ephemeral, never enters history, doesn't "
       "interrupt the turn (Claude only)"),
      ("/fork <prompt>",
       "Open a **writable** branch in a sub-thread: shares context, has tools "
       "(incl. Bash), and works in its own git worktree of the project — it "
       "can edit/test there without touching your main workspace. Changes "
       "stay on branch `nemo/fork-…`; nothing is merged automatically. "
       "Requires a git repo. Inherits this session's settings; "
       "`/fork --isolated` puts it in the OS sandbox instead. "
       "`/fork --fresh <prompt>` starts it with a clean context. Multi-turn; "
       "`/fork close` to end (Claude/Codex)"),
      ("/forks",
       "List this chat's branches, **forks and consults in separate sections** "
       "— live and closed-awaiting-a-decision — each with a link into its "
       "own thread"),
      ("/consult <prompt>",
       "Open a **read-only** branch in a sub-thread: shares context and tools "
       "but cannot modify project files. `/consult --fresh <prompt>` starts "
       "it with a clean context. Multi-turn; `/consult close` to end "
       "(Claude/Codex)"),
      ("/ping", "Status check"),
      ("/cost", "Session API cost"),
      ("/usage", "Plan usage limits"),
      ("/tokens", "Last known context token snapshot"),
      ("/version", "Nemo and coding-agent versions, including Codex sidecar health"),
      ("/pid", "Current Nemo process ID"),
      ("/restart", "Restart this Nemo daemon"),
      ("/upgrade check", "Check for a newer Nemo release and Codex sidecar drift"),
      ("/upgrade", "Run `pipx upgrade captain-nemo`, then restart"),
      ("/mention", "Toggle @mention requirement"),
      ("/name <name>", "Rename this group"),
      ("/norm", "Manage group norms"),
      ("/guest", "Manage guests"),
      ("/diag", "Run diagnostics"),
      ("/session list", "List past sessions in this project"),
      ("/session info [uuid]",
       "Show session metadata plus first and last messages"),
      ("/session recall [uuid\\|keyword]",
       "Recall a past session (uuid → direct; keyword → pick from sessions "
       "mentioning it; nothing → pick from all)"),
      ("/session rm <uuid>", "Remove one past session"),
      ("/session purge [uuid]",
       "Remove sessions older than uuid, or all except current"),
      ("/exit", "Stop agent, keep group"),
      ("/dissolve", "Stop agent, dissolve group"),
      ("/help", "This help"),
      ("/autoapprove", "Toggle auto-approve"),
      ("/autoesc", "Toggle auto-cancel current turn on new message"),
    ]
    table = "\n".join(
      f"| `{cmd}` | {desc} | {branch_usage(cmd)} |" for cmd, desc in rows)
    return True, (
      "**Agent Commands**\n\n"
      "| Command | Description | In branch |\n"
      "|---|---|---|\n"
      f"{table}\n\n"
      "**In branch** = usable inside a `/fork` / `/consult` thread. "
      "❌ means the branch refuses it — send it in the main chat. "
      "A branch cannot open another branch, so `/fork`/`/consult` there "
      "only accept `close`.")

  # /norm
  if t.startswith("/norm"):
    parts = text.strip().split(None, 3)
    if len(parts) >= 2:
      sub = parts[1].lower()
      if sub == "list":
        return True, "__norm_list__"
      if sub == "add" and len(parts) >= 4:
        return True, f"__norm_add__:{parts[2]}:{parts[3]}"
      if sub == "remove" and len(parts) >= 3:
        return True, f"__norm_remove__:{parts[2]}"
    return True, (
      "**Norm Commands**\n\n"
      "| Command | Description |\n"
      "|---|---|\n"
      "| `/norm add <name> <text>` | Add or update a norm |\n"
      "| `/norm remove <name>` | Remove a norm |\n"
      "| `/norm list` | List all norms |"
    )

  # /mention
  if t == "/mention":
    return True, "__mention_toggle__"
  if t == "/mention on":
    return True, "__mention__:on"
  if t == "/mention off":
    return True, "__mention__:off"

  # /name <new name>
  if t.startswith("/name"):
    parts = text.strip().split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
      return True, "Usage: `/name <new group name>`"
    new_name = parts[1].strip()
    return True, f"__name__:{new_name}"

  # /diag
  if t == "/diag":
    return True, "__diag__"

  # /autoapprove
  if t == "/autoapprove":
    return True, "__autoapprove_toggle__"
  if re.match(r"/(?:auto[\s\-]*approve|autoapprove)\s+(on|off)", t):
    enabled = "on" in t.split()[-1]
    return True, f"__autoapprove__:{'on' if enabled else 'off'}"

  # /autoesc — when on, a new user message during an in-flight turn
  # automatically cancels (esc) the running turn and starts a new one.
  if t == "/autoesc":
    return True, "__autoesc_toggle__"
  if re.match(r"/(?:auto[\s\-]*esc|autoesc)\s+(on|off)", t):
    enabled = "on" in t.split()[-1]
    return True, f"__autoesc__:{'on' if enabled else 'off'}"

  # /guest
  if t.startswith("/guest"):
    parts = text.strip().split()
    if len(parts) < 2:
      return True, (
        "**Guest Commands**\n\n"
        "| Command | Description |\n"
        "|---|---|\n"
        "| `/guest list` | List all guests |\n"
        "| `/guest add <name> [coowner]` | Add a guest (optionally as coowner) |\n"
        "| `/guest add all [coowner]` | Add every member (except operator) |\n"
        "| `/guest remove <name>` | Remove a guest |"
      )
    sub = parts[1].strip().lower()
    if sub == "list":
      return True, "__guest_list__"
    if sub == "add" and len(parts) >= 3:
      name = parts[2].strip()
      role = "guest"
      if len(parts) >= 4 and parts[3].strip().lower() == "coowner":
        role = "coowner"
      if name.lower() == "all":
        return True, f"__guest_add_all__:{role}"
      return True, f"__guest_add__:{role}:{name}"
    if sub == "remove" and len(parts) >= 3:
      name = parts[2].strip()
      return True, f"__guest_remove__:{name}"
    return True, "Usage: `/guest list`, `/guest add <name>`, `/guest remove <name>`"

  # /session list  |  /session recall <id>  |  /session rm <id>
  # /session purge [id]
  # Browse and recall past coding-agent sessions stored locally
  # (claude JSONL / codex rollout). "recall" is read-only — it injects
  # the session's contents as memory context, never SDK-resumes (that
  # would cross the per-endpoint isolation boundary).
  if t.startswith("/session"):
    parts = text.strip().split(None, 2)
    if len(parts) >= 2:
      sub = parts[1].lower()
      if sub == "list":
        return True, "__session_list__"
      if sub == "info":
        target = parts[2].strip() if len(parts) >= 3 else ""
        return True, f"__session_info__:{target}"
      if sub == "recall":
        # With a uuid: recall it directly. With anything else: the arg is
        # treated as a keyword and the transcripts are grepped (resolved in
        # `_handle_session_recall`, which needs the on-disk sessions).
        # Without an arg: emit an interactive session picker card (one
        # Recall button per session), routed through the
        # session_recall:<uuid> card action on submit.
        if len(parts) >= 3 and parts[2].strip():
          return True, f"__session_recall__:{parts[2].strip()}"
        return True, "__session_picker__"
      if sub == "rm" and len(parts) >= 3:
        return True, f"__session_rm__:{parts[2].strip()}"
      if sub == "purge":
        target = parts[2].strip() if len(parts) >= 3 else ""
        return True, f"__session_purge__:{target}"
    return True, (
      "**Session Commands**\n\n"
      "| Command | Description |\n"
      "|---|---|\n"
      "| `/session list` | List past sessions in this project (Claude + Codex) |\n"
      "| `/session info [uuid]` | Show session metadata plus first and last messages |\n"
      "| `/session recall [uuid\\|keyword]` | Recall a past session (uuid → direct; keyword → pick from sessions mentioning it; nothing → pick from all) |\n"
      "| `/session rm <uuid>` | Remove one past session |\n"
      "| `/session purge [uuid]` | Remove sessions older than uuid, or all except current |"
    )

  # /dissolve — stop agent, dissolve group (check before /exit to avoid prefix match)
  if t == "/dissolve":
    return True, "__dissolve__"

  # /exit — stop agent, keep group
  if t == "/exit":
    return True, "__exit__"

  return False, None


# Commands that are NOT safe to execute as generic inline commands during a
# turn. Most require SDK restart/cancel; /queue has custom watcher handling.
_NEEDS_SDK = ("__clear__", "__undo_clear__", "__esc__", "__queue__:",
              "__model__:", "__cd__:", "__agent__:",
              "__restart__", "__upgrade__")


# `/fork` flags, which may be combined in any order (`--fresh --isolated`).
_BRANCH_FLAG_RE = re.compile(
  r"^--(fresh|clean|isolated|safe|unsafe|yolo)(?:\s+(.*))?$",
  re.IGNORECASE | re.DOTALL)
_BRANCH_FLAGS = {
  "fresh": "fresh", "clean": "fresh",
  # A branch INHERITS the parent session's settings (see ForkWorkspaceSpec),
  # so `--unsafe`/`--yolo` are accepted as explicit spellings of the default.
  "unsafe": "unsafe", "yolo": "unsafe",
  "isolated": "isolated", "safe": "isolated",
}


def strip_fresh_flag(arg: str) -> tuple[bool, str]:
  """Split a leading `--fresh` / `--clean` from a branch prompt.

  A clean-context branch starts with no parent transcript, so `/fork --fresh`
  plus `/consult --fresh/--clean` are the two spellings. Only a LEADING flag
  counts (a prompt may legitimately mention "fresh"), and the flag alone —
  with no prompt — must read as a usage error, not as a one-word prompt.
  """
  fresh, _isolated, rest = _strip_flags(arg, branch_flags=False)
  return fresh, rest


def strip_branch_flags(arg: str) -> tuple[bool, bool, str]:
  """Split leading `/fork` flags from the prompt: ``(fresh, isolated, prompt)``.

  Flags may be stacked in any order and each one is consumed at most once.
  Only a LEADING flag counts — "fresh" and "safe" are common words in a
  prompt, so the `--` prefix is what makes one a flag.
  """
  return _strip_flags(arg, branch_flags=True)


def _strip_flags(arg: str, *, branch_flags: bool) -> tuple[bool, bool, str]:
  fresh = isolated = False
  rest = arg.strip()
  while True:
    m = _BRANCH_FLAG_RE.match(rest)
    if not m:
      break
    flag = _BRANCH_FLAGS[m.group(1).lower()]
    if flag != "fresh" and not branch_flags:
      # `/consult` accepts ONLY `--fresh`/`--clean`: its workspace mode is
      # fixed, so `--isolated` AND the `/fork`-only spellings `--unsafe` /
      # `--yolo` are prompt text, not flags. Swallowing them silently dropped
      # words from what the model was asked.
      break
    if flag == "fresh":
      fresh = True
    elif flag == "isolated":
      isolated = True
    # `unsafe` is the default: accepted, no state to set.
    rest = (m.group(2) or "").strip()
  return fresh, isolated, rest


# The whole branch wire vocabulary in ONE table: `try_dispatch` emits a
# token, `parse_fork_kind` decodes one, and `FORK_DISPATCH_PREFIXES` decides
# what the main loop reacts to. Three hand-written copies drifted silently
# otherwise — a token missing from the prefixes never dispatches, and a
# substring decoder (`"_safe" in kind`) would read a future token that
# merely CONTAINS "_safe" as the wrong mode. `/consult` has no isolation
# flag, so that combination is deliberately absent (a KeyError is loud).
_BRANCH_TOKENS: dict[tuple[bool, bool, bool], str] = {
  (True, False, False): "__fork__",
  (True, True, False): "__fork_fresh__",
  (True, False, True): "__fork_safe__",
  (True, True, True): "__fork_fresh_safe__",
  (False, False, False): "__consult__",
  (False, True, False): "__consult_fresh__",
}
_TOKEN_MODES = {token: mode for mode, token in _BRANCH_TOKENS.items()}


def fork_kind(*, writable: bool, fresh: bool, isolated: bool) -> str:
  """The dispatch token for a branch (see ``parse_fork_kind``)."""
  return _BRANCH_TOKENS[(writable, fresh, isolated)]


def parse_fork_kind(kind: str) -> tuple[bool, bool, bool]:
  """``(writable, fresh, isolated)`` for a branch dispatch token.

  The token is the ONLY thing that survives from `/fork` to the agent, so the
  router and ``fork_kind`` must agree — pinned by a round-trip test.
  """
  return _TOKEN_MODES[kind]


# Every branch dispatch token, as it arrives from `try_dispatch`. Shared by
# both dispatch sites in the main loop, so a new kind cannot be handled in one
# place and dropped in the other. Derived from the table above, so a new
# kind cannot exist in one and be missing from the other.
FORK_DISPATCH_PREFIXES = tuple(f"{token}:" for token in _TOKEN_MODES)


def is_fork_close(text: str) -> bool:
  """True if `text` closes a branch thread (`/fork close` / `/consult close`)."""
  return bool(re.match(r"^/(?:fork|consult)\s+close\s*$", text.strip(),
                       re.IGNORECASE))


# Commands that act on the MAIN chat or the daemon itself. Inside a branch
# thread these must not reach the model as a prompt (it would answer "/model
# claude-x" as if it were prose) and must not run against the main session
# either — the branch is a separate agent with its own context.
_MAIN_ONLY_COMMANDS = frozenset({
  # undo/undoclear/undo-clear all address the MAIN SDK session id; compact is
  # the main conversation's context compaction. Left out, they reach the
  # branch model as prose and get answered instead of refused.
  "model", "agent", "effort", "undo", "undoclear", "undo-clear",
  "compact", "cd", "queue", "btw",
  "ping", "cost", "usage", "tokens", "version", "pid", "restart", "upgrade",
  "mention", "name", "norm", "guest", "diag", "session", "exit", "dissolve",
  "autoapprove", "autoesc",
  # A branch cannot open another branch.
  "fork", "consult",
  # The listing describes the MAIN chat's branches; a branch thread has one
  # thread and nothing to list.
  "forks",
})

# Commands a branch thread accepts (everything else in _MAIN_ONLY_COMMANDS is
# refused there; see fork_thread_command). /clear is not main-only: the branch
# handles it as "forget THIS branch's conversation", never the main session.
_BRANCH_ALLOWED = frozenset({"esc", "help", "clear"})


def branch_usage(cmd: str) -> str:
  """The `/help` "In branch" cell for one command row.

  Derived from `_MAIN_ONLY_COMMANDS` — the same list the branch router
  refuses on — so the help text cannot claim a command works where the
  thread rejects it. Anything not a command at all is plain prompt text to
  the branch model, hence ✅.
  """
  name = cmd.strip("`").split()[0].lstrip("/")
  if name in _BRANCH_ALLOWED:
    return "✅"
  if name in ("fork", "consult"):
    return f"✅ `/{name} close`"
  if name in _MAIN_ONLY_COMMANDS:
    return "❌"
  return "✅"


FORK_THREAD_HELP = (
  "**Branch commands**\n\n"
  "| Command | Effect |\n"
  "|---|---|\n"
  "| `/fork close` (`/consult close`) | End this branch — its work is committed and the branch is reported |\n"
  "| `/clear` | Forget THIS branch's conversation (same workspace, same branch; the main chat is untouched) |\n"
  "| `/esc` | Stop the running turn |\n"
  "| `/help` | This help |\n\n"
  "Anything else is a normal prompt to this branch — except main-chat "
  "commands (`/model`, `/agent`, `/restart`, `/session`, …), which are "
  "refused here; send those in the main chat. The main `/help` marks every "
  "command with ✅/❌ for branch use.")


def fork_thread_command(text: str) -> tuple[str, str] | None:
  """Classify a slash command typed inside a branch thread.

  Returns ``("close", "")``, ``("esc", follow_up_text)``, ``("help", "")``,
  ``("clear", "")``, ``("refuse", command_name)``, or None when this is not
  a recognised command (unknown slash text goes to the model as a prompt,
  as before).
  """
  m = re.match(r"^/([A-Za-z][A-Za-z-]*)(?:\s+(.*))?$", text.strip(), re.DOTALL)
  if not m:
    return None
  name = m.group(1).lower()
  rest = (m.group(2) or "").strip()
  if name in ("fork", "consult"):
    # Same rule as the main dispatcher: strip the branch flags BEFORE the
    # close check. A branch opened with `/fork --isolated …` invites a
    # `/fork --isolated close`, which must close — not be refused as an
    # attempt to open a branch from inside one. `/consult` absorbs only the
    # fresh spellings (see `try_dispatch`), so `/consult --unsafe close`
    # stays a prompt rather than being silently swallowed.
    if name == "fork":
      _, _, branch_rest = strip_branch_flags(rest)
    else:
      _, branch_rest = strip_fresh_flag(rest)
    if branch_rest.lower() == "close":
      return ("close", "")
  if name == "esc":
    return ("esc", rest)
  if name == "help":
    return ("help", "")
  if name == "clear":
    return ("clear", "")
  if name in _MAIN_ONLY_COMMANDS:
    return ("refuse", name)
  return None


def fork_refusal(name: str) -> str:
  """Why a main-chat command is refused inside a branch thread."""
  return (
    f"`/{name}` is a main-chat command — it doesn't apply inside a branch "
    "thread. Send it in the main chat. Here you can use `/fork close`, "
    "`/clear` (forget this branch's conversation), `/esc` (stop this turn) "
    "or `/help`.")


def close_outside_branch_text(thread_id: str) -> str:
  """Answer to a close command that reached the MAIN dispatcher.

  A close normally never gets here: a live branch intercepts it before
  dispatch. Landing here means the command did not come from a live branch —
  typed in the main chat, or the branch is already gone (closed earlier, or
  the daemon restarted). ``thread_id`` cannot tell those apart: topic-mode
  chats stamp EVERY message with a thread id, so a non-empty one is not
  evidence of a dead branch (it would tell a top-level `/fork close` in a
  topic group that "this branch has already ended"). One wording covers both
  without guessing.
  """
  del thread_id
  return (
    "No branch is open here, so there is nothing to close. If you meant a "
    "branch that was open earlier, it has ended (closed, or the daemon "
    "restarted) and its changes are on a `nemo/fork-…` branch "
    "(`git branch` lists it). To end a live branch, send `/fork close` "
    "inside that branch's own thread.")


def fork_guard_text(command: str, branches: list[str]) -> str:
  """Refusal for a daemon-ending command issued while branches are open.

  `/restart`, `/upgrade`, `/exit` and `/dissolve` replace or stop THIS
  process, and every branch is a subprocess of it plus an in-memory session.
  The work is committed to the branch (graceful shutdown, or the startup
  sweep after a hard kill), but the session cannot survive: the thread goes
  dead and its later messages fall through to the main conversation — which
  reads as "the fork stopped answering" (2026-12-13, nemo/fork-20261213-081318).
  """
  listed = "\n".join(f"- `{b}`" for b in branches)
  plural = "es" if len(branches) != 1 else ""
  return (
    f"`{command}` would end {len(branches)} open branch{plural}. Their work "
    "is committed to the branch, but the conversations end: the threads stop "
    "answering and their later messages would land in the main chat.\n\n"
    f"{listed}\n\n"
    "Close them first — send `/fork close` inside each branch's thread — "
    f"then run `{command}` again.")


def is_inline_safe(response: str | None) -> bool:
  """Check if a command response can be handled during an active turn.

  Returns True for commands that don't interact with the SDK client:
  /ping, /cost, /help, /mention, /autoapprove, /norm, /guest, /diag, etc.
  Returns False for /clear, /esc, /queue, /model, /cd and other deferred
  commands.
  """
  if not response:
    return False
  return not any(response.startswith(p) for p in _NEEDS_SDK)
