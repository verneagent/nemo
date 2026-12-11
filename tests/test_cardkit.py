"""Tests for nemo.lark.cardkit — the CardKit entity transport (Stage A1).

Pins the §3.3 invariants the transport layer owns: single writer / dense
strictly-increasing sequence, idempotent retry (same uuid + sequence),
loud degradation on unrecoverable errors, and untouched pass-through of
edge HTTP errors for the channel's 403 rules.
"""

import threading
import urllib.error
from unittest.mock import patch

import pytest

from nemo.lark import api
from nemo.lark.cardkit import CardEntity, CardKitDegradedError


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
             side_effect=[urllib.error.URLError("connection reset"),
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
  err = urllib.error.URLError("down")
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


def test_uuid_conflict_is_an_idempotent_success():
  """200770 on a retry means the first attempt applied (§3.2): a no-op,
  not a failure — and definitely not a degradation."""
  conflict = api.CardKitUuidConflictError(200770, "recently consumed")
  with patch("nemo.lark.cardkit.api.cardkit_update_card",
             side_effect=conflict):
    entity = CardEntity("tok", "card_1")
    entity.update_whole({"a": 1})  # must not raise
  assert not entity.degraded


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