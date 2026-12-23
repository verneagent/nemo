"""Tests for the AntigravityCodingAgent adapter and its factory wiring."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from unittest import mock

import pytest

from nemo.agent_factory import (
  ModelCatalog,
  build_coding_agent,
  default_model_for_agent,
  is_model_compatible,
  model_catalog_for_agent,
)
from nemo.antigravity_agent import (
  AntigravityCodingAgent,
  _extract_agy_error,
  _normalize_usage,
  _parse_model_list,
  _tool_summary,
  query_model_catalog_data,
)
from nemo.turn import AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent


class _Dummy:
  pass


class _FakeStream:
  def __init__(self, lines: list[bytes]):
    self._lines = list(lines)

  async def readline(self) -> bytes:
    if self._lines:
      return self._lines.pop(0)
    return b""


class _FakeProc:
  def __init__(
    self,
    stdout_lines: list[bytes],
    returncode: int = 0,
    stderr_lines: list[bytes] | None = None,
  ):
    self.stdout = _FakeStream(stdout_lines)
    self.stderr = _FakeStream(stderr_lines or [])
    self.returncode = None
    self.pid = 12345
    self._final_returncode = returncode
    self.terminated = False
    self.killed = False

  async def wait(self) -> int:
    self.returncode = self._final_returncode
    return self._final_returncode

  def terminate(self) -> None:
    self.terminated = True
    self.returncode = -15

  def kill(self) -> None:
    self.killed = True
    self.returncode = -9


def _line(payload: dict) -> bytes:
  return (json.dumps(payload) + "\n").encode()


def _new_agent() -> AntigravityCodingAgent:
  agent = AntigravityCodingAgent({}, "", _Dummy(), _Dummy())
  agent._agy_path = "/fake/agy"
  return agent


def _patch_runtime(agent: AntigravityCodingAgent):
  """Skip binary discovery in tests; the fake path is enough."""
  return mock.patch.object(agent, "_ensure_runtime", return_value=None)


# ---------------------------------------------------------------------------
# Factory wiring
# ---------------------------------------------------------------------------

def test_default_model_is_default():
  assert default_model_for_agent("antigravity") == "default"


def test_build_coding_agent_returns_antigravity_adapter():
  agent = build_coding_agent("antigravity", {}, "", _Dummy(), _Dummy())
  assert isinstance(agent, AntigravityCodingAgent)


def test_catalog_always_offers_default():
  with mock.patch(
    "nemo.antigravity_agent.query_model_catalog_data",
    return_value=(("gemini-3-pro",), "note"),
  ):
    catalog = model_catalog_for_agent("antigravity")
  assert catalog.visible[0] == "default"
  assert "gemini-3-pro" in catalog.visible
  assert catalog.note == "note"


def test_model_compatibility_follows_the_live_catalog():
  with mock.patch(
    "nemo.antigravity_agent.query_model_catalog_data",
    return_value=(("gemini-3-pro",), "note"),
  ):
    assert is_model_compatible("antigravity", "default")
    assert is_model_compatible("antigravity", "gemini-3-pro")
    assert not is_model_compatible("antigravity", "made-up-model")


def test_unreadable_catalog_accepts_unknown_slugs():
  """Without a signed-in CLI we cannot disprove a slug — do not block it."""
  with mock.patch(
    "nemo.antigravity_agent.query_model_catalog_data",
    return_value=((), "sign in first"),
  ):
    assert is_model_compatible("antigravity", "gemini-3-pro")


# ---------------------------------------------------------------------------
# Catalog parsing
# ---------------------------------------------------------------------------

def test_parse_model_list_handles_table_and_noise():
  output = (
    "Fetching available models...\n"
    "\x1b[1mModel\x1b[0m                    Description\n"
    "gemini-3-pro-preview     Gemini 3 Pro\n"
    "│ gemini-2.5-flash       Gemini 2.5 Flash\n"
    "• not-a-model           some prose\n"
  )
  assert _parse_model_list(output) == (
    "gemini-3-pro-preview",
    "gemini-2.5-flash",
  )


def test_query_catalog_reports_sign_in_failure():
  completed = subprocess.CompletedProcess(
    ["/fake/agy", "models"], 1, stdout="",
    stderr="Error: Please sign in to view available models.",
  )
  with mock.patch(
    "nemo.antigravity_agent._resolve_agy_path", return_value="/fake/agy",
  ), mock.patch(
    "nemo.antigravity_agent.subprocess.run", return_value=completed,
  ):
    models, note = query_model_catalog_data(force=True)
  assert models == ()
  assert "Live query failed" in note
  assert "Please sign in" in note


def test_missing_cli_is_reported_not_hidden():
  with mock.patch(
    "nemo.antigravity_agent._resolve_agy_path", return_value="",
  ):
    models, note = query_model_catalog_data(force=True)
  assert models == ()
  assert "agy" in note and "not found" in note


# ---------------------------------------------------------------------------
# Usage normalisation
# ---------------------------------------------------------------------------

def test_usage_with_separate_cache_counter():
  usage = _normalize_usage({
    "input_tokens": 100,
    "output_tokens": 10,
    "cache_read_tokens": 40,
    "total_tokens": 150,
  })
  assert usage["input_tokens"] == 100
  assert usage["cache_read_input_tokens"] == 40
  assert usage["output_tokens"] == 10


def test_usage_within_folded_cache_counter():
  usage = _normalize_usage({
    "input_tokens": 100,
    "output_tokens": 10,
    "cache_read_tokens": 40,
    "total_tokens": 110,
  })
  assert usage["input_tokens"] == 60
  assert usage["cache_read_input_tokens"] == 40


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

def test_command_uses_default_model_and_first_turn_instructions():
  agent = _new_agent()
  agent._model = "default"
  args = agent._build_command("hello")
  assert "--model" not in args
  assert "--output-format" in args and "stream-json" in args
  assert "--dangerously-skip-permissions" in args
  prompt = args[args.index("-p") + 1]
  assert "system_instructions" in prompt
  assert prompt.endswith("hello")


def _provider_env(**overrides: str) -> dict[str, str]:
  env = {
    k: v for k, v in os.environ.items()
    if k not in ("GEMINI_API_KEY", "NEMO_ANTIGRAVITY_PROVIDER")
  }
  env.update(overrides)
  return env


def test_gemini_api_key_selects_the_headless_provider():
  """A daemon cannot complete an OAuth browser flow; a present key must win."""
  agent = _new_agent()
  with mock.patch.dict(os.environ, _provider_env(GEMINI_API_KEY="k"), clear=True):
    args = agent._build_command("hello")
  settings = args[args.index("--settings") + 1]
  assert json.loads(settings) == {"modelProvider": "gemini"}


def test_provider_can_be_forced_back_to_oauth():
  agent = _new_agent()
  env = _provider_env(
    GEMINI_API_KEY="k", NEMO_ANTIGRAVITY_PROVIDER="oauth")
  with mock.patch.dict(os.environ, env, clear=True):
    args = agent._build_command("hello")
  assert "--settings" not in args


def test_command_resumes_with_conversation_and_no_reinjection():
  agent = _new_agent()
  agent._model = "gemini-3-pro"
  agent._effort = "high"
  agent._session_id = "conv-123"
  args = agent._build_command("again")
  assert args[args.index("--model") + 1] == "gemini-3-pro"
  assert args[args.index("--effort") + 1] == "high"
  assert args[args.index("--conversation") + 1] == "conv-123"
  assert args[args.index("-p") + 1] == "again"


# ---------------------------------------------------------------------------
# Turn streaming
# ---------------------------------------------------------------------------

def test_tool_summary_reads_nested_parameters():
  """The CLI nests arguments under ``parameters`` with CamelCase keys.

  Before the fix the summary was ``run_command: run_command`` — the real
  command was never shown.
  """
  payload = {
    "tool_name": "run_command",
    "tool_info": {
      "name": "run_command",
      "parameters": {"CommandLine": "echo hello-tool"},
    },
  }
  assert _tool_summary(payload) == "run_command: echo hello-tool"


def test_tool_summary_never_repeats_the_tool_name():
  payload = {
    "tool_name": "run_command",
    "tool_info": {"name": "run_command"},
  }
  assert _tool_summary(payload) == "run_command"


def test_turn_maps_stream_events_to_turn_events():
  agent = _new_agent()
  lines = [
    _line({"event": "init", "init": {"conversation_id": "conv-1"}}),
    _line({"event": "step_update", "step_update": {
      "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
      "text_delta": "hello "}}),
    _line({"event": "step_update", "step_update": {
      "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
      "text_delta": "world"}}),
    _line({"event": "step_update", "step_update": {
      "step_index": 1, "state": "DONE", "step_type": "agent_response"}}),
    _line({"event": "step_update", "step_update": {
      "step_index": 2, "state": "DONE", "step_type": "tool",
      "tool_name": "Read", "tool_info": {"path": "/tmp/a.py"}}}),
    _line({"event": "result", "result": {
      "conversation_id": "conv-1", "status": "success",
      "response": "hello world",
      "usage": {"input_tokens": 100, "output_tokens": 5,
                "cache_read_tokens": 40, "total_tokens": 145}}}),
  ]
  proc = _FakeProc(lines)
  # Simulate the normal case where the CLI has already exited by the time
  # the result is handled; the linger path has its own test.
  proc.returncode = 0
  events: list[object] = []

  async def run() -> tuple[float, dict]:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      return await agent.run_turn("hi", events.append)

  cost, usage = asyncio.run(run())

  answers = [e for e in events if isinstance(e, AnswerEvent)]
  progress = [e for e in events if isinstance(e, ProgressEvent)]
  done = [e for e in events if isinstance(e, DoneEvent)]
  assert [a.text for a in answers] == ["hello world"]
  assert progress and progress[0].kind == "tool"
  assert progress[0].summary == "Read: /tmp/a.py"
  assert len(done) == 1
  assert done[0].session_id == "conv-1"
  assert cost == 0.0
  assert usage["input_tokens"] == 100
  assert agent._session_id == "conv-1"


def test_result_response_is_used_when_no_answer_step():
  agent = _new_agent()
  lines = [
    _line({"event": "result", "result": {
      "conversation_id": "conv-2", "status": "success",
      "response": "final answer"}}),
  ]
  proc = _FakeProc(lines)
  proc.returncode = 0
  events: list[object] = []

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      await agent.run_turn("hi", events.append)

  asyncio.run(run())
  answers = [e for e in events if isinstance(e, AnswerEvent)]
  assert [a.text for a in answers] == ["final answer"]


def test_failed_result_emits_error_and_raises():
  agent = _new_agent()
  lines = [
    _line({"event": "result", "result": {
      "conversation_id": "conv-3", "status": "error",
      "error": "model unavailable"}}),
  ]
  proc = _FakeProc(lines)
  proc.returncode = 0
  events: list[object] = []

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      await agent.run_turn("hi", events.append)

  with pytest.raises(RuntimeError, match="model unavailable"):
    asyncio.run(run())
  errors = [e for e in events if isinstance(e, ErrorEvent)]
  assert errors and "model unavailable" in errors[0].message


def test_result_is_terminal_and_stops_a_lingering_cli():
  """A signed-out CLI emits `result` then waits ~60s for interactive auth.

  The reader must stop at the result and terminate the process group instead
  of waiting for EOF, or every logged-out turn hangs for a minute.
  """
  agent = _new_agent()
  proc = _FakeProc([
    _line({"event": "result", "result": {
      "status": "ERROR", "error": "authentication failed or timed out"}}),
  ])
  events: list[object] = []

  def _killpg(pid: int, sig: int) -> None:
    proc.returncode = -sig

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ), mock.patch(
      "nemo.antigravity_agent.os.getpgid", return_value=proc.pid,
    ), mock.patch(
      "nemo.antigravity_agent.os.killpg", side_effect=_killpg,
    ) as killpg:
      with pytest.raises(RuntimeError):
        await asyncio.wait_for(agent.run_turn("hi", events.append), 2)
    assert killpg.called
    assert killpg.call_args.args[1] == 15  # SIGTERM

  asyncio.run(run())


def test_auth_failure_message_explains_how_to_sign_in():
  agent = _new_agent()
  proc = _FakeProc([
    _line({"event": "result", "result": {
      "status": "ERROR", "error": "authentication failed or timed out"}}),
  ])
  proc.returncode = 0
  events: list[object] = []

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      await agent.run_turn("hi", events.append)

  with pytest.raises(RuntimeError):
    asyncio.run(run())
  errors = [e for e in events if isinstance(e, ErrorEvent)]
  assert errors
  assert "Run `agy` once in a terminal" in errors[0].message


def test_exit_failure_is_reported():
  agent = _new_agent()
  proc = _FakeProc(
    [], returncode=1,
    stderr_lines=[b"Error: model backend exploded\n"],
  )
  events: list[object] = []

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      await agent.run_turn("hi", events.append)

  with pytest.raises(RuntimeError):
    asyncio.run(run())
  errors = [e for e in events if isinstance(e, ErrorEvent)]
  assert errors
  assert "model backend exploded" in errors[0].message


class _BlockingStream:
  """A stdout that only reaches EOF when the process is terminated."""

  def __init__(self, proc: _FakeProc):
    self._proc = proc

  async def readline(self) -> bytes:
    while self._proc.returncode is None:
      await asyncio.sleep(0)
    return b""


def test_structured_agy_error_is_extracted_and_hinted():
  tail = [
    "error: agent executor error: ...",
    'AGY_ERROR: {"short_error":"API key not valid. Please pass a valid API '
    'key.","status":"INVALID_ARGUMENT","error_code":400}',
  ]
  assert _extract_agy_error(tail) == (
    "API key not valid. Please pass a valid API key.")

  agent = _new_agent()
  proc = _FakeProc([], returncode=3, stderr_lines=[
    (line + "\n").encode() for line in tail])
  events: list[object] = []

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ):
      await agent.run_turn("hi", events.append)

  with pytest.raises(RuntimeError):
    asyncio.run(run())
  errors = [e for e in events if isinstance(e, ErrorEvent)]
  assert errors
  assert errors[0].message.startswith("API key not valid")
  assert "GEMINI_API_KEY" in errors[0].message


def test_catalog_query_uses_the_selected_provider():
  completed = subprocess.CompletedProcess(
    ["agy", "models"], 0, stdout="gemini-4-neon-high  Gemini 4 Neon\n",
    stderr="")
  env = _provider_env(GEMINI_API_KEY="k")
  with mock.patch.dict(os.environ, env, clear=True), mock.patch(
    "nemo.antigravity_agent._resolve_agy_path", return_value="/fake/agy",
  ), mock.patch(
    "nemo.antigravity_agent.subprocess.run", return_value=completed,
  ) as run:
    models, _ = query_model_catalog_data(force=True)
  cmd = run.call_args.args[0]
  assert "--settings" in cmd
  assert json.loads(cmd[cmd.index("--settings") + 1]) == {
    "modelProvider": "gemini"}
  assert models == ("gemini-4-neon-high",)


def test_signed_out_turn_fails_fast_instead_of_waiting_for_auth():
  """Regression: a signed-out CLI emits `result` only after its 60s auth
  timeout. Seeing the prompt on stderr must terminate the CLI immediately."""
  agent = _new_agent()
  proc = _FakeProc([], returncode=-15)
  proc.returncode = None
  proc.stdout = _BlockingStream(proc)
  proc.stderr = _FakeStream([
    b"Authentication required. Please visit the URL to log in:\n",
  ])
  events: list[object] = []

  def _killpg(pid: int, sig: int) -> None:
    proc.returncode = -sig

  async def run() -> None:
    with _patch_runtime(agent), mock.patch(
      "nemo.antigravity_agent.asyncio.create_subprocess_exec",
      new=mock.AsyncMock(return_value=proc),
    ), mock.patch(
      "nemo.antigravity_agent.os.getpgid", return_value=proc.pid,
    ), mock.patch(
      "nemo.antigravity_agent.os.killpg", side_effect=_killpg,
    ):
      with pytest.raises(RuntimeError, match="sign-in"):
        # The pre-fix code blocks on stdout until the CLI's 60s timeout;
        # 2s is comfortably above the fast path and far below that.
        await asyncio.wait_for(agent.run_turn("hi", events.append), 2)

  asyncio.run(run())
  assert agent._auth_prompt_seen
  errors = [e for e in events if isinstance(e, ErrorEvent)]
  assert errors
  assert "Run `agy` once in a terminal" in errors[0].message


def test_interrupt_signals_the_whole_process_group():
  """agy spawns a language-server child; only killing the group stops it."""
  agent = _new_agent()

  class _LiveProc(_FakeProc):
    async def wait(self) -> int:
      while self.returncode is None:
        await asyncio.sleep(0)
      return self.returncode

    def terminate(self) -> None:
      self.terminated = True
      self.returncode = -15

  proc = _LiveProc([])
  agent._proc = proc

  async def run() -> None:
    with mock.patch(
      "nemo.antigravity_agent.os.getpgid", return_value=12345,
    ), mock.patch(
      "nemo.antigravity_agent.os.killpg",
    ) as killpg:
      task = asyncio.create_task(agent.interrupt())
      await asyncio.sleep(0)
      # The fake wait() never returns on its own; release it the way the
      # real SIGTERM would.
      proc.returncode = -15
      await task
    assert killpg.called
    assert killpg.call_args.args[1] == 15  # SIGTERM

  asyncio.run(run())
  assert agent._interrupted


def test_effort_override_uses_base_model_instead_of_conflicting_variant():
  agent = _new_agent()
  agent._model = "gemini-helium-high"
  agent.set_effort("xhigh")
  args = agent._build_command("hello")
  assert args[args.index("--model") + 1] == "gemini-helium"
  assert args[args.index("--effort") + 1] == "xhigh"

  agent.set_effort("")
  args = agent._build_command("hello")
  assert args[args.index("--model") + 1] == "gemini-helium-high"
  assert "--effort" not in args
