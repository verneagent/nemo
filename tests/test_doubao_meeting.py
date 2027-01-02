"""Offline Seeduplex protocol and local WebRTC tests."""
import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pytest

from nemo.doubao_agent import DoubaoCodingAgent, _environment


def test_personal_login_cannot_enable_a_paid_provider(monkeypatch):
  agent = DoubaoCodingAgent()
  monkeypatch.delenv("NEMO_SEEDUPLEX_API_KEY", raising=False)
  monkeypatch.setenv("NEMO_DOUBAO_VOICE", "seeduplex")
  assert not agent.supports_voice()
  monkeypatch.setenv("NEMO_SEEDUPLEX_API_KEY", "test")
  assert "NEMO_SEEDUPLEX_API_KEY" not in _environment()
  monkeypatch.setenv("NEMO_DOUBAO_VOICE", "codex")
  assert not agent.supports_voice()


class Socket:
  def __init__(self):
    self.incoming = asyncio.Queue()
    self.chunks = 0
    self.sent = []

  def push(self, kind, **kwargs):
    self.incoming.put_nowait(json.dumps(dict(type=kind, **kwargs)))

  async def recv(self):
    return await self.incoming.get()

  async def send(self, message):
    event = json.loads(message)
    if event["type"] == "input_audio_buffer.append":
      assert len(base64.b64decode(event["audio"])) == 640
      self.chunks += 1
      return
    self.sent.append(event)
    if event["type"] == "session.create":
      self.push("session.created")
    if event["type"] == "session.close":
      self.push("session.closed")


def test_real_peer_streams_during_tool_and_playback_then_interrupts():
  pytest.importorskip("aiortc")
  from nemo import doubao_voice as voice

  async def exercise():
    guest = voice.RTCPeerConnection(voice.RTCConfiguration(iceServers=[]))
    guest.addTrack(voice.AudioStreamTrack())
    ch = guest.createDataChannel("oai-events")
    signals = []
    ch.on("message", lambda msg: signals.append(json.loads(msg)["type"]))
    await guest.setLocalDescription(await guest.createOffer())
    bridge = AsyncMock()
    bridge.offer.return_value = guest.localDescription.sdp
    leave = asyncio.Event()
    bridge.wait_closed.side_effect = leave.wait

    async def answer(sdp):
      await guest.setRemoteDescription(voice.RTCSessionDescription(sdp, "answer"))

    bridge.answer.side_effect = answer
    release = asyncio.Event()
    questions = []

    async def ask(q):
      questions.append(q)
      await release.wait()
      return "蓝鲸"

    ws = Socket()
    events = []
    call = asyncio.create_task(voice._stream(ws, bridge, events.append, ask))
    try:
      while ws.chunks < 4 or ch.readyState != "open":
        if call.done():
          await call
        await asyncio.sleep(.02)
      assert ws.sent[0]["session"]["model"] == "1.2.6.1"
      initial = ws.chunks
      item = {"name": "ask_doubao", "call_id": "x", "arguments": '{"question":"动物？"}'}
      ws.push("response.function_call_arguments.done", items=[item, item])
      ws.push("response.output_audio.started")
      tone = b"\x00\x28"*24 + b"\x00\xd8"*24
      chunk = base64.b64encode(tone*1500).decode()
      ws.push("response.output_audio.delta", delta=chunk)
      remote = guest.getReceivers()[0].track

      async def loud():
        frame = await remote.recv()
        return max(memoryview(bytes(frame.planes[0])[:frame.samples*4]).cast("h")) > 500

      while not await loud():
        pass
      assert ws.chunks > initial and questions == ["动物？"]
      ws.push("conversation.item.input_audio_transcription.started")
      ws.push("response.output_audio.delta", delta=chunk)
      for _ in range(24):
        await loud()
      assert not await loud()
      assert "output_audio_buffer.stopped" in signals
      release.set()
      while len(ws.sent) < 2:
        await asyncio.sleep(.01)
      assert ws.sent[1]["items"][0]["content"][0]["text"] == "蓝鲸"
      assert ws.sent[1]["items"][0]["call_id"] == "x"
      leave.set()
      await call
      assert events[-1] == voice.VoiceMediaEndedEvent()
      assert ws.sent[-1]["type"] == "session.close"
    finally:
      call.cancel()
      await asyncio.gather(call, return_exceptions=True)
      await guest.close()

  asyncio.run(asyncio.wait_for(exercise(), 12))
