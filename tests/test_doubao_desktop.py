"""Local WebRTC peers, no real meeting, microphone or account."""
import asyncio
from unittest.mock import AsyncMock

import pytest


def test_guest_and_desktop_stream_simultaneously():
  rtc = pytest.importorskip("aiortc")
  np = pytest.importorskip("numpy")
  from nemo.doubao_desktop import exchange

  class Tone(rtc.AudioStreamTrack):
    def __init__(self, frequency):
      super().__init__()
      self.frequency = frequency

    async def recv(self):
      frame = await super().recv()
      t = np.arange(frame.samples) / frame.sample_rate
      frame.planes[0].update(np.int16(9000 * np.sin(2 * np.pi * self.frequency * t)).tobytes())
      return frame

  def peak(data, rate):
    return np.argmax(abs(np.fft.rfft(data))) * rate / len(data)

  async def run():
    client = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    client.addTrack(Tone(500))
    client.createDataChannel("oai-events")
    await client.setLocalDescription(await client.createOffer())
    guest = AsyncMock()
    guest.offer.return_value = client.localDescription.sdp
    leave = asyncio.Event()
    guest.wait_closed.side_effect = leave.wait

    async def answer(sdp):
      await client.setRemoteDescription(rtc.RTCSessionDescription(sdp, "answer"))

    guest.answer.side_effect = answer
    playback = Tone(1000)
    chunks = []
    call = asyncio.create_task(exchange(guest, playback, chunks.append))
    try:
      while len(chunks) < 10:
        if call.done():
          await call
        await asyncio.sleep(.02)
      stereo = np.frombuffer(chunks[-1], dtype="<i2").reshape(960, 2)
      assert np.array_equal(stereo[:, 0], -stereo[:, 1])
      assert peak(stereo[:, 0], 48000) == 500
      remote = client.getReceivers()[0].track
      for _ in range(8):
        frame = await remote.recv()
      channel = frame.to_ndarray().reshape(-1, 2)[:, 0]
      assert peak(channel, frame.sample_rate) == 1000
      leave.set()
      await call
      assert playback.readyState == "ended"
    finally:
      call.cancel()
      await asyncio.gather(call, return_exceptions=True)
      await client.close()

  asyncio.run(asyncio.wait_for(run(), 10))


def test_desktop_never_uses_default_speaker(monkeypatch):
  pytest.importorskip("aiortc")
  sd = pytest.importorskip("sounddevice")
  from nemo.doubao_desktop import bridge_desktop

  monkeypatch.setattr(sd, "query_devices", lambda **kw: {"name": "Physical microphone"})
  monkeypatch.setattr(sd, "RawOutputStream", lambda **kw: pytest.fail("opened audio"))
  with pytest.raises(RuntimeError, match="BlackHole"):
    asyncio.run(bridge_desktop(AsyncMock(), AsyncMock()))


def test_desktop_closes_on_setup_error():
  rtc = pytest.importorskip("aiortc")
  from nemo.doubao_desktop import exchange

  guest = AsyncMock()
  guest.offer.side_effect = RuntimeError("no guest")
  track = rtc.AudioStreamTrack()
  with pytest.raises(RuntimeError, match="no guest"):
    asyncio.run(exchange(guest, track, lambda chunk: pytest.fail("unexpected audio")))
  assert track.readyState == "ended"


@pytest.mark.parametrize("rate", [44100, 48000])
def test_process_audio_bounds_latency_and_reports_disconnect(rate):
  pytest.importorskip("aiortc")
  np = pytest.importorskip("numpy")
  from nemo.doubao_desktop import _Playback

  async def run():
    track = _Playback(rate)
    reader = asyncio.StreamReader()
    reader.feed_data(np.repeat(np.arange(8, dtype="<f4") / 8, rate // 50).tobytes())
    task = asyncio.create_task(track.drain(reader))
    await asyncio.sleep(0)
    frame = await track.recv()
    assert frame.samples == rate // 50
    assert frame.pts == 3 * frame.samples
    assert frame.time_base * rate == 1
    assert np.all(frame.to_ndarray() == int(32767 * 3 / 8))
    reader.feed_eof()
    with pytest.raises(RuntimeError, match="helper exited"):
      await task
    assert track.readyState == "ended"

  asyncio.run(run())


def test_missing_process_cannot_start_guest():
  pytest.importorskip("aiortc")
  from nemo.doubao_desktop import run_desktop

  guest = AsyncMock()
  with pytest.raises(RuntimeError, match="No supported"):
    asyncio.run(run_desktop(guest, "/usr/bin/false"))
  guest.offer.assert_not_called()
