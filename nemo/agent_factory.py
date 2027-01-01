"""Coding-agent factory.

"Agent" here means the coding-agent runtime / harness — Claude Agent SDK,
Codex CLI, or OpenCode — selected by the daemon's ``--agent`` flag and
runtime ``/agent`` command. (This is intentionally distinct from "model
provider" in the models.json schema — see nemo/presets.py; config lives in
~/.nemo/models.json — where ``provider`` groups models that share the same
upstream gateway like DeepSeek or Kimi.)
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Literal, get_args

from .antigravity_agent import AntigravityCodingAgent
from .channel import Channel
from .claude_agent import ClaudeCodingAgent
from .claude_cli_agent import ClaudeCliCodingAgent
from .coding_agent import CodingAgent, EffortOptions, EndpointConfig
from .codex_agent import CodexCodingAgent
from .codex_app_server import codex_cli_executable
from .db import Database
from .doubao_agent import DoubaoCodingAgent, doubao_models
from .opencode_agent import OpenCodeCodingAgent

type AgentKind = Literal[
  "claude", "codex", "opencode", "claude-cli", "antigravity", "doubao"]

AGENT_KINDS: frozenset[str] = frozenset(get_args(AgentKind.__value__))

DEFAULT_AGENT: AgentKind = "claude"

__all__ = [
  "AgentKind",
  "AGENT_KINDS",
  "DEFAULT_AGENT",
  "EndpointConfig",
  "ModelCatalog",
  "build_coding_agent",
  "default_model_for_agent",
  "is_model_compatible",
  "model_catalog_for_agent",
  "query_codex_model_catalog",
  "resolve_boot_model",
  "MediaVision",
  "model_media_vision",
]

@dataclass(frozen=True)
class ModelCatalog:
  """Model catalog for an agent kind.

  - ``visible``: full slugs shown in the picker.
  - ``api_only``: full slugs that require API auth (ChatGPT subscribers
    can't use these — e.g. codex-specialized variants). The picker labels
    these options ``(API-only)``.
  - ``hidden``: full slugs accepted but not shown (legacy / experimental).
  - ``aliases``: short name → canonical full slug (e.g. ``opus`` → ``claude-opus-5``).
  """
  visible: tuple[str, ...] = ()
  api_only: tuple[str, ...] = ()
  hidden: tuple[str, ...] = ()
  aliases: dict[str, str] = field(default_factory=dict)
  note: str = ""
  efforts: dict[str, EffortOptions] = field(default_factory=dict)

  def all_names(self) -> tuple[str, ...]:
    return (
      self.visible + self.api_only + self.hidden
      + tuple(self.aliases.keys())
    )


# Claude aliases mirror the Claude CLI's /model picker.
_CATALOG_BY_AGENT: dict[AgentKind, ModelCatalog] = {
  "claude": ModelCatalog(
    visible=(
      "default",
      "claude-fable-5",
      "claude-opus-5",
      "claude-sonnet-5",
      "claude-haiku-4-5",
      "opusplan",
      "claude-opus-5-5",
      "claude-opus-5-6",
      "claude-sonnet-5-5",
      "claude-sonnet-5-6",
      "claude-haiku-5-5",
    ),
    hidden=(
      "claude-opus-4-8",
      "claude-opus-4-7",
      "claude-opus-4-6",
      "claude-sonnet-4-6",
      "claude-sonnet-4-5",
    ),
    aliases={name: name for name in ("fable", "opus", "sonnet", "haiku")},
  ),
  "opencode": ModelCatalog(
    note=(
      "Dynamic models come from the local OpenCode config. Use full "
      "`provider/model` names from `opencode models`, or `default` to keep "
      "OpenCode's configured default."
    ),
  ),
  # The live list comes from `agy models` (requires a signed-in CLI);
  # `default` keeps whatever the CLI would pick on its own.
  "antigravity": ModelCatalog(
    note=(
      "Dynamic models come from `agy models` for the CLI's signed-in "
      "account. Use a model id shown there, or `default`."
    ),
  ),
}

# claude-cli (pty-driven interactive TUI) accepts the same model slugs as the
# SDK-backed claude agent — it's the same binary, just driven differently.
_CATALOG_BY_AGENT["claude-cli"] = _CATALOG_BY_AGENT["claude"]


def default_model_for_agent(agent: AgentKind) -> str:
  """Return the shared selector for the agent's native default."""
  return "default"


def _preset_names_for_agent(agent: AgentKind) -> tuple[str, ...]:
  """Names of model presets whose endpoints are populated for ``agent``."""
  from .presets import load_presets
  return tuple(
    name for name, p in load_presets().items() if p.supports(agent)
  )


def _codex_model_sort_key(item: object, index: int) -> tuple[int, int]:
  if not isinstance(item, dict):
    return (1_000_000, index)
  priority = item.get("priority")
  if isinstance(priority, int):
    return (priority, index)
  return (1_000_000, index)


def query_codex_model_catalog(executable: str = "", *, project_dir: str = "") -> ModelCatalog:
  """Read Codex's live model catalog via `codex debug models`."""
  try:
    result = subprocess.run(
      [executable or codex_cli_executable(), "debug", "models"],
      cwd=project_dir or None,
      capture_output=True,
      text=True,
      timeout=10,
      check=False,
    )
  except (OSError, subprocess.TimeoutExpired) as exc:
    return ModelCatalog(note=f"Codex model catalog unavailable: {exc}")
  if result.returncode != 0:
    detail = (result.stderr or result.stdout).strip()
    suffix = f": {detail}" if detail else ""
    return ModelCatalog(note=f"Codex model catalog unavailable{suffix}")
  try:
    parsed = json.loads(result.stdout)
  except json.JSONDecodeError as exc:
    return ModelCatalog(note=f"Codex model catalog unreadable: {exc}")
  if not isinstance(parsed, dict):
    return ModelCatalog(note="Codex model catalog unreadable: expected object")
  raw_models = parsed.get("models")
  if not isinstance(raw_models, list):
    return ModelCatalog(note="Codex model catalog unreadable: missing models")

  visible: list[str] = []
  hidden: list[str] = []
  efforts: dict[str, EffortOptions] = {}
  for _, item in sorted(
    enumerate(raw_models),
    key=lambda pair: _codex_model_sort_key(pair[1], pair[0]),
  ):
    if not isinstance(item, dict):
      continue
    slug = item.get("slug")
    if not isinstance(slug, str) or not slug:
      continue
    levels = item.get("supported_reasoning_levels")
    if isinstance(levels, list):
      default = item.get("default_reasoning_level")
      efforts[slug] = EffortOptions(
        tuple(entry["effort"] for entry in levels
              if isinstance(entry, dict) and isinstance(entry.get("effort"), str)),
        default=default if isinstance(default, str) else "",
      )
    if item.get("visibility") == "list":
      visible.append(slug)
  return ModelCatalog(
    visible=tuple(dict.fromkeys(visible)),
    hidden=tuple(dict.fromkeys(hidden)),
    note="Dynamic models from `codex debug models`.",
    efforts=efforts,
  )


def model_catalog_for_agent(
  agent: AgentKind,
  project_dir: str = "",
) -> ModelCatalog:
  if agent == "doubao":
    models = doubao_models(project_dir)
    return ModelCatalog(
      visible=tuple(dict.fromkeys(("default", *(entry.id for entry in models)))),
      note="Models come from the signed-in Doubao CLI. Select default to follow Doubao.",
      efforts={
        entry.id: EffortOptions(entry.efforts, default=entry.default_effort)
        for entry in models
      },
    )
  if agent == "opencode":
    from .opencode_agent import query_opencode_model_catalog_data
    models, note = query_opencode_model_catalog_data(project_dir)
    presets = _preset_names_for_agent(agent)
    visible = tuple(dict.fromkeys(("default", *models, *presets)))
    return ModelCatalog(visible=visible, note=note)
  if agent == "antigravity":
    from .antigravity_agent import query_model_catalog_data
    models, note = query_model_catalog_data()
    presets = _preset_names_for_agent(agent)
    # `default` first: it is always valid and means "let agy decide".
    visible = tuple(dict.fromkeys(("default", *models, *presets)))
    return ModelCatalog(visible=visible, note=note)
  if agent == "codex":
    base = query_codex_model_catalog(project_dir=project_dir)
    presets = _preset_names_for_agent(agent)
    existing = set(base.all_names())
    extra = tuple(p for p in presets if p not in existing)
    return ModelCatalog(
      visible=("default", *base.visible, *extra),
      api_only=base.api_only,
      hidden=base.hidden,
      aliases=base.aliases,
      note=base.note,
      efforts=base.efforts,
    )
  base = _CATALOG_BY_AGENT.get(agent, ModelCatalog())
  presets = _preset_names_for_agent(agent)
  if not presets:
    return base
  # Drop any preset name that already lives in the static catalog so
  # /model listing doesn't duplicate.
  existing = set(base.all_names())
  extra = tuple(p for p in presets if p not in existing)
  return ModelCatalog(
    visible=base.visible + extra,
    api_only=base.api_only,
    hidden=base.hidden,
    aliases=base.aliases,
    note=base.note,
  )


def is_model_compatible(
  agent: AgentKind,
  model: str,
  project_dir: str = "",
) -> bool:
  candidate = model.strip().lower()
  if candidate == "default":
    return True
  if agent == "doubao":
    models = doubao_models(project_dir)
    return bool(candidate) and (not models or any(entry.id == candidate for entry in models))
  # Preset names expand to agent-specific endpoints, so they're
  # compatible iff the preset itself supports this agent kind — short-
  # circuit before falling back to the static catalog.
  from .presets import resolve_preset
  preset = resolve_preset(candidate)
  if preset is not None:
    return preset.supports(agent)
  if agent == "opencode":
    catalog = model_catalog_for_agent(agent, project_dir)
    if candidate in catalog.all_names():
      return True
    # OpenCode resolves the actual provider at the SDK layer, and the
    # live catalog isn't always reachable (pytest, fresh installs).
    # Accept any ``provider/model`` slug as a compatibility fallback.
    return "/" in candidate
  if agent == "antigravity":
    if not candidate:
      return False
    catalog = model_catalog_for_agent(agent, project_dir)
    if candidate in catalog.all_names():
      return True
    # `agy models` needs a signed-in CLI. When the live list is
    # unavailable we cannot disprove a slug, so accept it and let the
    # CLI validate server-side instead of blocking every model.
    return not _catalog_is_authoritative(agent, project_dir)
  return candidate in model_catalog_for_agent(
    agent,
    project_dir,
  ).all_names()


def _catalog_is_authoritative(agent: AgentKind, project_dir: str = "") -> bool:
  """Whether ``agent``'s model list can be trusted to be complete.

  claude / claude-cli ship a static compiled-in catalog, so it always is.
  codex and opencode read theirs from an external CLI (`codex debug
  models`, the opencode config); when that call fails the catalog
  degrades to just the models.json presets, which says nothing about
  whether a native slug still exists.
  """
  if agent in ("claude", "claude-cli"):
    return True
  if agent == "doubao":
    return bool(doubao_models(project_dir))
  if agent == "opencode":
    from .opencode_agent import query_opencode_model_catalog_data
    models, _ = query_opencode_model_catalog_data(project_dir)
    return bool(models)
  if agent == "antigravity":
    from .antigravity_agent import query_model_catalog_data
    models, _ = query_model_catalog_data()
    return bool(models)
  return False


def resolve_boot_model(
  agent: AgentKind,
  model: str,
  project_dir: str = "",
) -> tuple[str, str]:
  """Resolve the model a daemon should actually boot with.

  Returns ``(model, notice)``. A model retired upstream (Claude/Codex
  rotate slugs) otherwise boots fine and only fails on the first turn,
  which reads as "restart succeeded, then the bot went silent" — so fall
  back to the agent default and hand back a notice for the start card.
  Only downgrades when the catalog is authoritative; an unreadable
  catalog is not evidence that the model is gone.
  """
  if model == "default":
    return model, ""
  if agent == "codex":
    from .presets import resolve_preset

    base = (os.environ.get("OPENAI_BASE_URL") or os.environ.get("OPENAI_API_BASE") or "").rstrip("/")
    if base not in ("", "https://api.openai.com", "https://api.openai.com/v1") or resolve_preset(model):
      return model, ""
    catalog = query_codex_model_catalog(project_dir=project_dir)
    if not catalog.visible or model in catalog.all_names():
      return model, ""
    return "default", f"Model `{model}` is unavailable for {agent}. Using the backend default."
  if is_model_compatible(agent, model, project_dir):
    return model, ""
  if not _catalog_is_authoritative(agent, project_dir):
    return model, ""
  fallback = default_model_for_agent(agent)
  return fallback, (
    f"Model `{model}` is unavailable for {agent} — fell back to `{fallback}`"
  )


@dataclass(frozen=True)
class MediaVision:
  """Which media inputs a model can natively see.

  ``image`` and ``video`` are independent: Claude/Codex see images (via Read /
  view_image) but not video; a text-only model (deepseek/kimi) sees neither; a
  multimodal preset may see both. A False axis means the corresponding
  ``[image:]`` / ``[video:]`` marker is routed to the nemo-vision shell tool.
  """
  image: bool = False
  video: bool = False


def model_media_vision(agent: AgentKind, model: str) -> MediaVision:
  """Native media support for ``model`` under ``agent``.

  Presets declare it in models.json's ``vision`` block (default text-only).
  A non-preset is the agent's own built-in model: Claude (Read) and Codex
  (view_image) ingest images natively, none ingest video, and OpenCode's
  default is typically a frontier model — so assume image-yes / video-no.
  """
  if agent == "doubao":
    return MediaVision(image=True)
  from .presets import load_presets, resolve_preset
  preset = resolve_preset(model)
  if preset is None:
    # After a preset /model switch the live model is the resolved remote id
    # (e.g. "deepseek-v4-pro[1m]"), not the preset name — resolve_preset only
    # matches names, so map the remote id back to its preset here. Without
    # this a text-only preset reads as a vision model and gets no nemo-vision
    # hint.
    for candidate in load_presets().values():
      if candidate.remote_for(agent) == model:
        preset = candidate
        break
  if preset is not None:
    return MediaVision(image=preset.sees_image, video=preset.sees_video)
  return MediaVision(image=True, video=False)


def build_coding_agent(
  agent: AgentKind,
  credentials: dict[str, str],
  chat_id: str,
  db: Database,
  channel: Channel,
  *,
  permission_mode: str = "bypassPermissions",
  system_prompt: str = "",
  endpoint: EndpointConfig | None = None,
) -> CodingAgent:
  endpoint = endpoint or EndpointConfig()
  if agent == "claude":
    return ClaudeCodingAgent(
      credentials, chat_id, db, channel,
      permission_mode=permission_mode,
      system_prompt=system_prompt,
      endpoint=endpoint,
    )
  if agent == "claude-cli":
    return ClaudeCliCodingAgent(
      credentials, chat_id, db, channel,
      permission_mode=permission_mode,
      system_prompt=system_prompt,
      endpoint=endpoint,
    )
  if agent == "codex":
    return CodexCodingAgent(
      credentials, chat_id, db, channel,
      permission_mode=permission_mode,
      system_prompt=system_prompt,
      endpoint=endpoint,
    )
  if agent == "opencode":
    return OpenCodeCodingAgent(
      credentials, chat_id, db, channel,
      permission_mode=permission_mode,
      system_prompt=system_prompt,
      endpoint=endpoint,
    )
  if agent == "antigravity":
    return AntigravityCodingAgent(
      credentials, chat_id, db, channel,
      permission_mode=permission_mode,
      system_prompt=system_prompt,
      endpoint=endpoint,
    )
  if agent == "doubao":
    return DoubaoCodingAgent(permission_mode=permission_mode, system_prompt=system_prompt)
  raise ValueError(f"Unsupported agent: {agent}")
