"""Tests for the EndpointConfig plumbing in each provider adapter.

EndpointConfig is now sourced from the preset registry at startup
(``--model deepseek-v4-pro``) or via ``/model`` switching, but the
shape and the per-adapter env translation is the same as it was when
``--base-url`` / ``--api-key`` were CLI flags. Claude additionally
fans the user-supplied model out across the ANTHROPIC_DEFAULT_*_MODEL
knobs so third-party endpoints that don't speak canonical Claude slugs
route everything to the remote model.
"""

from __future__ import annotations

import asyncio
import os
from unittest import mock

import pytest

from nemo.agent_factory import build_coding_agent
from nemo.claude_agent import ClaudeCodingAgent
from nemo.coding_agent import EndpointConfig
from nemo.codex_agent import CodexCodingAgent
from nemo.opencode_agent import OpenCodeCodingAgent


@pytest.fixture(autouse=True)
def _stub_cardkit_probe():
  """The CardKit capability probe (CARDKIT_PLAN.md Phase 0) does real HTTP
  at startup; unit tests driving main() must stay hermetic. The probe's own
  behavior is covered in tests/test_preflight.py."""
  with mock.patch("nemo.preflight.announce_cardkit_capability",
                  return_value="off"):
    yield


class _DummyDB:
  pass


class _DummyChannel:
  pass


def _strip_anthropic_env(monkeypatch_target_env=None):
  """Clear ANTHROPIC_*/CLAUDE_CODE_* so passthrough doesn't pollute assertions."""
  return mock.patch.dict(
    os.environ,
    {
      k: ""
      for k in (
        "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
      )
    },
    clear=False,
  )


# ---------------------------------------------------------------------------
# EndpointConfig basics
# ---------------------------------------------------------------------------

def test_endpoint_config_defaults_are_empty():
  ep = EndpointConfig()
  assert ep.base_url == ""
  assert ep.api_key == ""


def test_build_coding_agent_default_endpoint_is_noop():
  # No endpoint kwarg should still construct each adapter and leave the
  # adapter's _endpoint at the empty default.
  for provider, cls in (
    ("claude", ClaudeCodingAgent),
    ("codex", CodexCodingAgent),
    ("opencode", OpenCodeCodingAgent),
  ):
    agent = build_coding_agent(provider, {}, "oc_1", _DummyDB(), _DummyChannel())
    assert isinstance(agent, cls)
    assert agent._endpoint.base_url == ""
    assert agent._endpoint.api_key == ""


def test_build_coding_agent_threads_endpoint_to_adapter():
  ep = EndpointConfig(base_url="https://x.example/api", api_key="sk-1")
  agent = build_coding_agent(
    "claude", {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
  assert agent._endpoint is ep


# ---------------------------------------------------------------------------
# Claude adapter
# ---------------------------------------------------------------------------

def test_claude_endpoint_sets_anthropic_env():
  async def _run():
    with _strip_anthropic_env():
      ep = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-deepseek",
      )
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      opts = agent._build_options("/tmp/project", "deepseek-v4-pro")
      env = opts.env
      assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
      assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-deepseek"

  asyncio.run(_run())


def test_claude_endpoint_strips_trailing_v1_from_base_url():
  # The claude CLI appends /v1/messages to ANTHROPIC_BASE_URL, so a base
  # that already ends in /v1 (e.g. opencode.ai/zen/go, whose anthropic base
  # is shared with OpenAI-style SDKs that include the version prefix) would
  # double the segment and 404. Bases without /v1 are left alone.
  async def _run():
    with _strip_anthropic_env():
      ep = EndpointConfig(
        base_url="https://opencode.ai/zen/go/v1",
        api_key="sk-zen",
      )
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      env = agent._build_options("/tmp/project", "deepseek-v4-flash").env
      assert env["ANTHROPIC_BASE_URL"] == "https://opencode.ai/zen/go"

      ep2 = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-deepseek",
      )
      agent2 = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep2)
      env2 = agent2._build_options("/tmp/project", "deepseek-v4-pro").env
      assert env2["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"

  asyncio.run(_run())


def test_claude_endpoint_api_key_auth_style_sets_x_api_key():
  # zen/go only accepts x-api-key (ANTHROPIC_API_KEY); the default bearer
  # style (ANTHROPIC_AUTH_TOKEN) would 401 there. The default stays bearer.
  async def _run():
    with _strip_anthropic_env():
      ep = EndpointConfig(
        base_url="https://opencode.ai/zen/go",
        api_key="sk-zen",
        anthropic_auth="api_key",
      )
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      env = agent._build_options("/tmp/project", "deepseek-v4-flash").env
      assert env["ANTHROPIC_API_KEY"] == "sk-zen"
      assert "ANTHROPIC_AUTH_TOKEN" not in env

      ep2 = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-deepseek",
      )
      agent2 = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep2)
      env2 = agent2._build_options("/tmp/project", "deepseek-v4-pro").env
      assert env2["ANTHROPIC_AUTH_TOKEN"] == "sk-deepseek"
      assert "ANTHROPIC_API_KEY" not in env2

  asyncio.run(_run())


def test_claude_endpoint_auth_style_drops_stale_shell_token():
  # A daemon that started with a Bearer endpoint then /model-switched to a
  # zen/go-style x-api-key endpoint would otherwise carry a stale shell
  # ANTHROPIC_AUTH_TOKEN along with the new ANTHROPIC_API_KEY — the CLI
  # sends both headers and the gateway 401s on the Bearer even though the
  # x-api-key is correct. The declared auth style must win and drop the
  # opposite env var.
  async def _run():
    with _strip_anthropic_env(), mock.patch.dict(
      os.environ,
      {"ANTHROPIC_AUTH_TOKEN": "sk-stale-bearer"},
      clear=False,
    ):
      ep = EndpointConfig(
        base_url="https://opencode.ai/zen/go",
        api_key="sk-zen",
        anthropic_auth="api_key",
      )
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      env = agent._build_options("/tmp/project", "deepseek-v4-flash").env
      assert env["ANTHROPIC_API_KEY"] == "sk-zen"
      assert "ANTHROPIC_AUTH_TOKEN" not in env

    # And the reverse: switching a shell with a stale x-api-key to a Bearer
    # endpoint drops the API_KEY.
    with _strip_anthropic_env(), mock.patch.dict(
      os.environ,
      {"ANTHROPIC_API_KEY": "sk-stale-xapikey"},
      clear=False,
    ):
      ep2 = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-deepseek",
      )
      agent2 = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep2)
      env2 = agent2._build_options("/tmp/project", "deepseek-v4-pro").env
      assert env2["ANTHROPIC_AUTH_TOKEN"] == "sk-deepseek"
      assert "ANTHROPIC_API_KEY" not in env2

  asyncio.run(_run())


def test_claude_endpoint_fans_model_out_to_routing_env():
  # When base_url is set, the user-supplied model must reach every
  # internal Claude Code routing env so subagents / preset slugs all use
  # the same third-party model name.
  async def _run():
    with _strip_anthropic_env():
      ep = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-1",
      )
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      opts = agent._build_options("/tmp/project", "deepseek-v4-pro")
      env = opts.env
      assert env["ANTHROPIC_MODEL"] == "deepseek-v4-pro"
      assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "deepseek-v4-pro"
      assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "deepseek-v4-pro"
      assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4-pro"
      assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "deepseek-v4-pro"

  asyncio.run(_run())


def test_claude_no_endpoint_no_model_fanout():
  # With no base_url, the SDK talks to Anthropic directly and the model
  # fan-out env vars must be left alone — otherwise we'd break the
  # default routing (e.g. force claude-opus-4-7 to reply on every tier).
  async def _run():
    with _strip_anthropic_env():
      agent = ClaudeCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
      opts = agent._build_options("/tmp/project", "claude-opus-4-7")
      env = opts.env
      assert "ANTHROPIC_BASE_URL" not in env
      assert "ANTHROPIC_AUTH_TOKEN" not in env
      assert "ANTHROPIC_MODEL" not in env
      assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env

  asyncio.run(_run())


def test_claude_shell_env_passthrough_overlay():
  # User exported ANTHROPIC_DEFAULT_HAIKU_MODEL in their shell — that
  # should reach the SDK subprocess and survive even when --base-url
  # triggers fan-out (setdefault preserves existing values).
  async def _run():
    with _strip_anthropic_env(), mock.patch.dict(
      os.environ,
      {
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-v4-flash",
      },
      clear=False,
    ):
      ep = EndpointConfig(
        base_url="https://api.deepseek.com/anthropic", api_key="sk-1")
      agent = ClaudeCodingAgent(
        {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
      opts = agent._build_options("/tmp/project", "deepseek-v4-pro")
      env = opts.env
      # Flag still wins for base_url (we explicitly overwrite).
      assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
      # Pre-existing haiku override survives the fan-out.
      assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4-flash"
      # Other tiers got fanned-out from --model.
      assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "deepseek-v4-pro"

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# Codex adapter
# ---------------------------------------------------------------------------

def test_codex_endpoint_sets_openai_env():
  with mock.patch.dict(
    os.environ,
    {"OPENAI_BASE_URL": "", "OPENAI_API_KEY": "", "OPENAI_API_BASE": ""},
    clear=False,
  ):
    ep = EndpointConfig(base_url="https://router.example/v1", api_key="sk-2")
    agent = CodexCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
    env = agent._build_env()
    assert env["OPENAI_BASE_URL"] == "https://router.example/v1"
    assert env["OPENAI_API_KEY"] == "sk-2"


def test_codex_shell_env_passthrough_no_flag():
  # Shell-exported OPENAI_BASE_URL must reach the sidecar without
  # requiring --base-url. Previously the env builder filtered it out.
  with mock.patch.dict(
    os.environ,
    {
      "OPENAI_BASE_URL": "https://shell.example/v1",
      "OPENAI_API_BASE": "https://alt.example/v1",
    },
    clear=False,
  ):
    agent = CodexCodingAgent({}, "oc_1", _DummyDB(), _DummyChannel())
    env = agent._build_env()
    assert env["OPENAI_BASE_URL"] == "https://shell.example/v1"
    assert env["OPENAI_API_BASE"] == "https://alt.example/v1"


def test_codex_flag_overrides_shell_env():
  with mock.patch.dict(
    os.environ,
    {"OPENAI_BASE_URL": "https://shell.example/v1", "OPENAI_API_KEY": "shell-k"},
    clear=False,
  ):
    ep = EndpointConfig(base_url="https://flag.example/v1", api_key="flag-k")
    agent = CodexCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
    env = agent._build_env()
    assert env["OPENAI_BASE_URL"] == "https://flag.example/v1"
    assert env["OPENAI_API_KEY"] == "flag-k"


# ---------------------------------------------------------------------------
# OpenCode adapter
# ---------------------------------------------------------------------------

def test_opencode_endpoint_anthropic_prefix_only_writes_anthropic():
  with mock.patch.dict(
    os.environ,
    {"ANTHROPIC_BASE_URL": "", "ANTHROPIC_API_KEY": "",
     "OPENAI_BASE_URL": "", "OPENAI_API_KEY": ""},
    clear=False,
  ):
    ep = EndpointConfig(base_url="https://x.example/api", api_key="sk-3")
    agent = OpenCodeCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
    agent._project_dir = "/tmp/project"
    agent._model = "anthropic/claude-sonnet-4-6"
    env = agent._build_env()
    assert env["ANTHROPIC_BASE_URL"] == "https://x.example/api"
    assert env["ANTHROPIC_API_KEY"] == "sk-3"
    # OpenAI vars are left at their pre-existing (empty) values.
    assert env.get("OPENAI_BASE_URL", "") == ""
    assert env.get("OPENAI_API_KEY", "") == ""


def test_opencode_endpoint_openai_prefix_only_writes_openai():
  with mock.patch.dict(
    os.environ,
    {"ANTHROPIC_BASE_URL": "", "ANTHROPIC_API_KEY": "",
     "OPENAI_BASE_URL": "", "OPENAI_API_KEY": ""},
    clear=False,
  ):
    ep = EndpointConfig(base_url="https://x.example/v1", api_key="sk-4")
    agent = OpenCodeCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
    agent._project_dir = "/tmp/project"
    agent._model = "openai/gpt-4o"
    env = agent._build_env()
    assert env["OPENAI_BASE_URL"] == "https://x.example/v1"
    assert env["OPENAI_API_KEY"] == "sk-4"
    assert env.get("ANTHROPIC_BASE_URL", "") == ""
    assert env.get("ANTHROPIC_API_KEY", "") == ""


def test_opencode_endpoint_unknown_prefix_writes_both():
  # "default" or third-party prefix → defensive: set both env families.
  with mock.patch.dict(
    os.environ,
    {"ANTHROPIC_BASE_URL": "", "ANTHROPIC_API_KEY": "",
     "OPENAI_BASE_URL": "", "OPENAI_API_KEY": ""},
    clear=False,
  ):
    ep = EndpointConfig(base_url="https://x.example/api", api_key="sk-5")
    agent = OpenCodeCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=ep)
    agent._project_dir = "/tmp/project"
    agent._model = "default"
    env = agent._build_env()
    assert env["ANTHROPIC_BASE_URL"] == "https://x.example/api"
    assert env["OPENAI_BASE_URL"] == "https://x.example/api"
    assert env["ANTHROPIC_API_KEY"] == "sk-5"
    assert env["OPENAI_API_KEY"] == "sk-5"


# ---------------------------------------------------------------------------
# CLI preset expansion through __main__
# ---------------------------------------------------------------------------

def _fake_asyncio_run_capture(captured):
  def _runner(coro):
    captured["frame"] = coro.cr_frame
    coro.close()
    return 0
  return _runner


def test_cli_preset_expands_to_endpoint_and_remote_model(tmp_path):
  """`--model deepseek-v4-pro` resolves against the preset registry,
  expands to the per-protocol base_url + remote model id, and reads
  the api key from the named env var. None of the legacy
  --base-url/--api-key flags are needed."""
  from nemo.__main__ import main
  project = str(tmp_path)
  captured: dict[str, object] = {}
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--agent", "claude", "--model", "deepseek-v4-pro",
  ]
  with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
       mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]), \
       mock.patch("nemo.__main__.asyncio") as mock_asyncio:
    mock_asyncio.run.side_effect = _fake_asyncio_run_capture(captured)
    rc = main()
  assert rc == 0
  frame = captured["frame"]
  endpoint = frame.f_locals["endpoint"]
  # Claude provider → Anthropic-protocol endpoint & remote name from preset.
  assert endpoint.base_url == "https://api.deepseek.com/anthropic"
  assert endpoint.api_key == "sk-test"
  assert frame.f_locals["model"] == "deepseek-v4-pro[1m]"


def test_cli_preset_picks_protocol_for_provider(tmp_path):
  """Same preset, codex provider → OpenAI-protocol fields."""
  from nemo.__main__ import main
  project = str(tmp_path)
  captured: dict[str, object] = {}
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--agent", "codex", "--model", "deepseek-v4-pro",
  ]
  with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), \
       mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]), \
       mock.patch("nemo.__main__.asyncio") as mock_asyncio:
    mock_asyncio.run.side_effect = _fake_asyncio_run_capture(captured)
    rc = main()
  assert rc == 0
  frame = captured["frame"]
  endpoint = frame.f_locals["endpoint"]
  assert endpoint.base_url == "https://api.deepseek.com"  # no /anthropic
  assert frame.f_locals["model"] == "deepseek-v4-pro"     # no [1m] suffix


def test_cli_kimi_under_codex_agent_fails_fast(tmp_path):
  """`--agent codex --model kimi-for-coding` must fail at startup, not
  launch and 4xx on the first turn. The Kimi For Coding gateway gates
  its OpenAI endpoint to coding-agent clients only (returns
  access_terminated_error), so the preset declares no openai block —
  resolve_preset → supports("codex") False → _startup_fail.

  This is the asymmetric-provider regression risk the new schema
  introduces: nothing else in the catalog has one protocol but not
  the other, so without this test a future schema refactor could
  silently flip Kimi to allow codex and we wouldn't notice until
  someone tried it in prod.
  """
  from nemo.__main__ import main
  project = str(tmp_path)
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--agent", "codex", "--model", "kimi-for-coding",
  ]
  with mock.patch.dict(os.environ, {"KIMI_API_KEY": "sk-fake"}), \
       mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]):
    rc = main()
  assert rc == 1


def test_cli_preset_missing_api_key_env_is_error(tmp_path):
  """Preset declares api_key_env=DEEPSEEK_API_KEY but the var is
  unset → daemon must fail fast rather than spawning the SDK with an
  empty token."""
  from nemo.__main__ import main
  project = str(tmp_path)
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--model", "deepseek-v4-pro",
  ]
  env_no_key = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
  with mock.patch.dict(os.environ, env_no_key, clear=True), \
       mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]):
    rc = main()
  assert rc == 1


def test_cli_unknown_model_passes_through_unchanged(tmp_path):
  """A non-preset model id (raw provider slug) must skip preset
  expansion and reach main_loop verbatim, with an empty endpoint."""
  from nemo.__main__ import main
  project = str(tmp_path)
  captured: dict[str, object] = {}
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--agent", "claude", "--model", "claude-opus-4-7",
  ]
  with mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]), \
       mock.patch("nemo.__main__.asyncio") as mock_asyncio:
    mock_asyncio.run.side_effect = _fake_asyncio_run_capture(captured)
    rc = main()
  assert rc == 0
  frame = captured["frame"]
  assert frame.f_locals["model"] == "claude-opus-4-7"
  assert frame.f_locals["endpoint"].base_url == ""
  assert frame.f_locals["endpoint"].api_key == ""


def test_cli_retired_model_warns_and_falls_back(tmp_path):
  """A slug that has since been retired upstream (restart reusing the old
  `--model`) must degrade to the agent default with a start-card notice,
  not boot "successfully" and then fail on the first turn."""
  from nemo.__main__ import main
  from nemo.agent_factory import default_model_for_agent
  project = str(tmp_path)
  captured: dict[str, object] = {}
  argv = [
    "nemo", "--chat-id", "oc_1", "--project-dir", project,
    "--agent", "claude", "--model", "claude-opus-3-9",
  ]
  with mock.patch("sys.argv", argv), \
       mock.patch("nemo.__main__._ensure_agent_runtime"), \
       mock.patch("nemo.config.load_credentials",
                  return_value={"app_id": "a", "app_secret": "s", "email": ""}), \
       mock.patch("nemo.preflight.run_preflight", return_value=[]), \
       mock.patch("nemo.__main__.asyncio") as mock_asyncio:
    mock_asyncio.run.side_effect = _fake_asyncio_run_capture(captured)
    rc = main()
  assert rc == 0
  frame = captured["frame"]
  assert frame.f_locals["model"] == default_model_for_agent("claude")
  assert "claude-opus-3-9" in frame.f_locals["startup_notice"]


def test_boot_model_kept_when_catalog_unreadable():
  """`codex debug models` unreachable → the catalog degrades to just the
  models.json presets. That is not evidence the slug is gone, so the
  daemon must keep it rather than silently downgrading to gpt-5.5."""
  from nemo import agent_factory
  empty = agent_factory.ModelCatalog(note="Codex model catalog unavailable")
  with mock.patch.object(
      agent_factory, "query_codex_model_catalog", return_value=empty):
    model, notice = agent_factory.resolve_boot_model("codex", "gpt-6-turbo")
  assert model == "gpt-6-turbo"
  assert notice == ""


def test_codex_leaves_default_and_retired_models_to_backend():
  from nemo import agent_factory

  catalog = agent_factory.ModelCatalog(visible=("gpt-6.3-astra", "gpt-6.2-sol"))
  with mock.patch.object(agent_factory, "query_codex_model_catalog", return_value=catalog), \
       mock.patch("nemo.presets.resolve_preset", return_value=None), \
       mock.patch.dict("os.environ", {"OPENAI_BASE_URL": "", "OPENAI_API_BASE": ""}):
    assert agent_factory.resolve_boot_model("codex", "default") == ("default", "")
    model, notice = agent_factory.resolve_boot_model("codex", "gpt-5.5")
    assert model == "default"
    assert "gpt-5.5" in notice and "backend default" in notice
    assert agent_factory.resolve_boot_model("codex", "gpt-6.2-sol") == ("gpt-6.2-sol", "")


def test_codex_default_leaves_custom_gateway_model_selection_to_backend():
  from nemo import agent_factory

  with mock.patch.dict("os.environ", {"OPENAI_BASE_URL": "https://gateway.example/v1"}), \
       mock.patch.object(agent_factory, "query_codex_model_catalog") as catalog:
    assert agent_factory.resolve_boot_model("codex", "default") == ("default", "")
    assert agent_factory.resolve_boot_model("codex", "my-model") == ("my-model", "")
    catalog.assert_not_called()
