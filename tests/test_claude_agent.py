"""Tests for ClaudeCodingAgent helpers."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from nemo.claude_agent import (
  _SESSION_SIZE_NUDGE,
  _SESSION_SIZE_STRONG,
  _format_size_warning,
  _session_jsonl_path,
  _steer_continuation_batches,
  _unconsumed_steers,
)


def test_session_jsonl_path_uses_slug(tmp_path, monkeypatch):
  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  p = _session_jsonl_path("/Users/foo/teams/irisy/mockup", "abc-123")
  assert p == str(tmp_path / "projects" / "-Users-foo-teams-irisy-mockup" / "abc-123.jsonl")


def test_session_jsonl_path_default_config_dir(monkeypatch):
  monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
  p = _session_jsonl_path("/a/b", "sid")
  assert p == os.path.expanduser("~/.claude/projects/-a-b/sid.jsonl")


def test_format_size_warning_below_threshold():
  assert _format_size_warning(0) == ""
  assert _format_size_warning(_SESSION_SIZE_NUDGE - 1) == ""


def test_format_size_warning_nudge():
  note = _format_size_warning(_SESSION_SIZE_NUDGE)
  assert "/clear" in note
  assert "⚠️" in note
  assert "⚠️⚠️" not in note


def test_format_size_warning_strong():
  note = _format_size_warning(_SESSION_SIZE_STRONG)
  assert "⚠️⚠️" in note
  assert "/clear" in note


def test_trailing_note_reports_oversized_session(tmp_path, monkeypatch):
  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  project_dir = "/proj/a"
  session_id = "sess-1"
  jsonl = tmp_path / "projects" / "-proj-a" / f"{session_id}.jsonl"
  jsonl.parent.mkdir(parents=True)
  jsonl.write_bytes(b"x" * (_SESSION_SIZE_NUDGE + 10))

  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = project_dir

  note = agent.trailing_note(session_id)
  assert "/clear" in note


def test_trailing_note_silent_when_small(tmp_path, monkeypatch):
  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  project_dir = "/proj/a"
  session_id = "sess-small"
  jsonl = tmp_path / "projects" / "-proj-a" / f"{session_id}.jsonl"
  jsonl.parent.mkdir(parents=True)
  jsonl.write_bytes(b"tiny")

  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = project_dir
  assert agent.trailing_note(session_id) == ""


def test_trailing_note_no_session_or_file(tmp_path, monkeypatch):
  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = "/proj/a"
  # No session id
  assert agent.trailing_note("") == ""
  # Session id points at non-existent file
  assert agent.trailing_note("nope") == ""
  # No project dir
  agent._project_dir = ""
  assert agent.trailing_note("anything") == ""


def test_unconsumed_steers_treats_dequeue_as_consumed():
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "next question"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "answering current turn"}
    ]}},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "next question"}},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "answering next question"}
    ]}},
  ]

  assert _unconsumed_steers(rows, ["next question"]) == []


def test_unconsumed_steers_requeues_remove_without_consumption():
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "next question"},
    {"type": "queue-operation", "operation": "remove"},
    {"type": "queue-operation", "operation": "enqueue",
     "content": "later question"},
  ]

  assert _unconsumed_steers(rows, ["next question"]) == ["next question"]


def test_unconsumed_steers_treats_matching_user_row_as_consumed():
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "next question"},
    {"type": "queue-operation", "operation": "remove"},
    {"type": "user", "message": {"role": "user", "content": [
      {"type": "text", "text": "next question"}
    ]}},
  ]

  assert _unconsumed_steers(rows, ["next question"]) == []


def test_unconsumed_steers_survives_queue_fifo_desync():
  """Regression: 2026-07-16 chat oc_283ee413. Long sessions permanently
  desync the queue-op FIFO (concurrent steers + host re-queues leave phantom
  pending entries), after which FIFO-based attribution pops the wrong content
  for every dequeue/remove. A steer the turn HAD folded in (enqueue → dequeue
  → matching user row) was then reported unconsumed and replayed, so the bot
  answered the user's previous message twice. Detection must anchor on
  content (enqueue + matching user row), never on FIFO order.
  """
  rows = [
    # -- prior turns: three enqueues, one dequeue, one remove → the FIFO
    # backlog never drains again (mirrors rows 1836-1854 of the real jsonl).
    {"type": "queue-operation", "operation": "enqueue", "content": "steer A"},
    {"type": "queue-operation", "operation": "enqueue", "content": "steer B"},
    {"type": "queue-operation", "operation": "enqueue", "content": "steer C"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "steer C"}},
    {"type": "queue-operation", "operation": "remove"},
    # -- this turn: the checked steer, folded in via dequeue + user row.
    {"type": "queue-operation", "operation": "enqueue",
     "content": "carbonci 也是在我家里"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "answering current turn"}]}},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user",
                                 "content": "carbonci 也是在我家里"}},
    # -- a second steer that landed after the Result: genuinely stranded.
    {"type": "queue-operation", "operation": "enqueue",
     "content": "carbonci 通过 32g 的代理为啥不行"},
  ]

  assert _unconsumed_steers(
    rows, ["carbonci 也是在我家里", "carbonci 通过 32g 的代理为啥不行"],
  ) == ["carbonci 通过 32g 的代理为啥不行"]


def test_unconsumed_steers_remove_fold_without_user_row_is_consumed():
  """Real shape (session d11c264a row 78 / 8c8917df row 940): the CLI absorbs
  a steer straight into the assistant continuation — enqueue → remove →
  assistant, with NO user row ever written. Must not be re-queued, or the
  bot replays an already-answered message."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "再帮我下载安装一些经典的 FC 游戏"},
    {"type": "user", "message": {"role": "user", "content": [
      {"type": "tool_result", "content": ""}]}},
    {"type": "queue-operation", "operation": "remove"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "好的，两个任务一起推进。"}]}},
  ]

  assert _unconsumed_steers(rows, ["再帮我下载安装一些经典的 FC 游戏"]) == []


def test_unconsumed_steers_phantom_dequeue_does_not_mask_strand():
  """A desync-phantom dequeue right after a stranded enqueue must NOT count
  as consumption: observed dequeue folds always write a user row, so
  dequeue-without-user-row means the text never reached the model."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "stranded steer"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "unrelated continuation"}]}},
  ]

  assert _unconsumed_steers(rows, ["stranded steer"]) == ["stranded steer"]


def test_unconsumed_steers_duplicate_text_consumed_once():
  """Two steers with identical text, only one folded in → exactly one
  re-queue (the user-row claim must be one-shot)."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "怎样了"},
    {"type": "user", "message": {"role": "user", "content": "怎样了"}},
    {"type": "queue-operation", "operation": "enqueue", "content": "怎样了"},
  ]

  assert _unconsumed_steers(rows, ["怎样了", "怎样了"]) == ["怎样了"]


def test_steer_continuation_batches_user_row_fold_counts_one():
  """Incident 2026-07-16 18:33 shape: the CLI dequeues the steer at the
  Result boundary (user-row fold) and runs it as a continuation with its own
  Result. The probe must report 1 so the turn runner waits past the
  quiescence window instead of stranding the continuation."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue",
     "content": "不符合的话，反成draft"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "answering the original prompt"}]}},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user",
                                 "content": "不符合的话，反成draft"}},
  ]

  assert _steer_continuation_batches(rows, ["不符合的话，反成draft"]) == 1


def test_steer_continuation_batches_remove_fold_counts_zero():
  """Remove-fold: absorbed into the running turn — no extra Result owed."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "好的"},
    {"type": "queue-operation", "operation": "remove"},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "acting on the steer inline"}]}},
  ]

  assert _steer_continuation_batches(rows, ["好的"]) == 0


def test_steer_continuation_batches_pending_counts_zero():
  """A still-pending steer (no fold at all) owes no extra Result — the
  host's re-queue path handles it after the turn ends."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "later"},
  ]

  assert _steer_continuation_batches(rows, ["later"]) == 0


def test_steer_continuation_batches_adjacent_folds_are_one_batch():
  """Two steers dequeued together (adjacent user rows, no assistant between)
  are injected into ONE continuation → one extra Result, not two. Counting
  two would make the turn wait for a Result that never comes."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "s1"},
    {"type": "queue-operation", "operation": "enqueue", "content": "s2"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "s1"}},
    {"type": "user", "message": {"role": "user", "content": "s2"}},
  ]

  assert _steer_continuation_batches(rows, ["s1", "s2"]) == 1


def test_steer_continuation_batches_separate_folds_are_two_batches():
  """Folds separated by assistant activity are distinct continuations, each
  ending with its own Result."""
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "s1"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "s1"}},
    {"type": "assistant", "message": {"role": "assistant", "content": [
      {"type": "text", "text": "continuation 1 answer"}]}},
    {"type": "queue-operation", "operation": "enqueue", "content": "s2"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "s2"}},
  ]

  assert _steer_continuation_batches(rows, ["s1", "s2"]) == 2


def test_agent_steer_continuation_batches_reads_transcript(tmp_path, monkeypatch):
  """Agent-level probe: reads the session jsonl and returns the batch count;
  0 on missing session/texts/file (fall back to plain quiescence)."""
  import json as _json
  from nemo.claude_agent import ClaudeCodingAgent

  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  agent = ClaudeCodingAgent({}, "", None, None)
  agent._project_dir = "/proj/a"
  agent._latest_session_id = ""

  jsonl = tmp_path / "projects" / "-proj-a" / "sess-1.jsonl"
  jsonl.parent.mkdir(parents=True)
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "反成draft"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "反成draft"}},
  ]
  jsonl.write_text("\n".join(_json.dumps(r) for r in rows), encoding="utf-8")

  assert agent.steer_continuation_batches("sess-1", ["反成draft"]) == 1
  # Fallbacks: no texts / no session id / unreadable transcript → 0.
  assert agent.steer_continuation_batches("sess-1", []) == 0
  assert agent.steer_continuation_batches("", ["反成draft"]) == 0
  assert agent.steer_continuation_batches("missing", ["反成draft"]) == 0


def _fork_with_steered_transcript(tmp_path, monkeypatch):
  import json
  from nemo.claude_agent import ClaudeCodingAgent, _session_jsonl_path
  from nemo.coding_agent import ForkWorkspaceSpec
  from pathlib import Path

  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
  workspace = ForkWorkspaceSpec("/branch/worktree", full_access=True)
  agent = ClaudeCodingAgent({}, "", None, None, read_only=True, workspace=workspace)
  agent._project_dir = "/parent/project"
  agent._latest_session_id = "branch-session"
  transcript = Path(_session_jsonl_path(workspace.path, agent._latest_session_id))
  transcript.parent.mkdir(parents=True)
  rows = [
    {"type": "queue-operation", "operation": "enqueue", "content": "follow-up"},
    {"type": "queue-operation", "operation": "dequeue"},
    {"type": "user", "message": {"role": "user", "content": "follow-up"}},
  ]
  transcript.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
  return agent


def test_steers_in_a_claude_workspace_use_the_branch_transcript(tmp_path, monkeypatch):
  agent = _fork_with_steered_transcript(tmp_path, monkeypatch)
  assert agent.unconsumed_steers(["follow-up"]) == []
  assert agent.steer_continuation_batches("branch-session", ["follow-up"]) == 1


def test_control_reading_the_parent_transcript_replays_a_consumed_branch_steer(tmp_path, monkeypatch):
  agent = _fork_with_steered_transcript(tmp_path, monkeypatch)
  monkeypatch.setattr(agent, "_fork_cwd", lambda: "")
  assert agent.unconsumed_steers(["follow-up"]) == ["follow-up"]
  assert agent.steer_continuation_batches("branch-session", ["follow-up"]) == 0


def test_run_turn_resumes_latest_session_after_done_event():
  """Regression for the chat-amnesia bug: when a watchdog-forced reconnect
  fires mid-turn, the new CLI must be launched with `resume=<latest session>`
  so conversation context is preserved. The fix wires an options factory
  through SDKThread that rebuilds options using the most recently seen
  sdk_session_id (captured from DoneEvent).
  """
  import asyncio
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.turn import DoneEvent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = "/proj"
  agent._model = "claude-opus-4-7"
  agent._latest_session_id = "old-session"
  agent._stale_tasks = set()
  agent._options = "STATIC_OPTIONS"

  build_calls: list[dict[str, str]] = []

  def fake_build(project_dir: str, model: str, resume: str = "") -> object:
    build_calls.append({"project_dir": project_dir, "model": model, "resume": resume})
    return f"OPTIONS(resume={resume})"

  agent._build_options = fake_build  # type: ignore[method-assign]

  captured: dict[str, object] = {}

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    captured["options"] = options
    captured["options_factory"] = options_factory
    # Simulate the SDK reporting a session id at end of turn.
    on_event(DoneEvent(cost=0.1, usage={}, session_id="NEW_SESSION"))
    return (0.1, {})

  agent._sdk = mock.MagicMock()
  agent._sdk.run_turn_with_reconnect = fake_rwrc

  received: list[object] = []
  asyncio.run(agent.run_turn("hello", on_event=received.append))

  # User's on_event still receives the DoneEvent.
  assert any(isinstance(ev, DoneEvent) for ev in received)
  # latest_session_id was updated from the DoneEvent.
  assert agent._latest_session_id == "NEW_SESSION"
  # Static options snapshot is still passed for the first attempt.
  assert captured["options"] == "STATIC_OPTIONS"
  # The factory rebuilds options with the latest session id as resume.
  assert callable(captured["options_factory"])
  fresh = captured["options_factory"]()
  assert fresh == "OPTIONS(resume=NEW_SESSION)"
  assert build_calls[-1]["resume"] == "NEW_SESSION"


def test_run_turn_factory_uses_initial_resume_before_first_done_event():
  """Before any DoneEvent fires, the factory should fall back to the
  resume value seeded by start()/reset() — not a fresh empty session.
  """
  import asyncio
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = "/proj"
  agent._model = "claude-opus-4-7"
  agent._latest_session_id = "seed-from-start"
  agent._stale_tasks = set()
  agent._options = "STATIC"

  build_calls: list[str] = []

  def fake_build(project_dir: str, model: str, resume: str = "") -> object:
    build_calls.append(resume)
    return f"OPTIONS({resume})"

  agent._build_options = fake_build  # type: ignore[method-assign]

  captured: dict[str, object] = {}

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    captured["factory"] = options_factory
    return (0.0, {})

  agent._sdk = mock.MagicMock()
  agent._sdk.run_turn_with_reconnect = fake_rwrc

  asyncio.run(agent.run_turn("hi", on_event=lambda _e: None))
  assert captured["factory"]() == "OPTIONS(seed-from-start)"
  assert build_calls[-1] == "seed-from-start"


def _prefill_guard_agent():
  """ClaudeCodingAgent stub with a fake SDK (no real subprocess)."""
  import asyncio
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = "/proj"
  agent._model = "local-model"
  agent._latest_session_id = "sess-1"
  agent._stale_tasks = set()
  agent._options = "STATIC_OPTIONS"
  agent._build_options = lambda project_dir, model, resume="": f"OPT({resume})"
  agent._sdk = mock.MagicMock()
  agent._sdk.was_cancelled = lambda: False
  return agent, asyncio, mock


def test_prefill_memory_guard_error_auto_compacts_once_and_retries():
  """oMLX prefill guard 400 → run one native /compact turn (notices rewritten
  as trigger=auto, internal answer/done swallowed) then retry the prompt."""
  from nemo.claude_turn import PrefillMemoryGuardError
  from nemo.turn import (
    AnswerEvent, CompactNoticeEvent, CompactStartedEvent, DoneEvent,
  )

  agent, asyncio, mock = _prefill_guard_agent()
  rwrc_prompts: list[str] = []
  compact_prompts: list[str] = []

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    rwrc_prompts.append(prompt)
    if len(rwrc_prompts) == 1:
      raise PrefillMemoryGuardError(
        "API Error: 400 oMLX prefill memory guard rejected this prompt")
    on_event(AnswerEvent(text="recovered answer"))
    on_event(DoneEvent(cost=0.2, usage={}, session_id="sess-1"))
    return (0.2, {"input_tokens": 1})

  async def fake_run_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                           steer_probe=None, resumed=False):
    compact_prompts.append(prompt)
    # PreCompact hook goes through _current_on_event (we point it at sink).
    agent._current_on_event(CompactStartedEvent(trigger="manual"))
    on_event(CompactNoticeEvent(
      trigger="manual", pre_tokens=120000, post_tokens=4000, duration_ms=1500))
    on_event(AnswerEvent(text="internal compact answer — must be swallowed"))
    on_event(DoneEvent(cost=0.1, usage={}, session_id="sess-1"))
    return (0.1, {})

  agent._sdk.run_turn_with_reconnect = fake_rwrc
  agent._sdk.run_turn = fake_run_turn

  received: list[object] = []
  result = asyncio.run(agent.run_turn("do the thing", on_event=received.append))

  assert result == (0.2, {"input_tokens": 1})
  assert compact_prompts == ["/compact"]
  assert rwrc_prompts == ["do the thing", "do the thing"]
  starts = [e for e in received if isinstance(e, CompactStartedEvent)]
  notices = [e for e in received if isinstance(e, CompactNoticeEvent)]
  assert [e.trigger for e in starts] == ["auto"]
  assert [(e.trigger, e.pre_tokens, e.post_tokens, e.duration_ms)
          for e in notices] == [("auto", 120000, 4000, 1500)]
  assert [e.text for e in received if isinstance(e, AnswerEvent)] == [
    "recovered answer"]
  # The per-turn event hook is cleared when the whole turn ends.
  assert agent._current_on_event is None


def test_prefill_memory_guard_auto_compacts_at_most_once():
  """If the prompt is still rejected after one auto-compact, surface the
  error instead of compacting or retrying again."""
  from nemo.claude_turn import PrefillMemoryGuardError

  agent, asyncio, _mock = _prefill_guard_agent()
  rwrc_prompts: list[str] = []
  compact_prompts: list[str] = []

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    rwrc_prompts.append(prompt)
    raise PrefillMemoryGuardError("prefill memory guard rejected")

  async def fake_run_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                           steer_probe=None, resumed=False):
    compact_prompts.append(prompt)
    return (0.0, {})

  agent._sdk.run_turn_with_reconnect = fake_rwrc
  agent._sdk.run_turn = fake_run_turn

  with pytest.raises(PrefillMemoryGuardError):
    asyncio.run(agent.run_turn("oversized", on_event=lambda _e: None))

  assert compact_prompts == ["/compact"]
  assert rwrc_prompts == ["oversized", "oversized"]


def test_failed_auto_compact_surfaces_the_original_guard_error():
  from nemo.claude_turn import PrefillMemoryGuardError

  agent, asyncio, _mock = _prefill_guard_agent()
  rwrc_prompts: list[str] = []

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    rwrc_prompts.append(prompt)
    raise PrefillMemoryGuardError("prefill memory guard rejected")

  async def fake_run_turn(prompt, on_event, stale_tasks=None, is_paused=None,
                           steer_probe=None, resumed=False):
    raise RuntimeError("compact request failed")

  agent._sdk.run_turn_with_reconnect = fake_rwrc
  agent._sdk.run_turn = fake_run_turn

  with pytest.raises(PrefillMemoryGuardError, match="prefill memory guard"):
    asyncio.run(agent.run_turn("oversized", on_event=lambda _e: None))
  # Original prompt is NOT retried when compacting failed.
  assert rwrc_prompts == ["oversized"]


def test_control_without_the_compact_step_the_guard_error_is_not_retried():
  """Permanent control: if the auto-compact step is disabled, the guard error
  surfaces immediately and the original prompt is never retried."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.claude_turn import PrefillMemoryGuardError

  agent, asyncio, mock = _prefill_guard_agent()
  rwrc_prompts: list[str] = []

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                       options_factory=None, max_attempts=3, is_paused=None,
                       steer_probe=None):
    rwrc_prompts.append(prompt)
    raise PrefillMemoryGuardError("prefill memory guard rejected")

  async def disabled_compact(self, wrapped, compact_sink, is_paused):
    raise RuntimeError("auto-compact disabled")

  agent._sdk.run_turn_with_reconnect = fake_rwrc

  with mock.patch.object(ClaudeCodingAgent, "_compact_for_prefill_guard",
                         disabled_compact):
    with pytest.raises(PrefillMemoryGuardError):
      asyncio.run(agent.run_turn("oversized", on_event=lambda _e: None))

  assert rwrc_prompts == ["oversized"]


# ---------------------------------------------------------------------------
# Steering: fold a follow-up into the RUNNING SDK turn via client.query()
# ---------------------------------------------------------------------------

def _steer_agent():
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._current_on_event = None
  agent._sdk = mock.MagicMock()
  return agent


def test_supports_steering_true():
  assert _steer_agent().supports_steering() is True


def test_steer_injects_when_turn_running():
  import asyncio
  from unittest import mock
  agent = _steer_agent()
  # A live turn ⇒ _current_on_event is set; steer folds the STRIPPED text in.
  agent._current_on_event = lambda _e: None
  agent._sdk.steer = mock.AsyncMock(return_value=True)

  assert asyncio.run(agent.steer("  also update the README\n")) is True
  agent._sdk.steer.assert_awaited_once_with("also update the README")


def test_steer_declines_when_no_turn_running():
  import asyncio
  from unittest import mock
  agent = _steer_agent()
  # No turn in flight ⇒ injecting would START a new turn (the queue's job),
  # so steer declines and the host queues the message.
  agent._current_on_event = None
  agent._sdk.steer = mock.AsyncMock(return_value=True)

  assert asyncio.run(agent.steer("hello")) is False
  agent._sdk.steer.assert_not_awaited()


def test_steer_declines_empty_text():
  import asyncio
  from unittest import mock
  agent = _steer_agent()
  agent._current_on_event = lambda _e: None
  agent._sdk.steer = mock.AsyncMock(return_value=True)

  assert asyncio.run(agent.steer("   ")) is False
  agent._sdk.steer.assert_not_awaited()


def test_steer_returns_false_when_sdk_declines():
  import asyncio
  from unittest import mock
  agent = _steer_agent()
  agent._current_on_event = lambda _e: None
  # e.g. client gone mid-turn — SDKThread.steer returns False.
  agent._sdk.steer = mock.AsyncMock(return_value=False)

  assert asyncio.run(agent.steer("do the thing")) is False


def test_default_trailing_note_is_empty():
  """CodingAgent default (non-Claude adapter) returns no note."""
  from nemo.coding_agent import CodingAgent

  class _Stub(CodingAgent):
    async def run_turn(self, prompt, on_event):
      return 0.0, {}
    async def interrupt(self): pass
    async def start(self, project_dir, model, resume=""): pass
    async def reset(self, project_dir, model, resume=""): pass
    async def stop(self): pass

  assert _Stub().trailing_note("some-session") == ""


# ---------------------------------------------------------------------------
# Resume fallback: bundled claude exit-1 → drop resume + retry once
# ---------------------------------------------------------------------------

def test_is_resume_unrecoverable_walks_cause_chain():
  """ProcessError(exit_code=1) wrapped in SDKThread's RuntimeError must
  still be detected as a resume-class failure."""
  from nemo.claude_agent import _is_resume_unrecoverable

  class FakeProcessError(Exception):
    def __init__(self, msg, exit_code):
      super().__init__(msg)
      self.exit_code = exit_code

  inner = FakeProcessError("Command failed with exit code 1", 1)
  inner.__class__.__name__ = "ProcessError"
  outer = RuntimeError("SDK connect failed after 5 attempts")
  outer.__cause__ = inner
  assert _is_resume_unrecoverable(outer) is True

  # exit_code other than 1 → real bug, must propagate.
  inner_137 = FakeProcessError("killed", 137)
  inner_137.__class__.__name__ = "ProcessError"
  outer_137 = RuntimeError("...")
  outer_137.__cause__ = inner_137
  assert _is_resume_unrecoverable(outer_137) is False

  # No chain at all → no false positive on plain RuntimeError.
  assert _is_resume_unrecoverable(RuntimeError("network unreachable")) is False


def test_is_resume_unrecoverable_matches_text_fallback():
  """Older SDK versions surface exit-1 via plain RuntimeError text
  (no chained ProcessError). Match by message as a backup."""
  from nemo.claude_agent import _is_resume_unrecoverable

  assert _is_resume_unrecoverable(
    RuntimeError("CLI exited during connect: rc=1 — Command failed with exit code 1"),
  ) is True
  # Unrelated exit code text → False.
  assert _is_resume_unrecoverable(
    RuntimeError("Command failed with exit code 137"),
  ) is False


def _bare_claude_agent():
  """Construct a ClaudeCodingAgent without running __init__.

  __init__ pulls in claude_agent_sdk indirectly through SDKThread
  start; the resume-fallback tests don't need any of that, they just
  exercise start()'s try/except. Match the pattern used elsewhere in
  this file (test_run_turn_seeds_options_factory etc).
  """
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._on_idle_event = None  # start()/reset() re-arm the idle drain with it
  agent._sdk_started = True
  agent._stale_tasks = set()
  agent._live_monitors = set()
  agent._project_dir = ""
  agent._model = ""
  agent._latest_session_id = ""
  agent._options = None
  # Fork-mode attrs normally set by __init__ (bypassed here); start() reads
  # them on the non-fork path too (all no-ops when _read_only is False).
  agent._read_only = False
  agent._scratch_dir = ""
  agent._fork_parent_id = ""
  return agent


def test_start_falls_back_when_resume_unrecoverable():
  """Bundled claude exit-1 on resume → claude_agent rebuilds options
  with resume="" and retries once. Daemon stays alive."""
  import asyncio
  from unittest import mock

  agent = _bare_claude_agent()

  build_calls: list[str] = []
  create_calls: list[object] = []

  def fake_build(_proj, _model, resume=""):
    build_calls.append(resume)
    return f"OPTIONS(resume={resume!r})"

  attempts = {"n": 0}

  async def fake_create(opts):
    create_calls.append(opts)
    attempts["n"] += 1
    if attempts["n"] == 1:
      class _ProcessError(Exception):
        def __init__(self):
          super().__init__("Command failed with exit code 1")
          self.exit_code = 1
      _ProcessError.__name__ = "ProcessError"
      err = RuntimeError("SDK connect failed after 5 attempts")
      err.__cause__ = _ProcessError()
      raise err
    return None

  agent._sdk = mock.MagicMock()
  agent._sdk.start = lambda: None
  agent._sdk.create_client = fake_create
  agent._build_options = fake_build  # type: ignore[assignment]

  asyncio.run(agent.start("/tmp/project", "claude-opus-4-7", resume="stale-uuid"))

  # First build with the stale resume id, second build with empty
  # (fallback path).
  assert build_calls == ["stale-uuid", ""], build_calls
  # create_client called twice — first failed, second succeeded.
  assert len(create_calls) == 2
  # _latest_session_id reset to "" after fallback so the rest of the
  # adapter doesn't keep handing the bad id around.
  assert agent._latest_session_id == ""


def test_start_propagates_non_resume_failures():
  """Network errors / SDK bugs must NOT trigger the resume fallback —
  daemon should fail loudly so the operator sees the real cause."""
  import asyncio
  from unittest import mock

  agent = _bare_claude_agent()

  async def fake_create(_opts):
    raise RuntimeError("ECONNREFUSED 127.0.0.1:1234")

  agent._sdk = mock.MagicMock()
  agent._sdk.start = lambda: None
  agent._sdk.create_client = fake_create
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  raised: list[BaseException] = []
  try:
    asyncio.run(agent.start("/tmp/project", "claude-opus-4-7", resume="abc"))
  except BaseException as exc:
    raised.append(exc)
  assert raised and "ECONNREFUSED" in str(raised[0])


def test_start_does_not_retry_when_no_resume():
  """If no resume id was set, an exit-1 failure isn't a resume problem
  — propagate. Otherwise we'd hide every CLI-startup bug."""
  import asyncio
  from unittest import mock

  agent = _bare_claude_agent()

  attempts = {"n": 0}

  async def fake_create(_opts):
    attempts["n"] += 1
    class _ProcessError(Exception):
      def __init__(self):
        super().__init__("Command failed with exit code 1")
        self.exit_code = 1
    _ProcessError.__name__ = "ProcessError"
    err = RuntimeError("SDK connect failed after 5 attempts")
    err.__cause__ = _ProcessError()
    raise err

  agent._sdk = mock.MagicMock()
  agent._sdk.start = lambda: None
  agent._sdk.create_client = fake_create
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  raised = False
  try:
    asyncio.run(agent.start("/tmp/project", "claude-opus-4-7", resume=""))
  except RuntimeError:
    raised = True
  assert raised
  # Single attempt, no retry — there's no resume id to drop.
  assert attempts["n"] == 1


def test_start_arms_the_idle_drainer():
  """The between-turn drainer is only useful if ``start()`` arms it.

  At daemon boot the host calls ``set_idle_notifier()`` BEFORE ``start()``
  (there is no SDK thread yet, so that call cannot arm anything by itself).
  ``start()`` is therefore the only place the drainer gets created — if it
  forgets, every background completion / Monitor fire is consumed (or, if
  the drainer also never starts, buffered) and never reaches the user for
  the daemon's whole life.
  """
  from unittest import mock

  agent = _bare_claude_agent()
  handler = lambda _ev: None  # noqa: E731
  agent._on_idle_event = handler
  agent._sdk = mock.MagicMock()
  agent._sdk.start = lambda: None
  agent._sdk.create_client = mock.AsyncMock()
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  asyncio.run(agent.start("/tmp/project", "claude-opus-4-7"))

  # The drainer is armed with the adapter's observing sink, which must both
  # track task state and hand every event to the host handler.
  armed = agent._sdk.start_idle_drain.call_args.args[0]
  seen: list[object] = []
  agent._on_idle_event = seen.append
  ev = object()
  armed(ev)
  assert seen == [ev]


def test_reset_restarts_the_idle_drainer():
  """A reconnect must REPLACE the drain task, not merely re-arm it.

  The old task is parked on a receive future belonging to the client that was
  just closed. It is not ``done()``, so the lazy arm path leaves it exactly
  where it is and idle delivery dies silently for the rest of the daemon's
  life (2026-10-28: a Monitor fired every 15 minutes for hours, every event
  queued unread, not one card reached Lark). ``reset()`` must therefore pass
  ``restart=True``; nothing else in the adapter can recover a parked task.
  """
  from unittest import mock

  agent = _bare_claude_agent()
  handler = lambda _ev: None  # noqa: E731
  agent._on_idle_event = handler
  agent._sdk = mock.MagicMock()
  agent._sdk.reconnect = mock.AsyncMock()
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  asyncio.run(agent.reset("/tmp/project", "claude-opus-4-7", resume="sid"))

  kwargs = agent._sdk.start_idle_drain.call_args.kwargs
  assert kwargs["restart"] is True
  # The drainer must be able to name the watch a fire belongs to — a fire
  # carries no task id on the stream (see _next_idle_fire_task_id).
  assert kwargs["task_id_source"] == agent._next_idle_fire_task_id
  armed = agent._sdk.start_idle_drain.call_args.args[0]
  seen: list[object] = []
  agent._on_idle_event = seen.append
  ev = object()
  armed(ev)
  assert seen == [ev]


def test_set_idle_notifier_stores_and_arms_with_the_handler():
  """Before ``start()`` the SDK thread does not exist, so set_idle_notifier
  can only record the handler; ``start()`` reads that attribute. After a
  start it must arm immediately with the same handler."""
  from unittest import mock

  agent = _bare_claude_agent()
  agent._sdk = mock.MagicMock()
  handler = lambda _ev: None  # noqa: E731

  agent.set_idle_notifier(handler)

  assert agent._on_idle_event is handler
  armed = agent._sdk.start_idle_drain.call_args.args[0]
  seen: list[object] = []
  agent._on_idle_event = seen.append
  ev = object()
  armed(ev)
  assert seen == [ev]


def _make_process_error_exc():
  """Helper: ProcessError(exit_code=1) chained under a RuntimeError."""
  class _ProcessError(Exception):
    def __init__(self):
      super().__init__("Command failed with exit code 1")
      self.exit_code = 1
  _ProcessError.__name__ = "ProcessError"
  err = RuntimeError("SDK connect failed after 5 attempts")
  err.__cause__ = _ProcessError()
  return err


def _bare_reset_agent():
  """Construct a ClaudeCodingAgent ready for reset() tests."""
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._on_idle_event = None  # reset() re-arms the idle drain with it
  agent._stale_tasks = set()
  agent._live_monitors = set()
  agent._project_dir = ""
  agent._model = ""
  agent._latest_session_id = ""
  agent._options = None
  return agent


def test_reset_falls_back_when_resume_unrecoverable():
  """reset() must drop the stale resume and retry once when exit-1 on reconnect."""
  import asyncio
  from unittest import mock

  agent = _bare_reset_agent()

  build_calls: list[str] = []
  reconnect_calls: list[object] = []

  def fake_build(_proj, _model, resume=""):
    build_calls.append(resume)
    return f"OPTIONS(resume={resume!r})"

  attempts = {"n": 0}

  async def fake_reconnect(opts):
    reconnect_calls.append(opts)
    attempts["n"] += 1
    if attempts["n"] == 1:
      raise _make_process_error_exc()

  agent._sdk = mock.MagicMock()
  agent._sdk.reconnect = fake_reconnect
  agent._build_options = fake_build  # type: ignore[assignment]

  asyncio.run(agent.reset("/tmp/project", "deepseek-v4-flash", resume="stale-uuid"))

  assert build_calls == ["stale-uuid", ""], build_calls
  assert len(reconnect_calls) == 2
  assert agent._latest_session_id == ""


def test_reset_propagates_non_resume_failures():
  """Network errors on reset() must NOT trigger the resume fallback."""
  import asyncio
  from unittest import mock

  agent = _bare_reset_agent()

  async def fake_reconnect(_opts):
    raise RuntimeError("ECONNREFUSED 127.0.0.1:1234")

  agent._sdk = mock.MagicMock()
  agent._sdk.reconnect = fake_reconnect
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  raised: list[BaseException] = []
  try:
    asyncio.run(agent.reset("/tmp/project", "deepseek-v4-flash", resume="uuid"))
  except BaseException as exc:
    raised.append(exc)
  assert raised and "ECONNREFUSED" in str(raised[0])


def test_reset_does_not_retry_when_no_resume():
  """exit-1 on reset() with no resume id must propagate, not silently retry."""
  import asyncio
  from unittest import mock

  agent = _bare_reset_agent()
  attempts = {"n": 0}

  async def fake_reconnect(_opts):
    attempts["n"] += 1
    raise _make_process_error_exc()

  agent._sdk = mock.MagicMock()
  agent._sdk.reconnect = fake_reconnect
  agent._build_options = lambda *_a, **_k: "OPTIONS"  # type: ignore[assignment]

  raised = False
  try:
    asyncio.run(agent.reset("/tmp/project", "deepseek-v4-flash", resume=""))
  except RuntimeError:
    raised = True
  assert raised
  assert attempts["n"] == 1


# ---------------------------------------------------------------------------
# /btw side questions
# ---------------------------------------------------------------------------


def test_default_side_question_is_empty():
  """Non-Claude adapters inherit the no-op: side questions unsupported."""
  import asyncio
  from nemo.coding_agent import CodingAgent

  class _Stub(CodingAgent):
    async def run_turn(self, prompt, on_event):
      return 0.0, {}
    async def interrupt(self): pass
    async def start(self, project_dir, model, resume=""): pass
    async def reset(self, project_dir, model, resume=""): pass
    async def stop(self): pass

  assert asyncio.run(_Stub().side_question("hi", "sess")) == ""


def _btw_claude_agent():
  """Bare ClaudeCodingAgent with just the attrs side_question reads.

  Distinct from _bare_claude_agent above (which targets start()'s
  resume-fallback path) — do NOT merge the two; that earlier collision
  silently shadowed the start() helper and broke its tests.
  """
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = "/proj"
  agent._model = "claude-opus-4-7"
  agent._chat_id = "chat-1"
  agent._system_prompt = ""
  agent._endpoint = EndpointConfig()
  # Fork-mode attrs _build_env reads (a /btw side question runs with the main
  # agent's config — not a fork, so no reply-thread file).
  agent._read_only = False
  agent._scratch_dir = ""
  return agent


def test_side_question_without_session_runs_fresh(monkeypatch):
  """First message of a session: no sdk_session_id yet. /btw must still
  answer (Claude Code's does) — from a FRESH session, i.e. NO resume and
  NO fork_session (forking nothing is meaningless), but still read-only."""
  import asyncio
  import claude_agent_sdk as sdk

  captured: dict[str, object] = {}

  async def fake_query(*, prompt, options=None, transport=None):
    captured["options"] = options
    yield sdk.AssistantMessage(
      content=[sdk.TextBlock(text="fresh answer")], model="m")
    yield sdk.ResultMessage(
      subtype="success", duration_ms=1, duration_api_ms=1,
      is_error=False, num_turns=1, session_id="fresh")

  monkeypatch.setattr(sdk, "query", fake_query)

  agent = _btw_claude_agent()
  answer = asyncio.run(agent.side_question("hello?", ""))

  assert answer == "fresh answer"
  opts = captured["options"]
  assert getattr(opts, "resume", None) in (None, "")
  assert getattr(opts, "fork_session", False) is False
  assert opts.allowed_tools == []
  # >1: read-only rests on the empty allow-list, not the turn cap; a cap
  # of 1 starves agentic models that burn turns on blocked tool calls.
  assert opts.max_turns > 1


def test_side_question_requires_project_dir():
  """Hard guard: no project dir means the adapter isn't initialised."""
  import asyncio
  agent = _btw_claude_agent()
  agent._project_dir = ""
  assert asyncio.run(agent.side_question("q", "sess")) == ""


def test_side_question_forks_resumes_and_is_readonly(monkeypatch):
  """The side query must resume the live session for context but fork it
  (so the answer never enters real history), with no tools and a single
  turn. Asserts the options Nemo hands the SDK enforce exactly that."""
  import asyncio
  import claude_agent_sdk as sdk

  captured: dict[str, object] = {}

  async def fake_query(*, prompt, options=None, transport=None):
    captured["prompt"] = prompt
    captured["options"] = options
    yield sdk.AssistantMessage(
      content=[sdk.TextBlock(text="It was config.toml.")], model="m")
    yield sdk.ResultMessage(
      subtype="success", duration_ms=1, duration_api_ms=1,
      is_error=False, num_turns=1, session_id="forked-throwaway")

  monkeypatch.setattr(sdk, "query", fake_query)

  agent = _btw_claude_agent()
  answer = asyncio.run(agent.side_question("which file?", "live-session"))

  assert answer == "It was config.toml."
  assert captured["prompt"] == "which file?"
  opts = captured["options"]
  assert opts.resume == "live-session"
  assert opts.fork_session is True
  assert opts.allowed_tools == []
  # >1: read-only rests on the empty allow-list, not the turn cap; a cap
  # of 1 starves agentic models that burn turns on blocked tool calls.
  assert opts.max_turns > 1
  assert "Bash" in opts.disallowed_tools and "Write" in opts.disallowed_tools


def test_side_question_survives_sdk_error(monkeypatch):
  import asyncio
  import claude_agent_sdk as sdk

  async def boom(*, prompt, options=None, transport=None):
    raise RuntimeError("connect failed")
    yield  # pragma: no cover — make this an async generator

  monkeypatch.setattr(sdk, "query", boom)
  agent = _btw_claude_agent()
  answer = asyncio.run(agent.side_question("q", "sess"))
  assert answer.startswith("⚠️ btw failed:")


def test_side_question_closes_generator_in_task(monkeypatch):
  """Regression: a daemon crash came from the SDK query generator being
  finalised across tasks on the host loop (anyio "exit cancel scope in a
  different task"). side_question must drive + explicitly aclose() the
  generator itself (on its own worker loop), never leaking it to GC."""
  import asyncio
  import claude_agent_sdk as sdk

  closed = {"v": False}

  class _Gen:
    def __aiter__(self):
      return self

    async def __anext__(self):
      yielded = getattr(self, "_done", False)
      if yielded:
        raise StopAsyncIteration
      self._done = True
      return sdk.ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1,
        is_error=False, num_turns=1, session_id="s")

    async def aclose(self):
      closed["v"] = True

  def fake_query(*, prompt, options=None, transport=None):
    return _Gen()

  monkeypatch.setattr(sdk, "query", fake_query)
  agent = _btw_claude_agent()
  answer = asyncio.run(agent.side_question("q", "sess"))
  assert closed["v"] is True, "generator was not explicitly aclose()d"
  assert "btw failed" not in answer


def test_fork_build_env_exports_reply_thread_file(tmp_path):
  """A read-only fork exports NEMO_REPLY_THREAD_FILE so nemo-send can reply
  into the fork's sub-thread; a non-fork agent does not."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._chat_id = "oc_chat"
  agent._endpoint = EndpointConfig()
  agent._read_only = True
  agent._scratch_dir = str(tmp_path / "scratch")
  os.makedirs(agent._scratch_dir, exist_ok=True)

  env = agent._build_env(str(tmp_path), "model-x")
  expected = os.path.join(agent._scratch_dir, ".nemo_reply_thread")
  assert env["NEMO_REPLY_THREAD_FILE"] == expected

  # Non-fork (main) agent: no thread file → nemo-send posts to the chat root.
  agent._read_only = False
  assert "NEMO_REPLY_THREAD_FILE" not in agent._build_env(str(tmp_path), "model-x")


def test_build_env_prepends_nemo_script_dir(tmp_path, monkeypatch):
  """The agent subprocess must be able to find nemo-vision / nemo-send even
  when the daemon's inherited PATH omits the pip --user scripts dir. Regression
  for the deepseek group: nemo-vision was off the daemon PATH, so the text-only
  model could not run it and hallucinated the image contents instead."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  script_dir = tmp_path / "userbin"
  script_dir.mkdir()
  (script_dir / "nemo-vision").write_text("#!/bin/sh\n")
  monkeypatch.setattr(
    "nemo.claude_agent._nemo_script_dir", lambda: str(script_dir))
  monkeypatch.setenv("PATH", "/usr/bin:/bin")

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._chat_id = "oc_chat"
  agent._endpoint = EndpointConfig()
  agent._read_only = False
  agent._scratch_dir = ""

  env = agent._build_env(str(tmp_path), "model-x")
  assert env["PATH"].split(os.pathsep)[0] == str(script_dir)
  assert "/usr/bin" in env["PATH"]

  # Idempotent: already-present dir isn't duplicated.
  monkeypatch.setenv("PATH", f"{script_dir}{os.pathsep}/usr/bin")
  env2 = agent._build_env(str(tmp_path), "model-x")
  assert env2["PATH"].count(str(script_dir)) == 1


def test_build_env_disables_prompt_caching_only_for_opted_in_endpoints(tmp_path):
  """opencode.ai's pay-as-you-go inference path 400s on the CLI's
  cache_control blocks; the preset opts that endpoint into
  DISABLE_PROMPT_CACHING while other providers keep their prompt cache."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._chat_id = "oc_chat"
  agent._read_only = False
  agent._scratch_dir = ""
  agent._endpoint = EndpointConfig(
    base_url="https://opencode.ai/inference/anthropic",
    api_key="sk-payg",
    anthropic_auth="api_key",
    disable_prompt_caching=True,
  )
  env = agent._build_env(str(tmp_path), "deepseek-v4.1-flash")
  assert env["DISABLE_PROMPT_CACHING"] == "1"
  # Control: the default endpoint config must NOT disable caching. The key is
  # present but blank — that empty value is what overrides any switch the SDK
  # would otherwise merge in from os.environ (see the test below).
  agent._endpoint = EndpointConfig(
    base_url="https://api.deepseek.com/anthropic", api_key="k")
  assert not agent._build_env(
    str(tmp_path), "deepseek-v4-pro").get("DISABLE_PROMPT_CACHING")


def test_build_env_overrides_a_leaked_prompt_caching_switch(tmp_path, monkeypatch):
  """The SDK merges os.environ under options.env, so a DISABLE_PROMPT_CACHING*
  left in the daemon's environment (stale shell export, or inherited from a
  parent chat whose gateway opts out) silently turns caching off for every
  model. The endpoint's config must be authoritative: blank the switch for a
  default endpoint, keep it for one that opts out."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  monkeypatch.setenv("DISABLE_PROMPT_CACHING", "1")
  monkeypatch.setenv("DISABLE_PROMPT_CACHING_HAIKU", "1")

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._chat_id = "oc_chat"
  agent._read_only = False
  agent._scratch_dir = ""
  agent._endpoint = EndpointConfig(
    base_url="http://127.0.0.1:8000", api_key="blacktree@")

  env = agent._build_env(str(tmp_path), "Qwen4-35B-A3B-oQ8e-mtp")
  # Blank, not absent: the empty string is what overrides the SDK's merge,
  # and Claude Code treats any non-empty value as "caching off".
  assert env["DISABLE_PROMPT_CACHING"] == ""
  assert env["DISABLE_PROMPT_CACHING_HAIKU"] == ""

  # The endpoint-level opt-out still wins.
  agent._endpoint = EndpointConfig(
    base_url="https://opencode.ai/inference/anthropic",
    api_key="sk-payg",
    anthropic_auth="api_key",
    disable_prompt_caching=True,
  )
  env = agent._build_env(str(tmp_path), "deepseek-v4.1-flash")
  assert env["DISABLE_PROMPT_CACHING"] == "1"


def _fake_cli(path, version: str):
  """Write an executable stub that prints `<version> (Claude Code)`."""
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
  path.chmod(0o755)
  return str(path)


def testresolve_claude_cli_prefers_newer_system_cli(tmp_path, monkeypatch):
  """The SDK returns its bundled CLI before ever consulting PATH, so a stale
  bundle wins even when a newer `claude` is installed — and a CLI older than
  the running model mis-names it (self-reported "Opus 4.5" on claude-opus-5,
  hardcoded "Co-Authored-By: Claude Opus 4.6" in commits). Pick by version."""
  import nemo.claude_agent as ca

  sdk_pkg = tmp_path / "sdk"
  bundled = _fake_cli(sdk_pkg / "_bundled" / "claude", "2.1.81")
  newer = _fake_cli(tmp_path / "bin" / "claude", "2.1.220")

  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _FakeSdkModule(sdk_pkg))
  monkeypatch.setattr(ca.shutil, "which", lambda name: newer)
  monkeypatch.setattr(ca.Path, "home", staticmethod(lambda: tmp_path / "home"))

  ca.resolve_claude_cli.cache_clear()
  try:
    assert ca.resolve_claude_cli() == ca.ClaudeCliSelection(newer, (2, 1, 220), "PATH")
  finally:
    ca.resolve_claude_cli.cache_clear()

  assert ca._cli_version(bundled) == (2, 1, 81)
  assert ca._cli_version(newer) == (2, 1, 220)


def testresolve_claude_cli_keeps_bundled_when_it_is_newest(tmp_path, monkeypatch):
  """Don't downgrade: a stale system install must not beat a newer bundle."""
  import nemo.claude_agent as ca

  sdk_pkg = tmp_path / "sdk"
  bundled = _fake_cli(sdk_pkg / "_bundled" / "claude", "2.1.220")
  _fake_cli(tmp_path / "bin" / "claude", "2.0.9")

  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _FakeSdkModule(sdk_pkg))
  monkeypatch.setattr(
    ca.shutil, "which", lambda name: str(tmp_path / "bin" / "claude"))
  monkeypatch.setattr(ca.Path, "home", staticmethod(lambda: tmp_path / "home"))

  ca.resolve_claude_cli.cache_clear()
  try:
    assert ca.resolve_claude_cli() == ca.ClaudeCliSelection(bundled, (2, 1, 220), "SDK bundle")
  finally:
    ca.resolve_claude_cli.cache_clear()


def test_claude_startup_version_failure_uses_stderr_without_replacing_other_errors():
  import nemo.claude_agent as ca

  agent = ca.ClaudeCodingAgent.__new__(ca.ClaudeCodingAgent)
  agent._options = object()
  generic = RuntimeError("Command failed with exit code 1")

  async def failing_connect(_):
    agent._record_stderr("sdk-stderr", "This operation requires a newer version of Claude Code.")
    raise generic

  agent._sdk = mock.Mock(create_client=failing_connect)
  with pytest.raises(ca._ClaudeVersionError, match="Update your local Claude Code") as caught:
    asyncio.run(agent._connect_with_version_hint())
  assert caught.value.__cause__ is generic
  assert not ca._is_resume_unrecoverable(caught.value)

  agent._sdk.create_client = mock.AsyncMock(side_effect=RuntimeError("could not authenticate"))
  with pytest.raises(RuntimeError, match="could not authenticate") as caught:
    asyncio.run(agent._connect_with_version_hint())
  assert type(caught.value) is RuntimeError


def test_claude_version_failure_finds_sdk_requirement_in_exception_chain():
  import nemo.claude_agent as ca

  agent = ca.ClaudeCodingAgent.__new__(ca.ClaudeCodingAgent)
  failure = RuntimeError("initialization failed")
  failure.__cause__ = RuntimeError("This feature requires Claude Agent SDK 0.1.60 or later.")
  with pytest.raises(ca._ClaudeVersionError, match=r"Nemo release with a newer SDK"):
    agent._explain_version_error(failure)


def test_cli_version_unparseable_is_empty(tmp_path):
  """A missing / broken binary must not crash resolution."""
  import nemo.claude_agent as ca

  assert ca._cli_version(str(tmp_path / "nope")) == ()
  broken = _fake_cli(tmp_path / "broken", "not-a-version")
  assert ca._cli_version(broken) == ()


class _FakeSdkModule:
  """Stand-in for the claude_agent_sdk package (only __file__ is read)."""

  def __init__(self, pkg_dir):
    self.__file__ = str(pkg_dir / "__init__.py")


def test_every_sdk_options_site_pins_cli_path():
  """Static guard: any ClaudeAgentOptions payload (identified by carrying both
  cwd= and model=) must also pass cli_path, or that code path silently falls
  back to the SDK's bundled CLI. Covers main / fork / btw / digest at once, so
  a future builder can't forget it."""
  import ast
  import pathlib

  src = pathlib.Path(ca_module_path()).read_text()
  sites = []
  for node in ast.walk(ast.parse(src)):
    if not isinstance(node, ast.Call):
      continue
    kwargs = [k.arg for k in node.keywords]
    if "cwd" in kwargs and "model" in kwargs:
      sites.append((node.lineno, "cli_path" in kwargs))
  assert len(sites) >= 4, f"expected the 4 known options sites, found {sites}"
  missing = [line for line, has in sites if not has]
  assert not missing, f"ClaudeAgentOptions payload without cli_path at line(s) {missing}"


def ca_module_path() -> str:
  import nemo.claude_agent as ca
  return ca.__file__


def test_build_options_pins_resolved_cli(tmp_path, monkeypatch):
  """The live main / fork builders hand the resolved CLI to the SDK."""
  import nemo.claude_agent as ca
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  import nemo.db

  pinned = str(tmp_path / "bin" / "claude")
  monkeypatch.setattr(ca, "resolve_claude_cli", lambda: ca.ClaudeCliSelection(pinned))
  monkeypatch.setattr(nemo.db, "DB_BASE", str(tmp_path / "dbs"))

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._chat_id = "oc_chat"
  agent._endpoint = EndpointConfig()
  agent._read_only = False
  agent._scratch_dir = ""
  agent._model = "claude-opus-5"
  agent._project_dir = str(tmp_path)
  agent._effort = ""
  agent._permission_mode = "bypassPermissions"
  agent._credentials = None
  agent._db = None
  agent._channel = None
  agent._fork_parent_id = ""
  agent._system_prompt = ""

  # _build_options grabs the running loop for the askq handler.
  async def _run():
    assert agent._build_options(str(tmp_path), "claude-opus-5").cli_path == pinned

    agent._read_only = True
    agent._scratch_dir = str(tmp_path / "scratch")
    os.makedirs(agent._scratch_dir, exist_ok=True)
    assert agent._build_options(str(tmp_path), "claude-opus-5").cli_path == pinned

  asyncio.run(_run())


def test_fork_bind_reply_anchor_writes_file(tmp_path):
  """bind_reply_anchor persists the anchor where _build_env points nemo-send."""
  import asyncio
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._scratch_dir = str(tmp_path / "scratch")
  os.makedirs(agent._scratch_dir, exist_ok=True)

  asyncio.run(agent.bind_reply_anchor("om_anchor_1"))
  with open(os.path.join(agent._scratch_dir, ".nemo_reply_thread")) as f:
    assert f.read() == "om_anchor_1"

  # No scratch dir (not a fork) → no-op, no crash.
  agent._scratch_dir = ""
  asyncio.run(agent.bind_reply_anchor("om_x"))


def test_build_agent_prompt_adds_vision_note_for_textonly_model():
  """A text-only model (deepseek/kimi) with a vision helper gets the standing
  nemo-vision note in its SYSTEM PROMPT — once, not per message."""
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "deepseek-v4-pro[1m]"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=False, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  assert "nemo-vision" in prompt
  assert "running inside Nemo" in prompt  # base prompt still present


def test_build_agent_prompt_no_vision_note_for_vision_model():
  """A vision-capable model (Claude's own) gets no note — it sees images."""
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "claude-opus-4-7"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=True, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  assert "nemo-vision" not in prompt


def test_build_agent_prompt_forbids_repl_only_cron_tools():
  """The model must not promise a schedule: CronCreate registers and never
  ticks here (2026-10-27). The prompt points at the one thing that works."""
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "claude-opus-4-7"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=True, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  assert "CronCreate" in prompt
  assert "never ticks" in prompt
  assert "Monitor" in prompt


def test_build_agent_prompt_ties_a_watch_to_the_daemon_that_runs_it():
  """The prompt must describe the executor the hook actually enforces.

  A watch is now a daemon-owned process (nemo/watches.py): the Monitor call is
  denied, the host streams the output, and the stop path is a file touch. A
  prompt still telling the model to KillShell a CLI task would leave every
  watch unstoppable, and one that omitted the streaming semantics would make
  the model relay polls the card already shows (2026-11-06, oc_9540cd47…).
  """
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "oc-deepseek-v4.1-flash"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=True, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  assert "daemon-owned process" in prompt
  assert "intercepted and denied" in prompt
  assert "must NOT relay poll output" in prompt
  assert "touch ~/.nemo/watches/" in prompt
  assert "survive /clear and CLI reconnects" in prompt


def test_build_agent_prompt_ties_the_report_cadence_to_the_echo():
  """One poll must equal one report (2026-10-30, oc_956058b1…).

  The card's footer is rendered from the LAST `sleep` in the Monitor command
  (`cards.monitor_cadence`), so a loop that sleeps 60 and only echoes every
  10th iteration advertises "每 1 分钟检查一次" while the user sees a card
  update every 10 minutes — and concludes the watch is dead. The prompt must
  forbid gating the echo behind a counter."""
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "oc-deepseek-v4.1-flash"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=True, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  assert "ONE POLL = ONE REPORT" in prompt
  assert "LAST `sleep`" in prompt
  assert "% 10" in prompt  # names the exact shape it forbids


def test_build_agent_prompt_forbids_promising_a_watch_it_did_not_arm():
  """A narrated watch that was never armed is a lie (2026-11-17, oc_283ee413…).

  Asked to add a merge label, the model finished with "我盯着，有结果告诉你"
  having called no tool that could ever wake it; nothing was watching, and the
  user only got an answer after asking again ("你给我盯一下"), which armed the
  first and only watch of that conversation. Nothing in the daemon can detect
  the intent behind a sentence, so the contract lives in the prompt: arming is
  the announcement, and `Monitor` being a deferred tool (ToolSearch first) is
  named so the extra call is not what talk itself out of it."""
  from unittest import mock
  from nemo.agent_factory import MediaVision
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._model = "oc-deepseek-v4.1-flash"
  agent._system_prompt = ""
  with mock.patch("nemo.agent_factory.model_media_vision",
                  return_value=MediaVision(image=True, video=False)), \
       mock.patch("nemo.vision_cli.helper_available", return_value=True):
    prompt = agent._build_agent_prompt()
  # The rule, stated as a rule — not merely "use the Monitor tool".
  assert "a watch you did not arm does not exist" in prompt.lower()
  # Names the actual sentences the model wrote, so it can recognise itself.
  assert "我盯着" in prompt
  assert "有消息告诉你" in prompt
  # The deferral is a mechanical reason to skip the call; name the way through.
  assert "ToolSearch" in prompt and "select:Monitor" in prompt
  # It must say what will happen if it promises anyway: the user hears nothing.
  assert "nothing wakes you" in prompt.lower()


def _options_agent(tmp_path):
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  agent = ClaudeCodingAgent(
    {"app_id": "a", "app_secret": "b"}, "oc",
    mock.MagicMock(), mock.MagicMock())
  agent._project_dir = str(tmp_path)
  agent._model = "claude-opus-4-7"
  return agent


def _build_options_for_test(agent, tmp_path):
  # _build_options touches asyncio.get_event_loop() via the askq handler.
  async def go():
    return agent._build_options(str(tmp_path), "claude-opus-4-7")
  return asyncio.run(go())


def test_main_turn_options_deny_repl_only_cron_tools(tmp_path):
  """The main session must not expose the cron tools at all — the CLI accepts
  them and silently never fires. Names are literal on purpose: asserting
  against the constant would pass vacuously once the constant is emptied
  (which is exactly what the control below does)."""
  opts = _build_options_for_test(_options_agent(tmp_path), tmp_path)
  denied = set(opts.disallowed_tools or [])
  assert {"CronCreate", "CronList", "CronDelete", "ScheduleWakeup"} <= denied


def test_control_cron_deny_depends_on_the_shared_constant(
  tmp_path, monkeypatch,
):
  """Control: emptying the constant removes the deny, so the test above is
  actually reading the fix and not passing vacuously."""
  import nemo.claude_agent as ca
  monkeypatch.setattr(ca, "_CRON_DISALLOWED_TOOLS", [])
  opts = _build_options_for_test(_options_agent(tmp_path), tmp_path)
  denied = set(opts.disallowed_tools or [])
  assert not {"CronCreate", "CronList", "CronDelete", "ScheduleWakeup"} <= denied


# ---------------------------------------------------------------------------
# digest_transcript / shared one-shot query helper (mocked SDK)
# ---------------------------------------------------------------------------

import asyncio
import sys
import types
from unittest import mock

from nemo.claude_agent import ClaudeCodingAgent


class _FakeText:
  def __init__(self, text):
    self.text = text


class _FakeAssistant:
  def __init__(self, content):
    self.content = content


class _FakeResult:
  def __init__(self, subtype="success", is_error=False):
    self.subtype = subtype
    self.is_error = is_error


def _fake_sdk(script):
  """A stand-in ``claude_agent_sdk`` whose ``query`` yields ``script``.

  The one-shot helper does ``from claude_agent_sdk import (AssistantMessage,
  ResultMessage, TextBlock, query)`` and ``isinstance``-checks against those
  classes, so the fake exposes the same names and yields instances of them.
  """
  mod = types.ModuleType("claude_agent_sdk")
  mod.AssistantMessage = _FakeAssistant
  mod.TextBlock = _FakeText
  mod.ResultMessage = _FakeResult

  class _Opts:
    def __init__(self, **kw):
      self.kw = kw

  mod.ClaudeAgentOptions = _Opts

  def query(prompt, options):
    del prompt, options

    async def _gen():
      for m in script:
        yield m

    return _gen()

  mod.query = query
  return mod


def _digest_agent(tmp_path):
  agent = ClaudeCodingAgent(
    {"app_id": "a", "app_secret": "b"}, "oc", mock.MagicMock(), mock.MagicMock())
  agent._project_dir = str(tmp_path)
  agent._model = "claude-opus-4-7"
  return agent


def test_digest_transcript_returns_summary(tmp_path, monkeypatch):
  agent = _digest_agent(tmp_path)
  script = [
    _FakeAssistant([_FakeText("### Working on\n- the parser")]),
    _FakeResult(),
  ]
  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _fake_sdk(script))
  out = asyncio.run(agent.digest_transcript("/tmp/t.jsonl", "hint"))
  assert out == "### Working on\n- the parser"


def test_digest_transcript_empty_result_returns_blank(tmp_path, monkeypatch):
  agent = _digest_agent(tmp_path)
  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _fake_sdk([_FakeResult()]))
  assert asyncio.run(agent.digest_transcript("/tmp/t.jsonl", "hint")) == ""


def test_digest_transcript_unsupported_without_project_or_model(tmp_path, monkeypatch):
  agent = _digest_agent(tmp_path)
  agent._model = ""
  # No SDK should even be touched — returns "" up front.
  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _fake_sdk([]))
  assert asyncio.run(agent.digest_transcript("/tmp/t.jsonl", "hint")) == ""


def test_side_question_still_collects_text_via_shared_helper(tmp_path, monkeypatch):
  """Guards the side_question refactor onto the shared one-shot helper."""
  agent = _digest_agent(tmp_path)
  monkeypatch.setattr(agent, "_build_agent_prompt", lambda: "sys prompt")
  script = [
    _FakeAssistant([_FakeText("the answer")]),
    _FakeResult(),
  ]
  monkeypatch.setitem(sys.modules, "claude_agent_sdk", _fake_sdk(script))
  out = asyncio.run(agent.side_question("what?", ""))
  assert out == "the answer"


def _monitor_agent():
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._live_monitors = set()
  agent._endpoint = EndpointConfig()
  return agent


def test_pre_tool_use_denies_the_fourth_monitor():
  """At most 3 live Monitors; the deny reason must be actionable.

  The model can arm several in one response, so the ceiling has to be
  deterministic — a prompt line loses that race.
  """
  from nemo.claude_agent import MAX_LIVE_MONITORS

  assert MAX_LIVE_MONITORS == 3
  agent = _monitor_agent()
  for i in range(MAX_LIVE_MONITORS):
    out = asyncio.run(agent._on_pre_tool_use(
      {"tool_name": "Monitor", "tool_input": {"command": "tail -f x"}},
      "tu_1", None))
    assert out == {}, f"monitor #{i + 1} must be allowed"
    agent._live_monitors.add(f"task_{i}")

  denied = asyncio.run(agent._on_pre_tool_use(
    {"tool_name": "Monitor", "tool_input": {"command": "tail -f y"}},
    "tu_9", None))
  hook = denied["hookSpecificOutput"]
  assert hook["permissionDecision"] == "deny"
  assert "3" in hook["permissionDecisionReason"]
  # Tell the model HOW to free a slot, not just that it failed.
  assert "KillShell" in hook["permissionDecisionReason"]


def test_a_monitor_call_is_denied_and_handed_to_the_daemon():
  """The CLI must never spawn a watch (nemo/watches.py).

  As a CLI child, a watch's identity and lifecycle could only be
  reconstructed from CLI events — that is what produced mis-attributed
  reports and watches killed by their own notification (2026-11-06,
  oc_9540cd47…). The hook denies the call and hands its input to the host,
  which spawns the process itself; the model still decides WHAT to watch.
  """
  async def main() -> tuple[dict[str, object], list[dict[str, object]]]:
    from nemo.claude_agent import ClaudeCodingAgent
    agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
    agent._live_monitors = set()
    seen: list[dict[str, object]] = []
    tool_input = {
      "command": "while true; do date; sleep 10; done",
      "description": "构建进度", "timeout_ms": 600000,
    }

    async def armer(payload: dict[str, object]) -> tuple[bool, str]:
      seen.append(payload)
      return True, "已由 Nemo 直接接管执行：watch wdeadbeef"

    agent.set_watch_armer(armer, asyncio.get_running_loop())
    out = await agent._on_pre_tool_use(
      {"tool_name": "Monitor", "tool_input": tool_input}, "tu_mon", None)
    return out, seen

  out, seen = asyncio.run(main())
  hook = out["hookSpecificOutput"]
  assert hook["permissionDecision"] == "deny"
  assert "watch wdeadbeef" in hook["permissionDecisionReason"]
  assert seen == [{
    "command": "while true; do date; sleep 10; done",
    "description": "构建进度", "timeout_ms": 600000,
  }]


def test_control_without_the_armer_the_cli_would_run_the_watch():
  """Control for the test above: no armer → the CLI path (allow) is used.

  Without this the denial test could pass while the hook ignored the armer
  entirely, and the refactor would silently change nothing.
  """
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._live_monitors = set()
  with mock.patch.object(ClaudeCodingAgent, "_watch_armer", None):
    out = asyncio.run(agent._on_pre_tool_use(
      {"tool_name": "Monitor", "tool_input": {"command": "tail -f x"}},
      "tu_1", None))
  assert out == {}


def test_websearch_is_denied_on_a_gateway_endpoint(monkeypatch):
  """WebSearch is an Anthropic server tool; gateways answer it with FABRICATED
  results (2026-11-08: echoed tool calls / a submodel saying it has no search
  tool, both shaped exactly like real results). Deny and name the replacement.
  """
  from nemo.coding_agent import EndpointConfig

  monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
  agent = _monitor_agent()
  agent._endpoint = EndpointConfig(
    base_url="https://opencode.ai/zen/go", api_key="k")
  out = asyncio.run(agent._on_pre_tool_use(
    {"tool_name": "WebSearch", "tool_input": {"query": "x"}}, "tu_ws", None))
  hook = out["hookSpecificOutput"]
  assert hook["permissionDecision"] == "deny"
  assert "nemo-search" in hook["permissionDecisionReason"]
  assert "伪造" in hook["permissionDecisionReason"]


def test_websearch_is_allowed_on_anthropics_own_api(monkeypatch):
  from nemo.coding_agent import EndpointConfig

  monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
  agent = _monitor_agent()  # no base_url → the CLI's default (Anthropic)
  call = {"tool_name": "WebSearch", "tool_input": {"query": "x"}}
  assert asyncio.run(agent._on_pre_tool_use(call, "tu_1", None)) == {}
  agent._endpoint = EndpointConfig(base_url="https://api.anthropic.com")
  assert asyncio.run(agent._on_pre_tool_use(call, "tu_1", None)) == {}


def test_a_shell_exported_base_url_also_disables_websearch(monkeypatch):
  """_build_env lets ANTHROPIC_BASE_URL through when no endpoint is set."""
  monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
  agent = _monitor_agent()
  out = asyncio.run(agent._on_pre_tool_use(
    {"tool_name": "WebSearch", "tool_input": {"query": "x"}}, "tu_ws", None))
  assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_control_without_the_endpoint_guard_websearch_would_pass(monkeypatch):
  """Control: the denial comes from the endpoint check, not from the tool name.

  With the guard patched to "Anthropic", the same gateway request is allowed
  — i.e. removing the guard silently restores the fabricated-results bug.
  """
  from unittest import mock
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import EndpointConfig

  monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
  agent = _monitor_agent()
  agent._endpoint = EndpointConfig(base_url="https://opencode.ai/zen/go")
  with mock.patch.object(
      ClaudeCodingAgent, "_upstream_is_anthropic", return_value=True):
    out = asyncio.run(agent._on_pre_tool_use(
      {"tool_name": "WebSearch", "tool_input": {"query": "x"}}, "tu_ws", None))
  assert out == {}


def test_pre_tool_use_leaves_other_tools_alone():
  agent = _monitor_agent()
  agent._live_monitors = {"a", "b", "c", "d"}  # over the cap on purpose
  out = asyncio.run(agent._on_pre_tool_use(
    {"tool_name": "Bash", "tool_input": {"command": "ls"}}, "tu_1", None))
  assert out == {}


def test_finished_monitor_frees_its_slot():
  """A completed watch must not eat the cap forever."""
  from nemo.turn import TaskDoneEvent, TaskStartedEvent

  agent = _monitor_agent()
  agent._on_idle_event = None
  agent._observe_event(TaskStartedEvent(
    task_id="m1", task_type="local_bash", tool_name="Monitor"))
  assert agent._live_monitors == {"m1"}
  # A plain Bash task is not a monitor and must not count.
  agent._observe_event(TaskStartedEvent(
    task_id="b1", task_type="local_bash", tool_name="Bash"))
  assert agent._live_monitors == {"m1"}
  agent._observe_event(TaskDoneEvent(task_id="m1", status="completed"))
  assert agent._live_monitors == set()


_FIRE_PROJECT = "/proj/fire"


def _fire_agent(tmp_path, monkeypatch, session_id="sess-1"):
  """A bare adapter whose fire cursor is baselined on a temp transcript."""
  from nemo.claude_agent import ClaudeCodingAgent

  monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._project_dir = _FIRE_PROJECT
  agent._latest_session_id = session_id
  agent._idle_fire_session = ""
  agent._idle_fire_offset = 0
  agent._idle_fire_ids = []
  agent._reset_idle_fire_cursor()
  return agent


def _append_transcript(session_id, rows, raw=""):
  path = _session_jsonl_path(_FIRE_PROJECT, session_id)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "a", encoding="utf-8") as fh:
    for row in rows:
      fh.write(json.dumps(row) + "\n")
    if raw:
      fh.write(raw)


def _notification_row(task_id, event="REPORT_1"):
  return {
    "type": "user",
    "origin": {"kind": "task-notification"},
    "message": {"role": "user", "content": (
      "<task-notification>\n"
      f"<task-id>{task_id}</task-id>\n"
      "<summary>Monitor event: watch</summary>\n"
      f"<event>{event}</event>\n"
      "</task-notification>")},
  }


def _tool_result_row():
  """A user row that is NOT a notification — must never be consumed."""
  return {
    "type": "user",
    "origin": {"kind": "tool-result"},
    "message": {"role": "user", "content": [{"type": "tool_result"}]},
  }


def test_fire_cursor_names_the_watch_behind_each_drained_turn(
    tmp_path, monkeypatch,
):
  """Two live watches: the transcript is the only exact attribution source.

  A Monitor fire carries no task id on the SDK stream (the CLI injects the
  ``<task-notification>`` row into the model's context and never echoes it),
  so with two watches armed ``MonitorCards.sole_live_task_id()`` returns ""
  and every report became a red "无法归属" card even though the transcript
  said exactly which watch fired (2026-10-30, e2e Phase MI05).
  """
  agent = _fire_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session

  _append_transcript(sid, [
    _notification_row("bmon_a", "REPORT_1"), _tool_result_row(),
    _notification_row("bmon_b", "REPORT_1"),
  ])

  assert agent._next_idle_fire_task_id(sid) == "bmon_a"
  assert agent._next_idle_fire_task_id(sid) == "bmon_b"
  # Nothing left: a turn the transcript has no row for stays unattributed
  # instead of borrowing its predecessor's watch.
  assert agent._next_idle_fire_task_id(sid) == ""


def test_fire_cursor_ignores_rows_written_before_the_drainer_armed(
    tmp_path, monkeypatch,
):
  """Baseline at EOF — replaying history would mislabel the next report."""
  agent = _fire_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session
  _append_transcript(sid, [_notification_row("bmon_old")])
  agent._reset_idle_fire_cursor()

  assert agent._next_idle_fire_task_id(sid) == ""

  _append_transcript(sid, [_notification_row("bmon_new")])
  assert agent._next_idle_fire_task_id(sid) == "bmon_new"


def test_fire_cursor_waits_for_a_half_written_row(tmp_path, monkeypatch):
  """Consuming a partial line would lose the notification it belongs to."""
  agent = _fire_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session
  line = json.dumps(_notification_row("bmon_half"))

  _append_transcript(sid, [], raw=line[:20])
  assert agent._next_idle_fire_task_id(sid) == ""

  _append_transcript(sid, [], raw=line[20:] + "\n")
  assert agent._next_idle_fire_task_id(sid) == "bmon_half"


def test_fire_cursor_rebaselines_when_the_session_changes(
    tmp_path, monkeypatch,
):
  """A Result from an unseen session must not replay that session's history."""
  agent = _fire_agent(tmp_path, monkeypatch)
  _append_transcript("sess-2", [_notification_row("bmon_old")])

  assert agent._next_idle_fire_task_id("sess-2") == ""
  assert agent._idle_fire_session == "sess-2"

  _append_transcript("sess-2", [_notification_row("bmon_now")])
  assert agent._next_idle_fire_task_id("sess-2") == "bmon_now"


def _host_turn_agent(tmp_path, monkeypatch):
  """A fire-cursor agent wired just enough to run a real host-driven turn."""
  from unittest import mock

  agent = _fire_agent(tmp_path, monkeypatch)
  agent._model = "m"
  agent._options = "STATIC"
  agent._stale_tasks = set()
  agent._live_monitors = set()
  agent._current_on_event = None

  async def fake_rwrc(prompt, on_event, stale_tasks=None, options=None,
                      options_factory=None, max_attempts=3, is_paused=None,
                      steer_probe=None):
    # The CLI injects a background notification into this turn's context: the
    # row is written BEFORE the turn runs and is consumed by the turn, so the
    # idle drainer never sees it.
    _append_transcript(agent._latest_session_id,
                       [_notification_row("swallowed_by_turn")])
    return (0.0, {})

  agent._sdk = mock.MagicMock()
  agent._sdk.run_turn_with_reconnect = fake_rwrc
  return agent


def test_host_turn_surfaces_an_explicit_claude_version_failure(tmp_path, monkeypatch):
  import nemo.claude_agent as ca

  agent = _host_turn_agent(tmp_path, monkeypatch)
  agent._sdk.run_turn_with_reconnect = mock.AsyncMock(
    side_effect=RuntimeError("This model requires a newer version of Claude Code."))

  with pytest.raises(ca._ClaudeVersionError, match="Update your local Claude Code"):
    asyncio.run(agent.run_turn("hi", on_event=lambda _event: None))


def test_a_host_turn_discards_rows_the_idle_drainer_never_saw(
    tmp_path, monkeypatch,
):
  """The next fire must not be named after a row a USER/PUSHED turn ate.

  A completion nemo pushes back as a real turn writes a notification row, and
  a user turn that lands while a task finishes swallows one. Those rows used
  to stay at the head of the fire queue, so every later report was attributed
  to its predecessor's watch and the armed 👀 card stopped updating while a
  long-dead watch's card grew instead (2026-11-06, oc_9540cd47…).
  """
  agent = _host_turn_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session

  asyncio.run(agent.run_turn("hi", on_event=lambda _e: None))

  _append_transcript(sid, [_notification_row("bmon_live")])
  assert agent._next_idle_fire_task_id(sid) == "bmon_live"


def test_control_without_the_post_turn_baseline_the_row_is_handed_on(
    tmp_path, monkeypatch,
):
  """Control: the post-turn re-baseline IS the fix.

  With it patched out, the row the host turn swallowed stays queued and is
  handed to the next report — the pre-fix misattribution.
  """
  from unittest import mock

  from nemo.claude_agent import ClaudeCodingAgent

  agent = _host_turn_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session

  with mock.patch.object(ClaudeCodingAgent, "_reset_idle_fire_cursor"):
    asyncio.run(agent.run_turn("hi", on_event=lambda _e: None))

  _append_transcript(sid, [_notification_row("bmon_live")])
  assert agent._next_idle_fire_task_id(sid) == "swallowed_by_turn"


def test_control_without_the_notification_row_parser_nothing_is_attributed(
    tmp_path, monkeypatch,
):
  """Control for the cursor test: the row parser IS the fix.

  With it patched out the transcript is read but yields no ids, which is the
  pre-fix behaviour (every fire unattributed).
  """
  from unittest import mock

  from nemo import claude_agent

  agent = _fire_agent(tmp_path, monkeypatch)
  sid = agent._idle_fire_session
  _append_transcript(sid, [_notification_row("bmon_a")])

  with mock.patch.object(claude_agent, "_task_notification_row_id",
                         return_value=""):
    assert agent._next_idle_fire_task_id(sid) == ""


def test_reset_forgets_monitors_because_the_reconnect_kills_them(tmp_path):
  """Monitors are children of the closed client — the cap must reset too."""
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._live_monitors = {"m1", "m2", "m3"}
  agent._stale_tasks = set()
  agent._read_only = False
  agent._fork_parent_id = ""
  agent._effort = ""
  agent._sdk = _FakeSDK()
  agent._build_options = lambda *_a, **_k: object()  # type: ignore[method-assign]
  asyncio.run(agent.reset("/proj", "model", resume="sess"))
  assert agent._live_monitors == set()


class _FakeSDK:
  def __init__(self) -> None:
    self.drained = []

  async def reconnect(self, _options):
    return None

  def start_idle_drain(self, handler, restart=False, task_id_source=None):
    self.drained.append((handler, restart))


def test_options_register_the_monitor_hook():
  """The deny only exists if the hook is wired onto the real options."""
  from nemo.claude_agent import ClaudeCodingAgent

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._read_only = False
  agent._credentials = {"app_id": "a", "app_secret": "b"}
  agent._chat_id = "oc_test"
  agent._db = None
  agent._channel = None
  agent._permission_mode = "bypassPermissions"
  agent._system_prompt = ""
  from nemo.coding_agent import EndpointConfig
  agent._endpoint = EndpointConfig()
  agent._project_dir = "/proj"
  agent._model = "m"
  agent._effort = ""
  agent._fork_parent_id = ""
  agent._endpoint_selection = None
  from unittest import mock
  with mock.patch(
      "nemo.claude_agent.build_ask_user_question_handler",
      return_value=mock.AsyncMock()), \
     mock.patch(
      "nemo.claude_agent.build_permission_handler",
      return_value=mock.AsyncMock()):
    options = ClaudeCodingAgent._build_options(agent, "/proj", "m")
  matchers = options.hooks["PreToolUse"]
  assert any(m.matcher == "Monitor" for m in matchers)


def _fork_hook_agent(*, full_access: bool, armer=None):
  """A fork ClaudeCodingAgent (via __new__) with just the hook state set."""
  from nemo.claude_agent import ClaudeCodingAgent
  from nemo.coding_agent import ForkWorkspaceSpec

  agent = ClaudeCodingAgent.__new__(ClaudeCodingAgent)
  agent._live_monitors = set()
  agent._workspace = ForkWorkspaceSpec(path="/tmp/wt", full_access=full_access)
  agent._watch_armer = None
  agent._host_loop = None
  if armer is not None:
    agent.set_watch_armer(armer, asyncio.get_running_loop())
  return agent


def test_a_full_access_fork_hands_monitor_to_its_scoped_armer():
  """A default (/fork full-access) branch has a fork-scoped daemon armer:
  Monitor is denied as a CLI tool and handed to it, exactly like the main
  turn — its cards land in the branch thread and its process dies with the
  branch."""
  async def main() -> tuple[dict[str, object], list[dict[str, object]]]:
    seen: list[dict[str, object]] = []

    async def armer(payload: dict[str, object]) -> tuple[bool, str]:
      seen.append(payload)
      return True, "已由 Nemo 直接接管执行：watch wfork1"

    agent = _fork_hook_agent(full_access=True, armer=armer)
    tool_input = {"command": "sleep 1", "description": "d", "timeout_ms": 0}
    out = await agent._on_fork_tool_use(
      {"tool_name": "Monitor", "tool_input": tool_input}, "tu", None)
    return out, seen

  out, seen = asyncio.run(main())
  hook = out["hookSpecificOutput"]
  assert hook["permissionDecision"] == "deny"
  assert "watch wfork1" in hook["permissionDecisionReason"]
  assert seen == [{"command": "sleep 1", "description": "d",
                   "timeout_ms": 0}]


def test_an_isolated_fork_monitor_is_denied_and_never_reaches_an_armer():
  """`/fork --isolated` runs sandboxed; a daemon-owned watch spawns on the
  HOST outside that sandbox, so the branch keeps the plain denial."""
  async def main() -> tuple[dict[str, object], list[dict[str, object]]]:
    seen: list[dict[str, object]] = []

    async def armer(payload: dict[str, object]) -> tuple[bool, str]:
      seen.append(payload)
      return True, "ok"

    agent = _fork_hook_agent(full_access=False, armer=armer)
    out = await agent._on_fork_tool_use(
      {"tool_name": "Monitor", "tool_input": {"command": "sleep 1"}},
      "tu", None)
    return out, seen

  out, seen = asyncio.run(main())
  hook = out["hookSpecificOutput"]
  assert hook["permissionDecision"] == "deny"
  assert seen == []
  assert "隔离" in hook["permissionDecisionReason"]


def test_control_without_the_full_access_gate_an_isolated_fork_arms_a_watch():
  """Permanent control: bypass `_fork_may_watch` on the SAME isolated agent
  and the armer IS reached — so it is the gate, not a missing armer, that
  protects the sandbox."""
  async def main() -> list[dict[str, object]]:
    seen: list[dict[str, object]] = []

    async def armer(payload: dict[str, object]) -> tuple[bool, str]:
      seen.append(payload)
      return True, "ARRMER-OK"

    agent = _fork_hook_agent(full_access=False, armer=armer)
    with mock.patch.object(type(agent), "_fork_may_watch", return_value=True):
      out = await agent._on_fork_tool_use(
        {"tool_name": "Monitor", "tool_input": {"command": "sleep 1"}},
        "tu", None)
    assert "ARRMER-OK" in out["hookSpecificOutput"][
      "permissionDecisionReason"]
    return seen

  assert len(asyncio.run(main())) == 1


def test_a_full_access_fork_without_an_armer_is_still_denied():
  """Fail closed: no armer means the CLI must NOT spawn the watch itself."""
  async def main() -> dict[str, object]:
    agent = _fork_hook_agent(full_access=True)
    return await agent._on_fork_tool_use(
      {"tool_name": "Monitor", "tool_input": {"command": "sleep 1"}},
      "tu", None)

  out = asyncio.run(main())
  assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
