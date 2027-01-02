"""Async stdio transport for the local Codex App Server."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections import deque
from collections.abc import Callable

from .types import JsonObject, JsonValue

log = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 15
_PIPE_LIMIT = 16 * 1024 * 1024
MIN_CODEX_VERSION = (0, 180, 0)
MIN_CODEX_VERSION_TEXT = ".".join(map(str, MIN_CODEX_VERSION))
_UPGRADE = "Update the Codex CLI on PATH and run /upgrade check."


_TURN_NOTIFICATIONS = frozenset({
  "turn/started", "turn/completed", "turn/plan/updated", "item/started", "item/completed",
  "item/agentMessage/delta", "thread/tokenUsage/updated",
  "thread/goal/updated", "thread/goal/cleared",
  "thread/realtime/started", "thread/realtime/sdp", "thread/realtime/error",
  "thread/realtime/closed", "thread/realtime/transcript/done", "thread/realtime/transcript/delta",
  "thread/realtime/item/started", "thread/realtime/item/transcript/delta", "thread/realtime/item/completed",
})


def codex_cli_executable() -> str:
  return shutil.which("codex") or "codex"


def codex_version(text: str) -> tuple[int, ...] | None:
  match = re.search(r"(?:codex-cli\s+|/)([0-9]+)\.([0-9]+)\.([0-9]+)", text)
  return tuple(map(int, match.groups())) if match else None


def json_object(value: JsonValue) -> JsonObject:
  return value if isinstance(value, dict) else {}


class AppServerDisconnected(RuntimeError):
  """The child exited or the stdio transport became unreadable."""


class AppServerError(RuntimeError):
  """A structured RPC error from Codex."""

  def __init__(self, method: str, error: JsonObject):
    self.code = error.get("code")
    self.message = str(error.get("message") or "Unknown RPC error")
    hint = f" {_UPGRADE}" if self.code == -32601 else ""
    super().__init__(f"{method}: {self.message}{hint}")


class AppServer:
  def __init__(
    self,
    proc: asyncio.subprocess.Process,
    observe: Callable[[str, JsonObject], None] | None,
  ):
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    self._proc = proc
    self._stdin = proc.stdin
    self._stdout = proc.stdout
    self._stderr = proc.stderr
    self._observe = observe
    self._request_id = 0
    self._pending: dict[int, asyncio.Future[JsonObject | AppServerDisconnected]] = {}
    self._events: asyncio.Queue[tuple[str, JsonObject] | AppServerDisconnected] = asyncio.Queue()
    self._failure: AppServerDisconnected | None = None
    self._close_lock = asyncio.Lock()
    self._closed = False
    self.stderr: deque[str] = deque(maxlen=20)
    self._reader = asyncio.create_task(self._read())
    self._stderr_reader = asyncio.create_task(self._read_stderr())

  @classmethod
  async def launch(
    cls,
    *,
    cwd: str,
    env: dict[str, str],
    observe: Callable[[str, JsonObject], None] | None = None,
    ephemeral_auth: bool = False,
  ) -> AppServer:
    args = [codex_cli_executable(), "app-server", "--listen", "stdio://"]
    if ephemeral_auth:
      args.extend(["--config", 'cli_auth_credentials_store="ephemeral"'])
    proc = await asyncio.create_subprocess_exec(
      *args,
      cwd=cwd or None, env=env, stdin=asyncio.subprocess.PIPE,
      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
      limit=_PIPE_LIMIT,
    )
    return cls(proc, observe)

  async def initialize(self, *, timeout: float = _REQUEST_TIMEOUT) -> JsonObject:
    result = await self.request("initialize", {
      "clientInfo": {"name": "nemo", "version": "1.0.0"},
      "capabilities": {"experimentalApi": True},
    }, timeout=timeout)
    self._write({"method": "initialized"})
    return result

  def set_observer(self, observe: Callable[[str, JsonObject], None] | None) -> None:
    self._observe = observe

  @property
  def connected(self) -> bool:
    return self._failure is None and not self._stdin.is_closing()

  def _write(self, frame: JsonObject) -> None:
    if not self.connected:
      raise self._failure or AppServerDisconnected("Codex App Server stdin is closed")
    self._stdin.write(json.dumps(frame, ensure_ascii=False).encode() + b"\n")

  async def request(
    self, method: str, params: JsonObject, *, timeout: float = _REQUEST_TIMEOUT,
  ) -> JsonObject:
    self._request_id += 1
    request_id = self._request_id
    future = asyncio.get_running_loop().create_future()
    self._pending[request_id] = future
    try:
      self._write({"id": request_id, "method": method, "params": params})
      async with asyncio.timeout(timeout):
        await self._stdin.drain()
        reply = await future
    except TimeoutError as exc:
      raise TimeoutError(f"Codex App Server timed out during {method}") from exc
    except OSError as exc:
      raise AppServerDisconnected(f"Codex App Server connection failed during {method}") from exc
    finally:
      self._pending.pop(request_id, None)
    if isinstance(reply, AppServerDisconnected):
      raise reply
    if isinstance(reply.get("error"), dict):
      raise AppServerError(method, json_object(reply.get("error")))
    return json_object(reply.get("result"))

  async def notification(self) -> tuple[str, JsonObject]:
    if self._failure is not None and self._events.empty():
      raise self._failure
    event = await self._events.get()
    if isinstance(event, AppServerDisconnected):
      raise event
    return event

  @property
  def has_notifications(self) -> bool:
    return not self._events.empty()

  def _disconnect(self, message: str) -> None:
    if self._failure is not None:
      return
    self._failure = AppServerDisconnected(message)
    for future in self._pending.values():
      if not future.done():
        future.set_result(self._failure)
    self._events.put_nowait(self._failure)

  async def _read(self) -> None:
    try:
      while line := await self._stdout.readline():
        try:
          frame = json_object(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
          log.warning("Ignoring invalid Codex App Server frame: %s", exc)
          continue
        method = frame.get("method")
        request_id = frame.get("id")
        if isinstance(method, str):
          if isinstance(request_id, (int, str)):
            self._answer_server_request(request_id, method)
          else:
            params = json_object(frame.get("params"))
            if method in _TURN_NOTIFICATIONS:
              if self._observe is not None:
                self._observe(method, params)
              self._events.put_nowait((method, params))
        elif type(request_id) is int:
          future = self._pending.get(request_id)
          if future is not None and not future.done():
            future.set_result(frame)
    except (OSError, RuntimeError, ValueError) as exc:
      log.warning("Codex App Server stdout failed: %s", exc)
      self._disconnect(f"Codex App Server stdout failed: {exc}")
    finally:
      self._disconnect("Codex App Server closed stdout before completing the request")

  def _answer_server_request(self, request_id: int | str, method: str) -> None:
    # Approval policy is "never". Decline unsolicited prompts without pausing
    # the stdout reader or forwarding untrusted requests to the host.
    if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
      reply = {"id": request_id, "result": {"decision": "decline"}}
    else:
      log.info("Declining unsupported Codex App Server request %s", method)
      reply = {"id": request_id, "error": {"code": -32601, "message": "Unsupported by Nemo"}}
    if self.connected:
      self._write(reply)

  async def _read_stderr(self) -> None:
    try:
      while line := await self._stderr.readline():
        message = line.decode(errors="replace").rstrip()
        self.stderr.append(message)
        log.info("[codex] %s", message)
    except (OSError, ValueError) as exc:
      log.debug("Codex App Server stderr closed: %s", exc)

  async def close(self) -> None:
    async with self._close_lock:
      if self._closed:
        return
      self._stdin.close()
      self._disconnect("Codex App Server was closed")
      try:
        try:
          await asyncio.wait_for(self._proc.wait(), 2)
        except TimeoutError:
          try:
            self._proc.kill()
          except ProcessLookupError:
            pass
          await self._proc.wait()
      finally:
        self._reader.cancel()
        self._stderr_reader.cancel()
        await asyncio.gather(self._reader, self._stderr_reader, return_exceptions=True)
      self._closed = True
