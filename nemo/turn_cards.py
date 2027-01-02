"""Shared runtime for live turn cards: progress throttle + elapsed clock.

Both the main turn and a /fork branch render through a turn card, and both
need the same two timing rules. They live here — not in ``agent.py`` — so the
fork renderer can share them without importing the orchestration module
(``agent`` imports ``fork``, so the other direction is a cycle).

The caller supplies the tick callback, which keeps the main turn and the
fork on the same cadence without doing transport I/O here.

Constants are read from the environment at import time. The MAIN turn's
call sites read these through ``nemo.agent`` globals (aliased at import), so
tests can still patch ``nemo.agent.CARDKIT_PROGRESS_MIN_INTERVAL`` etc.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
from typing import Awaitable, Callable

from .cards import turn_summary

log = logging.getLogger(__name__)

# Coalescing interval for the CardKit entity path: an element-level update is
# far cheaper than a whole-card PATCH (one status patch / one timeline append),
# so the same burst that made the legacy PATCH path hammer the edge can run at
# a finer grain. Overridable per CARDKIT_PLAN.md Stage A.
CARDKIT_PROGRESS_MIN_INTERVAL = float(
  os.environ.get("NEMO_CARDKIT_MIN_INTERVAL", "0.25"))
# Cadence of the working card's elapsed clock (entity transport only). The
# status element used to be repainted only when the turn produced an event, so
# a silent stretch (a long tool call, a slow first token) froze the clock and
# the next event made it LEAP two or three seconds at once — which reads as
# "the timer runs fast" even though every value is a true second count
# (2026-12-12, oc_623b670a…). A fixed tick makes the clock a clock instead of
# an event byproduct.
CARDKIT_CLOCK_INTERVAL = float(
  os.environ.get("NEMO_CARDKIT_CLOCK_INTERVAL", "1.0"))

# Byte threshold at which a working card is FROZEN as an "Earlier progress"
# part and the turn continues on a fresh card (``cards.card_exceeds_rollover``
# also trips on the 200-component cap). Shared by the main turn and a /fork
# branch for the same reason as the timings: the fork must not import
# ``agent`` — and a branch that skipped rollover grew one timeline element
# per event until Lark rejected the append with 300315 "element exceeds the
# limit", degrading the entity and losing every later refresh
# (2026-12-22, oc_1869659d…).
TURN_CARD_ROLLOVER_BYTE_LIMIT = int(
  os.environ.get("NEMO_TURN_CARD_ROLLOVER_BYTE_LIMIT", "22000"))

# Coalescing rule for the live answer reveal (Stage C): push the growing
# answer to the card at most this often, or as soon as this many more
# characters have arrived. One PATCH per delta would hammer the edge for the
# same reason the progress throttle exists. Shared by the main turn and a
# /fork branch so the two cannot drift.
LIVE_ANSWER_MIN_INTERVAL = 0.12
LIVE_ANSWER_MIN_CHARS = 40
_LIVE_SUMMARY_MIN_CHARS = 48


@dataclasses.dataclass
class LiveAnswer:
  """The live-reveal buffer and its coalescing watermark, shared by both
  renderers.

  The main turn and a /fork branch accumulate the streaming answer with the
  same rules — fold deltas, let a completed message override them, push at
  most every ``LIVE_ANSWER_MIN_INTERVAL`` or once ``LIVE_ANSWER_MIN_CHARS``
  more text arrived. Keeping that HERE (not copy-pasted into each renderer)
  is the point: the two differ in how they paint, never in when.
  """

  text: str = ""
  sent: int = 0
  at: float = 0.0
  summary: str = ""

  def on_delta(self, delta: str, *, reset: bool, now: float,
               active: bool = True) -> bool:
    """Fold one delta in; True when the preview is due for a push.

    ``active`` is whether a card exists to paint. Without one the text still
    accumulates but the watermark must NOT advance: otherwise the first
    reveal after the card is created would start mid-message instead of
    showing everything that had already arrived.
    """
    if reset:
      # A new assistant message began; its text REPLACES the buffer or the
      # previous narration stays glued to the front of the answer.
      self.text = ""
      self.sent = 0
    self.text += delta
    if not self.summary and len(self.text) >= _LIVE_SUMMARY_MIN_CHARS:
      excerpt = turn_summary(self.text)
      if len(excerpt) >= _LIVE_SUMMARY_MIN_CHARS:
        self.summary = excerpt
    if not active:
      return False
    if (now - self.at >= LIVE_ANSWER_MIN_INTERVAL
        or len(self.text) - self.sent >= LIVE_ANSWER_MIN_CHARS):
      self.sent = len(self.text)
      self.at = now
      return True
    return False

  def on_answer(self, text: str, *, now: float) -> None:
    """Adopt a COMPLETED message — authoritative over its own deltas."""
    self.text = text
    self.sent = len(text)
    self.at = now
    if not self.summary:
      self.summary = turn_summary(text)


@dataclasses.dataclass
class ElapsedClock:
  """Liveness of one turn's elapsed ticker.

  ``finished`` is flipped when the turn reaches its final card (Done, stopped,
  error). The ticker checks it between ticks; the CHANNEL also refuses to
  patch a card it has finalized, so a tick that is already in flight can never
  repaint a finished card (a status patch has nothing to reassemble — it can
  only write the one element).
  """

  finished: bool = False
  _ticking: bool = dataclasses.field(default=False, init=False)

  def finish(self, task: asyncio.Task[None] | None) -> None:
    """Stop future ticks and wake a sleeping ticker on its event loop."""
    self.finished = True
    # An active tick may own the card's write lock while its HTTP request
    # runs in a worker thread. Cancelling it would release the lock without
    # stopping the request, letting the final answer overtake its sequence.
    if task is not None and not self._ticking:
      task.cancel()


async def run_elapsed_clock(
  clock: ElapsedClock,
  tick: Callable[[], Awaitable[bool]],
  interval: float,
) -> None:
  """Repaint the working card's elapsed title once per ``interval``.

  ``tick`` returns False when there is no addressable working element, which
  ends the clock. A failing tick is
  logged and the clock keeps going: the elapsed line is cosmetic, and one bad
  patch must not cost the rest of the turn its clock.
  """
  while not clock.finished:
    await asyncio.sleep(interval)
    if clock.finished:
      return
    clock._ticking = True
    try:
      if not await tick():
        return
    except asyncio.CancelledError:
      raise
    except Exception as e:
      log.debug("Elapsed clock tick failed: %s", e)
    finally:
      clock._ticking = False


def done_body_segments(
  steer_answers: list[str], final_text: str, *, prior_answers: tuple[str, ...] = (),
) -> list[str] | None:
  """Keep completed native turns and steered answers for artifact delivery.

  ``steer_answers`` holds the last answer step at each moment a follow-up was
  steered in. Those answers are complete, so they belong in the Done body
  next to the final one; returning None keeps the ordinary single-answer
  card. Duplicates are dropped: a second steer usually sees the same step.
  """
  earlier = list(dict.fromkeys(t for t in (*prior_answers, *steer_answers) if t and t != final_text))
  if not earlier or not final_text:
    return None
  return [*earlier, final_text]
