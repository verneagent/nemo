"""Send one test WAV through a local WebRTC peer and measure Doubao playback.

Use --session for automatic dialing and cleanup, or start the intended
Doubao desktop call with BlackHole 2ch first. Use only a
trusted local build of scripts/doubao_capture.m. No Lark meeting is opened.
"""
import argparse
import asyncio
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock
import wave

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from av import AudioFrame
import numpy as np

from nemo.doubao_desktop import run_desktop


class Question(AudioStreamTrack):
  def __init__(self, path: Path):
    super().__init__()
    with wave.open(str(path)) as wav:
      if wav.getparams()[:3] != (1, 2, 48000) or not 0 < wav.getnframes() <= 48000 * 60:
        raise ValueError("Expected nonempty (up to 60s) mono PCM16 at 48 kHz")
      self.audio = wav.readframes(wav.getnframes())
    self.pos = -96000  # Two seconds of pre-roll for the capture and codec.

  async def recv(self) -> AudioFrame:
    await super().recv()
    frame = AudioFrame(format="s16", layout="mono", samples=960)
    data = self.audio[2*self.pos:2*self.pos+1920] if self.pos >= 0 else b""
    frame.planes[0].update(data.ljust(1920, b"\0"))
    frame.pts = self.pos + 96000
    frame.sample_rate = 48000
    frame.time_base = Fraction(1, 48000)
    self.pos += 960
    return frame


async def probe(helper: Path, question: Path, session: str | None = None) -> None:
  source = Question(question)
  peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
  peer.addTrack(source)
  peer.createDataChannel("oai-events")
  closed = asyncio.Event()
  avatar_frames = 0

  @peer.on("datachannel")
  def receive(channel):
    if channel.label == "doubao-avatar":
      @channel.on("message")
      def count(data):
        nonlocal avatar_frames
        if isinstance(data, bytes) and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
          avatar_frames += 1

  guest = AsyncMock()
  guest.wait_closed.side_effect = closed.wait

  async def answer(sdp: str) -> None:
    await peer.setRemoteDescription(RTCSessionDescription(sdp, "answer"))

  guest.answer.side_effect = answer

  async def measure() -> None:
    while not peer.remoteDescription:
      await asyncio.sleep(.02)
    track = peer.getReceivers()[0].track
    active = 0
    while source.pos < len(source.audio) // 2 + 12 * 48000:
      frame = await track.recv()
      if source.pos > len(source.audio) // 2 + 12000 and np.std(frame.to_ndarray()) > 100:
        active += frame.samples
    closed.set()
    print(f"Post-question audio above threshold: {active / 48000:.2f}s")
    if session:
      print(f"Received avatar JPEG frames: {avatar_frames}")
    if not active:
      raise RuntimeError("No audible response detected")

  try:
    await peer.setLocalDescription(await peer.createOffer())
    guest.offer.return_value = peer.localDescription.sdp
    async with asyncio.timeout(30 + len(source.audio) / 96000), asyncio.TaskGroup() as group:
      group.create_task(run_desktop(guest, str(helper.resolve(strict=True)), session=session))
      group.create_task(measure())
  finally:
    await peer.close()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("helper", type=Path)
  parser.add_argument("question", type=Path)
  parser.add_argument("--session", help="Dial this Doubao conversation and temporarily switch the system microphone")
  args = parser.parse_args()
  asyncio.run(probe(args.helper, args.question, args.session))
