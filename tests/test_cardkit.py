"""Tests for nemo.lark.cardkit — the CardKit entity transport (Stage A1).

Pins the §3.3 invariants the transport layer owns: single writer / dense
strictly-increasing sequence, idempotent retry (same uuid + sequence),
loud degradation on unrecoverable errors, and untouched pass-through of
edge HTTP errors for the channel's 403 rules.
"""

import http.client
import threading
import urllib.error
from unittest.mock import patch

import pytest

from nemo.cards import (
    ANSWER_ELEMENT_ID,
    STATUS_ELEMENT_ID,
    TIMELINE_ELEMENT_ID,
    ThinkingStep,
    build_entity_working_card,
    build_turn_card,
    entity_status_content,
    entity_timeline_children,
)
from nemo.lark import api
from nemo.lark.cardkit import (
    CardEntity,
    CardKitDegradedError,
    plan_entity_update,
)


def _edge_403() -> api.HTTPErrorWithBody:
  """A 403 WITHOUT a request id — the edge/WAF shape (transient, not Lark)."""
  orig = urllib.error.HTTPError(
      "https://example.invalid", 403, "Forbidden", {}, None)
  return api.HTTPErrorWithBody(orig, "<html>blocked by waf</html>")


def test_create_calls_api_and_wraps_the_entity():
  with patch("nemo.lark.cardkit.api.cardkit_create_card",
             return_value="card_1") as mock_create, \
       patch("nemo.lark.cardkit.api.cardkit_update_card") as mock_put:
    entity = CardEntity.create("tok", {"schema": "2.0"})
    entity.update_whole({"a": 1})
  mock_create.assert_called_once_with("tok", {"schema": "2.0"})
  assert entity.card_id == "card_1"
  # Creation carries no sequence — the counter starts at the first update.
  assert mock_put.call_args.kwargs["sequence"] == 1


def test_sequences_are_dense_strictly_increasing_across_ops():
  with patch("nemo.lark.cardkit.api.cardkit_update_card") as mock_put, \
       patch("nemo.lark.cardkit.api.cardkit_patch_element") as mock_patch:
    entity = CardEntity("tok", "card_1")
    entity.update_whole({"a": 1})
    entity.patch_element("status", {"content": "x"})
    entity.update_whole({"a": 2})
  seqs = [mock_put.call_args_list[0].kwargs["sequence"],
          mock_patch.call_args_list[0].kwargs["sequence"],
          mock_put.call_args_list[1].kwargs["sequence"]]
  assert seqs == [1, 2, 3]


def test_each_op_gets_its_own_uuid():
  with patch("nemo.lark.cardkit.api.cardkit_update_card") as mock_put:
    entity = CardEntity("tok", "card_1")
    entity.update_whole({"a": 1})
    entity.update_whole({"a": 2})
  uuids = [c.kwargs["uuid"] for c in mock_put.call_args_list]
  assert len(set(uuids)) == 2


def test_transient_failure_retries_with_same_uuid_and_sequence():
  with patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[urllib.error.URLError(ConnectionResetError("reset")),
                          None]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 2
  first, second = mock_patch.call_args_list
  assert first.kwargs["uuid"] == second.kwargs["uuid"]
  assert first.kwargs["sequence"] == second.kwargs["sequence"]


def test_persistent_transient_failure_reraises_and_does_not_degrade():
  """A network outage says nothing about the entity: re-raise the original
  error (the channel's fallback chain owns the response) and keep the
  entity usable — a degraded flag here would force a needless card
  replacement."""
  err = urllib.error.URLError(TimeoutError("timed out"))
  with patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[err, err]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    with pytest.raises(urllib.error.URLError):
      entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 2
  assert not entity.degraded
  # The entity still works afterwards; the failed op consumed seq 1, so
  # the next op gets 2 (a failed attempt does not burn two values).
  with patch("nemo.lark.cardkit.api.cardkit_patch_element") as mock_patch2:
    entity.patch_element("status", {"content": "y"})
    assert mock_patch2.call_args.kwargs["sequence"] == 2


def test_a_truncated_response_body_is_retried():
  """The egress proxy cuts response bodies short; urllib reports that as
  ``http.client.IncompleteRead`` — an ``HTTPException``, NOT a ``URLError`` —
  so a local tuple of URLError/TimeoutError/ConnectionError would let a cut
  card PATCH escape un-retried. The retry rule is ``http_retry.is_transient``
  (shared with nemo-search / nemo-vision), and the retry keeps the same
  uuid+sequence so a server that DID apply the op answers 200770."""
  cut = http.client.IncompleteRead(b'{"code": 0, "data":', 200)
  with patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[cut, None]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 2
  first, second = mock_patch.call_args_list
  assert first.kwargs["uuid"] == second.kwargs["uuid"]
  assert first.kwargs["sequence"] == second.kwargs["sequence"]
  assert not entity.degraded


def test_control_with_the_old_url_error_tuple_a_cut_body_escapes():
  """Permanent control: restore the exact classifier this fix replaced
  (URLError / TimeoutError / ConnectionError) and the SAME cut body escapes
  un-retried — the bug the shared rule exists to prevent."""
  def _old_classifier(exc: BaseException) -> bool:
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))

  cut = http.client.IncompleteRead(b"", 200)
  with patch("nemo.lark.cardkit.is_transient", _old_classifier), \
       patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[cut, None]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    with pytest.raises(http.client.IncompleteRead):
      entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 1


def test_uuid_conflict_is_an_idempotent_success():
  """200770 on a retry means the first attempt applied (§3.2): a no-op,
  not a failure — and definitely not a degradation."""
  conflict = api.CardKitUuidConflictError(200770, "recently consumed")
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=conflict):
    entity = CardEntity("tok", "card_1")
    entity.update_whole({"a": 1})  # must not raise
  assert not entity.degraded


def test_a_server_internal_error_is_retried_with_the_same_uuid():
  """300308 "Server Internal Error" says NOTHING about the entity: the
  server failed, the request is fine. Degrading on the first one froze a
  live rollover card for the rest of a 20-minute turn (the chat kept a
  "Working…" card above the replacement). Retry with the same uuid so a
  server that DID apply the op answers 200770 (idempotent no-op)."""
  err = api.CardKitServerError(300308, "Server Internal Error")
  with patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[err, None]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 2
  first, second = mock_patch.call_args_list
  assert first.kwargs["uuid"] == second.kwargs["uuid"]
  assert first.kwargs["sequence"] == second.kwargs["sequence"]
  assert not entity.degraded


def test_a_persistent_server_internal_error_still_degrades():
  """Two 300308s in a row mean the entity (or its shard) really is
  unwritable; the caller must replace the card rather than keep retrying
  a dead message for the rest of the turn."""
  err = api.CardKitServerError(300308, "Server Internal Error")
  with patch("nemo.lark.cardkit.api.cardkit_patch_element",
             side_effect=[err, err]) as mock_patch:
    entity = CardEntity("tok", "card_1")
    with pytest.raises(CardKitDegradedError, match="server error persisted"):
      entity.patch_element("status", {"content": "x"})
  assert mock_patch.call_count == 2
  assert entity.degraded


@pytest.mark.parametrize("error,match", [
    (api.CardKitSequenceError(300317, "seq"), "sequence conflict"),
    (api.CardKitEntityExpiredError(200750, "expired"), "expired"),
    (api.CardKitEntityAbsentError(200740, "absent"), "absent"),
    (api.CardKitError(200860, "too big"), "200860"),
])
def test_unrecoverable_errors_degrade_the_entity(error, match):
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=error):
    entity = CardEntity("tok", "card_1")
    with pytest.raises(CardKitDegradedError, match=match):
      entity.update_whole({"a": 1})
  assert entity.degraded


def _overlap_clock_and_answer(entity, clock_payload, answer_payload):
  def patch_element(_token, _card_id, _element_id, payload, *, sequence, uuid):
    if sequence == 1:
      # The final answer gets a successful response while the earlier clock
      # request is still in flight. The clock response then comes back stale.
      assert payload == clock_payload
      entity.patch_element(ANSWER_ELEMENT_ID, answer_payload,
                           source="final-answer")
      raise api.CardKitSequenceError(300317, "sequence number compare failed")
    assert sequence == 2
    assert payload == answer_payload

  with patch.object(api, "cardkit_patch_element", side_effect=patch_element) as send:
    with pytest.raises(CardKitDegradedError, match="sequence conflict"):
      entity.patch_element(ANSWER_ELEMENT_ID, clock_payload,
                           source="elapsed-clock")
  return [call.kwargs["uuid"] for call in send.call_args_list]


def test_sequence_conflict_logs_overlapping_writes_in_event_order(caplog):
  entity = CardEntity("private-token", "card_1")
  clock_uuid, answer_uuid = _overlap_clock_and_answer(
      entity, {"content": "private clock"}, {"content": "private answer"})

  assert entity.degraded
  history, = (line for line in caplog.messages
              if "cardkit card_1 recent writes at sequence conflict" in line)
  events = [part.split("ms ", maxsplit=1)[1] for part in history.split(" | ")]
  assert events == [
      f"patch-element/answer/elapsed-clock seq=1 uuid={clock_uuid} sent",
      f"patch-element/answer/final-answer seq=2 uuid={answer_uuid} sent",
      f"patch-element/answer/final-answer seq=2 uuid={answer_uuid} ok",
      f"patch-element/answer/elapsed-clock seq=1 uuid={clock_uuid} code=300317",
  ]
  assert "private" not in caplog.text


def test_control_without_write_history_the_sequence_conflict_loses_its_context(caplog):
  entity = CardEntity("tok", "card_1")
  with patch.object(entity, "_record_write"):
    _overlap_clock_and_answer(entity, {"content": "clock"}, {"content": "answer"})

  assert entity.degraded
  assert "300317" in caplog.text
  assert "elapsed-clock" not in caplog.text
  assert "final-answer" not in caplog.text


def test_a_degraded_entity_is_never_written_to_again():
  """After degradation every further op fails loudly WITHOUT a network
  call — the channel must replace the card, not keep writing to a
  corrupted entity (§3.3.1)."""
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=api.CardKitSequenceError(300317, "seq")):
    entity = CardEntity("tok", "card_1")
    with pytest.raises(CardKitDegradedError):
      entity.update_whole({"a": 1})
  with patch("nemo.lark.cardkit.api.cardkit_patch_element") as mock_patch:
    with pytest.raises(CardKitDegradedError):
      entity.patch_element("status", {"content": "x"})
    mock_patch.assert_not_called()
  with pytest.raises(CardKitDegradedError):
    entity.next_sequence()


def test_an_edge_403_is_reraised_untouched_for_the_channel():
  """The edge-vs-Lark 403 distinction lives in the channel
  (lark_channel._is_edge_403): the transport must pass HTTPErrorWithBody
  through byte-identical and must NOT degrade the entity."""
  edge = _edge_403()
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=edge):
    entity = CardEntity("tok", "card_1")
    with pytest.raises(api.HTTPErrorWithBody) as exc_info:
      entity.update_whole({"a": 1})
  assert exc_info.value is edge
  assert not entity.degraded


@pytest.mark.parametrize("error", [
    api.CardKitAuthError(99991663, "token expired"),
    api.CardKitStreamingOffError(300309, "streaming not enabled"),
    api.CardKitRateLimitError(230020, "too many updates"),
])
def test_op_level_errors_do_not_degrade_the_entity(error):
  """An expired token, "streaming not enabled" and the per-card frequency
  limit say nothing about the ENTITY: re-raise the typed error untouched so
  the channel can refresh-and-retry, skip the animation or finish the
  reveal in one write without replacing a good card."""
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=error):
    entity = CardEntity("tok", "card_1")
    with pytest.raises(type(error)) as exc_info:
      entity.update_whole({"a": 1})
  assert exc_info.value is error
  assert not entity.degraded
  with patch("nemo.lark.cardkit.api.cardkit_patch_element") as mock_patch:
    entity.patch_element("status", {"content": "x"})  # still writable
  assert mock_patch.call_args.kwargs["sequence"] == 2


def test_the_error_classifier_separates_entity_damage_from_op_level_errors():
  """The channel's recovery decision is only as good as this mapping."""
  assert isinstance(api._cardkit_error(99991663, "x"), api.CardKitAuthError)
  assert isinstance(api._cardkit_error(99991668, "x"), api.CardKitAuthError)
  assert isinstance(api._cardkit_error(300309, "x"),
                    api.CardKitStreamingOffError)
  assert isinstance(api._cardkit_error(230020, "x"),
                    api.CardKitRateLimitError)
  # A generic business error still means "this entity cannot take this op".
  assert type(api._cardkit_error(200810, "x")) is api.CardKitError


def test_concurrent_sequence_allocation_is_unique_and_dense():
  """§3.3.1-2 under real threads: 8 writers × 50 allocations must produce
  exactly 1..400, each once — a lost or repeated update shows up as a
  gap or a duplicate."""
  entity = CardEntity("tok", "card_1")
  results: list[int] = []
  lock = threading.Lock()

  def worker() -> None:
    local = [entity.next_sequence() for _ in range(50)]
    with lock:
      results.extend(local)

  threads = [threading.Thread(target=worker) for _ in range(8)]
  for t in threads:
    t.start()
  for t in threads:
    t.join()
  assert sorted(results) == list(range(1, 401))


def test_refresh_token_applies_to_subsequent_ops():
  """An auth failure is a credential problem, not an entity problem: the
  new token is used, sequence and state survive (no card replacement)."""
  with patch("nemo.lark.cardkit.api.cardkit_update_card") as mock_put:
    entity = CardEntity("tok-old", "card_1")
    entity.update_whole({"a": 1})
    entity.refresh_token("tok-new")
    entity.update_whole({"a": 2})
  tokens = [c.args[0] for c in mock_put.call_args_list]
  assert tokens == ["tok-old", "tok-new"]
  assert [c.kwargs["sequence"] for c in mock_put.call_args_list] == [1, 2]


def test_each_method_calls_its_wrapper_with_the_payload():
  with patch("nemo.lark.cardkit.api.cardkit_update_card") as mock_put, \
       patch("nemo.lark.cardkit.api.cardkit_update_element_content") as mock_content, \
       patch("nemo.lark.cardkit.api.cardkit_add_elements") as mock_add, \
       patch("nemo.lark.cardkit.api.cardkit_patch_element") as mock_patch, \
       patch("nemo.lark.cardkit.api.cardkit_set_settings") as mock_settings:
    entity = CardEntity("tok", "card_1")
    entity.update_whole({"schema": "2.0"})
    entity.update_content("answer", "hello")
    entity.add_elements(mode="append", target="timeline",
                        elements=[{"tag": "markdown", "content": "s1"}])
    entity.patch_element("status", {"content": "working"})
    entity.set_settings({"config": {"streaming_mode": True}})
  assert mock_put.call_args.args == ("tok", "card_1", {"schema": "2.0"})
  assert mock_content.call_args.args == ("tok", "card_1", "answer", "hello")
  add_kwargs = mock_add.call_args.kwargs
  assert add_kwargs["mode"] == "append"
  assert add_kwargs["target"] == "timeline"
  assert add_kwargs["elements"] == [{"tag": "markdown", "content": "s1"}]
  assert mock_patch.call_args.args == ("tok", "card_1", "status",
                                       {"content": "working"})
  assert mock_settings.call_args.args == (
      "tok", "card_1", {"config": {"streaming_mode": True}})
  # One sequence value per op, in call order.
  seqs = [m.call_args.kwargs["sequence"] for m in
          (mock_put, mock_content, mock_add, mock_patch, mock_settings)]
  assert seqs == [1, 2, 3, 4, 5]

# ---------------------------------------------------------------------------
# plan_entity_update (Stage A2b1) — the pure diff between two renders of one
# entity card. The channel owns execution; this owns "what is the cheapest
# op set that makes the card become the incoming render".
# ---------------------------------------------------------------------------

def _working(steps=None, **kwargs):
  return build_entity_working_card(steps=steps, chat_id="oc_1", **kwargs)


def _timeline(card):
  for el in card["body"]["elements"]:
    if el.get("element_id") == TIMELINE_ELEMENT_ID:
      return el["elements"]
  raise AssertionError("card has no timeline element")


def _status(card):
  for el in card["body"]["elements"]:
    if el.get("element_id") == STATUS_ELEMENT_ID:
      return el
  raise AssertionError("card has no status element")


def test_plan_identical_renders_are_no_ops():
  card = _working([ThinkingStep("tool", "ls")])
  assert plan_entity_update(card, card) == {"kind": "none"}


def test_plan_status_change_is_a_content_patch():
  stored = _working()
  incoming = _working(current_tool="Bash")
  plan = plan_entity_update(stored, incoming)
  assert plan["kind"] == "elements"
  assert plan["status"] == entity_status_content(current_tool="Bash")
  assert plan["append"] is None


def test_plan_compact_notice_change_is_a_content_patch():
  """A mid-turn compaction notice change must be a content PATCH of the
  post-thinking ``compact`` element — never a whole PUT, which would collapse
  the user's open Thinking panel."""
  stored = _working()
  incoming = _working(compact_notice="🗜 上下文自动压缩中…")
  plan = plan_entity_update(stored, incoming)
  assert plan["kind"] == "elements"
  assert plan["compact"] == (
    "<font color='grey'>🗜 上下文自动压缩中…</font>")
  assert plan["status"] is None
  assert plan["append"] is None
  # started → finished summary is another content-only patch.
  finished = _working(compact_notice="🗜 上下文已压缩（1,000 → 200 tokens）")
  next_plan = plan_entity_update(incoming, finished)
  assert next_plan["kind"] == "elements"
  assert next_plan["compact"] == (
    "<font color='grey'>🗜 上下文已压缩（1,000 → 200 tokens）</font>")


def test_plan_compact_attribute_change_is_a_whole_put():
  stored = _working()
  incoming = _working(compact_notice="compacting")
  for el in incoming["body"]["elements"]:
    if el.get("element_id") == "compact":
      el["text_size"] = "notation"
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_timeline_growth_is_an_append():
  steps = [ThinkingStep("tool", "ls"), ThinkingStep("answer", "done")]
  stored = _working(steps[:1])
  incoming = _working(steps)
  plan = plan_entity_update(stored, incoming)
  assert plan["kind"] == "elements"
  assert plan["status"] is None
  # The appended suffix is exactly the children beyond the stored prefix —
  # including the hr divider that precedes a non-first answer step.
  assert plan["append"] == entity_timeline_children(steps)[1:]
  assert plan["append"][0] == {"tag": "hr"}


def test_plan_status_and_append_in_one_refresh():
  steps = [ThinkingStep("tool", "ls"), ThinkingStep("answer", "done")]
  stored = _working(steps[:1])
  incoming = _working(steps, current_tool="Read")
  plan = plan_entity_update(stored, incoming)
  assert plan["kind"] == "elements"
  assert plan["status"] == "`Read`"
  assert plan["append"] == entity_timeline_children(steps)[1:]


def test_plan_an_answer_element_diff_is_a_whole_put():
  # The elapsed clock and the live stream write the ANSWER element DIRECTLY
  # (one element PATCH); they never go through plan_entity_update. A raw
  # answer-content difference is therefore structural here — which is exactly
  # why the channel normalises BOTH diff sides to the same answer
  # (``_inject_live_answer``) before planning, so a per-second clock tick can
  # never degrade a working card into a whole PUT.
  stored = _working()
  incoming = _working()
  for el in incoming["body"]["elements"]:
    if el.get("element_id") == ANSWER_ELEMENT_ID:
      el["content"] = "<font color='grey'>⏱ 25s</font>  hi"
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_header_change_is_a_whole_put():
  # Whatever the reason — pinned so the constant-title rule above has a
  # meaning: any header difference forces a whole PUT.
  stored = _working()
  incoming = _working()
  incoming["header"] = {"title": {"tag": "plain_text", "content": "Done"},
                        "template": "grey"}
  assert plan_entity_update(stored, incoming) == {
      "kind": "whole", "card": incoming}


def test_plan_body_element_appearance_is_a_whole_put():
  # A pending question appearing inserts a body element between status and
  # timeline — not expressible as an append: whole PUT.
  stored = _working()
  incoming = _working()
  incoming["body"]["elements"].insert(
      1, {"tag": "markdown", "content": "❓ pick one"})
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_timeline_rewrite_is_a_whole_put():
  # Same child count, different content: the stored children are NOT a
  # positional prefix of the incoming ones — appends cannot express this.
  stored = _working([ThinkingStep("tool", "ls")])
  incoming = _working([ThinkingStep("tool", "pwd")])
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_timeline_shrink_is_a_whole_put():
  stored = _working([ThinkingStep("tool", "ls"), ThinkingStep("tool", "pwd")])
  incoming = _working([ThinkingStep("tool", "ls")])
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_timeline_attr_change_is_a_whole_put():
  stored = _working()
  incoming = _working()
  for el in incoming["body"]["elements"]:
    if el.get("element_id") == TIMELINE_ELEMENT_ID:
      # The raw working render declares the panel closed (the live card
      # replaces it with a daemon-owned toggle — see
      # cards.build_entity_working_card), so the attribute change under
      # test is closed → open.
      el["expanded"] = True
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_status_attribute_change_is_a_whole_put():
  # A content-only PATCH is the expressible subset; any other attribute
  # change on the status element goes through the whole PUT.
  stored = _working()
  incoming = _working()
  for el in incoming["body"]["elements"]:
    if el.get("element_id") == STATUS_ELEMENT_ID:
      el["text_size"] = "notation"
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_config_change_is_a_whole_put():
  stored = _working()
  incoming = _working()
  incoming["config"] = dict(incoming["config"], update_multi=False)
  assert plan_entity_update(stored, incoming)["kind"] == "whole"


def test_plan_non_body_card_is_a_whole_put():
  stored = _working()
  broken = dict(stored)
  broken["body"] = {"direction": "vertical"}  # no elements list
  assert plan_entity_update(stored, broken)["kind"] == "whole"


def test_plan_done_card_over_working_card_is_a_whole_put():
  """The FINAL card always arrives as a whole PUT of the canonical
  build_turn_card("done") render — byte-identical to what the legacy
  transport PATCHes, no matter how the working phase was rendered."""
  steps = [ThinkingStep("tool", "ls")]
  stored = _working(steps)
  done = build_turn_card("done", body="**Answer**", steps=steps,
                         chat_id="oc_1")
  assert plan_entity_update(stored, done) == {"kind": "whole", "card": done}
