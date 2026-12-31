"""Local keyword and speech detection for the Lark meeting input gate."""

from __future__ import annotations

from pathlib import Path
from typing import Literal


PCM_BYTES = 3840  # 120 ms of 16 kHz, mono, signed 16-bit PCM.
MIN_HEY_NEMO_FRAMES = 45  # PocketSphinx uses 10 ms frames by default.

WakeCommand = Literal["wake", "extend"]


class MeetingWakeDetector:
  packet_bytes = PCM_BYTES

  def __init__(self) -> None:
    try:
      from pocketsphinx import Decoder, Vad
    except ImportError as exc:
      raise RuntimeError(
        "This @mention-only meeting requires local wake-word detection. "
        "Install captain-nemo[voice-wake] in the Nemo environment."
      ) from exc
    self._decoder = Decoder(lm=None, loglevel="ERROR")
    # Supplement the English dictionary for the mixed Mandarin wake phrase.
    self._decoder.add_word("nemo(2)", "N IY M OW", False)
    self._decoder.add_word("nemo(3)", "N IY M AO", False)
    self._decoder.add_word("nihao", "N IY K AA", False)
    self._decoder.add_kws("wake", str(Path(__file__).with_suffix(".kws")))
    self._decoder.activate_search("wake")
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
    # A single Nemo can be decoded as an unusually short Hey Nemo.
    if self._decoder.hyp() is not None and any(
      segment.word.strip() != "hey nemo(2)"
      or segment.end_frame - segment.start_frame + 1 >= MIN_HEY_NEMO_FRAMES
      for segment in self._decoder.seg()
    ):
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
