"""Concrete CodingAgent implementation backed by the Codex CLI JSON stream."""

from __future__ import annotations

import asyncio
import datetime
import glob
import json
import logging
import os
import time
import uuid
from pathlib import Path
import shutil
from asyncio.subprocess import Process
from collections.abc import Iterator
from typing import BinaryIO, Callable

from .channel import Channel
from .cards import CARD_RENDERING_HINT
from .coding_agent import CodingAgent, EffortOptions, EndpointConfig, ForkWorkspaceSpec
from .db import Database
from .turn import (
  AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent, TurnEvent, canonical_usage,
)
from .types import JsonObject

log = logging.getLogger(__name__)

# Sidecar lives inside the nemo package so it's shipped via package-data in
# the wheel. Keep the source files (package.json, run_turn.mjs,
# package-lock.json); node_modules/ is installed on first use, not packaged.
_SIDE_CAR_DIR = Path(__file__).resolve().parent / "codex_sidecar"
_SIDE_CAR_SCRIPT = _SIDE_CAR_DIR / "run_turn.mjs"
_SIDE_CAR_PACKAGE = _SIDE_CAR_DIR / "package.json"
_SIDE_CAR_NODE_MODULES = _SIDE_CAR_DIR / "node_modules"

def codex_cli_executable() -> str:
  sdk_cli = _SIDE_CAR_NODE_MODULES / ".bin" / "codex"
  return str(sdk_cli) if sdk_cli.is_file() else "codex"


# Valid values for Codex SDK's ThreadOptions.modelReasoningEffort.
_CODEX_EFFORT_LEVELS = frozenset({
  "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
})

# Codex persists each thread as a rollout jsonl under here, keyed by thread id.
_CODEX_SESSIONS = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "sessions"
_CODEX_CONTEXT_WARNING_FRACTION = 0.8
_CODEX_STDERR_TAIL_LINES = 20
_CODEX_MULTI_AGENT_DEPRECATION = "`[features].multi_agent` is deprecated."
_CODEX_BACKEND_RETRY_ATTEMPTS = 3
_CODEX_BACKEND_RETRY_DELAYS = (2.0, 5.0)
_CODEX_COMPACT_FAILURE_MARKERS = (
  "remote compact",
  "responses/compact",
  "pre-sampling compact",
  "failed to run pre-sampling compact",
  "error running remote compact task",
)
_CODEX_BACKEND_FAILURE_MARKERS = (
  "chatgpt.com/backend-api/codex/responses",
  "failed to connect to websocket",
  "tls handshake eof",
  "error sending request for url",
)

# Prepended to a read-only fork's first turn. The Codex sandbox physically
# blocks writes (sandboxMode=read-only), but telling the model up front saves
# it from burning a turn discovering it can't write.
_CODEX_FORK_DIRECTIVE = (
  "FORK MODE — read-only branch. You are a forked side-conversation. "
  "{context} This branch is ephemeral — nothing you do is written back to the "
  "main conversation. The project at {project} is "
  "STRICTLY READ-ONLY: you may read files, grep, and run read-only commands, "
  "but you CANNOT modify any file (an OS sandbox blocks all writes — write "
  "attempts will fail). Investigate and answer; do not attempt edits."
)

# Prepended to a WRITABLE fork's first turn. cwd is the fork's isolated
# snapshot; the project directory stays outside the sandbox's writable roots.
_CODEX_FORK_WRITE_DIRECTIVE = (
  "FORK MODE — writable isolated branch. You are a forked side-conversation. "
  "{context} You MAY edit files, run tests and run builds, but ONLY "
  "inside your workspace at {workspace} ({tracking}). The project at "
  "{project} is STRICTLY READ-ONLY: the sandbox blocks every write there, so "
  "read it for reference but never edit it and never run a mutating git "
  "command against it. Do all work in the workspace and verify it there. "
  "When you finish, report which files you changed and how you verified "
  "them. Do not merge into the project or main branch — the host commits "
  "the workspace when the branch closes."
)

# Prepended to a DEFAULT writable fork's first turn. The branch inherits the
# parent session's settings, so its sandbox is the same as the main chat
# (normally none); the project is read-only to it by instruction.
_CODEX_FORK_INHERIT_DIRECTIVE = (
  "FORK MODE — writable branch inheriting this session's settings. You are a "
  "forked side-conversation. {context} You run with the SAME permissions and "
  "sandbox as the main session, so you may edit files, run tests and run "
  "builds. Do your work in your own checkout at {workspace} ({tracking}). "
  "The project at {project} is the user's LIVE tree — never write it and "
  "never run a mutating git command against it, or you race the main "
  "conversation. When you finish, report which files you changed and how "
  "you verified them. Do not merge into the project or main branch — the "
  "host commits the workspace when the branch closes."
)

# See the Claude adapter's _FORK_CONTEXT_* — a `--fresh` branch has no
# parent transcript, so it must not be told it inherited one.
_CODEX_FORK_CONTEXT_INHERITED = "You branched from the main session's context."
_CODEX_FORK_CONTEXT_FRESH = (
  "You started with NO prior conversation — the task below is all the "
  "context you have, so read the project to orient yourself.")


def _uuid7() -> str:
  """Generate a UUIDv7 (time-ordered) — matches Codex's rollout id format so a
  seeded copy lands in today's date dir and is resolvable by thread id."""
  ms = int(time.time() * 1000)
  b = bytearray(ms.to_bytes(6, "big") + os.urandom(10))
  b[6] = (b[6] & 0x0F) | 0x70  # version 7
  b[8] = (b[8] & 0x3F) | 0x80  # variant
  return str(uuid.UUID(bytes=bytes(b)))


def _find_codex_rollout(thread_id: str) -> str:
  """Locate the rollout jsonl for a Codex thread id (scans the dated dirs)."""
  if not thread_id:
    return ""
  hits = glob.glob(str(_CODEX_SESSIONS / "**" / f"*{thread_id}*.jsonl"),
                   recursive=True)
  return hits[0] if hits else ""


def _find_total_token_usage(obj: object) -> JsonObject | None:
  """Return the nested ``total_token_usage`` dict from a rollout record."""
  if isinstance(obj, dict):
    found = obj.get("total_token_usage")
    if isinstance(found, dict):
      return found
    for value in obj.values():
      hit = _find_total_token_usage(value)
      if hit is not None:
        return hit
  elif isinstance(obj, list):
    for value in obj:
      hit = _find_total_token_usage(value)
      if hit is not None:
        return hit
  return None


def _read_codex_cumulative(thread_id: str) -> dict[str, int]:
  """Seed the per-turn differencing baseline after a resume/restart.

  Codex's ``turn.completed.usage`` is SESSION-CUMULATIVE (it maps to the
  rollout's ``total_token_usage``), so per-turn counts come from differencing
  successive totals on the live ``CodexCodingAgent`` instance. When a fresh
  daemon resumes an existing thread that in-memory baseline is gone — recover
  it from the last ``token_count`` record in the rollout so the first
  post-resume turn isn't reported as the entire session so far. Returns the
  cumulative {input_tokens, cached_input_tokens, output_tokens} or {} when the
  rollout has no token usage yet (fresh thread).
  """
  path = _find_codex_rollout(thread_id)
  if not path:
    return {}
  baseline: dict[str, int] = {}
  try:
    for line in Path(path).read_text().splitlines():
      if "total_token_usage" not in line:
        continue
      try:
        record = json.loads(line)
      except json.JSONDecodeError:
        continue
      total = _find_total_token_usage(record)
      if total is None:
        continue
      baseline = {
        "input_tokens": int(total.get("input_tokens", 0) or 0),
        "cached_input_tokens": int(total.get("cached_input_tokens", 0) or 0),
        "output_tokens": int(total.get("output_tokens", 0) or 0),
      }  # keep the LAST record's totals
  except OSError as e:
    log.warning("codex usage baseline read failed (%s) — baseline reset", e)
    return {}
  return baseline


def _rollout_lines_from_end(rollout: BinaryIO) -> Iterator[bytes]:
  """Read newest records first without loading the entire rollout."""
  offset = rollout.seek(0, os.SEEK_END)
  fragments: list[bytes] = []
  while offset:
    size = min(offset, 64 * 1024)
    offset -= size
    rollout.seek(offset)
    lines = rollout.read(size).split(b"\n")
    fragments.append(lines.pop())
    if lines:
      yield b"".join(reversed(fragments))
      yield from reversed(lines[1:])
      fragments = [lines[0]]
  if fragments:
    yield b"".join(reversed(fragments))


def _read_codex_context(thread_id: str) -> tuple[int, int] | None:
  """Read the latest context usage and window reported by Codex."""
  path = _find_codex_rollout(thread_id)
  if not path:
    return None
  try:
    with open(path, "rb") as rollout:
      for line in _rollout_lines_from_end(rollout):
        if not any(tag in line for tag in (b'"token_count"', b'"compacted"', b'"task_started"')):
          continue
        try:
          record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
          log.debug("Skipping invalid Codex rollout record: %s", exc)
          continue
        if not isinstance(record, dict):
          continue
        if record.get("type") == "compacted":
          break
        payload = record.get("payload")
        if record.get("type") != "event_msg" or not isinstance(payload, dict):
          continue
        if payload.get("type") == "task_started":
          break
        if payload.get("type") != "token_count":
          continue
        info = payload.get("info")
        if not isinstance(info, dict):
          return None
        last = info.get("last_token_usage")
        used = last.get("total_tokens") if isinstance(last, dict) else None
        window = info.get("model_context_window")
        if type(used) is int and used >= 0 and type(window) is int and window > 0:
          return used, window
        return None
  except OSError as exc:
    log.debug("Codex context usage read failed: %s", exc)
  return None


def _seed_fork_rollout(parent_thread_id: str) -> tuple[str, str]:
  """Copy a parent rollout to a new thread id so a fork can resume it without
  mutating the parent (Codex resume APPENDS to the resumed file, so the fork
  MUST own a private copy). Returns (new_thread_id, copied_path), or ("", "")
  if the parent rollout isn't on disk (then the fork starts fresh).

  This is the manual equivalent of Claude's fork_session=True: rewrite the
  copy's session_meta.id to the new id and place it where Codex resolves it.
  """
  src = _find_codex_rollout(parent_thread_id)
  if not src:
    return "", ""
  try:
    lines = Path(src).read_text().splitlines()
    if not lines:
      return "", ""
    newid = _uuid7()
    meta = json.loads(lines[0])
    if isinstance(meta.get("payload"), dict):
      meta["payload"]["id"] = newid
    lines[0] = json.dumps(meta)
    now = datetime.datetime.now()
    ddir = _CODEX_SESSIONS / f"{now:%Y}" / f"{now:%m}" / f"{now:%d}"
    ddir.mkdir(parents=True, exist_ok=True)
    dst = ddir / f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{newid}.jsonl"
    dst.write_text("\n".join(lines) + "\n")
    return newid, str(dst)
  except (OSError, ValueError, json.JSONDecodeError) as e:
    log.warning("codex fork rollout seed failed (%s) — fork starts fresh", e)
    return "", ""


def _short(text: str, limit: int) -> str:
  """Truncate ``text`` to ``limit`` chars with an ellipsis when oversized."""
  if len(text) <= limit:
    return text
  return text[: limit - 3] + "..."


def _is_codex_compact_failure(message: str) -> bool:
  lower = message.lower()
  return any(marker in lower for marker in _CODEX_COMPACT_FAILURE_MARKERS)


def _codex_recovery_message(message: str) -> str:
  if not _is_codex_compact_failure(message):
    return message
  return (
    "Codex session compaction failed. The current Codex thread is large enough "
    "that Codex must compact it before the next response, but the remote "
    "compact request failed. Nemo keeps the session memory intact; retrying "
    "may succeed if this was a transient backend/network failure.\n\n"
    "If it keeps failing, run `/clear` only when you explicitly want to start "
    "a fresh session, then use `/session recall` to bring back a summary of "
    "the previous thread.\n\n"
    f"Original error: {message}"
  )


def _is_codex_backend_failure(message: str) -> bool:
  lower = message.lower()
  return any(marker in lower for marker in _CODEX_BACKEND_FAILURE_MARKERS)


class _CodexTurnFailure(RuntimeError):
  """Internal marker carrying retry metadata for one sidecar attempt."""

  def __init__(self, message: str, *, retryable: bool, progressed: bool):
    super().__init__(message)
    self.retryable = retryable
    self.progressed = progressed


class CodexCodingAgent(CodingAgent):
  """CodingAgent adapter for the local Codex SDK sidecar runtime."""

  def __init__(
    self,
    credentials: dict[str, str],
    chat_id: str,
    db: Database,
    channel: Channel,
    permission_mode: str = "bypassPermissions",
    system_prompt: str = "",
    endpoint: EndpointConfig | None = None,
    read_only: bool = False,
    workspace: ForkWorkspaceSpec | None = None,
  ):
    del credentials, chat_id, db, channel
    self._permission_mode = permission_mode
    self._system_prompt = system_prompt
    self._system_prompt_pending = bool(system_prompt)
    self._endpoint = endpoint or EndpointConfig()
    self._project_dir = ""
    self._model = ""
    self._session_id = ""
    self._effort = ""
    self._proc: Process | None = None
    self._interrupted = False
    # Codex reports usage as a SESSION-CUMULATIVE total each turn, so we keep
    # the previous cumulative here and emit the per-turn delta (seeded from the
    # rollout on resume — see _read_codex_cumulative).
    self._cum_usage: dict[str, int] = {}
    # Read-only fork mode: runs the sidecar with sandboxMode=read-only so it
    # cannot modify the project; resumes a private copy of the parent rollout
    # (see fork()). _fork_rollout_path is that throwaway copy, removed on stop.
    # With a `workspace` the fork is writable instead: cwd is that isolated
    # snapshot, and the sandbox is inherited from the main session by default
    # (danger-full-access) or workspace-write for `--isolated`.
    self._read_only = read_only
    self._workspace = workspace
    self._fork_note_pending = read_only
    self._fork_rollout_path = ""

  _native_effort = ""

  def resolve_model(self, project_dir: str, model: str) -> str:
    self._native_effort = ""
    try:
      resolved, self._native_effort = asyncio.run(
        self._read_native_settings(project_dir, discover_model=model == "default"))
      return resolved if model == "default" and resolved else model
    except (OSError, TimeoutError, ValueError, TypeError, AttributeError):
      return model

  async def _read_native_settings(self, project_dir: str, *, discover_model: bool) -> tuple[str, str]:
    """Read Codex's configured model or its own catalog default."""
    proc = await asyncio.create_subprocess_exec(
      codex_cli_executable(), "app-server", "--listen", "stdio://",
      cwd=project_dir or None, env=self._build_env(),
      stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdin is not None and proc.stdout is not None
    requests = (
      {"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "nemo", "version": "1.0.0"},
      }},
      {"method": "initialized"},
      {"id": 2, "method": "config/read", "params": {"includeLayers": False}},
    )
    effort = ""
    try:
      async with asyncio.timeout(5):
        for request in requests:
          proc.stdin.write((json.dumps(request) + "\n").encode())
        await proc.stdin.drain()
        while line := await proc.stdout.readline():
          reply = json.loads(line)
          if reply.get("id") == 2:
            configured = (reply.get("result") or {}).get("config")
            if not isinstance(configured, dict):
              return "", effort
            configured_effort = configured.get("model_reasoning_effort")
            effort = configured_effort if isinstance(configured_effort, str) else ""
            model = configured.get("model")
            if not discover_model or (isinstance(model, str) and model):
              return model if isinstance(model, str) else "", effort
            request = {"id": 3, "method": "model/list", "params": {}}
            proc.stdin.write((json.dumps(request) + "\n").encode())
            await proc.stdin.drain()
          elif reply.get("id") == 3:
            for entry in (reply.get("result") or {}).get("data") or ():
              if entry.get("isDefault") is True and isinstance(entry.get("model"), str):
                return entry["model"], effort
            return "", effort
        return "", effort
    finally:
      if proc.returncode is None:
        try:
          proc.kill()
        except ProcessLookupError:
          pass
      await proc.wait()

  def effort_endpoint(self) -> str:
    return self._endpoint.base_url or os.environ.get("OPENAI_BASE_URL", "") or os.environ.get("OPENAI_API_BASE", "")

  def effort_options(self, project_dir: str, model: str) -> EffortOptions:
    from .agent_factory import query_codex_model_catalog

    options = EffortOptions(self._endpoint.effort_levels, aliases=self._endpoint.effort_aliases)
    if options.levels is None and not self.effort_endpoint():
      catalog = query_codex_model_catalog(project_dir=project_dir)
      options = catalog.efforts.get(model, EffortOptions())
    levels = (tuple(level for level in options.levels if level in _CODEX_EFFORT_LEVELS)
              if options.levels is not None else None)
    current = self._native_effort if levels is None or self._native_effort in levels else ""
    return EffortOptions(levels, current=current, default=options.default, aliases=options.aliases)

  def set_effort(self, effort: str) -> None:
    self._effort = effort if effort in _CODEX_EFFORT_LEVELS else ""

  def set_endpoint(self, endpoint: EndpointConfig) -> None:
    self._endpoint = endpoint

  async def start(self, project_dir: str, model: str, resume: str = "") -> None:
    self._ensure_runtime()
    self._project_dir = project_dir
    self._model = model
    self._session_id = resume
    # Resuming an existing thread: recover the cumulative baseline so the first
    # turn's per-turn delta is correct. A fresh thread has no rollout yet → {}.
    self._cum_usage = _read_codex_cumulative(resume) if resume else {}

  async def run_turn(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    last_error = ""
    visible_progress = False
    for attempt in range(1, _CODEX_BACKEND_RETRY_ATTEMPTS + 1):
      if attempt > 1:
        await self._emit_event(
          on_event,
          ProgressEvent(
            kind="reasoning",
            summary=(
              "Codex backend connection dropped before the turn started; "
              f"retrying ({attempt}/{_CODEX_BACKEND_RETRY_ATTEMPTS})..."
            ),
            first=not visible_progress,
          ),
        )
        visible_progress = True
      try:
        return await self._run_sidecar_once(prompt, on_event)
      except _CodexTurnFailure as exc:
        last_error = str(exc)
        if exc.progressed:
          visible_progress = True
        can_retry = (
          exc.retryable
          and not exc.progressed
          and not self._interrupted
          and attempt < _CODEX_BACKEND_RETRY_ATTEMPTS
        )
        if not can_retry:
          await self._emit_event(on_event, ErrorEvent(message=last_error))
          raise RuntimeError(last_error) from exc
        delay = _CODEX_BACKEND_RETRY_DELAYS[
          min(attempt - 1, len(_CODEX_BACKEND_RETRY_DELAYS) - 1)]
        log.warning(
          "codex backend failed before progress (attempt %d/%d); retrying in %.1fs: %s",
          attempt, _CODEX_BACKEND_RETRY_ATTEMPTS, delay, _short(last_error, 300))
        await asyncio.sleep(delay)
    # Unreachable in normal control flow, but keeps the return type honest.
    await self._emit_event(on_event, ErrorEvent(message=last_error))
    raise RuntimeError(last_error)

  async def _run_sidecar_once(
    self,
    prompt: str,
    on_event: Callable[[TurnEvent], None],
  ) -> tuple[float, JsonObject]:
    self._ensure_runtime()
    self._interrupted = False

    args = self._build_command()
    log.info("codex sdk start model=%s resume=%s", self._model, bool(self._session_id))
    proc = await asyncio.create_subprocess_exec(
      *args,
      stdin=asyncio.subprocess.PIPE,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
      cwd=self._project_dir or None,
      env=self._build_env(),
      # A single JSON event from the sidecar (large reasoning block or
      # agent_message) can exceed asyncio's 64 KB default line buffer and
      # make readline() raise "Separator is found, but chunk is longer
      # than limit". Match the Claude SDK cap at 16 MB.
      limit=16 * 1024 * 1024,
    )
    self._proc = proc

    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_tail: list[str] = []
    stderr_task = asyncio.create_task(self._log_stderr(proc.stderr, stderr_tail))
    proc.stdin.write(self._prepare_prompt(prompt).encode())
    await proc.stdin.drain()
    proc.stdin.close()

    usage: JsonObject = {}
    progress_started = False
    failure: str | None = None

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

        event_type = str(event.get("type", ""))
        if event_type == "thread.started":
          self._session_id = str(event.get("thread_id", "") or "")
          continue
        if event_type == "turn.completed":
          usage = self._per_turn_usage(self._coerce_json_object(event.get("usage")))
          continue
        if event_type == "turn.failed":
          error = self._coerce_json_object(event.get("error"))
          failure = _codex_recovery_message(str(error.get("message", "Codex turn failed")))
          break
        if event_type != "item.completed":
          continue

        item = self._coerce_json_object(event.get("item"))
        item_type = str(item.get("type", ""))
        if item_type == "error" and item.get("severity") == "warning":
          message = str(item.get("message") or "")
          if message.startswith(_CODEX_MULTI_AGENT_DEPRECATION):
            # Codex can emit this startup warning twice before any turn output.
            log.warning("Codex configuration: %s", message)
            continue
        if item_type == "agent_message":
          text = str(item.get("text", "") or "")
          if text:
            await self._emit_event(on_event, AnswerEvent(text=text))
        else:
          summary = self._item_summary(item)
          if not summary:
            continue
          kind = "reasoning" if item_type == "reasoning" else "tool"
          is_first = not progress_started
          progress_started = True
          await self._emit_event(on_event, ProgressEvent(kind=kind, summary=summary, first=is_first))

      rc = await proc.wait()
      try:
        await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.2)
      except (asyncio.TimeoutError, asyncio.CancelledError):
        pass
      if failure is None and rc != 0 and not self._interrupted:
        failure = f"Codex sidecar exited with status {rc}"
        if stderr_tail:
          stderr_text = "\n".join(stderr_tail)
          recovered = _codex_recovery_message(stderr_text)
          failure = recovered if recovered != stderr_text else stderr_text
      if failure is not None:
        from .codex_upgrade import failure_hint

        failure = failure_hint(failure, "\n".join(stderr_tail))
        raise _CodexTurnFailure(
          failure,
          retryable=_is_codex_backend_failure(failure),
          progressed=progress_started,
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
    proc.terminate()
    try:
      await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
      proc.kill()
      await proc.wait()

  async def reset(self, project_dir: str, model: str, resume: str = "") -> None:
    await self.interrupt()
    self._project_dir = project_dir
    self._model = model
    self._session_id = resume
    self._cum_usage = _read_codex_cumulative(resume) if resume else {}
    # A fork's directives ride the FIRST turn of a thread (Codex has no
    # system-prompt field, and later turns inherit them via thread context).
    # `/clear` in a branch starts a NEW thread (resume=""), which inherits
    # nothing — re-arm them, or the fresh thread never learns it runs in an
    # isolated workspace and must never touch the project.
    if self._read_only and not resume:
      self._fork_note_pending = True

  def supports_fork(self) -> bool:
    return True

  def full_access_refusal(self) -> str:
    """Codex has no approval gate to lose: every turn runs with
    `approvalPolicy: "never"`, so an inheriting branch escalates nothing.
    The mode is expressed entirely by the sandbox
    (`danger-full-access` vs `workspace-write`)."""
    return ""

  async def fork(
    self, parent_session_id: str, project_dir: str, model: str,
    workspace: ForkWorkspaceSpec | None = None,
  ) -> "CodingAgent | None":
    """Spawn a started Codex fork — see CodingAgent.fork.

    Branches the parent thread by copying its rollout to a private id (Codex
    resume APPENDS, so a shared id would clobber the main session) and resuming
    that copy. With a ``workspace`` it runs sandboxMode=danger-full-access
    when the spec says ``full_access`` (the default branch inherits the
    session — the project is read-only by INSTRUCTION) and
    sandboxMode=workspace-write otherwise (`--isolated`: the workspace as cwd,
    the project enforced read-only by the sandbox); without a workspace it is
    read-only against the project. Inherits this agent's endpoint / effort /
    system prompt. If the parent rollout isn't on disk, the fork starts fresh
    (no branched context).
    """
    fork = CodexCodingAgent(
      {}, "", None, None,
      permission_mode="bypassPermissions",
      system_prompt=self._system_prompt,
      endpoint=self._endpoint,
      read_only=True,
      workspace=workspace,
    )
    fork.set_effort(self._effort)
    new_id, copied = _seed_fork_rollout(parent_session_id)
    fork._fork_rollout_path = copied
    await fork.start(project_dir, model, resume=new_id)
    return fork

  async def stop(self) -> None:
    await self.interrupt()
    if self._fork_rollout_path:
      try:
        os.remove(self._fork_rollout_path)
      except OSError:
        pass
      self._fork_rollout_path = ""

  def trailing_note(self, sdk_session_id: str) -> str:
    context = _read_codex_context(sdk_session_id)
    if context is None:
      return ""
    used, window = context
    fraction = used / window
    if fraction < _CODEX_CONTEXT_WARNING_FRACTION:
      return ""
    return (
      "\n\n<font color='grey'>⚠️ Codex context is getting large "
      f"({used:,} / {window:,} tokens, {fraction:.1%}). "
      "If compaction repeatedly fails, use `/clear` followed by `/session recall`.</font>"
    )

  def _per_turn_usage(self, cumulative: JsonObject) -> JsonObject:
    """Difference Codex's session-cumulative usage into a per-turn canonical dict.

    ``turn.completed.usage`` is the running total since the thread started, so
    the per-turn cost is (this total − previous total). Codex folds cached
    tokens INTO input_tokens (not a sibling), so the new-uncached input is
    ``input_tokens − cached_input_tokens``; Codex has no cache-creation concept.
    """
    def _i(key: str) -> int:
      value = cumulative.get(key)
      if isinstance(value, bool):
        return 0
      if isinstance(value, (int, float)):
        return max(0, int(value))
      return 0

    current = {
      "input_tokens": _i("input_tokens"),
      "cached_input_tokens": _i("cached_input_tokens"),
      "output_tokens": _i("output_tokens"),
    }
    prev = self._cum_usage
    delta_in = max(0, current["input_tokens"] - prev.get("input_tokens", 0))
    delta_cached = max(0, current["cached_input_tokens"] - prev.get("cached_input_tokens", 0))
    delta_out = max(0, current["output_tokens"] - prev.get("output_tokens", 0))
    self._cum_usage = current
    return canonical_usage(
      input_tokens=max(0, delta_in - delta_cached),  # codex input includes cached
      cache_read=delta_cached,
      cache_creation=0,  # codex doesn't report cache-creation tokens
      output_tokens=delta_out,
    )

  def _prepare_prompt(self, prompt: str) -> str:
    # A read-only fork resumes a copied rollout (so _session_id is already
    # set) — the system-prompt-injection branch below wouldn't fire. Prepend
    # the fork directive once, on the fork's first turn.
    if self._read_only and self._fork_note_pending:
      self._fork_note_pending = False
      # A fresh branch has no rollout to resume, so _session_id is "" on its
      # first turn; an inherited fork resumed a copied rollout and is not.
      context = (_CODEX_FORK_CONTEXT_INHERITED if self._session_id
                 else _CODEX_FORK_CONTEXT_FRESH)
      if self._workspace is not None:
        tracking = (
          f"on branch `{self._workspace.branch}`"
          if self._workspace.branch else
          "(no git branch — the project is not a git repository)")
        template = (
          _CODEX_FORK_INHERIT_DIRECTIVE if self._workspace.full_access
          else _CODEX_FORK_WRITE_DIRECTIVE)
        note = template.format(
          project=self._project_dir, workspace=self._workspace.path,
          tracking=tracking, context=context)
      else:
        note = _CODEX_FORK_DIRECTIVE.format(
          project=self._project_dir, context=context)
      prompt = f"{note}\n\n{prompt}"
      if not self._system_prompt_pending:
        return prompt
    # Codex SDK has no system-prompt field, so inject instructions by
    # prepending to the first turn. Also send configured instructions once
    # on resume so a saved thread picks up the daemon's current capabilities.
    if not self._session_id or self._system_prompt_pending:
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
    return prompt

  def _build_command(self) -> list[str]:
    if self._permission_mode != "bypassPermissions":
      raise RuntimeError("Codex provider currently supports only bypassPermissions mode")

    args = ["node", str(_SIDE_CAR_SCRIPT)]
    # A writable fork runs IN its isolated snapshot; the project directory is
    # never the cwd, so the sandbox cannot write to it.
    cwd = self._workspace.path if self._workspace is not None else self._project_dir
    args.extend(["--cwd", cwd])
    if self._model and self._model != "default":
      args.extend(["--model", self._model])
    if self._effort:
      args.extend(["--effort", self._effort])
    if self._workspace is not None and self._workspace.full_access:
      # DEFAULT branch: inherit the parent session's settings — the main
      # turn's Codex sidecar runs danger-full-access, so the branch does too.
      args.extend(["--sandbox", "danger-full-access"])
    elif self._workspace is not None:
      # `/fork --isolated`: writes allowed in the workspace only (plus the
      # repo's shared git dir, which holds metadata). No scratch-cwd trick
      # needed: resume is keyed by rollout id, not cwd.
      args.extend(["--sandbox", "workspace-write"])
      for extra in self._workspace.add_dirs:
        args.extend(["--add-dir", extra])
    elif self._read_only:
      # Native Codex read-only sandbox: blocks all project writes while reads
      # and read-only commands still work.
      args.extend(["--sandbox", "read-only"])
    if self._session_id:
      args.extend(["--resume", self._session_id])
    return args

  def _build_env(self) -> dict[str, str]:
    env = {
      "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
      "HOME": os.environ.get("HOME", ""),
      "USER": os.environ.get("USER", ""),
    }
    # OPENAI_BASE_URL / OPENAI_API_BASE: point the codex CLI at any
    # OpenAI-compatible endpoint without touching ~/.codex/config.toml.
    passthrough = (
      "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
      "CODEX_API_KEY", "CODEX_HOME",
      # nemo-vision reads ~/.nemo/vision.json from disk but resolves its
      # apiKey from $BAILIAN_API_KEY; the codex sidecar env is a whitelist,
      # so forward the key (base/model come from the file).
      "BAILIAN_API_KEY",
      "http_proxy", "https_proxy", "all_proxy",
    )
    for key in passthrough:
      val = os.environ.get(key)
      if val:
        env[key] = val

    # Explicit --base-url / --api-key flags overlay on top of shell env.
    if self._endpoint.base_url:
      env["OPENAI_BASE_URL"] = self._endpoint.base_url
    if self._endpoint.api_key:
      env["OPENAI_API_KEY"] = self._endpoint.api_key
    return env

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
      tail.append(line)
      del tail[:-_CODEX_STDERR_TAIL_LINES]
      log.info("[codex-stderr] %s", line)

  async def _emit_event(
    self,
    on_event: Callable[[TurnEvent], None],
    event: TurnEvent,
  ) -> None:
    await asyncio.to_thread(on_event, event)

  def _ensure_runtime(self) -> None:
    if not shutil.which("node"):
      raise RuntimeError("node not found in PATH")
    if not shutil.which("codex"):
      raise RuntimeError("codex CLI not found in PATH")
    if not _SIDE_CAR_SCRIPT.is_file() or not _SIDE_CAR_PACKAGE.is_file():
      raise RuntimeError(
        f"codex sidecar source missing at {_SIDE_CAR_DIR} "
        "(wheel packaging issue — reinstall captain-nemo)"
      )
    if not _SIDE_CAR_NODE_MODULES.is_dir():
      self._install_sidecar_deps()
      return
    if self._sidecar_deps_stale():
      log.info("codex sidecar deps stale — reinstalling for new captain-nemo")
      shutil.rmtree(_SIDE_CAR_NODE_MODULES, ignore_errors=True)
      self._install_sidecar_deps()

  def _sidecar_deps_stale(self) -> bool:
    """True if the installed @openai/codex-sdk version doesn't match the
    pin in package.json. captain-nemo upgrades that bump the codex pin
    (e.g. for a new model the old codex CLI doesn't recognize) need to
    reinstall the sidecar's node_modules — npm install on its own won't
    cross a 0.x minor boundary because the caret semantics in 0.y.z
    constrain to >=0.y.z <0.(y+1).0 in older configs and we now pin
    exact versions anyway. Compare installed vs declared and force a
    fresh install on mismatch."""
    expected = self._declared_sdk_version()
    if not expected:
      return False  # no pin to compare against — keep what's there
    installed = self._installed_sdk_version()
    return installed != expected

  @staticmethod
  def _declared_sdk_version() -> str:
    try:
      data = json.loads(_SIDE_CAR_PACKAGE.read_text())
    except (OSError, json.JSONDecodeError) as exc:
      log.warning("codex sidecar package.json unreadable: %s", exc)
      return ""
    deps = data.get("dependencies", {}) if isinstance(data, dict) else {}
    raw = deps.get("@openai/codex-sdk", "") if isinstance(deps, dict) else ""
    # Accept "0.128.0", "^0.128.0", "~0.128.0" — strip semver prefix.
    return str(raw).lstrip("^~>=< ").strip() if isinstance(raw, str) else ""

  @staticmethod
  def _installed_sdk_version() -> str:
    pkg = _SIDE_CAR_NODE_MODULES / "@openai" / "codex-sdk" / "package.json"
    try:
      data = json.loads(pkg.read_text())
    except (OSError, json.JSONDecodeError):
      return ""
    return str(data.get("version", "")) if isinstance(data, dict) else ""

  def _install_sidecar_deps(self) -> None:
    """Run `npm install` in the sidecar dir on first use.

    Node deps are NOT packaged in the wheel (too heavy, platform-specific);
    they're fetched from the registry the first time a codex provider
    daemon starts on a new install.
    """
    npm = shutil.which("npm")
    if not npm:
      raise RuntimeError("npm not found in PATH — required to install codex sidecar deps")
    log.info("installing codex sidecar node_modules in %s", _SIDE_CAR_DIR)
    import subprocess
    result = subprocess.run(
      [npm, "install", "--no-audit", "--no-fund", "--silent"],
      cwd=str(_SIDE_CAR_DIR),
      capture_output=True,
      text=True,
    )
    if result.returncode != 0:
      raise RuntimeError(
        f"npm install failed in {_SIDE_CAR_DIR}: {result.stderr.strip() or result.stdout.strip()}"
      )
    log.info("codex sidecar node_modules installed")

  def _parse_event(self, line: str) -> JsonObject | None:
    try:
      parsed = json.loads(line)
    except json.JSONDecodeError:
      log.warning("codex sidecar json parse failed: %s", line[:200])
      return None
    if isinstance(parsed, dict):
      return self._coerce_json_object(parsed)
    return None

  def _coerce_json_object(self, value: object) -> JsonObject:
    if isinstance(value, dict):
      return value
    return {}

  def _item_summary(self, item: JsonObject) -> str:
    """Short, one-line label for progress card — mirrors cards.tool_use_summary.

    Codex emits free-form shell / Python / file paths; we truncate each to
    the same ~60-char budget Claude's Bash line uses so the Working card
    preview doesn't overflow with multi-hundred-char heredocs.
    """
    item_type = str(item.get("type", ""))
    if item_type == "reasoning":
      return _short(str(item.get("text", "") or ""), 200)
    if item_type == "command_execution":
      command = str(item.get("command", "") or "")
      if not command:
        return "command"
      # Flatten multi-line commands (heredocs, etc.) for the preview line.
      flat = " ".join(command.split())
      return f"$ {_short(flat, 60)}"
    if item_type == "file_change":
      changes = item.get("changes")
      if isinstance(changes, list):
        paths = []
        for change in changes[:3]:
          if isinstance(change, dict):
            path = str(change.get("path", "") or "")
            kind = str(change.get("kind", "") or "")
            # Show just the basename; full paths are noisy in a one-liner.
            base = os.path.basename(path) if path else ""
            if base:
              paths.append(f"{kind}:{base}" if kind else base)
        return _short(", ".join(paths), 80)
      return "file change"
    if item_type == "mcp_tool_call":
      server = str(item.get("server", "") or "")
      tool = str(item.get("tool", "") or "")
      return _short(": ".join(part for part in (server, tool) if part), 60)
    if item_type == "web_search":
      query = str(item.get("query", "") or "")
      return _short(f"web: {query}", 60) if query else "web search"
    if item_type == "todo_list":
      return "todo list updated"
    if item_type == "error":
      return _short(str(item.get("message", "") or "error"), 200)
    return ""
