"""A local, browser-backed search/fetch service for nemo-search.

``nemo-search`` normally talks to SearXNG over plain HTTP. That reaches the
engines SearXNG can scrape, but the box's exit IP lands many engines in a
censored or CAPTCHA'd variant (``www.bing.com`` redirects to ``cn.bing.com``,
Google and DDG refuse). A real browser is the escape hatch: Startpage serves
Google's index uncensored and only needs a DOM to be read.

This module is that browser, wrapped in a tiny HTTP API on loopback so ANY
sandboxed process (a Bash tool call, the daemon's turn, a script) can use it
without being able to launch Chromium itself — the OS sandbox forbids that
(mach port rendezvous is denied). The service runs OUTSIDE the sandbox.

Design: one Chromium, one context, requests serialized by a lock (the
Playwright sync API is single-threaded). Each request gets a fresh page.

    GET /search?q=<query>&engine=startpage&count=10
        -> {"engine": "startpage", "results": [{title,url,snippet}], "ms": 1234}
    GET /fetch?url=<url>&max_chars=20000
        -> {"url": <final>, "title": ..., "text": ...}
    GET /health
        -> {"ok": true, "engines": [...], "browser": "up" | "down"}

A blocked/rate-limited engine is a 502 with ``{"error": "..."}`` — the caller
must be able to tell "no results" from "the engine refused us".

Run it with ``nemo-browserq`` (entry point below). Config, all optional,
lives in ``~/.nemo/browserq/config.json``::

    {"host": "127.0.0.1", "port": 8090,
     "proxy": "http://127.0.0.1:6152",
     "surge_policy": "Proxy",          # X-Surge-Policy hint (Surge only)
     "user_agent": "..."}

Worth knowing (probed 2026-12-12 through the Surge proxy):
``startpage`` works and returns Google's results. ``bing`` works but is
``cn.bing.com`` (censored). ``google``/``duckduckgo``/``brave``/``ecosia``
answer with a CAPTCHA or 403 from this exit IP; they are kept so a machine
with a cleaner exit (or a later retry) can use them without code changes.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import queue
import sys
import threading
import time
import traceback
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .types import JsonObject

_CONFIG_PATH = "~/.nemo/browserq/config.json"
DEFAULT_PORT = 8090

_UA = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Markers that mean "the engine served us a challenge, not results". Checked
# against the visible page text; kept here (not in JS) so it stays testable.
_BLOCK_MARKERS = (
  "unusual traffic",
  "are you a robot",
  "verify you are human",
  "hcaptcha",
  "recaptcha",
  "captcha-delivery",
  "captcha",
  "before you continue",
  "unfortunately, bots use duckduckgo",
  "not yet available in your country",
  "too many requests",
)


@dataclass(frozen=True)
class Engine:
  """One engine: where to go, what to wait for, how to read a result."""
  name: str
  url: str
  wait: str
  root: str
  title: str
  snippet: str = ""
  own_hosts: tuple[str, ...] = ()
  note: str = ""


ENGINES: dict[str, Engine] = {
  # Startpage fronts Google's index; the only uncensored engine confirmed to
  # work through this box's exit IP (probed 2026-12-12).
  "startpage": Engine(
    name="startpage",
    url="https://www.startpage.com/sp/search?query={q}",
    wait="div.result",
    root="div.result",
    title="a.result-link",
    snippet="p.description",
    own_hosts=("startpage.com", "browse.startpage.com"),
    note="Google index, uncensored",
  ),
  # cn.bing.com: works, but results are censored. Kept as the fast fallback.
  "bing": Engine(
    name="bing",
    url="https://cn.bing.com/search?q={q}",
    wait="li.b_algo",
    root="li.b_algo",
    title="h2 a",
    snippet=".b_caption p",
    own_hosts=("bing.com", "msn.com", "microsoft.com"),
    note="cn.bing.com — censored",
  ),
  "google": Engine(
    name="google",
    url="https://www.google.com/search?q={q}&hl=en",
    wait="div.MjjYud, div.g",
    root="div.MjjYud, div.g",
    title="h3",
    snippet=".VwiC3b, .IsZvec",
    own_hosts=("google.com", "googleusercontent.com"),
    note="CAPTCHA'd from most datacenter IPs",
  ),
  "duckduckgo": Engine(
    name="duckduckgo",
    url="https://html.duckduckgo.com/html/?q={q}",
    wait=".result, .web-result",
    root=".result, .web-result",
    title="a.result__a, h2 a",
    snippet=".result__snippet",
    own_hosts=("duckduckgo.com",),
    note="403s from this exit IP",
  ),
  "brave": Engine(
    name="brave",
    url="https://search.brave.com/search?q={q}",
    wait="#results .snippet, .snippet",
    root="#results .snippet, .snippet",
    title="a",
    snippet=".snippet-description, .snippet-content",
    own_hosts=("brave.com",),
    note="429s from this exit IP",
  ),
}

DEFAULT_ENGINE = "startpage"

# DOM extraction, selector-driven. Runs inside the page; selectors come from
# the Engine table so adding an engine is config, not new JS.
_EXTRACT_JS = """
({root, titleSel, snippetSel, maxCount, ownHosts}) => {
  const out = [];
  const seen = new Set();
  const own = (ownHosts || []).map(h => "." + h);
  const strip = s => (s || "").replace(/\\s+/g, " ").trim();
  for (const el of document.querySelectorAll(root)) {
    const a = el.querySelector(titleSel);
    if (!a) continue;
    const href = a.href || "";
    const title = strip(a.innerText);
    if (!/^https?:/i.test(href) || !title || seen.has(href)) continue;
    let host = "";
    try { host = new URL(href).hostname.toLowerCase(); } catch (e) { continue; }
    if (own.some(suffix => host.endsWith(suffix))) continue;
    seen.add(href);
    let snippet = "";
    if (snippetSel) {
      const s = el.querySelector(snippetSel);
      if (s) snippet = strip(s.innerText);
    }
    out.push({title, url: href, snippet});
    if (out.length >= maxCount) break;
  }
  return out;
}
"""


class ServiceError(RuntimeError):
  """A request could not be served; becomes a JSON error response."""

  def __init__(self, message: str, status: int = 502) -> None:
    super().__init__(message)
    self.status = status


@dataclass
class Settings:
  host: str = "127.0.0.1"
  port: int = DEFAULT_PORT
  proxy: str = ""
  surge_policy: str = ""
  user_agent: str = _UA
  request_timeout_ms: int = 30000
  max_count: int = 20
  # Failure memory: an engine that just blocked us is skipped for a while
  # instead of burning another 10s browser round-trip on every query.
  engine_cooldown_s: float = 90.0


def looks_blocked(text: str) -> bool:
  """True when the page is a challenge/consent wall rather than results."""
  lowered = text.lower()
  return any(marker in lowered for marker in _BLOCK_MARKERS)


def build_query_url(engine: Engine, query: str) -> str:
  return engine.url.format(q=urllib.parse.quote_plus(query))


def load_settings(path: str = _CONFIG_PATH) -> Settings:
  settings = Settings()
  expanded = os.path.expanduser(path)
  try:
    with open(expanded, encoding="utf-8") as fh:
      data = json.load(fh)
  except FileNotFoundError:
    return settings
  except (OSError, json.JSONDecodeError) as exc:
    raise ServiceError(f"读不了 {path}: {exc}", status=500) from exc
  if not isinstance(data, dict):
    raise ServiceError(f"{path} 必须是一个 JSON 对象", status=500)
  for key, attr, kind in (
      ("host", "host", str),
      ("proxy", "proxy", str),
      ("surge_policy", "surge_policy", str),
      ("user_agent", "user_agent", str),
      ("port", "port", int),
      ("request_timeout_ms", "request_timeout_ms", int),
      ("max_count", "max_count", int),
  ):
    if key in data:
      value = data[key]
      if not isinstance(value, kind) or isinstance(value, bool):
        raise ServiceError(f"{path}: {key} 类型不对", status=500)
      setattr(settings, attr, value)
  # Env wins, so a launchd/oned-off run can override without editing config.
  settings.port = int(os.environ.get("NEMO_BROWSERQ_PORT", settings.port))
  settings.proxy = (os.environ.get("NEMO_BROWSERQ_PROXY")
                    or settings.proxy)
  settings.surge_policy = (os.environ.get("NEMO_BROWSERQ_POLICY")
                           or settings.surge_policy)
  return settings


@dataclass
class _BrowserWorker:
  """Owns Playwright on ONE thread.

  The sync API is bound to the thread that started it — touching it from an
  HTTP handler thread raises "cannot switch to a different thread". So every
  Playwright call is submitted to a dedicated worker thread through a queue,
  which also serializes requests (a browser is expensive; one page at a time
  is plenty for a search service).
  """
  settings: Settings
  _queue: queue.Queue = field(default_factory=queue.Queue)
  _thread: threading.Thread | None = None
  _thread_lock: threading.Lock = field(default_factory=threading.Lock)
  _context: object = None
  _browser: object = None
  _playwright: object = None
  last_error: str = ""
  launched_at: float = 0.0

  def alive(self) -> bool:
    return self._context is not None

  def _ensure_thread(self) -> None:
    with self._thread_lock:
      if self._thread is not None and self._thread.is_alive():
        return
      self._context = None
      self._thread = threading.Thread(
        target=self._loop, name="browserq-worker", daemon=True)
      self._thread.start()

  def run(self, fn: Callable[[object], JsonObject]) -> JsonObject:
    """Run ``fn(context)`` on the browser thread and return its result."""
    self._ensure_thread()
    future: concurrent.futures.Future[JsonObject] = (
      concurrent.futures.Future())
    self._queue.put((fn, future))
    return future.result()

  def warm(self) -> None:
    self.run(lambda _ctx: {"ok": True})

  def _loop(self) -> None:
    while True:
      item = self._queue.get()
      if item is None:
        break
      fn, future = item
      try:
        future.set_result(fn(self._context_or_launch()))
      except BaseException as exc:  # noqa: BLE001 - relay to the caller
        future.set_exception(exc)
        if not isinstance(exc, ServiceError):
          # A crashed browser must not poison every later request.
          self.last_error = f"{type(exc).__name__}: {exc}"
          self._shutdown_quietly()
    self._shutdown_quietly()

  def _context_or_launch(self) -> object:
    if self._context is not None:
      return self._context
    self._shutdown_quietly()
    try:
      from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment problem
      raise ServiceError(
        "playwright 未安装：pip install playwright && playwright install chromium",
        status=500) from exc
    self._playwright = sync_playwright().start()
    launch_args: dict[str, object] = {"headless": True}
    if self.settings.proxy:
      launch_args["proxy"] = {"server": self.settings.proxy}
    self._browser = self._playwright.chromium.launch(**launch_args)
    ctx_args: dict[str, object] = {
      "user_agent": self.settings.user_agent,
      "locale": "en-US",
      "viewport": {"width": 1280, "height": 900},
    }
    headers: dict[str, str] = {"Accept-Language": "en-US,en;q=0.9"}
    if self.settings.surge_policy:
      headers["X-Surge-Policy"] = self.settings.surge_policy
    ctx_args["extra_http_headers"] = headers
    context = self._browser.new_context(**ctx_args)
    # Speed: a search page needs no images, fonts or video.
    context.route(
      "**/*",
      lambda route: route.abort()
      if route.request.resource_type in ("image", "media", "font")
      else route.continue_())
    self._context = context
    self.launched_at = time.time()
    self.last_error = ""
    return context

  def _shutdown_quietly(self) -> None:
    for attr in ("_context", "_browser", "_playwright"):
      obj = getattr(self, attr)
      if obj is None:
        continue
      try:
        obj.close() if attr != "_playwright" else obj.stop()
      except Exception:
        traceback.print_exc(file=sys.stderr)
      setattr(self, attr, None)

  def close(self) -> None:
    self._queue.put(None)


@dataclass
class _State:
  settings: Settings
  browser: _BrowserWorker
  blocked_until: dict[str, float] = field(default_factory=dict)
  requests: int = 0

  def note_blocked(self, engine: str) -> None:
    self.blocked_until[engine] = time.time() + self.settings.engine_cooldown_s

  def engine_ready(self, engine: str) -> bool:
    return self.blocked_until.get(engine, 0.0) <= time.time()


def _engine_or_error(name: str) -> Engine:
  engine = ENGINES.get(name.lower())
  if engine is None:
    names = ", ".join(sorted(ENGINES))
    raise ServiceError(f"未知引擎 {name!r}（可用: {names}）", status=400)
  return engine


def run_search(state: _State, query: str, engine_name: str,
               count: int) -> JsonObject:
  engine = _engine_or_error(engine_name)
  if not query.strip():
    raise ServiceError("q 不能为空", status=400)
  count = max(1, min(count, state.settings.max_count))
  started = time.time()
  if not state.engine_ready(engine.name):
    raise ServiceError(
      f"{engine.name} 刚被拦截/限流，冷却中", status=503)

  def work(context: object) -> JsonObject:
    page = context.new_page()
    try:
      page.goto(build_query_url(engine, query),
                wait_until="domcontentloaded",
                timeout=state.settings.request_timeout_ms)
      try:
        page.wait_for_selector(engine.wait, timeout=8000)
      except Exception:
        pass
      # No networkidle here: a search page keeps loading ads/telemetry long
      # after the results are in the DOM, and waiting for quiescence cost ~5s
      # per query (measured 8.3s total). Extract as soon as results appear.
      body_text = page.inner_text("body")[:4000] if page.query_selector(
        "body") else ""
      extract = lambda: page.evaluate(_EXTRACT_JS, {
        "root": engine.root,
        "titleSel": engine.title,
        "snippetSel": engine.snippet,
        "maxCount": count,
        "ownHosts": list(engine.own_hosts),
      })
      results = extract()
      if not results and not looks_blocked(body_text):
        # Some engines paint results a beat after DOMContentLoaded.
        page.wait_for_timeout(1200)
        results = extract()
      if not results and looks_blocked(body_text):
        state.note_blocked(engine.name)
        raise ServiceError(
          f"{engine.name} 返回了验证/拦截页面（{engine.note or 'blocked'}）")
      if not results:
        preview = " ".join(body_text.split())[:160]
        raise ServiceError(
          f"{engine.name} 没有解析出结果（页面: {preview!r}）")
      return {
        "engine": engine.name,
        "query": query,
        "results": results,
        "ms": int((time.time() - started) * 1000),
      }
    finally:
      try:
        page.close()
      except Exception:
        traceback.print_exc(file=sys.stderr)

  result = state.browser.run(work)
  state.requests += 1
  return result


def run_fetch(state: _State, url: str, max_chars: int) -> JsonObject:
  if not url.lower().startswith(("http://", "https://")):
    raise ServiceError("url 必须是 http(s) 地址", status=400)
  max_chars = max(200, min(max_chars, 200_000))
  started = time.time()

  def work(context: object) -> JsonObject:
    page = context.new_page()
    try:
      response = page.goto(url, wait_until="domcontentloaded",
                           timeout=state.settings.request_timeout_ms)
      # Give a JS-rendered page one beat to paint; don't wait for idle (ads
      # and telemetry keep the network busy for far longer than the content).
      page.wait_for_timeout(800)
      text = page.inner_text("body") if page.query_selector("body") else ""
      return {
        "url": page.url,
        "http_status": response.status if response else None,
        "title": page.title(),
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
        "ms": int((time.time() - started) * 1000),
      }
    finally:
      try:
        page.close()
      except Exception:
        traceback.print_exc(file=sys.stderr)

  return state.browser.run(work)


def _make_handler(state: _State) -> type[BaseHTTPRequestHandler]:
  class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nemo-browserq"

    def log_message(self, fmt: str, *args: object) -> None:
      sys.stderr.write("[browserq] %s %s\n" % (
        time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, status: int, payload: JsonObject) -> None:
      body = json.dumps(payload, ensure_ascii=False).encode()
      self.send_response(status)
      self.send_header("Content-Type", "application/json; charset=utf-8")
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
      parsed = urllib.parse.urlsplit(self.path)
      params = urllib.parse.parse_qs(parsed.query)
      one = lambda key, default="": (params.get(key) or [default])[0]
      try:
        if parsed.path == "/health":
          self._send(200, {
            "ok": True,
            "engines": [{"name": e.name, "note": e.note}
                        for e in ENGINES.values()],
            "default_engine": DEFAULT_ENGINE,
            "browser": "up" if state.browser.alive() else "down",
            "requests": state.requests,
          })
          return
        if parsed.path == "/search":
          try:
            count = int(one("count", "10"))
          except ValueError as exc:
            raise ServiceError(f"count 需要整数: {exc}", status=400) from exc
          self._send(200, run_search(
            state, one("q"), one("engine", DEFAULT_ENGINE), count))
          return
        if parsed.path == "/fetch":
          try:
            max_chars = int(one("max_chars", "20000"))
          except ValueError as exc:
            raise ServiceError(
              f"max_chars 需要整数: {exc}", status=400) from exc
          self._send(200, run_fetch(state, one("url"), max_chars))
          return
        self._send(404, {"error": f"未知路径 {parsed.path}"})
      except ServiceError as exc:
        self._send(exc.status, {"error": str(exc)})
      except Exception as exc:  # a bug must be loud, not a half-closed socket
        traceback.print_exc(file=sys.stderr)
        self._send(500, {"error": f"内部错误: {type(exc).__name__}: {exc}"})

  return Handler


def serve(settings: Settings, ready: threading.Event | None = None) -> None:
  state = _State(settings=settings, browser=_BrowserWorker(settings))
  # Warm the browser off the request path so the first search is not 3x slow.
  if os.environ.get("NEMO_BROWSERQ_WARM", "1") != "0":
    def _warm() -> None:
      try:
        state.browser.warm()
      except Exception:
        traceback.print_exc(file=sys.stderr)
    threading.Thread(target=_warm, name="browserq-warm", daemon=True).start()
  server = ThreadingHTTPServer((settings.host, settings.port),
                               _make_handler(state))
  print(f"[browserq] listening on http://{settings.host}:{settings.port} "
        f"(proxy={settings.proxy or '-'} "
        f"policy={settings.surge_policy or '-'})", flush=True)
  if ready is not None:
    ready.set()
  try:
    server.serve_forever()
  finally:
    server.server_close()
    state.browser.close()


def main(argv: list[str] | None = None) -> None:
  parser = argparse.ArgumentParser(
    prog="nemo-browserq",
    description="Local Playwright-backed search/fetch service for nemo-search")
  parser.add_argument("--port", type=int, help="覆盖配置里的端口")
  parser.add_argument("--proxy", help="覆盖配置里的代理 URL")
  parser.add_argument("--config", default=_CONFIG_PATH)
  args = parser.parse_args(argv)
  settings = load_settings(args.config)
  if args.port:
    settings.port = args.port
  if args.proxy:
    settings.proxy = args.proxy
  try:
    serve(settings)
  except KeyboardInterrupt:
    pass


if __name__ == "__main__":
  main()
