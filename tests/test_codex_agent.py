"""Tests for the CodexCodingAgent provider adapter."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from nemo import codex_agent
from nemo.agent_factory import (
  build_coding_agent,
  default_model_for_agent,
  is_model_compatible,
  ModelCatalog,
  model_catalog_for_agent,
  query_codex_model_catalog,
)
from nemo.claude_agent import ClaudeCodingAgent
from nemo.codex_agent import CodexCodingAgent, _SIDE_CAR_SCRIPT
from nemo.turn import AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent


class _DummyDB:
  pass


class _DummyChannel:
  pass


@pytest.fixture(autouse=True)
def _no_real_npm_install():
  """`agent.start()` runs `_ensure_runtime`, which performs a REAL
  `npm install` when the checkout has no codex_sidecar/node_modules —
  always the case in a fresh git worktree — so these unit tests would
  otherwise hit the network and the repo's dependency state, and fail
  wherever npm cannot reach the registry. Tests that specifically
  exercise the runtime check patch `_install_sidecar_deps` themselves;
  the nested patch wins inside their `with` block."""
  with mock.patch.object(CodexCodingAgent, "_install_sidecar_deps"):
    yield


class _FakeStream:
  def __init__(self, lines: list[bytes]):
    self._lines = list(lines)

  async def readline(self) -> bytes:
    if self._lines:
      return self._lines.pop(0)
    return b""


class _FakeStdin:
  def __init__(self):
    self.writes: list[bytes] = []
    self.closed = False

  def write(self, data: bytes) -> None:
    self.writes.append(data)

  async def drain(self) -> None:
    return None

  def close(self) -> None:
    self.closed = True


class _FakeProc:
  def __init__(
    self,
    stdout_lines: list[bytes],
    returncode: int = 0,
    stderr_lines: list[bytes] | None = None,
  ):
    self.stdin = _FakeStdin()
    self.stdout = _FakeStream(stdout_lines)
    self.stderr = _FakeStream(stderr_lines or [])
    self.returncode = None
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


def test_default_model_for_agent():
  for kind in ("claude", "claude-cli", "codex", "opencode", "antigravity"):
    assert default_model_for_agent(kind) == "default"


def test_claude_model_catalog_tracks_current_aliases():
  catalog = model_catalog_for_agent("claude")
  assert catalog.visible[:6] == (
    "default",
    "claude-fable-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-4-5",
    "opusplan",
  )
  assert catalog.aliases["opus"] == "opus"
  assert catalog.aliases["sonnet"] == "sonnet"
  assert "claude-opus-4-8" in catalog.hidden
  assert "claude-sonnet-4-6" in catalog.hidden


def test_is_model_compatible():
  assert is_model_compatible("claude", "claude-opus-5")
  assert is_model_compatible("claude", "claude-sonnet-5")
  assert is_model_compatible("claude", "claude-opus-4-7")
  assert is_model_compatible("claude", "claude-opus-4-6")
  assert not is_model_compatible("claude", "gpt-5.5")
  with mock.patch(
    "nemo.agent_factory.query_codex_model_catalog",
    return_value=ModelCatalog(
      visible=("gpt-5.5",),
      hidden=("gpt-5-hidden",),
    ),
  ):
    assert is_model_compatible("codex", "gpt-5-hidden")
    assert is_model_compatible("codex", "gpt-5.5")
    assert not is_model_compatible("codex", "claude-sonnet-4-6")


def test_codex_model_catalog_uses_debug_models():
  payload = {
    "models": [
      {"slug": "codex-auto-review", "visibility": "hide", "priority": 43},
      {"slug": "gpt-5.3-codex-spark", "visibility": "list", "priority": 26},
      {"slug": "gpt-5.5", "visibility": "list", "priority": 7},
    ],
  }
  completed = subprocess.CompletedProcess(
    ["codex", "debug", "models"],
    0,
    stdout=json.dumps(payload),
    stderr="",
  )
  with mock.patch("nemo.agent_factory.subprocess.run", return_value=completed) as run:
    catalog = query_codex_model_catalog()

  run.assert_called_once()
  assert catalog.visible == ("gpt-5.5", "gpt-5.3-codex-spark")
  assert catalog.hidden == ()
  assert "codex-auto-review" not in catalog.all_names()
  assert catalog.api_only == ()
  assert "codex debug models" in catalog.note


def test_codex_model_catalog_failure_has_no_static_fallback():
  completed = subprocess.CompletedProcess(
    ["codex", "debug", "models"],
    1,
    stdout="",
    stderr="boom",
  )
  with mock.patch("nemo.agent_factory.subprocess.run", return_value=completed):
    catalog = query_codex_model_catalog()

  assert catalog.visible == ()
  assert catalog.hidden == ()
  assert "unavailable" in catalog.note
  assert "boom" in catalog.note


def test_build_coding_agent_returns_expected_class():
  db = _DummyDB()
  channel = _DummyChannel()
  credentials = {"app_id": "a", "app_secret": "s"}
  claude = build_coding_agent("claude", credentials, "oc_1", db, channel)
  codex = build_coding_agent("codex", credentials, "oc_1", db, channel)
  assert isinstance(claude, ClaudeCodingAgent)
  assert isinstance(codex, CodexCodingAgent)


def test_codex_build_command_new_session():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent._project_dir = "/tmp/project"
  agent._model = "gpt-5-codex"
  cmd = agent._build_command()
  assert cmd == [
    "node", str(_SIDE_CAR_SCRIPT),
    "--cwd", "/tmp/project",
    "--model", "gpt-5-codex",
  ]


def test_codex_build_command_resume():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent._project_dir = "/tmp/project"
  agent._model = "gpt-5-codex"
  agent._session_id = "sess-123"
  cmd = agent._build_command()
  assert cmd[-2:] == ["--resume", "sess-123"]


def test_codex_build_command_effort():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent._project_dir = "/tmp/project"
  agent._model = "gpt-5-codex"
  agent.set_effort("high")
  cmd = agent._build_command()
  assert "--effort" in cmd
  assert cmd[cmd.index("--effort") + 1] == "high"


def test_codex_set_effort_rejects_invalid():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent.set_effort("bogus")
  assert agent._effort == ""
  agent.set_effort("medium")
  assert agent._effort == "medium"
  agent.set_effort("")
  assert agent._effort == ""


def test_codex_set_effort_passes_native_max():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent.set_effort("max")
  cmd = agent._build_command()
  assert cmd[cmd.index("--effort") + 1] == "max"


def test_claude_set_effort_uses_native_sdk_field():
  agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  # All four levels supported by claude-agent-sdk's effort literal.
  for level in ("low", "medium", "high", "max"):
    agent.set_effort(level)
    assert agent._effort == level
  agent.set_effort("")
  assert agent._effort == ""
  agent.set_effort("bogus")
  assert agent._effort == ""
  agent.set_effort("ultrathink")  # old keyword, no longer accepted as a level
  assert agent._effort == ""


def test_claude_build_options_passes_native_effort():
  # _build_options grabs the running loop for the askq handler, so wrap
  # the assertions in an async context.
  async def _run():
    agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    agent.set_effort("max")
    opts = agent._build_options("/tmp/project", "claude-opus-4-7")
    assert getattr(opts, "effort", None) == "max"

    agent.set_effort("")
    opts = agent._build_options("/tmp/project", "claude-opus-4-7")
    # Empty string clears effort — option should be unset (None).
    assert getattr(opts, "effort", None) is None

  asyncio.run(_run())


def test_codex_prepare_prompt_injects_system_prompt_on_first_turn():
  agent = CodexCodingAgent(
    {}, "oc_1", _DummyDB(), _DummyChannel(),
    system_prompt="Be extra polite.",
  )
  # No session_id yet → first turn gets the instructions prepended.
  out = agent._prepare_prompt("hello")
  assert "<system_instructions>" in out
  assert "Be extra polite." in out
  # The card hint rides along even when a user prompt file is configured.
  assert "```chart" in out
  assert out.endswith("hello")
  # After a session is established, subsequent turns do NOT re-inject.
  agent._session_id = "sess-1"
  assert agent._prepare_prompt("next") == "next"


def test_codex_prepare_prompt_always_injects_the_card_hint():
  """Codex has no Nemo system prompt, so the card-rendering hint is the ONLY
  way the model learns that ```chart / ```panel / ```fold render."""
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  out = agent._prepare_prompt("hello")
  assert "<system_instructions>" in out
  assert "```chart" in out and "```fold" in out
  assert out.endswith("hello")


def test_resumed_codex_thread_gets_current_reply_instructions_once():
  from nemo.lark_channel import LarkChannel

  agent = CodexCodingAgent(
    {}, "oc_1", _DummyDB(), _DummyChannel(),
    system_prompt=LarkChannel.reply_format_hint,
  )
  agent._session_id = "saved-thread"
  prompt = agent._prepare_prompt("show the diff")
  assert "```diff post" in prompt
  assert prompt.count("```diff") == prompt.count("```diff post")
  assert agent._prepare_prompt("continue") == "continue"


def test_control_stale_card_hint_also_teaches_an_unmarked_diff(monkeypatch):
  from nemo.lark_channel import LarkChannel

  monkeypatch.setattr(
    codex_agent, "CARD_RENDERING_HINT",
    codex_agent.CARD_RENDERING_HINT + "\n\n"
    "Prefer sending the diff itself as a separate Lark Markdown post "
    "(msg_type=post, tag=md) in the current chat or thread, using a ```diff "
    "fence even for short diffs.",
  )
  agent = CodexCodingAgent(
    {}, "oc_1", _DummyDB(), _DummyChannel(),
    system_prompt=LarkChannel.reply_format_hint,
  )
  agent._session_id = "saved-thread"
  prompt = agent._prepare_prompt("show the diff")
  assert "```diff post" in prompt
  assert prompt.count("```diff") > prompt.count("```diff post")


def test_control_without_the_hint_constant_codex_promises_no_chart(monkeypatch):
  """Permanent control: the chart syntax the model is told about comes from
  CARD_RENDERING_HINT, not from anything else in the prompt."""
  monkeypatch.setattr("nemo.codex_agent.CARD_RENDERING_HINT", "")
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  out = agent._prepare_prompt("hello")
  assert "```chart" not in out


def test_claude_system_prompt_appended_to_agent_prompt():
  agent = ClaudeCodingAgent(
    {}, "oc_1", _DummyDB(), _DummyChannel(),
    system_prompt="Follow the house style guide.",
  )
  built = agent._build_agent_prompt()
  assert "Follow the house style guide." in built
  # Default agent_prompt preamble is still present.
  assert "Nemo" in built


def test_claude_build_agent_prompt_without_user_prompt():
  agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  built = agent._build_agent_prompt()
  assert "Nemo" in built
  # No trailing double newline from empty append.
  assert not built.endswith("\n\n")


def test_claude_system_prompt_empty_by_default():
  agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  assert agent._system_prompt == ""


def test_codex_build_command_rejects_permission_mode():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel(), permission_mode="default")
  agent._project_dir = "/tmp/project"
  try:
    agent._build_command()
  except RuntimeError as exc:
    assert "bypassPermissions" in str(exc)
  else:
    raise AssertionError("expected RuntimeError")


def test_codex_parse_event_invalid_json():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  assert agent._parse_event("not-json") is None


def test_codex_ensure_runtime_checks_sidecar():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
    with mock.patch("nemo.codex_agent._SIDE_CAR_SCRIPT", Path("/tmp/run_turn.mjs")), \
         mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", Path("/tmp/package.json")):
      try:
        agent._ensure_runtime()
      except RuntimeError as exc:
        assert "sidecar" in str(exc)
      else:
        raise AssertionError("expected RuntimeError")


def test_codex_sidecar_deps_stale_detection(tmp_path):
  """When package.json pins a different codex-sdk version than what's
  installed, _ensure_runtime must wipe node_modules and reinstall — npm
  install alone won't cross a 0.x minor pin boundary, so a stale
  sidecar would keep using the old codex CLI even after the wheel
  upgrade. The most common symptom is the OpenAI API rejecting newer
  models ("'gpt-5.5' requires a newer version of Codex")."""
  import json as _json

  side_dir = tmp_path / "codex_sidecar"
  node_modules = side_dir / "node_modules"
  pkg_path = side_dir / "package.json"
  installed_path = node_modules / "@openai" / "codex-sdk" / "package.json"
  installed_path.parent.mkdir(parents=True)
  pkg_path.write_text(_json.dumps({
    "dependencies": {"@openai/codex-sdk": "0.128.0"}
  }))
  installed_path.write_text(_json.dumps({"version": "0.118.0"}))

  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with mock.patch("nemo.codex_agent._SIDE_CAR_DIR", side_dir), \
       mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", pkg_path), \
       mock.patch("nemo.codex_agent._SIDE_CAR_NODE_MODULES", node_modules):
    assert agent._sidecar_deps_stale() is True

    # Match → no reinstall needed.
    installed_path.write_text(_json.dumps({"version": "0.128.0"}))
    assert agent._sidecar_deps_stale() is False

    # Caret prefix in package.json should be stripped before compare.
    pkg_path.write_text(_json.dumps({
      "dependencies": {"@openai/codex-sdk": "^0.128.0"}
    }))
    assert agent._sidecar_deps_stale() is False
    installed_path.write_text(_json.dumps({"version": "0.127.5"}))
    assert agent._sidecar_deps_stale() is True


def test_codex_ensure_runtime_reinstalls_when_stale(tmp_path):
  """_ensure_runtime: stale node_modules → rmtree + _install_sidecar_deps."""
  side_dir = tmp_path / "codex_sidecar"
  node_modules = side_dir / "node_modules"
  script_path = side_dir / "run_turn.mjs"
  pkg_path = side_dir / "package.json"
  side_dir.mkdir()
  script_path.write_text("// stub")
  pkg_path.write_text('{"dependencies": {"@openai/codex-sdk": "0.128.0"}}')
  installed = node_modules / "@openai" / "codex-sdk" / "package.json"
  installed.parent.mkdir(parents=True)
  installed.write_text('{"version": "0.118.0"}')

  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with mock.patch("nemo.codex_agent._SIDE_CAR_DIR", side_dir), \
       mock.patch("nemo.codex_agent._SIDE_CAR_SCRIPT", script_path), \
       mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", pkg_path), \
       mock.patch("nemo.codex_agent._SIDE_CAR_NODE_MODULES", node_modules), \
       mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
       mock.patch.object(CodexCodingAgent, "_install_sidecar_deps") as mock_install:
    agent._ensure_runtime()
    mock_install.assert_called_once()
    # node_modules removed before reinstall.
    assert not node_modules.exists()


def test_codex_item_summary_variants():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  assert agent._item_summary({"type": "command_execution", "command": "ls -la"}) == "$ ls -la"
  # File-change preview shows basename only (mirrors Claude's Edit/Write).
  assert agent._item_summary({
    "type": "file_change",
    "changes": [{"kind": "update", "path": "nemo/agent.py"}],
  }) == "update:agent.py"
  # Long commands are flattened + truncated to 60 chars with ellipsis.
  long_cmd = "python3 - <<'PY'\n" + "x = 1\n" * 30 + "PY"
  summary = agent._item_summary({"type": "command_execution", "command": long_cmd})
  assert summary.startswith("$ ")
  assert summary.endswith("...")
  assert len(summary) <= 62  # "$ " + 60
  assert agent._item_summary({
    "type": "mcp_tool_call", "server": "github", "tool": "fetch_pr",
  }) == "github: fetch_pr"


def test_codex_run_turn_maps_events():
  async def _run():
    lines = [
      b'{"type":"thread.started","thread_id":"sess-1"}\n',
      b'{"type":"item.completed","item":{"type":"reasoning","text":"Inspect repo"}}\n',
      b'{"type":"item.completed","item":{"type":"command_execution","command":"pytest","status":"completed"}}\n',
      b'{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}\n',
      b'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5,"cached_input_tokens":0}}\n',
    ]
    proc = _FakeProc(lines)
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex")

    events = []
    with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
         mock.patch("nemo.codex_agent._SIDE_CAR_SCRIPT", Path("/tmp/run_turn.mjs")), \
         mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", Path("/tmp/package.json")), \
         mock.patch.object(Path, "is_file", return_value=True), \
         mock.patch("asyncio.create_subprocess_exec", return_value=proc):
      cost, usage = await agent.run_turn("fix it", events.append)

    assert cost == 0.0
    # Fresh thread: cumulative == this turn, so the per-turn delta equals it.
    assert usage["input_tokens"] == 10
    assert usage["total_tokens"] == 15
    assert agent._session_id == "sess-1"
    assert isinstance(events[0], ProgressEvent)
    assert events[0].first is True
    assert isinstance(events[1], ProgressEvent)
    assert events[1].first is False
    assert isinstance(events[2], AnswerEvent)
    assert events[2].text == "Done"
    assert isinstance(events[3], DoneEvent)
    # First turn of a thread: the card hint is prepended, so the write ENDS
    # with the user's prompt rather than being it.
    assert len(proc.stdin.writes) == 1
    assert proc.stdin.writes[0].endswith(b"fix it")
    assert proc.stdin.closed is True

  asyncio.run(_run())


def _codex_runtime_patches():
  """The mock.patch context every run_turn test reuses (sidecar + subprocess)."""
  return (
    mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
    mock.patch("nemo.codex_agent._SIDE_CAR_SCRIPT", Path("/tmp/run_turn.mjs")),
    mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", Path("/tmp/package.json")),
    mock.patch.object(Path, "is_file", return_value=True),
  )


_MULTI_AGENT_WARNING = (
  "`[features].multi_agent` is deprecated. It still controls the V1 fallback."
)


async def _run_codex_with_multi_agent_warning():
  warning = {"type": "error", "severity": "warning", "message": _MULTI_AGENT_WARNING}
  items = [
    {**warning, "id": "item_0"},
    {**warning, "id": "item_1"},
    {"type": "reasoning", "text": "Inspect repo"},
    {**warning, "message": "Another Codex warning"},
    {"type": "error", "message": f"{_MULTI_AGENT_WARNING} Configuration failed."},
    {"type": "agent_message", "text": "Done"},
  ]
  lines = [json.dumps({"type": "item.completed", "item": item}).encode() + b"\n"
           for item in items]
  lines.append(b'{"type":"turn.completed","usage":{}}\n')
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  await agent.start("/tmp/project", "gpt-5-codex")

  events = []
  w, s, p, f = _codex_runtime_patches()
  with w, s, p, f, mock.patch("asyncio.create_subprocess_exec", return_value=_FakeProc(lines)):
    await agent.run_turn("hi", events.append)
  return events


def test_codex_multi_agent_deprecation_is_logged_without_thinking_steps(caplog):
  events = asyncio.run(_run_codex_with_multi_agent_warning())

  progress = [event for event in events if isinstance(event, ProgressEvent)]
  assert [event.summary for event in progress] == [
    "Inspect repo", "Another Codex warning", f"{_MULTI_AGENT_WARNING} Configuration failed.",
  ]
  assert progress[0].first is True
  assert isinstance(events[-2], AnswerEvent)
  assert isinstance(events[-1], DoneEvent)
  assert _MULTI_AGENT_WARNING in caplog.text


def test_control_without_the_filter_codex_deprecation_becomes_two_tool_steps():
  with mock.patch.object(codex_agent, "_CODEX_MULTI_AGENT_DEPRECATION", "Unrelated prefix"):
    events = asyncio.run(_run_codex_with_multi_agent_warning())

  progress = [event for event in events if isinstance(event, ProgressEvent)]
  assert [(event.kind, event.summary) for event in progress[:2]] == [
    ("tool", _MULTI_AGENT_WARNING), ("tool", _MULTI_AGENT_WARNING),
  ]
  assert progress[2].first is False


def test_codex_usage_is_per_turn_not_cumulative():
  # Codex reports turn.completed.usage as a SESSION-CUMULATIVE total. The
  # adapter must difference successive totals so each card shows THAT turn's
  # cost (matching Claude), not an ever-growing running total.
  async def _run():
    proc1 = _FakeProc([
      b'{"type":"thread.started","thread_id":"sess-1"}\n',
      b'{"type":"item.completed","item":{"type":"agent_message","text":"one"}}\n',
      b'{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":30,"output_tokens":10}}\n',
    ])
    proc2 = _FakeProc([
      b'{"type":"item.completed","item":{"type":"agent_message","text":"two"}}\n',
      b'{"type":"turn.completed","usage":{"input_tokens":250,"cached_input_tokens":80,"output_tokens":25}}\n',
    ])
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex")

    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec", side_effect=[proc1, proc2]):
      _, usage1 = await agent.run_turn("first", lambda e: None)
      _, usage2 = await agent.run_turn("second", lambda e: None)

    # Turn 1 (cumulative == first turn): in = 100-30, cache_r = 30, out = 10.
    assert usage1 == {
      "input_tokens": 70, "cache_read_input_tokens": 30,
      "cache_creation_input_tokens": 0, "output_tokens": 10, "total_tokens": 110,
    }
    # Turn 2 is the DELTA of the cumulative totals (150/50/15), NOT raw 250/80/25.
    assert usage2 == {
      "input_tokens": 100, "cache_read_input_tokens": 50,
      "cache_creation_input_tokens": 0, "output_tokens": 15, "total_tokens": 165,
    }

  asyncio.run(_run())


def test_codex_usage_baseline_seeded_from_rollout(tmp_path):
  # On resume the in-memory baseline is gone; recover the cumulative total from
  # the LAST token_count record in the rollout so the first turn isn't reported
  # as the whole session.
  from nemo.codex_agent import _read_codex_cumulative
  rollout = tmp_path / "rollout.jsonl"
  rollout.write_text(
    '{"payload":{"type":"token_count","info":{"total_token_usage":'
    '{"input_tokens":100,"cached_input_tokens":20,"output_tokens":5}}}}\n'
    '{"payload":{"type":"token_count","info":{"total_token_usage":'
    '{"input_tokens":250,"cached_input_tokens":60,"output_tokens":18}}}}\n'
  )
  with mock.patch("nemo.codex_agent._find_codex_rollout", return_value=str(rollout)):
    baseline = _read_codex_cumulative("sess-x")
  assert baseline == {"input_tokens": 250, "cached_input_tokens": 60, "output_tokens": 18}


def test_codex_first_turn_after_resume_diffs_seeded_baseline(tmp_path):
  async def _run():
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
      '{"payload":{"type":"token_count","info":{"total_token_usage":'
      '{"input_tokens":200,"cached_input_tokens":50,"output_tokens":20}}}}\n'
    )
    proc = _FakeProc([
      b'{"type":"item.completed","item":{"type":"agent_message","text":"hi"}}\n',
      b'{"type":"turn.completed","usage":{"input_tokens":260,"cached_input_tokens":70,"output_tokens":28}}\n',
    ])
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    with mock.patch("nemo.codex_agent._find_codex_rollout", return_value=str(rollout)):
      await agent.start("/tmp/project", "gpt-5-codex", resume="sess-x")

    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec", return_value=proc):
      _, usage = await agent.run_turn("next", lambda e: None)

    # Delta vs seeded {200,50,20}: in=(260-200)-(70-50)=40, cache_r=20, out=8.
    assert usage == {
      "input_tokens": 40, "cache_read_input_tokens": 20,
      "cache_creation_input_tokens": 0, "output_tokens": 8, "total_tokens": 68,
    }

  asyncio.run(_run())


def test_codex_run_turn_raises_stdout_buffer_limit():
  # A single sidecar JSON event (large reasoning / agent_message) must not
  # be capped at asyncio's 64 KB default, which would raise
  # "Separator is found, but chunk is longer than limit".
  async def _run():
    proc = _FakeProc([
      b'{"type":"turn.completed","usage":{}}\n',
    ])
    captured: dict[str, object] = {}

    async def _fake_exec(*args: object, **kwargs: object):
      captured["kwargs"] = kwargs
      return proc

    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex")

    with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), \
         mock.patch("nemo.codex_agent._SIDE_CAR_SCRIPT", Path("/tmp/run_turn.mjs")), \
         mock.patch("nemo.codex_agent._SIDE_CAR_PACKAGE", Path("/tmp/package.json")), \
         mock.patch.object(Path, "is_file", return_value=True), \
         mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
      await agent.run_turn("hi", lambda _e: None)

    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs.get("limit") == 16 * 1024 * 1024

  asyncio.run(_run())


def test_codex_compact_failure_gets_recovery_hint_from_turn_failed():
  async def _run():
    def _proc():
      return _FakeProc([
        b'{"type":"turn.failed","error":{"message":"Error running remote compact task: stream disconnected before completion: error sending request for url (https://chatgpt.com/backend-api/codex/responses/compact)"}}\n',
      ])
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex", resume="sess-x")

    events = []
    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec",
                    side_effect=[_proc(), _proc(), _proc()]) as exec_mock, \
         mock.patch("asyncio.sleep", new=mock.AsyncMock()), \
         pytest.raises(RuntimeError) as raised:
      await agent.run_turn("continue", events.append)

    assert exec_mock.call_count == 3
    assert "Codex session compaction failed" in str(raised.value)
    assert "`/clear`" in str(raised.value)
    assert "`/session recall`" in str(raised.value)
    assert any(
      isinstance(e, ProgressEvent) and "retrying (2/3)" in e.summary
      for e in events
    )
    assert isinstance(events[-1], ErrorEvent)
    assert "memory intact" in events[-1].message

  asyncio.run(_run())


def test_codex_compact_failure_gets_recovery_hint_from_stderr_exit():
  async def _run():
    def _proc():
      return _FakeProc(
        [],
        returncode=1,
        stderr_lines=[
          b"2026-06-29T09:41:11Z ERROR codex_core::compact_remote: remote compaction failed compact_error=stream disconnected before completion: error sending request for url (https://chatgpt.com/backend-api/codex/responses/compact)\n",
        ],
      )
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex", resume="sess-x")

    events = []
    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec",
                    side_effect=[_proc(), _proc(), _proc()]) as exec_mock, \
         mock.patch("asyncio.sleep", new=mock.AsyncMock()), \
         pytest.raises(RuntimeError) as raised:
      await agent.run_turn("continue", events.append)

    assert exec_mock.call_count == 3
    assert "Codex session compaction failed" in str(raised.value)
    assert "`/clear`" in str(raised.value)
    assert isinstance(events[-1], ErrorEvent)
    assert "responses/compact" in events[-1].message

  asyncio.run(_run())


def test_codex_backend_failure_retries_before_progress():
  async def _run():
    fail = _FakeProc(
      [],
      returncode=1,
      stderr_lines=[
        b"failed to connect to websocket: IO error: tls handshake eof, url: wss://chatgpt.com/backend-api/codex/responses\n",
      ],
    )
    ok = _FakeProc([
      b'{"type":"thread.started","thread_id":"sess-2"}\n',
      b'{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}\n',
      b'{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":2}}\n',
    ])
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex")

    events = []
    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec", side_effect=[fail, ok]) as exec_mock, \
         mock.patch("asyncio.sleep", new=mock.AsyncMock()):
      _, usage = await agent.run_turn("continue", events.append)

    assert exec_mock.call_count == 2
    # The first attempt never established a thread, so BOTH attempts carry
    # the first-turn instruction prefix and end with the user's prompt.
    assert fail.stdin.writes[0].endswith(b"continue")
    assert ok.stdin.writes[0].endswith(b"continue")
    assert any(
      isinstance(e, ProgressEvent) and "retrying (2/3)" in e.summary
      for e in events
    )
    assert any(isinstance(e, AnswerEvent) and e.text == "Done" for e in events)
    assert any(isinstance(e, DoneEvent) for e in events)
    assert usage["total_tokens"] == 12

  asyncio.run(_run())


def test_codex_backend_failure_does_not_retry_after_progress():
  async def _run():
    proc = _FakeProc(
      [
        b'{"type":"item.completed","item":{"type":"command_execution","command":"python mutate.py"}}\n',
      ],
      returncode=1,
      stderr_lines=[
        b"stream disconnected before completion: error sending request for url (https://chatgpt.com/backend-api/codex/responses)\n",
      ],
    )
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    await agent.start("/tmp/project", "gpt-5-codex")

    events = []
    w, s, p, f = _codex_runtime_patches()
    with w, s, p, f, \
         mock.patch("asyncio.create_subprocess_exec", return_value=proc) as exec_mock, \
         pytest.raises(RuntimeError) as raised:
      await agent.run_turn("continue", events.append)

    assert exec_mock.call_count == 1
    assert "chatgpt.com/backend-api/codex/responses" in str(raised.value)
    assert isinstance(events[0], ProgressEvent)
    assert isinstance(events[-1], ErrorEvent)

  asyncio.run(_run())


@pytest.fixture
def codex_context_rollout(tmp_path, monkeypatch):
  monkeypatch.setattr(codex_agent, "_CODEX_SESSIONS", tmp_path)
  return tmp_path / "rollout-sess-x.jsonl"


def _codex_token_count(used, window):
  return json.dumps({
    "type": "event_msg",
    "payload": {
      "type": "token_count",
      "info": {
        "last_token_usage": {"total_tokens": used},
        "model_context_window": window,
      },
    },
  }) + "\n"


@pytest.fixture
def codex_with_high_cumulative_usage(codex_context_rollout):
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent._per_turn_usage({
    "input_tokens": 2_092_733,
    "cached_input_tokens": 1_992_322,
    "output_tokens": 12_656,
  })
  codex_context_rollout.write_text(_codex_token_count(112_246, 475_000))
  return agent


def test_codex_trailing_note_uses_current_context_instead_of_cumulative_usage(
  codex_with_high_cumulative_usage,
):
  assert codex_with_high_cumulative_usage.trailing_note("sess-x") == ""


def test_control_codex_cumulative_usage_warns_with_room_in_window(
  monkeypatch, codex_with_high_cumulative_usage,
):
  def cumulative_note(self, _session_id):
    total = self._cum_usage["input_tokens"] + self._cum_usage["output_tokens"]
    return f"Codex context is getting large (~{total:,} tokens)" if total >= 180_000 else ""

  monkeypatch.setattr(CodexCodingAgent, "trailing_note", cumulative_note)
  assert "2,105,389 tokens" in codex_with_high_cumulative_usage.trailing_note("sess-x")


def test_codex_trailing_note_warns_at_eighty_percent_of_reported_window(codex_context_rollout):
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  codex_context_rollout.write_text(
    _codex_token_count(79_999, 100_000)
    + _codex_token_count(80_000, 100_000)
    + json.dumps({"type": "response_item", "payload": {"output": "x" * 65_400}}) + "\n"
  )

  note = agent.trailing_note("sess-x")

  assert "⚠️ Codex context is getting large (80,000 / 100,000 tokens, 80.0%)" in note
  assert "`/clear`" in note
  assert "`/session recall`" in note


@pytest.mark.parametrize("newest", [
  _codex_token_count(430_000, None),
  '{"type":"compacted","payload":{}}\n',
  '{"type":"event_msg","payload":{"type":"task_started"}}\n',
])
def test_codex_trailing_note_requires_current_window_measurement(codex_context_rollout, newest):
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  codex_context_rollout.write_text(_codex_token_count(430_000, 475_000) + newest)
  assert agent.trailing_note("sess-x") == ""


def test_codex_writable_fork_runs_in_its_workspace(tmp_path):
  """A writable fork's cwd is its isolated snapshot, never the project, and
  the sandbox is workspace-write with only the git metadata added."""
  from nemo.coding_agent import ForkWorkspaceSpec

  project = str(tmp_path / "proj")
  ws = str(tmp_path / "ws")
  git_dir = str(tmp_path / "proj" / ".git")
  agent = CodexCodingAgent(
    {}, "", None, None, read_only=True,
    workspace=ForkWorkspaceSpec(
      path=ws, branch="nemo/fork-x", add_dirs=(git_dir,)))
  agent._project_dir = project
  agent._model = "m"

  cmd = agent._build_command()

  assert cmd[cmd.index("--cwd") + 1] == ws
  assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
  assert cmd[cmd.index("--add-dir") + 1] == git_dir
  # The prompt tells the model where it may write and where it may only read.
  prompt = agent._prepare_prompt("go")
  assert ws in prompt and project in prompt and "READ-ONLY" in prompt


def test_a_default_codex_branch_inherits_full_access(tmp_path):
  """`/fork` inherits the parent session: the main Codex turn runs with no
  `--sandbox` (danger-full-access), so the default branch does too. The
  isolated branch is the one that passes workspace-write."""
  from nemo.coding_agent import ForkWorkspaceSpec

  ws = str(tmp_path / "ws")
  git_dir = str(tmp_path / "proj" / ".git")
  agent = CodexCodingAgent(
    {}, "", None, None, read_only=True,
    workspace=ForkWorkspaceSpec(
      path=ws, branch="nemo/fork-x", add_dirs=(git_dir,), full_access=True))
  agent._project_dir = str(tmp_path / "proj")
  agent._model = "m"

  cmd = agent._build_command()

  assert cmd[cmd.index("--cwd") + 1] == ws
  assert cmd[cmd.index("--sandbox") + 1] == "danger-full-access"
  prompt = agent._prepare_prompt("go")
  assert "inheriting this session's settings" in prompt


def test_control_codex_fork_without_a_workspace_stays_read_only(tmp_path):
  """Control for the test above: the flags follow the workspace, so dropping
  it restores the read-only sandbox."""
  agent = CodexCodingAgent({}, "", None, None, read_only=True)
  agent._project_dir = str(tmp_path / "proj")
  agent._model = "m"

  cmd = agent._build_command()

  assert cmd[cmd.index("--cwd") + 1] == str(tmp_path / "proj")
  assert cmd[cmd.index("--sandbox") + 1] == "read-only"
  assert "--add-dir" not in cmd


def test_a_cleared_codex_fork_gets_its_isolation_directive_again():
  """A fork's directives ride the FIRST turn of a Codex thread. `/clear` in a
  branch resets with resume="" — a brand-new thread that inherits nothing —
  so reset must re-arm them, or the fresh thread never learns it runs in an
  isolated workspace and must never touch the project."""
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel(),
                           read_only=True)
  first = agent._prepare_prompt("hi")
  assert "FORK MODE — read-only branch" in first
  # Later turns of the SAME thread carry the directive via thread context,
  # so it is (correctly) not re-injected.
  agent._session_id = "sess-1"
  assert "FORK MODE" not in agent._prepare_prompt("next")

  asyncio.run(agent.reset("/proj", "m", resume=""))
  again = agent._prepare_prompt("after clear")
  assert "FORK MODE — read-only branch" in again


def test_claude_official_and_deepseek_get_different_native_options(monkeypatch):
  from nemo.claude_agent import ClaudeCliSelection
  from nemo.coding_agent import EndpointConfig

  monkeypatch.setattr("nemo.claude_agent.resolve_claude_cli",
                      lambda: ClaudeCliSelection(version=(2, 1, 322)))
  monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
  monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
  agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  assert "xhigh" in agent.effort_options("", "claude-opus-5").levels
  agent.set_effort("xhigh")

  async def build_options():
    return agent._build_options("/tmp/project", "claude-opus-5")

  opts = asyncio.run(build_options())
  assert opts.effort is None
  assert opts.extra_args["effort"] == "xhigh"

  agent.set_endpoint(EndpointConfig(base_url="https://api.deepseek.com/anthropic"))
  deepseek = agent.effort_options("", "deepseek-v4-pro[1m]")
  assert deepseek.levels == ("low", "high", "max")
  assert dict(deepseek.aliases)["medium"] == "high"

  agent.set_endpoint(EndpointConfig(base_url="https://gateway.example"))
  assert agent.effort_options("", "claude-opus-5").levels is None


def test_claude_default_probe_uses_applied_model_instead_of_recommended_model():
  from nemo.claude_effort import resolve_claude_settings

  frames = [
    {"response": {
      "request_id": "initialize", "subtype": "success", "response": {
        "models": [{"value": "default", "resolvedModel": "claude-opus-5-5"}],
      },
    }},
    {"response": {
      "request_id": "get_settings", "subtype": "success", "response": {
        "effective": {"model": "sonnet"}, "applied": {"model": "claude-sonnet-5-5", "effort": "medium"},
      },
    }},
  ]
  result = subprocess.CompletedProcess([], 0, stdout="\n".join(map(json.dumps, frames)))
  with mock.patch("nemo.claude_effort.subprocess.run", return_value=result) as run:
    actual = resolve_claude_settings("claude", "/tmp/project", "default", {}, ("user", "project"))
  assert actual == ("claude-sonnet-5-5", "medium")
  assert "--model" not in run.call_args.args[0]
  assert run.call_args.kwargs["cwd"] == "/tmp/project"
  sent = [json.loads(line)["request"]["subtype"]
          for line in run.call_args.kwargs["input"].splitlines()]
  assert sent == ["initialize", "get_settings"]


@pytest.mark.parametrize(("configured", "expected"), [
  ("gpt-5.5", "gpt-5.5"),
  (None, "gpt-native-default"),
])
def test_native_codex_default_only_informs_display(configured, expected):
  replies = [
    {"id": 2, "result": {"config": {"model": configured}}},
    {"id": 3, "result": {"data": [
      {"model": "gpt-first-in-list", "isDefault": False},
      {"model": "gpt-native-default", "isDefault": True},
    ]}},
  ]
  proc = mock.Mock(returncode=0, wait=mock.AsyncMock())
  proc.stdin.drain = mock.AsyncMock()
  proc.stdout.readline = mock.AsyncMock(
    side_effect=[json.dumps(reply).encode() + b"\n" for reply in replies],
  )
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with mock.patch("nemo.codex_agent.asyncio.create_subprocess_exec",
                  new=mock.AsyncMock(return_value=proc)):
    assert agent.resolve_model("/tmp/project", "default") == expected
  agent._model = "default"
  assert "--model" not in agent._build_command()
