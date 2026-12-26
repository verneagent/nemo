"""The shared live-reveal state machine (turn_cards.LiveAnswer).

The main turn and a /fork branch both use it, so these pin its CONTRACT: a
change here changes both renderers, which is the point of extracting it.
"""

from nemo import turn_cards


def test_the_first_delta_pushes_immediately():
  live = turn_cards.LiveAnswer()
  assert live.on_delta("hello", reset=True, now=100.0) is True
  assert live.text == "hello"


def test_summary_uses_the_first_readable_answer_excerpt_and_stays_stable():
  live = turn_cards.LiveAnswer()
  live.on_delta("**正在查看", reset=True, now=100.0)
  assert live.summary == ""
  live.on_answer("**正在查看相关文件。**", now=101.0)
  assert live.summary == "正在查看相关文件。"
  live.on_delta("接下来" * 50, reset=True, now=102.0)
  assert live.summary == "正在查看相关文件。"


def test_a_burst_is_coalesced_between_pushes():
  live = turn_cards.LiveAnswer()
  live.on_delta("a", reset=True, now=100.0)
  # Same instant, under the char threshold → no push.
  assert live.on_delta("b", reset=False, now=100.0) is False
  # Enough new characters since the last push → push again.
  big = "x" * turn_cards.LIVE_ANSWER_MIN_CHARS
  assert live.on_delta(big, reset=False, now=100.0) is True
  # Or once the interval has elapsed.
  assert live.on_delta("y", reset=False,
                       now=100.0 + turn_cards.LIVE_ANSWER_MIN_INTERVAL) is True


def test_reset_restarts_the_buffer():
  live = turn_cards.LiveAnswer()
  live.on_delta("narration", reset=True, now=100.0)
  assert live.on_delta("answer", reset=True, now=200.0) is True
  assert live.text == "answer"


def test_a_completed_message_overrides_its_deltas():
  live = turn_cards.LiveAnswer()
  live.on_delta("par", reset=True, now=100.0)
  live.on_answer("partial answer", now=101.0)
  assert live.text == "partial answer"
  assert live.sent == len("partial answer")


def test_without_a_card_the_watermark_never_advances():
  """Nothing is being painted, so the first reveal must not start midway.

  If the watermark advanced while no card existed, the first push after the
  card was created would show only the newest slice instead of everything
  that had already arrived.
  """
  live = turn_cards.LiveAnswer()
  assert live.on_delta("a" * 100, reset=True, now=100.0, active=False) is False
  assert live.sent == 0
  assert live.at == 0.0
  assert live.on_delta("b", reset=False, now=200.0, active=True) is True
  assert live.text == "a" * 100 + "b"
