"""Two local WebRTC peers and a network-denied synthetic OmniAV child."""
import asyncio
import sys
from unittest.mock import AsyncMock

import numpy as np
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from nemo.doubao_desktop import _Playback, exchange


class Marker(AudioStreamTrack):
  async def recv(self):
    frame = await super().recv()
    time = frame.pts / frame.sample_rate
    frequency = 1000 if .5 <= time < 1.5 else 500
    phase = np.arange(frame.samples) * (2 * np.pi * frequency / frame.sample_rate)
    frame.planes[0].update(np.int16(9000 * np.sin(phase)).tobytes())
    return frame


async def main(helper):
  peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
  peer.addTrack(Marker())
  guest = AsyncMock()
  leave = asyncio.Event()
  guest.wait_closed.side_effect = leave.wait

  async def answer(sdp):
    await peer.setRemoteDescription(RTCSessionDescription(sdp, "answer"))

  guest.answer.side_effect = answer
  await peer.setLocalDescription(await peer.createOffer())
  guest.offer.return_value = peer.localDescription.sdp
  child = await asyncio.create_subprocess_exec(
    "/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", helper, "--webrtc",
    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
  playback = _Playback(24000)
  tasks = []
  try:
    async with asyncio.timeout(8):
      if await child.stdout.readline() != b"ready\n":
        raise RuntimeError("Native media fixture not ready")
      tasks.append(asyncio.create_task(playback.drain(child.stdout)))
      tasks.append(asyncio.create_task(exchange(guest, playback, child.stdin.write, native_pcm=True)))
      while not peer.remoteDescription:
        await asyncio.sleep(.01)
      track = peer.getReceivers()[0].track
      observed = []
      for _ in range(105):
        frame = await track.recv()
        pcm = frame.to_ndarray().reshape(-1, 2)[:, 0]
        observed.append(round(np.argmax(abs(np.fft.rfft(pcm))) * frame.sample_rate / len(pcm))
                        if np.std(pcm) > 500 else 0)
      print("Return frames at 2 kHz:", observed.count(2000))
      if any(observed[:12] + observed[-12:]) or observed.count(2000) < 35:
        raise RuntimeError("Return tone or silence control failed")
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


if __name__ == "__main__":
  asyncio.run(main(sys.argv[1]))
