"""Local keyword and speech detection for the Lark meeting input gate."""

from __future__ import annotations

from typing import Literal


WAKE_PHRASE = "hi nemo"
PCM_BYTES = 3840  # 120 ms of 16 kHz, mono, signed 16-bit PCM.

WakeCommand = Literal["wake", "extend"]


class MeetingWakeDetector:
  packet_bytes = PCM_BYTES

  def __init__(self) -> None:
    try:
      from pocketsphinx import Decoder, Vad
    except ImportError as exc:
      raise RuntimeError(
        "This @mention-only meeting requires local Hi Nemo detection. "
        "Install captain-nemo[voice-wake] in the Nemo environment."
      ) from exc
    self._decoder = Decoder(lm=None, keyphrase=WAKE_PHRASE, loglevel="ERROR")
    self._vad = Vad(Vad.LOOSE, sample_rate=16000, frame_length=0.03)
    self._generation: int | None = None
    self._decoding = False
    self._silence = 0

  def process(self, pcm: bytes, *, awake: bool, generation: int) -> WakeCommand | None:
    frame_bytes = self._vad.frame_bytes
    voiced = False
    for i in range(0, len(pcm), frame_bytes):
      voiced |= self._vad.is_speech(pcm[i:i + frame_bytes])
    if generation != self._generation:
      self._reset_decoder()
      self._generation = generation
    if not self._decoding:
      self._decoder.start_utt()
      self._decoding = True
    self._decoder.process_raw(pcm, False, False)
    hypothesis = self._decoder.hyp()
    if hypothesis is not None and hypothesis.hypstr == WAKE_PHRASE:
      self._reset_decoder()
      return "wake"

    self._silence = 0 if voiced else self._silence + len(pcm)
    if self._silence >= 16000 * 2:
      self._reset_decoder()
    return "extend" if awake and voiced else None

  def _reset_decoder(self) -> None:
    if self._decoding:
      self._decoder.end_utt()
      self._decoding = False
    self._silence = 0
