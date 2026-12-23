"""Concrete CodingAgent implementation backed by the Antigravity CLI (``agy``).

Antigravity's headless mode is unusually close to what the daemon needs:
``agy -p "<prompt>" --output-format stream-json`` emits one NDJSON object per
line while the turn runs, and ``--conversation <id>`` resumes the previous
conversation. There is no SDK and no sidecar — the CLI is the runtime, so this
adapter spawns it per turn exactly like the Codex adapter spawns its App Server.

Wire shapes (from the Antigravity CLI reference):

  {"event": "init", "init": {"cwd", "tools", "permission_mode", ...}}
  {"event": "step_update", "step_update": {
      "conversation_id", "step_index", "state": "ACTIVE" | "DONE",
      "step_type": "user_input" | "agent_response" | "tool" | "checkpoint",
      "tool_name", "text_delta", "usage", ...}}
  {"event": "result", "result": {
      "conversation_id", "status", "response", "error", "usage", ...}}

``step_update`` is streaming: ``agent_response`` steps carry ``text_delta``
fragments in ACTIVE and are flushed as one AnswerEvent on DONE. ``result`` is
authoritative for the final answer, so if no response step produced text the
``response`` field is used — a turn never ends with an empty Done body when
the CLI actually answered.

Authentication has two paths. The CLI's default provider reuses the
credentials cached by an interactive ``agy`` login — a daemon cannot complete
that browser flow, so the adapter watches stderr for the login prompt and
fails fast with instructions instead of waiting out the CLI's 60s timeout.
The headless alternative is the ``gemini`` provider: ``--settings
'{"modelProvider":"gemini"}'`` plus ``GEMINI_API_KEY`` talks straight to the
Gemini API with no OAuth at all (verified against agy 1.5.25). A present
``GEMINI_API_KEY`` selects it automatically; ``NEMO_ANTIGRAVITY_PROVIDER=oauth``
forces the cached login instead. ``set_endpoint`` remains a no-op — there is
no base URL / API key to inject through nemo's preset machinery, and silently
pretending otherwise would mislead a preset config.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from asyncio.subprocess import Process
from dataclasses import dataclass, field
from typing import Callable

from .cards import CARD_RENDERING_HINT
from .coding_agent import CodingAgent, EffortOptions, EndpointConfig
from .turn import (
  AnswerEvent,
  DoneEvent,
  ErrorEvent,
  ProgressEvent,
  TurnEvent,
  canonical_usage,
)
from .types import JsonObject

log = logging.getLogger(__name__)

# Antigravity's --effort accepts one extra tier (xhigh) over the shared knob.
_AGY_EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})

# Statuses that mean "the turn completed normally". Anything outside this set
# is only treated as a failure when it also carries a failure marker, because
# Antigravity may add new success spellings without warning.
_AGY_SUCCESS_STATUSES = frozenset(
  {"", "success", "succeeded", "completed", "complete", "ok", "done"})
_AGY_FAILURE_MARKERS = ("error", "fail", "cancel", "abort", "timeout")

# stderr is verbose (language-server INFO lines), so keep only the tail.
_AGY_STDERR_TAIL_LINES = 20

# Headless mode says plainly when cached credentials are missing. Turning that
# into an actionable message saves the user from guessing.
_AGY_SIGN_IN_MARKERS = (
  "please sign in",
  "authentication required",
  "authentication failed",
  "not authenticated",
  "paste the authorization code",
  "sign in",
)

# `agy models` needs a signed-in CLI and a network round trip, so the catalog
# is cached briefly — /model and is_model_compatible call it on every pick.
# Provider selection. The CLI's default provider authenticates with a cached
# interactive Google login; `modelProvider: "gemini"` instead talks to the
# Gemini API using GEMINI_API_KEY, which is fully headless. Verified against
# agy 1.5.25: with that setting a bare GEMINI_API_KEY is used and a bad key
# fails with `API_KEY_INVALID` instead of opening the OAuth prompt.
_PROVIDER_ENV = "NEMO_ANTIGRAVITY_PROVIDER"

_AGY_CATALOG_TTL_SECONDS = 60.0
_catalog_cache: tuple[float, tuple[str, ...], str] = (0.0, (), "")
_catalog_cache_lock = threading.Lock()

# A model id starts lowercase and is not a sentence. The digit/prefix check
# rejects table headers ("model", "available") and prose lines.
_AGY_MODEL_ID = re.compile(r"^[a-z][a-z0-9._:/-]*$")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _resolve_agy_path() -> str:
  """Locate the ``agy`` binary.

  The daemon's PATH does not always include ``~/.local/bin`` (the same trap
  that made ``nemo-vision`` invisible), so ``shutil.which`` is only the first
  candidate — known install locations are checked explicitly.
  """
  override = os.environ.get("NEMO_AGY_PATH", "").strip()
  candidates = [
    override,
    shutil.which("agy") or "",
    os.path.expanduser("~/.local/bin/agy"),
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
  ]
  for candidate in candidates:
    if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
      return candidate
  return ""


def _model_provider() -> str:
  """Which Antigravity provider to run with.

  ``NEMO_ANTIGRAVITY_PROVIDER`` wins when set (use ``oauth``/``default`` to
  force the CLI's cached login). Otherwise a present ``GEMINI_API_KEY``
  selects the headless ``gemini`` provider, because the alternative is a
  browser login that a daemon cannot perform.
  """
  override = os.environ.get(_PROVIDER_ENV, "").strip().lower()
  if override:
    return "" if override in ("default", "oauth") else override
  return "gemini" if os.environ.get("GEMINI_API_KEY", "").strip() else ""


def _provider_settings_args() -> list[str]:
  """``--settings`` for the selected non-default provider, else nothing."""
  provider = _model_provider()
  if not provider:
    return []
  return ["--settings", json.dumps({"modelProvider": provider})]


def _short(text: str, limit: int) -> str:
  """Truncate ``text`` to ``limit`` chars with an ellipsis when oversized."""
  if len(text) <= limit:
    return text
  return text[: limit - 3] + "..."


def _int_field(raw: JsonObject, key: str) -> int:
  value = raw.get(key)
  if isinstance(value, bool):
    return 0
  if isinstance(value, (int, float)):
    return max(0, int(value))
  return 0


def _normalize_usage(raw: JsonObject) -> JsonObject:
  """Map Antigravity usage onto the shared per-turn schema.

  The CLI reports ``input_tokens``, ``output_tokens``, ``cache_read_tokens``,
  ``thinking_tokens`` and ``total_tokens``. Whether ``input_tokens`` already
  includes the cached read is not documented, so the reported total decides:
  a total at least as large as input+output+cache means the cache counter is
  separate (our default when no total is present, since separate fields
  strongly imply separate counts). ``thinking_tokens`` is assumed to be part
  of output — the other adapters do not carry a separate thinking bucket.
  """
  input_tokens = _int_field(raw, "input_tokens")
  output_tokens = _int_field(raw, "output_tokens")
  cache_read = _int_field(raw, "cache_read_tokens")
  total = _int_field(raw, "total_tokens")

  if cache_read and total and total < input_tokens + output_tokens + cache_read:
    if total >= input_tokens + output_tokens:
      # Input already folded the cached read in.
      new_input = max(0, input_tokens - cache_read)
    else:
      log.warning(
        "antigravity usage is inconsistent (total=%d < input=%d + output=%d); "
        "reporting raw input_tokens as new input",
        total, input_tokens, output_tokens)
      new_input = input_tokens
  else:
    new_input = input_tokens

  return canonical_usage(
    input_tokens=new_input,
    cache_read=cache_read,
    cache_creation=0,  # Antigravity has no cache-creation counter
    output_tokens=output_tokens,
  )


def _parse_model_list(output: str) -> tuple[str, ...]:
  """Extract model ids from ``agy models`` output.

  The command has no JSON mode, so this is deliberately tolerant: strip ANSI
  and box-drawing noise, take the first token of each line, and keep only
  things that look like a model id. Unrecognised output yields () and the
  caller reports "unreadable" rather than inventing names.
  """
  found: list[str] = []
  for raw_line in output.splitlines():
    line = _ANSI_ESCAPE.sub("", raw_line).strip()
    line = line.lstrip("│|•*+-—– \t").strip()
    if not line:
      continue
    token = line.split()[0].rstrip(",;:")
    if not _AGY_MODEL_ID.match(token):
      continue
    if not any(ch.isdigit() for ch in token) and not token.startswith(
      ("gemini", "gemma", "claude", "gpt", "qwen")):
      continue
    found.append(token)
  return tuple(dict.fromkeys(found))


def query_model_catalog_data(
  *, force: bool = False,
) -> tuple[tuple[str, ...], str]:
  """Return (model ids, note) from ``agy models``.

  Cached for ``_AGY_CATALOG_TTL_SECONDS``. Failures are reported in the note
  (never as a fabricated model list); an empty tuple means "could not verify".
  """
  global _catalog_cache
  base_note = (
    "Antigravity models come from the CLI's signed-in account; "
    "`agy models` lists the live set."
  )
  now = time.monotonic()
  with _catalog_cache_lock:
    cached_at, cached_models, cached_note = _catalog_cache
    if not force and now - cached_at < _AGY_CATALOG_TTL_SECONDS:
      return cached_models, cached_note

  path = _resolve_agy_path()
  if not path:
    result: tuple[tuple[str, ...], str] = (
      (), f"{base_note} The `agy` CLI was not found.")
  else:
    try:
      completed = subprocess.run(
        [path, *_provider_settings_args(), "models"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
      )
    except (OSError, subprocess.TimeoutExpired) as exc:
      result = ((), f"{base_note} Live query failed ({exc}).")
    else:
      if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        tail = detail[-1] if detail else ""
        result = (
          (),
          f"{base_note} Live query failed: {tail}" if tail else
          f"{base_note} Live query failed.",
        )
      else:
        models = _parse_model_list(completed.stdout)
        result = (
          (models, base_note) if models
          else ((), f"{base_note} Could not parse `agy models` output.")
        )

  with _catalog_cache_lock:
    _catalog_cache = (now, result[0], result[1])
  return result


def _sub_object(event: JsonObject, key: str) -> JsonObject:
  """Return ``event[key]`` when it is an object, else the event itself.

  The documented shape nests the payload under the event name, but a flat
  variant costs nothing to accept and avoids an all-empty turn if the CLI
  changes.
  """
  value = event.get(key)
  if isinstance(value, dict):
    return value
  return event


def _event_name(event: JsonObject) -> str:
  for key in ("event", "type"):
    value = event.get(key)
    if isinstance(value, str) and value:
      return value
  return ""


_TOOL_DETAIL_KEYS = (
  "commandline", "command", "filepath", "file_path", "path",
  "query", "url", "pattern", "description", "question", "prompt",
)


def _tool_detail(info: JsonObject) -> str:
  """Return the most informative argument string from a ``tool_info``.

  The real ``step_update`` nests arguments under ``parameters`` with
  CamelCase names (``{"name": "run_command", "parameters":
  {"CommandLine": "echo hi"}}``), while older/flat variants put them at
  the top level. Look through both, case-insensitively. The top-level
  ``name`` is deliberately not consulted — it just repeats ``tool_name``
  and used to render the useless summary ``run_command: run_command``.
  """
  parameters = info.get("parameters")
  sources = [parameters, info] if isinstance(parameters, dict) else [info]
  for source in sources:
    lowered = {str(key).lower(): value for key, value in source.items()}
    for key in _TOOL_DETAIL_KEYS:
      value = lowered.get(key)
      if isinstance(value, str) and value.strip():
        return value
  return ""


def _tool_summary(payload: JsonObject) -> str:
  name = str(payload.get("tool_name") or "tool")
  info = payload.get("tool_info")
  if not isinstance(info, dict):
    return name
  detail = _tool_detail(info)
  if not detail:
    return name
  return f"{name}: {_short(' '.join(detail.split()), 60)}"


def _result_failure(payload: JsonObject) -> str:
  """Return a failure message for a ``result`` payload, or "" on success."""
  error = payload.get("error")
  if isinstance(error, str) and error.strip():
    return error.strip()
  if isinstance(error, dict) and error:
    return json.dumps(error)[:500]
  status = str(payload.get("status") or "").strip().lower()
  if status and status not in _AGY_SUCCESS_STATUSES and any(
    marker in status for marker in _AGY_FAILURE_MARKERS
  ):
    return f"Antigravity turn ended with status `{status}`"
  return ""


_AGY_ERROR_PREFIX = "AGY_ERROR: "


def _extract_agy_error(tail: list[str]) -> str:
  """Pull the concise ``short_error`` out of agy's structured stderr line."""
  for line in reversed(tail):
    if not line.startswith(_AGY_ERROR_PREFIX):
      continue
    try:
      parsed = json.loads(line[len(_AGY_ERROR_PREFIX):])
    except json.JSONDecodeError:
      continue
    if isinstance(parsed, dict):
      short = parsed.get("short_error")
      if isinstance(short, str) and short.strip():
        return _tidy_agy_error(short.strip())
  return ""


def _tidy_agy_error(message: str) -> str:
  """Reduce agy's executor wrapper to the actionable part.

  It nests the real error as ``… Error 400, Message: <reason>, Status: …``
  followed by a protobuf Details dump; the card only needs ``<reason>``.
  """
  if "Message:" in message:
    return message.split("Message:", 1)[1].split(", Status:", 1)[0].strip()
  if "Details:" in message:
    return message.split("Details:", 1)[0].rstrip(" ,")
  return message


def _with_api_key_hint(message: str) -> str:
  lower = message.lower()
  if "api key" not in lower:
    return message
  if "not valid" not in lower and "invalid" not in lower:
    return message
  return (
    f"{message}\n\n"
    "The `gemini` provider is using GEMINI_API_KEY, but the API rejected it. "
    "Check the key (Google AI Studio) and confirm the daemon environment "
    "exports it; `NEMO_ANTIGRAVITY_PROVIDER=oauth` switches back to the "
    "cached interactive login."
  )


def _with_sign_in_hint(message: str) -> str:
  """Append the one-off login instructions when the CLI rejected the creds."""
  lower = message.lower()
  if not any(marker in lower for marker in _AGY_SIGN_IN_MARKERS):
    return message
  return (
    f"{message}\n\n"
    "Antigravity's headless mode uses cached credentials. Run `agy` once in "
    "a terminal and finish the Google sign-in, then retry — the daemon does "
    "not need a restart."
  )


@dataclass
class _TurnState:
  """Mutable bookkeeping for one streamed turn."""

  conversation_id: str = ""
  # step_index -> text fragments from ACTIVE step_update events
  text_buffers: dict[int, list[str]] = field(default_factory=dict)
  answer_text: str = ""
  last_usage: JsonObject = field(default_factory=dict)
  failure: str = ""
  progress_started: bool = False
  # `result` is the last event of a print-mode turn. The CLI does not
  # always exit right after it (a signed-out run prints the result, then
  # blocks for up to 60s waiting for interactive auth), so the reader must
  # stop on this event instead of waiting for EOF.
  saw_result: bool = False


class AntigravityCodingAgent(CodingAgent):
  """CodingAgent adapter for the Antigravity CLI (``agy``)."""

  def __init__(
    self,
    credentials: dict[str, str],
    chat_id: str,
    db: object,
    channel: object,
    permission_mode: str = "bypassPermissions",
    system_prompt: str = "",
    endpoint: EndpointConfig | None = None,
  ):
    del credentials, chat_id, db, channel
    self._permission_mode = permission_mode
    self._system_prompt = system_prompt
    self._system_prompt_pending = bool(system_prompt)
    if endpoint and (endpoint.base_url or endpoint.api_key):
      log.info(
        "antigravity ignores the supplied endpoint override (base_url=%s, "
        "key=%s) — the CLI uses its own signed-in credentials",
        bool(endpoint.base_url), bool(endpoint.api_key))
    self._endpoint = EndpointConfig()
    self._project_dir = ""
    self._model = ""
    self._session_id = ""
    self._effort = ""
    self._agy_path = ""
    self._proc: Process | None = None
    self._interrupted = False
    # Set when stderr shows the interactive login prompt. A signed-out CLI
    # waits up to 60s for auth before emitting its `result`, so this is the
    # only fast signal that the turn cannot succeed.
    self._auth_prompt_seen = False

  def effort_endpoint(self) -> str:
    return _model_provider() or "oauth"

  def _query_model_setting(self, project_dir: str, model: str, command: str) -> dict:
    path = _resolve_agy_path()
    if not path:
      return {}
    args = [path, *_provider_settings_args()]
    if model and model != "default":
      args.extend(["--model", model])
    args.extend(["-p", command, "--output-format", "json"])
    try:
      result = subprocess.run(args, capture_output=True, text=True, check=True,
                              timeout=12, cwd=project_dir or None)
      data = json.loads(result.stdout)["command"]["data"]
      return data if isinstance(data, dict) else {}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
      return {}

  def resolve_model(self, project_dir: str, model: str) -> str:
    if model != "default":
      return model
    resolved = self._query_model_setting(project_dir, model, "/model").get("id")
    return resolved if isinstance(resolved, str) and resolved else model

  def effort_options(self, project_dir: str, model: str) -> EffortOptions:
    data = self._query_model_setting(project_dir, model, "/effort")
    current = data.get("current")
    current = current if isinstance(current, str) else ""
    if data.get("adjustable") is False:
      return EffortOptions((), current)
    levels = data.get("available")
    if not isinstance(levels, list):
      return EffortOptions(current=current)
    return EffortOptions(tuple(level for level in levels
                              if isinstance(level, str) and level in _AGY_EFFORT_LEVELS), current)

  def set_effort(self, effort: str) -> None:
    self._effort = effort if effort in _AGY_EFFORT_LEVELS else ""

  def set_endpoint(self, endpoint: EndpointConfig) -> None:
    # Antigravity authenticates with its own cached Google credentials;
    # there is no base URL / API key to inject. Clearing is the honest
    # behaviour: a preset switch must not make this adapter claim it will
    # route somewhere it cannot.
    if endpoint.base_url or endpoint.api_key:
      log.info(
        "antigravity ignores endpoint override (base_url=%s, key=%s) — "
        "the CLI uses its own signed-in credentials",
        bool(endpoint.base_url), bool(endpoint.api_key))
    self._endpoint = EndpointConfig()

  async def start(self, project_dir: str, model: str, resume: str = "") -> None:
    self._ensure_runtime()
    self._project_dir = project_dir
    self._model = model
    self._session_id = resume

  async def reset(self, project_dir: str, model: str, resume: str = "") -> None:
    await self.interrupt()
    self._project_dir = project_dir
    self._model = model
    self._session_id = resume

  async def run_turn(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    self._ensure_runtime()
    self._interrupted = False
    self._auth_prompt_seen = False
    args = self._build_command(prompt)
    log.info(
      "antigravity start model=%s effort=%s resume=%s",
      self._model or "default", self._effort or "-", bool(self._session_id))

    proc = await asyncio.create_subprocess_exec(
      *args,
      stdin=asyncio.subprocess.DEVNULL,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
      cwd=self._project_dir or None,
      env=self._build_env(),
      # A single JSON line can carry a long reasoning/text block; match the
      # 16 MB cap the Claude SDK uses so readline() cannot die on a big event.
      limit=16 * 1024 * 1024,
      # Kill the whole process group on interrupt: agy starts a language
      # server child, and terminating only the parent would orphan it.
      start_new_session=True,
    )
    self._proc = proc

    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_tail: list[str] = []
    stderr_task = asyncio.create_task(self._log_stderr(proc.stderr, stderr_tail))
    state = _TurnState()

    try:
      while True:
        raw = await proc.stdout.readline()
        if not raw:
          break
        line = raw.decode(errors="replace").strip()
        if not line:
          continue
        event = self._parse_event(line)
        if event is None:
          continue
        for turn_event in self._consume_event(event, state):
          await self._emit_event(on_event, turn_event)
        if state.saw_result:
          break

      # The result is terminal: a signed-out CLI emits it immediately and
      # then blocks on interactive auth for up to 60s. Kill the process
      # group rather than waiting for EOF. A normal turn is already exiting
      # here, so this only cuts short the linger.
      if state.saw_result and proc.returncode is None:
        await self._stop_process(proc)

      rc = await self._await_exit(proc)
      try:
        await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.2)
      except (asyncio.TimeoutError, asyncio.CancelledError):
        pass

      if not state.failure and self._auth_prompt_seen:
        state.failure = (
          "Antigravity CLI requires sign-in (authentication required).")
      # A result event is authoritative: the non-zero rc below may simply be
      # the SIGTERM we sent after it, so never turn that into a failure.
      if (not state.failure and not state.saw_result
          and rc != 0 and not self._interrupted):
        detail = (
          _extract_agy_error(stderr_tail)
          or "\n".join(stderr_tail).strip()
          or f"Antigravity CLI exited with status {rc}")
        state.failure = detail

      if state.failure:
        message = _with_api_key_hint(_with_sign_in_hint(state.failure))
        await self._emit_event(on_event, ErrorEvent(message=message))
        raise RuntimeError(message)

      usage = (
        _normalize_usage(state.last_usage)
        if state.last_usage else canonical_usage(
          input_tokens=0, cache_read=0, cache_creation=0, output_tokens=0)
      )
      await self._emit_event(
        on_event,
        DoneEvent(cost=0.0, usage=usage, session_id=self._session_id),
      )
      return 0.0, usage
    finally:
      stderr_task.cancel()
      try:
        await stderr_task
      except asyncio.CancelledError:
        pass  # cleanup on task cancel
      self._proc = None

  async def interrupt(self) -> None:
    proc = self._proc
    if proc is None or proc.returncode is not None:
      return
    self._interrupted = True
    self._signal_group(proc, signal.SIGTERM)
    try:
      await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
      self._signal_group(proc, signal.SIGKILL)
      await proc.wait()

  async def stop(self) -> None:
    await self.interrupt()

  async def _stop_process(self, proc: Process, timeout: float = 5.0) -> None:
    """Terminate a lingering CLI after its terminal result event.

    Deliberately does NOT set ``_interrupted``: the turn already produced a
    result, so this is cleanup, not a user stop.
    """
    self._signal_group(proc, signal.SIGTERM)
    try:
      await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
      self._signal_group(proc, signal.SIGKILL)
      await proc.wait()

  async def _await_exit(self, proc: Process, timeout: float = 5.0) -> int:
    """Reap the process, escalating to SIGKILL rather than waiting forever."""
    try:
      return await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
      log.warning("antigravity CLI did not exit after SIGTERM; sending SIGKILL")
      self._signal_group(proc, signal.SIGKILL)
      return await proc.wait()

  def _consume_event(
    self,
    event: JsonObject,
    state: _TurnState,
  ) -> list[TurnEvent]:
    """Translate one CLI event into zero or more nemo TurnEvents."""
    name = _event_name(event)
    if name == "init":
      payload = _sub_object(event, "init")
      conversation_id = payload.get("conversation_id")
      if isinstance(conversation_id, str) and conversation_id:
        self._session_id = conversation_id
        state.conversation_id = conversation_id
      return []

    if name == "step_update":
      payload = _sub_object(event, "step_update")
      return self._consume_step(payload, state)

    if name == "result":
      payload = _sub_object(event, "result")
      return self._consume_result(payload, state)

    # Unknown event kinds (heartbeats, telemetry) are ignored on purpose:
    # nothing user-visible can be rendered from them.
    return []

  def _consume_step(
    self,
    payload: JsonObject,
    state: _TurnState,
  ) -> list[TurnEvent]:
    conversation_id = payload.get("conversation_id")
    if isinstance(conversation_id, str) and conversation_id:
      self._session_id = conversation_id
      state.conversation_id = conversation_id

    usage = payload.get("usage")
    if isinstance(usage, dict) and usage:
      state.last_usage = usage

    raw_index = payload.get("step_index")
    index = raw_index if isinstance(raw_index, int) else 0
    step_type = str(payload.get("step_type") or "")
    state_name = str(payload.get("state") or "").upper()
    delta = payload.get("text_delta")
    text_delta = delta if isinstance(delta, str) else ""

    if state_name != "DONE":
      if text_delta:
        state.text_buffers.setdefault(index, []).append(text_delta)
      return []

    buffered = "".join(state.text_buffers.pop(index, []))
    text = buffered + text_delta

    if step_type == "agent_response":
      if not text:
        return []
      state.answer_text = text
      return [AnswerEvent(text=text)]

    if step_type == "tool":
      first = not state.progress_started
      state.progress_started = True
      return [ProgressEvent(
        kind="tool", summary=_tool_summary(payload), first=first)]

    if step_type in ("user_input", "checkpoint"):
      return []

    # Anything else that produced text is narration/reasoning: keep it in the
    # collapsible timeline instead of promoting it to the answer body.
    if not text:
      return []
    kind = "reasoning" if ("reason" in step_type or "think" in step_type) else "thinking"
    first = not state.progress_started
    state.progress_started = True
    return [ProgressEvent(kind=kind, summary=_short(text, 200), first=first)]

  def _consume_result(
    self,
    payload: JsonObject,
    state: _TurnState,
  ) -> list[TurnEvent]:
    state.saw_result = True
    conversation_id = payload.get("conversation_id")
    if isinstance(conversation_id, str) and conversation_id:
      self._session_id = conversation_id
      state.conversation_id = conversation_id

    usage = payload.get("usage")
    if isinstance(usage, dict) and usage:
      state.last_usage = usage

    failure = _result_failure(payload)
    if failure:
      state.failure = failure
      return []

    events: list[TurnEvent] = []
    response = payload.get("response")
    # The result is authoritative: if streaming produced no answer step (or
    # the model answered in a step type we do not recognise), surface the
    # final response so the Done card is never blank.
    if isinstance(response, str) and response.strip() and not state.answer_text:
      state.answer_text = response
      events.append(AnswerEvent(text=response))
    return events

  def _prepare_prompt(self, prompt: str) -> str:
    """Inject instructions on the first turn of a conversation.

    agy has no system-prompt flag, so (like the Codex adapter) the card
    rendering hint and configured instructions go in the first prompt.
    On resume, refresh configured instructions once for the new adapter.
    """
    if self._session_id and not self._system_prompt_pending:
      return prompt
    self._system_prompt_pending = False
    instructions = CARD_RENDERING_HINT
    if self._system_prompt:
      instructions = f"{self._system_prompt}\n\n{instructions}"
    return (
      "<system_instructions>\n"
      f"{instructions}\n"
      "</system_instructions>\n\n"
      f"{prompt}"
    )

  def _build_command(self, prompt: str) -> list[str]:
    if self._permission_mode != "bypassPermissions":
      raise RuntimeError(
        "Antigravity currently supports only bypassPermissions mode")
    if not self._agy_path:
      raise RuntimeError("Antigravity CLI not found")

    args = [self._agy_path]
    args.extend(_provider_settings_args())
    if self._model and self._model != "default":
      model = self._model
      if self._effort:
        base, _, suffix = model.rpartition("-")
        if suffix in _AGY_EFFORT_LEVELS:
          model = base
      args.extend(["--model", model])
    if self._effort:
      args.extend(["--effort", self._effort])
    args.extend(["--output-format", "stream-json"])
    args.append("--dangerously-skip-permissions")
    if self._session_id:
      args.extend(["--conversation", self._session_id])
    # Documented invocation: `agy -p "<prompt>" ...`.
    args.extend(["-p", self._prepare_prompt(prompt)])
    return args

  def _build_env(self) -> dict[str, str]:
    # agy needs the user's HOME (cached credentials live under ~/.gemini),
    # locale, proxies and Google auth env, so inherit the daemon environment
    # instead of whitelisting like the Codex adapter.
    env = dict(os.environ)
    env.setdefault("HOME", os.path.expanduser("~"))
    path = env.get("PATH", "/usr/bin:/bin")
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin and local_bin not in path.split(os.pathsep):
      env["PATH"] = f"{local_bin}{os.pathsep}{path}"
    return env

  def _signal_group(self, proc: Process, sig: int) -> None:
    try:
      os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError) as exc:
      log.warning(
        "antigravity process-group signal %s failed (%s); signalling pid",
        sig, exc)
      if sig == signal.SIGTERM:
        proc.terminate()
      else:
        proc.kill()

  async def _log_stderr(
    self,
    stream: asyncio.StreamReader,
    tail: list[str],
  ) -> None:
    while True:
      raw = await stream.readline()
      if not raw:
        return
      line = raw.decode(errors="replace").rstrip()
      if not line:
        continue
      tail.append(line)
      del tail[:-_AGY_STDERR_TAIL_LINES]
      log.info("[antigravity-stderr] %s", line)
      lower = line.lower()
      if not self._auth_prompt_seen and any(
        marker in lower for marker in _AGY_SIGN_IN_MARKERS
      ):
        self._auth_prompt_seen = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
          # The login prompt means the turn cannot succeed; `result` would
          # not arrive for up to 60s, so stop the CLI now.
          log.info("antigravity requested sign-in — terminating the CLI")
          self._signal_group(proc, signal.SIGTERM)

  async def _emit_event(
    self,
    on_event: Callable[[TurnEvent], None],
    event: TurnEvent,
  ) -> None:
    await asyncio.to_thread(on_event, event)

  def _ensure_runtime(self) -> None:
    if not self._agy_path:
      self._agy_path = _resolve_agy_path()
    if not self._agy_path:
      raise RuntimeError(
        "Antigravity CLI (`agy`) not found. Install it and make sure it is "
        "on PATH (or set NEMO_AGY_PATH).")

  def _parse_event(self, line: str) -> JsonObject | None:
    try:
      parsed = json.loads(line)
    except json.JSONDecodeError:
      # agy may emit a non-JSON diagnostic on stdout; stderr already carries
      # the useful log, so keep this at debug level.
      log.debug("antigravity stdout is not JSON: %s", line[:200])
      return None
    if isinstance(parsed, dict):
      return parsed
    return None
