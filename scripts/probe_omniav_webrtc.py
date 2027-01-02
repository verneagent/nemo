"""Two local WebRTC peers and a network-denied synthetic OmniAV child."""
import asyncio
import sys
from unittest.mock import AsyncMock

import numpy as np
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from nemo.doubao_desktop import _NativePlayback, exchange


class Marker(AudioStreamTrack):
  def __init__(self, control):
    super().__init__()
    self.control = control

  async def recv(self):
    frame = await super().recv()
    time = frame.pts / frame.sample_rate
    frequency = 1000 if not self.control and .5 <= time < 1.5 else 500
    phase = np.arange(frame.samples) * (2 * np.pi * frequency / frame.sample_rate)
    frame.planes[0].update(np.int16(9000 * np.sin(phase)).tobytes())
    return frame


async def run_peer(helper, control, ready, stopped):
  peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
  peer.addTrack(Marker(control))
  guest = AsyncMock()
  leave = asyncio.Event()
  guest.wait_closed.side_effect = leave.wait

  async def answer(sdp):
    await peer.setRemoteDescription(RTCSessionDescription(sdp, "answer"))

  guest.answer.side_effect = answer
  await peer.setLocalDescription(await peer.createOffer())
  guest.offer.return_value = peer.localDescription.sdp
  child = await asyncio.create_subprocess_exec(
    "/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", helper,
    "--webrtc-control" if control else "--webrtc",
    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
  playback = _NativePlayback()
  tasks = []
  try:
    async with asyncio.timeout(8):
      if await child.stdout.readline() != b"ready\n":
        raise RuntimeError("Native media fixture not ready")
      await ready.wait()
      tasks.append(asyncio.create_task(playback.drain(child.stdout)))
      tasks.append(asyncio.create_task(exchange(guest, playback, child.stdin.write, native_pcm=True)))
      while not peer.remoteDescription:
        await asyncio.sleep(.01)
      track = peer.getReceivers()[0].track
      observed = []
      stopped_at = 0
      for _ in range(48 if control else 105):
        frame = await track.recv()
        if not stopped.is_set():
          stopped_at = len(observed) + 1
        pcm = frame.to_ndarray().reshape(-1, 2)[:, 0]
        observed.append(max(1, round(np.argmax(abs(np.fft.rfft(pcm))) * frame.sample_rate / len(pcm)))
                        if np.std(pcm) > 500 else 0)
      print("Control" if control else "Signal", "return frames at 2 kHz:", observed.count(2000))
      if control and any(observed):
        raise RuntimeError("Unexpected audio in the control peer")
      if not control and (any(observed[:12] + observed[-12:]) or observed.count(2000) < 35):
        raise RuntimeError("Return tone or silence control failed")
      if not control and (not stopped.is_set() or observed[stopped_at:].count(2000) < 3):
        raise RuntimeError("No sustained marker after the control process exited")
      if playback.turn != 2 or playback.cut_through != 1 or playback.discarded != 22:
        raise RuntimeError("Unexpected reply transition or late packet count")
      leave.set()
      await tasks[1]
      child.stdin.close()
      if await child.wait():
        raise RuntimeError("Native verification failed")
  finally:
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await peer.close()
    if child.returncode is None:
      child.kill()
      await child.wait()
  if control:
    stopped.set()


async def main(helper):
  ready = asyncio.Barrier(2)
  stopped = asyncio.Event()
  async with asyncio.TaskGroup() as group:
    for control in (False, True):
      group.create_task(run_peer(helper, control, ready, stopped))


if __name__ == "__main__":
  asyncio.run(main(sys.argv[1]))
