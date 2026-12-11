"""Tests for nemo.preflight — startup verification checks."""

import io
import json
import logging
import urllib.error

from unittest.mock import patch, MagicMock
import nemo.preflight as preflight
from nemo.preflight import (
  run_preflight,
  cardkit_enabled,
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


# --- cardkit_enabled gating -------------------------------------------------

def test_cardkit_enabled_by_default():
  assert cardkit_enabled("oc_x", env={}) is True


def test_cardkit_kill_switch():
  assert cardkit_enabled("oc_x", env={"NEMO_CARDKIT": "0"}) is False


def test_cardkit_canary_hit():
  env = {"NEMO_CARDKIT_CHATS": "oc_a, oc_b"}
  assert cardkit_enabled("oc_b", env=env) is True


def test_cardkit_canary_miss():
  env = {"NEMO_CARDKIT_CHATS": "oc_a, oc_b"}
  assert cardkit_enabled("oc_c", env=env) is False


def test_cardkit_kill_switch_wins_over_canary():
  env = {"NEMO_CARDKIT": "0", "NEMO_CARDKIT_CHATS": "oc_a"}
  assert cardkit_enabled("oc_a", env=env) is False


# --- announce_cardkit_capability: the degradation path ----------------------

def test_announce_off_when_disabled(monkeypatch, caplog):
  monkeypatch.setenv("NEMO_CARDKIT", "0")
  with patch("nemo.preflight.probe_cardkit") as mock_probe:
    with caplog.at_level(logging.INFO, logger="nemo.preflight"):
      result = announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"}, "oc_x")
  assert result == "off"
  mock_probe.assert_not_called()
  assert "legacy card transport" in caplog.text


def test_announce_missing_warns_and_returns(monkeypatch, caplog):
  monkeypatch.setenv("NEMO_CARDKIT", "1")
  with patch("nemo.preflight.probe_cardkit",
             return_value=("missing", "Access denied ... "
                                    "[cardkit:card:write]")):
    with caplog.at_level(logging.WARNING, logger="nemo.preflight"):
      result = announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"}, "oc_x")
  assert result == "missing"
  assert "legacy card transport" in caplog.text


def test_announce_ok_logs_info(monkeypatch, caplog):
  monkeypatch.setenv("NEMO_CARDKIT", "1")
  with patch("nemo.preflight.probe_cardkit",
             return_value=("ok", "scope authorized")):
    with caplog.at_level(logging.INFO, logger="nemo.preflight"):
      result = announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"}, "oc_x")
  assert result == "ok"


@patch("nemo.lark.api.get_chat_info", return_value={"chat_id": "oc_123"})
@patch("nemo.lark.api.get_bot_info", return_value={"open_id": "ou_bot"})
@patch("nemo.lark.auth.get_token", return_value="tok123")
def test_cardkit_missing_does_not_block_startup(mock_token, mock_bot,
                                                mock_chat, monkeypatch,
                                                caplog):
  """Phase 0 exit criterion: with the scope missing, the legacy path still
  starts — run_preflight stays green and the probe only warns."""
  monkeypatch.delenv("NEMO_CARDKIT", raising=False)
  monkeypatch.delenv("NEMO_CARDKIT_CHATS", raising=False)
  errors = run_preflight({"app_id": "id", "app_secret": "secret"},
                         chat_id="oc_123")
  assert errors == []
  with patch("nemo.preflight.probe_cardkit",
             return_value=("missing", "Access denied")):
    with caplog.at_level(logging.WARNING, logger="nemo.preflight"):
      capability = announce_cardkit_capability(
        {"app_id": "id", "app_secret": "secret"}, "oc_123")
  assert capability == "missing"
  assert "legacy card transport" in caplog.text


# ---------------------------------------------------------------------------
# cardkit_ready — the entity-transport gate (CARDKIT_PLAN.md §2.6/§5.2).
# The startup probe is cached once; the per-chat gate reads the cache and
# never probes (a network round-trip must not sit on a turn's hot path).
# ---------------------------------------------------------------------------

def test_cardkit_ready_false_until_probed(monkeypatch):
  """Not probed yet → legacy transport. A missed announce degrades
  instead of guessing."""
  monkeypatch.delenv("NEMO_CARDKIT", raising=False)
  monkeypatch.delenv("NEMO_CARDKIT_CHATS", raising=False)
  with patch.object(preflight, "_cached_capability", None):
    assert not preflight.cardkit_ready("oc_1")


def test_cardkit_ready_requires_ok_probe(monkeypatch):
  monkeypatch.delenv("NEMO_CARDKIT", raising=False)
  monkeypatch.delenv("NEMO_CARDKIT_CHATS", raising=False)
  with patch.object(preflight, "_cached_capability", "ok"):
    assert preflight.cardkit_ready("oc_1")
  with patch.object(preflight, "_cached_capability", "missing"):
    assert not preflight.cardkit_ready("oc_1")
  with patch.object(preflight, "_cached_capability", "unknown"):
    assert not preflight.cardkit_ready("oc_1")


def test_cardkit_ready_respects_canary_and_kill_switch(monkeypatch):
  monkeypatch.setenv("NEMO_CARDKIT_CHATS", "oc_a, oc_b")
  with patch.object(preflight, "_cached_capability", "ok"):
    assert preflight.cardkit_ready("oc_a")
    assert not preflight.cardkit_ready("oc_c")
  monkeypatch.setenv("NEMO_CARDKIT", "0")
  with patch.object(preflight, "_cached_capability", "ok"):
    assert not preflight.cardkit_ready("oc_a")


def test_announce_caches_the_probe_outcome(monkeypatch):
  monkeypatch.delenv("NEMO_CARDKIT", raising=False)
  monkeypatch.delenv("NEMO_CARDKIT_CHATS", raising=False)
  with patch.object(preflight, "_cached_capability", None), \
       patch.object(preflight, "_cached_detail", ""), \
       patch("nemo.preflight.probe_cardkit", return_value=("ok", "d")):
    assert announce_cardkit_capability(
        {"app_id": "id", "app_secret": "s"}, "oc_1") == "ok"
    assert preflight.cardkit_ready("oc_1")
    capability, detail = preflight.cardkit_capability()
    assert (capability, detail) == ("ok", "d")


def test_announce_off_clears_the_cache_and_skips_the_probe(monkeypatch):
  monkeypatch.setenv("NEMO_CARDKIT", "0")
  with patch.object(preflight, "_cached_capability", "ok"), \
       patch("nemo.preflight.probe_cardkit",
             return_value=("ok", "d")) as mock_probe:
    assert announce_cardkit_capability(
        {"app_id": "id", "app_secret": "s"}, "oc_1") == "off"
    mock_probe.assert_not_called()  # disabled → no network probe at all
    assert not preflight.cardkit_ready("oc_1")
