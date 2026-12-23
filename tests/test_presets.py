"""Tests for nemo.presets — provider-grouped JSON registry."""

from __future__ import annotations

import json
import os
from unittest import mock

import nemo.presets
from nemo.presets import (
  Preset, _flatten_providers, _parse_api_key, _parse_sync,
  _fetch_openai_models, _synthesize_synced_presets,
  load_presets, preset_name_for_endpoint, resolve_preset,
)


# ---------------------------------------------------------------------------
# Preset.supports / .remote_for / .endpoint_for — internal flat record
# ---------------------------------------------------------------------------

def test_supports_only_when_protocol_url_is_set():
  p = Preset(name="x", anthropic_url="https://a.example", openai_url="")
  assert p.supports("claude") is True
  assert p.supports("codex") is False
  # opencode is OK if either protocol is set — the SDK picks based on
  # the model slug prefix, not the daemon's --agent flag.
  assert p.supports("opencode") is True

  p_neither = Preset(name="x")
  assert p_neither.supports("claude") is False
  assert p_neither.supports("codex") is False
  assert p_neither.supports("opencode") is False


def test_supports_agents_allowlist_gates_reachability():
  # An explicit allowlist can restrict a provider that fills BOTH protocol
  # URLs to a subset of agent kinds. Previously zen/go was gated to opencode
  # alone as a "chat-only proxy"; codex and claude are now verified
  # compatible, but the allowlist MECHANISM must still hide the model from
  # any agent kind that is not listed.
  p = Preset(
    name="oc-kimi-k3",
    anthropic_url="https://opencode.ai/zen/go/v1",
    openai_url="https://opencode.ai/zen/go/v1",
    agents=("opencode",),
  )
  assert p.supports("claude") is False
  assert p.supports("codex") is False
  assert p.supports("opencode") is True

  # No allowlist → unchanged URL-presence behavior (backward compat).
  p2 = Preset(
    name="oc-kimi-k3",
    anthropic_url="https://opencode.ai/zen/go/v1",
    openai_url="https://opencode.ai/zen/go/v1",
  )
  assert p2.supports("claude") is True
  assert p2.supports("codex") is True
  assert p2.supports("opencode") is True


def test_flatten_providers_carries_agents_allowlist(caplog):
  import logging
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    presets = _flatten_providers({
      "opencode-go": {
        "anthropic": {"baseURL": "https://opencode.ai/zen/go/v1"},
        "openai": {"baseURL": "https://opencode.ai/zen/go/v1"},
        "agents": ["opencode"],
        "models": {
          "oc-kimi-k3": {},
          # Explicit empty list opts out of the provider allowlist.
          "oc-hy3": {"agents": []},
          # Unknown kind is dropped with a warning.
          "oc-bad": {"agents": ["deepseek"]},
        },
      },
      "deepseek": {
        "anthropic": {"baseURL": "https://api.deepseek.com/anthropic"},
        "models": {"deepseek-v4-flash": {}},
      },
    })
  oc = presets["oc-kimi-k3"]
  assert oc.agents == ("opencode",)
  assert oc.supports("claude") is False
  assert oc.supports("codex") is False
  assert oc.supports("opencode") is True
  # Empty model-level list overrides the provider default.
  assert presets["oc-hy3"].agents == ()
  assert presets["oc-hy3"].supports("claude") is True
  # Unknown agent kind dropped → back to the provider default (empty), warned.
  assert presets["oc-bad"].agents == ()
  assert any("unknown agent kinds" in r.getMessage() for r in caplog.records)
  # Provider without an allowlist is untouched.
  ds = presets["deepseek-v4-flash"]
  assert ds.agents == ()
  assert ds.supports("claude") is True


def test_remote_for_falls_back_to_model_name():
  # Per-protocol override → preset name itself.
  p = Preset(
    name="alias",
    anthropic_url="https://a", anthropic_remote="anthropic-only",
    openai_url="https://x",  # no openai_remote override
  )
  assert p.remote_for("claude") == "anthropic-only"
  assert p.remote_for("codex") == "alias"  # falls through to name

  p2 = Preset(name="alias")  # no overrides anywhere
  assert p2.remote_for("claude") == "alias"
  assert p2.remote_for("codex") == "alias"


def test_endpoint_for_reads_api_key_from_env():
  p = Preset(
    name="ds",
    api_key_env="MY_KEY",
    anthropic_url="https://api.deepseek.com/anthropic",
    openai_url="https://api.deepseek.com",
  )
  with mock.patch.dict(os.environ, {"MY_KEY": "sk-abc"}):
    ep = p.endpoint_for("claude")
    assert ep.base_url == "https://api.deepseek.com/anthropic"
    assert ep.api_key == "sk-abc"
    ep_codex = p.endpoint_for("codex")
    assert ep_codex.base_url == "https://api.deepseek.com"
    assert ep_codex.api_key == "sk-abc"


def test_endpoint_for_with_unset_env_returns_empty_key():
  p = Preset(name="x", api_key_env="DEFINITELY_UNSET_XYZ", anthropic_url="https://a.example")
  os.environ.pop("DEFINITELY_UNSET_XYZ", None)
  ep = p.endpoint_for("claude")
  assert ep.base_url == "https://a.example"
  assert ep.api_key == ""  # caller (CLI) is responsible for failing fast


# ---------------------------------------------------------------------------
# {env:VARNAME} apiKey parsing — secrets-in-config defence
# ---------------------------------------------------------------------------

def test_parse_api_key_env_syntax():
  # {env:VAR} → (env_name, "")
  assert _parse_api_key("{env:DEEPSEEK_API_KEY}", where="t") == ("DEEPSEEK_API_KEY", "")
  # Whitespace around the syntax is fine — JSON-paste-from-docs path.
  assert _parse_api_key("  {env:FOO}  ", where="t") == ("FOO", "")


def test_parse_api_key_accepts_literal():
  # Literal keys are now allowed (~/.nemo/models.json is user-private) → ("", literal).
  assert _parse_api_key("blacktree@", where="t") == ("", "blacktree@")
  assert _parse_api_key("  sk-local  ", where="t") == ("", "sk-local")


def test_parse_api_key_blank_or_missing_is_empty():
  assert _parse_api_key("", where="t") == ("", "")
  assert _parse_api_key(None, where="t") == ("", "")


def test_endpoint_for_uses_literal_key():
  # A literal apiKey is used directly (no env lookup); it wins over api_key_env.
  p = Preset(name="x", api_key_literal="blacktree@",
             anthropic_url="http://127.0.0.1:8000")
  assert p.endpoint_for("claude").api_key == "blacktree@"


def test_literal_key_flows_from_models_json(tmp_path):
  # End-to-end: a self-hosted provider with a literal key + no /v1 on the
  # anthropic base resolves to the exact endpoint the SDK will hit.
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "omlx": {
        "anthropic": {"baseURL": "http://127.0.0.1:8000", "apiKey": "blacktree@"},
        "models": {"Qwen3-Coder-Next-MLX-8bit": {}},
      },
    },
  }))
  p = resolve_preset("Qwen3-Coder-Next-MLX-8bit",
                     builtin_path="/nonexistent", user_path=str(user))
  assert p is not None and p.supports("claude")
  ep = p.endpoint_for("claude")
  assert ep.base_url == "http://127.0.0.1:8000"
  assert ep.api_key == "blacktree@"


def test_anthropic_auth_style_flows_from_models_json(tmp_path):
  # zen/go's Anthropic path only accepts x-api-key; the `auth` block on the
  # protocol section must reach the claude EndpointConfig so the adapter
  # sets ANTHROPIC_API_KEY instead of the default ANTHROPIC_AUTH_TOKEN.
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "zen": {
        "anthropic": {
          "baseURL": "https://opencode.ai/zen/go/v1",
          "apiKey": "sk-zen",
          "auth": "api_key",
        },
        "models": {"oc-deepseek-v4-flash": {}},
      },
      "deepseek": {
        "anthropic": {"baseURL": "https://api.deepseek.com/anthropic", "apiKey": "k"},
        "models": {"deepseek-v4-pro": {}},
      },
    },
  }))
  presets = load_presets(builtin_path="/nonexistent", user_path=str(user))
  zen = presets["oc-deepseek-v4-flash"]
  assert zen.anthropic_auth == "api_key"
  assert zen.endpoint_for("claude").anthropic_auth == "api_key"
  # Providers that don't declare `auth` keep the bearer default.
  ds = presets["deepseek-v4-pro"]
  assert ds.anthropic_auth == "bearer"
  assert ds.endpoint_for("claude").anthropic_auth == "bearer"


def test_disable_prompt_caching_flag_reaches_the_endpoint(tmp_path):
  # opencode.ai's pay-as-you-go inference path rejects the cache_control
  # blocks the claude CLI attaches (400 "Extra inputs are not permitted …
  # cache_control"), so a provider can opt that endpoint into
  # DISABLE_PROMPT_CACHING. Other providers must keep their prompt cache.
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "payg": {
        "anthropic": {
          "baseURL": "https://opencode.ai/inference/anthropic",
          "apiKey": "sk-payg",
          "auth": "api_key",
          "disablePromptCaching": True,
        },
        "models": {"oc-deepseek-v4.1-flash": {}},
      },
      "deepseek": {
        "anthropic": {"baseURL": "https://api.deepseek.com/anthropic", "apiKey": "k"},
        "models": {"deepseek-v4-pro": {}},
      },
    },
  }))
  presets = load_presets(builtin_path="/nonexistent", user_path=str(user))
  payg = presets["oc-deepseek-v4.1-flash"]
  assert payg.disable_prompt_caching is True
  assert payg.endpoint_for("claude").disable_prompt_caching is True
  # Undeclared providers keep caching on.
  ds = presets["deepseek-v4-pro"]
  assert ds.disable_prompt_caching is False
  assert ds.endpoint_for("claude").disable_prompt_caching is False


def test_disable_prompt_caching_rejects_non_bool(tmp_path, caplog):
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "payg": {
        "anthropic": {
          "baseURL": "https://opencode.ai/inference/anthropic",
          "apiKey": "sk-payg",
          "disablePromptCaching": "yes",
        },
        "models": {"m1": {}},
      },
    },
  }))
  presets = load_presets(builtin_path="/nonexistent", user_path=str(user))
  assert presets["m1"].disable_prompt_caching is False
  assert "disablePromptCaching must be a boolean" in caplog.text


def test_vision_block_provider_default_and_model_override(tmp_path):
  # Provider-level vision is the default; a model's own block overrides it
  # field-by-field; an undeclared provider/model is text-only.
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "qwen": {
        "openai": {"baseURL": "https://q", "apiKey": "k"},
        "vision": {"image": True, "video": False},
        "models": {
          "qwen-text": {},                                  # inherits provider
          "qwen-vl-max": {"vision": {"video": True}},        # override video only
          "qwen-blind": {"vision": {"image": False}},        # override image only
        },
      },
      "deepseek": {
        "anthropic": {"baseURL": "https://d", "apiKey": "k"},
        "models": {"deepseek-v4-pro": {}},                   # no vision → text-only
      },
    },
  }))
  presets = load_presets(builtin_path="/nonexistent", user_path=str(user))
  assert (presets["qwen-text"].sees_image, presets["qwen-text"].sees_video) == (True, False)
  assert (presets["qwen-vl-max"].sees_image, presets["qwen-vl-max"].sees_video) == (True, True)
  assert (presets["qwen-blind"].sees_image, presets["qwen-blind"].sees_video) == (False, False)
  assert (presets["deepseek-v4-pro"].sees_image, presets["deepseek-v4-pro"].sees_video) == (False, False)


# ---------------------------------------------------------------------------
# Flattening: provider-grouped JSON → flat {name: Preset}
# ---------------------------------------------------------------------------

def test_flatten_kimi_anthropic_only():
  presets = _flatten_providers({
    "kimi": {
      "anthropic": {
        "baseURL": "https://api.kimi.com/coding",
        "apiKey": "{env:KIMI_API_KEY}",
      },
      "models": {"kimi-for-coding": {}},
    },
  })
  assert "kimi-for-coding" in presets
  p = presets["kimi-for-coding"]
  # OpenAI endpoint missing → /agent codex must not advertise it.
  assert p.supports("claude") is True
  assert p.supports("codex") is False
  assert p.anthropic_url == "https://api.kimi.com/coding"
  assert p.anthropic_remote == "kimi-for-coding"  # falls back to model name
  assert p.api_key_env == "KIMI_API_KEY"


def test_flatten_deepseek_dual_protocol_with_remote_override():
  presets = _flatten_providers({
    "deepseek": {
      "anthropic": {
        "baseURL": "https://api.deepseek.com/anthropic",
        "apiKey": "{env:DEEPSEEK_API_KEY}",
      },
      "openai": {
        "baseURL": "https://api.deepseek.com",
        "apiKey": "{env:DEEPSEEK_API_KEY}",
      },
      "models": {
        # Anthropic endpoint advertises [1m] context variant; OpenAI doesn't.
        "deepseek-v4-pro": {"anthropic": {"remote": "deepseek-v4-pro[1m]"}},
        # No override → both protocols send the bare model name.
        "deepseek-v4-flash": {},
      },
    },
  })
  pro = presets["deepseek-v4-pro"]
  assert pro.remote_for("claude") == "deepseek-v4-pro[1m]"
  assert pro.remote_for("codex") == "deepseek-v4-pro"
  flash = presets["deepseek-v4-flash"]
  assert flash.remote_for("claude") == "deepseek-v4-flash"
  assert flash.remote_for("codex") == "deepseek-v4-flash"


def test_flatten_skips_provider_with_non_object_value(caplog):
  import logging
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = _flatten_providers({"weird": "not-an-object"})
  assert out == {}
  assert any("expected object" in r.getMessage() for r in caplog.records)


def test_flatten_warns_and_skips_orphan_provider(caplog):
  # User wrote ``models: { ... }`` but forgot the anthropic/openai
  # block. Without a guard, flattening would produce Presets with
  # empty URLs that vanish from /model — silently uncallable. Warn so
  # the misconfig surfaces, and don't pretend the model exists.
  import logging
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = _flatten_providers({
      "broken": {
        "models": {"my-cool-model": {}},
      },
    })
  assert "my-cool-model" not in out
  assert any(
    "no anthropic/openai block" in r.getMessage() and "broken" in r.getMessage()
    for r in caplog.records
  )


# ---------------------------------------------------------------------------
# load_presets / resolve_preset — file-based plumbing + user overrides
# ---------------------------------------------------------------------------

def _write_base_models(tmp_path, name: str = "base.json") -> str:
  """Write a deepseek+kimi catalog and return its path.

  The package builtin (nemo/models.json) now ships EMPTY — provider/model
  config is deployment config in ~/.nemo/models.json, not package code — so
  merge tests supply their own base via ``builtin_path`` instead of relying
  on the package shipping presets."""
  p = tmp_path / name
  p.write_text(json.dumps({
    "providers": {
      "deepseek": {
        "anthropic": {"baseURL": "https://api.deepseek.com/anthropic",
                      "apiKey": "{env:DEEPSEEK_API_KEY}"},
        "openai": {"baseURL": "https://api.deepseek.com",
                   "apiKey": "{env:DEEPSEEK_API_KEY}"},
        "models": {
          "deepseek-v4-pro": {"anthropic": {"remote": "deepseek-v4-pro[1m]"}},
          "deepseek-v4-flash": {},
        },
      },
      "kimi": {
        "anthropic": {"baseURL": "https://api.kimi.com/coding",
                      "apiKey": "{env:KIMI_API_KEY}"},
        "models": {"kimi-for-coding": {}},
      },
    },
  }))
  return str(p)


def test_package_builtin_ships_no_presets():
  # Provider/model config is deployment config (~/.nemo/models.json), not
  # package code — the package ships NO nemo/models.json at all, so with no
  # user override there are zero presets (the missing builtin reads as {}).
  assert load_presets(user_path="/nonexistent/path") == {}


def test_load_presets_resolves_from_base_catalog(tmp_path):
  base = _write_base_models(tmp_path)
  os.environ.pop("DEEPSEEK_API_KEY", None)  # not required to *load* the catalog
  presets = load_presets(builtin_path=base, user_path="/nonexistent/path")
  assert "kimi-for-coding" in presets
  assert "deepseek-v4-pro" in presets
  assert "deepseek-v4-flash" in presets
  # Verify the [1m] override survived JSON round-trip.
  assert presets["deepseek-v4-pro"].anthropic_remote == "deepseek-v4-pro[1m]"
  assert presets["deepseek-v4-pro"].openai_remote == "deepseek-v4-pro"


def test_user_override_adds_new_provider(tmp_path):
  base = _write_base_models(tmp_path, "base.json")
  user = tmp_path / "user.json"
  user.write_text(json.dumps({
    "providers": {
      "router": {
        "anthropic": {
          "baseURL": "https://openrouter.ai/anthropic",
          "apiKey": "{env:OPENROUTER_KEY}",
        },
        "models": {"anthropic/claude-sonnet-4-6": {}},
      },
    },
  }))
  presets = load_presets(builtin_path=base, user_path=str(user))
  # Base providers still there.
  assert "kimi-for-coding" in presets
  # New entry from user file.
  assert "anthropic/claude-sonnet-4-6" in presets
  assert presets["anthropic/claude-sonnet-4-6"].api_key_env == "OPENROUTER_KEY"


def test_user_override_replaces_existing_provider(tmp_path):
  # Provider-level replacement: redefining "deepseek" in the user file
  # wipes the base's model list for that provider so the user fully
  # owns it. Provider entries the user doesn't touch pass through.
  base = _write_base_models(tmp_path, "base.json")
  user = tmp_path / "user.json"
  user.write_text(json.dumps({
    "providers": {
      "deepseek": {
        "anthropic": {
          "baseURL": "https://api.deepseek.com/anthropic",
          "apiKey": "{env:MY_OWN_KEY}",
        },
        "models": {"deepseek-v4-pro": {}},  # only one model now, no [1m]
      },
    },
  }))
  presets = load_presets(builtin_path=base, user_path=str(user))
  # kimi untouched.
  assert "kimi-for-coding" in presets
  # deepseek-v4-flash no longer present (user provider entry replaced base).
  assert "deepseek-v4-flash" not in presets
  # User's deepseek-v4-pro replaces the builtin (different api_key_env, no [1m]).
  pro = presets["deepseek-v4-pro"]
  assert pro.api_key_env == "MY_OWN_KEY"
  assert pro.anthropic_remote == "deepseek-v4-pro"  # no override now


def test_resolve_preset_returns_none_for_unknown(tmp_path):
  assert resolve_preset(
    "definitely-not-a-real-model",
    user_path=str(tmp_path / "missing.json"),
  ) is None


def test_resolve_preset_is_case_insensitive(tmp_path):
  # Regression: a mixed-case model key (e.g. Qwen3-Coder-Next-MLX-8bit) was
  # silently missed because is_model_compatible lowercases the name before
  # lookup, so /model reported it "not available for claude". The match must
  # ignore case while the returned preset keeps its original-case name/remote
  # (so the upstream server still gets the exact id).
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "omlx": {
        "anthropic": {"baseURL": "http://localhost:8000/v1",
                      "apiKey": "{env:OMLX_KEY}"},
        "models": {"Qwen3-Coder-Next-MLX-8bit": {}},
      },
    },
  }))
  kw = {"builtin_path": "/nonexistent/builtin", "user_path": str(user)}
  exact = resolve_preset("Qwen3-Coder-Next-MLX-8bit", **kw)
  lower = resolve_preset("qwen3-coder-next-mlx-8bit", **kw)  # is_model_compatible's form
  assert exact is not None and lower is not None
  # Same preset, original-case name/remote preserved (server gets exact id).
  assert exact.name == lower.name == "Qwen3-Coder-Next-MLX-8bit"
  assert lower.anthropic_remote == "Qwen3-Coder-Next-MLX-8bit"
  assert lower.supports("claude") is True


# ---------------------------------------------------------------------------
# preset_name_for_endpoint — inverse mapping used by /restart and /upgrade
# ---------------------------------------------------------------------------

def test_preset_name_for_endpoint_round_trips_resolved_remote(tmp_path):
  # The bug this guards: /restart relaunched with the *remote id*
  # (deepseek-v4-pro[1m]) instead of the preset NAME (deepseek-v4-pro),
  # so the new daemon couldn't resolve the endpoint and every turn (and
  # the forked /btw CLI) failed "model not found". Forward resolution is
  # deepseek-v4-pro → remote deepseek-v4-pro[1m] @ the anthropic URL; the
  # inverse must recover the name from exactly those two live values.
  base = _write_base_models(tmp_path, "base.json")
  name = preset_name_for_endpoint(
    "deepseek-v4-pro[1m]", "https://api.deepseek.com/anthropic", "claude",
    builtin_path=base, user_path="/nonexistent/path",
  )
  assert name == "deepseek-v4-pro"
  # codex advertises the bare name on the OpenAI endpoint — must also map.
  assert preset_name_for_endpoint(
    "deepseek-v4-pro", "https://api.deepseek.com", "codex",
    builtin_path=base, user_path="/nonexistent/path",
  ) == "deepseek-v4-pro"


def test_preset_name_for_endpoint_none_when_no_endpoint_or_no_match():
  # Default endpoint (no preset active) → nothing to reverse-resolve;
  # the caller passes the plain model id through unchanged.
  assert preset_name_for_endpoint(
    "claude-opus-4-7", "", "claude", user_path="/nonexistent/path") is None
  # Right URL but a remote id no preset emits → no match.
  assert preset_name_for_endpoint(
    "deepseek-v4-pro", "https://api.deepseek.com/anthropic", "claude",
    user_path="/nonexistent/path") is None


def test_load_presets_handles_malformed_user_file(tmp_path, caplog):
  base = _write_base_models(tmp_path, "base.json")
  bad = tmp_path / "user.json"
  bad.write_text("{not valid json")
  import logging
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = load_presets(builtin_path=base, user_path=str(bad))
  # Falls back to the base catalog; log line surfaces the error.
  assert "deepseek-v4-pro" in out
  assert "kimi-for-coding" in out
  assert any("failed to read" in r.getMessage() for r in caplog.records)


def test_load_presets_user_file_top_level_must_be_object(tmp_path, caplog):
  base = _write_base_models(tmp_path, "base.json")
  bad = tmp_path / "user.json"
  bad.write_text(json.dumps(["not", "an", "object"]))
  import logging
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = load_presets(builtin_path=base, user_path=str(bad))
  # Base untouched.
  assert "deepseek-v4-pro" in out
  assert any("expected an object" in r.getMessage() for r in caplog.records)


def test_kimi_anthropic_only_visible_in_codex_picker(tmp_path):
  # Regression: Kimi For Coding gates its OpenAI endpoint
  # (access_terminated_error for this tier). Make sure /agent codex
  # never advertises it.
  base = _write_base_models(tmp_path, "base.json")
  p = resolve_preset("kimi-for-coding", builtin_path=base,
                     user_path="/nonexistent/path")
  assert p is not None
  assert p.supports("claude") is True
  assert p.supports("codex") is False


# ---------------------------------------------------------------------------
# Dynamic `sync` presets — a provider opts into fetching its OpenAI /models
# ---------------------------------------------------------------------------

def test_parse_sync_forms():
  assert _parse_sync(None) is None
  assert _parse_sync(False) is None
  assert _parse_sync(True) == ""           # name = model id verbatim
  assert _parse_sync("oc-") == "oc-"       # string shorthand
  assert _parse_sync({"prefix": "oc-"}) == "oc-"
  assert _parse_sync({"prefix": 3}) is None  # non-string prefix → disabled


def test_fetch_openai_models_parses_data_ids():
  from nemo import presets as presets_mod
  captured: dict[str, object] = {}

  class _FakeResp:
    def __init__(self, body: bytes):
      self._body = body

    def read(self) -> bytes:
      return self._body

    def __enter__(self) -> "_FakeResp":
      return self

    def __exit__(self, *args: object) -> None:
      return None

  def fake_request(url: str, headers: dict) -> str:
    captured["url"] = url
    captured["headers"] = headers
    return "req"

  body = json.dumps({"data": [
    {"id": "deepseek-v4.1-flash"},
    {"id": "deepseek-flash"},
    {"object": "model"},  # no id → skipped
  ]}).encode()
  with mock.patch.object(presets_mod.urllib.request, "Request", fake_request), \
       mock.patch.object(presets_mod.urllib.request, "urlopen",
                         lambda req, timeout: _FakeResp(body)):
    ids = _fetch_openai_models("https://gw/v1/models", "sk-x", 5.0)
  assert ids == ["deepseek-v4.1-flash", "deepseek-flash"]
  assert captured["url"] == "https://gw/v1/models"
  assert captured["headers"]["Authorization"] == "Bearer sk-x"
  # An explicit User-Agent is required — the gateway 403s Python-urllib's default.
  assert captured["headers"]["User-Agent"] == "nemo"


def test_synthesize_synced_presets_builds_prefixed_inherited_presets():
  providers = {
    "opencode-go": {
      "anthropic": {
        "baseURL": "https://opencode.ai/zen/go",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
        "auth": "api_key",
      },
      "openai": {
        "baseURL": "https://opencode.ai/zen/go/v1",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
      },
      "agents": ["opencode", "codex", "claude"],
      "sync": {"prefix": "oc-"},
    },
  }

  def fake_fetch(base_url: str, api_key: str, timeout_s: float) -> list[str]:
    assert base_url == "https://opencode.ai/zen/go/v1/models"
    assert api_key == "sk-go"
    return ["deepseek-v4.1-flash", "deepseek-flash"]

  with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "sk-go"}):
    out = _synthesize_synced_presets(providers, fake_fetch, 5.0)

  assert set(out) == {"oc-deepseek-v4.1-flash", "oc-deepseek-flash"}
  p = out["oc-deepseek-v4.1-flash"]
  # Inherited endpoint + key + auth + agents; both remotes = the bare id.
  assert p.openai_url == "https://opencode.ai/zen/go/v1"
  assert p.openai_remote == "deepseek-v4.1-flash"
  assert p.anthropic_url == "https://opencode.ai/zen/go"
  assert p.anthropic_remote == "deepseek-v4.1-flash"
  assert p.anthropic_auth == "api_key"
  assert p.api_key_env == "OPENCODE_GO_API_KEY"
  assert p.agents == ("opencode", "codex", "claude")
  assert p.supports("opencode") is True
  assert p.supports("codex") is True


def test_synthesize_inherits_provider_vision_block():
  # A synced provider declares media input ONCE at the provider level; its
  # synthesized oc-* presets must carry it, or every synced model is treated
  # as text-only regardless of what the endpoint actually accepts.
  providers = {
    "opencode-go": {
      "anthropic": {
        "baseURL": "https://opencode.ai/inference/anthropic",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
      },
      "openai": {
        "baseURL": "https://opencode.ai/inference/openai/v1",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
      },
      "sync": {"prefix": "oc-"},
      "vision": {"image": True, "video": False},
    },
  }
  with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "sk-go"}):
    out = _synthesize_synced_presets(
      providers, lambda *_a: ["deepseek-v4.1-flash"], 5.0)
  p = out["oc-deepseek-v4.1-flash"]
  assert (p.sees_image, p.sees_video) == (True, False)


def test_control_without_synced_vision_inheritance_synced_presets_stay_text_only():
  # Permanent control: the old code built synced Presets without the vision
  # fields, so a vision-enabled provider still read as text-only.
  providers = {
    "opencode-go": {
      "openai": {
        "baseURL": "https://opencode.ai/inference/openai/v1",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
      },
      "sync": {"prefix": "oc-"},
      "vision": {"image": True},
    },
  }
  with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "sk-go"}):
    with mock.patch.object(
      nemo.presets, "_parse_vision", lambda _raw, di, dv: (di, dv),
    ):
      out = _synthesize_synced_presets(
        providers, lambda *_a: ["deepseek-v4.1-flash"], 5.0)
  assert out["oc-deepseek-v4.1-flash"].sees_image is False


def test_synthesize_carries_disable_prompt_caching():
  # Synced presets are synthesized, not flattened, so the flag must be
  # copied explicitly or every oc-* model loses the endpoint's opt-out.
  providers = {
    "opencode-go": {
      "anthropic": {
        "baseURL": "https://opencode.ai/inference/anthropic",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
        "auth": "api_key",
        "disablePromptCaching": True,
      },
      "openai": {
        "baseURL": "https://opencode.ai/inference/openai/v1",
        "apiKey": "{env:OPENCODE_GO_API_KEY}",
      },
      "sync": {"prefix": "oc-"},
    },
  }
  with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "sk-go"}):
    out = _synthesize_synced_presets(providers, lambda *_a: ["m1"], 5.0)
  assert out["oc-m1"].disable_prompt_caching is True
  assert out["oc-m1"].endpoint_for("claude").disable_prompt_caching is True


def test_synthesize_skips_anthropic_only_provider(caplog):
  import logging
  providers = {
    "kimi": {
      "anthropic": {"baseURL": "https://api.kimi.com/coding", "apiKey": "k"},
      "sync": True,  # no openai block → /models is not reachable
    },
  }
  def never_called(base_url: str, api_key: str, timeout_s: float) -> list[str]:
    raise AssertionError("sync must not fetch without an openai block")

  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = _synthesize_synced_presets(providers, never_called, 5.0)
  assert out == {}
  assert any("needs an openai block" in r.getMessage() for r in caplog.records)


def test_synthesize_skips_provider_without_key(caplog):
  import logging
  providers = {
    "opencode-go": {
      "openai": {"baseURL": "https://opencode.ai/zen/go/v1",
                 "apiKey": "{env:UNSET_SYNC_KEY_XYZ}"},
      "sync": "oc-",
    },
  }
  os.environ.pop("UNSET_SYNC_KEY_XYZ", None)
  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = _synthesize_synced_presets(
      providers, lambda *a: ["x"], 5.0)
  assert out == {}
  assert any("not in the environment" in r.getMessage() for r in caplog.records)


def test_synthesize_fetch_failure_degrades_to_empty(caplog):
  import logging
  providers = {
    "opencode-go": {
      "openai": {"baseURL": "https://opencode.ai/zen/go/v1", "apiKey": "k"},
      "sync": "oc-",
    },
  }
  def boom(base_url: str, api_key: str, timeout_s: float) -> list[str]:
    raise OSError("connection refused")

  with caplog.at_level(logging.WARNING, logger="nemo.presets"):
    out = _synthesize_synced_presets(providers, boom, 5.0)
  assert out == {}
  assert any("sync failed" in r.getMessage() for r in caplog.records)


def test_load_presets_merges_synced_presets_static_wins(tmp_path):
  from nemo import presets as presets_mod
  user = tmp_path / "models.json"
  user.write_text(json.dumps({
    "providers": {
      "opencode-go": {
        "openai": {"baseURL": "https://opencode.ai/zen/go/v1", "apiKey": "sk-lit"},
        "anthropic": {"baseURL": "https://opencode.ai/zen/go", "apiKey": "sk-lit"},
        "sync": {"prefix": "oc-"},
        "models": {
          # Hand-written entry with an explicit [1m] remote that a synced
          # preset would NOT set (sync sets the remote to the bare id).
          "oc-deepseek-v4-pro": {"anthropic": {"remote": "deepseek-v4-pro[1m]"}},
        },
      },
    },
  }))

  def fake_fetch(base_url: str, api_key: str, timeout_s: float) -> list[str]:
    return ["deepseek-v4-pro", "deepseek-v4.1-flash"]

  with mock.patch.object(presets_mod, "_fetch_openai_models", fake_fetch):
    presets_mod._SYNC_CACHE.clear()
    out = load_presets(builtin_path="/nonexistent", user_path=str(user))

  # The synced new model appears…
  assert "oc-deepseek-v4.1-flash" in out
  synced = out["oc-deepseek-v4.1-flash"]
  assert synced.openai_remote == "deepseek-v4.1-flash"
  assert synced.openai_url == "https://opencode.ai/zen/go/v1"
  # …and the hand-written same-name entry survives the sync (static wins).
  assert out["oc-deepseek-v4-pro"].anthropic_remote == "deepseek-v4-pro[1m]"


def test_sync_failure_is_short_cached_and_isolated_per_provider(tmp_path, caplog):
  from nemo import presets as presets_mod
  import logging
  user = tmp_path / "models.json"
  user.write_text(json.dumps({"providers": {
    "omlx": {
      "openai": {"baseURL": "http://127.0.0.1:8000/v1", "apiKey": "k"},
      "anthropic": {"baseURL": "http://127.0.0.1:8000", "apiKey": "k"},
      "sync": True,
    },
    "opencode-go": {
      "openai": {"baseURL": "https://opencode.ai/v1", "apiKey": "k2"},
      "sync": "oc-",
    },
  }}))
  calls = {"omlx": 0, "opencode-go": 0}

  def fake_fetch(base_url: str, api_key: str, timeout_s: float) -> list[str]:
    if "127.0.0.1:8000" in base_url:
      calls["omlx"] += 1
      if calls["omlx"] == 1:
        raise OSError("connection refused")
      return ["Qwen4"]
    calls["opencode-go"] += 1
    return ["gemini-4-neon"]

  clock = {"now": 1000.0}

  def fake_monotonic() -> float:
    return clock["now"]

  with mock.patch.object(presets_mod, "_fetch_openai_models", fake_fetch), \
       mock.patch.object(presets_mod.time, "monotonic", fake_monotonic):
    presets_mod._SYNC_CACHE.clear()
    with caplog.at_level(logging.WARNING, logger="nemo.presets"):
      out1 = load_presets(builtin_path="/nonexistent", user_path=str(user))
    # omlx's failed fetch must not hide another provider's models.
    assert "Qwen4" not in out1
    assert "oc-gemini-4-neon" in out1
    # A failed sync is retried after the SHORT failure TTL, not 5 minutes.
    clock["now"] += presets_mod._SYNC_FAIL_TTL_S + 0.1
    out2 = load_presets(builtin_path="/nonexistent", user_path=str(user))
    assert "Qwen4" in out2
    assert calls["omlx"] == 2
    # A successful provider stays cached across the failure retry.
    assert calls["opencode-go"] == 1
