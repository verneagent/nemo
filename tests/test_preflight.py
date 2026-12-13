"""Tests for nemo.preflight — startup verification checks."""

import io
import json
import logging
import urllib.error

import pytest
from unittest.mock import patch, MagicMock
import nemo.preflight as preflight
from nemo.preflight import (
  CardKitUnavailableError,
  run_preflight,
  probe_cardkit,
  announce_cardkit_capability,
)


def test_missing_app_id():
  errors = run_preflight({"app_secret": "secret"})
  assert any("app_id" in e for e in errors)


def test_missing_app_secret():
  errors = run_preflight({"app_id": "id"})
  assert any("app_secret" in e for e in errors)


def test_missing_both():
  errors = run_preflight({})
  assert len(errors) == 2


@patch("nemo.lark.auth.get_token", side_effect=RuntimeError("bad creds"))
def test_token_failure(mock_token):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"})
  assert any("Token" in e for e in errors)


@patch("nemo.lark.api.get_bot_info", side_effect=RuntimeError("no bot"))
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_bot_info_failure(mock_token, mock_bot):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"})
  assert any("Bot info" in e for e in errors)


@patch("nemo.lark.api.get_bot_info", return_value={})
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_bot_info_no_open_id(mock_token, mock_bot):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"})
  assert any("open_id" in e for e in errors)


@patch("nemo.lark.api.get_chat_info", side_effect=RuntimeError("no access"))
@patch("nemo.lark.api.get_bot_info", return_value={"open_id": "ou_bot"})
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_chat_access_failure(mock_token, mock_bot, mock_chat):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"}, chat_id="oc_123")
  assert any("Chat access" in e for e in errors)


@patch("nemo.lark.api.get_chat_info", return_value={"chat_id": "oc_123"})
@patch("nemo.lark.api.get_bot_info", return_value={"open_id": "ou_bot"})
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_all_pass(mock_token, mock_bot, mock_chat):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"}, chat_id="oc_123")
  assert errors == []


@patch("nemo.lark.api.get_bot_info", return_value={"open_id": "ou_bot"})
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_all_pass_no_chat(mock_token, mock_bot):
  errors = run_preflight({"app_id": "id", "app_secret": "secret"})
  assert errors == []


# ---------------------------------------------------------------------------
# CardKit capability probe (CARDKIT_PLAN.md Phase 0)
# ---------------------------------------------------------------------------

class _FakeResponse:
  """Minimal context-manager stand-in for an urllib response."""

  def __init__(self, payload: bytes):
    self._payload = payload

  def read(self) -> bytes:
    return self._payload

  def __enter__(self):
    return self

  def __exit__(self, *args):
    return False


def _http_error(status: int, body: bytes) -> urllib.error.HTTPError:
  return urllib.error.HTTPError(
    "https://open.larksuite.com/open-apis/cardkit/v1/cards/0/settings",
    status, "Bad Request", {}, io.BytesIO(body))


def _probe_with_urlopen(behavior):
  """Run probe_cardkit with get_token + urlopen patched; returns result.

  ``behavior`` is either an exception (raised by the mock) or a response
  object (returned by it). A bare non-callable side_effect would be
  treated by mock as an iterable of return values — hence the wrap.
  """
  is_exc = isinstance(behavior, BaseException) or (
    isinstance(behavior, type) and issubclass(behavior, BaseException))
  side = behavior if is_exc else (lambda *a, **k: behavior)
  with patch("nemo.lark.auth.get_token", return_value="tok123"), \
      patch("urllib.request.urlopen", side_effect=side):
    return probe_cardkit("id", "secret")


def test_probe_missing_scope():
  # Lark signals the scope denial as HTTP 400 with a JSON body naming the
  # required scope (observed live 2026-12-11, error 99991672).
  body = json.dumps({
    "code": 99991672,
    "msg": "Access denied. One of the following scopes is required: "
           "[cardkit:card:write]",
  }).encode()
  capability, detail = _probe_with_urlopen(_http_error(400, body))
  assert capability == "missing"
  assert "cardkit:card:write" in detail


def test_probe_ok_when_scope_granted():
  # With the scope, the same call fails on entity resolution instead —
  # 200740 proves the scope check passed, with no entity created.
  body = json.dumps({"code": 200740,
                     "msg": "The card entity does not exist"}).encode()
  capability, _ = _probe_with_urlopen(_http_error(400, body))
  assert capability == "ok"


def test_probe_strict_code_mapping():
  # Only 200740 proves "authorized" in a controlled way. An unexpected
  # answer (even a success-shaped one) is "unknown" — the startup warning
  # then names the exact code, so any Lark-side drift is visible instead
  # of silently enabling (or silently disabling) CardKit.
  body = json.dumps({"code": 0, "msg": "success"}).encode()
  capability, detail = _probe_with_urlopen(_FakeResponse(body))
  assert capability == "unknown"
  assert "code=0" in detail


def test_probe_unknown_on_unexpected_code():
  body = json.dumps({"code": 10002, "msg": "invalid parameter"}).encode()
  capability, detail = _probe_with_urlopen(_http_error(400, body))
  assert capability == "unknown"
  assert "10002" in detail


def test_probe_unknown_on_network_error():
  capability, detail = _probe_with_urlopen(OSError("connection reset"))
  assert capability == "unknown"
  assert "OSError" in detail


def test_probe_unknown_on_non_json_error_body():
  # An edge/WAF 403 with an HTML body must degrade to "unknown", never
  # raise out of the probe.
  capability, _ = _probe_with_urlopen(
    _http_error(403, b"<html><body>edge block</body></html>"))
  assert capability == "unknown"


def test_probe_never_raises_on_token_failure():
  # The "never raises" contract is what lets startup degrade instead of
  # crashing (Phase 0 exit criterion).
  with patch("nemo.lark.auth.get_token",
             side_effect=RuntimeError("bad creds")):
    capability, detail = probe_cardkit("id", "secret")
  assert capability == "unknown"
  assert "bad creds" in detail


# --- announce_cardkit_capability: the hard requirement ---------------------

def test_announce_ok_logs_info(caplog):
  with patch("nemo.preflight.probe_cardkit",
             return_value=("ok", "scope authorized")):
    with caplog.at_level(logging.INFO, logger="nemo.preflight"):
      result = announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"})
  assert result == "ok"
  assert "CardKit capability: ok" in caplog.text


def test_a_missing_scope_refuses_startup():
  """A definitive scope denial is a STARTUP FAILURE, not a degraded mode.

  There is one card transport; a process that cannot render a card must not
  pretend to serve the chat. The message names the scope to grant.
  """
  with patch("nemo.preflight.probe_cardkit",
             return_value=("missing", "Access denied ... "
                                    "[cardkit:card:write]")):
    with pytest.raises(CardKitUnavailableError,
                       match="cardkit:card:write"):
      announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"})


def test_a_missing_scope_is_not_retried():
  """Retrying cannot grant a scope — one call, then fail."""
  with patch("nemo.preflight.probe_cardkit",
             return_value=("missing", "denied")) as probe, \
       patch("nemo.preflight.time.sleep") as sleep:
    with pytest.raises(CardKitUnavailableError):
      announce_cardkit_capability({"app_id": "id", "app_secret": "s"})
  assert probe.call_count == 1
  sleep.assert_not_called()


def test_an_unknown_probe_is_retried_and_then_succeeds():
  """The probe runs ONCE at startup, so a single edge/WAF blip or network
  hiccup must not crash-loop the daemon: "unknown" is retried."""
  with patch("nemo.preflight.probe_cardkit",
             side_effect=[("unknown", "HTTPError 403"),
                          ("ok", "scope authorized")]) as probe, \
       patch("nemo.preflight.time.sleep"):
    assert announce_cardkit_capability(
      {"app_id": "id", "app_secret": "s"}) == "ok"
  assert probe.call_count == 2


def test_an_unknown_probe_refuses_startup_after_the_retries():
  with patch("nemo.preflight.probe_cardkit",
             return_value=("unknown", "edge 403")) as probe, \
       patch("nemo.preflight.time.sleep") as sleep:
    with pytest.raises(CardKitUnavailableError, match="unknown"):
      announce_cardkit_capability({"app_id": "id", "app_secret": "s"})
  assert probe.call_count == preflight._PROBE_ATTEMPTS
  assert sleep.call_count == preflight._PROBE_ATTEMPTS - 1


def test_control_without_the_retry_a_single_blip_refuses_startup():
  """Permanent control: zero retries turns the same single blip into the
  refusal — proving the retry (not the probe) is what saves startup."""
  with patch.object(preflight, "_PROBE_ATTEMPTS", 1), \
       patch("nemo.preflight.probe_cardkit",
             side_effect=[("unknown", "edge 403"),
                          ("ok", "scope authorized")]) as probe:
    with pytest.raises(CardKitUnavailableError):
      announce_cardkit_capability({"app_id": "id", "app_secret": "s"})
  assert probe.call_count == 1


def test_cardkit_stream_enabled_is_only_the_kill_switch(monkeypatch):
  """Streaming is optional; the transport is not. Only the stream kill
  switch remains."""
  monkeypatch.delenv("NEMO_CARDKIT_STREAM", raising=False)
  assert preflight.cardkit_stream_enabled() is True
  monkeypatch.setenv("NEMO_CARDKIT_STREAM", "0")
  assert preflight.cardkit_stream_enabled() is False


def test_announce_caches_the_probe_outcome():
  with patch.object(preflight, "_cached_capability", None), \
       patch.object(preflight, "_cached_detail", ""), \
       patch("nemo.preflight.probe_cardkit", return_value=("ok", "d")):
    assert announce_cardkit_capability(
        {"app_id": "id", "app_secret": "s"}) == "ok"
    capability, detail = preflight.cardkit_capability()
    assert (capability, detail) == ("ok", "d")
