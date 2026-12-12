"""nemo-browserq: the local Playwright service's pure helpers.

The browser itself is exercised live (``.bwtest`` probes + the e2e), but the
decisions that turn a page into results/errors are pure and pinned here: what
counts as a challenge page, how a query URL is shaped, and that an unknown
engine fails loudly with the valid names.
"""

from __future__ import annotations

import json

import pytest

from nemo import browserq


def test_block_markers_recognise_the_real_challenge_pages():
  # Verbatim fragments observed 2026-12-12: Google's /sorry, DDG's bot wall,
  # Qwant's country wall, Startpage's late "no results left" state.
  samples = [
    "Our systems have detected unusual traffic from your computer network.",
    "Unfortunately, bots use DuckDuckGo too.",
    "We are not yet available in your country.",
    "Please verify you are human.",
    "Too many requests from this IP.",
  ]
  for sample in samples:
    assert browserq.looks_blocked(sample), sample
  assert not browserq.looks_blocked(
    "Python asyncio tutorial - results 1-10 of about 2,340,000")


def test_unknown_engine_names_the_valid_options():
  with pytest.raises(browserq.ServiceError) as caught:
    browserq._engine_or_error("wolfram")
  assert caught.value.status == 400
  for name in ("startpage", "bing", "google", "duckduckgo", "brave"):
    assert name in str(caught.value)


def test_engine_names_resolve_case_insensitively():
  assert browserq._engine_or_error("StartPage").name == "startpage"


def test_query_url_is_percent_encoded_for_the_engine():
  engine = browserq.ENGINES["startpage"]
  url = browserq.build_query_url(engine, "python asyncio & friends")
  assert url.startswith("https://www.startpage.com/sp/search?query=")
  assert "python+asyncio+%26+friends" in url


def test_every_engine_declares_a_complete_profile():
  for name, engine in browserq.ENGINES.items():
    assert engine.name == name
    assert "{q}" in engine.url
    assert engine.wait and engine.root and engine.title
    # own_hosts stops the engine's own click-redirect URLs from being
    # reported as results (Startpage serves them as relative /clev links).
    assert engine.own_hosts


def test_settings_load_env_overrides(tmp_path, monkeypatch):
  config = tmp_path / "config.json"
  config.write_text(json.dumps({
    "port": 8091, "proxy": "http://127.0.0.1:6152",
    "surge_policy": "Proxy"}))
  settings = browserq.load_settings(str(config))
  assert settings.port == 8091
  monkeypatch.setenv("NEMO_BROWSERQ_PORT", "9999")
  monkeypatch.setenv("NEMO_BROWSERQ_POLICY", "AI")
  settings = browserq.load_settings(str(config))
  assert settings.port == 9999
  assert settings.surge_policy == "AI"


def test_an_invalid_config_is_loud(tmp_path):
  config = tmp_path / "config.json"
  config.write_text(json.dumps({"port": "eighty"}))
  with pytest.raises(browserq.ServiceError, match="port"):
    browserq.load_settings(str(config))


def test_a_missing_config_falls_back_to_defaults(tmp_path):
  settings = browserq.load_settings(str(tmp_path / "nope.json"))
  assert settings.port == browserq.DEFAULT_PORT
  assert settings.host == "127.0.0.1"
