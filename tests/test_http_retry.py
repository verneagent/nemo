"""The shared outbound-HTTP rule: what counts as transient, and what retries.

``nemo.search`` and ``nemo.vision_cli`` both sit behind a network path that
ends long bodies early (the sandbox egress proxy, CDN resets), and both used to
let ``http.client.IncompleteRead`` — an ``HTTPException``, NOT a ``URLError`` —
escape as a bare traceback. The rule lives here once so the two callers cannot
drift apart; these tests pin the rule itself, the callers' tests pin their own
wording.
"""

from __future__ import annotations

import http.client
import io
import os
import socket
import ssl
import time
import urllib.error
import urllib.request

import pytest

from nemo import http_retry
from nemo.http_retry import TransportError, error_body, is_transient, request


class _Response:
  """The slice of ``http.client.HTTPResponse`` that ``request`` uses."""

  def __init__(self, body: bytes) -> None:
    self._body = body

  def read(self) -> bytes:
    return self._body

  def __enter__(self) -> _Response:
    return self

  def __exit__(self, *exc: object) -> bool:
    return False


class _CutBody(io.BytesIO):
  """An HTTPError whose own body read fails the same way the request did."""

  def read(self, *args: object) -> bytes:
    raise http.client.IncompleteRead(b"", 10)


def _script(monkeypatch, outcomes: list[object]) -> list[object]:
  """Make ``urlopen`` replay ``outcomes``; exceptions raise, others return."""
  seen: list[object] = []

  def fake_urlopen(req: object, timeout: object = None) -> object:
    seen.append(req)
    outcome = outcomes[min(len(seen) - 1, len(outcomes) - 1)]
    if isinstance(outcome, BaseException):
      raise outcome
    return outcome

  monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
  monkeypatch.setattr(time, "sleep", lambda _s: None)
  return seen


def test_a_cut_body_is_retried_and_the_next_attempt_wins(monkeypatch):
  calls = _script(monkeypatch, [
    http.client.IncompleteRead(b"x" * 801, 14940), _Response(b'{"ok": true}')])
  assert request("https://x.test/s", headers={"Accept": "application/json"}) == (
    '{"ok": true}')
  assert len(calls) == 2


def test_the_retry_budget_is_bounded_and_then_loud(monkeypatch):
  calls = _script(monkeypatch, [http.client.IncompleteRead(b"x", 100)])
  with pytest.raises(TransportError) as caught:
    request("https://x.test/s")
  assert len(calls) == http_retry.RETRY_ATTEMPTS
  assert isinstance(caught.value.cause, http.client.IncompleteRead)
  assert caught.value.attempts == http_retry.RETRY_ATTEMPTS


def test_backoff_grows_between_attempts(monkeypatch):
  delays: list[float] = []
  _script(monkeypatch, [http.client.IncompleteRead(b"x", 100)])
  monkeypatch.setattr(time, "sleep", delays.append)
  with pytest.raises(TransportError):
    request("https://x.test/s")
  assert delays == [0.5, 1.0]


def test_a_post_carries_its_body_and_method(monkeypatch):
  """nemo-vision uploads megabytes; the request must actually be a POST."""
  calls = _script(monkeypatch, [_Response(b"{}")])
  request("https://x.test/c", data=b"payload", method="POST",
          headers={"Content-Type": "application/json"})
  req = calls[0]
  assert isinstance(req, urllib.request.Request)
  assert req.data == b"payload"
  assert req.get_method() == "POST"


@pytest.mark.parametrize("exc, expected", [
  (http.client.IncompleteRead(b"x", 10), True),
  (http.client.RemoteDisconnected(), True),
  (ConnectionResetError(104, "reset"), True),
  (TimeoutError("timed out"), True),
  (ssl.SSLError(ssl.SSL_ERROR_EOF, "unexpected eof while reading"), True),
  (urllib.error.URLError(ConnectionResetError(104, "reset")), True),
  (urllib.error.URLError(socket.gaierror("no such host")), False),
  (urllib.error.HTTPError("https://x.test", 401, "Unauthorized", {},
                          io.BytesIO(b"")), False),
  (urllib.error.HTTPError("https://x.test", 429, "Too Many Requests", {},
                          io.BytesIO(b"")), True),
  (urllib.error.HTTPError("https://x.test", 503, "Unavailable", {},
                          io.BytesIO(b"")), True),
  (ValueError("our own bug"), False),
])
def test_classification(exc: BaseException, expected: bool) -> None:
  assert is_transient(exc) is expected


def test_control_retreating_everything_would_burn_quota(monkeypatch):
  """Patch the classification out and a 401 gets retried like a cut connection.

  This is why ``is_transient`` exists rather than a blanket ``except OSError:
  retry`` — a bad key must fail on the first attempt.
  """
  monkeypatch.setattr(http_retry, "is_transient", lambda _exc: True)
  calls = _script(monkeypatch, [urllib.error.HTTPError(
    "https://x.test", 401, "Unauthorized", {}, io.BytesIO(b"bad key"))])
  with pytest.raises(TransportError):
    request("https://x.test/s")
  assert len(calls) == http_retry.RETRY_ATTEMPTS


def test_an_unexpected_error_is_not_disguised_as_a_transport_failure(monkeypatch):
  """Only transport failures are classified — a bug must still traceback."""
  _script(monkeypatch, [ValueError("bug in our own request building")])
  with pytest.raises(ValueError):
    request("https://x.test/s")


def test_error_body_survives_a_body_that_is_also_cut() -> None:
  """A decorated message is not worth a second traceback."""
  exc = urllib.error.HTTPError(
    "https://x.test", 502, "Bad Gateway", {}, _CutBody(b""))
  assert error_body(exc).startswith("<body unreadable:")
  readable = urllib.error.HTTPError(
    "https://x.test", 400, "Bad Request", {}, io.BytesIO(b'{"e":1}'))
  assert error_body(readable) == '{"e":1}'


# --- loopback through a local proxy ---------------------------------------
#
# The Bash sandbox exports no_proxy=localhost,127.0.0.1,... and its OS profile
# permits outbound traffic ONLY to the proxy. urllib honours no_proxy and dials
# a loopback URL directly, which the sandbox denies (EPERM), so a self-hosted
# search backend on 127.0.0.1 was unreachable from every turn (2026-12-12).


def _capture_no_proxy(monkeypatch, proxies):
  seen: dict[str, object] = {}

  def fake_urlopen(req: object, timeout: object = None) -> _Response:
    seen["no_proxy"] = os.environ.get("no_proxy")
    return _Response(b"ok")

  monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
  monkeypatch.setattr(urllib.request, "getproxies", lambda: dict(proxies))
  return seen


def test_a_loopback_url_is_routed_through_a_local_proxy(monkeypatch):
  seen = _capture_no_proxy(monkeypatch, {"http": "http://127.0.0.1:55900"})
  monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
  assert request("http://127.0.0.1:8080/search?q=x", attempts=1) == "ok"
  assert seen["no_proxy"] is None
  # The bypass is restored as soon as the request finishes.
  assert os.environ["no_proxy"] == "localhost,127.0.0.1"


def test_control_without_the_fix_urllib_still_bypasses_the_proxy(monkeypatch):
  """Patch the fix out: the sandbox's no_proxy survives into the request."""
  seen = _capture_no_proxy(monkeypatch, {"http": "http://127.0.0.1:55900"})
  monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
  monkeypatch.setattr(http_retry, "_local_proxy", lambda: None)
  request("http://127.0.0.1:8080/search?q=x", attempts=1)
  assert seen["no_proxy"] == "localhost,127.0.0.1"


def test_a_remote_proxy_never_captures_loopback_traffic(monkeypatch):
  """A proxy elsewhere would resolve 127.0.0.1 to ITSELF, not to us."""
  seen = _capture_no_proxy(monkeypatch, {"http": "http://10.1.2.3:3128"})
  monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
  request("http://127.0.0.1:8080/search?q=x", attempts=1)
  assert seen["no_proxy"] == "localhost,127.0.0.1"


def test_a_public_url_keeps_its_no_proxy_setting(monkeypatch):
  seen = _capture_no_proxy(monkeypatch, {"http": "http://127.0.0.1:55900"})
  monkeypatch.setenv("no_proxy", "example.org")
  request("https://example.com/s", attempts=1)
  assert seen["no_proxy"] == "example.org"


def test_loopback_hosts_are_recognised_in_every_spelling():
  for host in ("127.0.0.1", "127.5.5.5", "localhost", "LOCALHOST", "::1", "[::1]"):
    assert http_retry._is_loopback(host), host
  for host in (None, "", "10.0.0.1", "example.com", "localhost.evil.test"):
    assert not http_retry._is_loopback(host), host
