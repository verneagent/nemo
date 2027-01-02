"""Mirror new Doubao conversation turns to Nemo's meeting transcript card."""

import asyncio
import json
import logging
import subprocess
from collections.abc import Callable

from .doubao_agent import _environment, doubao_executable
from .turn import TurnEvent, VoiceMediaEndedEvent, VoiceMediaStartedEvent, VoiceTranscriptEvent

log = logging.getLogger(__name__)
type History = list[tuple[str, str]]


def export_history(cid: str) -> History | None:
  try:
    result = subprocess.run(
      [doubao_executable(), "--export", cid], env=_environment(), timeout=4,
      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
    )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or not all(
      isinstance(row, dict) and isinstance(row.get("query"), str)
      and isinstance(row.get("response"), str) for row in rows
    ):
      raise ValueError("Unexpected Doubao export format")
    return [(row["query"], row["response"]) for row in rows]
  except (OSError, subprocess.SubprocessError, ValueError) as exc:
    log.warning("Could not export Doubao call transcript (%s)", type(exc).__name__)
    return None


class DesktopTranscript:
  """Publish only appended turns. Never infer a baseline from a later poll."""

  def __init__(self, cid: str, emit: Callable[[TurnEvent], None]):
    self.cid = cid
    self.emit = emit
    self.history: History | None = None
    self.pending = ""
    self.query = ""
    self.stop = asyncio.Event()
    self.worker: asyncio.Task[None] | None = None
    self.ended: VoiceMediaEndedEvent | None = None
    self.incomplete = False

  async def prepare(self) -> None:
    self.history = await asyncio.to_thread(export_history, self.cid)

  def capture(self, event: TurnEvent) -> None:
    if isinstance(event, VoiceMediaEndedEvent):
      self.ended = event
      self.stop.set()
      return
    self.emit(event)
    if isinstance(event, VoiceMediaStartedEvent) and self.history is not None:
      self.worker = asyncio.create_task(self._poll())

  def _matches_history(self, rows: History) -> bool:
    # The last uncommitted voice query is ASR output and can be rewritten.
    # Only the sealed prefix must match, including every pre-call turn.
    return self.history is not None and rows[:len(self.history)] == self.history

  def update(self, rows: History, *, final: bool) -> None:
    if self.history is None:
      return
    index = len(self.history)
    if not self._matches_history(rows) or (self.query and index >= len(rows)):
      if not final:
        log.warning("Ignoring inconsistent Doubao export, waiting for the original history")
        return
      log.warning("Doubao history changed during meeting, stopping transcript sync")
      self.history = None
      return
    for i in range(index, len(rows)):
      question, answer = rows[i]
      item = f"doubao-{i}"
      if question.startswith(("[System instructions]", "[Nemo 会议项目任务]", "A verified, active Lark Video Chat card")):
        self.history.append(rows[i])
        continue
      if final or i < len(rows) - 1:
        if question or self.query:
          self.emit(VoiceTranscriptEvent("user", question or self.query, item_id=item))
        if answer or self.pending:
          self.emit(VoiceTranscriptEvent("assistant", answer or self.pending, item_id=item))
        self.history.append(rows[i])
        self.pending = self.query = ""
        continue
      if question.startswith(self.query) and question != self.query:
        self.emit(VoiceTranscriptEvent("user", question[len(self.query):], False, item))
        self.query = question
      if answer.startswith(self.pending) and answer != self.pending:
        self.emit(VoiceTranscriptEvent("assistant", answer[len(self.pending):], False, item))
        self.pending = answer

  async def _poll(self) -> None:
    while self.history is not None and not self.stop.is_set():
      try:
        await asyncio.wait_for(self.stop.wait(), 2)
      except TimeoutError:
        rows = await asyncio.to_thread(export_history, self.cid)
        if rows is not None:
          self.update(rows, final=False)

  async def finish(self) -> None:
    self.stop.set()
    if self.worker:
      await self.worker
    if not self.ended:
      return
    if self.history is not None:
      rows = await asyncio.to_thread(export_history, self.cid)
      if rows is not None:
        self.update(rows, final=True)
      else:
        self.incomplete = True
    self.emit(VoiceMediaEndedEvent(self.ended.incomplete or self.incomplete or self.history is None))
