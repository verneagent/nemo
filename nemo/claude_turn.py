"""Claude Agent SDK turn execution — consume the SDK message stream, emit
agent-agnostic turn events.

This is the Claude-SPECIFIC turn consumer, kept OUT of the neutral ``turn.py``
(which holds only the agent-agnostic event vocabulary + the shared usage
schema). It imports ``claude_agent_sdk`` message types and encodes the Claude
CLI's error-surfacing / stream conventions, so per AGENTS.md it belongs in the
concrete adapter layer, not in an agnostic module. ``SDKThread`` is its only
caller. (It lives in its own leaf module rather than inside ``claude_agent.py``
because ``sdk_thread`` imports ``run_turn`` while ``claude_agent`` imports
``SDKThread`` — colocating them there would create an import cycle.)

One entry point: run_turn().
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Callable

from .cards import tool_use_summary
from .turn import (
  AnswerDeltaEvent, AnswerEvent, CompactNoticeEvent, DoneEvent, ErrorEvent,
  ProgressEvent, RateLimitNoticeEvent, StaleLeakNoticeEvent, TaskDoneEvent,
  TaskStartedEvent, TurnEvent, canonical_usage,
)
from .types import JsonObject, TurnClient

log = logging.getLogger(__name__)


def _usage_int(usage: JsonObject, key: str) -> int:
  """Read a token count from a raw usage dict, coercing to a non-negative int."""
  value = usage.get(key)
  if isinstance(value, bool):  # bool is an int subclass — reject it explicitly
    return 0
  if isinstance(value, (int, float)):
    return max(0, int(value))
  return 0


def normalize_claude_usage(usage: JsonObject) -> JsonObject:
  """Map Claude's ResultMessage.usage (already per-turn) into canonical form.

  Claude's native keys (input_tokens / cache_read_input_tokens /
  cache_creation_input_tokens / output_tokens) line up directly; we just drop
  the extras (server_tool_use, service_tier, …) and add total_tokens. An empty
  usage stays empty so the card omits the line entirely.

  Inclusive-style upstream workaround — jundot/omlx#1487 (v0.3.8 through at
  least v0.3.12): omlx's Anthropic shim reports ``input_tokens`` INCLUSIVE of
  ``cache_read_input_tokens + cache_creation_input_tokens``, violating
  Anthropic's disjoint-triple contract. Without correction the canonical
  ``i`` and ``total_tokens`` end up roughly 2× the real values. Detect via
  exact equality (real Anthropic essentially never has new-uncached input
  that precisely matches the cached prefix sum — a typical Claude turn has
  ``input_tokens`` ≈ tens while ``cache_read`` ≈ tens of thousands) and
  subtract. Remove once omlx ships the fix.
  """
  if not usage:
    return {}
  raw_input = _usage_int(usage, "input_tokens")
  cache_read = _usage_int(usage, "cache_read_input_tokens")
  cache_creation = _usage_int(usage, "cache_creation_input_tokens")
  output_tokens = _usage_int(usage, "output_tokens")
  cache_sum = cache_read + cache_creation
  if cache_sum > 0 and raw_input == cache_sum:
    log.info(
      "Inclusive-usage upstream detected (omlx#1487 shape): "
      "raw_input=%d == cache_read+cache_creation=%d+%d — clamping i to 0",
      raw_input, cache_read, cache_creation,
    )
    input_tokens = 0
  else:
    input_tokens = raw_input
  return canonical_usage(
    input_tokens=input_tokens,
    cache_read=cache_read,
    cache_creation=cache_creation,
    output_tokens=output_tokens,
  )

# SDK #788 — stale TaskNotification leak.
#
# A background task spawned in an earlier turn can complete *after* that
# turn ends; the SDK then queues its TaskNotification and leaks it at the
# FRONT of the next turn's stream. The model sees it and answers the stale
# instead of the user's new prompt.
#
# The leak is a *stream/transport* artifact of the wedged claude CLI
# subprocess — NOT durable conversation history. We proved (scripts/
# poc_resume_recovery.py, 5/5 deterministic repro+recovery) that the clean,
# deterministic fix is: detect the leak via the ``task_id ∈ stale_tasks``
# check, raise StaleLeakError, and let SDKThread.run_turn_with_reconnect
# tear the subprocess down and reconnect with ``resume=<session_id>`` (NO
# interrupt — the wedged control channel is dead; the SIGKILL in
# _do_close is strictly more thorough). The resumed subprocess replays
# clean history from the session jsonl, so the leaked turn never recurs
# and conversation context is preserved.
#
# This replaces the earlier nonce-drain workaround, which polluted
# conversation history with synthetic user/assistant pairs and could
# pattern-train the model to reply "ack" to real prompts.


class TransientAPIError(RuntimeError):
  """claude CLI surfaced a recoverable API/network error as turn output.

  Raised from _single_turn when an AssistantMessage / ResultMessage body
  matches a transient-error pattern (e.g. ECONNRESET to api.anthropic.com).
  The claude subprocess is usually wedged in this state; SDKThread's
  reconnect loop catches this and spawns a fresh CLI.
  """


class NonRetryableAPIError(RuntimeError):
  """claude CLI surfaced a provider/account error that retrying won't fix."""


class PrefillMemoryGuardError(RuntimeError):
  """The provider rejected the prompt because prefill KV memory exceeds its guard.

  Not transient: retrying the identical prompt hits the same limit. The
  Claude adapter recovers by running one native ``/compact`` turn and then
  retrying the original prompt once with the shrunken context.
  """


class StaleLeakError(TransientAPIError):
  """A prior turn's stale TaskNotification leaked into this turn's stream.

  See the module note above (SDK #788). Raised from ``_single_turn`` the
  moment a ``TaskNotificationMessage`` whose id is in ``stale_tasks``
  appears. Subclasses ``TransientAPIError`` so the existing
  ``SDKThread.run_turn_with_reconnect`` path catches it and recovers by
  reconnecting with ``resume=<session_id>`` (no interrupt) then retrying
  the *real* user prompt on the fresh, clean-history subprocess.
  """


class EmptyResponseError(RuntimeError):
  """The turn completed (a ResultMessage arrived) but produced no real output.

  The claude CLI's empty-completion placeholder ("No response requested.")
  finalizes a ResultMessage with empty content and zero cost — the model
  returned nothing. Finalizing the card as a misleading empty "Done ✓" is
  worse than surfacing the failure: ``SDKThread.run_turn_with_reconnect``
  retries the SAME prompt on the SAME client (no reconnect — the CLI is
  healthy; a reconnect replay would re-introduce the same empty completion),
  and if it repeats, the host shows an explicit empty-response error card.
  """


class IncompleteTurnError(RuntimeError):
  """The turn completed (a ResultMessage arrived) but ended on a thinking-only
  or tool-only tail — the model's final TEXT answer never arrived.

  A healthy Claude/DeepSeek/… turn always ends with a text block (the answer);
  thinking precedes text. A turn whose last emitted event is a ProgressEvent
  (thinking or tool use) with no following AnswerEvent means the generation was
  CUT OFF mid-stream — observed as the model streaming its plan ("let me look
  at 1. … 2. … 3. …") and then the turn ending with stop_reason=None, e.g. an
  upstream output/token cut on a proxied model. The old behavior compensated
  the thinking fragment into an AnswerEvent and finalized a misleading "Done ✓"
  card the user reads as "stopped halfway". ``run_turn_with_reconnect`` retries
  the SAME prompt on the SAME client so the model continues the job (its
  partial work is preserved in the session history); a repeat surfaces an
  explicit error card. Suppressed when ``interrupted()`` is true (the user
  pressed stop — that end is intentional, not a bug).
  """


# The claude CLI surfaces API/network failures with a hard-coded "API Error:"
# prefix at the START of the result text. We only match that exact prefix to
# avoid false positives when the model is legitimately discussing these error
# codes (e.g. user asks "what does ECONNRESET mean?" — the model's answer
# wouldn't START with "API Error:").
_CLI_ERROR_PREFIX = "API Error:"

# Finer-grained body patterns; these are checked ONLY when the CLI-error
# prefix is present OR ResultMessage.is_error=True is set. They help us log
# a useful label; they are NOT used for standalone string matching.
_TRANSIENT_ERROR_SIGNALS: tuple[str, ...] = (
  "unable to connect",
  "econnreset",
  "econnrefused",
  "etimedout",
  "enetunreach",
  "eai_again",
  "socket hang up",
  "fetch failed",
  "timed out",
  "network",
)

_NON_RETRYABLE_ERROR_SIGNALS: tuple[str, ...] = (
  "402",
  "insufficient balance",
  "insufficient_quota",
  "quota exceeded",
  "billing",
  "payment required",
)

# oMLX's prefill memory guard rejects a prompt when the KV+SDPA peak would
# exceed its limit (e.g. "API Error: 400 oMLX prefill memory guard rejected
# this prompt: Prefill would require ~70.85 GB peak ..."). Unlike a transient
# network error, retrying the same prompt cannot help; compacting the session
# shrinks the prompt. Match only the CLI error channel (API Error prefix or
# ResultMessage.is_error) so a model discussing the guard isn't misread.
_PREFILL_MEMORY_GUARD_SIGNALS: tuple[str, ...] = (
  "prefill memory guard",
  "prefill would require",
)


def _looks_like_transient_api_error(text: str, *, is_error_flag: bool = False) -> bool:
  """Return True only when the body clearly came from the CLI error channel.

  Matches if EITHER:
    - the text starts with the CLI's 'API Error:' prefix, OR
    - ResultMessage.is_error was set AND at least one transient signal
      (ECONNRESET, timed out, etc) appears in the body.
  Prefix-anchored matching means user messages like
  "what does ECONNRESET mean?" will NOT trip the detector.
  """
  if not text:
    return False
  stripped = text.lstrip()
  if stripped.startswith(_CLI_ERROR_PREFIX):
    return True
  if is_error_flag:
    lowered = text.lower()
    return any(sig in lowered for sig in _TRANSIENT_ERROR_SIGNALS)
  return False


def _looks_like_non_retryable_api_error(
  text: str,
  *,
  is_error_flag: bool = False,
) -> bool:
  """Return True for provider/account failures that should not be retried."""
  if not text:
    return False
  stripped = text.lstrip()
  if not stripped.startswith(_CLI_ERROR_PREFIX) and not is_error_flag:
    return False
  lowered = text.lower()
  return any(sig in lowered for sig in _NON_RETRYABLE_ERROR_SIGNALS)


def _looks_like_prefill_memory_guard_error(
  text: str,
  *,
  is_error_flag: bool = False,
) -> bool:
  """Return True when the provider rejected the prompt for prefill memory."""
  if not text:
    return False
  stripped = text.lstrip()
  if not stripped.startswith(_CLI_ERROR_PREFIX) and not is_error_flag:
    return False
  lowered = text.lower()
  return any(sig in lowered for sig in _PREFILL_MEMORY_GUARD_SIGNALS)


# Leaked tool-call markup.
#
# The model emitted an Anthropic function-call invocation as PLAIN TEXT —
# `<invoke name="...">...</invoke>` — instead of a structured tool_use block.
# The SDK only ever executes structured tool_use, so the intended tool never
# runs; when this is the turn's FINAL message the turn ends early and the raw
# markup would otherwise be rendered as a bogus "Done ✓" answer.
#
# Observed on Opus after auto-compaction in long, screenshot-heavy tool loops,
# e.g. the final message of a simulator-driving turn was the bare text:
#   court
#   <invoke name="Read">
#   <parameter name="file_path">/tmp/vf_agent.png</parameter>
#   </invoke>
# — so the screenshot was never read and the turn died with that markup as the
# card body. We can't make the tool run from here, but we MUST NOT present the
# markup as a successful answer; we wrap it in an explicit anomaly notice.
#
# Precision: require BOTH a `<invoke name=` opener and a matching `</invoke>`
# closer, and bail if the text contains a ``` fence (the model is then
# *displaying* the syntax in a code block — e.g. explaining tool-call format —
# not emitting a call). The `antml:` namespace variant is matched too.
_LEAKED_INVOKE_OPEN_RE = re.compile(r"<(?:antml:)?invoke\s+name\s*=", re.IGNORECASE)
_LEAKED_INVOKE_CLOSE_RE = re.compile(r"</(?:antml:)?invoke>", re.IGNORECASE)

_LEAKED_TOOL_CALL_NOTICE = (
  "⚠️ 模型把一个工具调用写成了纯文本（`<invoke …>`），该工具并未真正执行，"
  "本轮动作未完成。下面是模型的原始输出：\n\n"
)


def _looks_like_leaked_tool_call(text: str) -> bool:
  """True when an assistant TEXT block is actually an unparsed tool call.

  See the module note above. False (intentionally) when the markup sits inside
  a ``` fence, since that is the model showing the syntax rather than invoking
  it — the observed real leaks arrive as bare, un-fenced text.
  """
  if not text or "```" in text:
    return False
  return bool(_LEAKED_INVOKE_OPEN_RE.search(text)) and bool(
    _LEAKED_INVOKE_CLOSE_RE.search(text))


# The claude CLI's empty-completion placeholder: when the model decides no
# response is needed it finalizes the turn with a ResultMessage whose result
# (or assistant text) is exactly this. Treating it as content would present a
# misleading empty "Done ✓" card. Matched case-insensitively after trimming
# surrounding quotes.
_EMPTY_RESPONSE_PLACEHOLDERS: frozenset[str] = frozenset({
  "no response requested",
  "no response requested.",
  "no response required",
  "no response required.",
  "no response needed",
  "no response needed.",
})


def _message_tool_summaries(blocks: list[object]) -> list[str]:
  """One summary per tool call in ONE assistant message, in the model's order.

  Every ToolUseBlock is kept. Keeping only the last one hid a batched
  Read+Grep+Bash down to its final call, which made the live card look like
  the model only ever ran Bash (2026-12-12, "工具调用总是 Bash").
  """
  from claude_agent_sdk import ToolUseBlock
  return [
    tool_use_summary(b.name, b.input)
    for b in blocks
    if isinstance(b, ToolUseBlock)
  ]


def _should_mark_incomplete(tool_blocks: list[object], text: str) -> bool:
  """Whether ONE assistant message leaves the turn unfinished.

  A message that asked for tools and wrote no text means the model is waiting
  for a tool result, so a Result arriving now is a cut-off turn (the caller
  raises ``IncompleteTurnError``). The judgement belongs to the MESSAGE: the
  old rule consulted the running ``last_emitted``, so a tool-only message
  that followed an answered one inherited "answer" and a truncated turn was
  finalized as a successful Done card.

  Text that only LOOKS like an answer does not count: the CLI's empty-
  completion placeholder ("No response requested.") is skipped by the text
  branch and must not make a tool-carrying message look answered.
  """
  return bool(tool_blocks) and (not text or _is_empty_response_text(text))


def _is_empty_response_text(text: str) -> bool:
  """True when text is the CLI's empty-completion placeholder, not an answer.

  Also true for the all-whitespace / quote-wrapped variants the CLI emits for
  the same "model returned nothing" state.
  """
  if not text:
    return True
  stripped = text.strip().strip("'\"`")
  if not stripped:
    # Whitespace-only / quotes-only: the same "model produced nothing" state.
    return True
  return stripped.lower() in _EMPTY_RESPONSE_PLACEHOLDERS


# If receive_messages() yields nothing for this long, assume the turn is stuck.
# SDK docs: "If no ResultMessage is received, the iterator continues indefinitely."
# Must be generous — Agent spawning and complex edits can go quiet for minutes.
HEARTBEAT_TIMEOUT = 300  # seconds

# If the SDK keeps emitting non-progress messages (SystemMessage,
# RateLimitEvent) but never resumes real work, we'd wait forever because every
# such message resets HEARTBEAT_TIMEOUT above. PROGRESS_TIMEOUT caps the
# duration between two REAL progress events (AssistantMessage, tool use,
# ResultMessage, Task* messages). When exceeded we raise TimeoutError so the
# SDKThread reconnect loop spawns a fresh CLI. Observed case: claude CLI
# enters a rate-limit retry loop that emits SystemMessage every ~1 min
# indefinitely.
PROGRESS_TIMEOUT = 240  # seconds — 4 minutes without real work = stuck

# After a ResultMessage arrives on a turn that had a steer injected, the CLI
# may process that steer as its OWN follow-on turn with its OWN ResultMessage.
# We must NOT stop reading at the first Result (that strands the steer's answer
# + Result in the receive buffer, where the NEXT turn drains it → permanent +1
# turn lag: every question gets the previous turn's answer). Instead we keep
# consuming until the CLI goes quiescent — i.e. no new message for
# QUIESCENCE_TIMEOUT. Any steer-continuation Result is thus folded into the
# SAME run_turn and nothing is left to strand. A steer that was *folded* (0
# extra Result) simply idles out this window; a *late* steer streams its
# continuation within it. This is Result-as-event, not Result-as-return.
QUIESCENCE_TIMEOUT = 8  # seconds of CLI silence after a Result = turn complete

# On a turn resumed after a reconnect (SDKThread.run_turn_with_reconnect
# attempt > 0), the CLI replays session history and may first finalize a
# SPURIOUS EMPTY ResultMessage: the model, seeing its own prior work in the
# replayed history, emits the "No response requested." placeholder and only
# then processes the re-sent prompt for real (observed: empty Result at
# 10:56:57, real answer streaming ~14s later). Breaking at that first Result
# (as a normal turn does) strands the real answer in the receive buffer →
# the NEXT turn drains it → permanent +1 turn lag. So resumed turns do NOT
# break at the first Result; they drain. This bounds that drain: if the real
# continuation's first message hasn't arrived within RESUME_DRAIN_TIMEOUT of
# the empty first Result, the resumed turn is genuinely empty — we end it
# cleanly (no 240s progress-budget spin) so the empty-response detection
# raises EmptyResponseError and the prompt is retried.
RESUME_DRAIN_TIMEOUT = 90  # seconds

# A ResultMessage whose only output is thinking/tool text does NOT prove the
# model was cut off: its final TEXT block can land seconds AFTER the Result.
# Observed 2026-09-20: Result at 22:47:05, quiescence fired at 22:47:13 (8s),
# the final text arrived at 22:47:14 — 1.6s too late. Declaring the turn
# incomplete there raises IncompleteTurnError, and the same-client retry that
# follows re-queries while that late text is still streaming: the retry then
# consumes the late text as ITS OWN result and strands its own answer in the
# receive buffer → permanent +1 turn lag (every later turn replies to the
# PREVIOUS message). So a text-less (thinking OR tool) tail gets
# INCOMPLETE_DRAIN_TIMEOUT of extra silence to produce its final text before
# the turn is declared incomplete. Chosen well above the observed 9.6s lag and
# the 15s steer continuation lag; the turn is already broken at this point, so
# the extra wait only delays the retry, it does not risk a good turn.
INCOMPLETE_DRAIN_TIMEOUT = 30  # seconds

# How long a turn that ALREADY has an unresolved obligation on the stream (a
# retry over a previous attempt's in-flight query — see ResultLedger) waits for
# the extra Result before giving up. The ledger is what says a second Result is
# owed; this bound only caps how long we wait for it. It must exceed the
# observed continuation gap (17s, incident 2026-09-20 22:47); retries are rare,
# so waiting when the second Result never comes is an acceptable price.
RETRY_DRAIN_TIMEOUT = 30  # seconds


@dataclass(frozen=True)
class AttemptBooks:
  """The ledger as ONE attempt must read it: a snapshot taken before its query.

  The ledger's counters are cumulative for the client's LIFETIME; a turn needs
  them for one OPERATION. Conflating the two is a real bug that was written
  once already: turn N computed ``max(ledger.owed, 1)`` and waited for N
  Results — the ones consumed turns ago — so it hung past quiescence on the
  progress timeout. Taking a snapshot makes the moment explicit and hands back
  only per-attempt numbers, so there is no cumulative count left to misread.
  """

  owed_at_start: int
  carried: int

  def expected_results(self, steer_continuations: int) -> int:
    """How many Results THIS attempt must read off the stream before it ends.

    Its carry-over (a previous attempt on this same stream that never consumed
    its Result), its own Result, and one per steer the CLI ran as its own turn.
    """
    return self.carried + 1 + steer_continuations

  def owed_ceiling(self, steer_continuations: int) -> int:
    """``reconcile_to``'s argument: never write the books below what this
    attempt itself created, so a real obligation can never be erased."""
    return self.owed_at_start + 1 + steer_continuations


class ResultLedger:
  """How many ResultMessages the SDK stream still owes this client.

  ``receive_messages()`` is a single-consumer, stateful stream that outlives
  any one turn. A turn that stops reading while the CLI still owes it a Result
  strands that Result in the buffer, where the next reader claims it as its own
  answer: the permanent +1 turn lag, three incidents running (2026-07-16 steer
  continuation, 2026-08-20 resumed turn, 2026-09-20 same-client retry).

  Each of those fixes added another flag encoding one more way to be owed a
  Result (``steered`` / ``resumed`` / ``retry_same_client``). This replaces all
  of them with the count itself: every event that creates an obligation calls
  ``owe()``, every ResultMessage read off the stream calls ``consume()``, and
  the stream is SETTLED when the two are equal. Correctness no longer depends
  on guessing whether more output is coming — only the *bound* on how long we
  wait for it does.

  ``owe()`` may over-count: the CLI FOLDS a steer that lands early into the
  running turn, emitting one Result for two queries. That direction is safe —
  over-counting only makes a turn wait longer, and the wait is bounded.
  Under-counting is what strands output.

  The counters are PRIVATE and cumulative for the client's whole lifetime, so
  a turn must never read them directly: turn N reading ``owed`` computes an
  expectation of N and waits for Results that were consumed turns ago. Ask for
  an ``AttemptBooks`` snapshot (``begin_attempt``) instead — that is what
  fixes the moment and turns the cumulative count into per-attempt numbers.
  """

  def __init__(self) -> None:
    self._owed = 0
    self._consumed = 0

  def begin_attempt(self) -> AttemptBooks:
    """Snapshot the books for a query about to be issued.

    Take it BEFORE owing that query: anything already on the books is then by
    definition a carry-over, i.e. a previous attempt on this same stream that
    never consumed its Result. That is what "same-client retry" MEANS — the
    count says it, so no flag has to.
    """
    return AttemptBooks(owed_at_start=self._owed, carried=self.outstanding)

  def owe(self, n: int = 1) -> None:
    """Record that n more Results are owed: a query was accepted by the CLI."""
    self._owed += n

  def consume(self) -> None:
    """Record one ResultMessage read off the stream.

    Never counts past ``owed``: a surplus (two Results for one query, as a
    resumed turn's empty placeholder plus its real continuation produces)
    would carry forward and silently cancel the NEXT obligation — consumed
    would equal owed the moment the next turn queried, so that turn would
    believe it was settled before a single message arrived.
    """
    self._consumed = min(self._consumed + 1, self._owed)

  def consume_if_owed(self) -> bool:
    """Consume one owed Result; no-op when nothing is owed.

    For readers OTHER than the turn runner — currently the between-turn idle
    drainer, which holds the same stream while no turn is running. An owed
    Result is still this client's obligation no matter who read it off, so
    failing to count it would leave the ledger owed forever and make every
    later turn boundary drain-then-reconnect for an answer that already
    arrived.

    But a *spontaneous* idle turn's Result is NOT ours, and counting it would
    do the same damage as the surplus described in ``consume``. Hence the
    conditional.

    Returns whether it consumed.
    """
    if self.outstanding == 0:
      return False
    self.consume()
    return True

  def reconcile_to(self, owed_ceiling: int) -> int:
    """Write the books down to an authoritative count of what is owed.

    ``owe()`` can only see that the CLI ACCEPTED a query, and the CLI folds an
    early steer into the running turn — one Result for two queries — so a
    folded steer leaves an obligation that will never be discharged. The
    transcript probe is the authority on how many steer continuations are
    really live (the same evidence the turn uses to decide it may end), so the
    turn reconciles the ledger against it.

    Never raises the count, and never writes below the caller's ceiling (which
    always includes the carry-over, so a real obligation can never be erased
    here). Idempotent: calling it repeatedly with the same ceiling writes
    nothing more, so a turn that passes quiescence several times cannot erode
    the books twice.

    Returns how many obligations were written off.
    """
    ceiling = min(self._owed, owed_ceiling)
    written_off = self._owed - ceiling
    self._owed = ceiling
    # A Result can land for a steer the probe called folded — the probe reads
    # the transcript, which lags the stream. Keep consumed within the books.
    self._consumed = min(self._consumed, self._owed)
    return written_off

  def reset(self) -> None:
    """Drop all obligations — the stream itself is gone (fresh subprocess),
    so whatever the old one owed died with it."""
    self._owed = 0
    self._consumed = 0

  @property
  def outstanding(self) -> int:
    """Results this stream still owes. >0 means it is not safe to re-query."""
    return max(0, self._owed - self._consumed)

  @property
  def settled(self) -> bool:
    return self.outstanding == 0

  def __repr__(self) -> str:
    return f"ResultLedger(owed={self._owed}, consumed={self._consumed})"


# Turn-boundary drain (see ResultLedger). Before a new query, whatever the
# stream already holds is by definition the PREVIOUS turn's — the CLI has not
# been asked anything yet. QUIET is how long we listen for it (nothing there →
# stop, and let the caller reconnect rather than wait for a straggler); the
# overall cap only stops a pathological stream from holding the turn hostage.
OUTSTANDING_DRAIN_QUIET = 2  # seconds of silence = nothing is buffered
OUTSTANDING_DRAIN_TIMEOUT = 30  # seconds, hard cap


async def drain_outstanding(
  client: TurnClient,
  ledger: ResultLedger,
  on_event: Callable[[TurnEvent], None],
) -> int:
  """Consume Results a PREVIOUS turn left owed on this client's stream.

  Called at the turn boundary, before the new query. Everything read here is
  stale by construction: the CLI has not been asked anything yet, so the only
  thing it can be talking about is the previous turn. Its text is surfaced as
  late output (dropping a user's answer on the floor would be worse than
  showing it late), and its Result discharges the obligation, leaving the
  stream clean for the query that follows.

  Returns the number of Results consumed. Stops after
  ``OUTSTANDING_DRAIN_QUIET`` seconds of silence, or at
  ``OUTSTANDING_DRAIN_TIMEOUT`` overall. A caller that still finds the ledger
  unsettled afterwards must NOT query over it — reconnect, so the obligation
  dies with the old stream.
  """
  from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
  import time as _time

  consumed = 0
  deadline = _time.monotonic() + OUTSTANDING_DRAIN_TIMEOUT
  response = client.receive_messages()
  while not ledger.settled:
    remaining = deadline - _time.monotonic()
    if remaining <= 0:
      log.warning("boundary drain: hit the %ds cap with %r",
                  OUTSTANDING_DRAIN_TIMEOUT, ledger)
      break
    next_task = asyncio.ensure_future(response.__anext__())
    done, _ = await asyncio.wait(
      {next_task}, timeout=min(OUTSTANDING_DRAIN_QUIET, remaining))
    if not done:
      # Silence. Anything still owed is not buffered — it belongs to a query
      # we have not sent yet, so waiting longer would only delay the turn.
      next_task.cancel()
      break
    try:
      message = next_task.result()
    except StopAsyncIteration:
      break
    if isinstance(message, ResultMessage):
      consumed += 1
      ledger.consume()
      log.info("boundary drain: consumed a late Result %r", ledger)
      continue
    if isinstance(message, AssistantMessage):
      text = "\n".join(
        block.text for block in message.content
        if isinstance(block, TextBlock) and block.text)
      if text and not _is_empty_response_text(text):
        log.warning(
          "boundary drain: delivering %d chars of late output the previous "
          "turn never claimed", len(text))
        on_event(AnswerEvent(text=text))
  if consumed:
    log.warning("boundary drain: consumed %d late result(s) %r",
                consumed, ledger)
  return consumed

# Messages that do NOT count as real progress. Anything outside this set
# refreshes the progress clock. Checked by class name to avoid importing
# optional SDK types (RateLimitEvent may not exist on older SDKs).
_NON_PROGRESS_MESSAGE_TYPES: frozenset[str] = frozenset({
  "SystemMessage",
  "RateLimitEvent",
})


# ---------------------------------------------------------------------------
# Turn runner
# ---------------------------------------------------------------------------

@dataclass
class _TurnResult:
  cost: float
  usage: JsonObject
  session_id: str
  last_emitted: str
  last_thinking: str
  # Whether the thinking block is NEWER than the last answer text. Ordering,
  # not "did the turn ever answer": tool output does not clear it, so this
  # says nothing about whether the very last output was a tool — that is
  # ``last_emitted``'s job. Used only by the compensation rule below.
  thinking_after_answer: bool = False


def _promote_pending_to_stale(
  pending_tasks: set[str], stale_tasks: set[str], *, watches: set[str],
) -> list[str]:
  """Remember a turn's still-pending background task ids as stale (SDK #788).

  A task that outlives the turn that armed it WILL report back later, so its
  id has to be known: a ``TaskNotificationMessage`` for a known id that
  arrives mid-turn is a leak — the CLI injects it into the model's context
  of a turn that never asked for it and the model answers the notification
  instead of the prompt (observed: a task that finished 23 minutes later
  contaminated the following turn — commit 7f6a8a7). ``_single_turn``
  raises ``StaleLeakError`` on a known id so the reconnect layer recovers.

  Known-stale is NOT the same as dead, and must never be treated as one.
  The task is left RUNNING so the between-turn idle drainer
  (``SDKThread._idle_drain_loop``) can still deliver its completion as a
  ``BackgroundTaskDoneEvent`` — that is the only path by which a model that
  promised "跑完我会主动汇报" can actually be woken to say so.

  ``watches`` (Monitor task ids) are deliberately EXCLUDED from the stale
  set. A watch is armed precisely to outlive its turn and to report back
  many times, so "a notification for an id from an earlier turn" is its
  normal operation, not the #788 leak. Treating it as a leak reconnects the
  CLI — whose children die with it — so the watch was killed by the very
  notification it sent, taking every other live watch and the user's
  in-flight answer with it (2026-11-06, oc_9540cd47…: a `while [ ! -f
  *.exit ]` watch finished mid-turn and the reconnect silently ended it).
  Ordinary background commands keep the #788 protection.

  Returns every pending id (watches included): the callers use the result
  for logging and, on an ABANDONED turn, to stop what is left running.
  """
  ids = sorted(pending_tasks)
  stale_tasks.update(i for i in ids if i not in watches)
  pending_tasks.clear()
  return ids


async def _stop_tasks(
  client: TurnClient, task_ids: list[str], stop_task_disabled: list[bool],
) -> None:
  """Best-effort stop of tasks whose result can no longer reach the user.

  Only for tasks orphaned by an ABANDONED turn (a transient or non-retryable
  API error), where the attempt that armed them is gone and nothing will
  ever be waiting for the notification.

  Stopping a task armed by a COMPLETED turn is what silently killed the
  whole notification path: the CLI reports the reaping itself back as
  ``status=stopped``, and that was the only notification the idle drainer
  could ever surface. Regression pinned by
  ``test_completed_turn_leaves_background_tasks_running``.
  """
  for tid in task_ids:
    if stop_task_disabled[0]:
      return
    try:
      await client.stop_task(tid)
    except Exception as e:
      log.warning("Failed to stop stale task %s: %s", tid, e)
      if "control request timeout" in str(e).lower():
        stop_task_disabled[0] = True
        log.warning("stop_task control channel wedged — skipping further stops")


async def _single_turn(
  client: TurnClient,
  prompt: str,
  on_event: Callable[[TurnEvent], None],
  stale_tasks: set[str],
  stop_task_disabled: list[bool],
  is_paused: Callable[[], bool] | None = None,
  steered: list[bool] | None = None,
  steer_probe: Callable[[str], int] | None = None,
  resumed: bool = False,
  interrupted: Callable[[], bool] | None = None,
  ledger: ResultLedger | None = None,
) -> _TurnResult:
  """Issue one query() and consume the client's receive_messages() stream.

  If a stale TaskNotification (id in ``stale_tasks``) appears anywhere in
  the stream, raise ``StaleLeakError`` immediately (SDK #788). It subclasses
  ``TransientAPIError`` so ``SDKThread.run_turn_with_reconnect`` recovers by
  reconnecting with ``resume=<session_id>`` and retrying the real prompt.

  ``stop_task_disabled`` is a one-element mutable flag: once ``stop_task``
  returns "Control request timeout" the control channel is presumed wedged
  and we skip further stop_task calls for the remainder of this orchestration.

  ``is_paused`` (optional) returns True while an interactive prompt
  (AskUserQuestion / permission) is awaiting the user. During that time the
  SDK emits no messages because it is legitimately blocked inside a
  ``can_use_tool`` callback — that silence is expected, not a hang. While
  paused the progress/heartbeat watchdog is held off so it never force-
  reconnects mid-prompt (which would tear down the in-flight question and
  re-ask it, discarding the user's selections).

  ``steered`` is a one-element mutable flag set True by ``SDKThread.steer``
  when a user message is injected into THIS running turn. When set, we do not
  treat the first ResultMessage as end-of-turn: the CLI may run the steer as a
  separate turn with its own Result, so we keep consuming until the stream goes
  quiescent (QUIESCENCE_TIMEOUT). This folds the steer's answer into the same
  run_turn and prevents the "+1 turn lag" desync (see QUIESCENCE_TIMEOUT note).
  We stream ``receive_messages()`` (the raw stream) rather than
  ``receive_response()`` precisely because the latter returns at the first
  Result — which is what strands the steer continuation.

  ``steer_probe`` (optional) is ``session_id -> number of steer continuation
  batches`` derived from the session transcript (see
  ``ClaudeCodingAgent.steer_continuation_batches``). Quiescence alone is
  RACY: the CLI dequeues a steer at the Result boundary and its continuation
  may stay silent for longer than QUIESCENCE_TIMEOUT (observed 15s — model
  latency + tool call), so the 8s window declares the turn done and strands
  the whole continuation → permanent +1 turn lag (incident 2026-07-16
  18:33). At every quiescence expiry we therefore ask the transcript how
  many Results this turn owes (1 + started continuation batches) and, if
  Results are still outstanding, drop back to the normal heartbeat/progress
  budgets until the next Result instead of ending the turn.

  ``resumed`` is True when this turn is the retry of a previous turn after a
  reconnect-with-resume (``SDKThread.run_turn_with_reconnect`` attempt > 0).
  A resumed turn does NOT break at its first ResultMessage: the CLI replays
  session history first and may finalize a spurious EMPTY Result (the model
  emits the "No response requested." placeholder on the replayed state)
  before processing the re-sent prompt for real. Breaking there strands the
  real answer → permanent +1 turn lag. Instead we drain past the empty first
  Result with a bounded window (RESUME_DRAIN_TIMEOUT); a continuation that
  streams real content ends the turn normally, and a genuinely-empty resumed
  turn (no continuation within the bound) ends cleanly so the empty-response
  check below raises ``EmptyResponseError`` for a bounded same-client retry.

  ``interrupted`` (optional) is a predicate returning True while the user has
  pressed stop/esc and the SDK has been told to interrupt the RUNNING turn
  (``SDKThread.interrupt()``). A user interrupt legitimately ends the turn
  with whatever partial output exists — thinking-only or even empty. We must
  NOT treat that as an ``IncompleteTurnError`` / ``EmptyResponseError`` (a
  retry would continue the job the user just told us to stop). Only a NATURAL
  completion with a progress-only tail is incomplete.

  A text-less (thinking or tool) tail is additionally given
  ``INCOMPLETE_DRAIN_TIMEOUT`` of silence before the turn is declared
  incomplete (see that constant): the model's final text block can land
  AFTER its Result, and ending on the 8s quiescence window instead strands
  it into the retry.

  ``ledger`` is the shared ``ResultLedger`` for this client's stream (see its
  docstring). It decides when the turn may end: the turn runs until the stream
  is SETTLED — every Result the stream owes has been read. A same-client retry
  therefore cannot end on its first ResultMessage for free: the run_turn that
  oweds this attempt's query finds the previous attempt's obligation still on
  the books, so the retry owes two and drains both. No flag says "this is a
  retry"; the count does. ``RETRY_DRAIN_TIMEOUT`` still bounds how long it
  waits for the second one.
  """
  from claude_agent_sdk import (
    AssistantMessage, StreamEvent, TextBlock, ThinkingBlock, ToolUseBlock,
    ResultMessage, TaskStartedMessage, TaskNotificationMessage,
    TaskProgressMessage,
  )

  steered_flag: list[bool] = steered if steered is not None else [False]
  if ledger is None:
    ledger = ResultLedger()

  # Snapshot BEFORE owing this attempt's own query: anything already on the
  # books is a carry-over, i.e. a previous attempt on this same stream that
  # never consumed its Result. That is what "same-client retry" MEANS — the
  # count says it, so no flag has to.
  books = ledger.begin_attempt()
  retry_over_unsettled_stream = books.carried > 0
  if retry_over_unsettled_stream:
    log.warning(
      "query() on a stream that still owes %d result(s) %r — this attempt "
      "will drain them before ending", ledger.outstanding, ledger)

  import anyio as _anyio
  import time as _time
  log.info("query() prompt=%d chars", len(prompt))
  with _anyio.fail_after(15):
    await client.query(prompt)
  # The CLI has accepted the query: the stream now owes its Result.
  ledger.owe()
  log.info("query() sent to CLI")

  cost = 0.0
  usage: JsonObject = {}
  sdk_session_id = ""
  pending_tasks: set[str] = set()
  # Task ids spawned by the Monitor tool THIS turn. They are watches, not
  # leaks: excluded from stale_tasks so their notifications never trigger the
  # #788 reconnect (which kills the CLI's children, i.e. the watches).
  watch_tasks: set[str] = set()
  # tool_use_id → tool name, filled from the assistant's tool_use blocks.
  # A TaskStartedMessage only carries tool_use_id + task_type, and task_type
  # cannot distinguish the Monitor tool from a plain Bash command (both are
  # "local_bash"), so the spawning tool has to be recovered from the call.
  tool_names: dict[str, str] = {}
  # tool_use_id → the Monitor call's input, kept only for Monitor so the
  # marker card can state the polling cadence and the timeout cap. Holding
  # every tool's input would keep whole file bodies alive for the turn.
  monitor_inputs: dict[str, JsonObject] = {}
  progress_started = False
  timed_out = False
  last_emitted: str = ""
  last_thinking: str = ""
  # Was the thinking block emitted after the last answer? Ordered, not
  # "did the turn ever answer": a conclusion thought up after the narration
  # is the newest thing the model said, an old plan is not.
  thinking_after_answer = False
  transient_error_text: str = ""  # set if AssistantMessage body looked like API error
  non_retryable_error_text: str = ""
  prefill_guard_error_text: str = ""
  # A successful /compact turn is reported ONLY by SystemMessage frames
  # (status compact_result=success and/or compact_boundary) — the CLI emits no
  # AssistantMessage text for it. Track it so the empty-response guard below
  # does not mistake a completed compaction for a broken empty turn.
  compacted = False
  # Resumed-turn drain deadline (see RESUME_DRAIN_TIMEOUT note). Set when a
  # resumed turn's first ResultMessage is empty; cleared the moment any real
  # continuation message arrives; its expiry ends the turn so the
  # empty-response check below fires instead of spinning the progress budget.
  resume_drain_deadline: float | None = None
  # Thinking-only-tail drain (see INCOMPLETE_DRAIN_TIMEOUT). Armed when a
  # Result arrives with no final text yet; its expiry ends the turn so the
  # IncompleteTurnError check below fires.
  incomplete_drain_deadline: float | None = None
  # Same-client retry drain (see RETRY_DRAIN_TIMEOUT). Armed for the WHOLE
  # attempt when the stream carried an obligation in from a previous attempt:
  # the ledger says a Result is owed that may never arrive.
  retry_drain_deadline: float | None = (
    _time.monotonic() + RETRY_DRAIN_TIMEOUT
    if retry_over_unsettled_stream else None)

  FIRST_MSG_TIMEOUT = 30
  msg_count = 0
  saw_result = False  # a ResultMessage arrived → in quiescence/steer-drain mode
  results_seen = 0  # ResultMessages consumed (steer continuations add more)
  last_progress_at = _time.monotonic()
  # True once a new assistant message started streaming: its first text
  # delta resets the answer preview (see AnswerDeltaEvent.reset).
  answer_message_pending = False
  response = client.receive_messages()
  # The pending receive future persists across watchdog ticks. While a prompt
  # is awaiting the user (is_paused) we must NOT cancel it — the SDK is
  # legitimately mid-``can_use_tool`` and a fresh ``__anext__`` would race the
  # generator. We only recreate it after a message has been consumed.
  next_task: asyncio.Future[object] | None = None
  while True:
    # Per-iteration timeout is the heartbeat budget, but we also cap it at
    # the remaining progress budget so SDK-internal retry loops (which emit
    # SystemMessage every ~1 min indefinitely) cannot keep a dead turn alive.
    # While an interactive prompt (AskUserQuestion / permission) awaits the
    # user, the SDK emits nothing — expected, not a hang. Hold the progress
    # clock so the watchdog never force-reconnects mid-prompt.
    paused = bool(is_paused()) if is_paused is not None else False
    if paused:
      last_progress_at = _time.monotonic()
    if saw_result and not paused:
      # Quiescence / steer-drain mode: a Result already arrived. We are only
      # waiting to see whether the CLI emits a follow-on continuation (a
      # steer's own turn, or — on a resumed turn — the real answer behind an
      # empty first Result). Bound the wait to QUIESCENCE_TIMEOUT; an idle
      # tick means the CLI has gone silent → the turn (including any follow-on)
      # is genuinely complete. Never force a reconnect here — silence after a
      # Result is the normal end of a turn.
      drain_deadlines = [
        d for d in (resume_drain_deadline, incomplete_drain_deadline,
                    retry_drain_deadline) if d is not None]
      if drain_deadlines:
        drain_deadline = max(drain_deadlines)
        remaining = drain_deadline - _time.monotonic()
        if remaining <= 0:
          # A drain window expired with no continuation. Which one tells us
          # what the silence means:
          #   - resume:  the replayed session's empty first Result had no
          #              follow-on → genuinely empty → end so the
          #              empty-response check raises EmptyResponseError.
          #   - retry-same-client / incomplete: end so the checks below fire
          #              (EmptyResponseError, or IncompleteTurnError for a
          #              cut-off tail) instead of spinning to PROGRESS_TIMEOUT.
          if next_task is not None:
            next_task.cancel()
            next_task = None
          if resume_drain_deadline is not None and drain_deadline == resume_drain_deadline:
            log.warning(
              "resumed turn: empty first result with no continuation in %ds — "
              "ending turn for empty-response handling", RESUME_DRAIN_TIMEOUT)
          elif retry_drain_deadline is not None and drain_deadline == retry_drain_deadline:
            log.warning(
              "same-client retry: no second result within %ds — ending turn "
              "with results_seen=%d (last_emitted=%r)",
              RETRY_DRAIN_TIMEOUT, results_seen, last_emitted)
          else:
            log.warning(
              "text-less tail: no final text within %ds — ending turn as "
              "incomplete", INCOMPLETE_DRAIN_TIMEOUT)
          break
        iter_timeout = min(QUIESCENCE_TIMEOUT, remaining)
      else:
        iter_timeout = QUIESCENCE_TIMEOUT
    else:
      heartbeat_budget = FIRST_MSG_TIMEOUT if msg_count == 0 else HEARTBEAT_TIMEOUT
      progress_budget = PROGRESS_TIMEOUT - (_time.monotonic() - last_progress_at)
      if progress_budget <= 0 and not paused:
        log.error("no progress for %ds (msgs=%d) — forcing reconnect",
                  PROGRESS_TIMEOUT, msg_count)
        timed_out = True
        break
      iter_timeout = max(1, min(heartbeat_budget, progress_budget))
    if next_task is None:
      next_task = asyncio.ensure_future(response.__anext__())
    done, _ = await asyncio.wait({next_task}, timeout=iter_timeout)
    if not done:
      # No message this tick. If a prompt is awaiting the user, keep the
      # receive future alive and just defer — do not cancel or reconnect.
      if is_paused is not None and is_paused():
        last_progress_at = _time.monotonic()
        continue
      if saw_result:
        # Quiescent after a Result. Before ending, ask the transcript whether
        # a steer continuation is still RUNNING: the CLI dequeues a steer at
        # the Result boundary (user-row fold) and runs it as a follow-on turn
        # with its own Result, whose first message can lag well past
        # QUIESCENCE_TIMEOUT (observed 15s). Ending here would strand that
        # continuation in the receive buffer → every later turn answers the
        # PREVIOUS message (+1 turn lag).
        if incomplete_drain_deadline is not None and last_emitted == "progress":
          # A text-less (thinking or tool) tail armed this drain at its
          # Result (see INCOMPLETE_DRAIN_TIMEOUT) and the late final text
          # has not landed yet. Keep waiting; the loop-top bound expires it
          # into the IncompleteTurnError path below if the text never comes.
          # Keep saw_result=True so the loop-top bound governs the wait.
          continue
        # How many Results THIS attempt owes: the leftovers the stream carried
        # in (a previous attempt on the same client that never consumed its
        # Result — which is why a same-client retry legitimately owes two, with
        # no flag saying so) plus this attempt's own query. Counting is
        # per-ATTEMPT, from the snapshot taken before this attempt's query():
        # the ledger's raw ``owed`` is cumulative for the client's lifetime and
        # would grow with every turn if used directly here.
        steer_continuations = 0
        if steer_probe is not None and steered_flag[0]:
          try:
            steer_continuations = steer_probe(sdk_session_id)
          except Exception as exc:
            # Probe unavailable → assume nothing extra is coming, which is the
            # pre-probe behaviour (end at quiescence after the own Result).
            log.warning("steer continuation probe failed: %s", exc)
        # The ledger counts every steer the CLI ACCEPTED as an obligation, but
        # the CLI FOLDS an early steer into the running turn — one Result for
        # two queries. A folded steer therefore leaves an obligation nothing
        # can ever discharge, which would send the next turn's boundary drain
        # looking for a straggler that does not exist and then reconnect for
        # it. Reconciled against the transcript probe (the same evidence that
        # ends this turn); never writes below the carry-over, and is idempotent
        # so repeated quiescence passes cannot erode the books twice.
        written_off = ledger.reconcile_to(
          books.owed_ceiling(steer_continuations))
        if written_off:
          log.warning(
            "steer(s) folded into the running turn: wrote off %d phantom "
            "result obligation(s) %r", written_off, ledger)
        expected_results = books.expected_results(steer_continuations)
        if resume_drain_deadline is not None and expected_results < 2:
          # A resumed turn whose first Result was EMPTY owes the real
          # continuation's Result, which the ledger cannot see (an empty
          # placeholder Result does not tell us a continuation exists). This is
          # the one expectation that stays content-based.
          expected_results = 2
        if results_seen < expected_results:
          if resume_drain_deadline is not None or retry_drain_deadline is not None:
            # Resumed drain: keep saw_result=True so the loop-top deadline
            # bound governs the wait (and ends it cleanly on expiry). Do NOT
            # drop back to the heartbeat/progress budgets — that would
            # bypass the bound and spin up to PROGRESS_TIMEOUT. Keep the
            # pending receive future alive (like the paused path).
            continue
          # Keep the pending receive future alive (like the paused path):
          # cancelling __anext__ mid-await can tear down the stream.
          log.info(
            "steer continuation pending (results=%d expected=%d) — "
            "waiting past quiescence", results_seen, expected_results)
          saw_result = False  # back to heartbeat/progress budgets
          last_progress_at = _time.monotonic()
          continue
        # Genuinely complete: any injected steer was folded (no extra
        # Result) or its continuation Result has been drained above. End
        # cleanly, NOT via reconnect. Nothing is left buffered to strand
        # into the next turn.
        next_task.cancel()
        next_task = None
        log.info("turn quiescent %ds after result (steer continuation drained)",
                 QUIESCENCE_TIMEOUT)
        break
      next_task.cancel()
      next_task = None
      since_progress = _time.monotonic() - last_progress_at
      if since_progress >= PROGRESS_TIMEOUT:
        log.error("no progress for %.0fs (msgs=%d) — forcing reconnect",
                  since_progress, msg_count)
      else:
        log.error("receive_messages() heartbeat timeout (%ds, msgs=%d) — forcing reconnect",
                  heartbeat_budget, msg_count)
      timed_out = True
      break
    try:
      message = next_task.result()
    except StopAsyncIteration:
      next_task = None
      break
    next_task = None
    msg_count += 1
    msg_type = type(message).__name__
    sys_subtype = getattr(message, "subtype", "") if msg_type == "SystemMessage" else ""

    # Conversation compaction surfaces as SystemMessage(subtype=
    # "compact_boundary"). It's a real, multi-second piece of work the CLI
    # just did — count it as progress so back-to-back compactions can't
    # exhaust PROGRESS_TIMEOUT, and forward to the host as
    # CompactNoticeEvent so the user gets a card update during what would
    # otherwise be an unexplained working-card stall. ``microcompact_boundary``
    # is a smaller in-place compaction the CLI UI itself doesn't render —
    # we don't surface it either, but still tick the progress clock.
    if sys_subtype == "compact_boundary":
      data = getattr(message, "data", None) or {}
      meta = data.get("compact_metadata") if isinstance(data, dict) else None
      if not isinstance(meta, dict):
        meta = {}
      log.info("turn msg: SystemMessage[compact_boundary] trigger=%s pre=%s post=%s dur=%sms",
               meta.get("trigger"), meta.get("pre_tokens"),
               meta.get("post_tokens"), meta.get("duration_ms"))
      compacted = True
      on_event(CompactNoticeEvent(
        trigger=str(meta.get("trigger") or ""),
        pre_tokens=int(meta.get("pre_tokens") or 0),
        post_tokens=int(meta.get("post_tokens") or 0),
        duration_ms=int(meta.get("duration_ms") or 0),
      ))
      last_progress_at = _time.monotonic()
      continue
    if sys_subtype == "status":
      # The CLI's local /compact command also emits status frames:
      # status="compacting" at the start and a frame with compact_result
      # ("success" / "failed") + compact_error when it finishes. Use the
      # success frame as a fallback in case a CLI build omits the
      # compact_boundary frame.
      data = getattr(message, "data", None) or {}
      if isinstance(data, dict) and data.get("compact_result"):
        result = str(data.get("compact_result"))
        log.info("turn msg: SystemMessage[status] compact_result=%s err=%s",
                 result, data.get("compact_error", ""))
        if result == "success":
          compacted = True
        last_progress_at = _time.monotonic()
        continue
    if sys_subtype == "microcompact_boundary":
      log.info("turn msg: SystemMessage[microcompact_boundary] (suppressed)")
      last_progress_at = _time.monotonic()
      continue

    # --- Token-level stream (Claude with include_partial_messages) --------
    # A REAL token stream is what makes a typewriter honest: the channel
    # grows the answer element only as text actually arrives, so nothing is
    # padded and the answer is never slowed down. An adapter (or gateway)
    # without partial messages simply never produces a StreamEvent and the
    # whole answer lands in one step — which is how it actually arrived.
    # Thinking / tool-input deltas are dropped: only the user-visible answer
    # text is streamed, and the completed blocks still arrive as
    # AssistantMessage content right after.
    if isinstance(message, StreamEvent):
      last_progress_at = _time.monotonic()
      raw_event = message.event
      # A subagent's text (the Task tool's sidechain) is NOT the user-facing
      # answer. The CLI tags its stream events with the spawning tool_use
      # (``parent_tool_use_id``); forwarding those would paint the subagent's
      # narration onto the main card as if the model were answering.
      if getattr(message, "parent_tool_use_id", None):
        continue
      if isinstance(raw_event, dict):
        event_type = raw_event.get("type")
        if event_type == "message_start":
          # One assistant message per API call: the next text delta REPLACES
          # what is shown, it does not extend the previous message's text.
          answer_message_pending = True
          continue
        if event_type == "content_block_delta":
          delta = raw_event.get("delta")
          if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text_delta = delta.get("text")
            if isinstance(text_delta, str) and text_delta:
              on_event(AnswerDeltaEvent(
                delta=text_delta, reset=answer_message_pending))
              answer_message_pending = False
      continue

    if msg_type in _NON_PROGRESS_MESSAGE_TYPES:
      since_progress = _time.monotonic() - last_progress_at
      log.warning("turn msg: %s (non-progress, idle=%.0fs/%ds)",
                  msg_type, since_progress, PROGRESS_TIMEOUT)
      if msg_type == "RateLimitEvent":
        info = getattr(message, "rate_limit_info", None)
        if info is not None:
          on_event(RateLimitNoticeEvent(
            status=getattr(info, "status", "") or "",
            rate_limit_type=getattr(info, "rate_limit_type", "") or "",
            resets_at=getattr(info, "resets_at", None),
            utilization=getattr(info, "utilization", None),
          ))
    else:
      log.info("turn msg: %s", msg_type)
      last_progress_at = _time.monotonic()
      # Any real message means a resumed continuation (if any) is underway —
      # the drain deadline is no longer needed (its job was only to bound the
      # gap between an empty first Result and the continuation's first message).
      resume_drain_deadline = None

    # --- Stale task leak detection (SDK bug #788) ---
    # Deterministic: a TaskNotification whose id we already know is stale
    # leaked from a prior turn into this stream. The wedged subprocess
    # cannot be salvaged in-stream; raise so run_turn_with_reconnect
    # rebuilds it with resume=<session_id> (no interrupt) and retries the
    # real prompt on clean replayed history. Clear stale_tasks: every id
    # we are tracking belongs to the subprocess we are about to discard;
    # the resumed session starts clean (proven by poc_resume_recovery.py).
    if isinstance(message, TaskNotificationMessage) and message.task_id in stale_tasks:
      log.warning(
        "Stale TaskNotification task=%s leaked into turn stream (#788) — "
        "raising StaleLeakError for reconnect-with-resume recovery",
        message.task_id)
      # Visible breadcrumb BEFORE the raise: the recovery (reconnect with
      # resume + silent retry) is otherwise invisible to the user — they'd
      # only see an unexplained delay. The same on_event closure is reused
      # across the reconnect retry, so this step persists onto the final
      # card's timeline.
      on_event(StaleLeakNoticeEvent(task_id=message.task_id))
      stale_tasks.clear()
      raise StaleLeakError(
        f"stale task {message.task_id} leaked into turn stream")

    # --- Normal message handling ---
    if isinstance(message, AssistantMessage):
      text_parts: list[str] = []
      thinking_parts: list[str] = []
      tool_blocks: list[object] = []
      for block in message.content:
        if isinstance(block, ThinkingBlock) and block.thinking:
          thinking_parts.append(block.thinking)
        elif isinstance(block, TextBlock) and block.text:
          text_parts.append(block.text)
        elif isinstance(block, ToolUseBlock):
          tool_blocks.append(block)
          tool_names[block.id] = block.name
          if block.name == "Monitor":
            monitor_inputs[block.id] = block.input

      if thinking_parts:
        thinking_text = "\n".join(thinking_parts)
        is_first = not progress_started
        progress_started = True
        on_event(ProgressEvent(kind="thinking", summary=thinking_text, first=is_first))
        last_emitted = "progress"
        last_thinking = thinking_text
        thinking_after_answer = True

      text = "\n".join(text_parts)
      if text:
        if _is_empty_response_text(text):
          # The CLI's empty-completion placeholder ("No response
          # requested.") — not a real answer. Skip it: emitting it would
          # mark the turn as answered and finalize a misleading empty Done
          # card; leaving last_emitted empty lets the empty-response check
          # below raise EmptyResponseError for a bounded same-client retry.
          log.info("Ignoring empty-response placeholder from CLI: %r", text[:80])
        # Detect claude-CLI-surfaced API errors BEFORE emitting as a
        # user-facing AnswerEvent. Provider/account failures such as 402
        # balance are not retryable; network-ish failures are.
        elif _looks_like_prefill_memory_guard_error(text):
          log.warning("Prefill memory guard rejected prompt: %r", text[:200])
          prefill_guard_error_text = text
        elif _looks_like_non_retryable_api_error(text):
          log.warning("Non-retryable API error in AssistantMessage: %r", text[:200])
          non_retryable_error_text = text
        elif _looks_like_transient_api_error(text):
          log.warning("Transient API error in AssistantMessage: %r", text[:200])
          transient_error_text = text
        else:
          task_id = None
          parent = getattr(message, "parent_tool_use_id", None)
          if parent and pending_tasks:
            task_id = next(iter(pending_tasks))
          # Guard: the model wrote a tool call as plain text (tool never ran).
          # Wrap it in an anomaly notice so the Done card doesn't claim success.
          if _looks_like_leaked_tool_call(text):
            log.warning(
              "Leaked tool-call markup in AssistantMessage text "
              "(model wrote <invoke> as text — tool NOT executed): %r",
              text[:200])
            answer_text = _LEAKED_TOOL_CALL_NOTICE + "```\n" + text + "\n```"
          else:
            answer_text = text
          on_event(AnswerEvent(
            text=answer_text, task_id=task_id,
            pending_tasks=len(pending_tasks),
          ))
          last_emitted = "answer"
          thinking_after_answer = False

      # EVERY tool call gets its own timeline line, in the order the model
      # issued them. Keeping only the LAST ToolUseBlock of a message hid a
      # batched Read+Grep+Bash down to its final call, and skipping the tools
      # entirely when the same message also carried text meant a message with
      # an explanation could show no tool at all — the panel then read as if
      # the model only ever ran Bash (2026-12-12, oc_…: "工具调用总是 Bash").
      # They are emitted after this message's text (the tools and the text
      # belong to one assistant message; the order AMONG tools is the model's,
      # a text block written after a tool call still reads above it).
      for summary in _message_tool_summaries(tool_blocks):
        is_first = not progress_started
        progress_started = True
        on_event(ProgressEvent(kind="tool", summary=summary, first=is_first))
      if _should_mark_incomplete(tool_blocks, text):
        # THIS message was tool-only: the model asked for a tool and we have
        # not seen its result, so a Result arriving now is an incomplete turn
        # (the check at the bottom of the turn raises IncompleteTurnError).
        # The condition is about this MESSAGE, not the running state — keying
        # it on ``last_emitted`` let a tool-only message that followed an
        # answered one inherit its "answer" and finalize a cut-off turn as a
        # successful Done card.
        last_emitted = "progress"

    elif isinstance(message, TaskStartedMessage):
      pending_tasks.add(message.task_id)
      spawned_by = tool_names.get(message.tool_use_id or "", "")
      if spawned_by == "Monitor":
        watch_tasks.add(message.task_id)
      monitor = monitor_inputs.get(message.tool_use_id or "", {})
      command = monitor.get("command", "")
      timeout_ms = monitor.get("timeout_ms", 0)
      on_event(TaskStartedEvent(
        task_id=message.task_id,
        description=message.description or "",
        task_type=message.task_type or "",
        tool_name=spawned_by,
        command=command if isinstance(command, str) else "",
        timeout_ms=timeout_ms if isinstance(timeout_ms, int) else 0,
      ))

    elif isinstance(message, TaskProgressMessage):
      desc = getattr(message, "description", "") or ""
      if desc and progress_started:
        on_event(ProgressEvent(kind="tool", summary=desc))

    elif isinstance(message, TaskNotificationMessage):
      pending_tasks.discard(message.task_id)
      on_event(TaskDoneEvent(
        task_id=message.task_id,
        status=getattr(message, "status", ""),
      ))

    elif isinstance(message, ResultMessage):
      # Accumulate cost across Results (a late steer adds a second Result whose
      # cost belongs to this same run_turn); keep the latest usage/session id.
      cost += getattr(message, "total_cost_usd", 0) or 0.0
      usage = getattr(message, "usage", None) or {}
      sdk_session_id = getattr(message, "session_id", "") or ""

      # Transient API error detection:
      #   1) An AssistantMessage body earlier was recognised (strict prefix
      #      check), OR
      #   2) ResultMessage.is_error is set AND the result text contains a
      #      transient-signal keyword.
      # In either case the claude subprocess is wedged — bubble out as
      # TransientAPIError so SDKThread.run_turn_with_reconnect spawns a
      # fresh CLI for the retry.
      is_error_flag = bool(getattr(message, "is_error", False))
      result_text = getattr(message, "result", "") or ""
      if (prefill_guard_error_text
          or _looks_like_prefill_memory_guard_error(
            result_text, is_error_flag=is_error_flag)):
        err_sample = (prefill_guard_error_text or result_text)[:500]
        log.warning("Prefill memory guard rejected prompt in turn result: %r",
                    err_sample[:200])
        await _stop_tasks(
          client, _promote_pending_to_stale(pending_tasks, stale_tasks, watches=watch_tasks),
          stop_task_disabled)
        # This Result was read off the stream, so account for it before
        # raising: recovery keeps this client, compacts, and re-queries it.
        ledger.consume()
        raise PrefillMemoryGuardError(err_sample)
      if (non_retryable_error_text
          or _looks_like_non_retryable_api_error(
            result_text, is_error_flag=is_error_flag)):
        err_sample = (non_retryable_error_text or result_text)[:500]
        log.warning("Non-retryable API error in turn result: %r", err_sample[:200])
        await _stop_tasks(
          client, _promote_pending_to_stale(pending_tasks, stale_tasks, watches=watch_tasks),
          stop_task_disabled)
        on_event(ErrorEvent(message=err_sample))
        raise NonRetryableAPIError(err_sample)
      if (transient_error_text
          or _looks_like_transient_api_error(result_text,
                                             is_error_flag=is_error_flag)):
        err_sample = (transient_error_text or result_text)[:200]
        log.warning("Transient API error in turn result — will reconnect: %r",
                    err_sample)
        # Clean up pending tasks before raising so stale bookkeeping stays
        # consistent. The attempt is abandoned, so these are genuine orphans:
        # mark them stale AND stop them (nothing will wait for a result now).
        await _stop_tasks(
          client, _promote_pending_to_stale(pending_tasks, stale_tasks, watches=watch_tasks),
          stop_task_disabled)
        raise TransientAPIError(err_sample)

      # The turn COMPLETED, so the tasks it left pending were armed on
      # purpose — the model started a Monitor / background command precisely
      # so it would be told when the work finished. Record their ids as
      # stale (a late notification must not contaminate a later turn's
      # context — SDK #788), but do NOT stop them: the between-turn idle
      # drainer needs them alive to surface their completion as a
      # BackgroundTaskDoneEvent, which the host turns into a real follow-up
      # turn. Stopping them here made every completion arrive as
      # ``status=stopped`` — a notification about the reaping itself.
      promoted = _promote_pending_to_stale(pending_tasks, stale_tasks, watches=watch_tasks)
      if promoted:
        log.info(
          "turn completed with %d background task(s) still running %s — "
          "left alive for the idle drainer to report",
          len(promoted), promoted)
      saw_result = True
      results_seen += 1
      # This Result is now read off the stream, whatever it turns out to be
      # (this attempt's answer, a leftover the previous attempt owed, or a
      # steer's follow-on). Consuming it is what keeps the stream settled.
      ledger.consume()
      if (not steered_flag[0] and ledger.settled
          and (not resumed or last_emitted != "")):
        # No steer, not a same-client retry, and not a resumed turn owing a
        # continuation past an EMPTY first Result → exactly one Result → done.
        # (For a non-empty first Result there is nothing after it, so this
        # also covers a normal answer on a resumed turn with zero added
        # latency.) A same-client retry never breaks here — its first Result
        # may be the previous attempt's leftover (see RETRY_DRAIN_TIMEOUT).
        #
        # EXCEPT a text-less tail: a Result carrying no final TEXT is not
        # proof the model was cut off — its final text block can land AFTER
        # the Result (see INCOMPLETE_DRAIN_TIMEOUT; the incident note covers
        # thinking AND tool tails). Give it a bounded chance to arrive; only
        # the drain's expiry lets the IncompleteTurnError below fire and
        # trigger a retry. The retry re-queries the SAME client, so ending
        # early risks claiming a still-streaming text as the retry's answer
        # (the permanent +1-turn lag). A cut-off turn paying 30s before its
        # retry is the cheap side of that trade.
        if (_should_arm_incomplete_drain(last_emitted)
            and incomplete_drain_deadline is None
            and not (interrupted is not None and interrupted())):
          incomplete_drain_deadline = (
            _time.monotonic() + INCOMPLETE_DRAIN_TIMEOUT)
          log.info(
            "text-less tail — draining up to %ds for a late final text "
            "block before declaring the turn incomplete",
            INCOMPLETE_DRAIN_TIMEOUT)
          continue
        break
      # A steer was injected this turn, OR this is a resumed turn whose first
      # Result was empty and may owe a real continuation: do NOT break here or
      # we strand the follow-on in the receive buffer. Keep looping — the
      # quiescence / resumed-drain window (top of loop) ends the turn once
      # the CLI is silent, after consuming any follow-on Result into THIS
      # run_turn.
      if (resumed and last_emitted == "" and results_seen == 1
          and resume_drain_deadline is None
          and not retry_over_unsettled_stream):
        # Resumed turn whose first Result is empty (e.g. the CLI's "No
        # response requested." placeholder on the replayed session state).
        # The real answer to the re-sent prompt may stream in as a follow-on
        # continuation — bound a drain for it instead of stranding it.
        resume_drain_deadline = _time.monotonic() + RESUME_DRAIN_TIMEOUT
        log.info(
          "resumed turn: first result empty (result=%r) — draining up to %ds "
          "for the real continuation", result_text[:120], RESUME_DRAIN_TIMEOUT)
      last_progress_at = _time.monotonic()

  # Visibility: a turn that ends while the stream still owes Results has left
  # output in the buffer. The ledger makes that non-silent — the obligation
  # stays on the books, so the next turn sees it and drains it as LATE output
  # instead of claiming it as its own answer (that claim is the +1 turn lag).
  # Log it loudly anyway: a bound expired and something is genuinely late.
  if not ledger.settled:
    log.warning(
      "turn ended with %d result(s) still owed %r — left on the books for the "
      "next turn's boundary drain", ledger.outstanding, ledger)

  if timed_out:
    on_event(ErrorEvent(message="Turn timed out — SDK stopped responding"))
    raise TimeoutError("receive_messages() heartbeat timeout")

  # A turn that COMPLETED (a ResultMessage arrived) but produced no real
  # output — no text, no thinking, no tool use — e.g. the CLI's "No response
  # requested." empty-completion placeholder. Presenting that as a successful
  # "Done ✓" card is misleading (observed: empty Done card in the group).
  # Raise so the reconnect layer retries the same prompt once on the SAME
  # client, then the host surfaces an explicit empty-response error card.
  user_stopped = interrupted is not None and interrupted()
  if (saw_result and last_emitted == ""
      and not _compacted_turn_is_content(compacted)):
    raise EmptyResponseError(
      "Model returned an empty response (no text, thinking, or tool use)")

  # A turn that COMPLETED but ended on a thinking-only / tool-only tail: the
  # model's final TEXT answer never arrived (its generation was cut off — e.g.
  # stop_reason=None on a proxied model, or the answer was truncated upstream).
  # The old "trailing thinking compensation" converted this into a misleading
  # "Done ✓" card whose body is a mid-work thinking fragment — the user reads
  # it as "stopped halfway" (observed: model streaming its plan then the turn
  # dying with no text). A user stop/esc is the one legitimate way a turn ends
  # mid-generation: suppressed when interrupted() is true so the turn just
  # winds down with its partial output (compensation still applies).
  if saw_result and last_emitted == "progress":
    if user_stopped:
      log.info("Turn interrupted mid-generation — ending cleanly")
    else:
      raise IncompleteTurnError(
        "Incomplete turn: the model's response ended before a final text "
        "answer (only thinking/tool output)")

  return _TurnResult(
    cost=cost,
    usage=usage,
    session_id=sdk_session_id,
    last_emitted=last_emitted,
    last_thinking=last_thinking,
    thinking_after_answer=thinking_after_answer,
  )


def _compacted_turn_is_content(compacted: bool) -> bool:
  """Whether a successful compaction counts as turn output.

  A manual /compact turn completes with a Result but NO AssistantMessage
  text — the CLI reports success via its compact_boundary/system frames.
  Treat that as a completed turn, not the empty-response placeholder.
  """
  return compacted


def _should_arm_incomplete_drain(last_emitted: str) -> bool:
  """Whether a Result on a text-less tail gets the bounded late-text wait.

  EVERY text-less tail is covered — thinking OR tool-only. The 2026-09-20
  incident note (INCOMPLETE_DRAIN_TIMEOUT) states that a Result whose only
  output is "thinking/tool text" does not prove the model was cut off: its
  final text block can land after it, and the same-client retry that follows
  would claim that text as its own answer (permanent +1 turn lag). If no
  text ever comes the wait only delays the retry of a turn that is already
  broken — far cheaper than the lag. The log lines say "text-less tail" so
  a tool-only stall is not mislabelled thinking.
  """
  return last_emitted == "progress"


def _should_compensate_trailing_thinking(result: _TurnResult) -> bool:
  """Whether a turn's trailing thinking may stand in for the answer.

  The thinking must be NEWER than any answer. On an interrupted turn the
  newest words win: a conclusion reached after the narration becomes the
  Done body and the earlier answer stays in the Thinking panel (it was also
  streamed live). An OLDER thinking block — a tool-only message after an
  answered one — never replaces the answer.
  """
  return (
    result.last_emitted == "progress"
    and bool(result.last_thinking)
    and result.thinking_after_answer
  )


async def run_turn(
  client: TurnClient,
  prompt: str,
  on_event: Callable[[TurnEvent], None],
  stale_tasks: set[str] | None = None,
  is_paused: Callable[[], bool] | None = None,
  steered: list[bool] | None = None,
  steer_probe: Callable[[str], int] | None = None,
  resumed: bool = False,
  interrupted: Callable[[], bool] | None = None,
  ledger: ResultLedger | None = None,
) -> tuple[float, JsonObject]:
  """Send prompt to SDK client, stream responses, emit events.

  Single pass. SDK #788 (a prior turn's stale TaskNotification leaking
  into this stream) is handled by ``_single_turn`` raising
  ``StaleLeakError``; that propagates out of here to
  ``SDKThread.run_turn_with_reconnect``, which reconnects with
  ``resume=<session_id>`` (no interrupt) and calls run_turn again with the
  same real prompt on a fresh, clean-history subprocess. We deliberately
  do NOT catch it here — recovery requires tearing down the wedged
  subprocess, which only the reconnect layer can do.

  ``resumed`` marks a reconnect-retry pass: pass it through to ``_single_turn``
  so it drains past an empty first Result (see RESUME_DRAIN_TIMEOUT note)
  instead of stranding the real continuation answer.

  ``interrupted`` (optional) — see ``_single_turn``: a predicate that is true
  while the user is stopping the RUNNING turn. Passed through so a user stop
  ending the turn mid-generation is not misread as an IncompleteTurnError.

  ``ledger`` is this client's shared ``ResultLedger`` (see its docstring).
  ``SDKThread`` owns one per client and passes it in; a direct caller may omit
  it and get a private one, which behaves exactly like today's single-pass
  turn. It is NOT created fresh per call on the SDK path: the whole point is
  that an obligation left by one attempt is still visible to the next.

  Returns (cost, usage_dict).
  """
  if stale_tasks is None:
    stale_tasks = set()
  stop_task_disabled: list[bool] = [False]

  # _single_turn raises (StaleLeakError / TimeoutError / TransientAPIError /
  # EmptyResponseError / IncompleteTurnError) straight through; the reconnect
  # layer owns recovery.
  result = await _single_turn(
    client, prompt, on_event, stale_tasks, stop_task_disabled, is_paused,
    steered, steer_probe, resumed, interrupted, ledger,
  )

  total_cost = result.cost
  # Normalize Claude's per-turn usage into the canonical schema (see
  # canonical_usage) so the done card and /context read the same shape across
  # all adapters.
  total_usage: JsonObject = normalize_claude_usage(result.usage or {})

  # Trailing thinking compensation: if the turn ended on a thinking-only
  # tail shown as a ProgressEvent, surface it as the answer. Only reachable
  # for ends `_single_turn` did NOT flag as incomplete — i.e. a user
  # stop/esc (interrupted) or a stream that stopped without a ResultMessage.
  # A NATURAL completion with a thinking-only tail already raised
  # IncompleteTurnError in `_single_turn`, so it never gets a fake answer.
  # A turn that answered BEFORE the newest thinking IS compensated: on an
  # interrupted turn the newest words are the most informative (the earlier
  # answer, possibly a stale narration, stays in the Thinking panel). Only
  # an OLDER thinking block never replaces the answer.
  if _should_compensate_trailing_thinking(result):
    log.info("Compensating trailing thinking (%d chars)",
             len(result.last_thinking))
    on_event(AnswerEvent(text=result.last_thinking))

  log.info("turn done (cost=%.4f, session=%s)",
           total_cost,
           result.session_id[:8] if result.session_id else "?")
  on_event(DoneEvent(cost=total_cost, usage=total_usage,
                     session_id=result.session_id))
  return total_cost, total_usage
