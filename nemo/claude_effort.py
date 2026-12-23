"""Reasoning settings for the Claude SDK and Claude Code adapters."""

import json
import os
import subprocess
import urllib.parse
import urllib.request

from .coding_agent import EffortOptions, EndpointConfig


CLAUDE_MODEL_SELECTORS = frozenset({"default", "fable", "opus", "sonnet", "haiku"})
MIN_XHIGH_CLAUDE_CLI = (2, 1, 111)
_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Documented Models API capabilities for Claude Code logins without an API key.
_OFFICIAL_LEVELS = {
  **dict.fromkeys((
    "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
    "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5",
    "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-haiku-5-5",
    "claude-fable-5", "claude-fable-5-1", "claude-fable-5-2",
  ), _LEVELS),
  "claude-opus-4-6": ("low", "medium", "high", "max"),
  "claude-sonnet-4-6": ("low", "medium", "high", "max"),
  "claude-haiku-4-5": (),
  "claude-sonnet-4-5": (),
}


def claude_effort_options(
  endpoint: EndpointConfig, model: str, supported: frozenset[str],
) -> EffortOptions:
  levels = endpoint.effort_levels
  aliases = endpoint.effort_aliases
  base = (endpoint.base_url or os.environ.get("ANTHROPIC_BASE_URL", "")).rstrip("/").removesuffix("/v1")
  if levels is None and base == "https://api.deepseek.com/anthropic" and (
    model.startswith(("deepseek-v4", "deepseek-flash"))
  ):
    levels = ("low", "high", "max")
    aliases = aliases or (("minimal", "low"), ("medium", "high"), ("xhigh", "high"))
  if levels is None and base in ("", "https://api.anthropic.com") and not any(
    os.environ.get(name) for name in (
      "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    )
  ):
    key = (endpoint.api_key if endpoint.anthropic_auth == "api_key" else "") or (
      os.environ.get("ANTHROPIC_API_KEY", "") if not endpoint.api_key else ""
    )
    if key and model.startswith("claude-"):
      levels = _api_effort_levels(model, key)
    if levels is None:
      levels = _OFFICIAL_LEVELS.get(model.removesuffix("-latest"))
  if levels is None:
    return EffortOptions()
  return EffortOptions(tuple(level for level in levels if level in supported), aliases=aliases)


def _api_effort_levels(model: str, key: str) -> tuple[str, ...] | None:
  resource = urllib.parse.quote(model, safe="")
  request = urllib.request.Request(
    f"https://api.anthropic.com/v1/models/{resource}",
    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
  )
  try:
    with urllib.request.urlopen(request, timeout=5) as response:
      effort = json.load(response)["capabilities"]["effort"]
    if effort["supported"] is False:
      return ()
    return tuple(level for level in _LEVELS if effort.get(level, {}).get("supported") is True)
  except (OSError, ValueError, KeyError, TypeError, AttributeError):
    return None


def resolve_claude_settings(
  path: str, project_dir: str, model: str, env: dict[str, str],
  setting_sources: tuple[str, ...],
) -> tuple[str, str]:
  """Read the model and effort Claude Code applies with no Nemo effort override."""
  requests = "".join(
    json.dumps({
      "type": "control_request", "request_id": command, "request": {"subtype": command},
    }) + "\n"
    for command in ("initialize", "get_settings")
  )
  args = [path, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
          "--verbose", "--setting-sources", ",".join(setting_sources)]
  if model != "default":
    args.extend(["--model", model])
  try:
    result = subprocess.run(args, input=requests, capture_output=True, text=True,
                            cwd=project_dir or None, env=env, check=True, timeout=8)
    for line in result.stdout.splitlines():
      reply = json.loads(line).get("response") or {}
      if reply.get("request_id") == "get_settings" and reply.get("subtype") == "success":
        applied = reply["response"]["applied"]
        selected = applied.get("model")
        effort = applied.get("effort")
        return (selected if isinstance(selected, str) and selected else model,
                effort if isinstance(effort, str) else "")
  except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
    pass
  return model, ""
