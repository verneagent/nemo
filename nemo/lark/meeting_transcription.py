"""Ordered, bounded transcription for speech captured while Nemo is muted."""

import asyncio
from collections.abc import Awaitable, Callable
import logging

from ..codex_dictation import CodexDictation, DictationUnavailable

log = logging.getLogger(__name__)
_CHUNK_BYTES = 15 * 16000 * 2
_MAX_PENDING_CHUNKS = 8

# Only register standalone ASR. Doubao ACP cannot accept audio prompts.
type Transcriber = Callable[[bytes], Awaitable[str]]
_PROVIDERS: dict[str, Callable[[], Transcriber]] = {"codex": CodexDictation}


class MeetingTranscript:
  def __init__(self, preferred: str):
    self._providers: dict[str, Transcriber] = {}
    for name in sorted(_PROVIDERS, key=lambda name: name != preferred):
      try:
        self._providers[name] = _PROVIDERS[name]()
      except DictationUnavailable as exc:
        log.info("Skipping %s dictation: %s", name, exc)
    if not self._providers:
      raise DictationUnavailable("没有可用的听写服务，请用 ChatGPT 账号登录 Codex。")
    self._on_text: Callable[[str], None] | None = None
    self._pcm = bytearray()
    self._pending: asyncio.Queue[tuple[bytes, Callable[[str], None]]] = asyncio.Queue(
      maxsize=_MAX_PENDING_CHUNKS)
    self._worker: asyncio.Task[None] | None = None
    self.incomplete = False
    self.on_failure: Callable[[], None] | None = None

  def _mark_incomplete(self) -> None:
    if not self.incomplete:
      self.incomplete = True
      if self.on_failure is not None:
        self.on_failure()

  @property
  def available(self) -> bool:
    return bool(self._providers)

  def add(self, pcm: bytes, on_text: Callable[[str], None]) -> None:
    if not self.available:
      self._mark_incomplete()
      return
    if self._on_text is not on_text:
      self.flush()
      self._on_text = on_text
    self._pcm.extend(pcm)
    if len(self._pcm) >= _CHUNK_BYTES:
      self.flush()

  def flush(self) -> None:
    if not self._pcm or self._on_text is None:
      return
    pcm = bytes(self._pcm)
    self._pcm.clear()
    if not any(pcm):
      return
    try:
      self._pending.put_nowait((pcm, self._on_text))
    except asyncio.QueueFull:
      self._mark_incomplete()
      return
    if self._worker is None or self._worker.done():
      self._worker = asyncio.create_task(self._drain())

  def finish_interval(self, on_complete: Callable[[], None] | None) -> None:
    """Flush the interval and notify once its queued speech has arrived."""
    self.flush()
    if on_complete is None:
      return
    if self._worker is None or self._worker.done():
      on_complete()
    else:
      self._worker.add_done_callback(lambda _worker: on_complete())

  async def finish(self) -> bool:
    self.flush()
    if self._worker is not None:
      await self._worker
    return self.incomplete

  async def _drain(self) -> None:
    while not self._pending.empty():
      pcm, on_text = self._pending.get_nowait()
      try:
        text = await self._transcribe(pcm)
      except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        self._mark_incomplete()
        log.warning("Lark meeting transcription failed (%s)", type(exc).__name__)
      else:
        if text:
          on_text(text)

  async def _transcribe(self, pcm: bytes) -> str:
    for name, transcribe in list(self._providers.items()):
      try:
        async with asyncio.timeout(30):
          return await transcribe(pcm)
      except DictationUnavailable as exc:
        log.warning("Disabling %s dictation: %s", name, exc)
        del self._providers[name]
      except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        log.warning("%s dictation failed (%s)", name, type(exc).__name__)
    raise RuntimeError("No dictation provider succeeded")
