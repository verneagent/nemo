"""One bounded-retry rule for nemo's outbound HTTP.

Why this module exists: a Nemo host's network path is not end-to-end. Sandbox
Bash calls egress through a filtering proxy, and CDN / keep-alive paths reset
long-lived tunnels, so a request whose HEADERS arrive complete can still have
its BODY cut short. ``urllib`` reports that as ``http.client.IncompleteRead``
— an ``HTTPException``, which is **not** a ``URLError`` — so a handler that
only knows HTTPError/URLError lets it escape as a bare traceback.

That shipped as 72 of them in one day for ``nemo-search`` (2026-12-10, at
random offsets from 801 B to 110 KB, every one from a ``sandboxed: true`` Bash
call). An A/B on one query, same URL and key, same minute: 1/10 truncated
through the proxy, 12/12 clean with the proxy bypassed. The next attempt
succeeds, so the rule is uniform: classify, retry with backoff, and only then
complain.

What is shared is the RULE, not the wording. Every caller keeps its own error
message (``search`` speaks Chinese to the user, ``vision_cli`` exits with its
own prefix) — this module only decides whether another attempt is worth making,
and raises :class:`TransportError` once the budget runs out.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

# Errors that mean "the connection died", not "the request was wrong".
TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
  http.client.HTTPException,  # IncompleteRead / RemoteDisconnected / BadStatusLine
  ConnectionError,  # reset, aborted, broken pipe
  TimeoutError,  # socket.timeout IS TimeoutError since 3.10
  ssl.SSLError,  # UNEXPECTED_EOF_WHILE_READING mid-tunnel
)

RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY_S = 0.5
# 429 is a rate limit and 5xx a transient backend fault; both deserve one more
# attempt. A 401/403/404 never does — retrying those only burns quota.
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


def is_transient(exc: BaseException) -> bool:
  """Would another attempt plausibly succeed?

  ``URLError.reason`` decides it: urllib wraps connect-phase failures, so a
  reset tunnel or an SSL EOF is retryable while a DNS miss or a refused local
  endpoint is not — retrying that only delays the same loud error.
  """
  if isinstance(exc, urllib.error.HTTPError):
    return exc.code in RETRY_STATUS
  if isinstance(exc, urllib.error.URLError):
    return is_transient(exc.reason)
  return isinstance(exc, TRANSIENT_ERRORS)


class TransportError(RuntimeError):
  """The retry budget is exhausted. ``cause`` is the failure that ended it.

  Callers format their own message from ``cause`` (see :func:`error_body` for
  the HTTPError case) and chain it with ``from cause``.
  """

  def __init__(self, cause: BaseException, attempts: int) -> None:
    super().__init__(f"{cause} (after {attempts} attempt(s))")
    self.cause = cause
    self.attempts = attempts


_ENV_LOCK = threading.Lock()
_NO_PROXY_ENV = ("no_proxy", "NO_PROXY")


def _is_loopback(host: str | None) -> bool:
  """Does ``host`` name this machine without leaving it?"""
  if not host:
    return False
  host = host.strip("[]").lower()
  if host == "localhost" or host.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(host).is_loopback
  except ValueError:
    return False


def _local_proxy() -> str | None:
  """The configured proxy URL, when that proxy runs on this same machine.

  Only a local proxy can be safely asked to fetch a loopback URL: it resolves
  ``127.0.0.1`` to the same host we are on. A remote proxy would resolve it to
  ITSELF, so loopback traffic must never be routed there.
  """
  proxies = urllib.request.getproxies()
  for key in ("https", "http", "all"):
    url = proxies.get(key)
    if not url:
      continue
    host = urllib.parse.urlsplit(
      url if "://" in url else f"http://{url}").hostname
    if _is_loopback(host):
      return str(url)
  return None


def _urlopen(req: urllib.request.Request, timeout: float):
  """``urlopen``, routing a loopback target through a LOCAL proxy.

  The sandbox that wraps Bash exports ``no_proxy=localhost,127.0.0.1,...``
  and its OS profile permits outbound traffic ONLY to the proxy. ``urllib``
  honours ``no_proxy`` and connects to loopback DIRECTLY, which the sandbox
  denies with EPERM — so a local backend (SearXNG on 127.0.0.1:8080) was
  unreachable from every turn even though the proxy could reach it fine. Drop
  the bypass for this one request; a proxy on this machine reaches our own
  loopback by definition.
  """
  host = urllib.parse.urlsplit(req.full_url).hostname
  if not _is_loopback(host) or _local_proxy() is None:
    return urllib.request.urlopen(req, timeout=timeout)
  with _ENV_LOCK:
    saved = {k: os.environ.pop(k) for k in _NO_PROXY_ENV if k in os.environ}
    try:
      return urllib.request.urlopen(req, timeout=timeout)
    finally:
      os.environ.update(saved)


def error_body(exc: urllib.error.HTTPError, limit: int = 300) -> str:
  """Best-effort body of an HTTPError, for use inside an error message.

  Reading it can fail exactly the way the original request did (a cut
  connection), and a decorated message is not worth a second traceback — so the
  failure is reported IN the string rather than replacing the real error.
  """
  try:
    return exc.read().decode("utf-8", errors="replace")[:limit]
  except (OSError, http.client.HTTPException) as body_exc:
    return f"<body unreadable: {body_exc}>"


def request(
  url: str,
  *,
  data: bytes | None = None,
  headers: dict[str, str] | None = None,
  method: str = "GET",
  timeout: float = 20.0,
  attempts: int | None = None,
  base_delay: float | None = None,
  on_retry: Callable[[int, BaseException], None] | None = None,
) -> str:
  """Request ``url`` and return the decoded body, retrying a cut connection.

  ``attempts`` / ``base_delay`` default to the module constants when read at
  CALL time (not as argument defaults) so a test can patch them.
  """
  total = RETRY_ATTEMPTS if attempts is None else attempts
  delay = RETRY_BASE_DELAY_S if base_delay is None else base_delay
  for attempt in range(1, total + 1):
    req = urllib.request.Request(
      url, data=data, headers=dict(headers or {}), method=method)
    try:
      with _urlopen(req, timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
      if attempt < total and is_transient(exc):
        if on_retry is not None:
          on_retry(attempt, exc)
        time.sleep(delay * 2 ** (attempt - 1))
        continue
      raise TransportError(exc, attempt) from exc
  raise AssertionError("unreachable: every path returns or raises")
