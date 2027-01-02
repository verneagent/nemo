"""Local keyword and speech detection for the Lark meeting input gate."""

from __future__ import annotations

from array import array
from pathlib import Path
import sys
from typing import Literal


PCM_BYTES = 3840  # 120 ms of 16 kHz, mono, signed 16-bit PCM.
MIN_GREETING_WAKE_FRAMES = 45  # PocketSphinx uses 10 ms frames by default.
WAKE_PCM_PEAK = 5120
_REPEATED_NAMES = {
  "nemo(2) nemo(2)", "nemo(2) <sil> nemo(3)", "doubao doubao", "doubao <sil> doubao",
}

WakeCommand = Literal["wake", "extend"]


class MeetingWakeDetector:
  packet_bytes = PCM_BYTES

  def __init__(self, *, doubao: bool = False) -> None:
    try:
      from pocketsphinx import Decoder, Vad
    except ImportError as exc:
      raise RuntimeError(
        "This @mention-only meeting requires local wake-word detection. "
        "Install captain-nemo[voice-wake] in the Nemo environment."
      ) from exc

    def wake_decoder() -> Decoder:
      decoder = Decoder(lm=None, loglevel="ERROR")
      # Supplement the English dictionary for the mixed Mandarin wake phrase.
      decoder.add_word("nihao", "N IY K AA", False)
      if doubao:
        decoder.add_word("doubao", "D OW B AA L", False)
        decoder.add_word("nihao(2)", "N IY HH AO", False)
      else:
        decoder.add_word("nemo(2)", "N IY M OW", False)
        decoder.add_word("nemo(3)", "N IY M AO", False)
      keywords = "doubao_wake.kws" if doubao else "meeting_wake.kws"
      decoder.add_kws("wake", str(Path(__file__).with_name(keywords)))
      decoder.activate_search("wake")
      return decoder

    self._decoder = wake_decoder()
    self._repeat_decoder = wake_decoder()
    self._initial_repeat_cmn = self._repeat_decoder.get_cmn()
    self._vad = Vad(Vad.LOOSE, sample_rate=16000, frame_length=0.03)
    self._generation: int | None = None
    self._decoding = False
    self._silence = 0
    self._decoder_gain = 1.0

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
      self._repeat_decoder.start_utt()
      self._decoding = True
    wake_pcm = self._limit_decoder_level(pcm)
    self._decoder.process_raw(wake_pcm, False, False)
    self._repeat_decoder.process_raw(wake_pcm, False, False)
    # A single Nemo can be decoded as an unusually short greeting.
    wake = self._decoder.hyp() is not None and any(
      segment.word.strip() not in ("hi nemo", "hey nemo(2)")
      or segment.end_frame - segment.start_frame + 1 >= MIN_GREETING_WAKE_FRAMES
      for segment in self._decoder.seg()
    )
    repeated_name = self._repeat_decoder.hyp() is not None and any(
      segment.word.strip() in _REPEATED_NAMES for segment in self._repeat_decoder.seg()
    )
    if wake or repeated_name:
      self._reset_decoder()
      return "wake"

    self._silence = 0 if voiced else self._silence + len(pcm)
    if self._silence >= 16000 * 2:
      self._reset_decoder()
    return "extend" if awake and voiced else None

  def _limit_decoder_level(self, pcm: bytes) -> bytes:
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder == "big":
      samples.byteswap()
    peak = max(map(abs, samples), default=0)
    if peak > WAKE_PCM_PEAK:
      self._decoder_gain = min(self._decoder_gain, WAKE_PCM_PEAK / peak)
    gain = self._decoder_gain
    if gain == 1.0:
      return pcm
    scaled = array("h", (round(sample * gain) for sample in samples))
    if sys.byteorder == "big":
      scaled.byteswap()
    return scaled.tobytes()

  def _reset_decoder(self) -> None:
    if self._decoding:
      self._decoder.end_utt()
      self._repeat_decoder.end_utt()
      # Earlier requests can bias the adaptive mean against a later wake.
      # Keep the adaptive search for noise and retry the repeated phrase independently.
      self._repeat_decoder.set_cmn(self._initial_repeat_cmn)
      self._decoding = False
    self._silence = 0
    # Hold attenuation across packets of one utterance and release it on reset.
    self._decoder_gain = 1.0
