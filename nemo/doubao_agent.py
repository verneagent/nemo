"""Doubao Work's native Agent Client Protocol (ACP) runtime."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .coding_agent import CodingAgent, EffortOptions
from .turn import (
  AnswerDeltaEvent, AnswerEvent, DoneEvent, ProgressEvent, SessionAllocatedEvent, TurnEvent,
)
from .types import JsonObject, JsonValue

log = logging.getLogger(__name__)

INSTALL_HINT = "Install @bytedance/doubao-cli, put doubao on PATH, then run doubao login."
_RPC_TIMEOUT = 40
_STOP_TIMEOUT = 4
_MODES = {
  "default": "default",
  "plan": "plan",
  "bypassPermissions": "bypass_permissions",
}


def doubao_executable() -> str:
  override = os.environ.get("NEMO_DOUBAO_PATH")
  path = shutil.which(os.path.expanduser(override) if override else "doubao")
  return os.path.abspath(path) if path else ""


def _environment() -> dict[str, str]:
  env = os.environ.copy()
  env["DOUBAO_CLI_NO_UPDATE_CHECK"] = "1"
  # ACP has its own login mode in some CLI versions. The daemon needs stdio RPC.
  env.pop("DOUBAO_CLI_ACP_LOGIN", None)
  return env


def _object(value: JsonValue) -> JsonObject:
  return value if isinstance(value, dict) else {}


def _string(value: JsonValue) -> str:
  return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class DoubaoModel:
  id: str
  is_default: bool
  efforts: tuple[str, ...] | None
  default_effort: str


_model_cache: dict[tuple[str, str], tuple[float, tuple[DoubaoModel, ...]]] = {}


def doubao_models(project_dir: str) -> tuple[DoubaoModel, ...]:
  path = doubao_executable()
  if not path:
    return ()
  key = (path, project_dir)
  now = time.monotonic()
  result = _model_cache.get(key)
  if result and now < result[0]:
    return result[1]
  try:
    output = subprocess.run(
      [path, "model", "list", "--json"], cwd=project_dir or None, env=_environment(),
      stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=12,
    )
    rows = _object(_object(json.loads(output.stdout)).get("result")).get("models")
  except (OSError, subprocess.SubprocessError, ValueError) as exc:
    log.info("Doubao model discovery failed (%s)", type(exc).__name__)
    return ()
  if not isinstance(rows, list):
    return ()
  models = []
  for row in rows:
    data = _object(row)
    model_id = _string(data.get("id"))
    if not model_id:
      continue
    efforts = data.get("efforts")
    models.append(DoubaoModel(
      model_id, data.get("is_default") is True,
      tuple(level for level in efforts if isinstance(level, str))
      if isinstance(efforts, list) else None,
      _string(data.get("default_effort")),
    ))
  catalog = tuple(models)
  if catalog:
    _model_cache[key] = (time.monotonic() + 60, catalog)
  return catalog


class _AcpError(RuntimeError):
  def __init__(self, method: str, error: JsonObject):
    self.code = error.get("code")
    message = _string(error.get("message")) or "Unknown RPC error"
    if "authentication required" in message.lower():
      message = "Run `doubao login` on the Nemo host, then try again."
    super().__init__(f"Doubao {method}: {message[:500]}")


class _AcpConnection:
  """One ordered request stream with out-of-band cancellation on the same pipe."""

  def __init__(self, process: asyncio.subprocess.Process):
    assert process.stdin is not None and process.stdout is not None
    self.process = process
    self.stdin = process.stdin
    self.stdout = process.stdout
    self._request_id = 0

  async def send(self, message: JsonObject) -> None:
    self.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode() + b"\n")
    await self.stdin.drain()

  async def request(
    self, method: str, params: JsonObject, *,
    on_update: Callable[[JsonObject], None] | None = None,
    timeout: float | None = _RPC_TIMEOUT,
  ) -> JsonObject:
    self._request_id += 1
    request_id = self._request_id
    async with asyncio.timeout(timeout):
      await self.send({"id": request_id, "method": method, "params": params})
      while line := await self.stdout.readline():
        try:
          frame = _object(json.loads(line))
        except (UnicodeError, ValueError) as exc:
          log.warning("Ignored invalid Doubao ACP frame (%s)", type(exc).__name__)
          continue
        notification = frame.get("method")
        response_id = frame.get("id")
        if isinstance(notification, str):
          if isinstance(response_id, (int, str)):
            await self._answer_agent_request(response_id, notification)
          elif notification == "session/update" and on_update is not None:
            on_update(_object(frame.get("params")))
        elif response_id == request_id:
          error = frame.get("error")
          if isinstance(error, dict):
            raise _AcpError(method, error)
          return _object(frame.get("result"))
    raise RuntimeError(f"Doubao CLI exited during {method}. Check that ACP is supported. {INSTALL_HINT}")

  async def _answer_agent_request(self, request_id: int | str, method: str) -> None:
    if method == "session/request_permission":
      await self.send({"id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
    else:
      await self.send({"id": request_id, "error": {"code": -32601, "message": "Unsupported client method"}})

  async def close(self) -> None:
    if self.process.returncode is None:
      self._signal(signal.SIGTERM)
      try:
        await asyncio.wait_for(self.process.wait(), _STOP_TIMEOUT)
      except TimeoutError:
        log.warning("Doubao ACP process did not exit after SIGTERM")
        self._signal(signal.SIGKILL)
        await self.process.wait()
    self.stdin.close()

  def _signal(self, sig: signal.Signals) -> None:
    try:
      os.killpg(self.process.pid, sig)
    except ProcessLookupError:
      log.debug("Doubao ACP process group already exited")


@dataclass
class _TurnOutput:
  session_id: str
  on_event: Callable[[TurnEvent], None]
  answer: list[str] = field(default_factory=list)
  thought: bool = False
  tools: set[str] = field(default_factory=set)
  new_message: bool = True

  async def emit(self, event: TurnEvent) -> None:
    # Cancellation cannot stop a callback already writing to the card. Wait
    # for that write before the daemon finalizes the turn's stopped card.
    delivery = asyncio.create_task(asyncio.to_thread(self.on_event, event))
    try:
      await asyncio.shield(delivery)
    except asyncio.CancelledError:
      while not delivery.done():
        try:
          await asyncio.shield(delivery)
        except asyncio.CancelledError:
          continue
        except Exception:
          break
      if not delivery.cancelled() and (error := delivery.exception()) is not None:
        log.warning("Doubao turn callback failed during cancellation: %s", error)
      raise

  async def update(self, params: JsonObject) -> None:
    if params.get("sessionId") != self.session_id:
      return
    frame = _object(params.get("update"))
    kind = frame.get("sessionUpdate")
    if kind == "agent_message_chunk":
      text = _string(_object(frame.get("content")).get("text"))
      if text:
        self.answer.append(text)
        await self.emit(AnswerDeltaEvent(text, reset=self.new_message))
        self.new_message = False
    elif kind == "agent_thought_chunk" and not self.thought:
      self.thought = True
      await self.emit(ProgressEvent("reasoning", "Thinking"))
    elif kind in ("tool_call", "tool_call_update"):
      tool_id = _string(frame.get("toolCallId"))
      if tool_id and tool_id not in self.tools:
        self.tools.add(tool_id)
        if self.answer:
          await self.emit(AnswerEvent("".join(self.answer)))
          self.answer.clear()
          self.new_message = True
        label = _string(frame.get("title")) or _string(frame.get("kind")) or "Doubao tool"
        await self.emit(ProgressEvent("tool", " ".join(label.split())[:80]))


class DoubaoCodingAgent(CodingAgent):
  """Run local Doubao ACP sessions using the CLI's authenticated account."""

  def __init__(self, *, permission_mode: str = "bypassPermissions", system_prompt: str = ""):
    self._permission_mode = permission_mode
    self._instructions = system_prompt
    self._instructions_pending = bool(system_prompt)
    self._project_dir = ""
    self._model = "default"
    self._effort = ""
    self._effort_changed = False
    self._session_id = ""
    self._session_announced = False
    self._resume_missing = False
    self._connection: _AcpConnection | None = None
    self._settings: JsonObject = {}
    self._turn: asyncio.Task[object] | None = None
    self._prompt_settled: asyncio.Event | None = None
    self._interrupted = False

  def resolve_model(self, project_dir: str, model: str) -> str:
    if model == "default":
      return next((entry.id for entry in doubao_models(project_dir) if entry.is_default), model)
    return model

  def effort_options(self, project_dir: str, model: str) -> EffortOptions:
    for entry in doubao_models(project_dir):
      if entry.id == model or (model == "default" and entry.is_default):
        return EffortOptions(entry.efforts, default=entry.default_effort)
    return EffortOptions()

  def effort_endpoint(self) -> str:
    return "doubao-cli"

  def set_effort(self, effort: str) -> None:
    self._effort_changed = self._effort_changed or effort != self._effort
    self._effort = effort

  async def start(self, project_dir: str, model: str, resume: str = "") -> None:
    if not doubao_executable():
      raise RuntimeError(f"Doubao CLI was not found. {INSTALL_HINT}")
    if self._permission_mode not in _MODES:
      raise RuntimeError(f"Doubao does not support Nemo permission mode {self._permission_mode!r}.")
    self._project_dir = str(Path(project_dir or ".").resolve())
    self._model = model or "default"
    self._session_id = resume
    self._session_announced = bool(resume)
    self._resume_missing = False
    self._instructions_pending = bool(self._instructions)
    # The daemon keeps its current adapter until startup completes. Negotiate
    # ACP and verify account/session access before it confirms the switch.
    try:
      await self._open_session()
    except (Exception, asyncio.CancelledError):
      await self._disconnect()
      raise

  async def reset(self, project_dir: str, model: str, resume: str = "") -> None:
    await self.stop()
    await self.start(project_dir, model, resume)

  async def _disconnect(self) -> None:
    connection, self._connection = self._connection, None
    self._settings = {}
    if connection is not None:
      await connection.close()

  async def _open_session(self) -> _AcpConnection:
    executable = doubao_executable()
    if not executable:
      raise RuntimeError(f"Doubao CLI was not found. {INSTALL_HINT}")
    mode = _MODES[self._permission_mode]
    args = [executable, "acp", "serve", "-C", self._project_dir, "--permission-mode", mode]
    if self._model != "default":
      args.extend(("--model", self._model))
    if self._effort:
      args.extend(("--effort", self._effort))
    process = await asyncio.create_subprocess_exec(
      *args, cwd=self._project_dir, env=_environment(), start_new_session=True,
      stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
    )
    connection = self._connection = _AcpConnection(process)
    handshake = await connection.request("initialize", {
      "protocolVersion": 1,
      "clientInfo": {"name": "nemo", "version": "1.0.0"},
      "clientCapabilities": {},
    })
    if handshake.get("protocolVersion") != 1:
      raise RuntimeError("Doubao CLI did not negotiate ACP v1. Update @bytedance/doubao-cli.")
    params: JsonObject = {"cwd": self._project_dir, "mcpServers": []}
    resumed = bool(self._session_id)
    if resumed:
      try:
        self._settings = await connection.request(
          "session/load", {**params, "sessionId": self._session_id},
        )
      except _AcpError as exc:
        if exc.code != -32002:
          raise
        log.warning("Stored Doubao session was unavailable: %s", exc)
        self._session_id = ""
        resumed = False
        self._resume_missing = True
    if not self._session_id:
      self._settings = await connection.request("session/new", params)
      self._session_id = _string(self._settings.get("sessionId"))
      if not self._session_id:
        raise RuntimeError("Doubao session/new returned no session id")
      self._session_announced = False
      self._instructions_pending = bool(self._instructions)
    current_mode = _string(_object(self._settings.get("modes")).get("currentModeId"))
    if current_mode != mode:
      await connection.request("session/set_mode", {"sessionId": self._session_id, "modeId": mode})
    await self._apply_model(connection, resumed=resumed)
    if resumed or self._effort:
      await self._apply_effort(connection)
    self._effort_changed = False
    return connection

  def _config(self, config_id: str) -> JsonObject:
    options = self._settings.get("configOptions")
    if isinstance(options, list):
      return next((_object(option) for option in options if _object(option).get("id") == config_id), {})
    return {}

  async def _apply_model(self, connection: _AcpConnection, *, resumed: bool) -> None:
    model = self._model
    if model == "default" and resumed:
      model = await asyncio.to_thread(self.resolve_model, self._project_dir, model)
      if model == "default":
        raise RuntimeError("Doubao's default model is unavailable. Try again when the model catalog is available.")
    if model != "default" and model != self._config("model").get("currentValue"):
      await self._set_option(connection, "model", model)

  async def _apply_effort(self, connection: _AcpConnection) -> None:
    effort = self._effort
    config = self._config("effort")
    if not effort and (config or self._effort_changed):
      model = _string(self._config("model").get("currentValue"))
      options = await asyncio.to_thread(self.effort_options, self._project_dir, model or self._model)
      effort = options.default
      if not effort and self._effort_changed and options.levels != ():
        raise RuntimeError("Doubao's default reasoning effort is unavailable. Try again when the model catalog is available.")
    if effort and effort != config.get("currentValue"):
      await self._set_option(connection, "effort", effort)
    self._effort_changed = False

  async def _set_option(self, connection: _AcpConnection, option: str, value: str) -> None:
    updated = await connection.request("session/set_config_option", {
      "sessionId": self._session_id, "configId": option, "value": value,
    })
    self._settings["configOptions"] = updated.get("configOptions")
    if self._config(option).get("currentValue") != value:
      raise RuntimeError(f"Doubao did not apply {option} {value!r}.")

  async def run_turn(
    self, prompt: str, on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    if self._turn is not None:
      raise RuntimeError("A Doubao turn is already active")
    self._turn = asyncio.current_task()
    self._interrupted = False
    try:
      output = _TurnOutput("", on_event)
      await output.emit(ProgressEvent("thinking", "", first=True))
      connection = self._connection
      try:
        if connection is None or connection.process.returncode is not None:
          await self._disconnect()
          connection = await self._open_session()
        if self._effort_changed:
          await self._apply_effort(connection)
      except (Exception, asyncio.CancelledError):
        await self._disconnect()
        raise
      if self._resume_missing:
        await output.emit(ProgressEvent("thinking", "Saved Doubao session unavailable. Starting a new session."))
        self._resume_missing = False
      if not self._session_announced:
        await output.emit(SessionAllocatedEvent(self._session_id))
        self._session_announced = True
      output.session_id = self._session_id
      if self._instructions_pending:
        prompt = f"[System instructions]\n{self._instructions}\n\n[User message]\n{prompt}"
      result = await self._request_prompt(connection, output, prompt)
      self._instructions_pending = False
      reason = result.get("stopReason")
      if self._interrupted:
        await output.emit(DoneEvent(0.0, {}, self._session_id))
        return 0.0, {}
      if reason not in ("end_turn", "max_tokens", "max_turn_requests", "refusal"):
        raise RuntimeError(f"Doubao ended the turn with {reason or 'no stop reason'}.")
      answer = "".join(output.answer)
      if answer.strip():
        await output.emit(AnswerEvent(answer))
      elif not output.tools:
        raise RuntimeError("Doubao returned no answer.")
      await output.emit(DoneEvent(0.0, {}, self._session_id))
      return 0.0, {}
    finally:
      self._prompt_settled = None
      self._turn = None

  async def _request_prompt(
    self, connection: _AcpConnection, output: _TurnOutput, prompt: str,
  ) -> JsonObject:
    updates: asyncio.Queue[JsonObject | None] = asyncio.Queue()
    settled = self._prompt_settled = asyncio.Event()

    async def render_updates() -> None:
      while (update := await updates.get()) is not None:
        if not self._interrupted:
          await output.update(update)

    renderer = asyncio.create_task(render_updates())
    try:
      try:
        return await connection.request("session/prompt", {
          "sessionId": output.session_id, "prompt": [{"type": "text", "text": prompt}],
        }, on_update=updates.put_nowait, timeout=None)
      finally:
        # A slow card write must never hide the provider's terminal response
        # from interrupt().
        settled.set()
    except (Exception, asyncio.CancelledError):
      # A failed request can leave unread frames. Reconnect using the saved
      # session ID without replaying a submitted prompt.
      self._interrupted = True
      await self._disconnect()
      raise
    finally:
      # Settle card writes before the daemon finalizes the turn.
      updates.put_nowait(None)
      await renderer

  async def interrupt(self) -> None:
    task, connection, settled = self._turn, self._connection, self._prompt_settled
    if task is None or task.done() or self._interrupted:
      return
    self._interrupted = True
    if settled is None or connection is None:
      task.cancel()
      return
    if settled.is_set():
      return
    try:
      async with asyncio.timeout(_STOP_TIMEOUT):
        await connection.send({"method": "session/cancel", "params": {"sessionId": self._session_id}})
        await settled.wait()
        return
    except (OSError, TimeoutError) as exc:
      log.warning("Doubao cancellation was not acknowledged: %s", exc)
    if not task.done():
      task.cancel()

  async def stop(self) -> None:
    task = self._turn
    await self.interrupt()
    if task is not None:
      await asyncio.wait({task})
    await self._disconnect()
