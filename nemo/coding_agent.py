"""Abstract Agent interface — how Nemo runs coding tasks.

An Agent handles turn execution: running prompts, streaming events,
interrupting running turns, and resetting conversation state.

Claude Agent SDK is the first implementation. The core orchestration
depends only on this interface, not on Claude SDK specifics.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Protocol

from .turn import TurnEvent
from .types import JsonObject


@dataclass(frozen=True)
class EffortOptions:
  # None means discovery failed. An empty tuple means a fixed model.
  levels: tuple[str, ...] | None = None
  current: str = ""
  default: str = ""
  aliases: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class EndpointConfig:
  """Custom endpoint override shared across providers.

  The CLI exposes ``--base-url`` / ``--api-key`` as provider-agnostic flags;
  each adapter translates these into its own vendor-specific env vars
  (``ANTHROPIC_BASE_URL`` for Claude, ``OPENAI_BASE_URL`` for Codex, etc.).

  Empty strings mean "leave the adapter's default behavior alone" — i.e.
  let Claude SDK / Codex CLI / OpenCode resolve credentials from their
  usual sources (login session, ``~/.codex/config.toml``, ``opencode.json``).
  """
  base_url: str = ""
  api_key: str = ""
  # Anthropic-protocol auth header style when api_key is set: "bearer"
  # (ANTHROPIC_AUTH_TOKEN → ``Authorization: Bearer``, the default) or
  # "api_key" (ANTHROPIC_API_KEY → ``x-api-key``, for gateways like
  # opencode.ai/zen/go that reject Bearer with 401). Only the claude
  # adapter reads this; the codex/openai and opencode paths already use
  # the x-api-key form natively.
  anthropic_auth: str = "bearer"
  # Escape hatch for an Anthropic-compatible gateway that rejects the
  # `cache_control` blocks the claude CLI attaches to message content: the
  # claude adapter then exports DISABLE_PROMPT_CACHING=1 for that endpoint
  # only, so other presets keep their prompt cache. NOT a cost knob — on
  # opencode.ai this is a no-op (the blocks are accepted and the gateway
  # prefix-caches on its own, measured 2026-11-17), so verify a real request
  # 400s before turning it on for a new gateway.
  disable_prompt_caching: bool = False
  effort_levels: tuple[str, ...] | None = None
  effort_aliases: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ForkWorkspaceSpec:
  """Where a writable ``/fork`` branch may write.

  Built by ``nemo.fork_workspace``: the project directory is snapshotted into
  an isolated workspace that is the fork's cwd. Whether the live project is
  read-only to the branch is ``full_access``: by default the branch inherits
  the parent session's settings (no sandbox, project read-only by
  instruction); ``/fork --isolated`` keeps the OS sandbox (cwd + extra
  writable roots only), so a concurrent branch cannot race the main
  conversation on the same files.
  """
  path: str                     # cwd of the fork (the only writable tree)
  branch: str = ""              # git branch holding the work
  add_dirs: tuple[str, ...] = ()  # extra writable roots (shared git metadata)
  # True = INHERIT the parent session's settings (the default for `/fork`):
  # the same permission mode, the same sandbox (none, for the usual
  # `bypassPermissions` main session) and the same settings sources, so the
  # branch can do what the main chat can (caches, ~/.nemo, sockets, keychain,
  # installs) while working in its own checkout. False = `/fork --isolated`:
  # OS sandbox + edit guard, project read-only enforced by the OS. `fork.py`
  # is the single place that decides (see `ForkManager.open`).
  full_access: bool = False


@dataclass
class SteerReceipt:
  """Receipt for one follow-up, populated by backends with message IDs."""

  client_id: str = ""
  accepted: bool = True
  disposition: Literal["pending", "consumed", "unconsumed", "unknown"] = "pending"
  notice: str = ""


def unknown_steer_message(client_id: str) -> str:
  return (
    "⚠️ Codex could not confirm whether the active turn received your follow-up. "
    f"Delivery ID: `{client_id}`."
  )


VoiceActivity = Literal[
  "connecting", "listening", "thinking", "reasoning", "reading", "searching", "editing",
  "testing", "running", "using-tool", "completed", "failed",
]


@dataclass(frozen=True)
class VoiceProgress:
  activity: VoiceActivity
  detail: str = ""


class VoiceBridge(Protocol):
  """A channel-owned WebRTC peer for the agent's realtime session."""

  @property
  def snapshot_command(self) -> str: ...

  async def offer(self) -> str: ...
  async def answer(self, sdp: str) -> None: ...
  async def set_progress(self, progress: VoiceProgress) -> None: ...
  async def lock_input(self) -> None: ...
  async def wait_closed(self) -> None: ...
  async def close(self) -> None: ...


class CodingAgent(ABC):
  """Abstract coding agent that executes turns."""

  @abstractmethod
  async def run_turn(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    """Execute one agent turn with the given prompt.

    Calls on_event for each TurnEvent (tool use, text output, done, error).
    Returns when the turn completes.
    """
    ...

  def supports_voice(self) -> bool:
    return False

  async def run_voice(
    self, bridge: VoiceBridge, on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    raise RuntimeError("This coding agent does not support realtime voice.")

  @abstractmethod
  async def interrupt(self) -> None:
    """Cancel the currently running turn."""
    ...

  @abstractmethod
  async def start(self, project_dir: str, model: str, resume: str = "") -> None:
    """Initialize the agent (connect to SDK, etc.)."""
    ...

  @abstractmethod
  async def reset(self, project_dir: str, model: str, resume: str = "") -> None:
    """Reset or reconnect the agent with updated runtime settings."""
    ...

  @abstractmethod
  async def stop(self) -> None:
    """Shut down the agent and release resources."""
    ...

  def resolve_model(self, project_dir: str, model: str) -> str:
    """Resolve a native default for display and model-scoped preferences."""
    return model

  def effort_endpoint(self) -> str:
    """Identify the effective route when the daemon has no explicit endpoint."""
    return ""

  def effort_options(self, project_dir: str, model: str) -> EffortOptions:
    """Discover native reasoning settings for the resolved model."""
    return EffortOptions()

  def set_effort(self, effort: str) -> None:
    """Apply a validated native setting or clear the override with an empty string."""
    del effort

  def set_endpoint(self, endpoint: EndpointConfig) -> None:
    """Replace the active endpoint config (base_url + api_key).

    Triggered by ``/model`` switching to/from a preset that points at a
    different endpoint than the current daemon was started with. The
    host calls ``reset()`` after this so the new env vars propagate
    into the SDK subprocess on its next reconnect.
    """
    del endpoint

  def set_idle_notifier(self, handler: Callable[[TurnEvent], None]) -> None:
    """Register the between-turn idle-event notifier.

    ``handler`` is invoked (thread-safely, from the adapter's worker
    context) whenever the backend surfaces a spontaneous event while no
    turn is running — e.g. a background task completing, or a Monitor
    firing — so the host can proactively notify the user instead of
    letting the event sit in a buffer and leak into the next turn.

    Only the Claude adapter has a stream that carries such events; the
    default is a no-op for adapters whose backend has no equivalent.
    """
    del handler

  def set_watch_armer(
    self,
    armer: Callable[[dict[str, object]], Awaitable[tuple[bool, str]]],
    host_loop: asyncio.AbstractEventLoop,
  ) -> None:
    """Take over ``Monitor`` execution (daemon-owned watch processes).

    The adapter denies the tool call and hands its input to ``armer`` on
    ``host_loop``; the daemon then runs the command itself. Embedders that
    expose no such tool keep the no-op default.
    """
    del armer, host_loop

  async def side_question(self, question: str, sdk_session_id: str) -> str:
    """Answer a read-only, ephemeral side question ("by the way…").

    Semantics mirror Claude Code's ``/btw``: the answer is produced
    against the *current* conversation context but MUST NOT mutate it —
    no tools, a single response, never written back to the session
    transcript — and it MUST run independently of any turn that may be
    executing concurrently (the caller does not interrupt the turn).

    `sdk_session_id` is the live session to read context from. Returns
    the answer text, or "" if this adapter does not support side
    questions (the caller surfaces a "not supported" note). Default is
    unsupported, so Codex / OpenCode inherit the no-op.
    """
    del question, sdk_session_id
    return ""

  async def forward_native_command(self, command: str) -> str:
    """Forward a CLI-native slash command (e.g. ``/compact``, ``/usage``) to the
    underlying agent and return its rendered result as text.

    Only the claude-cli (pty TUI) adapter implements this — it types the command
    into the live TUI and scrapes the result. SDK/headless adapters have no such
    surface, so the default is a no-op returning "" (the host then reports the
    command as unsupported for that agent).
    """
    del command
    return ""

  async def digest_transcript(self, transcript_path: str, fmt_hint: str) -> str:
    """Summarise a past session transcript in a FRESH, context-free session.

    Used by ``/session recall``: instead of handing the *live* agent the
    raw JSONL path and letting it read chunks into its own working context
    (verbose, non-deterministic, pollutes the conversation), a throwaway
    read-only session reads the transcript and returns a compact structured
    summary. Only that summary enters the main agent's context; the caller
    still hands it the path so it can Read specific slices on demand.

    ``transcript_path`` is the absolute path to the JSONL. ``fmt_hint``
    describes the on-disk event shape (it depends on which agent *wrote*
    the transcript, not on this agent). Returns the summary text, or ""
    when this adapter can't run a blank side session (the caller then
    falls back to the inline "read the file yourself" recall). Default is
    unsupported, so Codex / OpenCode inherit the no-op.
    """
    del transcript_path, fmt_hint
    return ""

  def supports_steering(self) -> bool:
    """True if a new user message can be injected into a RUNNING turn.

    Steering delivers a follow-up message into the in-flight turn so the
    model adapts course without losing work and without restarting the
    turn (mirrors typing into Claude Code while it works). Adapters that
    cannot inject mid-turn inherit ``False`` and the host falls
    back to queuing the message until the turn finishes.
    """
    return False

  async def steer(self, text: str) -> bool:
    """Inject ``text`` into the currently running turn.

    Returns ``True`` if the text was injected (the turn keeps running and
    folds it in), ``False`` if steering was not possible right now (no
    turn running, paused on a prompt, or unsupported) — the caller then
    queues the message normally. Default is unsupported.
    """
    del text
    return False

  async def submit_steer(self, text: str, message_id: str) -> SteerReceipt | None:
    """Submit one follow-up and return its receipt, or None on refusal."""
    del message_id
    return SteerReceipt() if await self.steer(text) else None

  def settle_steers(self, steers: list[tuple[str, SteerReceipt]]) -> None:
    """Resolve SDK receipts against the transcript after the turn drains."""
    legacy = [text for text, receipt in steers if not receipt.client_id]
    if not legacy:
      return
    dropped = self.unconsumed_steers(legacy)
    for text, receipt in steers:
      if receipt.client_id:
        continue
      if text in dropped:
        dropped.remove(text)
        receipt.disposition = "unconsumed"
      else:
        receipt.disposition = "consumed"

  def unconsumed_steers(self, texts: list[str]) -> list[str]:
    """Given ``texts`` steered into the turn that just finished, return the
    subset the turn did NOT actually fold in, so the host can re-queue them.

    ``steer`` only confirms the follow-up was *handed* to the running turn
    (``client.query`` accepted it); it can't guarantee the turn consumed it.
    An end-of-turn / reconnect race can strand a late injection — accepted
    by the CLI, then discarded — leaving the user's message silently lost.
    Adapters that can introspect their transcript report such strandings
    here; the default assumes everything was consumed.
    """
    del texts
    return []

  def supports_fork(self) -> bool:
    """True if this adapter can spawn a forked sub-session.

    Forking branches the *current* conversation context into an
    independent, multi-turn, tool-enabled sub-session. With a
    ``ForkWorkspaceSpec`` the fork's cwd is its own snapshot of the project,
    never the live tree: a DEFAULT branch inherits the session's settings and
    the project is read-only to it by INSTRUCTION (its directives forbid
    writing it), while ``--isolated`` confines it with the OS sandbox, which
    enforces the same thing (see ``nemo.fork_workspace``). Claude (SDK
    ``fork_session`` + bash sandbox) and Codex (rollout-copy + sandbox
    modes) support it; OpenCode inherits ``False``.
    """
    return False

  def full_access_refusal(self) -> str:
    """Why a DEFAULT (inheriting) `/fork` cannot open here, or "".

    A branch thread cannot render an interactive approval prompt, so a
    session that gates tools on user approval cannot hand its settings to a
    branch: the branch would either block forever or run UNAPPROVED — with
    more privilege than its parent. Such a session refuses the inheriting
    branch and names `--isolated` (sandboxed, needs no approval) instead;
    the host surfaces the returned text verbatim.

    FAILS CLOSED: an adapter must opt IN with "" once it has established
    that its forks really inherit the session (and that it has no approval
    gate to lose). A new fork-capable adapter that forgets gets a refusal,
    not a silent privilege escalation.
    """
    return (
      "This agent has not declared how a `/fork` branch inherits its "
      "session's permissions, so a branch like this chat's is refused. "
      "Use `/fork --isolated`.")

  async def fork(
    self, parent_session_id: str, project_dir: str, model: str,
    workspace: ForkWorkspaceSpec | None = None,
  ) -> "CodingAgent | None":
    """Spawn a forked sub-agent for a `/fork` sub-thread.

    The returned agent is started and ready to ``run_turn``: it branches
    from ``parent_session_id`` (so it sees the current context, ephemeral —
    nothing written back) and gets tools. An EMPTY ``parent_session_id``
    means the caller asked for a clean-context branch (`/fork --fresh`): the
    fork starts a new session with no parent transcript. ``workspace``
    decides write access: when given, the fork runs with that path as its cwd
    (see ``ForkWorkspaceSpec.full_access`` for whether it inherits the parent
    session or is confined by the OS sandbox); when ``None`` it is sandboxed
    read-only against the project. Returns ``None``
    when unsupported. Caller owns the lifecycle, must ``stop()`` the fork,
    and owns the workspace's commit/cleanup.
    """
    del parent_session_id, project_dir, model, workspace
    return None

  def trailing_note(self, sdk_session_id: str) -> str:
    """Return an optional markdown note to append to the final turn response.

    Concrete adapters use this to surface provider-specific health signals
    (e.g. "session context is getting large, consider /clear"). Default
    returns empty string — no note appended.
    """
    del sdk_session_id
    return ""

  async def bind_reply_anchor(self, anchor_msg_id: str) -> None:
    """Bind a Lark message id as the anchor for out-of-band media sends.

    A `/fork` runs in a Lark sub-thread, so its `nemo-send image/file` must
    reply into that thread, not the main chat. The thread is created AFTER the
    fork's SDK subprocess starts (its env is already frozen), so the anchor is
    handed over here once Lark assigns the thread. Only the read-only fork
    adapter (Claude) wires this; everything else inherits the no-op (the main
    conversation posts media to the chat root, and Codex/OpenCode forks don't
    route nemo-send into a thread)."""
    del anchor_msg_id
