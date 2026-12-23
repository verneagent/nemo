"""Dedicated thread for SDK operations — isolates anyio from nemo's asyncio.

The Claude Agent SDK uses anyio internally. When running in nemo's complex
asyncio environment (signal handlers, WebSocket streams, heartbeat loops),
the anyio transport intermittently hangs. Running the SDK in its own thread
with a dedicated event loop avoids this entirely.

Proven: asyncio.run(sdk_test()) works 100% of the time in isolation.

Lifecycle ownership
-------------------
ClaudeSDKClient is opened/closed via anyio task groups whose cancel scopes
are *task-bound*: ``__aenter__`` and ``__aexit__`` MUST execute on the same
asyncio.Task or anyio raises "Attempted to exit cancel scope in a different
task than it was entered in" — leaving the task group in a broken state with
orphan tasks that spin on the event loop forever (observable as 30–40% CPU
on idle nemos that have ever experienced a watchdog-forced reconnect).

Previously each operation was scheduled via ``run_coroutine_threadsafe``,
which created a fresh task per call — so ``create_client`` opened the client
in Task A and ``close_client`` tried to close it in Task B → broken state.

Now a single long-lived "lifecycle owner" task runs on the SDK loop and
processes ``open``/``close`` commands serially. Both __aenter__ and
__aexit__ run on the same task, no orphan tasks, no busy spin.
``run_turn`` and ``interrupt`` still use short-lived per-call tasks because
they only operate on the existing message stream and don't touch cancel
scopes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal as _signal
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from typing import Callable

from claude_agent_sdk import CLIConnectionError as _CLIConnectionError

from .claude_turn import (
  PrefillMemoryGuardError, ResultLedger, drain_outstanding, run_turn,
)
from .turn import (
  BackgroundTaskDoneEvent, BackgroundTurnDoneEvent, TaskStartedEvent,
  TurnEvent,
)
from .types import ClaudeSDKClientLike, JsonObject

log = logging.getLogger(__name__)

MAX_CONNECT_ATTEMPTS = 5

# Lifecycle command kinds dispatched to the owner task
_CMD_OPEN = "open"
_CMD_CLOSE = "close"
_CMD_STOP = "stop"


_TASK_ID_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>")


def _notification_task_id(text: str) -> str:
  """Task id carried by an injected ``<task-notification>`` user message."""
  match = _TASK_ID_RE.search(text)
  return match.group(1) if match else ""


def _user_message_text(message: object) -> str:
  """Flatten a UserMessage's content (str or text blocks) to plain text."""
  content = getattr(message, "content", "")
  if isinstance(content, str):
    return content
  parts: list[str] = []
  for block in content if isinstance(content, list) else []:
    text = getattr(block, "text", None)
    if isinstance(text, str):
      parts.append(text)
  return "\n".join(parts)


class SDKThread:
  """Run SDK client in a dedicated thread with its own event loop."""

  def __init__(self):
    self._loop: asyncio.AbstractEventLoop | None = None
    self._thread: threading.Thread | None = None
    self._client: ClaudeSDKClientLike | None = None
    self._ready = threading.Event()
    self._cancelled = threading.Event()
    # Lifecycle command queue (asyncio.Queue created on the SDK loop).
    self._lifecycle_q: asyncio.Queue | None = None
    self._lifecycle_started = threading.Event()
    # One-element mutable flag: set True by steer() when a user message is
    # injected into the running turn, read by turn._single_turn so it drains
    # any steer-continuation Result instead of stranding it. Reset per turn.
    self._steer_holder: list[bool] = [False]
    # Texts steered into the CURRENT turn (reset per turn). Fed to the
    # steer_probe so the turn runner can ask the transcript how many steer
    # continuations (extra Results) the stream still owes before it may end.
    self._steer_texts: list[str] = []
    # How many ResultMessages this client's stream still owes (see
    # claude_turn.ResultLedger). One per client, deliberately NOT per turn: an
    # obligation left by one attempt must still be visible to the next, because
    # that is exactly what "same-client retry" means and what the +1 turn lag
    # was made of. Created here so it outlives every turn; reset when the
    # client (and therefore the stream) is recreated or closed.
    self._ledger = ResultLedger()
    # One-element mutable flag: set True by interrupt() when the user stops
    # the RUNNING turn, read by turn._single_turn so a user stop that ends the
    # turn mid-generation (thinking-only tail) is NOT misread as an
    # IncompleteTurnError (a retry would continue the job the user just told
    # us to stop). Reset per turn.
    self._interrupt_holder: list[bool] = [False]
    # ---- Between-turn idle stream drain ----
    # The claude CLI pushes spontaneous events onto the SDK stream while no
    # turn is running (a background task completing → TaskNotificationMessage,
    # a Monitor firing → a self-directed assistant turn). Nemo's main loop
    # never reads the stream between turns, so those messages used to sit
    # unread in the SDK buffer and LEAK into the front of the next turn
    # (SDK #788: StaleLeakError → reconnect-with-resume churn) with the user
    # never told their background work finished. The idle drainer consumes
    # the stream between turns and surfaces the completions.
    #
    # Concurrency contract — client.receive_messages() is a SINGLE-CONSUMER
    # anyio memory object stream, so the turn runner and the drainer must
    # never receive concurrently. run_turn's barrier is airtight because both
    # sides run on the same event loop and the barrier statements are
    # synchronous (no await between them):
    #
    #   run_turn (_turn, on the SDK loop):
    #     self._drain_enabled = False
    #     if self._drain_pending is not None:
    #       self._drain_pending.cancel()
    #
    # The drainer only creates a receive future after checking _drain_enabled
    # and re-checks it after every future completes. Either it sees the flag
    # cleared before creating a future (and stops), or run_turn cancels the
    # in-flight future — so no drainer receive can outlive the barrier and a
    # turn's query response can never be stolen by the drainer. Cancelling an
    # anyio memory-stream receive is transactional: the message stays queued
    # for the next consumer (no message loss).
    self._drain_enabled: bool = False      # written on the SDK loop only
    self._drain_pending: asyncio.Future[object] | None = None
    self._drain_task: asyncio.Task[object] | None = None
    # The client the current drain task was armed against (SDK loop only).
    # A drain task parked on a receive future of a client that has since been
    # closed is ``not done()``, so the lazy arm path would leave it there
    # forever; comparing this against ``_client`` is how an arm call notices
    # that the stream it is reading no longer exists (see reconnect()).
    self._drain_client: object | None = None
    # Notifier for surfaced idle events (thread-safe callback, same contract
    # as run_turn's on_event). None → the drainer consumes + discards (still
    # fixes the #788 leak, just silently).
    self._on_idle_event: Callable[[TurnEvent], None] | None = None
    # Task id for the spontaneous turn being drained, resolved from OUTSIDE
    # the stream: the CLI never echoes the injected `<task-notification>` user
    # row, so a fire carries no identity and two live Monitors made every
    # report unattributable (2026-10-30). The adapter supplies a resolver that
    # reads the session transcript, where every notification the CLI injects
    # is recorded as one user row — exactly one per spontaneous turn. It is
    # called once per Result (whether or not that turn produced visible text)
    # so the transcript cursor stays in step with the turns.
    self._idle_task_id_source: Callable[[str], str] | None = None
    # Assistant text of the spontaneous turn currently being drained, flushed
    # to a BackgroundTurnDoneEvent when its ResultMessage arrives.
    self._idle_turn_texts: list[str] = []
    # Task id whose notification triggered the spontaneous turn being drained
    # (a Monitor firing). Rides on the BackgroundTurnDoneEvent so the host can
    # tell consecutive fires of the SAME watch apart from unrelated ones.
    self._idle_task_id: str = ""
    # tool_use_id → tool name / Monitor input, collected from the assistant's
    # tool_use blocks while draining a spontaneous turn. A TaskStartedMessage
    # carries ONLY tool_use_id + task_type, and task_type cannot tell the
    # Monitor tool from a plain Bash call — so a watch armed by a turn the CLI
    # ran on its own was previously invisible to the host: no marker card, no
    # registry entry, and every one of its reports then landed on the red
    # "无法归属" card (2026-10-30, oc_956058b1…).
    self._idle_tool_names: dict[str, str] = {}
    self._idle_monitor_inputs: dict[str, JsonObject] = {}

  def start(self) -> None:
    """Start the SDK thread. Blocks until the event loop is ready."""
    self._thread = threading.Thread(target=self._run, daemon=True, name="sdk-loop")
    self._thread.start()
    self._ready.wait(timeout=10)
    if self._loop is None:
      raise RuntimeError("SDK thread failed to start")
    if not self._lifecycle_started.wait(timeout=10):
      raise RuntimeError("SDK lifecycle owner failed to start")
    log.info("SDK thread started")

  def _run(self) -> None:
    self._loop = asyncio.new_event_loop()
    asyncio.set_event_loop(self._loop)
    # Bootstrap the lifecycle owner from inside the loop so the queue and
    # owner task live on this loop.
    self._loop.call_soon(self._bootstrap_lifecycle)
    self._ready.set()
    self._loop.run_forever()

  def _bootstrap_lifecycle(self) -> None:
    """Runs once on the SDK loop to spin up the lifecycle owner."""
    self._lifecycle_q = asyncio.Queue()
    assert self._loop is not None
    self._loop.create_task(self._lifecycle_owner(), name="sdk-lifecycle-owner")
    self._lifecycle_started.set()

  async def _lifecycle_owner(self) -> None:
    """Long-lived task that owns the ClaudeSDKClient lifecycle.

    All open/close calls funnel through this single task so anyio cancel
    scopes opened by __aenter__ are always exited from the same task.
    """
    assert self._lifecycle_q is not None
    while True:
      kind, payload, future = await self._lifecycle_q.get()
      try:
        if kind == _CMD_OPEN:
          await self._do_open(payload)
          _set_future_result(future, None)
        elif kind == _CMD_CLOSE:
          await self._do_close()
          _set_future_result(future, None)
        elif kind == _CMD_STOP:
          await self._do_close()
          _set_future_result(future, None)
          return
        else:
          _set_future_exception(
            future, RuntimeError(f"unknown lifecycle cmd: {kind}"))
      except BaseException as exc:  # noqa: BLE001 — surface to caller
        _set_future_exception(future, exc)

  async def _do_open(self, options: object) -> None:
    """Connect a new SDK client. Must run on the lifecycle owner task."""
    from claude_agent_sdk import ClaudeSDKClient

    for attempt in range(1, MAX_CONNECT_ATTEMPTS + 1):
      c = ClaudeSDKClient(options=options)
      try:
        await asyncio.wait_for(c.__aenter__(), timeout=30)
        transport = getattr(c, '_transport', None)
        proc = getattr(transport, '_process', None) if transport else None
        if proc and proc.returncode is not None:
          raise RuntimeError(f"CLI exited during connect: rc={proc.returncode}")
        log.info("SDK client connected (attempt %d/%d)", attempt, MAX_CONNECT_ATTEMPTS)
        self._client = c
        return
      except Exception as e:
        log.warning("SDK connect attempt %d/%d failed: %s", attempt, MAX_CONNECT_ATTEMPTS, e)
        try:
          await c.__aexit__(None, None, None)
        except Exception as close_err:
          log.warning("Failed to close client after connect failure: %s", close_err)
        if attempt == MAX_CONNECT_ATTEMPTS:
          raise RuntimeError(f"SDK connect failed after {MAX_CONNECT_ATTEMPTS} attempts") from e
        await asyncio.sleep(2)

  async def _do_close(self) -> None:
    """Close the active SDK client. Must run on the lifecycle owner task."""
    if self._client is None:
      return

    client = self._client
    self._client = None

    cli_pid = None
    transport = getattr(client, '_transport', None)
    proc = getattr(transport, '_process', None) if transport else None
    if proc:
      cli_pid = getattr(proc, 'pid', None)

    try:
      await asyncio.wait_for(client.__aexit__(None, None, None), timeout=5)
    except Exception as e:
      log.warning("SDK client __aexit__ failed: %s", e)

    if cli_pid:
      try:
        os.kill(cli_pid, 0)  # Check if alive
        log.warning("CLI subprocess %d still alive after close, killing", cli_pid)
        os.kill(cli_pid, _signal.SIGKILL)
      except OSError:
        pass  # Already dead — good

  async def _submit_lifecycle(self, kind: str, payload: object = None) -> object:
    """Post a lifecycle command and await its completion from any loop."""
    if self._loop is None or self._lifecycle_q is None:
      raise RuntimeError("SDK thread not started")
    fut: Future = Future()
    self._loop.call_soon_threadsafe(
      self._lifecycle_q.put_nowait, (kind, payload, fut))
    return await asyncio.wrap_future(fut)

  def _schedule(self, coro: Coroutine[object, object, object]) -> Future[object]:
    """Schedule a coroutine on the SDK thread, return concurrent.futures.Future."""
    if self._loop is None:
      raise RuntimeError("SDK thread not started")
    return asyncio.run_coroutine_threadsafe(coro, self._loop)

  async def run_on_sdk_loop(self, coro: Coroutine[object, object, object]) -> object:
    """Schedule a coroutine on the SDK thread, awaitable from the main loop."""
    future = self._schedule(coro)
    return await asyncio.wrap_future(future)

  async def create_client(self, options: object) -> None:
    """Create and connect SDK client on the lifecycle owner task."""
    await self._submit_lifecycle(_CMD_OPEN, options)

  async def close_client(self) -> None:
    """Close the SDK client on the lifecycle owner task."""
    if self._client is not None:
      await self._submit_lifecycle(_CMD_CLOSE)
    # The stream died with the subprocess (or never existed), so whatever it
    # still owed died too. Keeping the obligation would make the next turn
    # drain — or reconnect for — Results that can no longer arrive.
    self._ledger.reset()

  async def reconnect(self, options: object) -> None:
    """Close and recreate the client (both on the owner task)."""
    await self.close_client()
    await self.create_client(options)
    # Every client replacement goes through here, and the drain task is
    # reading the client that was just closed. A user-initiated reconnect
    # (/clear, /model, /effort) re-arms it in ClaudeCodingAgent.reset(), but
    # the watchdog stall recovery and the stale-leak recovery reconnect from
    # inside run_turn_with_reconnect — they never pass through reset(), so
    # the drainer stayed parked on a dead stream for the rest of the
    # daemon's life: background completions and every Monitor fire queued
    # unread while the daemon looked healthy (2026-11-03, oc_956058b1…: a
    # watch fired every minute for three turns and its card never updated;
    # the log's last "SDK client connected" was hours earlier and not one
    # idle event followed it). Re-arming HERE means no caller can forget.
    self._rearm_idle_drain()

  def _rearm_idle_drain(self) -> None:
    """Cancel and recreate the drain task against the CURRENT client.

    No-op when no drainer was ever armed (nothing to replace). Runs on the
    SDK loop via reconnect(); ``start_idle_drain`` schedules its arm on that
    same loop.
    """
    if self._drain_task is None:
      return
    self.start_idle_drain(
      self._on_idle_event, restart=True,
      task_id_source=self._idle_task_id_source)

  async def run_turn(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
    stale_tasks: set[str] | None = None,
    is_paused: Callable[[], bool] | None = None,
    steer_probe: Callable[[str, list[str]], int] | None = None,
    resumed: bool = False,
  ) -> tuple[float, JsonObject]:
    """Run a single SDK turn on the SDK thread.

    on_event is called from the SDK thread — it must be thread-safe.
    Lark API calls (send_card, update_card) are synchronous HTTP and safe.

    ``is_paused`` lets the turn watchdog stand down while an interactive
    prompt is awaiting the user (see turn._single_turn).

    ``steer_probe`` is ``(session_id, steered_texts) -> continuation
    batches`` (transcript-derived; see
    ``ClaudeCodingAgent.steer_continuation_batches``). It is bound to THIS
    turn's steered texts and handed to the turn runner so quiescence cannot
    end the turn while a steer continuation is still running.

    ``resumed`` marks a reconnect-retry pass (run_turn_with_reconnect
    attempt > 0): passed to the turn runner so it drains past an empty first
    Result instead of stranding the real continuation answer.

    This client's shared ``ResultLedger`` goes with it: whatever the stream
    still owed when this attempt ended is still owed when the next one starts,
    which is how a same-client retry knows to drain two Results without anyone
    passing a "this is a retry" flag.
    """
    if self._client is None:
      raise RuntimeError("SDK client not connected")

    # Fresh steer flag/texts + interrupt flag per turn: only steers injected
    # into THIS turn count, and a stop pressed during a PREVIOUS turn must not
    # suppress this turn's incomplete-turn detection.
    self._steer_holder[0] = False
    self._steer_texts.clear()
    self._interrupt_holder[0] = False

    def _bound_probe(session_id: str) -> int:
      if steer_probe is None or not self._steer_texts:
        return 0
      return steer_probe(session_id, list(self._steer_texts))

    async def _turn():
      # Idle-drain barrier (see _idle_drain_loop): stop the between-turn
      # drainer BEFORE the turn runner opens the stream. Both statements are
      # synchronous (no await between), so the drainer cannot interleave:
      # either it sees the flag cleared before creating a receive future (and
      # stops), or the in-flight future gets cancelled here. Either way the
      # turn's query response can never be stolen by the drainer.
      self._drain_enabled = False
      if self._drain_pending is not None:
        self._drain_pending.cancel()
      try:
        client = self._client_on_sdk_loop()
        if client is None:
          # Closed between run_turn's guard and here.
          raise RuntimeError("SDK client not connected")
        return await run_turn(
          client, prompt, on_event,
          stale_tasks=stale_tasks, is_paused=is_paused,
          steered=self._steer_holder,
          steer_probe=_bound_probe, resumed=resumed,
          interrupted=lambda: self._interrupt_holder[0],
          ledger=self._ledger)
      finally:
        # Turn complete — resume draining. Any background-task completions /
        # Monitor fires that landed during the turn (or arrive right after)
        # are surfaced instead of leaking into the next turn (SDK #788).
        self._drain_enabled = True

    return await self.run_on_sdk_loop(_turn())

  def _client_on_sdk_loop(self) -> ClaudeSDKClientLike | None:
    """The live client — legal ONLY from the SDK loop (see ``_loop``).

    ``client.receive_messages()`` and the client's other async surface are
    bound to the loop the client was created on. Touching them from the host
    loop does not raise — the await simply never completes, which is
    indistinguishable from a hung turn (this really happened: the turn-boundary
    drain was awaited on the host loop). Fail loudly instead, and keep every
    such read behind this one accessor so the AST guard in
    ``tests/test_sdk_thread.py`` can pin the rule instead of a convention.
    """
    running = asyncio.get_running_loop()
    if self._loop is not None and running is not self._loop:
      raise RuntimeError(
        f"SDK client touched on {running!r}, but its stream lives on "
        f"{self._loop!r} — schedule through run_on_sdk_loop()")
    return self._client

  async def _boundary_drain(
    self, on_event: Callable[[TurnEvent], None]) -> int:
    """Read off the Results a previous turn left owed, on the SDK loop.

    Must run on the SDK loop for two reasons: ``client.receive_messages()`` is
    bound to the loop the client was created on, and the idle drainer shares
    this stream, so it has to be barred for the whole read. Same barrier as
    ``run_turn``: two synchronous statements, no await between them, so the
    drainer either sees the flag cleared before starting a receive or has its
    in-flight receive cancelled here.
    """
    client = self._client_on_sdk_loop()
    if client is None:
      return 0
    self._drain_enabled = False
    if self._drain_pending is not None:
      self._drain_pending.cancel()
    try:
      return await drain_outstanding(client, self._ledger, on_event)
    finally:
      self._drain_enabled = True

  def start_idle_drain(
    self, on_idle_event: Callable[[TurnEvent], None] | None,
    restart: bool = False,
    task_id_source: Callable[[str], str] | None = None,
  ) -> None:
    """Start (or refresh the notifier of) the between-turn idle drainer.

    Thread-safe; safe to call any number of times (e.g. after an /agent
    switch rebuilds the adapter). The drain task is created lazily on the
    SDK loop the first time and re-armed on every call so a fresh notifier
    takes effect immediately.

    ``restart=True`` cancels and replaces the running drain task. Pass it
    after every reconnect: the old task may be parked on a receive future
    belonging to the client that was just closed, and a task that is merely
    stuck (not ``done()``) is never replaced by the lazy path — the drainer
    then stays silent for the rest of the daemon's life while looking
    healthy (2026-10-28: a group's Monitor fired every 15 minutes for hours,
    every event queued unread in the SDK stream, and not one card reached
    Lark; the stale notifications that piled up then forced reconnects that
    killed the Monitor subprocess).
    """
    self._on_idle_event = on_idle_event
    self._idle_task_id_source = task_id_source
    if self._loop is None:
      return

    def _arm() -> None:
      self._drain_enabled = True
      # Treat a client swap as an implicit restart — see
      # _drain_client_is_stale.
      replace = restart or self._drain_client_is_stale()
      if replace and self._drain_task is not None:
        # Cancelling is the only way out of a receive future that will
        # never complete (the client it read from is gone). Logged because a
        # drained-but-silent daemon is indistinguishable from a healthy one:
        # without this line a forensic read of the log cannot tell whether
        # the reconnect re-armed the drainer or left the old task parked.
        log.info(
          "idle drain: replacing the task (%s)",
          "reconnect" if restart else "client changed under it")
        self._drain_task.cancel()
        self._drain_task = None
        if self._drain_pending is not None:
          self._drain_pending.cancel()
          self._drain_pending = None
      # Remember which client this task will read, for the next arm call.
      self._drain_client = self._client
      if self._drain_task is None or self._drain_task.done():
        # create_task (NOT ensure_future): only create_task accepts `name=`.
        # ensure_future(coro, name=...) raises TypeError on py3.14 — which
        # silently killed the drainer at boot (logged as an asyncio callback
        # exception, daemon kept running with no drain).
        self._drain_task = asyncio.create_task(
          self._idle_drain_loop(), name="idle-drain")

    try:
      self._loop.call_soon_threadsafe(_arm)
    except RuntimeError:
      pass  # loop already stopped

  def _drain_client_is_stale(self) -> bool:
    """True when the drain task reads a client that is no longer the current one.

    The drain task reads a client, not "the client": once that client is
    replaced, its receive future never completes, and a task parked there is
    ``not done()`` — so the lazy arm path would leave it in place forever.
    Re-arming is therefore implicitly a restart whenever the client changed
    under the task. ``_client`` is written on the SDK loop only, and so is
    this check (called from ``_arm``).
    """
    return (self._drain_client is not None
            and self._drain_client is not self._client)

  def stop_idle_drain(self) -> None:
    """Stop the idle drainer (shutdown). Consumes nothing further."""
    self._on_idle_event = None
    if self._loop is None:
      return

    def _stop() -> None:
      self._drain_enabled = False
      if self._drain_pending is not None:
        self._drain_pending.cancel()
        self._drain_pending = None
      if self._drain_task is not None:
        self._drain_task.cancel()
        self._drain_task = None

    try:
      self._loop.call_soon_threadsafe(_stop)
    except RuntimeError:
      pass  # loop already stopped

  async def _idle_drain_loop(self) -> None:
    """Consume the SDK stream between turns; surface spontaneous events.

    Runs on the SDK loop. Only touches ``client.receive_messages()`` while
    ``_drain_enabled`` is True (i.e. no turn is running) — see the barrier
    note in ``__init__``. Every receive future is bounded by the enable flag:
    a turn start cancels the in-flight future, so the turn's query response
    can never be stolen here.
    """
    gen: object | None = None
    while not self._cancelled.is_set():
      try:
        client = self._client_on_sdk_loop()
        if client is None or not self._drain_enabled:
          gen = None
          await asyncio.sleep(0.2)
          continue
        if gen is None:
          try:
            gen = client.receive_messages()
          except Exception as exc:
            log.warning("idle drain: cannot open message stream: %s", exc)
            gen = None
            await asyncio.sleep(0.5)
            continue
        fut = asyncio.ensure_future(gen.__anext__())
        self._drain_pending = fut
        try:
          try:
            await asyncio.wait({fut})
          except asyncio.CancelledError:
            # Drain task itself cancelled (shutdown) — cancel the in-flight
            # receive (transactional: any queued message stays for the next
            # consumer) and let the cancellation propagate.
            fut.cancel()
            raise
          if fut.cancelled():
            # The turn-start barrier cancelled our in-flight receive. Stop
            # draining; the turn runner will consume the stream from here.
            gen = None
            continue
          message = fut.result()
        except StopAsyncIteration:
          gen = None
          continue
        except Exception as exc:
          log.warning("idle drain receive failed: %s", exc)
          gen = None
          continue
        finally:
          self._drain_pending = None
        try:
          self._handle_idle_message(message)
        except Exception as exc:
          log.warning("idle drain handler failed: %s", exc)
        if not self._drain_enabled:
          # A turn started while we processed the message — stop consuming.
          gen = None
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        # Anything escaping the branches above (the loop-affinity guard in
        # ``_client_on_sdk_loop``, an ensure_future TypeError on a new Python,
        # …) used to kill this task SILENTLY: we keep a strong reference to
        # it, so "Task exception was never retrieved" never fires and the
        # daemon looks perfectly healthy while nothing between turns is ever
        # consumed or surfaced. Log it and reopen the stream instead of dying
        # — a dead drainer is invisible from the outside, so it must be
        # impossible.
        log.error("idle drain crashed: %r — reopening the stream", exc)
        gen = None
        self._drain_pending = None
        await asyncio.sleep(0.5)

  def _handle_idle_message(self, message: object) -> None:
    """Classify a spontaneous (idle) SDK message; surface it if visible.

    Runs on the SDK loop. Surfacing goes through the synchronous
    ``_on_idle_event`` callback (same threading contract as run_turn's
    ``on_event``) — the host marshals the Lark send to the main loop
    internally.
    """
    from claude_agent_sdk import (
      AssistantMessage, ResultMessage, TaskNotificationMessage,
      TaskStartedMessage, UserMessage,
    )

    log.debug(
      "idle message: %s subtype=%s",
      type(message).__name__, getattr(message, "subtype", ""))
    ev: TurnEvent | None = None
    if isinstance(message, UserMessage):
      # A Monitor firing does NOT arrive as a TaskNotificationMessage: the
      # CLI injects the event into the model's own context as a user message
      # (`<task-notification><task-id>b7iwbj9nu</task-id>…`) and lets the
      # model answer it, which is the spontaneous turn we surface. Without
      # this the report has no task identity and every fire posts a new card
      # instead of appending to the Monitor's own (2026-10-29).
      task_id = _notification_task_id(_user_message_text(message))
      if task_id:
        self._idle_task_id = task_id
        # One event, one answer: don't let a previous partial answer leak in.
        self._idle_turn_texts.clear()
      return
    if isinstance(message, TaskNotificationMessage):
      # A background task completed while idle — surface a "task done"
      # notification. Clear any in-flight spontaneous-turn text so this
      # notification is a clean breadcrumb (the CLI may then run a follow-up
      # spontaneous turn whose own text gets its own card).
      self._idle_turn_texts.clear()
      self._idle_task_id = message.task_id
      ev = BackgroundTaskDoneEvent(
        task_id=message.task_id,
        status=getattr(message, "status", "") or "",
        summary=getattr(message, "summary", "") or "",
        output_file=getattr(message, "output_file", "") or "",
      )
    elif isinstance(message, AssistantMessage):
      text = "".join(
        block.text for block in getattr(message, "content", [])
        if getattr(block, "text", None))
      for block in getattr(message, "content", []) or []:
        # Remember which tool each tool_use_id spawned; TaskStartedMessage
        # needs it to say whether the new task is a Monitor (see the field
        # comment above). Only Monitor inputs are kept — holding every tool's
        # input keeps whole file bodies alive for the drainer's lifetime.
        name = getattr(block, "name", None)
        use_id = getattr(block, "id", None)
        if not name or not use_id:
          continue
        self._idle_tool_names[use_id] = name
        if name == "Monitor":
          tool_input = getattr(block, "input", None)
          if isinstance(tool_input, dict):
            self._idle_monitor_inputs[use_id] = tool_input
      if text:
        self._idle_turn_texts.append(text)
      return
    elif isinstance(message, TaskStartedMessage):
      # A Monitor armed by a turn the CLI ran itself (the wrap-up turn after
      # a notification, for instance). The marker card IS the watch's card,
      # so the host has to learn about the arming here too — otherwise the
      # watch owns no card and every fire it produces is unattributable.
      monitor = self._idle_monitor_inputs.get(message.tool_use_id or "", {})
      command = monitor.get("command", "")
      timeout_ms = monitor.get("timeout_ms", 0)
      ev = TaskStartedEvent(
        task_id=message.task_id,
        description=message.description or "",
        task_type=message.task_type or "",
        tool_name=self._idle_tool_names.get(message.tool_use_id or "", ""),
        command=command if isinstance(command, str) else "",
        timeout_ms=timeout_ms if isinstance(timeout_ms, int) else 0,
      )
    elif isinstance(message, ResultMessage):
      # This reader can claim a Result the ledger still owes (a previous
      # turn's straggler). Count it, or the next turn boundary will drain
      # for it, find nothing, and reconnect for an answer already delivered.
      self._ledger.consume_if_owed()
      # Resolve the notification this turn answers BEFORE deciding whether it
      # produced text: the resolver advances a transcript cursor, so calling
      # it only for visible turns would leave it one row behind from then on
      # and hand every later report its PREDECESSOR's watch.
      task_id = self._idle_task_id
      if self._idle_task_id_source is not None:
        task_id = self._idle_task_id_source(
          getattr(message, "session_id", "") or "") or task_id
      if self._idle_turn_texts:
        ev = BackgroundTurnDoneEvent(
          text="\n".join(self._idle_turn_texts),
          cost=getattr(message, "total_cost_usd", 0) or 0.0,
          task_id=task_id,
        )
        self._idle_turn_texts.clear()
      # The turn is over either way — a leftover id would be worn by the NEXT
      # turn's report, which belongs to a different watch.
      self._idle_task_id = ""
      # The spontaneous turn is over: its tool_use ids can never be matched
      # again, and keeping them would leak one entry per tool call for the
      # life of the daemon.
      self._idle_tool_names.clear()
      self._idle_monitor_inputs.clear()
    else:
      # SystemMessage (thinking / compact / progress), TaskProgress, stream
      # events — nothing worth surfacing idle.
      return

    if ev is None:
      return
    if self._on_idle_event is None:
      log.info("idle drain: discarding %s (no notifier configured)",
               type(ev).__name__)
      return
    try:
      self._on_idle_event(ev)
    except Exception as exc:
      log.warning("idle drain notifier failed: %s", exc)

  def cancel(self) -> None:
    """Signal the SDK thread to abort reconnect loops."""
    self._cancelled.set()

  def was_cancelled(self) -> bool:
    """Whether ``cancel()`` was called since the last turn started."""
    return self._cancelled.is_set()

  async def run_turn_with_reconnect(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
    stale_tasks: set[str] | None = None,
    options: object = None,
    options_factory: Callable[[], object] | None = None,
    max_attempts: int = 3,
    is_paused: Callable[[], bool] | None = None,
    steer_probe: Callable[[str, list[str]], int] | None = None,
  ) -> tuple[float, JsonObject]:
    """Run turn with automatic reconnect on timeout or disconnection.

    On timeout or client disconnection, reconnects and retries. On the
    last attempt, raises immediately without wasting a reconnect.
    Checks _cancelled flag between attempts so interrupt can abort.

    options_factory: optional callable invoked before each reconnect to
    produce fresh options. Used by ClaudeCodingAgent to inject
    `resume=<latest_session_id>` so a mid-turn watchdog reconnect
    preserves conversation context. Falls back to the static `options`
    parameter when not provided.
    """
    from .claude_turn import (
      EmptyResponseError, IncompleteTurnError, NonRetryableAPIError,
      StaleLeakError, TransientAPIError,
    )  # avoid import cycle
    # PrefillMemoryGuardError is not a connection/client failure: retrying
    # the same prompt would hit the same limit. Let the Claude adapter catch
    # it, compact once, and retry — never burn a reconnect round on it.
    self._cancelled.clear()
    # A turn may complete without a final answer:
    #   - EmptyResponseError: the CLI's "No response requested." placeholder —
    #     the model returned nothing.
    #   - IncompleteTurnError: the turn ended on a thinking/tool-only tail —
    #     the model's final text was cut off mid-generation.
    # Neither is a CLI failure: the subprocess is healthy, and reconnecting
    # would replay the session and likely re-introduce the same broken
    # completion. Retry the same prompt on the SAME client, bounded, so the
    # model continues the job (its partial work is preserved in history); then
    # give up so the host surfaces an explicit error card instead of a
    # misleading empty/fragment "Done ✓".
    incomplete_retries = 1
    # ---- Turn-boundary invariant (see claude_turn.ResultLedger) ----
    # A turn must never query over a stream that still owes Results from a
    # previous one. Those Results are the previous turn's output arriving too
    # late to be claimed; leave them on the stream and the CLI's next Result
    # lands beside them, so THIS turn consumes the OLD answer and its own is
    # stranded — every card one message behind, permanently (+1 turn lag).
    # So: read them off first (they are surfaced as late output), and if they
    # are not there to be read, reconnect — the obligation dies with the old
    # subprocess instead of leaking forward.
    if not self._ledger.settled:
      log.warning(
        "turn boundary: stream still owes %d result(s) %r — draining before "
        "this turn's query", self._ledger.outstanding, self._ledger)
      drained = await self.run_on_sdk_loop(self._boundary_drain(on_event))
      if not self._ledger.settled:
        fresh = options_factory() if options_factory is not None else options
        if fresh is None or self._cancelled.is_set():
          # Cannot reconnect — carry the obligation into the turn instead.
          # The ledger makes the turn owe both Results, so the late answer is
          # still delivered here rather than stranded (just attributed to this
          # turn). Noisy, but never a desync.
          log.warning(
            "turn boundary: %d result(s) still owed after draining %s and no "
            "options to reconnect with — carrying them into this turn",
            self._ledger.outstanding, drained)
        else:
          log.warning(
            "turn boundary: %d result(s) still owed after draining %s — "
            "reconnecting so they die with the old stream",
            self._ledger.outstanding, drained)
          await self.reconnect(fresh)  # resets the ledger
    for attempt in range(max_attempts):
      if self._cancelled.is_set():
        raise asyncio.CancelledError("SDK turn cancelled")
      try:
        return await self.run_turn(
          prompt, on_event, stale_tasks=stale_tasks, is_paused=is_paused,
          steer_probe=steer_probe, resumed=(attempt > 0))
      except (EmptyResponseError, IncompleteTurnError) as exc:
        if incomplete_retries <= 0:
          log.warning("SDK turn %s (no retries left) — giving up",
                      type(exc).__name__)
          raise
        incomplete_retries -= 1
        log.warning(
          "SDK turn %s — retrying same prompt on same client "
          "(%d retry left): %s", type(exc).__name__, incomplete_retries,
          str(exc)[:200])
        # No flag: the ledger still owes whatever this attempt never consumed,
        # so the next attempt owes two and drains both (see ResultLedger).
        continue
      except PrefillMemoryGuardError:
        raise
      except NonRetryableAPIError:
        log.warning("SDK turn non-retryable API error — closing client")
        await self.close_client()
        raise
      except (TimeoutError, TransientAPIError, RuntimeError, _CLIConnectionError) as exc:
        exc_msg = str(exc).lower()
        is_transient_api = isinstance(exc, TransientAPIError)
        is_disconnected = (
          isinstance(exc, _CLIConnectionError)
          or (isinstance(exc, RuntimeError)
              and not is_transient_api
              and "not connected" in exc_msg)
        )
        if isinstance(exc, TimeoutError) or is_disconnected or is_transient_api:
          if isinstance(exc, StaleLeakError):
            # #788 stale leak: reconnect with resume preserves history;
            # NO interrupt (the wedged control channel is dead — _do_close
            # SIGKILLs the subprocess, which is strictly more thorough).
            label = "stale-leak-resume"
          elif is_transient_api:
            label = "transient-api-error"
          elif is_disconnected:
            label = "disconnected"
          else:
            label = "hung"
          log.warning("SDK turn %s (attempt %d/%d)", label, attempt + 1, max_attempts)
          fresh_options = options_factory() if options_factory is not None else options
          if attempt == max_attempts - 1 or fresh_options is None:
            await self.close_client()
            raise
          if self._cancelled.is_set():
            raise asyncio.CancelledError("SDK turn cancelled")
          log.info("Reconnecting...")
          # Fresh subprocess with resume= — a clean stream, and reconnect()
          # resets the ledger with it, so the next attempt owes exactly one.
          await self.reconnect(fresh_options)
        else:
          raise  # Other RuntimeErrors should not be retried
    raise RuntimeError(f"SDK turn failed after {max_attempts} attempts")

  async def interrupt(self) -> None:
    """Interrupt the current SDK turn.

    Sets the per-turn interrupt flag FIRST so ``turn._single_turn``, when it
    processes the interrupted turn's ResultMessage, knows the thinking-only
    tail is a user stop — not an IncompleteTurnError to retry.
    """
    if self._client is None:
      return
    self._interrupt_holder[0] = True

    async def _interrupt():
      try:
        client = self._client_on_sdk_loop()
        if client is None:
          return
        await client.interrupt()
      except Exception as e:
        log.warning("interrupt() error: %s", e)

    await self.run_on_sdk_loop(_interrupt())

  async def steer(self, text: str) -> bool:
    """Inject a user message into the RUNNING turn via the bidirectional
    stream. The SDK speaks ``claude --input-format stream-json``; a user
    message written while a turn is in flight reaches the running turn. Returns
    True if the message was written, False if no client.

    Timing-dependent outcome: if the steer lands before the model commits to
    finishing, the CLI FOLDS it into the current turn (one Result). If it lands
    late, the CLI processes it as a SEPARATE turn with its OWN ResultMessage.
    We therefore set ``_steer_holder`` so turn._single_turn keeps consuming
    past the first Result (until the CLI is quiescent) and drains that extra
    Result into the same run_turn — otherwise it strands in the receive buffer
    and the next turn replies with the previous turn's answer (+1 turn lag).
    """
    if self._client is None:
      return False

    async def _steer():
      # Read on the SDK loop. A terminal callback or Stop may have won the
      # race while this request was crossing from the host loop.
      if self._drain_enabled or self._interrupt_holder[0]:
        return False
      try:
        client = self._client_on_sdk_loop()
        if client is None:
          return False
        await client.query(text)
        # Mark this turn as steered so _single_turn drains any follow-on
        # Result rather than stranding it (both fold and late-steer cases).
        self._steer_holder[0] = True
        self._steer_texts.append(text)
        # The CLI accepted the steer: it now owes a Result for it as well. If
        # it FOLDS the steer into the running turn instead (one Result for two
        # queries) the ledger over-counts by one — the turn reconciles that
        # against the transcript probe, which is the same evidence it uses to
        # decide it may end (see claude_turn.ResultLedger.reconcile_to).
        self._ledger.owe()
        return True
      except Exception as e:
        log.warning("steer query() error: %s", e)
        return False

    return bool(await self.run_on_sdk_loop(_steer()))

  def stop(self) -> None:
    """Stop the SDK thread."""
    self.stop_idle_drain()
    self._cancelled.set()
    if self._loop and self._lifecycle_q is not None:
      # Ask the owner to clean up the active client (if any) and exit.
      # Bounded wait so a hung client cannot block shutdown indefinitely.
      try:
        fut: Future = Future()
        self._loop.call_soon_threadsafe(
          self._lifecycle_q.put_nowait, (_CMD_STOP, None, fut))
        try:
          fut.result(timeout=5)
        except Exception as e:
          log.warning("Lifecycle owner stop did not complete cleanly: %s", e)
      except RuntimeError as e:
        # Loop may already be stopped
        log.debug("Could not enqueue stop command: %s", e)
    if self._loop:
      try:
        self._loop.call_soon_threadsafe(self._loop.stop)
      except RuntimeError:
        pass
    if self._thread:
      self._thread.join(timeout=1)
    log.info("SDK thread stopped")


def _set_future_result(future: Future, result: object) -> None:
  if not future.done():
    future.set_result(result)


def _set_future_exception(future: Future, exc: BaseException) -> None:
  if not future.done():
    future.set_exception(exc)
