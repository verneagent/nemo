"""Tests for scrubbing a parent Claude session's env out of a daemon.

A Nemo daemon started from inside another Claude session inherits that
session's ANTHROPIC_*/CLAUDE_CODE_* model routing. The daemon must resolve
its own provider/model config instead — otherwise the stale small/haiku
model slug shadows WebFetch's summarizer and session-title generation
(2026-12-11, oc_623b670aac618d155b0c76a1da8f74d7: a local Qwen chat asked
omlx for ``deepseek-v4.1-flash`` and WebFetch failed with "There's an issue
with the selected model").

The same inheriting daemon also picks up ``DISABLE_PROMPT_CACHING`` from a
parent chat whose gateway opts out of ``cache_control``. Claude Code reads it
for every model, so the Qwen chat stopped attaching cache marks and omlx
reported ``cache_read`` 0 on every card (2026-12-13).
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import inspect
import os
from unittest import mock

import nemo.env_sanitize as env_sanitize
from nemo.claude_agent import ClaudeCodingAgent
from nemo.coding_agent import EndpointConfig


class _DummyDB:
  pass


class _DummyChannel:
  pass


# What a daemon inherits when it is launched from an agent's Bash tool inside
# a different chat that runs deepseek-v4.1-flash on the zen/go gateway.
_POLLUTED_ENV = {
  "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
  "CLAUDE_CODE_CHILD_SESSION": "1",
  "ANTHROPIC_BASE_URL": "https://opencode.ai/inference/anthropic",
  "ANTHROPIC_API_KEY": "oc_sk_from_the_parent_session",
  "ANTHROPIC_MODEL": "deepseek-v4.1-flash",
  "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-v4.1-flash",
  "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-v4.1-flash",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-v4.1-flash",
  "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-v4.1-flash",
  # The parent endpoint opts out of cache_control, so its Claude CLI runs with
  # the switch set — and the daemon started from that Bash tool inherits it.
  "DISABLE_PROMPT_CACHING": "1",
  "DISABLE_PROMPT_CACHING_HAIKU": "1",
}


@contextmanager
def _only_env(values: dict[str, str]) -> Iterator[None]:
  """Clear every sanitizer-managed key, then set ``values``."""
  saved = dict(os.environ)
  for key in list(os.environ):
    if key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "DISABLE_PROMPT_CACHING")):
      del os.environ[key]
  os.environ.update(values)
  try:
    yield
  finally:
    os.environ.clear()
    os.environ.update(saved)


def _qwen_options_env() -> dict[str, str]:
  """Build the SDK env for a chat on the local omlx Qwen preset."""
  async def _run():
    endpoint = EndpointConfig(
      base_url="http://127.0.0.1:8000", api_key="blacktree@")
    agent = ClaudeCodingAgent(
      {}, "oc_1", _DummyDB(), _DummyChannel(), endpoint=endpoint)
    return agent._build_options("/tmp/project", "Qwen4-35B-A3B-oQ8e-mtp").env
  return asyncio.run(_run())


def test_a_daemon_started_inside_a_claude_session_drops_the_sessions_model_env():
  env = {"PATH": "/usr/bin:/bin", **_POLLUTED_ENV}
  removed = env_sanitize.scrub_inherited_session_env(env)
  # Everything Claude-session-shaped is gone; unrelated shell state survives.
  assert env == {"PATH": "/usr/bin:/bin"}
  assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" in removed
  assert "ANTHROPIC_BASE_URL" in removed
  assert "CLAUDE_CODE_ENTRYPOINT" in removed
  # Not ANTHROPIC_/CLAUDE_CODE_-prefixed, so the first version of the scrub
  # missed it and the local Qwen chat reported cr 0 on every card.
  assert "DISABLE_PROMPT_CACHING" in removed
  assert "DISABLE_PROMPT_CACHING_HAIKU" in removed
  assert not any(k.startswith("DISABLE_PROMPT_CACHING") for k in env)


def test_control_a_plain_shell_prompt_caching_switch_is_left_alone():
  env = {"PATH": "/usr/bin", "DISABLE_PROMPT_CACHING": "1"}
  assert env_sanitize.scrub_inherited_session_env(env) == []
  assert env["DISABLE_PROMPT_CACHING"] == "1"


def test_control_a_plain_shell_env_is_left_alone():
  # No CLAUDE_CODE_ENTRYPOINT -> the vars came from the user's own shell and
  # are a supported configuration path (see test_endpoint_config.py's
  # test_claude_shell_env_passthrough_overlay).
  env = {
    "PATH": "/usr/bin",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-v4-flash",
  }
  assert env_sanitize.scrub_inherited_session_env(env) == []
  assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4-flash"


def test_the_local_preset_model_reaches_web_fetches_small_model():
  with _only_env(dict(_POLLUTED_ENV)):
    env_sanitize.scrub_inherited_session_env(os.environ)
    env = _qwen_options_env()

  for key in (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
  ):
    assert env[key] == "Qwen4-35B-A3B-oQ8e-mtp", key
  assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8000"


def test_the_local_chat_never_hands_a_leaked_cache_switch_to_the_cli():
  # The SDK builds the CLI env as {**os.environ, **options.env}. A stale shell
  # export has no session marker, so the startup scrub (correctly) leaves it
  # alone — the endpoint's own config must still win, or every claude agent on
  # this daemon loses prompt caching and omlx reports cr 0 (2026-12-13).
  with _only_env({"PATH": "/usr/bin:/bin", "DISABLE_PROMPT_CACHING": "1"}):
    env_sanitize.scrub_inherited_session_env(os.environ)
    cli_env = {**os.environ, **_qwen_options_env()}
  assert not cli_env.get("DISABLE_PROMPT_CACHING")


def test_control_without_the_scrub_the_leaked_small_model_still_wins():
  # Permanently pins the bug this fix removes: with the scrub patched out,
  # the inherited deepseek slug survives _build_env's setdefault fan-out and
  # WebFetch would ask the omlx endpoint for a model it does not serve.
  with _only_env(dict(_POLLUTED_ENV)), mock.patch.object(
    env_sanitize, "scrub_inherited_session_env", lambda environ: [],
  ):
    env_sanitize.scrub_inherited_session_env(os.environ)
    env = _qwen_options_env()

  assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4.1-flash"
  assert env["ANTHROPIC_MODEL"] == "deepseek-v4.1-flash"


def test_the_cli_entry_point_runs_the_scrub_at_startup():
  # Structural guard: main() must actually call the scrub, or the module's
  # tests would pass while the daemon keeps inheriting the parent session.
  from nemo import __main__ as entry

  tree = ast.parse(inspect.getsource(entry))
  main_fn = next(
    node for node in tree.body
    if isinstance(node, ast.FunctionDef) and node.name == "main")
  calls = [
    node for node in ast.walk(main_fn)
    if isinstance(node, ast.Call)
    and isinstance(node.func, ast.Name)
    and node.func.id == "scrub_inherited_session_env"
  ]
  assert calls, (
    "nemo.__main__.main() must call scrub_inherited_session_env(os.environ) "
    "before preset resolution (see nemo/env_sanitize.py)")
