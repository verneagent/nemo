"""Local WebRTC adapter for Doubao desktop calls.

The caller owns the Guest and must provide a Doubao-only playback track.
Never use system loopback or the virtual microphone as the return track.
"""

import asyncio
import json
import logging
from pathlib import Path
from collections.abc import Callable

from aiortc import RTCDataChannel, MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from av import AudioResampler

from .coding_agent import VoiceBridge, VoiceProgress
from .doubao_pcm import stereo_pcm
from .turn import TurnEvent, VoiceMediaEndedEvent, VoiceMediaStartedEvent

_Emit = Callable[[TurnEvent], None]


def conversation_id(session: str) -> str:
  """Resolve the ACP UUID against the CLI's local two-way conversation index."""
  if session.isascii() and session.isdecimal():
    return session
  root = Path.home() / "Library/Application Support/doubao_cli/doubao-cli-pc-login"
  ids: list[str] = []
  for path in root.glob("*/db_storage.json"):
    try:
      values = json.loads(path.read_bytes())["values"]
      entry = values.get(f"acp:session:{session}")
      if entry is None:
        continue
      record = json.loads(json.loads(entry))
      cid = record["conversationId"]
      if (record["id"] == session and isinstance(cid, str) and cid.isascii() and cid.isdecimal()
          and json.loads(values[f"acp:conversation:{cid}"]) == session):
        ids.append(cid)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
      logging.getLogger(__name__).warning("Could not read Doubao session index (%s)", type(exc).__name__)
      raise RuntimeError("无法读取豆包 CLI 会话映射。") from exc
  if len(ids) != 1:
    raise RuntimeError("无法唯一确认豆包 CLI 对话，请先在当前群和豆包完成一轮文字对话。")
  return ids[0]


async def _pump(remote: MediaStreamTrack, write: Callable[[bytes], None], *, native_pcm: bool = False) -> None:
  rate = 16000 if native_pcm else 48000
  converter = AudioResampler(format="s16", layout="mono", rate=rate, frame_size=rate // 50)
  while True:
    for frame in converter.resample(await remote.recv()):
      pcm = bytes(frame.planes[0])[:frame.samples * 2]
      write(pcm if native_pcm else stereo_pcm(pcm))


async def _avatar_stream(channel: RTCDataChannel, helper: str, cid: str) -> None:
  """Keep video optional. A stalled or unavailable window cannot stop audio."""
  while channel.readyState == "connecting":
    await asyncio.sleep(0.05)
  delay = 0.5
  while channel.readyState == "open":
    process = None
    try:
      process = await asyncio.create_subprocess_exec(
        helper, "--avatar", cid, stdout=asyncio.subprocess.PIPE,
      )
      pipe = process.stdout
      assert pipe is not None
      while channel.readyState == "open":
        async with asyncio.timeout(5):
          length = int.from_bytes(await pipe.readexactly(4), "big")
          if not 0 < length <= 49152:
            raise ValueError("invalid avatar frame size")
          frame = await pipe.readexactly(length)
        if channel.bufferedAmount == 0 and channel.readyState == "open":
          channel.send(frame)
          delay = 0.5
    except (OSError, EOFError, ValueError) as exc:
      logging.getLogger(__name__).warning(
        "Doubao avatar interrupted (%s), retrying in %.1fs", type(exc).__name__, delay)
    finally:
      if process is not None and process.returncode is None:
        try:
          process.kill()
        except ProcessLookupError:
          logging.getLogger(__name__).debug("Avatar helper already stopped")
        await process.communicate()
    if channel.readyState != "open":
      return
    # Relaunch only the window reader. Each launch verifies the call ID again.
    await asyncio.sleep(delay)
    delay = min(delay * 2, 8.0)


async def exchange(guest: VoiceBridge, playback: MediaStreamTrack, write: Callable[[bytes], None],
                   emit: _Emit | None = None, avatar: tuple[str, str] | None = None, *,
                   native_pcm: bool = False) -> None:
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
  video = None
  started = False
  failed = True
  try:
    offer = await guest.offer()
    async with asyncio.timeout(20):
      await peer.setRemoteDescription(RTCSessionDescription(offer, "offer"))
      remote = next((r.track for r in peer.getReceivers() if r.track and r.track.kind == "audio"), None)
      if remote is None:
        raise RuntimeError("Guest did not offer audio")
      peer.addTrack(playback)
      if avatar and peer.sctp is not None:
        video = peer.createDataChannel("doubao-avatar", ordered=False, maxRetransmits=0)
      await peer.setLocalDescription(await peer.createAnswer())
      await guest.answer(peer.localDescription.sdp)
      if emit:
        await guest.set_progress(VoiceProgress("listening"))
        emit(VoiceMediaStartedEvent())
        started = True
    tasks = [asyncio.create_task(coro) for coro in (
      _pump(remote, write, native_pcm=native_pcm), guest.wait_closed(), ended.wait())]
    audio_tasks = tasks.copy()
    if video and avatar:
      tasks.append(asyncio.create_task(_avatar_stream(video, *avatar)))
    done, _ = await asyncio.wait(audio_tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
      task.result()
    if ended.is_set():
      raise RuntimeError("Desktop audio disconnected")
    failed = False
  finally:
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    playback.remove_listener("ended", ended.set)
    playback.stop()
    await peer.close()
    if started and emit:
      emit(VoiceMediaEndedEvent(incomplete=failed))


async def bridge_desktop(guest: VoiceBridge, playback: MediaStreamTrack, emit: _Emit | None = None,
                         avatar: tuple[str, str] | None = None) -> None:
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

    await exchange(guest, playback, write, emit, avatar)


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


class _NativePlayback(_Playback):
  """Local pipe. High bit marks a cut through the given reply, otherwise 10 ms PCM."""

  CUT = 1 << 31

  def __init__(self):
    super().__init__(24000)
    self.turn = -1
    self.discarded = 0
    self.cut_through = -1

  def _cut(self, turn: int) -> None:
    if turn < self.turn or turn <= self.cut_through:
      return
    self.cut_through = turn
    while not self.frames.empty():
      self.frames.get_nowait()

  def _accept_turn(self, turn: int) -> bool:
    if turn <= self.cut_through or turn < self.turn:
      self.discarded += 1
      return False
    if turn > self.turn:
      while not self.frames.empty():
        self.frames.get_nowait()
      self.turn = turn
    return True

  async def drain(self, pipe: asyncio.StreamReader) -> None:
    pts = 0
    pending = b""
    try:
      while True:
        async with asyncio.timeout(3):
          packet = await pipe.readexactly(4 + self.samples * 2)
        turn = int.from_bytes(packet[:4], "little")
        if turn & self.CUT:
          self._cut(turn & ~self.CUT)
          if self.turn <= self.cut_through:
            pending = b""
          continue
        previous = self.turn
        if not self._accept_turn(turn):
          continue
        if previous != self.turn or not pending:
          pending = packet[4:]
          continue
        if self.frames.full():
          self.frames.get_nowait()
        self.frames.put_nowait((pts, pending + packet[4:]))
        pending = b""
        pts += self.samples
    except asyncio.IncompleteReadError as exc:
      raise RuntimeError("Native audio helper exited") from exc
    finally:
      self.stop()


async def run_desktop(guest: VoiceBridge, helper: str, *, session: str | None = None,
                      emit: _Emit | None = None) -> None:
  """A session starts a managed call. Only the offline probe uses an existing call."""
  if session is None or emit is None:
    cid = await asyncio.to_thread(conversation_id, session) if session is not None else None
    await _run_audio(guest, helper, cid, emit)
    return
  from .doubao_transcript import DesktopTranscript
  cid = await asyncio.to_thread(conversation_id, session)
  transcript = DesktopTranscript(cid, emit)
  await transcript.prepare()
  try:
    await _run_audio(guest, helper, cid, transcript.capture)
  finally:
    await transcript.finish()


async def _run_audio(guest: VoiceBridge, helper: str, session: str | None, emit: _Emit | None) -> None:
  args = [session] if session is not None else []
  process = await asyncio.create_subprocess_exec(helper, *args, stdout=asyncio.subprocess.PIPE)
  tasks: list[asyncio.Task[None]] = []
  try:
    pipe = process.stdout
    assert pipe is not None
    async with asyncio.timeout(25):
      header = await pipe.readline()
    if session is not None:
      errors = {
        b"error=accessibility": "请在 macOS 辅助功能中允许 Nemo 采集器控制豆包。",
        b"error=device": "无法切换至 BlackHole 2ch，请检查音频设备。",
        b"error=route": "无法确认 BlackHole 2ch 输入独占。请检查 Lark 等应用是否选用了实体麦克风。",
        b"error=busy": "已有豆包通话或采集器正在运行。",
        b"error=conversation": "无法定位豆包桌面端对应对话或电话按钮，请检查登录和窗口状态。",
        b"error=dial": "豆包桌面端未响应拨号操作。",
        b"error=verify": "未能确认豆包语音浮窗的会话和音频输入。",
      }
      if header.strip() in errors:
        raise RuntimeError(errors[header.strip()])
      prefix = f"cid={session} ".encode()
      if not header.startswith(prefix):
        raise RuntimeError("未确认同一豆包通话。请检查采集器版本和系统音频录制权限。")
      header = header[len(prefix):]
    if header not in (b"48000\n", b"44100\n"):
      raise RuntimeError("No supported Doubao process audio stream")
    playback = _Playback(int(header))
    tasks = [asyncio.create_task(playback.drain(pipe)),
             asyncio.create_task(bridge_desktop(guest, playback, emit, (helper, session) if session else None))]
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
        await asyncio.wait_for(process.communicate(), 10)
      except TimeoutError:
        logging.getLogger(__name__).warning("Desktop cleanup timed out, check microphone routing")
        process.kill()
        await process.communicate()
      except ProcessLookupError:
        await process.wait()
