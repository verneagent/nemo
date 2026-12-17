"""Tests for nemo.sdk_thread — dedicated SDK thread with its own event loop."""

import ast
import asyncio
import contextlib
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from claude_agent_sdk import CLIConnectionError
from nemo.sdk_thread import SDKThread, MAX_CONNECT_ATTEMPTS
from nemo.turn import (
  BackgroundTaskDoneEvent, BackgroundTurnDoneEvent, TaskStartedEvent,
)


def _ensure_real_sdk():
  """Restore the real claude_agent_sdk if other tests contaminated sys.modules."""
  mod = sys.modules.get("claude_agent_sdk")
  if mod is None:
    # Not yet imported — import it fresh
    import claude_agent_sdk  # noqa: F401
    return
  if hasattr(mod, "ClaudeSDKClient"):
    return  # Already the real module
  # Force re-import from disk
  for key in list(sys.modules):
    if key == "claude_agent_sdk" or key.startswith("claude_agent_sdk."):
      del sys.modules[key]
  import claude_agent_sdk  # noqa: F401


_ensure_real_sdk()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(coro):
  """Run an async function in a fresh event loop (test helper)."""
  loop = asyncio.new_event_loop()
  try:
    return loop.run_until_complete(coro)
  finally:
    loop.close()


@pytest.fixture()
def sdk_thread():
  """Provide a started SDKThread that is stopped after the test."""
  _ensure_real_sdk()
  t = SDKThread()
  t.start()
  yield t
  t.stop()


# ---------------------------------------------------------------------------
# 1. Thread starts and event loop is ready
# ---------------------------------------------------------------------------

class TestStart:
  def test_start_sets_loop_and_thread(self, sdk_thread: SDKThread):
    assert sdk_thread._loop is not None
    assert sdk_thread._loop.is_running()
    assert sdk_thread._thread is not None
    assert sdk_thread._thread.is_alive()

  def test_start_fails_if_loop_not_set(self):
    """If _run never sets _loop (simulated by patching), start raises."""
    t = SDKThread()

    # Replace _run so the thread sets _ready but never creates a loop
    def bad_run():
      t._ready.set()

    with mock.patch.object(t, "_run", bad_run):
      with pytest.raises(RuntimeError, match="SDK thread failed to start"):
        t.start()


# ---------------------------------------------------------------------------
# 2. create_client retries on failure
# ---------------------------------------------------------------------------

class TestCreateClient:
  def test_retries_then_succeeds(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    # First call: __aenter__ raises, second call: succeeds
    fail_client = mock.AsyncMock()
    fail_client.__aenter__ = mock.AsyncMock(side_effect=RuntimeError("boom"))
    fail_client.__aexit__ = mock.AsyncMock()

    ok_client = mock.AsyncMock()
    ok_client.__aenter__ = mock.AsyncMock()
    ok_client._transport = None  # no process check

    call_count = 0

    def make_client(options=None):
      nonlocal call_count
      call_count += 1
      if call_count == 1:
        return fail_client
      return ok_client

    with mock.patch("nemo.sdk_thread.asyncio.sleep", new_callable=mock.AsyncMock):
      with mock.patch("claude_agent_sdk.ClaudeSDKClient", side_effect=make_client):
        _run(sdk_thread.create_client(options=mock.MagicMock()))

    assert call_count == 2
    assert sdk_thread._client is ok_client

  # ---------------------------------------------------------------------------
  # 3. create_client raises after MAX_CONNECT_ATTEMPTS
  # ---------------------------------------------------------------------------

  def test_raises_after_max_attempts(self, sdk_thread: SDKThread):
    fail_client = mock.AsyncMock()
    fail_client.__aenter__ = mock.AsyncMock(side_effect=RuntimeError("fail"))
    fail_client.__aexit__ = mock.AsyncMock()

    with mock.patch("nemo.sdk_thread.asyncio.sleep", new_callable=mock.AsyncMock):
      with mock.patch("claude_agent_sdk.ClaudeSDKClient", return_value=fail_client):
        with pytest.raises(RuntimeError, match=f"after {MAX_CONNECT_ATTEMPTS} attempts"):
          _run(sdk_thread.create_client(options=mock.MagicMock()))

    # Verify it was called MAX_CONNECT_ATTEMPTS times
    assert fail_client.__aenter__.await_count == MAX_CONNECT_ATTEMPTS

  def test_raises_on_cli_exited(self, sdk_thread: SDKThread):
    """If the CLI process exits during connect, it should raise and retry."""
    mock_proc = mock.MagicMock()
    mock_proc.returncode = 1
    mock_transport = mock.MagicMock()
    mock_transport._process = mock_proc

    client = mock.AsyncMock()
    client.__aenter__ = mock.AsyncMock()
    client._transport = mock_transport
    client.__aexit__ = mock.AsyncMock()

    with mock.patch("nemo.sdk_thread.asyncio.sleep", new_callable=mock.AsyncMock):
      with mock.patch("claude_agent_sdk.ClaudeSDKClient", return_value=client):
        with pytest.raises(RuntimeError, match="after .* attempts"):
          _run(sdk_thread.create_client(options=mock.MagicMock()))


# ---------------------------------------------------------------------------
# 4. run_turn dispatches to SDK thread and returns result
# ---------------------------------------------------------------------------

class TestRunTurn:
  def test_dispatches_and_returns(self, sdk_thread: SDKThread):
    sdk_thread._client = mock.MagicMock()
    expected = (0.5, {"input_tokens": 100, "output_tokens": 50})

    with mock.patch("nemo.sdk_thread.run_turn", new_callable=mock.AsyncMock) as mock_rt:
      mock_rt.return_value = expected
      result = _run(sdk_thread.run_turn("hello", on_event=lambda e: None))

    assert result == expected
    mock_rt.assert_awaited_once()

  def test_raises_if_no_client(self, sdk_thread: SDKThread):
    sdk_thread._client = None
    with pytest.raises(RuntimeError, match="not connected"):
      _run(sdk_thread.run_turn("hello", on_event=lambda e: None))

  def test_passes_stale_tasks(self, sdk_thread: SDKThread):
    sdk_thread._client = mock.MagicMock()
    stale = {"task_1", "task_2"}

    with mock.patch("nemo.sdk_thread.run_turn", new_callable=mock.AsyncMock) as mock_rt:
      mock_rt.return_value = (0.0, {})
      _run(sdk_thread.run_turn("hi", on_event=lambda e: None, stale_tasks=stale))

    _, kwargs = mock_rt.call_args
    assert kwargs.get("stale_tasks") == stale


# ---------------------------------------------------------------------------
# 5. run_turn_with_reconnect retries on TimeoutError
# ---------------------------------------------------------------------------

class TestRunTurnWithReconnect:
  def test_retries_on_timeout(self, sdk_thread: SDKThread):
    expected = (0.5, {})
    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      if call_count < 2:
        raise TimeoutError("hung")
      return expected

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock):
        result = _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert result == expected
    assert call_count == 2

  def test_retries_on_stale_leak_with_resume(self, sdk_thread: SDKThread):
    """SDK #788: StaleLeakError must route through the same reconnect path
    and reconnect with the options_factory result (resume=<session_id>),
    then retry the SAME real prompt — no interrupt anywhere.
    """
    from nemo.claude_turn import StaleLeakError, TransientAPIError

    assert issubclass(StaleLeakError, TransientAPIError)

    expected = (0.7, {"input_tokens": 9})
    call_count = 0
    seen_prompts: list[str] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      seen_prompts.append(prompt)
      if call_count < 2:
        raise StaleLeakError("stale task X leaked into turn stream")
      return expected

    resume_options = mock.MagicMock(name="resumed_options")
    factory_calls = 0

    def options_factory():
      nonlocal factory_calls
      factory_calls += 1
      return resume_options

    reconnect_args: list = []

    async def fake_reconnect(options):
      reconnect_args.append(options)

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "interrupt") as interrupt_mock:
        with mock.patch.object(sdk_thread, "reconnect",
                               side_effect=fake_reconnect):
          result = _run(sdk_thread.run_turn_with_reconnect(
            "real prompt", on_event=lambda e: None,
            options=mock.MagicMock(),
            options_factory=options_factory,
            max_attempts=3,
          ))

    assert result == expected
    assert call_count == 2
    # Same real prompt retried (never a drain prompt).
    assert seen_prompts == ["real prompt", "real prompt"]
    # Reconnected exactly once, with the resume-bearing options.
    assert reconnect_args == [resume_options]
    assert factory_calls == 1
    # Recovery must NOT interrupt — the wedged control channel is dead.
    interrupt_mock.assert_not_called()

  def test_prefill_memory_guard_propagates_without_reconnect(self, sdk_thread: SDKThread):
    """A prefill-memory 400 is not a wedged connection: no reconnect round —
    the adapter compacts and retries instead of re-sending the same prompt."""
    from nemo.claude_turn import PrefillMemoryGuardError

    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      raise PrefillMemoryGuardError("prefill memory guard rejected")

    sdk_thread._client = mock.MagicMock()
    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock) as reconnect:
      with pytest.raises(PrefillMemoryGuardError):
        _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda _e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert call_count == 1
    reconnect.assert_not_awaited()

  def test_raises_without_options(self, sdk_thread: SDKThread):
    """If options is None, TimeoutError propagates immediately."""
    sdk_thread._client = mock.MagicMock()

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      raise TimeoutError("hung")

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with pytest.raises(TimeoutError):
        _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None, options=None,
        ))

  # ---------------------------------------------------------------------------
  # 6. Off-by-one: last reconnect actually runs a turn
  # ---------------------------------------------------------------------------

  def test_no_reconnect_on_last_attempt(self, sdk_thread: SDKThread):
    """With max_attempts=3, the last attempt raises without reconnecting.

    Attempts 0 and 1 timeout → reconnect. Attempt 2 (last) timeout →
    raises immediately, no wasted reconnect.
    """
    turn_calls = 0
    reconnect_calls = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal turn_calls
      turn_calls += 1
      raise TimeoutError("hung")

    async def fake_reconnect(options):
      nonlocal reconnect_calls
      reconnect_calls += 1

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", side_effect=fake_reconnect):
        with pytest.raises(TimeoutError):
          _run(sdk_thread.run_turn_with_reconnect(
            "hello", on_event=lambda e: None,
            options=mock.MagicMock(), max_attempts=3,
          ))

    # 3 turn attempts total
    assert turn_calls == 3
    # Only 2 reconnects (after attempts 0 and 1, NOT after the last)
    assert reconnect_calls == 2

  def test_succeeds_on_last_attempt(self, sdk_thread: SDKThread):
    """If the turn succeeds on the last attempt, result is returned."""
    turn_calls = 0
    expected = (1.0, {"ok": True})

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal turn_calls
      turn_calls += 1
      if turn_calls < 3:
        raise TimeoutError("hung")
      return expected

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock):
        result = _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert result == expected
    assert turn_calls == 3

  def test_retries_on_not_connected(self, sdk_thread: SDKThread):
    """Should reconnect when client is not connected (RuntimeError)."""
    expected = (0.5, {})
    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      if call_count < 2:
        raise RuntimeError("SDK client not connected")
      return expected

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock):
        result = _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert result == expected
    assert call_count == 2

  def test_non_retryable_api_error_closes_without_retry(self, sdk_thread: SDKThread):
    """402/billing failures should close the wedged CLI and not reconnect."""
    from nemo.claude_turn import NonRetryableAPIError

    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      raise NonRetryableAPIError("API Error: 402 Insufficient Balance")

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "close_client", new_callable=mock.AsyncMock) as close_client, \
         mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock) as reconnect:
      with pytest.raises(NonRetryableAPIError):
        _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert call_count == 1
    close_client.assert_awaited_once()
    reconnect.assert_not_awaited()

  def test_not_connected_raises_after_max_attempts(self, sdk_thread: SDKThread):
    """Should raise after exhausting all reconnect attempts for not-connected."""
    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      raise RuntimeError("SDK client not connected")

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock):
        with pytest.raises(RuntimeError, match="not connected"):
          _run(sdk_thread.run_turn_with_reconnect(
            "hello", on_event=lambda e: None,
            options=mock.MagicMock(), max_attempts=3,
          ))

  def test_cancel_aborts_reconnect_loop(self, sdk_thread: SDKThread):
    """cancel() should abort the reconnect loop between attempts."""
    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      raise TimeoutError("hung")

    async def fake_reconnect(options):
      # Simulate cancel being called during reconnect
      sdk_thread.cancel()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", side_effect=fake_reconnect):
        with pytest.raises(asyncio.CancelledError):
          _run(sdk_thread.run_turn_with_reconnect(
            "hello", on_event=lambda e: None,
            options=mock.MagicMock(), max_attempts=3,
          ))

    # Should have only attempted once before cancel took effect
    assert call_count == 1

  def test_retries_on_terminated_process(self, sdk_thread: SDKThread):
    """Should reconnect when subprocess terminated (CLIConnectionError)."""
    expected = (0.5, {})
    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      if call_count < 2:
        raise CLIConnectionError("Cannot write to terminated process (exit code: 1)")
      return expected

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock):
        result = _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    assert result == expected
    assert call_count == 2

  def test_reconnect_uses_options_factory(self, sdk_thread: SDKThread):
    """When options_factory is provided, reconnect uses its return value
    instead of the static `options` snapshot. This is what lets the host
    inject `resume=<latest_session_id>` so a watchdog-forced reconnect
    preserves conversation context (chat-amnesia regression).
    """
    expected = (0.5, {})
    turn_calls = 0
    factory_calls = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal turn_calls
      turn_calls += 1
      if turn_calls < 2:
        raise TimeoutError("hung")
      return expected

    def factory():
      nonlocal factory_calls
      factory_calls += 1
      return "FRESH_OPTIONS"

    reconnect_options: list[object] = []

    async def fake_reconnect(opts):
      reconnect_options.append(opts)

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", side_effect=fake_reconnect):
        result = _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options="STATIC", options_factory=factory, max_attempts=3,
        ))

    assert result == expected
    assert factory_calls == 1
    assert reconnect_options == ["FRESH_OPTIONS"]

  def test_factory_returning_none_raises_immediately(self, sdk_thread: SDKThread):
    """If options_factory returns None, treat it like no-options and raise."""
    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      raise TimeoutError("hung")

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock) as mock_reconn:
        with pytest.raises(TimeoutError):
          _run(sdk_thread.run_turn_with_reconnect(
            "hello", on_event=lambda e: None,
            options=None, options_factory=lambda: None,
          ))

    mock_reconn.assert_not_awaited()

  def test_other_runtime_error_not_retried(self, sdk_thread: SDKThread):
    """RuntimeError without 'not connected' should not be retried."""
    call_count = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                      steer_probe=None, resumed=False):
      nonlocal call_count
      call_count += 1
      raise RuntimeError("some other error")

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", new_callable=mock.AsyncMock) as mock_reconn:
        with pytest.raises(RuntimeError, match="some other error"):
          _run(sdk_thread.run_turn_with_reconnect(
            "hello", on_event=lambda e: None,
            options=mock.MagicMock(), max_attempts=3,
          ))

    assert call_count == 1
    mock_reconn.assert_not_awaited()

  def test_empty_response_retried_on_same_client_without_reconnect(
      self, sdk_thread: SDKThread):
    """An EmptyResponseError (the model returned nothing — the CLI's "No
    response requested." placeholder) is retried on the SAME client WITHOUT
    a reconnect: the subprocess is healthy, and reconnecting would replay the
    session and re-introduce the same empty completion."""
    from nemo.claude_turn import EmptyResponseError

    calls: list[tuple[str, bool]] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      calls.append((prompt, resumed))
      if len(calls) == 1:
        raise EmptyResponseError("Model returned an empty response")
      return (0.02, {})

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "reconnect",
                           new_callable=mock.AsyncMock) as mock_reconn:
      result = _run(sdk_thread.run_turn_with_reconnect(
        "hello", on_event=lambda e: None,
        options=mock.MagicMock(), max_attempts=3,
      ))

    # First attempt empty → retried once (attempt 1, now "resumed" since a
    # retry pass must drain past an empty first Result), then succeeded.
    assert [c[0] for c in calls] == ["hello", "hello"]
    assert [c[1] for c in calls] == [False, True]
    assert result == (0.02, {})
    mock_reconn.assert_not_awaited()

  def test_empty_response_twice_gives_up_without_reconnect(
      self, sdk_thread: SDKThread):
    """Two consecutive empty completions give up (bounded) so the host can
    surface an explicit empty-response error card — never a reconnect."""
    from nemo.claude_turn import EmptyResponseError

    calls: list[tuple[str, bool]] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      calls.append((prompt, resumed))
      raise EmptyResponseError("Model returned an empty response")

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "reconnect",
                           new_callable=mock.AsyncMock) as mock_reconn:
      with pytest.raises(EmptyResponseError):
        _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    # Bounded: initial + one retry, then give up. No reconnect.
    assert [c[0] for c in calls] == ["hello", "hello"]
    mock_reconn.assert_not_awaited()

  def test_incomplete_turn_retried_on_same_client_without_reconnect(
      self, sdk_thread: SDKThread):
    """An IncompleteTurnError (the model's response ended on a thinking/tool-
    only tail — final text cut off mid-generation) is retried on the SAME
    client WITHOUT a reconnect: the subprocess is healthy, the model's partial
    work is already in session history, and reconnecting would replay the
    session and re-introduce the same broken completion."""
    from nemo.claude_turn import IncompleteTurnError

    calls: list[tuple[str, bool]] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      calls.append((prompt, resumed))
      if len(calls) == 1:
        raise IncompleteTurnError("Incomplete turn: only thinking/tool output")
      return (0.02, {})

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "reconnect",
                           new_callable=mock.AsyncMock) as mock_reconn:
      result = _run(sdk_thread.run_turn_with_reconnect(
        "hello", on_event=lambda e: None,
        options=mock.MagicMock(), max_attempts=3,
      ))

    # First attempt incomplete → retried once (attempt 1, now "resumed" since
    # a retry pass must drain past a broken first Result), then succeeded.
    assert [c[0] for c in calls] == ["hello", "hello"]
    assert [c[1] for c in calls] == [False, True]
    assert result == (0.02, {})
    mock_reconn.assert_not_awaited()

  def test_incomplete_turn_twice_gives_up_without_reconnect(
      self, sdk_thread: SDKThread):
    """Two consecutive incomplete turns give up (bounded) so the host can
    surface an explicit incomplete-turn error card with recovery guidance —
    never a reconnect."""
    from nemo.claude_turn import IncompleteTurnError

    calls: list[tuple[str, bool]] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      calls.append((prompt, resumed))
      raise IncompleteTurnError("Incomplete turn: only thinking/tool output")

    sdk_thread._client = mock.MagicMock()

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn), \
         mock.patch.object(sdk_thread, "reconnect",
                           new_callable=mock.AsyncMock) as mock_reconn:
      with pytest.raises(IncompleteTurnError):
        _run(sdk_thread.run_turn_with_reconnect(
          "hello", on_event=lambda e: None,
          options=mock.MagicMock(), max_attempts=3,
        ))

    # Bounded: initial + one retry, then give up. No reconnect.
    assert [c[0] for c in calls] == ["hello", "hello"]
    mock_reconn.assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. interrupt dispatches to SDK thread
# ---------------------------------------------------------------------------

class TestInterrupt:
  def test_interrupt_calls_client(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    sdk_thread._client = mock_client

    _run(sdk_thread.interrupt())

    mock_client.interrupt.assert_awaited_once()

  def test_interrupt_noop_without_client(self, sdk_thread: SDKThread):
    sdk_thread._client = None
    # Should not raise
    _run(sdk_thread.interrupt())

  def test_interrupt_suppresses_error(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    mock_client.interrupt = mock.AsyncMock(side_effect=RuntimeError("fail"))
    sdk_thread._client = mock_client

    # Should not raise — errors are logged but suppressed
    _run(sdk_thread.interrupt())


class TestSteer:
  def test_steer_calls_query_and_returns_true(self, sdk_thread: SDKThread):
    # Mid-turn steer writes a user message into the live stream via query()
    # — it is folded into the running turn, no extra Result to absorb.
    mock_client = mock.AsyncMock()
    sdk_thread._client = mock_client

    assert _run(sdk_thread.steer("also add tests")) is True
    mock_client.query.assert_awaited_once_with("also add tests")

  def test_steer_noop_without_client(self, sdk_thread: SDKThread):
    sdk_thread._client = None
    assert _run(sdk_thread.steer("hello")) is False

  def test_steer_returns_false_on_error(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    mock_client.query = mock.AsyncMock(side_effect=RuntimeError("boom"))
    sdk_thread._client = mock_client

    # Error is suppressed; steer reports failure so the host queues instead.
    assert _run(sdk_thread.steer("hello")) is False


# ---------------------------------------------------------------------------
# 8. close_client cleans up
# ---------------------------------------------------------------------------

class TestCloseClient:
  def test_close_calls_aexit(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    sdk_thread._client = mock_client

    _run(sdk_thread.close_client())

    mock_client.__aexit__.assert_awaited_once_with(None, None, None)
    assert sdk_thread._client is None

  def test_close_noop_without_client(self, sdk_thread: SDKThread):
    sdk_thread._client = None
    _run(sdk_thread.close_client())
    assert sdk_thread._client is None

  def test_close_suppresses_error(self, sdk_thread: SDKThread):
    mock_client = mock.AsyncMock()
    mock_client.__aexit__ = mock.AsyncMock(side_effect=RuntimeError("fail"))
    sdk_thread._client = mock_client

    _run(sdk_thread.close_client())
    assert sdk_thread._client is None


# ---------------------------------------------------------------------------
# 9. stop stops the event loop and joins thread
# ---------------------------------------------------------------------------

class TestStop:
  def test_stop_joins_thread(self):
    t = SDKThread()
    t.start()
    assert t._thread.is_alive()
    assert t._loop.is_running()

    t.stop()

    assert not t._thread.is_alive()
    assert not t._loop.is_running()

  def test_stop_idempotent(self):
    """Calling stop when not started should not raise."""
    t = SDKThread()
    t.stop()  # no-op

  def test_loop_stopped_after_stop(self):
    t = SDKThread()
    t.start()
    loop = t._loop
    t.stop()

    # Loop is no longer running after stop
    assert not loop.is_running()


# ---------------------------------------------------------------------------
# reconnect
# ---------------------------------------------------------------------------

class TestReconnect:
  def test_reconnect_closes_then_creates(self, sdk_thread: SDKThread):
    calls = []

    async def fake_close():
      calls.append("close")

    async def fake_create(options):
      calls.append("create")

    with mock.patch.object(sdk_thread, "close_client", side_effect=fake_close):
      with mock.patch.object(sdk_thread, "create_client", side_effect=fake_create):
        _run(sdk_thread.reconnect(options=mock.MagicMock()))

    assert calls == ["close", "create"]


# ---------------------------------------------------------------------------
# Regression: __aenter__ and __aexit__ MUST run on the same asyncio.Task.
#
# anyio cancel scopes are task-bound; mixing them across tasks raised
# "Attempted to exit cancel scope in a different task than it was entered in"
# and left orphan tasks spinning on sdk-loop forever (30–40% idle CPU).
# ---------------------------------------------------------------------------

class TestLifecycleSameTask:
  def test_aenter_and_aexit_run_on_same_task(self, sdk_thread: SDKThread):
    """Open then close — both calls must observe the same current Task."""
    captured: dict[str, object] = {}

    class TaskCapturingClient:
      def __init__(self, *args, **kwargs):
        self._transport = None

      async def __aenter__(self):
        captured["aenter"] = asyncio.current_task()
        return self

      async def __aexit__(self, exc_type, exc, tb):
        captured["aexit"] = asyncio.current_task()
        return False

    with mock.patch("claude_agent_sdk.ClaudeSDKClient", TaskCapturingClient):
      _run(sdk_thread.create_client(options=mock.MagicMock()))
      _run(sdk_thread.close_client())

    assert captured["aenter"] is not None
    assert captured["aenter"] is captured["aexit"], (
      "aenter and aexit ran on different tasks — anyio cancel scope will "
      "raise and leak orphan tasks"
    )

  def test_aexit_on_owner_task_after_failed_close(self, sdk_thread: SDKThread):
    """Even if a previous __aexit__ raised, the next open/close pair still
    binds aenter+aexit to the (same) owner task. Verifies the owner task
    survives exceptions and keeps processing.
    """
    seq: list[tuple[str, object]] = []

    class SometimesFailingClient:
      _instances = 0

      def __init__(self, *args, **kwargs):
        self._transport = None
        SometimesFailingClient._instances += 1
        self._idx = SometimesFailingClient._instances

      async def __aenter__(self):
        seq.append(("aenter", asyncio.current_task()))
        return self

      async def __aexit__(self, exc_type, exc, tb):
        seq.append(("aexit", asyncio.current_task()))
        if self._idx == 1:
          raise RuntimeError("Attempted to exit cancel scope in a different task")
        return False

    with mock.patch("claude_agent_sdk.ClaudeSDKClient", SometimesFailingClient):
      _run(sdk_thread.create_client(options=mock.MagicMock()))
      _run(sdk_thread.close_client())  # first __aexit__ raises (logged)
      _run(sdk_thread.create_client(options=mock.MagicMock()))
      _run(sdk_thread.close_client())

    aenter_tasks = [t for k, t in seq if k == "aenter"]
    aexit_tasks = [t for k, t in seq if k == "aexit"]
    # All aenters and aexits run on the same single owner task.
    all_tasks = set(aenter_tasks + aexit_tasks)
    assert len(all_tasks) == 1, f"expected one owner task, got {all_tasks}"


# ---------------------------------------------------------------------------
# 11. Between-turn idle drainer (background completions / Monitor fires)
# ---------------------------------------------------------------------------

class TestIdleDrain:
  """The idle drainer consumes the SDK stream between turns and surfaces
  background-task completions / spontaneous (Monitor-fired) turns, instead of
  letting them sit in the buffer and leak into the next turn (SDK #788).

  These tests drive ``_idle_drain_loop`` directly on a fake client — they do
  NOT need a real CLI subprocess or the anyio transport.

  Invariants pinned here (each one is a regression we have actually shipped):

  - surfaces a TaskNotification as BackgroundTaskDoneEvent;
  - surfaces a spontaneous turn's text only when its Result arrives, and
    clears buffered text when a notification interrupts it;
  - counts a straggler Result it claims (``consume_if_owed``), so the turn
    boundary does not reconnect for an answer already delivered;
  - never pre-consumes the NEXT turn's messages (the turn-start barrier);
  - is started through the real arm path (``create_task``, not
    ``ensure_future(name=…)``, which silently killed it on py3.14);
  - **is restartable**: ``restart=True`` replaces a task parked on a closed
    client's receive future (a parked task is not ``done()``, so the lazy
    arm path would leave it there forever — 2026-10-28 incident);
  - **cannot die silently**: an exception anywhere in the loop is logged and
    the stream reopened; a dead task raises no "Task exception was never
    retrieved" because SDKThread holds a strong reference.
  """

  def _task_notification(self, task_id="task_x", summary="All tests passed"):
    from claude_agent_sdk import TaskNotificationMessage
    return TaskNotificationMessage(
      subtype="task_notification",
      data={"task_id": task_id, "status": "completed", "summary": summary},
      task_id=task_id,
      status="completed",
      output_file="/tmp/x.log",
      summary=summary,
      uuid="u1",
      session_id="s1",
    )

  def _assistant(self, text):
    from claude_agent_sdk import AssistantMessage, TextBlock
    return AssistantMessage(content=[TextBlock(text=text)], model="kimi-k3")

  def _result(self, cost=0.01):
    from claude_agent_sdk import ResultMessage
    return ResultMessage(
      subtype="success", duration_ms=100, duration_api_ms=100, is_error=False,
      num_turns=1, session_id="s1", total_cost_usd=cost, result="",
    )

  def _run_loop_until(self, thread, events, stop):
    """Run _idle_drain_loop; cancel it once ``stop(events)`` is truthy."""
    async def scenario():
      task = asyncio.ensure_future(thread._idle_drain_loop())
      try:
        for _ in range(300):  # 3s bound
          if stop(events):
            return
          await asyncio.sleep(0.01)
        raise AssertionError(f"drainer produced no events: {events}")
      finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
          await task

    _run(scenario())

  def test_surfaces_task_notification_during_idle(self):
    thread = SDKThread()
    thread._client = _HangingClient([self._task_notification()])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, BackgroundTaskDoneEvent)
    assert ev.task_id == "task_x"
    assert ev.status == "completed"
    assert ev.summary == "All tests passed"

  def test_surfaces_spontaneous_turn_when_result_arrives(self):
    thread = SDKThread()
    thread._client = _HangingClient([
      self._assistant("The monitor fired — DONE_MARKER appeared, reporting back."),
      self._result(cost=0.02),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, BackgroundTurnDoneEvent)
    assert "DONE_MARKER" in ev.text
    assert ev.cost == 0.02

  def test_a_fire_the_stream_cannot_name_is_attributed_by_the_host(self):
    """A fire's task id is not on the stream; the adapter supplies it.

    The CLI never echoes the injected notification row, so with two watches
    live there was no way to tell which one a report belonged to and every
    report was dropped onto the red "无法归属" card (2026-10-30, Phase MI).
    ``task_id_source`` is called once per drained Result.
    """
    thread = SDKThread()
    thread._client = _HangingClient([
      self._assistant("REPORT_2 for the second watch"),
      self._result(),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append
    asked: list[str] = []

    def _source(session_id):
      asked.append(session_id)
      return "bmon2"

    thread._idle_task_id_source = _source

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert [type(e) for e in events] == [BackgroundTurnDoneEvent]
    assert events[0].task_id == "bmon2"
    assert asked == ["s1"]

  def test_the_task_id_source_is_polled_even_by_a_turn_with_no_visible_text(self):
    """The source advances a transcript cursor — one row per turn.

    Skipping it for an invisible turn would leave the cursor one row behind
    and hang every later report on the PREVIOUS watch's card.
    """
    thread = SDKThread()
    thread._client = _HangingClient([self._result()])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append
    calls: list[str] = []

    def _source(session_id):
      calls.append(session_id)
      return "bmon3"

    thread._idle_task_id_source = _source

    self._run_loop_until(thread, events, lambda _evs: bool(calls))

    assert calls == ["s1"]
    assert events == []  # no answer text → no card trigger

  def test_control_without_the_task_id_source_the_report_stays_unattributed(
    self,
  ):
    """Control: this is the pre-fix behaviour the red cards came from."""
    thread = SDKThread()
    thread._client = _HangingClient([
      self._assistant("REPORT_1"),
      self._result(),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    with mock.patch.object(thread, "_idle_task_id_source", None):
      self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert [type(e) for e in events] == [BackgroundTurnDoneEvent]
    assert events[0].task_id == ""

  def _notification_user_message(self, task_id, event, summary="Monitor event"):
    """The CLI's own form of a Monitor fire: an injected user message."""
    from claude_agent_sdk import TextBlock, UserMessage
    return UserMessage(content=[TextBlock(text=(
      "<task-notification>\n"
      f"<task-id>{task_id}</task-id>\n"
      f"<summary>{summary}</summary>\n"
      f"<event>{event}</event>\n"
      "</task-notification>"
    ))])

  def test_monitor_fire_carries_its_task_id_on_the_emitted_event(self):
    """A Monitor fire never arrives as TaskNotificationMessage.

    The CLI injects the event into the model's context as a USER message and
    lets the model answer it; the spontaneous turn is what we surface. Without
    reading the ``<task-id>`` out of that message every fire looked like an
    unrelated background turn, so a watch posted a new card per report instead
    of appending to its own (2026-10-29).
    """
    thread = SDKThread()
    thread._client = _HangingClient([
      self._notification_user_message("bmon1", "REPORT_1"),
      self._assistant("REPORT_1"),
      self._result(),
      self._notification_user_message("bmon1", "REPORT_2"),
      self._assistant("REPORT_2"),
      self._result(),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: len(evs) >= 2)

    assert [type(e) for e in events] == [BackgroundTurnDoneEvent] * 2
    assert [e.task_id for e in events] == ["bmon1", "bmon1"]
    assert [e.text for e in events] == ["REPORT_1", "REPORT_2"]

  def test_control_notification_task_id_is_needed_to_tag_the_event(self):
    """The extraction is what tags the event: strip the tag, ids go empty."""
    from claude_agent_sdk import TextBlock, UserMessage
    thread = SDKThread()
    thread._client = _HangingClient([
      UserMessage(content=[TextBlock(text=(
        "<task-notification>\n<summary>Monitor event</summary>\n"
        "<event>REPORT_1</event>\n</task-notification>"))]),
      self._assistant("REPORT_1"),
      self._result(),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert isinstance(events[0], BackgroundTurnDoneEvent)
    assert events[0].task_id == ""

  def test_task_notification_does_not_double_surface_across_turns(self):
    """A TaskNotification always resets any in-flight spontaneous text, so a
    subsequent spontaneous turn's text gets its own event, not a merged blob."""
    thread = SDKThread()
    thread._client = _HangingClient([
      self._task_notification(),
      self._assistant("Acknowledging the completed task."),
      self._result(cost=0.0),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: len(evs) >= 2)

    assert len(events) == 2
    assert isinstance(events[0], BackgroundTaskDoneEvent)
    assert isinstance(events[1], BackgroundTurnDoneEvent)
    assert events[1].text == "Acknowledging the completed task."

  def _monitor_use(self, use_id="call_m1", command="while true; do sleep 60; done"):
    from claude_agent_sdk import AssistantMessage, ToolUseBlock
    return AssistantMessage(
      content=[ToolUseBlock(
        id=use_id, name="Monitor",
        input={"command": command, "timeout_ms": 600000})],
      model="kimi-k3")

  def _task_started(self, task_id="bstart1", use_id="call_m1"):
    from claude_agent_sdk import TaskStartedMessage
    return TaskStartedMessage(
      subtype="task_started", data={}, task_id=task_id,
      description="classify 延迟 benchmark", uuid="u2", session_id="s1",
      tool_use_id=use_id, task_type="local_bash")

  def test_surfaces_task_started_during_idle_with_its_tool_name(self):
    """A Monitor armed by a turn the CLI ran itself must still be announced.

    The wrap-up turn after a notification is run by the CLI, not by Nemo, so
    a Monitor the model arms there reaches the host ONLY through the drainer.
    Skipping TaskStarted left the watch with no card and no registry entry;
    every fire it produced then landed on the red "无法归属" card
    (2026-10-30, oc_956058b1…). tool_name/command have to be recovered from
    the assistant's tool_use block — task_type alone cannot tell a Monitor
    from a plain Bash task.
    """
    thread = SDKThread()
    thread._client = _HangingClient([
      self._monitor_use(), self._task_started(), self._result(),
    ])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    started = [e for e in events if isinstance(e, TaskStartedEvent)]
    assert len(started) == 1
    assert started[0].task_id == "bstart1"
    assert started[0].tool_name == "Monitor"
    assert "sleep 60" in started[0].command
    assert started[0].timeout_ms == 600000
    assert started[0].description == "classify 延迟 benchmark"

  def test_control_task_started_without_the_tool_use_block_stays_unnamed(self):
    """The tool name comes from the block, not from the task type: drop the
    block (as a stream that never showed it would) and the arming must not
    be claimable as a Monitor."""
    thread = SDKThread()
    thread._client = _HangingClient([self._task_started(), self._result()])
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    self._run_loop_until(thread, events, lambda evs: bool(evs))

    started = [e for e in events if isinstance(e, TaskStartedEvent)]
    assert len(started) == 1
    assert started[0].tool_name == ""
    assert started[0].command == ""

  def test_turn_start_barrier_leaves_message_for_next_consumer(self):
    """The run_turn barrier (drain_enabled=False + cancel pending receive)
    must stop the drainer without stealing or losing a message: a message
    that arrives after the barrier stays queued for the turn runner."""
    thread = SDKThread()
    client = _QueueClient()
    thread._client = client
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    async def scenario():
      q = asyncio.Queue()
      client.bind(q)
      task = asyncio.ensure_future(thread._idle_drain_loop())
      try:
        # drainer blocks awaiting a message; wait until it holds a pending receive
        for _ in range(300):
          if thread._drain_pending is not None:
            break
          await asyncio.sleep(0.01)
        assert thread._drain_pending is not None, "drainer never armed a receive"

        # run_turn barrier — the two synchronous statements from _turn()
        thread._drain_enabled = False
        thread._drain_pending.cancel()
        thread._drain_pending = None

        # a message arrives AFTER the barrier (the turn's own response must
        # never be stolen by the drainer)
        await q.put(self._task_notification(task_id="task_turn"))
        await asyncio.sleep(0.3)

        assert events == [], "drainer stole a message past the turn barrier"
        # and it is still retrievable by a fresh consumer (no loss)
        got = await client.receive_messages().__anext__()
        assert got.task_id == "task_turn"
      finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
          await task

    _run(scenario())

  def test_start_idle_drain_arms_drainer_on_real_loop(self):
    """start_idle_drain must arm the drainer via the real _arm callback
    without raising. Regression: _arm used asyncio.ensure_future(coro,
    name=...), which is invalid on py3.14 (only create_task accepts name=) —
    the TypeError killed the drainer at boot while the daemon kept running,
    so the leak/stale-notification bug #788 silently persisted. This test goes
    through start_idle_drain → call_soon_threadsafe(_arm) → create_task, i.e.
    the exact boot path, not _idle_drain_loop() directly."""
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    try:
      thread._client = _HangingClient([self._task_notification()])
      events: list = []
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while not events and time.time() < deadline:
        time.sleep(0.05)

      assert isinstance(events, list) and events, (
        "drainer never surfaced an event — _arm likely failed to start it")
      assert isinstance(events[0], BackgroundTaskDoneEvent)
      assert events[0].task_id == "task_x"
    finally:
      thread.stop()

  def test_reconnect_replaces_a_wedged_drainer(self):
    """restart=True must replace a drain task parked on the closed client.

    A drain task waiting on a receive future that will never complete is
    ``not done()``, so the lazy arm path leaves it exactly where it is: from
    then on the stream is never read between turns, background events queue
    up unread, and the daemon looks healthy (2026-10-28 incident). Every
    reconnect therefore has to cancel + recreate it.
    """
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    try:
      thread._client = _HangingClient([])  # sits in a receive forever
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"

      wedged_task = thread._drain_task

      # "Reconnect": a new client with a pending completion, then re-arm the
      # way ClaudeCodingAgent.reset() does.
      thread._client = _HangingClient([self._task_notification()])
      thread.start_idle_drain(events.append, restart=True)

      deadline = time.time() + 5
      while not events and time.time() < deadline:
        time.sleep(0.02)
      assert events, (
        "restart=True did not replace the wedged drain task — the new "
        "client's stream was never read")
      assert isinstance(events[0], BackgroundTaskDoneEvent)
      assert events[0].task_id == "task_x"
      # It really is a NEW task; the wedged one was cancelled, not reused.
      assert thread._drain_task is not wedged_task
      assert wedged_task.cancelled()
    finally:
      thread.stop()

  def test_reconnect_re_arms_the_drainer_it_replaced(self):
    """``SDKThread.reconnect()`` itself must re-arm the idle drainer.

    Every client replacement goes through reconnect(): the watchdog stall
    recovery and the stale-leak recovery call it from inside
    ``run_turn_with_reconnect``, and they never pass through
    ``ClaudeCodingAgent.reset()`` (the only caller that used to pass
    ``restart=True``). So after the first such reconnect the drain task sat
    in a receive future of a closed client — ``not done()``, so the lazy arm
    path never replaced it — and nothing between turns was ever read again
    (2026-11-03, oc_956058b1…: a Monitor fired every minute for three turns,
    the CLI answered all three, and not one card reached Lark).
    """
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    old = _HangingClient([])
    new = _HangingClient([self._task_notification()])
    try:
      thread._client = old
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"
      wedged_task = thread._drain_task

      with mock.patch("claude_agent_sdk.ClaudeSDKClient", return_value=new):
        asyncio.run(thread.reconnect(object()))

      assert thread._client is new, "reconnect did not install the new client"
      assert old.closed, "reconnect did not close the old client"

      deadline = time.time() + 5
      while not events and time.time() < deadline:
        time.sleep(0.02)
      assert events, (
        "reconnect() left the drainer parked on the closed client — the new "
        "client's stream is never read, so every background completion and "
        "Monitor fire between turns is silently dropped")
      assert isinstance(events[0], BackgroundTaskDoneEvent)
      assert events[0].task_id == "task_x"
      deadline = time.time() + 5
      while not wedged_task.cancelled() and time.time() < deadline:
        time.sleep(0.02)
      assert wedged_task.cancelled(), "the wedged drain task was not cancelled"
    finally:
      thread.stop()

  def test_control_without_the_rearm_reconnect_leaves_the_drainer_parked(self):
    """Permanent control for the test above: with the re-arm patched out (the
    pre-fix behaviour), the same reconnect surfaces nothing.

    A regression test that passes with the bug present is worse than none —
    this control is what makes the test above meaningful.
    """
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    old = _HangingClient([])
    new = _HangingClient([self._task_notification()])
    try:
      thread._client = old
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"

      with mock.patch.object(SDKThread, "_rearm_idle_drain", lambda self: None):
        with mock.patch("claude_agent_sdk.ClaudeSDKClient", return_value=new):
          asyncio.run(thread.reconnect(object()))

      time.sleep(1.0)
      assert events == [], (
        "control expected the drainer to stay parked on the closed client")
    finally:
      thread.stop()

  def test_control_wedged_drainer_stays_wedged_without_restart(self):
    """Permanent control for the test above: arming WITHOUT restart=True (the
    pre-fix behaviour) leaves the wedged task in place and surfaces nothing.

    This is what makes the regression test meaningful — it must fail with the
    fix reverted, and this control must keep passing either way. The stale-
    client belt (``_drain_client_is_stale``) is patched out too: it is a
    SECOND guard against exactly this wedge, so the control has to disable
    both to reproduce the raw "lazy arm path" behaviour it documents. What
    tears the wedge down on its own is covered by
    ``test_stale_client_swap_re_arms_even_without_restart``.
    """
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    try:
      thread._client = _HangingClient([])
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"

      with mock.patch.object(
          SDKThread, "_drain_client_is_stale", lambda self: False):
        thread._client = _HangingClient([self._task_notification()])
        thread.start_idle_drain(events.append)  # no restart

        time.sleep(1.0)
      assert events == [], "control expected the wedged task to stay parked"
    finally:
      thread.stop()

  def test_stale_client_swap_re_arms_even_without_restart(self):
    """Belt for the reconnect fix: ANY arm call after the client changed under
    the drain task restarts it, even when the caller forgot ``restart=True``.

    The drainer cannot heal itself here — it is parked inside a receive future
    that will never complete, so nothing in ``_idle_drain_loop`` ever runs
    again. The arm-time check is the only place the wedge is observable.
    """
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    try:
      thread._client = _HangingClient([])
      thread.start_idle_drain(events.append)

      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"

      thread._client = _HangingClient([self._task_notification()])
      thread.start_idle_drain(events.append)  # no restart on purpose

      deadline = time.time() + 5
      while not events and time.time() < deadline:
        time.sleep(0.02)
      assert events, (
        "a client swap did not restart the drainer — it stays parked on the "
        "closed client's stream")
      assert isinstance(events[0], BackgroundTaskDoneEvent)
      assert events[0].task_id == "task_x"
    finally:
      thread.stop()

  def test_unexpected_error_does_not_kill_the_drainer(self, caplog):
    """An exception escaping the receive branches must be LOGGED and retried,
    not kill the task. We hold a strong ref to the task, so a dead drainer
    raises no 'Task exception was never retrieved' warning — it is simply
    silent forever, which is the worst possible failure mode. The log line is
    part of the contract: silence is exactly what made the 2026-10-28
    incident take hours to find."""
    import logging

    thread = SDKThread()
    good = _HangingClient([self._task_notification()])
    calls = {"n": 0}

    def flaky_client():
      calls["n"] += 1
      if calls["n"] == 1:
        raise RuntimeError("boom")
      return good

    thread._client_on_sdk_loop = flaky_client  # type: ignore[method-assign]
    thread._drain_enabled = True
    events: list = []
    thread._on_idle_event = events.append

    with caplog.at_level(logging.ERROR, logger="nemo.sdk_thread"):
      self._run_loop_until(thread, events, lambda evs: bool(evs))

    assert calls["n"] >= 2, "drainer never retried after the error"
    assert events and events[0].task_id == "task_x"
    assert "idle drain crashed" in caplog.text
    assert "boom" in caplog.text

  def test_stop_then_start_leaves_a_live_drainer(self):
    """A daemon that stops (or replaces) the drainer must be able to start a
    fresh one; a stale task reference must not suppress the new task."""
    _ensure_real_sdk()
    thread = SDKThread()
    thread.start()
    events: list = []
    try:
      thread._client = _HangingClient([])
      thread.start_idle_drain(events.append)
      deadline = time.time() + 5
      while thread._drain_pending is None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_pending is not None, "drainer never armed"

      thread.stop_idle_drain()
      deadline = time.time() + 5
      while thread._drain_task is not None and time.time() < deadline:
        time.sleep(0.02)
      assert thread._drain_task is None
      assert thread._on_idle_event is None

      thread._client = _HangingClient([self._task_notification()])
      thread.start_idle_drain(events.append)
      deadline = time.time() + 5
      while not events and time.time() < deadline:
        time.sleep(0.02)
      assert events, "a fresh drain task was never started after stop()"
      assert isinstance(events[0], BackgroundTaskDoneEvent)
    finally:
      thread.stop()


class _HangingClient:
  """receive_messages yields the given messages, then hangs forever — like a
  real idle CLI stream that pushes a few spontaneous events and goes quiet.

  ``__aenter__``/``__aexit__`` make it usable as the connect/close half of a
  ``reconnect()`` (see ``test_reconnect_re_arms_the_drainer_it_replaced``)."""

  def __init__(self, messages):
    self._messages = list(messages)
    self.closed = False

  async def __aenter__(self):
    return self

  async def __aexit__(self, *_exc):
    self.closed = True
    return False

  def receive_messages(self):
    async def gen():
      for message in self._messages:
        yield message
      await asyncio.Event().wait()  # quiet idle

    return gen()


class _QueueClient:
  """receive_messages pulls from an asyncio.Queue, so a test can control when
  messages arrive relative to the turn-start barrier."""

  def __init__(self):
    self._q: asyncio.Queue | None = None

  def bind(self, q: asyncio.Queue) -> None:
    self._q = q

  def receive_messages(self):
    async def gen():
      assert self._q is not None
      while True:
        yield await self._q.get()

    return gen()


# ---------------------------------------------------------------------------
# Turn-boundary drain: a turn must never query over a stream that still owes
# a previous turn's Results — that is the permanent +1 turn lag.
# ---------------------------------------------------------------------------

def _result_message(cost: float = 0.01):
  from claude_agent_sdk import ResultMessage
  return ResultMessage(
    subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
    num_turns=1, session_id="s1", stop_reason=None, total_cost_usd=cost,
    usage={}, result=None, structured_output=None)


class _StrandedStreamClient:
  """A client whose stream still holds a previous turn's output.

  ``receive_messages()`` is bound to the loop that created it, exactly like
  the real SDK client — so ``loops`` records which loop the drain read it on.
  """

  def __init__(self, messages):
    self._messages = list(messages)
    self.loops: list = []

  async def __aenter__(self):
    return self

  async def __aexit__(self, *exc_info):
    return None

  def receive_messages(self):
    async def gen():
      self.loops.append(asyncio.get_running_loop())
      for message in self._messages:
        yield message
      await asyncio.Event().wait()  # quiet, like an idle CLI stream

    return gen()


class TestTurnBoundaryDrain:
  def test_stranded_answer_is_delivered_before_the_new_turn(self, sdk_thread):
    """The stream owes a Result when the turn starts: the stale answer is read
    off and emitted FIRST, so this turn's own query starts clean and the next
    card answers the next message instead of the previous one."""
    from claude_agent_sdk import AssistantMessage, TextBlock
    from nemo.turn import AnswerEvent

    sdk_thread._client = _StrandedStreamClient([
      AssistantMessage(content=[TextBlock(text="stale answer")],
                       model="claude-opus-5"),
      _result_message(),
    ])
    sdk_thread._ledger.owe()
    events: list = []
    settled_at_turn_start: list[bool] = []

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      settled_at_turn_start.append(sdk_thread._ledger.settled)
      return (0.1, {})

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect",
                            new_callable=mock.AsyncMock) as recon:
        _run(sdk_thread.run_turn_with_reconnect(
          "new question", on_event=events.append, options=mock.MagicMock()))

    # The turn's query saw a settled stream — nothing was left to strand.
    assert settled_at_turn_start == [True]
    # The stale answer was surfaced, not dropped.
    assert [e.text for e in events if isinstance(e, AnswerEvent)] == \
      ["stale answer"]
    # Nothing buffered, so no reconnect was needed.
    recon.assert_not_awaited()
    # And it was read on the SDK loop the client lives on, not the caller's.
    assert sdk_thread._client.loops == [sdk_thread._loop]

  def test_unreadable_stranded_output_forces_a_reconnect(
      self, sdk_thread, monkeypatch):
    """Owed Results that are NOT on the stream (already consumed by the idle
    drainer, or lost) must not be carried into the new turn — reconnect so the
    obligation dies with the old subprocess."""
    monkeypatch.setattr("nemo.claude_turn.OUTSTANDING_DRAIN_QUIET", 0.05)

    sdk_thread._client = _StrandedStreamClient([])  # nothing buffered
    sdk_thread._ledger.owe()
    fresh = mock.MagicMock(name="fresh_options")
    reconnect_args: list = []

    async def fake_reconnect(options):
      reconnect_args.append(options)
      sdk_thread._ledger.reset()  # the real reconnect does this

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      return (0.1, {})

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      with mock.patch.object(sdk_thread, "reconnect", side_effect=fake_reconnect):
        _run(sdk_thread.run_turn_with_reconnect(
          "new question", on_event=lambda e: None, options=fresh))

    # It drained first (found nothing) and only then reconnected.
    assert sdk_thread._client.loops == [sdk_thread._loop]
    assert reconnect_args == [fresh]
    assert sdk_thread._ledger.settled

  def test_no_drain_when_the_stream_owes_nothing(self, sdk_thread):
    """The common case must stay free: a settled ledger never opens the
    stream at the boundary."""
    sdk_thread._client = _StrandedStreamClient([])
    calls = 0

    async def fake_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                        steer_probe=None, resumed=False):
      nonlocal calls
      calls += 1
      return (0.1, {})

    with mock.patch.object(sdk_thread, "run_turn", side_effect=fake_turn):
      _run(sdk_thread.run_turn_with_reconnect(
        "hello", on_event=lambda e: None, options=mock.MagicMock()))

    assert calls == 1
    assert sdk_thread._client.loops == []


class TestIdleDrainerLedger:
  """The idle drainer holds the SAME stream between turns, so it can claim a
  Result the ledger still owes. It must count what it takes."""

  def test_idle_drainer_counts_a_straggler_it_claimed(self, sdk_thread):
    """Without this, every later turn boundary would drain for a straggler
    that is already gone, find nothing, and reconnect for nothing."""
    sdk_thread._ledger.owe()
    sdk_thread._handle_idle_message(_result_message())
    assert sdk_thread._ledger.settled

  def test_idle_drainer_does_not_pre_consume_a_spontaneous_turn(
      self, sdk_thread):
    """A spontaneous idle turn's Result was never owed by anyone. Counting it
    would make the NEXT real turn look settled the instant it queried — it
    would stop reading before its own answer arrived."""
    sdk_thread._handle_idle_message(_result_message())
    sdk_thread._ledger.owe()  # the next real turn queries
    assert sdk_thread._ledger.outstanding == 1


# ---------------------------------------------------------------------------
# Loop affinity: the client's stream belongs to the SDK loop
# ---------------------------------------------------------------------------

SDK_THREAD_PATH = Path(__file__).resolve().parent.parent / "nemo" / "sdk_thread.py"

# Methods that may use the client's async surface and are NOT reached through a
# `run_on_sdk_loop(...)` call in the source. Every other method is derived
# structurally: passing a coroutine to run_on_sdk_loop (or nesting inside one)
# is what puts it on the SDK loop.
_CLIENT_USERS_OFF_THE_CALL_GRAPH = {
  # `SDKThread.start()` creates it as a task on the SDK loop.
  "_idle_drain_loop",
}


def _off_loop_client_touches(source: str) -> list[str]:
  """Report where ``source`` uses ``self._client`` off the SDK loop.

  Reading ``self._client`` is fine (None checks, assignments). What must never
  happen off the SDK loop is *using* it: ``await self._client.interrupt()``,
  ``self._client.receive_messages()``, or handing it to a helper
  (``await drain_outstanding(self._client, …)``). The stream is bound to the
  loop the client was created on, so such a call does not raise — the await
  simply never completes, which reads as a hung turn.

  A method is on the SDK loop if its coroutine is handed to
  ``run_on_sdk_loop(...)`` somewhere in the file, or it is nested inside such a
  method, or it is listed in ``_CLIENT_USERS_OFF_THE_CALL_GRAPH``.
  """
  tree = ast.parse(source)
  scheduled = set(_CLIENT_USERS_OFF_THE_CALL_GRAPH)
  for node in ast.walk(tree):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_on_sdk_loop"):
      for arg in node.args:
        for inner in ast.walk(arg):
          if isinstance(inner, ast.Name):
            scheduled.add(inner.id)
          elif isinstance(inner, ast.Attribute):
            scheduled.add(inner.attr)

  offenders: list[str] = []

  def _uses_client(node: ast.AST) -> bool:
    return any(
      isinstance(inner, ast.Attribute) and inner.attr == "_client"
      and isinstance(inner.value, ast.Name) and inner.value.id == "self"
      for inner in ast.walk(node))

  def visit(node: ast.AST, on_sdk_loop: bool) -> None:
    for child in ast.iter_child_nodes(node):
      if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
        visit(child, on_sdk_loop or child.name in scheduled)
        continue
      if (not on_sdk_loop and isinstance(child, (ast.Await, ast.Call))
          and _uses_client(child)):
        where = f"line {child.lineno}"
        if where not in offenders:
          offenders.append(where)
      visit(child, on_sdk_loop)

  visit(tree, False)
  return offenders


def test_client_stream_is_only_touched_on_its_own_loop():
  """Every use of the SDK client in nemo/sdk_thread.py runs on the SDK loop.

  ``client.receive_messages()`` is bound to the loop that created the client,
  and so is the rest of its async surface. Awaiting it from the host loop hangs
  silently — the turn-boundary drain was written that way once and looked
  exactly like a dead CLI. The runtime half of this rule is
  ``SDKThread._client_on_sdk_loop`` (see the test below); this is the half that
  catches the violation before it ever runs.
  """
  offenders = _off_loop_client_touches(SDK_THREAD_PATH.read_text())
  assert offenders == [], (
    "self._client used off the SDK loop at "
    f"{', '.join(offenders)} in {SDK_THREAD_PATH.name} — route it through "
    "SDKThread._client_on_sdk_loop() inside run_on_sdk_loop(), or add the "
    "method to _CLIENT_USERS_OFF_THE_CALL_GRAPH with the reason it is already "
    "on that loop")


def test_off_loop_guard_catches_the_bug_it_was_written_for():
  """Control for the guard above: it must flag the pre-fix shape.

  This is the actual code that shipped: the boundary drain awaited on the host
  loop, handing it ``self._client``. If this stops being flagged the guard has
  gone blind and the hang it exists for is unguarded again.
  """
  buggy = (
    "class SDKThread:\n"
    "  async def run_turn_with_reconnect(self, on_event):\n"
    "    drained = await drain_outstanding(self._client, self._ledger, on_event)\n"
    "  async def run_on_sdk_loop(self, coro):\n"
    "    return coro\n")
  assert _off_loop_client_touches(buggy) == ["line 3"]

  # …and it must stay quiet on the fix, which reaches the same code by
  # scheduling it onto the SDK loop.
  fixed = (
    "class SDKThread:\n"
    "  async def run_turn_with_reconnect(self, on_event):\n"
    "    drained = await self.run_on_sdk_loop(self._boundary_drain(on_event))\n"
    "  async def _boundary_drain(self, on_event):\n"
    "    return await drain_outstanding(self._client, self._ledger, on_event)\n"
    "  async def run_on_sdk_loop(self, coro):\n"
    "    return coro\n")
  assert _off_loop_client_touches(fixed) == []


class TestClientLoopAffinity:
  def test_client_access_off_the_sdk_loop_raises(self, sdk_thread):
    """The runtime half: the accessor refuses a host-loop read, so a violation
    fails loudly instead of hanging (a host loop here stands in for any loop
    that is not the one the client was created on)."""
    sdk_thread._client = _StrandedStreamClient([])
    with pytest.raises(RuntimeError, match="lives on"):
      _run(sdk_thread._boundary_drain(lambda _event: None))

  def test_client_access_on_the_sdk_loop_is_allowed(self, sdk_thread):
    sdk_thread._client = _StrandedStreamClient([])
    assert _run(sdk_thread.run_on_sdk_loop(sdk_thread._boundary_drain(
      lambda _event: None))) == 0
