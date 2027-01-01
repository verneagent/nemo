"""Offline transcription for speech captured while Nemo is muted."""

import asyncio
from collections.abc import Callable
import logging
import os
from pathlib import Path
import shutil
import tempfile
import wave

from ..config import CONFIG_DIR


log = logging.getLogger(__name__)
_DEFAULT_MODEL_PATH = Path(CONFIG_DIR) / "models" / "whisper" / "ggml-small.bin"
_SAMPLE_RATE = 16000
_CHUNK_BYTES = 15 * _SAMPLE_RATE * 2
_MAX_PENDING_CHUNKS = 8


class LocalTranscriptionUnavailable(RuntimeError):
  """The daemon lacks a configured local transcription engine or model."""


class LocalMeetingTranscript:
  def __init__(self):
    executable = shutil.which("whisper-cli")
    override = os.environ.get("NEMO_MEETING_WHISPER_MODEL")
    model = Path(override).expanduser() if override else _DEFAULT_MODEL_PATH
    if not executable or not model.is_file():
      raise LocalTranscriptionUnavailable(
        "本地转写需要 whisper-cli 和本地多语言模型。"
        "模型默认读取 ~/.nemo/models/whisper/ggml-small.bin，也可通过 NEMO_MEETING_WHISPER_MODEL 指定。")
    self._executable = executable
    self._model = str(model.resolve())
    self._on_text: Callable[[str], None] | None = None
    self._pcm = bytearray()
    self._pending: asyncio.Queue[tuple[bytes, Callable[[str], None]]] = asyncio.Queue(
      maxsize=_MAX_PENDING_CHUNKS)
    self._worker: asyncio.Task[None] | None = None
    self.incomplete = False

  def add(self, pcm: bytes, on_text: Callable[[str], None]) -> None:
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
      self.incomplete = True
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
        self.incomplete = True
        log.warning("Local Lark meeting transcription failed: %s", exc)
      else:
        if text:
          on_text(text)

  async def _transcribe(self, pcm: bytes) -> str:
    with tempfile.TemporaryDirectory(prefix="nemo-transcript-") as directory:
      output = Path(directory) / "speech"
      audio = output.with_suffix(".wav")
      with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
      process = await asyncio.create_subprocess_exec(
        self._executable, "-m", self._model, "-f", str(audio),
        "-l", "auto", "-otxt", "-of", str(output),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
      )
      try:
        if await asyncio.wait_for(process.wait(), timeout=60):
          raise RuntimeError(f"whisper-cli exited with code {process.returncode}.")
      finally:
        if process.returncode is None:
          try:
            process.kill()
          except ProcessLookupError:
            pass
          await process.wait()
      return output.with_suffix(".txt").read_text(encoding="utf-8").strip()
