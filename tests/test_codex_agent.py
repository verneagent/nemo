"""Tests for the CodexCodingAgent provider adapter."""

from __future__ import annotations

import asyncio
import json
import subprocess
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
from nemo.codex_agent import CodexCodingAgent


class _DummyDB:
  pass


class _DummyChannel:
  pass


@pytest.fixture(autouse=True)
def codex_on_path(monkeypatch):
  real_which = codex_agent.shutil.which
  monkeypatch.setattr(codex_agent.shutil, "which",
                      lambda name: "/path/bin/codex" if name == "codex" else real_which(name))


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


def test_codex_thread_params_preserve_model_and_sandbox():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  agent._project_dir = "/tmp/project"
  agent._model = "gpt-5-codex"
  params = agent._thread_params()
  assert params["cwd"] == "/tmp/project"
  assert params["model"] == "gpt-5-codex"
  assert params["approvalPolicy"] == "never"
  assert params["sandbox"] == "danger-full-access"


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
  assert agent._turn_params("hello")["effort"] == "max"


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


def test_codex_start_rejects_permission_mode():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel(), permission_mode="default")
  with pytest.raises(RuntimeError, match="bypassPermissions"):
    asyncio.run(agent.start("/tmp/project", "default"))


def test_codex_reports_missing_cli(monkeypatch):
  monkeypatch.setattr(codex_agent.shutil, "which", lambda name: None)
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with pytest.raises(RuntimeError, match="Codex CLI not found in PATH"):
    asyncio.run(agent.start("/tmp/project", "default"))


def test_codex_item_summary_variants():
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  assert agent._item_summary({"type": "commandExecution", "command": "ls -la"}) == "$ ls -la"
  # File-change preview shows basename only (mirrors Claude's Edit/Write).
  assert agent._item_summary({
    "type": "fileChange",
    "changes": [{"kind": {"type": "update"}, "path": "nemo/agent.py"}],
  }) == "update:agent.py"
  # Long commands are flattened + truncated to 60 chars with ellipsis.
  long_cmd = "python3 - <<'PY'\n" + "x = 1\n" * 30 + "PY"
  summary = agent._item_summary({"type": "commandExecution", "command": long_cmd})
  assert summary.startswith("$ ")
  assert summary.endswith("...")
  assert len(summary) <= 62  # "$ " + 60
  assert agent._item_summary({
    "type": "mcpToolCall", "server": "github", "tool": "fetch_pr",
  }) == "github: fetch_pr"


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

  params = agent._thread_params()

  assert params["cwd"] == ws
  assert params["sandbox"] == "workspace-write"
  assert agent._turn_params("go")["sandboxPolicy"]["writableRoots"] == [git_dir]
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

  params = agent._thread_params()

  assert params["cwd"] == ws
  assert params["sandbox"] == "danger-full-access"
  prompt = agent._prepare_prompt("go")
  assert "inheriting this session's settings" in prompt


def test_control_codex_fork_without_a_workspace_stays_read_only(tmp_path):
  """Control for the test above: the flags follow the workspace, so dropping
  it restores the read-only sandbox."""
  agent = CodexCodingAgent({}, "", None, None, read_only=True)
  agent._project_dir = str(tmp_path / "proj")
  agent._model = "m"

  params = agent._thread_params()

  assert params["cwd"] == str(tmp_path / "proj")
  assert params["sandbox"] == "read-only"
  assert "sandboxPolicy" not in agent._turn_params("go")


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
  replies = {
    "config/read": {"config": {"model": configured}},
    "model/list": {"data": [
      {"model": "gpt-first-in-list", "isDefault": False},
      {"model": "gpt-native-default", "isDefault": True},
    ]},
  }
  connection = mock.AsyncMock()
  connection.request.side_effect = lambda method, params: replies[method]
  agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
  with mock.patch.object(codex_agent.AppServer, "launch", return_value=connection):
    assert agent.resolve_model("/tmp/project", "default") == expected
  agent._model = "default"
  assert "model" not in agent._thread_params()
