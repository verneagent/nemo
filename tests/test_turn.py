"""Tests for nemo.turn — SDK turn execution and event emission."""

import ast
import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pytest

CLAUDE_TURN_PATH = Path(__file__).resolve().parents[1] / "nemo" / "claude_turn.py"

from nemo.turn import (
  AnswerDeltaEvent, ProgressEvent, AnswerEvent,
  TaskStartedEvent, TaskDoneEvent, DoneEvent, ErrorEvent,
  RateLimitNoticeEvent, CompactNoticeEvent, TurnEvent,
  canonical_usage,
)
from nemo.claude_turn import (
  AttemptBooks, ResultLedger, IncompleteTurnError, normalize_claude_usage, run_turn)


def test_canonical_usage_sums_total():
  assert canonical_usage(
    input_tokens=10, cache_read=20, cache_creation=5, output_tokens=3,
  ) == {
    "input_tokens": 10, "cache_read_input_tokens": 20,
    "cache_creation_input_tokens": 5, "output_tokens": 3, "total_tokens": 38,
  }


def test_normalize_claude_usage_corrects_omlx_inclusive_input():
  # omlx#1487 (v0.3.8-0.3.12): the Anthropic shim returns input_tokens
  # INCLUSIVE of cache_read + cache_creation. Detect via exact equality and
  # subtract — real Anthropic essentially never has new-uncached input that
  # matches the cached prefix sum.
  out = normalize_claude_usage({
    "input_tokens": 65619,
    "cache_read_input_tokens": 63488,
    "cache_creation_input_tokens": 2131,
    "output_tokens": 58,
  })
  # Heuristic clamps i to 0; total now reflects real prompt + output.
  assert out == {
    "input_tokens": 0,
    "cache_read_input_tokens": 63488,
    "cache_creation_input_tokens": 2131,
    "output_tokens": 58,
    "total_tokens": 65677,
  }


def test_normalize_claude_usage_leaves_real_anthropic_alone():
  # Real Anthropic shape: tiny input_tokens (just the new user message),
  # large cache_read / cache_creation. Must NOT trigger the heuristic.
  out = normalize_claude_usage({
    "input_tokens": 3,
    "cache_read_input_tokens": 9442,
    "cache_creation_input_tokens": 15010,
    "output_tokens": 5,
  })
  assert out["input_tokens"] == 3  # untouched
  assert out["total_tokens"] == 24460


def test_normalize_claude_usage_no_cache_unchanged():
  # cr + cw == 0 — heuristic must not fire even if input_tokens happens to
  # also be 0 (degenerate equality 0 == 0 must be ignored).
  out = normalize_claude_usage({
    "input_tokens": 0,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "output_tokens": 5,
  })
  assert out["input_tokens"] == 0
  assert out["total_tokens"] == 5


def test_normalize_claude_usage_drops_extras_and_adds_total():
  # Claude's native ResultMessage.usage carries cache + bookkeeping keys; only
  # the canonical five survive, and total_tokens is computed.
  out = normalize_claude_usage({
    "input_tokens": 3,
    "cache_creation_input_tokens": 15010,
    "cache_read_input_tokens": 9442,
    "output_tokens": 5,
    "server_tool_use": {"web_search_requests": 0},
    "service_tier": "standard",
  })
  assert out == {
    "input_tokens": 3, "cache_read_input_tokens": 9442,
    "cache_creation_input_tokens": 15010, "output_tokens": 5,
    "total_tokens": 24460,
  }
  # Empty usage stays empty so the card omits the line.
  assert normalize_claude_usage({}) == {}


# ---------------------------------------------------------------------------
# Mock SDK types (so we don't need claude_agent_sdk installed)
# ---------------------------------------------------------------------------

@dataclass
class FakeTextBlock:
  text: str
  type: str = "text"


@dataclass
class FakeThinkingBlock:
  thinking: str
  signature: str = ""
  type: str = "thinking"


@dataclass
class FakeToolUseBlock:
  name: str
  input: dict
  id: str = "tu_1"
  type: str = "tool_use"


@dataclass
class FakeAssistantMessage:
  content: list
  parent_tool_use_id: str | None = None


@dataclass
class FakeResultMessage:
  total_cost_usd: float = 0.01
  usage: dict = None
  is_error: bool = False
  result: str = ""

  def __post_init__(self):
    if self.usage is None:
      self.usage = {"input_tokens": 100, "output_tokens": 50}


@dataclass
class FakeTaskStartedMessage:
  task_id: str
  description: str = ""
  task_type: str = ""
  tool_use_id: str | None = None


@dataclass
class FakeTaskNotificationMessage:
  task_id: str
  status: str = "completed"


@dataclass
class FakeTaskProgressMessage:
  description: str = ""


@dataclass
class FakeStreamEvent:
  """SDK partial-message event (Claude with include_partial_messages)."""
  event: dict
  uuid: str = ""
  session_id: str = ""
  parent_tool_use_id: str | None = None


# ---------------------------------------------------------------------------
# Helper: mock client
# ---------------------------------------------------------------------------

class FakeClient:
  def __init__(self, messages):
    self._messages = messages
    self._queried = False

  async def query(self, prompt):
    self._queried = True

  async def receive_messages(self):
    for msg in self._messages:
      yield msg

  async def stop_task(self, task_id):
    pass


class QueueClient:
  """Models the real SDK client's SINGLE underlying message stream.

  ``receive_messages()`` pulls from one shared asyncio.Queue and blocks when it
  is empty (exactly as the CLI stream goes silent between turns). Messages left
  unconsumed by one run_turn therefore persist into the NEXT run_turn's
  receive_messages() — this is what lets the test detect the "+1 turn lag"
  stranding bug. ``query()`` sets the steer flag it was given, mirroring
  SDKThread.steer.
  """

  def __init__(self, steered):
    self.q: asyncio.Queue = asyncio.Queue()
    self._steered = steered
    self.queried: list[str] = []

  def feed(self, *messages):
    for m in messages:
      self.q.put_nowait(m)

  async def query(self, prompt):
    self.queried.append(prompt)
    self._steered[0] = True

  async def receive_messages(self):
    while True:
      msg = await self.q.get()
      yield msg

  async def stop_task(self, task_id):
    pass


def _sdk_modules():
  """Create a mock for claude_agent_sdk module."""
  return {
    "claude_agent_sdk": mock.MagicMock(
      AssistantMessage=FakeAssistantMessage,
      StreamEvent=FakeStreamEvent,
      TextBlock=FakeTextBlock,
      ThinkingBlock=FakeThinkingBlock,
      ToolUseBlock=FakeToolUseBlock,
      ResultMessage=FakeResultMessage,
      TaskStartedMessage=FakeTaskStartedMessage,
      TaskNotificationMessage=FakeTaskNotificationMessage,
      TaskProgressMessage=FakeTaskProgressMessage,
    ),
  }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_text_only_turn():
  """A turn that produces only text output."""
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="Hello world")]),
    FakeResultMessage(total_cost_usd=0.02, usage={"input_tokens": 200}),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      cost, usage = await run_turn(client, "say hello", events.append)
      assert cost == 0.02
      assert usage["input_tokens"] == 200
      assert usage["total_tokens"] == 200  # canonical: total computed from parts
  asyncio.run(_run())
  assert any(isinstance(e, AnswerEvent) and e.text == "Hello world" for e in events)
  assert any(isinstance(e, DoneEvent) for e in events)


def test_a_text_delta_stream_is_forwarded_as_answer_deltas():
  """Stage C: only the user-visible answer text is forwarded, and only while
  it is actually arriving. Thinking / tool-input deltas are dropped; the
  completed AssistantMessage still carries the authoritative answer."""
  messages = [
    FakeStreamEvent(event={"type": "content_block_start", "index": 0}),
    FakeStreamEvent(event={"type": "content_block_delta", "index": 0,
                           "delta": {"type": "thinking_delta",
                                     "thinking": "hmm"}}),
    FakeStreamEvent(event={"type": "content_block_delta", "index": 0,
                           "delta": {"type": "text_delta", "text": "Hel"}}),
    FakeStreamEvent(event={"type": "content_block_delta", "index": 0,
                           "delta": {"type": "text_delta", "text": "lo"}}),
    FakeStreamEvent(event={"type": "content_block_stop", "index": 0}),
    FakeAssistantMessage(content=[FakeTextBlock(text="Hello")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "say hello", events.append)
  asyncio.run(_run())
  deltas = [e.delta for e in events if isinstance(e, AnswerDeltaEvent)]
  assert deltas == ["Hel", "lo"]
  # The complete message is still the answer (deltas never replace it).
  assert [e.text for e in events if isinstance(e, AnswerEvent)] == ["Hello"]


def test_a_new_assistant_message_resets_the_live_preview():
  """The first text delta after ``message_start`` carries reset=True: the
  new message's text REPLACES the preview. Without it the narration of an
  earlier message stays glued to the front of the streamed answer (the card
  showed "I'll read it.Answer…" until the completed message arrived)."""
  messages = [
    FakeStreamEvent(event={"type": "message_start"}),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta",
                                     "text": "I'll read it."}}),
    FakeStreamEvent(event={"type": "message_stop"}),
    FakeAssistantMessage(content=[FakeTextBlock(text="I'll read it.")]),
    FakeStreamEvent(event={"type": "message_start"}),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "The "}}),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "answer"}}),
    FakeAssistantMessage(content=[FakeTextBlock(text="The answer")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "q", events.append)
  asyncio.run(_run())
  deltas = [(e.delta, e.reset) for e in events
            if isinstance(e, AnswerDeltaEvent)]
  assert deltas == [("I'll read it.", True), ("The ", True),
                    ("answer", False)]


def test_control_without_message_start_the_deltas_carry_no_reset():
  """Permanent discriminator: the reset comes from ``message_start``, not
  from a delta count or timing. A stream without it (as a gateway that
  synthesises events could produce) merges — which is the bug pinned above."""
  messages = [
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "one"}}),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "two"}}),
    FakeAssistantMessage(content=[FakeTextBlock(text="onetwo")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "q", events.append)
  asyncio.run(_run())
  assert [(e.delta, e.reset) for e in events
          if isinstance(e, AnswerDeltaEvent)] == [("one", False),
                                                  ("two", False)]


def test_a_subagent_stream_is_not_painted_onto_the_answer():
  """The CLI tags a subagent's stream events with ``parent_tool_use_id``.
  That text is not the user-facing answer; forwarding it made the main card
  show the Task tool's narration as if the model were answering."""
  messages = [
    FakeStreamEvent(event={"type": "message_start"},
                    parent_tool_use_id="toolu_1"),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta",
                                     "text": "subagent chatter"}},
                    parent_tool_use_id="toolu_1"),
    FakeStreamEvent(event={"type": "message_start"}),
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta", "text": "real"}}),
    FakeAssistantMessage(content=[FakeTextBlock(text="real")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "q", events.append)
  asyncio.run(_run())
  assert [(e.delta, e.reset) for e in events
          if isinstance(e, AnswerDeltaEvent)] == [("real", True)]


def test_control_the_same_delta_without_a_parent_is_forwarded():
  """Permanent discriminator: the SAME text is forwarded when it is not
  tagged as a subagent's — the parent tag, not the content, is the filter."""
  messages = [
    FakeStreamEvent(event={"type": "content_block_delta",
                           "delta": {"type": "text_delta",
                                     "text": "subagent chatter"}}),
    FakeAssistantMessage(content=[FakeTextBlock(text="subagent chatter")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "q", events.append)
  asyncio.run(_run())
  assert [e.delta for e in events
          if isinstance(e, AnswerDeltaEvent)] == ["subagent chatter"]


def test_control_without_stream_events_the_answer_still_arrives_whole():
  """A gateway/adapter that ignores partial messages emits no StreamEvent;
  the turn is unchanged — one complete AnswerEvent and no deltas."""
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="complete answer")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "q", events.append)
  asyncio.run(_run())
  assert [e for e in events if isinstance(e, AnswerDeltaEvent)] == []
  assert [e.text for e in events if isinstance(e, AnswerEvent)] == [
    "complete answer"]


def test_tool_use_turn():
  """A turn with tool use should emit ProgressEvents (first=True then first=False)."""
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(name="Read", input={"file_path": "/a/b.py"})]),
    FakeAssistantMessage(content=[FakeToolUseBlock(name="Edit", input={"file_path": "/a/c.py"})]),
    FakeAssistantMessage(content=[FakeTextBlock(text="Done editing")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "fix bug", events.append)
  asyncio.run(_run())
  tool_events = [e for e in events if isinstance(e, ProgressEvent) and e.kind == "tool"]
  assert len(tool_events) == 2
  assert tool_events[0].first is True
  assert tool_events[1].first is False


def test_every_tool_call_in_one_message_gets_its_own_timeline_line():
  """A batched message must show ALL of its tool calls, not just the last.

  The old code kept a single ``tool_summary`` and overwrote it per block, so a
  Read+Grep+Bash batch rendered as one "Bash: …" line — the reason the live
  card looked like the model only ever ran Bash.
  """
  messages = [
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Read", input={"file_path": "/a/b.py"}, id="t1"),
      FakeToolUseBlock(name="Grep", input={"pattern": "needle"}, id="t2"),
      FakeToolUseBlock(name="Bash",
                       input={"command": "ls", "description": "list"}, id="t3"),
    ]),
    FakeAssistantMessage(content=[FakeTextBlock(text="done")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "q", events.append)
  asyncio.run(_run())
  tools = [e for e in events
           if isinstance(e, ProgressEvent) and e.kind == "tool"]
  assert [e.summary for e in tools] == [
    "Read: b.py", "Grep: needle", "Bash: list"]
  assert [e.first for e in tools] == [True, False, False]


def test_a_message_with_text_and_a_tool_still_records_the_tool():
  """Text in the same message must not swallow the tool line — and the turn
  still counts as ANSWERED (the text keeps ``last_emitted``), so a Result
  right after does not raise IncompleteTurnError."""
  messages = [
    FakeAssistantMessage(content=[
      FakeTextBlock(text="Let me check."),
      FakeToolUseBlock(name="Read", input={"file_path": "/a/b.py"}, id="t1"),
    ]),
    FakeAssistantMessage(content=[FakeTextBlock(text="done")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "q", events.append)
  asyncio.run(_run())
  assert any(isinstance(e, AnswerEvent) and e.text == "Let me check."
             for e in events)
  assert any(isinstance(e, ProgressEvent) and e.kind == "tool"
             and e.summary == "Read: b.py" for e in events)
  assert any(isinstance(e, DoneEvent) for e in events)


def test_control_last_tool_only_hides_the_rest_of_a_batch():
  """Permanent control: the old last-block-only rule emits ONE line for the
  same three-call message — the regression the fix removed."""
  from nemo.cards import tool_use_summary

  messages = [
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Read", input={"file_path": "/a/b.py"}, id="t1"),
      FakeToolUseBlock(name="Grep", input={"pattern": "needle"}, id="t2"),
      FakeToolUseBlock(name="Bash",
                       input={"command": "ls", "description": "list"}, id="t3"),
    ]),
    FakeAssistantMessage(content=[FakeTextBlock(text="done")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch(
           "nemo.claude_turn._message_tool_summaries",
           lambda blocks: (
             [tool_use_summary(blocks[-1].name, blocks[-1].input)]
             if blocks else [])):
      await run_turn(FakeClient(messages), "q", events.append)
  asyncio.run(_run())
  tools = [e for e in events
           if isinstance(e, ProgressEvent) and e.kind == "tool"]
  assert [e.summary for e in tools] == ["Bash: list"]


def test_task_lifecycle():
  """TaskStarted and TaskNotification should emit corresponding events."""
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(name="Agent", input={"description": "search"})]),
    FakeTaskStartedMessage(task_id="task_1"),
    FakeTaskNotificationMessage(task_id="task_1", status="completed"),
    FakeAssistantMessage(content=[FakeTextBlock(text="Task completed")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "search code", events.append)
  asyncio.run(_run())
  assert any(isinstance(e, TaskStartedEvent) and e.task_id == "task_1" for e in events)
  assert any(isinstance(e, TaskDoneEvent) and e.task_id == "task_1" for e in events)


def test_task_started_carries_the_spawning_tool_name():
  """task_type is "local_bash" for a Monitor AND for a promoted Bash call.

  Only ``tool_use_id`` tells them apart, so the event has to resolve it back
  to the tool that spawned the task — the marker card keys off exactly that
  (2026-10-29: a plain git merge turn posted "后台监控已挂上").
  """
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(
      id="tu_mon", name="Monitor",
      input={"command": "until [ -f done ]; do sleep 20; done",
             "timeout_ms": 900000})]),
    FakeTaskStartedMessage(
      task_id="task_mon", task_type="local_bash",
      description="training progress", tool_use_id="tu_mon"),
    FakeAssistantMessage(content=[FakeTextBlock(text="盯着了")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "watch it", events.append)
  asyncio.run(_run())
  started = [e for e in events if isinstance(e, TaskStartedEvent)]
  assert len(started) == 1
  assert started[0].task_id == "task_mon"
  assert started[0].task_type == "local_bash"
  assert started[0].tool_name == "Monitor"
  # The marker card states the cadence, so the raw command + cap ride along.
  assert started[0].command == "until [ -f done ]; do sleep 20; done"
  assert started[0].timeout_ms == 900000


def test_stale_leak_raises_for_reconnect_resume():
  """SDK #788: a stale TaskNotification leaking into the stream must raise
  StaleLeakError (a TransientAPIError) so SDKThread.run_turn_with_reconnect
  recovers via reconnect-with-resume — NOT an in-band drain.
  """
  from nemo.claude_turn import StaleLeakError, TransientAPIError

  assert issubclass(StaleLeakError, TransientAPIError), \
    "StaleLeakError must subclass TransientAPIError so the existing " \
    "reconnect-with-resume path catches it"

  stale_messages = [
    FakeTaskNotificationMessage(task_id="stale_1", status="completed"),
    FakeAssistantMessage(content=[FakeTextBlock(text="answer to a STALE")]),
    FakeResultMessage(total_cost_usd=0.01),
  ]
  sent_prompts: list[str] = []
  events: list = []
  call_count = 0

  class Client:
    async def query(self, prompt):
      sent_prompts.append(prompt)

    async def receive_messages(self):
      nonlocal call_count
      call_count += 1
      for msg in stale_messages:
        yield msg

    async def stop_task(self, task_id):
      pass

  stale = {"stale_1"}

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(Client(), "real prompt", events.append,
                     stale_tasks=stale)

  with pytest.raises(StaleLeakError):
    asyncio.run(_run())

  # Exactly one turn attempted — no in-band drain/retry loop.
  assert call_count == 1
  assert sent_prompts == ["real prompt"]
  # The leaked stale's answer must NOT surface to the user.
  assert not any(isinstance(e, AnswerEvent) for e in events), \
    "stale-contaminated output leaked to on_event"
  # No DoneEvent — turn did not complete; the reconnect layer retries.
  assert not any(isinstance(e, DoneEvent) for e in events)
  # A visible breadcrumb MUST be emitted before the raise so the recovery
  # is not silent.
  from nemo.turn import StaleLeakNoticeEvent
  notices = [e for e in events if isinstance(e, StaleLeakNoticeEvent)]
  assert len(notices) == 1 and notices[0].task_id == "stale_1", \
    f"expected one StaleLeakNoticeEvent for stale_1, got {notices}"
  # All tracked stale ids cleared: they belong to the about-to-be-killed
  # subprocess; the resumed session starts clean.
  assert stale == set(), f"stale_tasks must be cleared on leak, got {stale}"


def _arming_turn_messages():
  return [
    FakeAssistantMessage(content=[FakeToolUseBlock(
      id="tu_mon", name="Monitor",
      input={"command": "while true; do echo tick; sleep 60; done",
             "timeout_ms": 900000})]),
    FakeTaskStartedMessage(
      task_id="task_mon", task_type="local_bash",
      description="watch", tool_use_id="tu_mon"),
    FakeAssistantMessage(content=[FakeTextBlock(text="盯着了")]),
    FakeResultMessage(),
  ]


def test_a_monitor_is_never_promoted_to_stale():
  """A watch is armed to outlive its turn; its id must not trip the #788 guard.

  ``_promote_pending_to_stale`` recorded EVERY still-pending task id, so the
  very notification a watch sends looked like a stale leak: the turn raised
  StaleLeakError, the reconnect killed the CLI subprocess — and the watch
  died with it, mid-conversation (2026-11-06, oc_9540cd47…). A plain
  background command must still be promoted; it keeps the #788 protection.
  """
  from nemo.claude_turn import _promote_pending_to_stale

  pending = {"task_mon", "task_bash"}
  stale: set[str] = set()

  ids = _promote_pending_to_stale(pending, stale, watches={"task_mon"})

  # Every pending id is still reported (callers log it and STOP orphans on an
  # abandoned turn).
  assert ids == ["task_bash", "task_mon"]
  assert stale == {"task_bash"}, "a Monitor id entered stale_tasks"
  assert pending == set()


def test_a_watch_reporting_mid_turn_does_not_kill_the_turn_or_the_watch():
  """End-to-end shape of the same bug, through two real turns."""
  from nemo.turn import DoneEvent, TaskDoneEvent

  stale: set[str] = set()

  async def _arm():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(_arming_turn_messages()), "watch it",
                     lambda _e: None, stale_tasks=stale)

  asyncio.run(_arm())
  assert stale == set(), "the freshly armed watch was stored as stale"

  events: list = []

  async def _fire():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(
        FakeClient([
          FakeTaskNotificationMessage(task_id="task_mon", status="completed"),
          FakeAssistantMessage(content=[FakeTextBlock(text="finished")]),
          FakeResultMessage(),
        ]),
        "next question", events.append, stale_tasks=stale)

  asyncio.run(_fire())

  # The turn answered instead of reconnecting, and the completion still closed
  # the watch's card with its real status.
  assert any(isinstance(e, DoneEvent) for e in events)
  assert any(
    isinstance(e, TaskDoneEvent) and e.task_id == "task_mon"
    and e.status == "completed" for e in events)


def test_control_promoting_a_monitor_makes_its_own_report_fatal():
  """Control: the exclusion IS the fix.

  Restore the pre-fix "promote everything" behaviour and the same watch
  report raises StaleLeakError, i.e. kills the CLI (and every watch).
  """
  from nemo import claude_turn as _ct
  from nemo.claude_turn import StaleLeakError

  def _pre_fix_promote(pending, stale, watches=set()):
    ids = sorted(pending)
    stale.update(ids)
    pending.clear()
    return ids

  stale: set[str] = set()

  async def _arm():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch.object(_ct, "_promote_pending_to_stale",
                           _pre_fix_promote):
      await run_turn(FakeClient(_arming_turn_messages()), "watch it",
                     lambda _e: None, stale_tasks=stale)

  asyncio.run(_arm())
  assert stale == {"task_mon"}

  async def _fire():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(
        FakeClient([
          FakeTaskNotificationMessage(task_id="task_mon", status="completed"),
          FakeResultMessage(),
        ]),
        "next question", lambda _e: None, stale_tasks=stale)

  with pytest.raises(StaleLeakError):
    asyncio.run(_fire())


def test_stale_leak_detected_after_some_clean_output():
  """The leak guard fires wherever the stale appears — even after some
  legitimate output — still raising StaleLeakError and stopping the turn.
  """
  from nemo.claude_turn import StaleLeakError
  from nemo.turn import StaleLeakNoticeEvent

  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="partial work")]),
    FakeTaskNotificationMessage(task_id="ghost", status="completed"),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []
  stale = {"ghost"}

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append,
                     stale_tasks=stale)

  with pytest.raises(StaleLeakError):
    asyncio.run(_run())
  assert stale == set()
  notices = [e for e in events if isinstance(e, StaleLeakNoticeEvent)]
  assert len(notices) == 1 and notices[0].task_id == "ghost"


def test_stop_task_circuit_breaker_on_control_timeout():
  """First 'Control request timeout' from stop_task disables subsequent calls.

  When the SDK's control channel wedges, stop_task returns this error on
  every pending id. After the first occurrence we should short-circuit all
  further stop_task invocations within the same run_turn orchestration.
  """
  # The turn must be ABANDONED for the task reaper to run at all: a turn
  # that completes leaves its background tasks running on purpose (see
  # test_completed_turn_leaves_background_tasks_running). So this fixture
  # ends on a transient API error, which reaps the three pending tasks.
  from nemo.claude_turn import TransientAPIError
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(name="Agent", input={"description": "x"})]),
    FakeTaskStartedMessage(task_id="t1"),
    FakeTaskStartedMessage(task_id="t2"),
    FakeTaskStartedMessage(task_id="t3"),
    FakeAssistantMessage(content=[FakeTextBlock(
      text="API Error: Unable to connect to API (ECONNRESET)")]),
    FakeResultMessage(total_cost_usd=0.01),
  ]
  stop_calls: list[str] = []

  class TimingOutClient:
    async def query(self, prompt):
      pass

    async def receive_messages(self):
      for msg in messages:
        yield msg

    async def stop_task(self, task_id):
      stop_calls.append(task_id)
      raise RuntimeError("Control request timeout: stop_task")

  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      with pytest.raises(TransientAPIError):
        await run_turn(TimingOutClient(), "real", events.append)

  asyncio.run(_run())
  # First stop_task failure trips the breaker — further ids are skipped.
  # (pending_tasks is a set so iteration order is not guaranteed; we only
  # care that exactly one stop_task was attempted.)
  assert len(stop_calls) == 1, \
    f"expected only first stop_task to be attempted, got {stop_calls}"
  assert stop_calls[0] in {"t1", "t2", "t3"}


def test_completed_turn_leaves_background_tasks_running():
  """A background task armed by a turn that COMPLETES must survive it.

  Regression (2026-09-28): the turn-end reap called ``stop_task`` on every
  still-pending task. The CLI reports the reaping itself back as
  ``status=stopped`` — and that was the ONLY notification the between-turn
  idle drainer could ever surface. So a Monitor the model armed to report
  back on a long job was killed seconds after it started, and "跑完我会主动
  汇报" had nothing that could fire.

  Surviving is what makes the notification path work: the drainer
  (``SDKThread._idle_drain_loop``) reads the completion while idle and the
  host turns it into a real follow-up turn.

  Note the ids ARE still promoted to stale — that half is the SDK #788
  guard (a late notification must not contaminate a later turn's context,
  see test_clean_real_turn_preserves_freshly_promoted_stales) and is
  independent of killing the task. Known-stale must not be read as dead:
  only a FAILED turn's orphans are stopped.
  """
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(
      name="Monitor", input={"description": "watch the batch"})]),
    FakeTaskStartedMessage(task_id="mon_1"),
    FakeAssistantMessage(content=[FakeTextBlock(text="Monitor 已挂上")]),
    FakeResultMessage(total_cost_usd=0.01),
  ]
  stop_calls: list[str] = []

  class RecordingClient:
    async def query(self, prompt):
      pass

    async def receive_messages(self):
      for msg in messages:
        yield msg

    async def stop_task(self, task_id):
      stop_calls.append(task_id)

  events: list = []
  stale: set[str] = set()

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(RecordingClient(), "real", events.append,
                     stale_tasks=stale)

  asyncio.run(_run())
  assert any(isinstance(e, DoneEvent) for e in events), \
    f"fixture must produce a completed turn, got {events}"
  assert stop_calls == [], (
    "a completed turn must NOT stop the background tasks it armed — the "
    f"idle drainer needs them alive to report their completion; got "
    f"{stop_calls}")
  assert stale == {"mon_1"}, (
    "a completed turn's tasks must still be promoted to stale so a late "
    f"notification cannot contaminate a later turn; got {stale}")


def test_control_abandoned_turn_still_reaps_tasks():
  """Control for test_completed_turn_leaves_background_tasks_running.

  Same client, same ids, same fixture — one difference: the turn is
  ABANDONED (transient API error) rather than completed. The reaper must
  still run there, so ``stop_task`` IS called and the ids DO land in
  ``stale_tasks``.

  That is exactly what the test above asserts the absence of, which is what
  makes its assertions discriminating rather than a description of an empty
  fixture. If reaping were ever restored to the completion path, the test
  above fails — this control is how we know it would notice.
  """
  from nemo.claude_turn import TransientAPIError
  messages = [
    FakeTaskStartedMessage(task_id="mon_1"),
    FakeAssistantMessage(content=[FakeTextBlock(
      text="API Error: Unable to connect to API (ECONNRESET)")]),
    FakeResultMessage(total_cost_usd=0.01),
  ]
  stop_calls: list[str] = []

  class RecordingClient:
    async def query(self, prompt):
      pass

    async def receive_messages(self):
      for msg in messages:
        yield msg

    async def stop_task(self, task_id):
      stop_calls.append(task_id)

  stale: set[str] = set()

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      with pytest.raises(TransientAPIError):
        await run_turn(RecordingClient(), "real", [].append,
                       stale_tasks=stale)

  asyncio.run(_run())
  assert stop_calls == ["mon_1"], (
    "an abandoned turn's tasks are orphans and must be stopped, got "
    f"{stop_calls}")
  assert stale == {"mon_1"}, (
    f"an abandoned turn's tasks must be marked stale, got {stale}")


def _stop_task_call_sites(src: str) -> list[str]:
  """``"<enclosing function>:<lineno>"`` for every ``.stop_task(...)`` call."""
  sites: list[str] = []

  def walk(node: ast.AST, fn: str) -> None:
    for child in ast.iter_child_nodes(node):
      name = child.name if isinstance(
        child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
      if (isinstance(child, ast.Call)
          and isinstance(child.func, ast.Attribute)
          and child.func.attr == "stop_task"):
        sites.append(f"{name}:{child.lineno}")
      walk(child, name)

  walk(ast.parse(src), "<module>")
  return sites


def test_stop_task_has_exactly_one_call_site():
  """Stopping a background task is ONE policy point: ``_stop_tasks``.

  That function is called only from the abandoned-turn paths, and this guard
  is what keeps it that way. The 2026-09-28 regression was an inline
  ``client.stop_task(tid)`` on the *completion* path: the turn succeeds, the
  task dies, and the CLI reports the reaping itself as ``status=stopped`` ~1s
  later. The idle drainer then has nothing to surface, so a model that said
  "跑完我会主动汇报" can never be woken. The behaviour tests above pin the
  outcome; this pins the shape, so the reap cannot be reintroduced somewhere
  the outcome tests do not look.
  """
  sites = _stop_task_call_sites(CLAUDE_TURN_PATH.read_text())
  assert [s.split(":")[0] for s in sites] == ["_stop_tasks"], (
    f"client.stop_task reachable from {sites} in {CLAUDE_TURN_PATH.name} — "
    "route every stop through _stop_tasks(), which must stay callable ONLY "
    "from the abandoned-turn paths; an inline stop on the COMPLETED path "
    "kills the very task the idle drainer needs alive to report")


def test_control_stop_task_guard_flags_an_inline_reap():
  """Control for test_stop_task_has_exactly_one_call_site.

  Feeds the extractor a source with the old inline reap. A guard that cannot
  see the exact shape it forbids reports "clean" forever.
  """
  src = (
    "async def _single_turn(client):\n"
    "  for tid in list(pending):\n"
    "    await client.stop_task(tid)\n"
  )
  assert _stop_task_call_sites(src) == ["_single_turn:3"], (
    "the guard must flag an inline stop_task on a turn path")


def test_transient_api_error_in_assistant_message_raises_and_suppresses():
  """CLI-surfaced 'API Error:' text must not reach the user as an answer.

  It should instead raise TransientAPIError from _single_turn so
  SDKThread.run_turn_with_reconnect can reconnect and retry.
  """
  from nemo.claude_turn import TransientAPIError
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(
      text="API Error: Unable to connect to API (ECONNRESET)")]),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "hello", events.append)

  with pytest.raises(TransientAPIError):
    asyncio.run(_run())
  # The error text must NOT have been emitted to the user.
  assert not any(
    isinstance(e, AnswerEvent) and "API Error" in e.text
    for e in events
  ), "CLI error message leaked to user as AnswerEvent"


def test_non_retryable_402_api_error_raises_and_suppresses():
  """402/billing failures are provider/account state, not transient network."""
  from nemo.claude_turn import NonRetryableAPIError
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(
      text=(
        'API Error: 402 {"error":{"message":"Insufficient Balance",'
        '"type":"unknown_error"}}'
      ))]),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hello", events.append)

  with pytest.raises(NonRetryableAPIError):
    asyncio.run(_run())
  assert not any(
    isinstance(e, AnswerEvent) and "Insufficient Balance" in e.text
    for e in events
  ), "non-retryable API error leaked to user as AnswerEvent"
  assert any(
    isinstance(e, ErrorEvent) and "Insufficient Balance" in e.message
    for e in events
  )


def test_prefill_memory_guard_error_raises_dedicated_error_and_consumes_result():
  """oMLX's prefill memory guard 400 must surface as PrefillMemoryGuardError
  (so the adapter can compact once and retry), not leak as answer text, and
  the rejected Result must be consumed so a same-client re-query is safe."""
  from nemo.claude_turn import PrefillMemoryGuardError
  guard_text = (
    "API Error: 400 oMLX prefill memory guard rejected this prompt: "
    "Prefill would require ~70.85 GB peak (current 67.75 GB + KV+SDPA "
    "3.10 GB) but the prefill limit is 69.17 GB"
  )
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text=guard_text)]),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []
  ledger = ResultLedger()

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hello", events.append, ledger=ledger)

  with pytest.raises(PrefillMemoryGuardError):
    asyncio.run(_run())
  assert ledger.settled, (
    "the rejected Result was read off the stream; leaving the ledger owing "
    "would make the compact/retry query hang or drain for a phantom Result")
  assert not any(
    isinstance(e, AnswerEvent) and "prefill memory guard" in e.text
    for e in events
  ), "prefill guard error leaked to user as AnswerEvent"


def test_prefill_memory_guard_error_via_result_is_error_flag():
  from nemo.claude_turn import PrefillMemoryGuardError
  messages = [
    FakeResultMessage(
      total_cost_usd=0.0,
      is_error=True,
      result=(
        "API Error: 400 oMLX prefill memory guard rejected this prompt: "
        "Prefill would require ~70 GB peak"
      ),
    ),
  ]

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", lambda _e: None)

  with pytest.raises(PrefillMemoryGuardError):
    asyncio.run(_run())


def test_control_without_the_prefill_guard_detector_it_reads_as_transient():
  """Without the dedicated detector the same 400 falls through to the
  generic 'API Error:' transient path (reconnect-and-retry the same prompt)."""
  from nemo.claude_turn import PrefillMemoryGuardError, TransientAPIError
  guard_text = (
    "API Error: 400 oMLX prefill memory guard rejected this prompt: "
    "Prefill would require ~70.85 GB peak"
  )

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn._looks_like_prefill_memory_guard_error",
                    return_value=False):
      await run_turn(
        FakeClient([
          FakeAssistantMessage(content=[FakeTextBlock(text=guard_text)]),
          FakeResultMessage(total_cost_usd=0.0),
        ]),
        "hello", lambda _e: None)

  with pytest.raises(TransientAPIError) as excinfo:
    asyncio.run(_run())
  assert not isinstance(excinfo.value, PrefillMemoryGuardError)


def test_transient_api_error_via_result_is_error_flag():
  """ResultMessage.is_error + transient-signal body → TransientAPIError."""
  from nemo.claude_turn import TransientAPIError
  messages = [
    FakeResultMessage(
      total_cost_usd=0.0,
      is_error=True,
      result="Request failed: socket hang up",
    ),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)

  with pytest.raises(TransientAPIError):
    asyncio.run(_run())


def test_transient_api_error_detector_no_false_positive_on_user_topic():
  """User asking 'what is ECONNRESET?' gets a normal answer — no reconnect.

  Real model replies never START with 'API Error:' and is_error is False,
  so strict prefix matching must let this through as a regular AnswerEvent.
  """
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(
      text=(
        "ECONNRESET is a TCP error code meaning the remote peer forcibly "
        "closed the connection (RST packet). You'll see it when the server "
        "crashed, a firewall killed the connection, or a load balancer "
        "dropped the socket. It's distinct from ETIMEDOUT (no response) "
        "and EAI_AGAIN (DNS retry)."
      ))]),
    FakeResultMessage(total_cost_usd=0.02, is_error=False),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "what is ECONNRESET?",
                     events.append)

  asyncio.run(_run())
  answers = [e.text for e in events if isinstance(e, AnswerEvent)]
  assert len(answers) == 1, f"expected one AnswerEvent, got {answers!r}"
  assert "ECONNRESET" in answers[0]


def test_leaked_tool_call_markup_is_flagged_not_shown_as_answer():
  """Opus glitch: the model emits a tool call as PLAIN TEXT — the tool never
  runs and the bare `<invoke …>` markup would otherwise render as a bogus
  "Done ✓" answer. The guard must wrap it in an anomaly notice instead.

  Reproduces the exact observed leak (chat oc_fac92663… session e51a4341):
  the final message of a simulator-driving turn was `court\\n<invoke
  name="Read">…</invoke>`, so the screenshot was never read.
  """
  leaked = (
    'court\n<invoke name="Read">\n'
    '<parameter name="file_path">/tmp/vf_agent.png</parameter>\n</invoke>'
  )
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text=leaked)]),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "怎么样了", events.append)

  asyncio.run(_run())
  answers = [e for e in events if isinstance(e, AnswerEvent)]
  assert len(answers) == 1
  body = answers[0].text
  # Must NOT be presented verbatim as if it were a real answer.
  assert body != leaked
  # The anomaly notice (with the warning marker) must be present, and the raw
  # markup preserved for debugging — fenced so the channel renders it literally.
  assert "⚠️" in body and "未完成" in body
  assert "```" in body and leaked in body
  # The turn still completes (we don't crash or reconnect — it's a model glitch,
  # not a transport failure).
  assert any(isinstance(e, DoneEvent) for e in events)


def test_leaked_tool_call_guard_no_false_positive_on_fenced_explanation():
  """A model legitimately *explaining* the tool-call format inside a code
  fence must pass through untouched — the guard only fires on bare leaks."""
  explanation = (
    "To call a tool you emit a structured block like this:\n\n"
    '```\n<invoke name="Read">\n'
    '<parameter name="file_path">/x.py</parameter>\n</invoke>\n```\n\n'
    "The SDK parses that into a tool_use block."
  )
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text=explanation)]),
    FakeResultMessage(total_cost_usd=0.0),
  ]
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "how do tool calls work?",
                     events.append)

  asyncio.run(_run())
  answers = [e for e in events if isinstance(e, AnswerEvent)]
  assert len(answers) == 1
  assert answers[0].text == explanation  # untouched
  assert "⚠️" not in answers[0].text


def test_leaked_tool_call_guard_ignores_incomplete_fragment():
  """Prose that merely names `<invoke` without a closing `</invoke>` is not a
  balanced invocation and must not trip the guard."""
  from nemo.claude_turn import _looks_like_leaked_tool_call
  assert not _looks_like_leaked_tool_call(
    "The <invoke name= opener starts an Anthropic tool call.")
  assert not _looks_like_leaked_tool_call("just a normal answer")
  # Bare, balanced, un-fenced markup IS a leak.
  assert _looks_like_leaked_tool_call(
    '<invoke name="ui_tap"><parameter name="x">1</parameter></invoke>')


def test_clean_real_turn_preserves_freshly_promoted_stales():
  """Regression: pending_tasks promoted to stale at ResultMessage must
  survive the "clean real turn" drop path.

  Previous behavior: after a clean real turn, ALL stale_tasks were cleared
  under the assumption that nothing surfaced means nothing will. But the
  ResultMessage handler had just promoted N still-pending tasks into
  stale_tasks seconds earlier — those legitimate future-stale ids got
  wiped, so the next turn saw unexpected TaskNotificationMessages that
  weren't in stale_tasks and leaked as TaskDoneEvents / contaminated the
  model context.
  """
  # Turn 1: two background tasks start but never complete before
  # ResultMessage. Neither id was in stale_tasks at turn start.
  messages = [
    FakeTaskStartedMessage(task_id="fresh_x"),
    FakeTaskStartedMessage(task_id="fresh_y"),
    FakeAssistantMessage(content=[FakeTextBlock(text="kicking off tasks")]),
    FakeResultMessage(total_cost_usd=0.1),
  ]
  events: list = []
  stale: set[str] = set()

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "do stuff",
                     events.append, stale_tasks=stale)

  asyncio.run(_run())

  # Both freshly promoted ids must remain in stale_tasks for the NEXT turn
  # to recognise late TaskNotifications as stale.
  assert stale == {"fresh_x", "fresh_y"}, \
    f"freshly promoted stales were wrongly dropped: {stale}"


def test_progress_timeout_fires_on_systemmessage_storm(monkeypatch):
  """SDK emitting SystemMessages indefinitely must not keep a dead turn alive.

  Observed in production: claude CLI enters a rate-limit retry loop that
  emits a SystemMessage every ~1 min. Each SystemMessage used to reset
  HEARTBEAT_TIMEOUT, so the turn was never declared stuck. Progress-only
  timeout should trigger after PROGRESS_TIMEOUT seconds regardless.
  """
  from nemo import claude_turn as turn_module

  # Shrink both timeouts so the test runs fast.
  monkeypatch.setattr(turn_module, "PROGRESS_TIMEOUT", 0.5)
  monkeypatch.setattr(turn_module, "HEARTBEAT_TIMEOUT", 5)

  # A fake "SystemMessage" class (outside our claude_agent_sdk imports) whose
  # class name matches the non-progress set.
  @dataclass
  class SystemMessage:
    subtype: str = "rate_limit"

  # Yield SystemMessages forever (simulating rate-limit retry loop).
  # The progress timeout should fire first and break out.
  async def forever_system():
    while True:
      await asyncio.sleep(0.2)
      yield SystemMessage()

  class StormClient:
    async def query(self, prompt):
      pass

    def receive_messages(self):
      return forever_system()

    async def stop_task(self, task_id):
      pass

  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(StormClient(), "hello", events.append)

  with pytest.raises(TimeoutError):
    asyncio.run(_run())

  # The user should see an ErrorEvent documenting the stuck turn.
  assert any(isinstance(e, ErrorEvent) for e in events), \
    "progress-timeout abort must surface as ErrorEvent"


def test_watchdog_defers_while_prompt_awaits_user(monkeypatch):
  """A pending AskUserQuestion/permission prompt must not trip the watchdog.

  Regression: while an interactive prompt is awaiting the user, the SDK is
  blocked inside its can_use_tool callback and emits no messages. That
  silence used to exhaust PROGRESS_TIMEOUT and force a reconnect, which tore
  down the in-flight question and re-asked it — discarding whatever the user
  had already selected (observed: a multi-select that "took three tries").
  With ``is_paused`` reporting True the watchdog stands down, and the turn
  completes normally once the user answers and the message stream resumes.
  """
  from nemo import claude_turn as turn_module

  # Shrink so the silent (paused) stretch spans several watchdog ticks fast.
  monkeypatch.setattr(turn_module, "PROGRESS_TIMEOUT", 0.3)
  monkeypatch.setattr(turn_module, "HEARTBEAT_TIMEOUT", 5)

  paused = {"v": True}

  # Stay silent well past PROGRESS_TIMEOUT (simulating the SDK blocked in
  # can_use_tool), then "the user answers": clear the pause and yield a real
  # output + result. (The output keeps the turn non-empty; this test is about
  # the watchdog deferral, not empty responses.)
  async def blocked_then_answer():
    await asyncio.sleep(1.0)
    paused["v"] = False
    yield FakeAssistantMessage(content=[FakeTextBlock(text="Here you go")])
    yield FakeResultMessage(total_cost_usd=0.05)

  gen = blocked_then_answer()

  class PausedClient:
    async def query(self, prompt):
      pass

    def receive_messages(self):
      return gen

    async def stop_task(self, task_id):
      pass

  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      return await run_turn(
        PausedClient(), "ask the user", events.append,
        is_paused=lambda: paused["v"])

  cost, _usage = asyncio.run(_run())

  # No TimeoutError raised, the answer was consumed, and the turn finished.
  assert cost == 0.05
  assert any(isinstance(e, DoneEvent) for e in events)
  assert not any(isinstance(e, ErrorEvent) for e in events), \
    "watchdog must not fire while a prompt is awaiting the user"


def test_watchdog_still_fires_when_not_paused(monkeypatch):
  """Sanity: the same silent stall WITHOUT a pending prompt still times out.

  Guards against is_paused accidentally disabling the watchdog for genuine
  hangs — only an actually-pending prompt (is_paused True) should defer it.
  """
  from nemo import claude_turn as turn_module

  monkeypatch.setattr(turn_module, "PROGRESS_TIMEOUT", 0.3)
  monkeypatch.setattr(turn_module, "HEARTBEAT_TIMEOUT", 5)

  async def never_answers():
    await asyncio.sleep(5.0)
    yield FakeResultMessage()

  gen = never_answers()

  class HungClient:
    async def query(self, prompt):
      pass

    def receive_messages(self):
      return gen

    async def stop_task(self, task_id):
      pass

  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      # is_paused present but always False — a real hang, not a prompt.
      await run_turn(
        HungClient(), "do work", events.append, is_paused=lambda: False)

  with pytest.raises(TimeoutError):
    asyncio.run(_run())
  assert any(isinstance(e, ErrorEvent) for e in events)


def test_reset_clears_stale_tasks_on_claude_adapter():
  """ClaudeCodingAgent.reset() must clear self._stale_tasks.

  Task ids from a dead SDK session will never produce notifications on a
  fresh session, so keeping them would risk a spurious StaleLeakError
  after every reconnect.
  """
  from nemo.claude_agent import ClaudeCodingAgent

  # Build a minimal adapter without touching the real SDK.
  adapter = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  adapter._stale_tasks = {"ghost_1", "ghost_2"}
  # reset() also forgets the live Monitors — the old CLI's children die with it.
  adapter._live_monitors = {"bmon1"}
  adapter._idle_sink = None
  adapter._on_idle_event = None  # reset() re-arms the idle drain with it

  # Patch the parts reset() touches so we don't actually spawn a CLI.
  adapter._sdk = mock.AsyncMock()
  adapter._sdk.reconnect = mock.AsyncMock()
  adapter._sdk.start_idle_drain = mock.Mock()
  adapter._build_options = mock.Mock(return_value=object())

  async def _run():
    await adapter.reset("/tmp", "claude-opus-4-6")

  asyncio.run(_run())
  assert adapter._stale_tasks == set(), \
    "reset() must clear _stale_tasks since old session ids are dead"
  assert adapter._live_monitors == set(), \
    "reset() must clear _live_monitors — the reconnect killed those Monitors"


def test_empty_turn_raises_empty_response_error():
  """A turn that completes (ResultMessage) with no real output must NOT be
  finalized as a misleading empty Done card — it raises EmptyResponseError so
  the reconnect layer retries once and the host surfaces an explicit
  empty-response error card (observed: empty Done card from the CLI's
  "No response requested." placeholder).
  """
  from nemo.claude_turn import EmptyResponseError

  messages = [FakeResultMessage(total_cost_usd=0.0, usage={})]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "", events.append)
  with pytest.raises(EmptyResponseError):
    asyncio.run(_run())
  # The turn must never emit a DoneEvent for an empty completion.
  assert not any(isinstance(e, DoneEvent) for e in events)


def test_empty_placeholder_text_is_not_an_answer():
  """The CLI's "No response requested." placeholder as an AssistantMessage
  text must be ignored (not emitted as an AnswerEvent, not marked as the
  answer) so the turn is treated as empty and raises EmptyResponseError.
  """
  from nemo.claude_turn import EmptyResponseError

  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="No response requested.")]),
    FakeResultMessage(total_cost_usd=0.0, usage={}),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "", events.append)
  with pytest.raises(EmptyResponseError):
    asyncio.run(_run())
  assert not any(isinstance(e, AnswerEvent) for e in events), \
    "the empty-response placeholder must not be surfaced as an answer"


def test_task_progress_event():
  """TaskProgressMessage should emit ProgressEvent when working."""
  messages = [
    FakeAssistantMessage(content=[FakeToolUseBlock(name="Bash", input={"command": "ls"})]),
    FakeTaskProgressMessage(description="Searching files..."),
    FakeAssistantMessage(content=[FakeTextBlock(text="Searching...")]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "test", events.append)
  asyncio.run(_run())
  progress = [e for e in events if isinstance(e, ProgressEvent) and e.kind == "tool"]
  assert any(e.summary == "Searching files..." for e in progress)


def test_mixed_text_and_tool():
  """Message with both text and tool blocks."""
  messages = [
    FakeAssistantMessage(content=[
      FakeTextBlock(text="Let me check"),
      FakeToolUseBlock(name="Read", input={"file_path": "/x.py"}),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "test", events.append)
  asyncio.run(_run())
  # Text takes priority when present
  answer_events = [e for e in events if isinstance(e, AnswerEvent)]
  assert len(answer_events) == 1
  assert answer_events[0].text == "Let me check"


def test_thinking_only_end_raises_incomplete_turn_error():
  """A turn that COMPLETES (ResultMessage) but whose last emitted event is a
  thinking-only tail — the model's final text answer never arrived (its
  generation was cut off mid-stream, e.g. stop_reason=None on a proxied
  model). This is the "stops halfway" bug: the old trailing-thinking
  compensation posted the mid-work thinking fragment as a fake Done ✓ card.
  It must raise IncompleteTurnError so the reconnect layer retries the same
  prompt and the model continues the job.
  """
  from nemo.claude_turn import IncompleteTurnError

  messages = [
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="Let me analyze this"),
      FakeToolUseBlock(name="Read", input={"file_path": "/a.py"}),
    ]),
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="Now let me look at how clicks are handled, "
                                 "the CSS, and the server..."),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "fix bug", events.append)
  with pytest.raises(IncompleteTurnError):
    asyncio.run(_run())
  # Never a fake Done ✓ for an incomplete turn.
  assert not any(isinstance(e, DoneEvent) for e in events)
  assert not any(isinstance(e, AnswerEvent) for e in events)


def test_a_tool_only_message_after_an_answer_still_marks_the_turn_incomplete():
  """The cut-off judgement belongs to the MESSAGE, not the running state.

  A tool-only assistant message means the model is waiting for a tool result.
  A Result arriving right after it is a truncated turn. Keying the guard on
  the running ``last_emitted`` let an EARLIER message's answer win, so this
  turn finalized as a successful Done card whose body was "The result is 42"
  while the tool call was still in flight (code review, 2026-12-13).
  """
  from nemo.claude_turn import IncompleteTurnError

  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make && ./run"}),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "go", events.append)
  with pytest.raises(IncompleteTurnError):
    asyncio.run(_run())
  # The answer DID stream this turn — it just is not the whole story.
  assert _answers(events) == ["The result is 42"]
  assert not any(isinstance(e, DoneEvent) for e in events)


def test_control_an_earlier_answer_hides_a_cut_off_tool_call():
  """Permanent control: under the OLD rule the guard read the running state,
  which for these messages is "answer" (the first message set it), so the
  tool-only tail was never marked and the truncated turn finalized as Done.
  Expressing that rule here is just "never mark".
  """
  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make && ./run"}),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch(
           "nemo.claude_turn._should_mark_incomplete",
           lambda blocks, text: False):
      await run_turn(FakeClient(messages), "go", events.append)
  asyncio.run(_run())
  assert any(isinstance(e, DoneEvent) for e in events)


def test_a_tool_call_plus_the_empty_placeholder_is_still_a_cut_off():
  """The CLI's "No response requested." placeholder is not an answer.

  The text branch already recognises it and emits nothing, so a message that
  carried a tool call plus that placeholder must still count as tool-only —
  otherwise the turn finalized with the earlier answer while the tool's
  result never reached the model (code review, 2026-12-13).
  """
  from nemo.claude_turn import IncompleteTurnError

  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make && ./run"}),
      FakeTextBlock(text="No response requested."),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "go", events.append)
  with pytest.raises(IncompleteTurnError):
    asyncio.run(_run())
  assert _answers(events) == ["The result is 42"]
  assert not any(isinstance(e, DoneEvent) for e in events)


def test_a_whitespace_placeholder_is_not_an_answer():
  """Whitespace-only text is the same "model produced nothing" state.

  The text branch skips it, so a message carrying a tool call plus blank
  text must still count as tool-only — otherwise the cut-off turn finalized
  as a Done card with a blank body (code review, 2026-12-13).
  """
  from nemo.claude_turn import IncompleteTurnError, _is_empty_response_text

  assert _is_empty_response_text("   ")
  assert _is_empty_response_text("\n\t")
  assert not _is_empty_response_text("done")

  messages = [
    FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make"}),
      FakeTextBlock(text="\n  "),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "go", events.append)
  with pytest.raises(IncompleteTurnError):
    asyncio.run(_run())
  assert not any(isinstance(e, DoneEvent) for e in events)


def test_a_text_less_tail_waits_out_the_late_text_window():
  """Every text-less tail gets the bounded late-text wait — tool-only too.

  A review once suggested skipping the wait for a tool-only tail ("the model
  is blocked on a tool result"). But the drain's incident covers thinking
  AND tool tails: its final text block can land after the Result, and the
  retry re-queries the SAME stream — claiming that text as the retry's
  answer is the permanent +1-turn lag. A cut-off turn paying the timeout
  before its retry is the cheap side (code review, 2026-12-13).
  """
  from nemo.claude_turn import IncompleteTurnError

  client = _NoSteerQueueClient()
  events: list = []

  async def _run():
    client.feed(
      FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
      FakeAssistantMessage(content=[
        FakeToolUseBlock(name="Bash", input={"command": "make"}),
      ]),
      FakeResultMessage(total_cost_usd=0.01),
    )
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.INCOMPLETE_DRAIN_TIMEOUT", 0.5):
      return await run_turn(client, "go", events.append)

  started = time.monotonic()
  with pytest.raises(IncompleteTurnError):
    asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert time.monotonic() - started >= 0.4


def test_control_without_the_arming_predicate_the_turn_gives_up_at_once():
  """Permanent control for the wait above: it is the arming predicate that
  buys the late text its window. Disarm it and the same cut-off turn raises
  immediately — which on a real stream would let the retry race a text that
  is still arriving (the +1-turn lag)."""
  from nemo.claude_turn import IncompleteTurnError

  client = _NoSteerQueueClient()
  events: list = []

  async def _run():
    client.feed(
      FakeAssistantMessage(content=[FakeTextBlock(text="The result is 42")]),
      FakeAssistantMessage(content=[
        FakeToolUseBlock(name="Bash", input={"command": "make"}),
      ]),
      FakeResultMessage(total_cost_usd=0.01),
    )
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.INCOMPLETE_DRAIN_TIMEOUT", 0.5), \
         mock.patch(
           "nemo.claude_turn._should_arm_incomplete_drain",
           lambda last: False):
      return await run_turn(client, "go", events.append)

  started = time.monotonic()
  with pytest.raises(IncompleteTurnError):
    asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert time.monotonic() - started < 0.2


def test_an_interrupted_turn_keeps_its_answer_over_older_thinking():
  """Trailing-thinking compensation must not win over a real answer.

  Turn: thinking + answer, then a tool-only message, then the user stops the
  turn. The tool-only tail leaves ``last_emitted == "progress"``, but this
  turn DID answer — surfacing the older thinking block as the answer would
  demote "The result is 42" into the Thinking panel (code review,
  2026-12-13).
  """
  messages = [
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="plan: inspect then run"),
      FakeTextBlock(text="The result is 42"),
    ]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make"}),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "go", events.append,
                     interrupted=lambda: True)
  asyncio.run(_run())
  assert _answers(events) == ["The result is 42"]
  assert any(isinstance(e, DoneEvent) for e in events)


def test_a_conclusion_thought_after_the_answer_is_still_shown():
  """Compensation keys on ORDER, not on "did the turn ever answer".

  Narration ("Let me check the file") followed by a tool call, then the
  model's concluding thinking and a stop: the conclusion is NEWER than the
  narration, so it belongs on the Done card. Suppressing compensation for
  any answered turn would leave the stale narration as the answer (code
  review, 2026-12-13).
  """
  messages = [
    FakeAssistantMessage(content=[
      FakeTextBlock(text="Let me check the file"),
      FakeToolUseBlock(name="Read", input={"file_path": "/a.py"}),
    ]),
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="the fix is the index out of range"),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "go", events.append,
                     interrupted=lambda: True)
  asyncio.run(_run())
  assert _answers(events) == [
    "Let me check the file", "the fix is the index out of range"]


def test_control_a_mere_answered_turn_flag_hides_the_conclusion():
  """Permanent control: the "compensate only if nothing ever answered" rule
  (the shape of the previous fix) loses the conclusion and keeps the stale
  narration."""
  messages = [
    FakeAssistantMessage(content=[
      FakeTextBlock(text="Let me check the file"),
      FakeToolUseBlock(name="Read", input={"file_path": "/a.py"}),
    ]),
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="the fix is the index out of range"),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch(
           "nemo.claude_turn._should_compensate_trailing_thinking",
           lambda r: (r.last_emitted == "progress" and bool(r.last_thinking)
                      and not r.thinking_after_answer)):
      await run_turn(FakeClient(messages), "go", events.append,
                     interrupted=lambda: True)
  asyncio.run(_run())
  assert _answers(events) == ["Let me check the file"]


def test_control_compensation_would_override_a_real_answer():
  """Permanent control: with only the old ``last_emitted``/``last_thinking``
  condition, the interrupted turn's answer is replaced by the older plan."""
  messages = [
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="plan: inspect then run"),
      FakeTextBlock(text="The result is 42"),
    ]),
    FakeAssistantMessage(content=[
      FakeToolUseBlock(name="Bash", input={"command": "make"}),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch(
           "nemo.claude_turn._should_compensate_trailing_thinking",
           lambda r: r.last_emitted == "progress" and bool(r.last_thinking)):
      await run_turn(FakeClient(messages), "go", events.append,
                     interrupted=lambda: True)
  asyncio.run(_run())
  assert _answers(events) == ["The result is 42", "plan: inspect then run"]


def test_trailing_thinking_compensation_on_user_stop():
  """A thinking-only end caused by a USER stop/esc (interrupted=True) is NOT
  an incomplete-turn error — the user asked for the end. The trailing thinking
  is still surfaced (compensation) and the turn completes cleanly.
  """
  messages = [
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="Let me analyze this"),
      FakeToolUseBlock(name="Read", input={"file_path": "/a.py"}),
    ]),
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="I see the issue, the fix is to change line 42"),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "fix bug", events.append,
                     interrupted=lambda: True)
  asyncio.run(_run())
  answer_events = [e for e in events if isinstance(e, AnswerEvent)]
  assert len(answer_events) == 1
  assert answer_events[0].text == "I see the issue, the fix is to change line 42"
  assert any(isinstance(e, DoneEvent) for e in events)


def test_rate_limit_event_emits_notice():
  """SDK's RateLimitEvent (matched by class name in non-progress branch) must
  surface as a RateLimitNoticeEvent carrying the upstream status fields."""

  @dataclass
  class FakeRateLimitInfo:
    status: str
    rate_limit_type: str = ""
    resets_at: int | None = None
    utilization: float | None = None

  @dataclass
  class RateLimitEvent:
    rate_limit_info: FakeRateLimitInfo

  messages = [
    RateLimitEvent(rate_limit_info=FakeRateLimitInfo(
      status="rejected",
      rate_limit_type="five_hour",
      resets_at=1_700_000_000,
      utilization=0.97,
    )),
    FakeAssistantMessage(content=[FakeTextBlock(text="back to work")]),
    FakeResultMessage(),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)
  asyncio.run(_run())

  notices = [e for e in events if isinstance(e, RateLimitNoticeEvent)]
  assert len(notices) == 1
  n = notices[0]
  assert n.status == "rejected"
  assert n.rate_limit_type == "five_hour"
  assert n.resets_at == 1_700_000_000
  assert abs((n.utilization or 0.0) - 0.97) < 1e-9


def test_compact_boundary_emits_notice():
  """SystemMessage(subtype="compact_boundary") must surface as
  CompactNoticeEvent with the metadata fields extracted from data."""

  @dataclass
  class SystemMessage:
    subtype: str
    data: dict

  messages = [
    SystemMessage(
      subtype="compact_boundary",
      data={
        "type": "system",
        "subtype": "compact_boundary",
        "compact_metadata": {
          "trigger": "auto",
          "pre_tokens": 45_000,
          "post_tokens": 8_200,
          "duration_ms": 12_345,
        },
      },
    ),
    FakeAssistantMessage(content=[FakeTextBlock(text="back to work")]),
    FakeResultMessage(),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)
  asyncio.run(_run())

  notices = [e for e in events if isinstance(e, CompactNoticeEvent)]
  assert len(notices) == 1
  n = notices[0]
  assert n.trigger == "auto"
  assert n.pre_tokens == 45_000
  assert n.post_tokens == 8_200
  assert n.duration_ms == 12_345
  # Compaction is real work — the downstream AssistantMessage should still
  # produce its AnswerEvent (i.e. compact_boundary doesn't short-circuit
  # the rest of the turn).
  assert any(isinstance(e, AnswerEvent) and e.text == "back to work"
             for e in events)


def test_compact_boundary_with_partial_metadata():
  """A compact_boundary with only the required fields (no post_tokens / no
  duration) must still emit a notice — those fields are documented optional
  in the Claude CLI stream-json schema."""

  @dataclass
  class SystemMessage:
    subtype: str
    data: dict

  messages = [
    SystemMessage(
      subtype="compact_boundary",
      data={
        "type": "system",
        "subtype": "compact_boundary",
        "compact_metadata": {"trigger": "manual", "pre_tokens": 30_000},
      },
    ),
    FakeAssistantMessage(content=[FakeTextBlock(text="resuming")]),
    FakeResultMessage(),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)
  asyncio.run(_run())

  notices = [e for e in events if isinstance(e, CompactNoticeEvent)]
  assert len(notices) == 1
  assert notices[0].trigger == "manual"
  assert notices[0].pre_tokens == 30_000
  assert notices[0].post_tokens == 0
  assert notices[0].duration_ms == 0


def test_a_successful_manual_compact_without_assistant_text_completes():
  """The CLI's native /compact turn emits status/compact_boundary frames and
  a Result with NO AssistantMessage text. It is a finished turn, not the
  empty-response placeholder."""
  @dataclass
  class SystemMessage:
    subtype: str
    data: dict

  @dataclass
  class UserMessage:
    content: str

  messages = [
    SystemMessage(subtype="status", data={
      "type": "system", "subtype": "status", "status": "compacting",
    }),
    SystemMessage(subtype="status", data={
      "type": "system", "subtype": "status", "status": None,
      "compact_result": "success",
    }),
    SystemMessage(subtype="compact_boundary", data={
      "type": "system", "subtype": "compact_boundary",
      "compact_metadata": {
        "trigger": "manual", "pre_tokens": 111_000,
        "post_tokens": 4_000, "duration_ms": 1_234,
      },
    }),
    UserMessage(content="<local-command-stdout>Compacted </local-command-stdout>"),
    FakeResultMessage(result="", usage={"input_tokens": 0, "output_tokens": 0}),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "/compact", events.append)
  asyncio.run(_run())

  notices = [e for e in events if isinstance(e, CompactNoticeEvent)]
  assert len(notices) == 1
  assert notices[0].trigger == "manual"
  assert notices[0].pre_tokens == 111_000
  assert notices[0].post_tokens == 4_000
  assert any(isinstance(e, DoneEvent) for e in events)


def test_control_without_the_compaction_exemption_a_bare_compact_raises_empty():
  """Permanent control: without treating a successful compaction as output,
  the text-less /compact Result is mistaken for an empty model response."""
  from nemo import claude_turn
  from nemo.claude_turn import EmptyResponseError

  @dataclass
  class SystemMessage:
    subtype: str
    data: dict

  messages = [
    SystemMessage(subtype="compact_boundary", data={
      "type": "system", "subtype": "compact_boundary",
      "compact_metadata": {"trigger": "manual", "pre_tokens": 111_000},
    }),
    FakeResultMessage(result="", usage={"input_tokens": 0, "output_tokens": 0}),
  ]

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), mock.patch.object(
        claude_turn, "_compacted_turn_is_content", return_value=False):
      with pytest.raises(EmptyResponseError):
        await run_turn(FakeClient(messages), "/compact", lambda _e: None)

  asyncio.run(_run())


def test_microcompact_boundary_is_suppressed():
  """SystemMessage(subtype="microcompact_boundary") should be silently
  dropped — the Claude CLI's UI also returns null for it. We still want
  to consume the message without crashing or surfacing a notice."""

  @dataclass
  class SystemMessage:
    subtype: str
    data: dict

  messages = [
    SystemMessage(subtype="microcompact_boundary", data={}),
    FakeAssistantMessage(content=[FakeTextBlock(text="back")]),
    FakeResultMessage(),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)
  asyncio.run(_run())
  assert not any(isinstance(e, CompactNoticeEvent) for e in events)


def test_rate_limit_event_with_missing_info_is_skipped():
  """If rate_limit_info is absent, no notice should be emitted (defensive)."""
  @dataclass
  class RateLimitEvent:
    rate_limit_info: object = None

  messages = [
    RateLimitEvent(),
    FakeAssistantMessage(content=[FakeTextBlock(text="proceeding")]),
    FakeResultMessage(),
  ]
  events: list = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      await run_turn(FakeClient(messages), "hi", events.append)
  asyncio.run(_run())
  assert not any(isinstance(e, RateLimitNoticeEvent) for e in events)


def test_no_compensation_when_answer_is_last():
  """No trailing thinking compensation when the last event is an AnswerEvent."""
  messages = [
    FakeAssistantMessage(content=[
      FakeThinkingBlock(thinking="thinking..."),
      FakeTextBlock(text="Here is my answer"),
    ]),
    FakeResultMessage(),
  ]
  events = []
  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = FakeClient(messages)
      await run_turn(client, "test", events.append)
  asyncio.run(_run())
  answer_events = [e for e in events if isinstance(e, AnswerEvent)]
  assert len(answer_events) == 1
  assert answer_events[0].text == "Here is my answer"


def test_first_message_timeout():
  """First message doesn't arrive within 30s — TimeoutError + ErrorEvent."""
  events = []

  class HangingClient:
    async def query(self, _prompt):
      pass

    async def receive_messages(self):
      # Yield nothing — the async iterator hangs forever
      await asyncio.Future()  # never resolves
      # Make this a generator
      yield  # pragma: no cover

    async def stop_task(self, _task_id):
      pass

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = HangingClient()
      # Patch asyncio.wait to simulate timeout (empty done set)
      original_wait = asyncio.wait

      async def fake_wait(fs, **kwargs):
        # Return empty done set, all pending — simulates timeout
        return set(), set(fs)

      with mock.patch("asyncio.wait", side_effect=fake_wait):
        try:
          await run_turn(client, "hello", events.append)
          assert False, "Expected TimeoutError"
        except TimeoutError:
          pass
    assert any(isinstance(e, ErrorEvent) for e in events)
    error = next(e for e in events if isinstance(e, ErrorEvent))
    assert "timed out" in error.message.lower()

  asyncio.run(_run())


def test_heartbeat_timeout():
  """First message arrives, then second one times out at 300s."""
  events = []
  wait_call_count = 0

  class OneMessageClient:
    async def query(self, _prompt):
      pass

    async def receive_messages(self):
      yield FakeAssistantMessage(content=[FakeTextBlock(text="thinking...")])
      # Second message hangs forever
      await asyncio.Future()
      yield  # pragma: no cover

    async def stop_task(self, _task_id):
      pass

  async def _run():
    nonlocal wait_call_count
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = OneMessageClient()
      original_wait = asyncio.wait

      async def fake_wait(fs, **kwargs):
        nonlocal wait_call_count
        wait_call_count += 1
        if wait_call_count == 1:
          # First call: let the message through
          return await original_wait(fs, **kwargs)
        else:
          # Second call: simulate timeout
          return set(), set(fs)

      with mock.patch("asyncio.wait", side_effect=fake_wait):
        try:
          await run_turn(client, "hello", events.append)
          assert False, "Expected TimeoutError"
        except TimeoutError:
          pass
    # Should have the text event from first message
    assert any(isinstance(e, AnswerEvent) and e.text == "thinking..." for e in events)
    # Should have error event from timeout
    assert any(isinstance(e, ErrorEvent) for e in events)

  asyncio.run(_run())


@pytest.mark.slow
def test_query_timeout():
  """Mock client.query() to be slow — anyio.fail_after(15) triggers."""
  events = []

  class SlowQueryClient:
    async def query(self, _prompt):
      await asyncio.sleep(60)  # way longer than 15s limit

    async def receive_messages(self):
      yield FakeResultMessage()  # pragma: no cover

    async def stop_task(self, _task_id):
      pass

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      client = SlowQueryClient()
      try:
        await run_turn(client, "hello", events.append)
        assert False, "Expected timeout"
      except (TimeoutError, Exception) as exc:
        # anyio.fail_after raises TimeoutError (via anyio.get_cancelled_exc_class
        # or builtins.TimeoutError depending on backend)
        assert "timed out" in str(type(exc).__name__).lower() or isinstance(exc, TimeoutError) or "cancel" in str(type(exc).__name__).lower(), f"Unexpected: {exc!r}"

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# Steer double-Result desync ("答上一个问题" +1 turn lag) regression
#
# A steer injected mid-turn can be run by the CLI as its OWN follow-on turn
# with its OWN ResultMessage. If run_turn stops at the FIRST Result, that
# second Result + its answer strand in the receive buffer and the NEXT turn
# drains them — every question then gets the previous turn's answer. Fix B:
# once steered, keep consuming until the CLI is quiescent so the continuation
# folds into THIS run_turn and nothing is stranded.
# ---------------------------------------------------------------------------

def _answers(events):
  return [e.text for e in events if isinstance(e, AnswerEvent)]


def test_late_steer_continuation_drained_into_same_turn():
  """Late steer → second Result. Both answers belong to THIS run_turn and the
  shared stream is left EMPTY (nothing stranded for the next turn)."""
  steered = [True]  # a steer was injected into this turn (SDKThread.steer)
  client = QueueClient(steered)
  # The CLI emitted the prompt's answer + Result, then processed the steer as
  # its own turn: continuation answer + a second Result.
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="first")]),
    FakeResultMessage(total_cost_usd=0.02, usage={"input_tokens": 100}),
    FakeAssistantMessage(content=[FakeTextBlock(text="second")]),
    FakeResultMessage(total_cost_usd=0.03, usage={"input_tokens": 100}),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(client, "prompt", events.append, steered=steered)

  cost, _usage = asyncio.run(_run())
  # BOTH answers surfaced in this single turn (the steer's answer was NOT
  # stranded for the next turn).
  assert _answers(events) == ["first", "second"]
  # Cost accumulated across both Results.
  assert abs(cost - 0.05) < 1e-9
  # The shared stream is drained: no leftover Result to lag the next turn.
  assert client.q.empty(), "steer continuation left messages stranded in buffer"


def test_folded_steer_single_result_completes_without_hang():
  """Folded steer → only ONE Result ever arrives. The turn must still complete
  (via quiescence) rather than hang waiting for a second Result — the failure
  mode of the reverted fixed-counter approach."""
  steered = [True]
  client = QueueClient(steered)
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="only")]),
    FakeResultMessage(total_cost_usd=0.01),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(client, "prompt", events.append, steered=steered)

  cost, _usage = asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert _answers(events) == ["only"]
  assert abs(cost - 0.01) < 1e-9
  assert client.q.empty()


def test_no_lag_next_turn_gets_its_own_answer():
  """End-to-end: over ONE shared stream, a steered turn that drains its
  continuation leaves the NEXT (unsteered) turn to answer its OWN prompt — no
  +1 turn lag."""
  steered = [False]
  client = QueueClient(steered)

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      # Turn 1: a steer fired mid-turn (sets the flag) → continuation drained.
      steered[0] = True
      client.feed(
        FakeAssistantMessage(content=[FakeTextBlock(text="t1-answer")]),
        FakeResultMessage(total_cost_usd=0.01),
        FakeAssistantMessage(content=[FakeTextBlock(text="t1-steer-answer")]),
        FakeResultMessage(total_cost_usd=0.01),
      )
      ev1: list = []
      await run_turn(client, "q1", ev1.append, steered=steered)
      assert client.q.empty(), "turn 1 stranded a Result into turn 2's stream"

      # Turn 2: no steer (SDKThread resets the flag per turn).
      steered[0] = False
      client.feed(
        FakeAssistantMessage(content=[FakeTextBlock(text="t2-answer")]),
        FakeResultMessage(total_cost_usd=0.01),
      )
      ev2: list = []
      await run_turn(client, "q2", ev2.append, steered=steered)
      return _answers(ev1), _answers(ev2)

  a1, a2 = asyncio.run(_run())
  assert a1 == ["t1-answer", "t1-steer-answer"]
  # The crux: turn 2 answers q2, NOT the stranded t1-steer-answer.
  assert a2 == ["t2-answer"]


# ---------------------------------------------------------------------------
# Same-client retry drain regression (permanent +1 turn lag, incident
# 2026-09-20 22:47)
#
# run_turn_with_reconnect retries an Empty/Incomplete turn on the SAME client
# (no reconnect). That retry re-enters _single_turn while the PREVIOUS
# attempt's query may still be streaming, so the first ResultMessage it sees
# can be that attempt's leftover rather than its own answer. Ending the turn
# there reported the leftover as this turn's reply and stranded this turn's
# real answer in the receive buffer — where the NEXT turn drained it, and the
# one after that drained the next, forever: every card answered the PREVIOUS
# user message (observed live for ~11h on oc_2325279d9c989). Fix: a retry
# that reuses the client never ends on its first Result; it owes 1+1 Results
# and drains, bounded by RETRY_DRAIN_TIMEOUT.
# ---------------------------------------------------------------------------

class _NoSteerQueueClient:
  """Like QueueClient but query() does NOT touch the steer flag.

  QueueClient.query() sets the steer flag (it models SDKThread.steer); a
  same-client retry must be exercised WITHOUT a steer, or the steer drain
  would mask the very behaviour under test.
  """

  def __init__(self):
    self.q: asyncio.Queue = asyncio.Queue()

  def feed(self, *messages):
    for m in messages:
      self.q.put_nowait(m)

  async def query(self, prompt):
    pass

  async def receive_messages(self):
    while True:
      yield await self.q.get()

  async def stop_task(self, task_id):
    pass


def _feed_turn1_leftover_and_late_answer(client, gap_s):
  """Feed the previous attempt's leftover now, and this attempt's real answer
  after ``gap_s`` — i.e. past the quiescence window the turn used to end on
  (the real 17s gap, scaled down)."""
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="leftover")]),
    FakeResultMessage(total_cost_usd=0.01),
  )

  async def _late():
    await asyncio.sleep(gap_s)
    client.feed(
      FakeAssistantMessage(content=[FakeTextBlock(text="real-answer")]),
      FakeResultMessage(total_cost_usd=0.02),
    )

  return asyncio.ensure_future(_late())


def test_same_client_retry_drains_past_leftover_result():
  """A same-client retry must not end on the leftover Result: the real answer
  surfaces in THIS turn and nothing is stranded in the shared stream.

  "Same-client retry" is now expressed the only way the code expresses it: the
  ledger still owes the PREVIOUS attempt's Result when this attempt queries."""
  client = _NoSteerQueueClient()
  events: list = []
  ledger = ResultLedger()
  ledger.owe()  # attempt 1's query, never consumed — the retry inherits it

  async def _run():
    feeder = _feed_turn1_leftover_and_late_answer(client, gap_s=0.3)
    try:
      with mock.patch.dict("sys.modules", _sdk_modules()), \
           mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
           mock.patch("nemo.claude_turn.RETRY_DRAIN_TIMEOUT", 3.0):
        return await run_turn(client, "q1", events.append, ledger=ledger)
    finally:
      feeder.cancel()

  asyncio.run(asyncio.wait_for(_run(), timeout=10))
  # Both were emitted (the leftover's text is what the previous attempt
  # produced); the point is that the real answer is NOT stranded.
  assert _answers(events) == ["leftover", "real-answer"]
  assert client.q.empty(), "retry stranded its own answer in the buffer"
  assert ledger.settled, "the retry left the stream unsettled"


def test_same_client_retry_control_strands_with_a_fresh_ledger():
  """Control: the same stream, but with a FRESH ledger — what an ordinary turn
  has, because nothing was owed when it started. It ends on the first Result
  and the real answer is left stranded: the exact +1 turn lag this fix
  prevents, reproduced. Keeps the regression above from passing vacuously by
  proving the ledger's carried-over obligation is what makes the difference."""
  client = _NoSteerQueueClient()
  events: list = []
  ledger = ResultLedger()  # nothing owed: an ordinary turn, not a retry

  async def _run():
    feeder = _feed_turn1_leftover_and_late_answer(client, gap_s=0.3)
    try:
      with mock.patch.dict("sys.modules", _sdk_modules()), \
           mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
        await run_turn(client, "q1", events.append, ledger=ledger)
        await asyncio.sleep(0.4)                     # let the late answer land
    finally:
      feeder.cancel()

  asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert _answers(events) == ["leftover"]
  # The real answer + its Result are stranded on the shared stream.
  assert client.q.qsize() == 2


def test_same_client_retry_leaves_no_lag_for_next_turn():
  """End-to-end over ONE shared stream: after a same-client retry, the NEXT
  turn answers its OWN prompt — no permanent +1 turn lag."""
  client = _NoSteerQueueClient()
  ledger = ResultLedger()
  ledger.owe()  # the retry inherits attempt 1's unconsumed Result

  async def _run():
    feeder = _feed_turn1_leftover_and_late_answer(client, gap_s=0.3)
    ev1: list = []
    try:
      with mock.patch.dict("sys.modules", _sdk_modules()), \
           mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
           mock.patch("nemo.claude_turn.RETRY_DRAIN_TIMEOUT", 3.0):
        await run_turn(client, "q1", ev1.append, ledger=ledger)
    finally:
      feeder.cancel()
    assert client.q.empty(), "retry stranded a Result into turn 2's stream"
    assert ledger.settled, "retry left the stream unsettled for turn 2"

    client.feed(
      FakeAssistantMessage(content=[FakeTextBlock(text="t2-answer")]),
      FakeResultMessage(total_cost_usd=0.01),
    )
    ev2: list = []
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      await run_turn(client, "q2", ev2.append)
    return _answers(ev1), _answers(ev2)

  a1, a2 = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert a1 == ["leftover", "real-answer"]
  # The crux: turn 2 answers q2, NOT the stranded turn-1 answer.
  assert a2 == ["t2-answer"]


# ---------------------------------------------------------------------------
# Premature-Result drain regression (the cause of the incident above)
#
# A ResultMessage whose only output is thinking/tool text does NOT prove the
# model was cut off: its final TEXT block can land AFTER the Result (observed
# 2026-09-20: Result at 22:47:05, quiescence fired at 22:47:13, final text at
# 22:47:14 — 1.6s too late). Declaring the turn incomplete there raises
# IncompleteTurnError and retries the prompt while that late text is still
# streaming — which is exactly what collided and started the desync. The turn
# now gives the late text a bounded chance instead.
# ---------------------------------------------------------------------------

def test_thinking_only_tail_waits_for_late_final_text():
  """A thinking-only Result followed by a late final text is a COMPLETE turn,
  not an IncompleteTurnError."""
  client = _NoSteerQueueClient()
  events: list = []

  async def _run():
    client.feed(
      FakeAssistantMessage(content=[FakeThinkingBlock(thinking="working...")]),
      FakeResultMessage(total_cost_usd=0.01),
    )

    async def _late_text():
      await asyncio.sleep(0.3)
      client.feed(FakeAssistantMessage(
        content=[FakeTextBlock(text="final answer")]))

    feeder = asyncio.ensure_future(_late_text())
    try:
      with mock.patch.dict("sys.modules", _sdk_modules()), \
           mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
           mock.patch("nemo.claude_turn.INCOMPLETE_DRAIN_TIMEOUT", 3.0):
        return await run_turn(client, "q", events.append)
    finally:
      feeder.cancel()

  asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert _answers(events) == ["final answer"]
  assert any(isinstance(e, DoneEvent) for e in events)


def test_thinking_only_tail_still_incomplete_after_the_drain_bound():
  """Control for the drain above: the wait is BOUNDED. A final text that never
  lands inside INCOMPLETE_DRAIN_TIMEOUT must still surface as an
  IncompleteTurnError, which is what triggers the same-client retry — an
  unbounded wait would hang the turn forever instead."""
  client = _NoSteerQueueClient()
  events: list = []

  async def _run():
    client.feed(
      FakeAssistantMessage(content=[FakeThinkingBlock(thinking="working...")]),
      FakeResultMessage(total_cost_usd=0.01),
    )

    async def _too_late_text():
      await asyncio.sleep(1.0)
      client.feed(FakeAssistantMessage(
        content=[FakeTextBlock(text="way too late")]))

    feeder = asyncio.ensure_future(_too_late_text())
    try:
      with mock.patch.dict("sys.modules", _sdk_modules()), \
           mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
           mock.patch("nemo.claude_turn.INCOMPLETE_DRAIN_TIMEOUT", 0.3):
        return await run_turn(client, "q", events.append)
    finally:
      feeder.cancel()

  with pytest.raises(IncompleteTurnError):
    asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert _answers(events) == []


# ---------------------------------------------------------------------------
# Resumed-turn drain regression (empty Done card incident 2026-08-20)
#
# A turn resumed after a reconnect-with-resume (run_turn_with_reconnect
# attempt > 0) replays session history; the model can first finalize a
# SPURIOUS EMPTY ResultMessage (the CLI's "No response requested."
# placeholder) before processing the re-sent prompt for real. If run_turn
# stops at that first Result the real answer strands in the receive buffer →
# the NEXT turn drains it (+1 turn lag), AND the current turn finalizes a
# misleading empty "Done ✓". Fix 2: resumed turns don't break at the first
# Result; they drain past an empty first Result (bounded by
# RESUME_DRAIN_TIMEOUT) so the real continuation folds into THIS run_turn.
# ---------------------------------------------------------------------------

def test_resumed_turn_drains_past_empty_first_result():
  """Resumed turn: empty first Result, then the real continuation. The real
  answer is surfaced and the shared stream is left EMPTY (nothing stranded
  for the next turn)."""
  client = QueueClient(steered=[False])
  client.feed(
    # Spurious empty Result from the replayed session state.
    FakeResultMessage(total_cost_usd=0.0, usage={},
                      result="No response requested."),
    # The real answer to the re-sent prompt.
    FakeAssistantMessage(content=[FakeTextBlock(text="real answer")]),
    FakeResultMessage(total_cost_usd=0.02, usage={"input_tokens": 100}),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(client, "prompt", events.append, resumed=True)

  cost, _usage = asyncio.run(asyncio.wait_for(_run(), timeout=5))
  # The real answer surfaced — NOT an empty Done card, and the empty first
  # Result's placeholder was NOT emitted as the answer.
  assert _answers(events) == ["real answer"]
  assert any(isinstance(e, DoneEvent) for e in events)
  assert client.q.empty(), "resumed turn stranded its real continuation"
  assert abs(cost - 0.02) < 1e-9


def test_resumed_turn_with_real_first_result_completes_normally():
  """A resumed turn whose first Result already carries the real answer ends
  immediately — the drain only engages when the first Result is empty (no
  hang, no spurious EmptyResponseError)."""
  client = QueueClient(steered=[False])
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="normal answer")]),
    FakeResultMessage(total_cost_usd=0.02, usage={"input_tokens": 100}),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(client, "prompt", events.append, resumed=True)

  cost, _usage = asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert _answers(events) == ["normal answer"]
  assert any(isinstance(e, DoneEvent) for e in events)
  assert client.q.empty()


def test_resumed_turn_empty_first_result_no_continuation_raises():
  """Resumed turn whose empty first Result has NO continuation within
  RESUME_DRAIN_TIMEOUT is genuinely empty → EmptyResponseError (bounded
  same-client retry) instead of spinning the progress budget."""
  from nemo.claude_turn import EmptyResponseError

  client = QueueClient(steered=[False])
  client.feed(
    FakeResultMessage(total_cost_usd=0.0, usage={},
                      result="No response requested."),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
         mock.patch("nemo.claude_turn.RESUME_DRAIN_TIMEOUT", 0.2):
      await run_turn(client, "prompt", events.append, resumed=True)

  with pytest.raises(EmptyResponseError):
    asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert not any(isinstance(e, DoneEvent) for e in events), \
    "an empty resumed turn must not finalize a Done card"


def test_no_lag_after_resumed_turn_next_turn_gets_its_own_answer():
  """End-to-end over ONE shared stream: a resumed turn that drains its real
  continuation leaves the NEXT turn to answer its OWN prompt — no +1 turn
  lag (the observed failure before Fix 2)."""
  client = QueueClient(steered=[False])

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      # Turn 1: resumed (attempt > 0 after a reconnect).
      client.feed(
        FakeResultMessage(total_cost_usd=0.0, usage={},
                          result="No response requested."),
        FakeAssistantMessage(content=[FakeTextBlock(text="t1-real-answer")]),
        FakeResultMessage(total_cost_usd=0.01),
      )
      ev1: list = []
      await run_turn(client, "q1", ev1.append, resumed=True)
      assert client.q.empty(), "resumed turn 1 stranded a Result into turn 2's stream"

      # Turn 2: fresh (attempt 0, NOT resumed).
      client.feed(
        FakeAssistantMessage(content=[FakeTextBlock(text="t2-answer")]),
        FakeResultMessage(total_cost_usd=0.01),
      )
      ev2: list = []
      await run_turn(client, "q2", ev2.append)
      return _answers(ev1), _answers(ev2)

  a1, a2 = asyncio.run(_run())
  assert a1 == ["t1-real-answer"]
  # The crux: turn 2 answers q2, NOT the stranded t1 continuation.
  assert a2 == ["t2-answer"]


def test_slow_steer_continuation_survives_quiescence_window():
  """Incident 2026-07-16 18:33: the CLI dequeued the steer at the Result
  boundary but its continuation stayed SILENT for longer than
  QUIESCENCE_TIMEOUT (15s observed vs the 8s window). Pure quiescence ended
  the turn and stranded the whole continuation → permanent +1 turn lag.
  With the transcript probe reporting one started continuation batch, the
  turn must wait past the quiescence window and drain the late continuation
  into THIS run_turn."""
  steered = [True]
  client = QueueClient(steered)
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="first")]),
    FakeResultMessage(total_cost_usd=0.02, usage={"input_tokens": 100}),
    # NOTE: continuation NOT fed yet — it arrives after the quiescence window.
  )
  events: list = []
  probe_calls: list[str] = []

  def probe(session_id: str) -> int:
    probe_calls.append(session_id)
    return 1  # transcript shows a user-row fold → one continuation running

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      async def _late_continuation():
        # Continuation first message lags 4x the quiescence window.
        await asyncio.sleep(0.2)
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text="steer-answer")]),
          FakeResultMessage(total_cost_usd=0.03, usage={"input_tokens": 100}),
        )
      feeder = asyncio.ensure_future(_late_continuation())
      try:
        return await run_turn(
          client, "prompt", events.append, steered=steered, steer_probe=probe)
      finally:
        await feeder

  cost, _usage = asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert probe_calls, "probe was never consulted at quiescence expiry"
  # BOTH answers folded into this turn — the late continuation was NOT
  # stranded for the next turn.
  assert _answers(events) == ["first", "steer-answer"]
  assert abs(cost - 0.05) < 1e-9
  assert client.q.empty(), "late steer continuation left messages stranded"


def test_steer_probe_zero_ends_turn_at_quiescence():
  """Probe says no continuation started (remove-fold or still-pending steer)
  → the turn ends at the quiescence window exactly as before, no hang."""
  steered = [True]
  client = QueueClient(steered)
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="only")]),
    FakeResultMessage(total_cost_usd=0.01),
  )
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(
        client, "prompt", events.append, steered=steered,
        steer_probe=lambda sid: 0)

  asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert _answers(events) == ["only"]
  assert client.q.empty()


def test_steer_probe_failure_falls_back_to_quiescence():
  """A probe that raises must not wedge the turn — fall back to plain
  quiescence (the pre-probe behavior)."""
  steered = [True]
  client = QueueClient(steered)
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="only")]),
    FakeResultMessage(total_cost_usd=0.01),
  )
  events: list = []

  def probe(session_id: str) -> int:
    raise OSError("transcript unreadable")

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      return await run_turn(
        client, "prompt", events.append, steered=steered, steer_probe=probe)

  asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert _answers(events) == ["only"]
  assert client.q.empty()


# ---------------------------------------------------------------------------
# drain_outstanding: the turn-boundary primitive. When a stream still owes
# Results from a previous turn, they are read off FIRST (surfacing the late
# answer) so this turn's query starts on a clean stream. Leaving them there is
# the +1 lag: the CLI's next Result lands beside them and the turn consumes
# the OLD answer.
# ---------------------------------------------------------------------------

def test_drain_outstanding_consumes_stranded_result_and_emits_late_answer():
  """The stranded output is delivered (not silently dropped) and the ledger
  settles — so the following turn starts clean."""
  from nemo.claude_turn import drain_outstanding

  client = _NoSteerQueueClient()
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="stale answer")]),
    FakeResultMessage(total_cost_usd=0.05),
  )
  ledger = ResultLedger()
  ledger.owe()
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      return await drain_outstanding(client, ledger, events.append)

  consumed = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert consumed == 1
  assert ledger.settled
  assert ledger.outstanding == 0
  assert _answers(events) == ["stale answer"]
  assert client.q.empty()


def test_drain_outstanding_returns_zero_when_nothing_is_buffered():
  """An abandoned stream with an EMPTY buffer must not block the turn
  boundary: the quiet window expires and the caller reconnects instead."""
  from nemo.claude_turn import drain_outstanding

  client = _NoSteerQueueClient()
  ledger = ResultLedger()
  ledger.owe()
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.OUTSTANDING_DRAIN_QUIET", 0.05):
      return await drain_outstanding(client, ledger, events.append)

  consumed = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert consumed == 0
  # Still owed: the caller's job is to reconnect, never to query over it.
  assert not ledger.settled
  assert _answers(events) == []


def test_drain_outstanding_stops_quiet_and_leaves_remainder_owed():
  """One of two owed Results arrives; the drain returns as soon as the stream
  goes quiet rather than waiting out the whole bound."""
  from nemo.claude_turn import drain_outstanding

  client = _NoSteerQueueClient()
  ledger = ResultLedger()
  ledger.owe()
  ledger.owe()
  client.feed(FakeResultMessage(total_cost_usd=0.01))
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.OUTSTANDING_DRAIN_QUIET", 0.05):
      return await drain_outstanding(client, ledger, events.append)

  consumed = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert consumed == 1
  assert ledger.outstanding == 1


def test_drain_outstanding_ignores_empty_placeholder_text():
  """The CLI's "No response requested." filler is not an answer — the drain
  must not push it to the card as if it were late output."""
  from nemo.claude_turn import drain_outstanding

  client = _NoSteerQueueClient()
  client.feed(
    FakeAssistantMessage(content=[FakeTextBlock(text="No response requested.")]),
    FakeResultMessage(total_cost_usd=0.01),
  )
  ledger = ResultLedger()
  ledger.owe()
  events: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()):
      return await drain_outstanding(client, ledger, events.append)

  consumed = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert consumed == 1
  assert ledger.settled
  assert _answers(events) == []


# ---------------------------------------------------------------------------
# ResultLedger bookkeeping: it is ONE ledger per client, shared by every turn
# on that client's stream, so every count it keeps must be either per-attempt
# (derived from a snapshot) or corrected against authoritative evidence.
# ---------------------------------------------------------------------------

def test_shared_ledger_does_not_accumulate_across_turns():
  """SDKThread hands the SAME ledger to every turn on a client — that is how a
  cross-turn obligation survives. So a turn's expectation must be built from a
  PER-ATTEMPT snapshot: the ledger's raw ``owed`` is cumulative for the client's
  whole lifetime, and using it directly makes turn N wait for N Results, fall
  past the quiescence window, and hang on the progress timeout instead of
  ending. Four sequential turns here: each must answer its own prompt, settle
  the books, and finish inside the wrapper timeout.

  QueueClient sets the steer flag on query(), like SDKThread.steer does for a
  follow-up — that is the path that consults the expectation at all (an
  unsteered turn ends on its own Result and never counts)."""
  led = [False]
  client = QueueClient(led)
  ledger = ResultLedger()
  answers: list = []

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      for i in range(4):
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text=f"a{i}")]),
          FakeResultMessage(total_cost_usd=0.01),
        )
        events: list = []
        await run_turn(
          client, f"q{i}", events.append, steered=led, ledger=ledger)
        answers.append(_answers(events))
        assert ledger.settled, f"turn {i} left the books open: {ledger!r}"
        assert client.q.empty(), f"turn {i} stranded output into turn {i+1}"
    return ledger

  ledger = asyncio.run(asyncio.wait_for(_run(), timeout=10))
  assert answers == [["a0"], ["a1"], ["a2"], ["a3"]]
  # The counters are cumulative for the client's lifetime (four queries, four
  # Results) and are read only through repr — see AttemptBooks.
  assert repr(ledger) == "ResultLedger(owed=4, consumed=4)"


def test_control_cumulative_expectation_hangs_the_turn():
  """Control for test_shared_ledger_does_not_accumulate_across_turns.

  That test only means something if the expectation it exercises can actually
  be wrong. It can: computing it from the ledger's raw cumulative count — the
  bug that was written once — makes the SECOND turn expect two Results, so it
  waits past quiescence for one that was consumed turn one ago. Same scenario,
  same client, one patched method: the turn must hang, and the wrapper timeout
  is how we see it.

  If this ever passes, the test above has stopped testing anything.
  """
  led = [False]
  client = QueueClient(led)
  ledger = ResultLedger()

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05), \
         mock.patch.object(AttemptBooks, "expected_results",
                           lambda self, steers: self.owed_at_start + 1 + steers):
      for i in range(2):
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text=f"a{i}")]),
          FakeResultMessage(total_cost_usd=0.01),
        )
        await run_turn(
          client, f"q{i}", [].append, steered=led, ledger=ledger)

  with pytest.raises(asyncio.TimeoutError):
    asyncio.run(asyncio.wait_for(_run(), timeout=5))


def test_folded_steer_leaves_no_phantom_obligation():
  """The CLI folds an early steer into the running turn: ONE Result for TWO
  accepted queries. The ledger counts each accepted steer, so without
  reconciling against the transcript probe the folded steer stays owed
  forever — and the next turn's boundary would drain for a straggler that
  does not exist and then reconnect for it."""
  client = _NoSteerQueueClient()
  ledger = ResultLedger()
  steered = [False]

  def probe(session_id: str) -> int:
    return 0  # transcript: the steer was folded, no continuation Result

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      async def _steer():
        # Mid-turn injection accepted by the CLI (SDKThread.steer owes it),
        # folded into the running turn: the CLI emits ONE Result for it.
        await asyncio.sleep(0.01)
        steered[0] = True
        ledger.owe()
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text="folded")]),
          FakeResultMessage(total_cost_usd=0.01),
        )
      steerer = asyncio.ensure_future(_steer())
      try:
        await run_turn(
          client, "prompt", lambda e: None, steered=steered,
          steer_probe=probe, ledger=ledger)
      finally:
        await steerer

  asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert ledger.settled, f"folded steer left a phantom: {ledger!r}"


def test_live_steer_continuation_is_not_written_off():
  """The other direction: when the transcript says a continuation IS running,
  the ledger must keep owing it. Writing it off here would let the turn end
  early and strand the continuation's Result — the 2026-07-16 +1 lag."""
  client = _NoSteerQueueClient()
  ledger = ResultLedger()
  steered = [False]

  def probe(session_id: str) -> int:
    return 1  # one continuation batch is live

  async def _run():
    with mock.patch.dict("sys.modules", _sdk_modules()), \
         mock.patch("nemo.claude_turn.QUIESCENCE_TIMEOUT", 0.05):
      async def _steer():
        await asyncio.sleep(0.01)
        steered[0] = True
        ledger.owe()
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text="first")]),
          FakeResultMessage(total_cost_usd=0.02),
        )

      async def _late_continuation():
        await asyncio.sleep(0.2)  # 4x the quiescence window
        client.feed(
          FakeAssistantMessage(content=[FakeTextBlock(text="steer-answer")]),
          FakeResultMessage(total_cost_usd=0.03),
        )

      steerer = asyncio.ensure_future(_steer())
      feeder = asyncio.ensure_future(_late_continuation())
      try:
        events: list = []
        await run_turn(
          client, "prompt", events.append, steered=steered,
          steer_probe=probe, ledger=ledger)
        return events
      finally:
        await steerer
        await feeder

  events = asyncio.run(asyncio.wait_for(_run(), timeout=5))
  assert _answers(events) == ["first", "steer-answer"]
  assert ledger.settled, repr(ledger)
  assert client.q.empty()
