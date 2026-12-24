"""CardKit entity transport — one writer, one sequence, loud degradation.

CARDKIT_PLAN.md §3.2/§3.3. A ``CardEntity`` owns the sequence counter and
the idempotency keys for ONE card entity (bound 1:1 to one message for the
entity's lifetime — §2.5 re-test: a second binding answers 200780). The
invariants it enforces:

- **Single writer / monotonic sequence** (§3.3.1-2): ``next_sequence()``
  is the only place the counter advances, under a lock; every operation
  consumes exactly one sequence value and one uuid.
- **Idempotent retry** (§3.2): a transient network failure retries ONCE
  with the SAME uuid and sequence — if the first attempt actually applied,
  Lark answers 200770 (uuid conflict), which is a success, not a failure.
- **Loud degradation** (§3.2, §3.4): 300317 (sequence conflict — another
  writer or corrupted local state), 200750 (expired), 200740 (absent) and
  any unclassified CardKitError mark the entity degraded and raise
  ``CardKitDegradedError``. The channel then replaces the card with a NEW
  entity + NEW card. A degraded entity is never written to again — and
  never legacy-PATCHed (G1, §2.5: a legacy PATCH destroys the entity's
  element structure, so mixing transports on one card is impossible to
  undo).
- **Non-degrading classifications pass through untouched**: an expired
  token (99991663/99991668), "streaming not enabled" (300309) and the
  per-card frequency limit (230020) or a content rejection are op-level
  conditions, not entity damage. The channel can handle them without
  replacing a healthy card.
- **Edge errors pass through untouched**: ``HTTPErrorWithBody`` (the
  edge/WAF-403 vs genuine-Lark-403 distinction) is re-raised as-is, so
  the channel's existing edge-403 rules stay the single decision point.
  A degraded flag is NOT set for it: an edge block says nothing about the
  entity's validity.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid as uuidlib
from collections import deque
from collections.abc import Callable
from typing import NoReturn

from ..cards import COMPACT_ELEMENT_ID, STATUS_ELEMENT_ID, TIMELINE_ELEMENT_ID
from ..http_retry import is_transient
from ..types import JsonObject
from . import api

log = logging.getLogger(__name__)

#: Network-level failures that say nothing about whether the operation
#: applied — worth exactly one retry with the same uuid + sequence (§3.2).
#: The RULE is ``nemo.http_retry.is_transient`` (shared with nemo-search and
#: nemo-vision): the egress proxy cuts response bodies short, which urllib
#: reports as ``http.client.IncompleteRead`` — an ``HTTPException``, NOT a
#: ``URLError`` — so a local tuple of URLError/TimeoutError/ConnectionError
#: would let a cut card PATCH escape un-retried. That matters most for an
#: ``append`` plan: the server may have applied it while the response died,
#: and the channel never registers the new child, so the next render appends
#: the same step again. ``HTTPErrorWithBody`` is classified BEFORE this in
#: ``_execute``, so an edge/gateway error never reaches the retry rule.

#: One retry, same uuid + same sequence. A second consecutive failure
#: re-raises the original exception — loud, never a silent third attempt.
_MAX_TRANSIENT_ATTEMPTS = 1
_WRITE_HISTORY_LIMIT = 16


class CardKitDegradedError(RuntimeError):
  """This entity must not receive further operations.

  Raised once the entity's CardKit state is known-bad (sequence conflict,
  expiry, absence, unclassified error). The channel's job is to replace
  the card: new entity + new message (§3.4). Never legacy-PATCH the old
  message (G1, §2.5).
  """


class CardEntity:
  """The single writer of one card entity's sequence and uuid space.

  Thread-safe: ``turn_ctx.redraw`` may be called from tool-handler
  threads, and the sequence must stay dense and strictly increasing
  regardless (§3.3.1-2).
  """

  def __init__(self, token: str, card_id: str) -> None:
    self._token = token
    self._card_id = card_id
    self._lock = threading.Lock()
    self._sequence = 0
    self._degraded = False
    self._write_history: deque[tuple[float, str]] = deque(
        maxlen=_WRITE_HISTORY_LIMIT)

  @property
  def card_id(self) -> str:
    return self._card_id

  @property
  def degraded(self) -> bool:
    with self._lock:
      return self._degraded

  def refresh_token(self, token: str) -> None:
    """Adopt a freshly fetched tenant token.

    The sequence and the degradation state survive: an auth failure is a
    credential problem, not an entity problem, so the card must NOT be
    replaced for it.
    """
    with self._lock:
      self._token = token

  @staticmethod
  def create(token: str, card: JsonObject) -> CardEntity:
    """Create the entity (``POST /cardkit/v1/cards``) and wrap it.

    Creation carries no sequence — the counter starts at the first
    update. Raises ``api.CardKitError`` (typed) on a business error.
    """
    card_id = api.cardkit_create_card(token, card)
    return CardEntity(token, card_id)

  def next_sequence(self) -> int:
    """Strictly increasing, thread-safe. Consumed at send time (§3.2)."""
    with self._lock:
      if self._degraded:
        raise CardKitDegradedError(
            f"entity {self._card_id} is degraded — replace the card")
      self._sequence += 1
      return self._sequence

  # -- operations ----------------------------------------------------------
  # Each public method captures its payload and delegates the sequence /
  # uuid / retry / classification machinery to ``_execute``.

  def update_whole(self, card: JsonObject) -> None:
    """Whole-card update (``PUT /cards/:card_id``). Terminal for streaming:
    Q1 (§2.5) — a whole PUT resets ``streaming_mode`` to off."""
    self._execute("update-card",
        lambda token, cid, seq, u: api.cardkit_update_card(
            token, cid, card, sequence=seq, uuid=u))

  def update_content(self, element_id: str, content: str) -> None:
    """Full-text streaming update of one markdown/plain_text element.

    Requires ``streaming_mode`` ON (300309 otherwise) — Stage B/C only;
    Stage A status updates go through ``patch_element``.
    """
    self._execute(f"update-content/{element_id}",
        lambda token, cid, seq, u: api.cardkit_update_element_content(
            token, cid, element_id, content, sequence=seq, uuid=u))

  def add_elements(self, *, mode: str, target: str,
                   elements: list[JsonObject]) -> None:
    """Append (or insert_before/insert_after) elements into a container."""
    self._execute(f"add-elements/{mode}/{target}",
        lambda token, cid, seq, u: api.cardkit_add_elements(
            token, cid, mode=mode, target=target, elements=elements,
            sequence=seq, uuid=u))

  def patch_element(self, element_id: str, patch: JsonObject, *,
                    source: str = "") -> None:
    """Update one element's attributes — does NOT require streaming."""
    operation = f"patch-element/{element_id}"
    if source:
      operation = f"{operation}/{source}"
    self._execute(operation,
        lambda token, cid, seq, u: api.cardkit_patch_element(
            token, cid, element_id, patch, sequence=seq, uuid=u))

  def set_settings(self, settings: JsonObject) -> None:
    """Update entity settings (e.g. ``{"config": {"streaming_mode": …}}``)."""
    self._execute("set-settings",
        lambda token, cid, seq, u: api.cardkit_set_settings(
            token, cid, settings, sequence=seq, uuid=u))

  # -- machinery -----------------------------------------------------------

  def _record_write(self, operation: str, sequence: int, op_uuid: str,
                    result: str) -> None:
    # Keep metadata in memory so normal clock ticks do not flood the log.
    with self._lock:
      self._write_history.append((time.monotonic(),
          f"{operation} seq={sequence} uuid={op_uuid} {result}"))

  def _perform_write(self, operation: str,
                     op: Callable[[str, str, int, str], None],
                     sequence: int, op_uuid: str) -> None:
    self._record_write(operation, sequence, op_uuid, "sent")
    try:
      op(self._token, self._card_id, sequence, op_uuid)
    except Exception as error:
      if isinstance(error, api.CardKitError):
        result = f"code={error.code}"
      elif isinstance(error, api.HTTPErrorWithBody):
        result = f"HTTP {error.code}"
      else:
        result = type(error).__name__
      self._record_write(operation, sequence, op_uuid, result)
      raise
    self._record_write(operation, sequence, op_uuid, "ok")

  def _execute(self, operation: str,
               op: Callable[[str, str, int, str], None]) -> None:
    """Run one logical operation: allocate, retry, classify. Never silent."""
    sequence = self.next_sequence()
    op_uuid = uuidlib.uuid4().hex
    transient_attempts = 0
    while True:
      try:
        self._perform_write(operation, op, sequence, op_uuid)
        return
      except api.HTTPErrorWithBody:
        # Edge/WAF or HTTP-level failure. The channel's edge-403 rules own
        # this classification (a 403 WITHOUT a request id is transient and
        # must never replace the card). Never retried here, never wrapped.
        raise
      except (api.CardKitAuthError, api.CardKitStreamingOffError,
              api.CardKitRateLimitError, api.CardKitContentError):
        # The operation was rejected before applying. The entity remains
        # writable, including after a malformed chart or image key.
        raise
      except api.CardKitUuidConflictError:
        # 200770: an operation with this uuid already applied. On a retry
        # that means the first attempt succeeded — an idempotent no-op,
        # not a failure (§3.2, verified live 2026-12-11).
        log.info("cardkit %s: uuid %s already applied — idempotent no-op",
                 self._card_id, op_uuid)
        return
      except api.CardKitSequenceError as e:
        # 300317: another writer touched the entity, or local state is
        # corrupted. Do NOT blindly re-increment (§3.2) — degrade.
        self._degrade("sequence conflict (another writer? corrupted state)", e)
      except api.CardKitEntityExpiredError as e:
        self._degrade("entity expired (14-day lifetime)", e)
      except api.CardKitEntityAbsentError as e:
        self._degrade("entity absent", e)
      except api.CardKitServerError as e:
        # The first attempt may have applied before the error. Reuse both
        # UUID and sequence so 200770 confirms it without applying it twice.
        transient_attempts += 1
        if transient_attempts > _MAX_TRANSIENT_ATTEMPTS:
          if isinstance(e, api.CardKitGatewayTimeoutError):
            # A gateway can time out on a healthy entity. Let the caller
            # decide whether the write was cosmetic or needed for delivery.
            log.warning("cardkit %s: gateway timeout persisted (seq=%d)",
                        self._card_id, sequence)
            raise
          self._degrade(f"server error persisted (code={e.code})", e)
        log.warning("cardkit %s: server error (%s) — retrying "
                    "with same uuid=%s seq=%d", self._card_id, e, op_uuid,
                    sequence)
      except api.CardKitError as e:
        # Unclassified business error (200810 interaction, 200860 size,
        # 300302 update_multi, ...). Every one of them means "this entity
        # cannot take this op" — degrade loudly with the code on record.
        self._degrade(f"unclassified CardKit error code={e.code}", e)
      except Exception as e:
        # Last classification branch: anything the shared retry rule does
        # not call transient re-raises untouched (a bug, a 401, a DNS miss).
        if not is_transient(e):
          raise
        transient_attempts += 1
        if transient_attempts > _MAX_TRANSIENT_ATTEMPTS:
          log.error("cardkit %s: transient network failure persisted after "
                    "retry (uuid=%s seq=%d): %s", self._card_id, op_uuid,
                    sequence, e)
          raise
        log.warning("cardkit %s: transient network failure (%s) — retrying "
                    "with same uuid=%s seq=%d", self._card_id, e, op_uuid,
                    sequence)

  def _degrade(self, reason: str, cause: BaseException) -> NoReturn:
    with self._lock:
      self._degraded = True
      history = list(self._write_history) if isinstance(
          cause, api.CardKitSequenceError) else []
    log.warning("cardkit %s DEGRADED (%s: %s) — the card must be replaced "
                "with a new entity + new card; never legacy-PATCH it",
                self._card_id, reason, cause)
    if history:
      started = history[0][0]
      log.warning("cardkit %s recent writes at sequence conflict: %s",
                  self._card_id, " | ".join(
                      f"+{(when - started) * 1000:.1f}ms {event}"
                      for when, event in history))
    raise CardKitDegradedError(
        f"entity {self._card_id} degraded: {reason}") from cause


# ---------------------------------------------------------------------------
# Update planning (CARDKIT_PLAN.md Stage A)
# ---------------------------------------------------------------------------
#
# The channel re-renders the WHOLE working card on every event, but the
# entity transport should pay only for the cheapest change that expresses
# the new state. ``plan_entity_update`` diffs two renders and returns the
# op set; the channel owns execution (sequence/uuid/retry live in
# ``CardEntity``). The diff is deliberately conservative: anything it
# cannot express as a status patch or an append becomes a whole-card PUT,
# which is always correct (Phase 0 Q2: a PUT preserves element_ids and the
# sequence keeps running).

def _body_element_list(card: JsonObject) -> list[JsonObject] | None:
  """The body's element list, or None when the card is not body-shaped."""
  body = card.get("body")
  if not isinstance(body, dict):
    return None
  elements = body.get("elements")
  if not isinstance(elements, list):
    return None
  result: list[JsonObject] = []
  for el in elements:
    if not isinstance(el, dict):
      return None
    result.append(el)
  return result


def _attributes_without(element: JsonObject, *keys: str) -> JsonObject:
  return {k: v for k, v in element.items() if k not in keys}


def plan_entity_update(stored: JsonObject, incoming: JsonObject) -> JsonObject:
  """Diff two renders of one entity card into the cheapest safe op set.

  Returns one of:

  - ``{"kind": "none"}`` — identical renders; zero ops, zero sequences.
  - ``{"kind": "elements", "status": str | None, "compact": str | None,
    "append": list | None}`` — at least one element-level op. ``status``
    (when not None) is the new content for the ``status`` markdown element
    (one PATCH); ``compact`` (when not None) is the new content for the
    ``compact`` markdown element after the Thinking panel (one PATCH);
    ``append`` (when not None) are the timeline children to APPEND (one
    POST). The timeline is append-only by construction (cards.py entity
    builders), so a positional prefix match is exact — no fuzzy diffing.
  - ``{"kind": "whole", "card": incoming}`` — any structural change
    (header threshold, answered/pending questions, stop button, a rewritten
    or reordered timeline, …). A whole PUT is always safe, so the
    catch-all is correctness, not a shortcut.

  Pure function of the two renders. Re-running a plan after a partial
  application is safe: every op it contains was NOT applied when it failed
  (auth and edge rejections happen before the write, and a write whose
  response was lost is retried idempotently inside ``CardEntity`` with the
  same uuid), so a re-run can never duplicate an append.
  """
  whole: JsonObject = {"kind": "whole", "card": incoming}
  if stored == incoming:
    return {"kind": "none"}
  if (stored.get("schema") != incoming.get("schema")
      or stored.get("header") != incoming.get("header")
      or stored.get("config") != incoming.get("config")):
    return whole
  stored_elements = _body_element_list(stored)
  incoming_elements = _body_element_list(incoming)
  if stored_elements is None or incoming_elements is None:
    return whole

  def split(
      elements: list[JsonObject],
  ) -> tuple[
      JsonObject | None, JsonObject | None, JsonObject | None,
      list[JsonObject],
  ]:
    status: JsonObject | None = None
    timeline: JsonObject | None = None
    compact: JsonObject | None = None
    others: list[JsonObject] = []
    for el in elements:
      element_id = el.get("element_id")
      if element_id == STATUS_ELEMENT_ID:
        status = el
      elif element_id == TIMELINE_ELEMENT_ID:
        timeline = el
      elif element_id == COMPACT_ELEMENT_ID:
        compact = el
      else:
        others.append(el)
    return status, timeline, compact, others

  s_status, s_timeline, s_compact, s_others = split(stored_elements)
  i_status, i_timeline, i_compact, i_others = split(incoming_elements)
  if (s_status is None or i_status is None
      or s_timeline is None or i_timeline is None
      or s_compact is None or i_compact is None
      or s_others != i_others):
    return whole

  plan: JsonObject = {
      "kind": "elements", "status": None, "compact": None, "append": None}
  changed = False

  def _content_patch(
      stored_el: JsonObject, incoming_el: JsonObject,
  ) -> tuple[bool, str]:
    """(needs_whole, new_content) for a content-only element change."""
    if stored_el == incoming_el:
      return False, ""
    if (_attributes_without(stored_el, "content")
        != _attributes_without(incoming_el, "content")):
      return True, ""
    new_content = incoming_el.get("content")
    if not isinstance(new_content, str):
      return True, ""
    return False, new_content

  # Status: patchable only when EVERYTHING but the content is unchanged.
  # A content-only PATCH is the expressible subset by design (a PATCH
  # cannot change the element's tag at all — 300312); anything else about
  # the element goes through the whole PUT. The builders only ever vary
  # the content today, so this guards future shapes.
  needs_whole, status_content = _content_patch(s_status, i_status)
  if needs_whole:
    return whole
  if s_status != i_status:
    plan["status"] = status_content
    changed = True

  # Compact: same content-only PATCH rule. Its own element so a compaction
  # notice change does not touch the Thinking panel (a whole PUT would
  # collapse it).
  needs_whole, compact_content = _content_patch(s_compact, i_compact)
  if needs_whole:
    return whole
  if s_compact != i_compact:
    plan["compact"] = compact_content
    changed = True

  # Timeline: append-only. The stored children must be a positional prefix
  # of the incoming ones (hr dividers carry no element_id and match by
  # equality like everything else).
  if s_timeline != i_timeline:
    s_children = s_timeline.get("elements")
    i_children = i_timeline.get("elements")
    if (_attributes_without(s_timeline, "elements")
        != _attributes_without(i_timeline, "elements")
        or not isinstance(s_children, list)
        or not isinstance(i_children, list)
        or len(i_children) < len(s_children)
        or i_children[:len(s_children)] != s_children):
      return whole
    appended = i_children[len(s_children):]
    if appended:
      plan["append"] = appended
      changed = True

  if not changed:
    # The renders differ but nothing expressible changed — an unknown
    # future field, say. A whole PUT is the safe catch-all, never a
    # silent no-op: the card the user sees must become the incoming render.
    return whole
  return plan
