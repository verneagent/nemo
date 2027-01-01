"""Experimental local WebRTC adapter for an already running Doubao desktop call.

The caller owns the Guest and must provide a Doubao-only playback track.
Never use system loopback or the virtual microphone as the return track.
"""

import asyncio
from collections.abc import Callable

from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from av import AudioResampler

from .coding_agent import VoiceBridge
from .doubao_pcm import stereo_pcm


async def _pump(remote: MediaStreamTrack, write: Callable[[bytes], None]) -> None:
  converter = AudioResampler(format="s16", layout="mono", rate=48000, frame_size=960)
  while True:
    for frame in converter.resample(await remote.recv()):
      write(stereo_pcm(bytes(frame.planes[0])[:frame.samples * 2]))


async def exchange(guest: VoiceBridge, playback: MediaStreamTrack, write: Callable[[bytes], None]) -> None:
  """Forward the Guest mix to a nonblocking sink while sending app audio back."""
  if playback.kind != "audio" or playback.readyState != "live":
    raise ValueError("Expected live Doubao audio")
  peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
  ended = asyncio.Event()
  playback.on("ended", ended.set)

  @peer.on("connectionstatechange")
  def changed() -> None:
    if peer.connectionState in ("failed", "closed"):
      ended.set()

  tasks: list[asyncio.Task[object]] = []
  try:
    offer = await guest.offer()
    async with asyncio.timeout(20):
      await peer.setRemoteDescription(RTCSessionDescription(offer, "offer"))
      remote = next((r.track for r in peer.getReceivers() if r.track and r.track.kind == "audio"), None)
      if remote is None:
        raise RuntimeError("Guest did not offer audio")
      peer.addTrack(playback)
      await peer.setLocalDescription(await peer.createAnswer())
      await guest.answer(peer.localDescription.sdp)
    tasks = [asyncio.create_task(coro) for coro in (
      _pump(remote, write), guest.wait_closed(), ended.wait())]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
      task.result()
    if ended.is_set():
      raise RuntimeError("Desktop audio disconnected")
  finally:
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    playback.remove_listener("ended", ended.set)
    playback.stop()
    await peer.close()


async def bridge_desktop(guest: VoiceBridge, playback: MediaStreamTrack) -> None:
  """Require explicit BlackHole routing. Buffer at most 100 ms of meeting speech."""
  from collections import deque
  import sounddevice as sd

  name = "BlackHole 2ch"
  if sd.query_devices(kind="input")["name"] != name or sd.query_devices(name, "output")["name"] != name:
    raise RuntimeError("Select BlackHole 2ch as input before starting the call")
  pending: deque[bytes] = deque(maxlen=5)
  silence = bytes(960 * 4)

  def render(outdata, frames, timing, status):
    outdata[:] = pending.popleft() if pending else silence

  with sd.RawOutputStream(device=name, channels=2, samplerate=48000, blocksize=960,
                          dtype="int16", callback=render) as stream:
    def write(data: bytes) -> None:
      if not stream.active:
        raise RuntimeError("BlackHole disconnected")
      pending.append(data)

    await exchange(guest, playback, write)


class _Playback(MediaStreamTrack):
  """Drain the helper even during SDP negotiation. Discard stale audio."""
  kind = "audio"

  def __init__(self, rate: int):
    super().__init__()
    self.rate = rate
    self.samples = rate // 50
    self.frames: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=5)

  async def drain(self, pipe: asyncio.StreamReader) -> None:
    pts = 0
    try:
      while True:
        async with asyncio.timeout(3):
          data = await pipe.readexactly(self.samples * 4)
        if self.frames.full():
          self.frames.get_nowait()
        self.frames.put_nowait((pts, data))
        pts += self.samples
    except asyncio.IncompleteReadError as exc:
      raise RuntimeError("Doubao audio helper exited") from exc
    finally:
      self.stop()

  async def recv(self):
    from fractions import Fraction
    import numpy as np
    from av import AudioFrame

    pts, data = await self.frames.get()
    pcm = np.frombuffer(data, dtype="<f4")
    samples = (np.clip(pcm, -1, 1) * 32767).astype("<i2")
    frame = AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
    frame.pts = pts
    frame.sample_rate = self.rate
    frame.time_base = Fraction(1, self.rate)
    return frame


async def run_desktop(guest: VoiceBridge, helper: str) -> None:
  """Use a locally built doubao_capture helper with a preselected desktop call."""
  process = await asyncio.create_subprocess_exec(helper, stdout=asyncio.subprocess.PIPE)
  tasks: list[asyncio.Task[None]] = []
  try:
    pipe = process.stdout
    assert pipe is not None
    async with asyncio.timeout(10):
      header = await pipe.readline()
    if header not in (b"48000\n", b"44100\n"):
      raise RuntimeError("No supported Doubao process audio stream")
    playback = _Playback(int(header))
    tasks = [asyncio.create_task(playback.drain(pipe)),
             asyncio.create_task(bridge_desktop(guest, playback))]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
      task.result()
  finally:
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if process.returncode is None:
      try:
        process.terminate()
        await asyncio.wait_for(process.communicate(), 2)
      except TimeoutError:
        process.kill()
        await process.communicate()
      except ProcessLookupError:
        await process.wait()
