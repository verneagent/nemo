"""nemo-search: client-side search that does not depend on the model gateway.

The failure this guards against is subtle: a non-Anthropic endpoint answers
``WebSearch`` with fabricated results instead of an error (2026-11-08), so
the tool "works" while lying. The CLI is the replacement, and it must fail
LOUDLY — an empty list for a broken key would reproduce the same bug.
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import time
import urllib.error
import urllib.request

import pytest

from nemo import http_retry

from nemo import search as search_mod
from nemo.search import (
  SearchError,
  SearchResult,
  _resolve_secret,
  format_results,
  search,
)


_BRAVE_BODY = json.dumps({
  "web": {
    "results": [
      {"title": "A <b>title</b>", "url": "https://a.example/1",
       "description": "first   snippet"},
      {"title": "B", "url": "https://b.example/2", "description": ""},
      {"title": "no url"},
    ]
  }
})


def test_brave_results_are_parsed_and_filtered(monkeypatch):
  monkeypatch.setenv("BRAVE_API_KEY", "k")
  monkeypatch.setattr(search_mod, "_load_config", lambda: {})
  seen: list[str] = []

  def fake_get(url: str, headers: dict[str, str]) -> str:
    seen.append(url)
    assert headers["X-Subscription-Token"] == "k"
    return _BRAVE_BODY

  monkeypatch.setattr(search_mod, "_http_get", fake_get)
  results = search("q", 5)
  assert results == [
    SearchResult(title="A title", url="https://a.example/1",
                 description="first snippet"),
    SearchResult(title="B", url="https://b.example/2", description=""),
  ]
  # A result without a URL cannot be cited or fetched — it is dropped, not
  # emitted as a title-only entry.
  assert all(r.url for r in results)
  assert "count=5" in seen[0]


def test_a_missing_key_is_an_error_not_an_empty_result(monkeypatch):
  """No silent failure: a broken key must not look like "no results"."""
  monkeypatch.delenv("BRAVE_API_KEY", raising=False)
  monkeypatch.setenv("NEMO_SEARCH_BACKEND", "brave")
  monkeypatch.setattr(search_mod, "_load_config", lambda: {})
  with pytest.raises(SearchError, match="brave_api_key"):
    search("q")


def test_env_ref_in_config_is_resolved(monkeypatch):
  monkeypatch.setenv("MY_BRAVE", "secret")
  assert _resolve_secret("{env:MY_BRAVE}", "key") == "secret"
  assert _resolve_secret("literal", "key") == "literal"
  monkeypatch.delenv("MY_BRAVE")
  with pytest.raises(SearchError, match="MY_BRAVE"):
    _resolve_secret("{env:MY_BRAVE}", "key")


def test_env_backend_overrides_the_config(monkeypatch):
  monkeypatch.setenv("NEMO_SEARCH_BACKEND", "searxng")
  monkeypatch.setattr(
    search_mod, "_load_config",
    lambda: {"backend": "brave", "searxng_url": "http://127.0.0.1:9"})
  called: list[str] = []

  def fake_get(url: str, headers: dict[str, str]) -> str:
    called.append(url)
    return json.dumps({"results": [
      {"title": "t", "url": "https://x.example", "content": "c"}]})

  monkeypatch.setattr(search_mod, "_http_get", fake_get)
  results = search("q", 3)
  assert results[0].url == "https://x.example"
  assert called[0].startswith("http://127.0.0.1:9/search?")


def test_unknown_backend_is_an_error(monkeypatch):
  monkeypatch.setenv("NEMO_SEARCH_BACKEND", "google")
  monkeypatch.setattr(search_mod, "_load_config", lambda: {})
  with pytest.raises(SearchError, match="google"):
    search("q")


def test_malformed_response_is_an_error_not_empty(monkeypatch):
  monkeypatch.setenv("BRAVE_API_KEY", "k")
  monkeypatch.setattr(search_mod, "_load_config", lambda: {})
  monkeypatch.setattr(
    search_mod, "_http_get", lambda url, headers: "<html>blocked</html>")
  with pytest.raises(SearchError, match="JSON"):
    search("q")


def test_format_results_is_readable_markdown():
  out = format_results([
    SearchResult(title="T", url="https://x.example", description="D")])
  assert out == "1. T\n   https://x.example\n   D"
  assert format_results([]) == "（没有搜索结果）"


# --- transport failures -----------------------------------------------------
#
# Second failure mode of the same CLI, found 2026-12-10: the sandbox egress
# proxy cuts long HTTPS bodies mid-flight, so ``resp.read()`` raises
# ``http.client.IncompleteRead``. That is an ``HTTPException``, NOT a
# ``URLError``, so the handler only knew about HTTPError/URLError and the
# exception escaped as a bare traceback — 72 times in one day, always from a
# sandboxed Bash call, always at a random byte offset (801 B … 110 KB read).
# A/B on one query: 1/10 truncated through the proxy, 12/12 clean bypassing it.


class _FakeResponse:
  """The slice of ``http.client.HTTPResponse`` that ``_http_get`` uses."""

  def __init__(self, body: bytes) -> None:
    self._body = body

  def read(self) -> bytes:
    return self._body

  def __enter__(self) -> "_FakeResponse":
    return self

  def __exit__(self, *exc: object) -> bool:
    return False


def _install_urlopen(monkeypatch, outcomes: list[object]) -> list[object]:
  """Make ``urlopen`` replay ``outcomes`` (exceptions raise, others return)."""
  calls: list[object] = []

  def fake_urlopen(req: object, timeout: object = None) -> object:
    calls.append(req)
    outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
    if isinstance(outcome, BaseException):
      raise outcome
    return outcome

  monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
  return calls


def _brave_search(
  monkeypatch, outcomes: list[object], delays: list[float] | None = None,
) -> list[object]:
  """Run ``search`` against a scripted ``urlopen``; never touch real config.

  ``time.sleep`` is patched on the stdlib module, not on ``search_mod``: the
  point of these tests is that they fail BEHAVIORALLY when the retry is gone,
  and a helper that itself explodes on the unfixed module would prove nothing.
  """
  monkeypatch.setenv("BRAVE_API_KEY", "k")
  monkeypatch.setattr(search_mod, "_load_config", lambda: {})
  monkeypatch.setattr(
    time, "sleep", delays.append if delays is not None else lambda _s: None)
  return _install_urlopen(monkeypatch, outcomes)


def test_a_truncated_response_is_retried_and_succeeds(monkeypatch):
  """A body the proxy cut short must not end the search."""
  calls = _brave_search(monkeypatch, [
    # What really happened: full headers, then 801 of 15741 body bytes.
    http.client.IncompleteRead(b"x" * 801, 14940),
    _FakeResponse(_BRAVE_BODY.encode()),
  ])
  results = search("q", 5)
  assert len(calls) == 2
  assert [r.url for r in results] == [
    "https://a.example/1", "https://b.example/2"]


def test_control_without_the_retry_the_truncation_is_still_fatal(monkeypatch):
  """Patch the retry out and the same cut must fail the search again.

  Without this the test above could be passing merely because IncompleteRead
  became a SearchError — which is the OLD behaviour: the user still loses the
  query to a connection that the next attempt would have finished.
  """
  monkeypatch.setattr(http_retry, "RETRY_ATTEMPTS", 1)
  calls = _brave_search(monkeypatch, [http.client.IncompleteRead(b"x" * 801, 14940)])
  with pytest.raises(SearchError, match="被中断"):
    search("q", 5)
  assert len(calls) == 1


def test_backoff_grows_between_attempts(monkeypatch):
  delays: list[float] = []
  _brave_search(
    monkeypatch, [http.client.IncompleteRead(b"x", 100)], delays)
  with pytest.raises(SearchError):
    search("q", 5)
  assert delays == [0.5, 1.0]


def test_a_rate_limit_is_retried_but_a_bad_key_is_not(monkeypatch):
  """429 deserves another attempt; 401 would only burn the quota."""
  rate_limited = urllib.error.HTTPError(
    "https://api.search.brave.com", 429, "Too Many Requests", {},
    io.BytesIO(b"slow down"))
  calls = _brave_search(monkeypatch, [rate_limited, _FakeResponse(_BRAVE_BODY.encode())])
  assert len(search("q", 5)) == 2
  assert len(calls) == 2

  unauthorized = urllib.error.HTTPError(
    "https://api.search.brave.com", 401, "Unauthorized", {},
    io.BytesIO(b'{"error":"invalid key"}'))
  calls = _brave_search(monkeypatch, [unauthorized])
  with pytest.raises(SearchError, match="HTTP 401"):
    search("q", 5)
  assert len(calls) == 1


def test_a_host_that_does_not_resolve_is_not_retried(monkeypatch):
  """DNS/refused are permanent: retrying only delays the same loud error."""
  calls = _brave_search(
    monkeypatch, [urllib.error.URLError(socket.gaierror("name or service not known"))])
  with pytest.raises(SearchError, match="连不上搜索 API"):
    search("q", 5)
  assert len(calls) == 1


def test_a_reset_tunnel_is_retried(monkeypatch):
  """The same cut can surface as a reset while sending, wrapped by urllib."""
  calls = _brave_search(monkeypatch, [
    urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
    _FakeResponse(_BRAVE_BODY.encode()),
  ])
  assert len(search("q", 5)) == 2
  assert len(calls) == 2


def test_an_unexpected_error_is_not_disguised_as_a_search_error(monkeypatch):
  """Only transport failures are classified — a bug must still traceback."""
  _brave_search(monkeypatch, [ValueError("bug in our own request building")])
  with pytest.raises(ValueError):
    search("q", 5)


# --- the browser backend ----------------------------------------------------
#
# Some engines only answer a real browser, and the box's exit IP serves
# censored Bing / CAPTCHA'd Google. ``nemo-browserq`` is a loopback Playwright
# service; ``nemo-search --backend browser`` talks to it over HTTP. These tests
# pin the client half (URL shaping, parsing, error surfacing) — the service's
# own helpers live in tests/test_browserq.py.

_BROWSER_BODY = json.dumps({
  "engine": "startpage",
  "results": [
    {"title": "Uncensored result", "url": "https://news.example/a",
     "snippet": "straight answer"},
    {"title": "no url"},
  ],
})


def _browser_search(monkeypatch, body: str, config: dict[str, object] | None
                    = None):
  monkeypatch.setattr(
    search_mod, "_load_config",
    lambda: {"backend": "browser", **(config or {})})
  seen: list[str] = []

  def fake_get(url: str, headers: dict[str, str]) -> str:
    seen.append(url)
    return body

  monkeypatch.setattr(search_mod, "_http_get", fake_get)
  return seen


def test_browser_backend_parses_results_and_names_the_engine(monkeypatch):
  seen = _browser_search(monkeypatch, _BROWSER_BODY,
                         {"browser_url": "http://127.0.0.1:8090/"})
  results = search("q", 5)
  assert results == [SearchResult(
    title="Uncensored result", url="https://news.example/a",
    description="straight answer")]
  # URL + params: trailing slash normalised, engine defaults to startpage.
  assert seen[0].startswith("http://127.0.0.1:8090/search?")
  assert "engine=startpage" in seen[0]
  assert "q=q" in seen[0]


def test_a_per_call_engine_overrides_the_configured_one(monkeypatch):
  seen = _browser_search(monkeypatch, _BROWSER_BODY,
                         {"browser_engine": "bing"})
  search("q", 5, engine="google")
  assert "engine=google" in seen[0]


def test_the_service_error_message_reaches_the_user(monkeypatch):
  """A blocked engine is a 502 with {"error": ...} — never empty results."""
  _browser_search(monkeypatch, json.dumps(
    {"error": "google 返回了验证/拦截页面"}))
  with pytest.raises(SearchError, match="验证/拦截"):
    search("q", 5)


def test_an_engine_on_a_plain_backend_is_rejected(monkeypatch):
  monkeypatch.setenv("NEMO_SEARCH_BACKEND", "searxng")
  monkeypatch.setattr(search_mod, "_load_config",
                      lambda: {"searxng_url": "http://127.0.0.1:9"})
  with pytest.raises(SearchError, match="只有 browser"):
    search("q", 3, engine="startpage")


def test_a_dead_browser_service_says_how_to_start_it(monkeypatch):
  monkeypatch.setattr(search_mod, "_load_config",
                      lambda: {"backend": "browser"})

  def refuse(url: str, headers: dict[str, str]) -> str:
    raise search_mod.SearchError("连不上搜索 API: Connection refused")

  monkeypatch.setattr(search_mod, "_http_get", refuse)
  with pytest.raises(SearchError, match="nemo-browserq"):
    search("q", 5)
