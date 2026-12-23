"""Model preset registry.

A *model preset* is a logical model name (e.g. ``deepseek-v4-pro``) that
expands at startup or on ``/model`` switch into:

  - the endpoint URL for the active coding agent's wire protocol
    (Anthropic-format for ``--agent claude``, OpenAI-format for
    ``--agent codex``),
  - the API key, resolved from an environment variable so secrets stay
    out of argv / config dumps,
  - the actual model id sent to the remote (which may differ between
    protocols — e.g. DeepSeek advertises ``deepseek-v4-pro`` on its
    OpenAI endpoint but ``deepseek-v4-pro[1m]`` on its Anthropic
    endpoint).

The on-disk schema is provider-grouped JSON so multiple models that
share a base URL / API key don't have to repeat themselves::

    {
      "providers": {
        "deepseek": {
          "anthropic": {
            "baseURL": "https://api.deepseek.com/anthropic",
            "apiKey": "{env:DEEPSEEK_API_KEY}"
          },
          "openai": {
            "baseURL": "https://api.deepseek.com",
            "apiKey": "{env:DEEPSEEK_API_KEY}"
          },
          "models": {
            "deepseek-v4-pro": {
              "anthropic": { "remote": "deepseek-v4-pro[1m]" }
            },
            "deepseek-v4-flash": {}
          }
        }
      }
    }

A model is **callable under a given agent kind** iff its parent provider
declares the matching protocol block. A model's per-protocol ``remote``
override falls back to the model id itself when omitted.

An optional ``agents`` allowlist gates which agent kinds can reach a
provider's models — ``{ "agents": ["opencode"] }``. Without it, a preset is
reachable iff the matching protocol URL is populated; with it, the list wins
outright. This exists because URL-presence is necessary but not sufficient:
opencode.ai/zen/go/v1 fills both the anthropic and openai blocks yet is a
chat-only proxy that breaks agentic tool use (claude: 422 on Anthropic tools,
codex: 404 on /responses), so its models must be hidden from those pickers.
May sit at the provider level (a default for its models) and/or per-model
(a replacement; an empty ``[]`` opts back out to URL-based reachability)::

        "opencode-go": {
          "anthropic": { "baseURL": "…" },
          "openai":    { "baseURL": "…" },
          "agents": ["opencode"],
          "models": { "oc-kimi-k3": {} }
        }

An optional ``sync`` block turns a provider into a *dynamic* preset source.
Instead of hand-maintaining one ``models`` entry per upstream model id,
nemo fetches the provider's OpenAI-format ``/models`` listing and
synthesises one preset per returned id, named ``<prefix><id>``. This is how
``oc-deepseek-v4.1-flash`` can appear the moment the zen/go gateway starts
serving it, without editing this file::

        "opencode-go": {
          "openai": { "baseURL": "https://opencode.ai/zen/go/v1", "apiKey": "{env:OPENCODE_GO_API_KEY}" },
          "sync": { "prefix": "oc-" },
          "models": { … }           # hand-written entries still win on name clash
        }

``sync`` accepts ``true`` (empty prefix — the preset name IS the model id),
a ``"prefix"`` string shorthand, or an object ``{"prefix": "…"}``. The
listing comes from the ``openai`` protocol block (the ``/models`` endpoint
is OpenAI-format); a provider with only an ``anthropic`` block can't be
synced. The synthesized preset inherits the provider's URLs, API key, auth
style and ``agents`` allowlist, with both remotes set to the bare model id —
exactly the shape of a hand-written ``oc-*`` entry, so routing at turn time
is identical. Synced presets are fetched lazily (first ``load_presets``),
cached for a few minutes, and never fail startup — a network error degrades
to just the hand-written presets. A caveat: ``/models`` lists the *catalog*,
not the *enabled* set, so a model the account has disabled (403 "Model
access is disabled" at request time) still appears — enablement is only
observable by actually calling the model.

An optional ``vision`` block declares the native media input the model
accepts — ``{ "image": bool, "video": bool }`` — so incoming media that the
model can't see gets routed to the ``nemo-vision`` shell tool instead. It may
sit at the provider level (a default for its models) and/or per-model (a
field-by-field override). Omitted entirely → text-only (image+video False),
which is the right default for coding presets like deepseek/kimi::

        "qwen": {
          "openai": { "baseURL": "…", "apiKey": "{env:DASHSCOPE_API_KEY}" },
          "vision": { "image": true, "video": false },
          "models": {
            "qwen-vl-max": { "vision": { "image": true, "video": true } },
            "qwen-text":   { "vision": { "image": false } }
          }
        }

Sources, in order of precedence (later overrides earlier):
  1. ``nemo/models.json`` — a default ``builtin_path`` hook that the package
     does NOT ship (the file is absent → reads as ``{}``). Provider/model
     config (endpoints, API-key env, remote slugs) is *deployment* config, not
     package code, so the published package carries no presets and no
     opinionated endpoints. (Drop a file here only if a fork wants to ship
     defaults.)
  2. ``~/.nemo/models.json`` — where presets actually live. Same schema,
     merged at the provider level (a user-defined provider entry fully
     replaces the base's entry for that name; entries it doesn't touch pass
     through). Each deployment defines its own here; without it there are no
     third-party presets (plain Anthropic model ids still work — they need no
     preset).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .coding_agent import EndpointConfig

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal flat record — one per (provider, model) pair after flattening.
# Public API (resolve_preset / endpoint_for / remote_for) is unchanged.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Preset:
  """A logical model name + how to reach it.

  Stays a flat per-model record after flattening the provider-grouped
  on-disk schema. Callers (agent_factory, agent.py, commands.py) treat
  this as the unit of /model dispatch.
  """
  name: str
  # `{env:VAR}` apiKeys keep secrets out of argv / ps / config dumps and are
  # preferred for shared/remote providers. `api_key_env` is the VAR name.
  api_key_env: str = ""
  # A literal apiKey written straight in models.json. Allowed because
  # ~/.nemo/models.json is user-private and never committed (the package
  # ships none) — convenient for local/self-hosted endpoints (e.g. an MLX
  # server). Takes precedence over `api_key_env` in endpoint_for. Empty
  # `api_key_env` + empty literal means no key (the agent's default auth).
  api_key_literal: str = ""
  # Anthropic-protocol endpoint. Empty → not callable via --agent claude
  # (or via opencode against an anthropic/* model).
  anthropic_url: str = ""
  anthropic_remote: str = ""
  anthropic_effort: tuple[str, ...] | None = None
  anthropic_effort_aliases: tuple[tuple[str, str], ...] = ()
  # Anthropic-protocol auth header style ("bearer" | "api_key"), from the
  # ``anthropic.auth`` block. Gateways like opencode.ai/zen/go only accept
  # ``x-api-key``, which the claude adapter reads off ``anthropic_auth``.
  anthropic_auth: str = "bearer"
  # From the ``anthropic.disablePromptCaching`` flag: a per-endpoint escape
  # hatch for a gateway that rejects the CLI's ``cache_control`` blocks, which
  # makes the adapter export DISABLE_PROMPT_CACHING=1 for it. Not a cost knob:
  # opencode.ai accepts the blocks and prefix-caches without them (measured
  # 2026-11-17), so enabling it there changes neither hit rate nor bill.
  # This flag is the only way to set it: the endpoints are authoritative, so a
  # daemon-wide ``export DISABLE_PROMPT_CACHING=1`` is overridden (a value
  # inherited from a parent chat caused cr 0 on every card, 2026-12-13).
  disable_prompt_caching: bool = False
  # OpenAI-protocol endpoint. Empty → not callable via --agent codex
  # (or via opencode against an openai/* model).
  openai_url: str = ""
  openai_remote: str = ""
  openai_effort: tuple[str, ...] | None = None
  openai_effort_aliases: tuple[tuple[str, str], ...] = ()
  # Native media input the model accepts, from the `vision` block. Drives
  # whether incoming [image:]/[video:] markers need a nemo-vision hint.
  # Third-party presets default to text-only (False/False) — declare the
  # block to opt a VL model out of the hint.
  sees_image: bool = False
  sees_video: bool = False
  # Explicit agent-kind allowlist, from the `agents` block. Non-empty →
  # the model is reachable ONLY via these agents, regardless of which
  # protocol URLs are populated (see supports). Empty → URL-based
  # reachability.
  agents: tuple[str, ...] = ()

  def supports(self, agent: str) -> bool:
    # An explicit allowlist gates reachability outright. This matters
    # because URL-presence is necessary but not sufficient: a chat-only
    # proxy like opencode.ai/zen/go/v1 fills both protocol blocks yet
    # breaks agentic tool use (claude: 422 on Anthropic tools, codex:
    # 404 on /responses) — so its models must be hidden from those
    # pickers even though the URLs exist.
    if self.agents:
      return agent in self.agents
    if agent == "claude":
      return bool(self.anthropic_url)
    if agent == "codex":
      return bool(self.openai_url)
    if agent == "opencode":
      # OpenCode resolves the actual provider from the model slug
      # prefix at the SDK layer; either url being set is enough for us
      # to plumb env vars through.
      return bool(self.anthropic_url or self.openai_url)
    return False

  def remote_for(self, agent: str) -> str:
    """The model id to send downstream when the active agent is ``agent``."""
    if agent == "claude":
      return self.anthropic_remote or self.name
    if agent == "codex":
      return self.openai_remote or self.name
    return self.name

  def base_url_for(self, agent: str) -> str:
    if agent == "claude":
      return self.anthropic_url
    if agent == "codex":
      return self.openai_url
    if agent == "opencode":
      return self.anthropic_url or self.openai_url
    return ""

  def endpoint_for(self, agent: str) -> EndpointConfig:
    """Materialise the per-turn endpoint config for ``agent``.

    Returns an empty ``EndpointConfig`` (no overrides) when this preset
    doesn't apply to ``agent`` — caller should pre-check ``supports``.
    """
    base = self.base_url_for(agent)
    # A literal key wins; otherwise resolve the env var at use-time.
    api_key = self.api_key_literal or (
      os.environ.get(self.api_key_env, "") if self.api_key_env else "")
    return EndpointConfig(
      base_url=base,
      effort_levels=self.anthropic_effort if agent == "claude" else self.openai_effort,
      effort_aliases=(self.anthropic_effort_aliases if agent == "claude"
                      else self.openai_effort_aliases),
      api_key=api_key,
      anthropic_auth=self.anthropic_auth,
      disable_prompt_caching=self.disable_prompt_caching,
    )


# ---------------------------------------------------------------------------
# JSON loading + flattening
# ---------------------------------------------------------------------------


_ENV_PATTERN = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")


def _parse_api_key(raw: object, *, where: str) -> tuple[str, str]:
  """Parse an apiKey into ``(env_var_name, literal)`` — exactly one is set.

  ``{env:VARNAME}`` → (``VARNAME``, "") — resolved from the environment at
  use-time (preferred for shared/remote secrets). Any other non-empty string
  → ("", literal): a literal key, allowed because ~/.nemo/models.json is
  user-private and uncommitted (handy for local/self-hosted endpoints).
  Missing/blank/non-string → ("", "").
  """
  if raw is None or raw == "":
    return "", ""
  if not isinstance(raw, str):
    log.warning("%s: apiKey must be a string, got %s — ignoring",
                where, type(raw).__name__)
    return "", ""
  raw = raw.strip()
  m = _ENV_PATTERN.match(raw)
  if m:
    return m.group(1), ""
  return "", raw


def _parse_flag(raw: object, *, where: str) -> bool:
  """Parse an optional boolean. Missing → False; non-bool → warn + False."""
  if raw is None:
    return False
  if isinstance(raw, bool):
    return raw
  log.warning("%s must be a boolean, got %s — ignoring",
              where, type(raw).__name__)
  return False


def _protocol_flag(provider_data: dict, key: str, flag: str) -> bool:
  """Read an optional boolean out of one protocol section.

  e.g. ``anthropic.disablePromptCaching`` — a per-endpoint adapter knob that
  has no business being provider-wide.
  """
  raw = provider_data.get(key)
  if not isinstance(raw, dict):
    return False
  return _parse_flag(raw.get(flag), where=f"provider.{key}.{flag}")


def _protocol_block(provider_data: dict, key: str) -> tuple[str, str, str, str]:
  """Pull (baseURL, api_key_env, api_key_literal, auth) out of one protocol section."""
  raw = provider_data.get(key)
  if not isinstance(raw, dict):
    return "", "", "", ""
  base = raw.get("baseURL", "")
  if not isinstance(base, str):
    log.warning("provider.%s.baseURL must be a string, got %s",
                key, type(base).__name__)
    base = ""
  api_key_env, api_key_literal = _parse_api_key(
    raw.get("apiKey"), where=f"provider.{key}.apiKey")
  auth = raw.get("auth", "")
  if not isinstance(auth, str):
    log.warning("provider.%s.auth must be a string, got %s",
                key, type(auth).__name__)
    auth = ""
  return base, api_key_env, api_key_literal, auth


def _effort_levels(model: object, protocol: str) -> tuple[str, ...] | None:
  if not isinstance(model, dict) or not isinstance(block := model.get(protocol), dict):
    return None
  levels = block.get("effort")
  if isinstance(levels, list) and all(isinstance(level, str) and level for level in levels):
    return tuple(dict.fromkeys(levels))
  return None


def _effort_aliases(model: object, protocol: str) -> tuple[tuple[str, str], ...]:
  if not isinstance(model, dict) or not isinstance(block := model.get(protocol), dict):
    return ()
  aliases = block.get("effortAliases")
  if not isinstance(aliases, dict):
    return ()
  return tuple((alias, level) for alias, level in aliases.items()
               if isinstance(alias, str) and isinstance(level, str))


def _model_remote(model_data: object, protocol: str) -> str:
  """Pull the per-protocol ``remote`` override from one model entry."""
  if not isinstance(model_data, dict):
    return ""
  sub = model_data.get(protocol)
  if not isinstance(sub, dict):
    return ""
  remote = sub.get("remote", "")
  if not isinstance(remote, str):
    log.warning("model.%s.remote must be a string, got %s",
                protocol, type(remote).__name__)
    return ""
  return remote


def _parse_vision(
  raw: object, default_image: bool, default_video: bool,
) -> tuple[bool, bool]:
  """Parse a ``vision`` block into ``(sees_image, sees_video)``.

  Missing block → inherit the passed defaults (provider default for a model,
  ``False`` for a provider). Each field falls back to its default when absent
  or non-boolean, so a model can override just ``image`` and keep the
  provider's ``video``.
  """
  if not isinstance(raw, dict):
    return default_image, default_video
  image = raw.get("image", default_image)
  video = raw.get("video", default_video)
  if not isinstance(image, bool):
    log.warning("vision.image must be a bool, got %s", type(image).__name__)
    image = default_image
  if not isinstance(video, bool):
    log.warning("vision.video must be a bool, got %s", type(video).__name__)
    video = default_video
  return image, video


_KNOWN_AGENT_KINDS: frozenset[str] = frozenset(
  ("claude", "codex", "opencode", "claude-cli", "antigravity"))


def _parse_agents(raw: object, default: tuple[str, ...]) -> tuple[str, ...]:
  """Parse an ``agents`` allowlist into a tuple of agent kinds.

  Absent or non-list → ``default`` (a provider's allowlist, or ``()``).
  Entries are kept only when they name a known agent kind; unknown ones
  are dropped with a warning so a typo can't silently change a model's
  reachability.
  """
  if not isinstance(raw, list):
    return default
  kept = tuple(a for a in raw if isinstance(a, str) and a in _KNOWN_AGENT_KINDS)
  dropped = tuple(
    a for a in raw if not (isinstance(a, str) and a in _KNOWN_AGENT_KINDS))
  if dropped:
    log.warning(
      "agents contains unknown agent kinds %s — only %s are known",
      ", ".join(repr(d) for d in dropped),
      ", ".join(sorted(_KNOWN_AGENT_KINDS)),
    )
  return kept


def _flatten_providers(providers: dict) -> dict[str, Preset]:
  """Expand provider-grouped JSON into a flat {model_name: Preset} table."""
  out: dict[str, Preset] = {}
  for provider_name, pdata in providers.items():
    if not isinstance(pdata, dict):
      log.warning("provider %r: expected object, got %s — skipping",
                  provider_name, type(pdata).__name__)
      continue
    (anthropic_url, anthropic_key_env, anthropic_key_lit,
     anthropic_auth) = _protocol_block(pdata, "anthropic")
    openai_url, openai_key_env, openai_key_lit, _ = _protocol_block(pdata, "openai")
    if anthropic_auth and anthropic_auth not in ("bearer", "api_key"):
      log.warning(
        "provider %r: anthropic.auth must be \"bearer\" or \"api_key\", "
        "got %r — using bearer", provider_name, anthropic_auth)
      anthropic_auth = ""
    anthropic_auth = anthropic_auth or "bearer"
    disable_prompt_caching = _protocol_flag(
      pdata, "anthropic", "disablePromptCaching")
    if not anthropic_url and not openai_url:
      # Provider declares models but no protocol blocks — flattening
      # would produce Presets with empty URLs that supports() rejects
      # for every agent. They'd vanish from /model without explanation,
      # so warn loudly and skip the whole provider.
      log.warning(
        "provider %r: no anthropic/openai block — models %s are unreachable, skipping",
        provider_name, list(pdata.get("models", {}).keys()),
      )
      continue
    # We expect each provider to use a single env var across protocols
    # (deepseek does — same DEEPSEEK_API_KEY on both endpoints). If they
    # differ, prefer the protocol the model actually exposes; if the
    # model exposes both, take anthropic's. This is a rare-enough edge
    # case that a hard error would be more annoying than useful.
    api_key_env = anthropic_key_env or openai_key_env
    api_key_literal = anthropic_key_lit or openai_key_lit
    # Provider-level media defaults (text-only unless declared); a model's
    # own `vision` block overrides field-by-field.
    prov_image, prov_video = _parse_vision(pdata.get("vision"), False, False)
    # Provider-level agent allowlist; a model's own `agents` block replaces
    # it (an empty list opts the model back out to URL-based reachability).
    prov_agents = _parse_agents(pdata.get("agents"), ())

    models = pdata.get("models", {})
    if not isinstance(models, dict):
      log.warning("provider %r: models must be an object, got %s — skipping",
                  provider_name, type(models).__name__)
      continue
    for model_name, mdata in models.items():
      if model_name in out:
        log.warning("model %r appears under multiple providers; later entry wins",
                    model_name)
      sees_image, sees_video = _parse_vision(
        mdata.get("vision") if isinstance(mdata, dict) else None,
        prov_image, prov_video)
      model_agents = _parse_agents(
        mdata.get("agents") if isinstance(mdata, dict) else None,
        prov_agents)
      out[model_name] = Preset(
        name=str(model_name),
        api_key_env=api_key_env,
        api_key_literal=api_key_literal,
        anthropic_url=anthropic_url,
        anthropic_remote=_model_remote(mdata, "anthropic") or model_name,
        anthropic_effort=_effort_levels(mdata, "anthropic"),
        anthropic_effort_aliases=_effort_aliases(mdata, "anthropic"),
        anthropic_auth=anthropic_auth,
        disable_prompt_caching=disable_prompt_caching,
        openai_url=openai_url,
        openai_remote=_model_remote(mdata, "openai") or model_name,
        openai_effort=_effort_levels(mdata, "openai"),
        openai_effort_aliases=_effort_aliases(mdata, "openai"),
        sees_image=sees_image,
        sees_video=sees_video,
        agents=model_agents,
      )
  return out


def _parse_sync(raw: object) -> str | None:
  """Parse an optional provider ``sync`` block into a preset-name prefix.

  ``true`` → "" (preset name = model id verbatim); a string → that prefix;
  ``{"prefix": "…"}`` → the prefix field; absent / false / null → None (no
  sync). A malformed value logs a warning and disables sync.
  """
  if raw is None or raw is False:
    return None
  if raw is True:
    return ""
  if isinstance(raw, str):
    return raw
  if isinstance(raw, dict):
    prefix = raw.get("prefix", "")
    if isinstance(prefix, str):
      return prefix
    log.warning("sync.prefix must be a string, got %s — disabling sync",
                type(prefix).__name__)
    return None
  log.warning("sync must be true, a string, or an object, got %s — disabling sync",
              type(raw).__name__)
  return None


def _fetch_openai_models(
  base_url: str, api_key: str, timeout_s: float,
) -> list[str]:
  """GET an OpenAI-format ``/models`` listing and return its model ids.

  Raises on any transport / parse failure — callers treat a failed sync as
  "no dynamic presets" and log, never letting it break startup.
  """
  req = urllib.request.Request(
    base_url,
    headers={
      "Authorization": f"Bearer {api_key}",
      # opencode.ai's gateway (and its fronting proxy) 403s the default
      # `Python-urllib/…` User-Agent; an explicit one passes bot detection.
      "User-Agent": "nemo",
    },
  )
  with urllib.request.urlopen(req, timeout=timeout_s) as resp:
    body = json.loads(resp.read().decode("utf-8"))
  if not isinstance(body, dict):
    return []
  data = body.get("data")
  if not isinstance(data, list):
    return []
  ids: list[str] = []
  for item in data:
    if isinstance(item, dict):
      mid = item.get("id")
      if isinstance(mid, str) and mid:
        ids.append(mid)
  return ids


def _synthesize_synced_presets(
  providers: dict,
  fetch: Callable[[str, str, float], list[str]],
  timeout_s: float,
) -> dict[str, Preset]:
  """Build dynamic presets for every provider that opts into ``sync``.

  ``fetch(base_url, api_key, timeout_s) -> [model_id, …]`` is injectable for
  tests. Each returned id becomes a preset ``<prefix><id>`` inheriting the
  provider's endpoints / key / auth / agents, with both remotes set to the
  id — the same shape as a hand-written ``oc-*`` entry, so turn-time routing
  is identical. A provider with no key or no ``openai`` block is skipped
  with a warning; a fetch failure skips that provider (never raises).
  """
  out: dict[str, Preset] = {}
  for provider_name, pdata in providers.items():
    if not isinstance(pdata, dict):
      continue
    part = _synced_presets_for_provider(
      provider_name, pdata, fetch, timeout_s)
    if part:
      for name, preset in part.items():
        out.setdefault(name, preset)
  return out


def _synced_presets_for_provider(
  provider_name: str,
  pdata: dict,
  fetch: Callable[[str, str, float], list[str]],
  timeout_s: float,
) -> dict[str, Preset] | None:
  """Synced presets for ONE provider; ``None`` means the fetch failed."""
  prefix = _parse_sync(pdata.get("sync"))
  if prefix is None:
    return {}
  openai_url, key_env, key_lit, _ = _protocol_block(pdata, "openai")
  if not openai_url:
    log.warning(
      "provider %r: sync needs an openai block with a baseURL — skipping",
      provider_name)
    return {}
  api_key = key_lit or (os.environ.get(key_env, "") if key_env else "")
  if not api_key:
    log.warning(
      "provider %r: sync skipped — ${%s} not in the environment",
      provider_name, key_env)
    return {}
  try:
    ids = fetch(openai_url.rstrip("/") + "/models", api_key, timeout_s)
  except Exception as exc:  # noqa: BLE001 — sync must never break startup
    log.warning("provider %r: model sync failed: %s", provider_name, exc)
    return None
  anthropic_url, ant_key_env, ant_key_lit, ant_auth = _protocol_block(
    pdata, "anthropic")
  ant_disable_caching = _protocol_flag(
    pdata, "anthropic", "disablePromptCaching")
  prov_agents = _parse_agents(pdata.get("agents"), ())
  prov_image, prov_video = _parse_vision(pdata.get("vision"), False, False)
  out: dict[str, Preset] = {}
  for mid in ids:
    out[prefix + mid] = Preset(
      name=prefix + mid,
      api_key_env=key_env or ant_key_env,
      api_key_literal=key_lit or ant_key_lit,
      anthropic_url=anthropic_url,
      anthropic_remote=mid,
      anthropic_auth=ant_auth or "bearer",
      disable_prompt_caching=ant_disable_caching,
      openai_url=openai_url,
      openai_remote=mid,
      sees_image=prov_image,
      sees_video=prov_video,
      agents=prov_agents,
    )
  return out


_SYNC_TTL_S = 300.0
_SYNC_FAIL_TTL_S = 15.0
_SYNC_TIMEOUT_S = 5.0
# (builtin_path, user_path, provider_name) → (expires_at, presets)
_SYNC_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Preset]]] = {}


def _cached_synced_presets(
  providers: dict,
  cache_key: tuple[str, str],
) -> dict[str, Preset]:
  """Dynamic presets for ``providers``, cached per provider.

  A successful sync is cached for ``_SYNC_TTL_S`` seconds; a FAILED sync is
  cached for only ``_SYNC_FAIL_TTL_S`` so one transient upstream blip (or
  the local oMLX server restarting) hides a provider's models for seconds,
  not five minutes, and never poisons another provider's list. Keyed by
  (builtin_path, user_path, provider) so tests with distinct temp files
  don't bleed into each other.
  """
  now = time.monotonic()
  out: dict[str, Preset] = {}
  for provider_name, pdata in providers.items():
    if not isinstance(pdata, dict):
      continue
    if _parse_sync(pdata.get("sync")) is None:
      continue
    key = (cache_key[0], cache_key[1], str(provider_name))
    entry = _SYNC_CACHE.get(key)
    if entry is not None and now < entry[0]:
      part = entry[1]
    else:
      fetched = _synced_presets_for_provider(
        provider_name, pdata, _fetch_openai_models, _SYNC_TIMEOUT_S)
      part = fetched if fetched is not None else {}
      ttl = _SYNC_TTL_S if fetched is not None else _SYNC_FAIL_TTL_S
      _SYNC_CACHE[key] = (now + ttl, part)
    for name, preset in part.items():
      out.setdefault(name, preset)
  return out


def _read_json(path: str | os.PathLike) -> dict:
  try:
    with open(path, encoding="utf-8") as f:
      raw = json.load(f)
  except FileNotFoundError:
    return {}
  except (OSError, json.JSONDecodeError) as exc:
    log.warning("failed to read %s: %s", path, exc)
    return {}
  if not isinstance(raw, dict):
    log.warning("%s: expected an object at the top level", path)
    return {}
  providers = raw.get("providers", {})
  if not isinstance(providers, dict):
    log.warning("%s: 'providers' must be an object", path)
    return {}
  return providers


_BUILTIN_PATH = Path(__file__).resolve().parent / "models.json"
_USER_OVERRIDE_PATH = os.path.expanduser("~/.nemo/models.json")


def _merge_providers(base: dict, override: dict) -> dict:
  """User-provided provider entries fully replace package entries by name.

  Provider-level (not model-level) replacement keeps the schema's
  shared-endpoint-config story coherent: if you override deepseek you
  own its endpoint *and* its model list, no surprise interleaving.
  """
  merged = dict(base)
  merged.update(override)
  return merged


def load_presets(
  *,
  builtin_path: str | os.PathLike = _BUILTIN_PATH,
  user_path: str = _USER_OVERRIDE_PATH,
) -> dict[str, Preset]:
  """Return the merged {model_name: Preset} table.

  Reads ``builtin_path`` (defaults to ``nemo/models.json``, which the package
  doesn't ship → reads as ``{}``) plus ``~/.nemo/models.json`` (where presets
  actually live) and flattens the provider-grouped schema into per-model
  ``Preset`` records.
  """
  base_providers = _read_json(builtin_path)
  user_providers = _read_json(user_path)
  merged = _merge_providers(base_providers, user_providers)
  presets = _flatten_providers(merged)
  # Dynamic ``sync`` providers contribute synthesized presets; hand-written
  # entries win on a name clash (setdefault keeps the static one).
  dynamic = _cached_synced_presets(merged, (str(builtin_path), user_path))
  for name, preset in dynamic.items():
    presets.setdefault(name, preset)
  return presets


def resolve_preset(
  name: str,
  *,
  builtin_path: str | os.PathLike = _BUILTIN_PATH,
  user_path: str = _USER_OVERRIDE_PATH,
) -> Preset | None:
  """Resolve a preset by name, CASE-INSENSITIVELY.

  The match ignores case but the returned ``Preset`` keeps its original-case
  name/remote, so the exact model id still reaches the upstream server. Needed
  because callers normalise case differently (``is_model_compatible``
  lowercases the model name) while a model's key in models.json can be
  mixed-case (e.g. ``Qwen3-Coder-Next-MLX-8bit``) — a case-sensitive lookup
  silently missed those and reported the model "not available" for the agent.
  """
  presets = load_presets(builtin_path=builtin_path, user_path=user_path)
  exact = presets.get(name)
  if exact is not None:
    return exact
  folded = name.casefold()
  for key, preset in presets.items():
    if key.casefold() == folded:
      return preset
  return None


def preset_name_for_endpoint(
  remote_model: str,
  base_url: str,
  agent: str,
  *,
  builtin_path: str | os.PathLike = _BUILTIN_PATH,
  user_path: str = _USER_OVERRIDE_PATH,
) -> str | None:
  """Inverse of preset resolution: map a *live* (remote model id, endpoint
  base URL) back to the preset NAME that produced them for ``agent``.

  Resolution is one-way at startup / on ``/model``: ``deepseek-v4-pro`` →
  remote ``deepseek-v4-pro[1m]`` + an endpoint URL, and only the remote id
  survives in the running daemon's ``model`` variable. But ``--model``
  accepts preset *names*, so a restart must hand the name back or the new
  process re-sends the remote id to the default endpoint and every turn
  fails "model not found". This recovers the name. Any preset matching the
  same (url, remote) round-trips to identical routing, so ties are
  harmless; ``None`` means no preset matches (a plain model on the default
  endpoint — pass it through unchanged).
  """
  if not base_url:
    return None
  presets = load_presets(builtin_path=builtin_path, user_path=user_path)
  for preset in presets.values():
    if (preset.base_url_for(agent) == base_url
        and preset.remote_for(agent) == remote_model):
      return preset.name
  return None
