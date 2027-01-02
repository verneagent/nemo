"""Local WebRTC peers, no real meeting, microphone or account."""
import asyncio
from unittest.mock import ANY, AsyncMock

import pytest


def test_avatar_stream_reopens_after_window_disappears(tmp_path):
  pytest.importorskip("aiortc")
  from nemo.doubao_desktop import _avatar_stream

  helper = tmp_path / "reader"
  helper.write_text("""#!/bin/sh
    test "$1" = "--avatar" && test "$2" = "123" || exit 2
    if test -f "$0.started"; then
      printf '\\000\\000\\000\\003new'
    else
      touch "$0.started"
      printf '\\000\\000\\000\\003old'
      exit 5
    fi
  """)
  helper.chmod(0o700)
  frames = []

  class Channel:
    readyState = "open"
    bufferedAmount = 0

    def send(self, data):
      frames.append(data)
      if data == b"new":
        self.readyState = "closed"

  async def run():
    await asyncio.wait_for(_avatar_stream(Channel(), str(helper), "123"), 4)

  asyncio.run(run())
  assert frames == [b"old", b"new"]


@pytest.mark.parametrize("native_pcm", [False, True])
def test_guest_and_desktop_stream_simultaneously(tmp_path, native_pcm):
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
    frames = asyncio.Queue()

    @client.on("datachannel")
    def accept(channel):
      assert channel.label == "doubao-avatar"
      channel.on("message", frames.put_nowait)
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
    from nemo.turn import VoiceMediaStartedEvent, VoiceMediaEndedEvent
    events = []
    helper = tmp_path / "avatar"
    helper.write_text("#!/bin/sh\nprintf '\\000\\000\\000\\003jpg'\n")
    helper.chmod(0o700)
    call = asyncio.create_task(exchange(guest, playback, chunks.append, events.append, (str(helper), "123"),
                                        native_pcm=native_pcm))
    try:
      while len(chunks) < 10:
        if call.done():
          await call
        await asyncio.sleep(.02)
      if native_pcm:
        assert all(len(chunk) == 640 for chunk in chunks)
        assert peak(np.frombuffer(chunks[-1], dtype="<i2"), 16000) == 500
      else:
        stereo = np.frombuffer(chunks[-1], dtype="<i2").reshape(960, 2)
        assert np.array_equal(stereo[:, 0], -stereo[:, 1])
        assert peak(stereo[:, 0], 48000) == 500
      remote = client.getReceivers()[0].track
      for _ in range(8):
        frame = await remote.recv()
      channel = frame.to_ndarray().reshape(-1, 2)[:, 0]
      assert peak(channel, frame.sample_rate) == 1000
      assert await asyncio.wait_for(frames.get(), 2) == b"jpg"
      leave.set()
      await call
      assert events == [VoiceMediaStartedEvent(), VoiceMediaEndedEvent()]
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


@pytest.fixture
def desktop_agent(monkeypatch, tmp_path):
  pytest.importorskip("aiortc")
  pytest.importorskip("numpy")
  pytest.importorskip("sounddevice")
  from nemo.doubao_agent import DoubaoCodingAgent

  monkeypatch.setattr("nemo.doubao_transcript.export_history", lambda cid: [])
  agent = DoubaoCodingAgent()
  helper = tmp_path / "capture"
  helper.touch(mode=0o700)
  monkeypatch.setattr(agent, "_desktop_helper", lambda: helper)
  monkeypatch.setenv("NEMO_DOUBAO_VOICE", "desktop")
  monkeypatch.delenv("NEMO_SEEDUPLEX_API_KEY", raising=False)
  agent._session_id = "12345"
  return agent


def test_personal_desktop_routes_to_active_session(desktop_agent, monkeypatch):
  from nemo import doubao_desktop
  capture = AsyncMock()
  monkeypatch.setattr(doubao_desktop, "run_desktop", capture)
  guest, emit = AsyncMock(), [].append
  assert desktop_agent.supports_voice()
  asyncio.run(desktop_agent.run_voice(guest, emit))
  capture.assert_awaited_once_with(guest, str(desktop_agent._desktop_helper()), session="12345", emit=ANY)
  assert not desktop_agent._voice_active and desktop_agent._turn is None


def test_control_paid_only_gate_rejects_personal_desktop(desktop_agent, monkeypatch):
  import os
  monkeypatch.setattr(desktop_agent, "supports_voice", lambda: (
    os.getenv("NEMO_DOUBAO_VOICE") == "seeduplex" and bool(os.getenv("NEMO_SEEDUPLEX_API_KEY"))))
  assert not desktop_agent.supports_voice()
  with pytest.raises(RuntimeError, match="语音模式"):
    asyncio.run(desktop_agent.run_voice(AsyncMock(), [].append))


@pytest.mark.parametrize("header", [b"48000\n", b"cid=123456 48000\n", b""])
def test_unverified_call_cannot_receive_meeting_audio(desktop_agent, monkeypatch, header):
  from unittest.mock import Mock
  process = Mock(returncode=None, communicate=AsyncMock())
  process.stdout.readline = AsyncMock(return_value=header)
  spawn = AsyncMock(return_value=process)
  monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
  guest = AsyncMock()
  with pytest.raises(RuntimeError, match="未确认"):
    asyncio.run(desktop_agent.run_voice(guest, [].append))
  assert spawn.await_args.args[-1] == "12345"
  process.terminate.assert_called_once()
  process.communicate.assert_awaited_once()
  guest.offer.assert_not_called()
  assert not desktop_agent._voice_active and desktop_agent._turn is None


def test_acp_session_requires_reverse_mapping(tmp_path, monkeypatch):
  pytest.importorskip("aiortc")
  import json
  from nemo.doubao_desktop import conversation_id
  monkeypatch.setenv("HOME", str(tmp_path))
  path = tmp_path / "Library/Application Support/doubao_cli/doubao-cli-pc-login/account/db_storage.json"
  path.parent.mkdir(parents=True)
  index = {"acp:session:abc": json.dumps(json.dumps({"id": "abc", "conversationId": "456"})),
           "acp:conversation:456": json.dumps("abc")}
  path.write_text(json.dumps({"values": index}))
  assert conversation_id("abc") == "456"
  index["acp:conversation:456"] = json.dumps("another")
  path.write_text(json.dumps({"values": index}))
  with pytest.raises(RuntimeError, match="唯一"):
    conversation_id("abc")


def test_installed_helper_enables_after_plain_restart(desktop_agent, monkeypatch):
  monkeypatch.delenv("NEMO_DOUBAO_VOICE")
  assert desktop_agent.supports_voice()
  desktop_agent._desktop_helper().unlink()
  assert not desktop_agent.supports_voice()


def test_control_explicit_mode_only_loses_voice_after_restart(desktop_agent, monkeypatch):
  import os
  monkeypatch.delenv("NEMO_DOUBAO_VOICE")
  installed = desktop_agent.supports_voice
  monkeypatch.setattr(desktop_agent, "supports_voice",
                      lambda: os.getenv("NEMO_DOUBAO_VOICE") == "desktop" and installed())
  assert not desktop_agent.supports_voice()


def test_dial_failure_reports_permission_and_reaps_helper(desktop_agent, monkeypatch):
  from unittest.mock import Mock
  process = Mock(returncode=None, communicate=AsyncMock())
  process.stdout.readline = AsyncMock(return_value=b"error=accessibility\n")
  monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
  guest = AsyncMock()
  with pytest.raises(RuntimeError, match="辅助功能"):
    asyncio.run(desktop_agent.run_voice(guest, [].append))
  guest.answer.assert_not_called()
  process.terminate.assert_called_once()
  process.communicate.assert_awaited_once()


@pytest.fixture(scope="module")
def playback_policy(tmp_path_factory):
  import subprocess
  import sys
  from pathlib import Path
  if sys.platform != "darwin":
    pytest.skip("macOS Core Audio")
  binary = tmp_path_factory.mktemp("doubao-playback") / "policy"
  scripts = Path(__file__).resolve().parents[1] / "scripts"
  subprocess.run([
    "clang", "-fobjc-arc", "-Wall", "-Werror", "-mmacosx-version-min=14.2",
    "-framework", "Foundation", "-framework", "AppKit", "-framework", "ApplicationServices",
    "-framework", "CoreAudio", "-framework", "ScreenCaptureKit",
    "-I", str(scripts), "-x", "objective-c", "-", "-o", str(binary),
  ], input="""
    #define main captureMain
    #include "doubao_capture.m"
    #undef main
    int main(int argc, char **argv) {
      @autoreleasepool {
        expectedCID = argc == 2 ? [NSString stringWithUTF8String:argv[1]] : nil;
        CATapDescription *tap = playbackTap(42);
        assert(tap.privateTap && [tap.processes isEqual:@[@42]]);
        puts(tap.muteBehavior == CATapMuted ? "capture-only" : "local-playback");
      }
    }
  """, text=True, check=True)
  return binary


def test_meeting_tap_suppresses_local_doubao_output(playback_policy):
  import subprocess
  assert subprocess.check_output([playback_policy, "12345"]).strip() == b"capture-only"


def test_control_without_managed_session_tap_keeps_local_playback(playback_policy):
  import subprocess
  assert subprocess.check_output([playback_policy]).strip() == b"local-playback"


@pytest.fixture
def native_call_helper(tmp_path):
  import subprocess
  import sys
  from pathlib import Path
  if sys.platform != "darwin":
    pytest.skip("macOS call helper")
  binary = tmp_path / "test-call"
  subprocess.run(["clang", "-fobjc-arc", "-Wall", "-Werror", "-framework", "Foundation",
                  str(Path(__file__).with_name("doubao_call.m")), "-o", str(binary)], check=True)
  return binary


def test_native_call_cleanup(native_call_helper):
  import subprocess
  subprocess.run([native_call_helper], check=True)


def test_control_acknowledged_press_without_audio_times_out(native_call_helper):
  import subprocess
  subprocess.run([native_call_helper, "--press-only"], check=True)


@pytest.fixture(scope="module")
def desktop_controls(tmp_path_factory):
  import subprocess
  import sys
  from pathlib import Path
  if sys.platform != "darwin":
    pytest.skip("macOS accessibility controls")
  binary = tmp_path_factory.mktemp("controls") / "controls"
  subprocess.run(["clang", "-fobjc-arc", "-Wall", "-Werror", "-framework", "Foundation",
                  "-framework", "ApplicationServices", str(Path(__file__).with_name("doubao_controls.m")),
                  "-o", str(binary)], check=True)
  return binary


def test_sidebar_retry_switches_after_ignored_press(desktop_controls):
  import subprocess
  subprocess.run([desktop_controls, "--retry"], check=True)


def test_control_sidebar_repeated_press_stays_on_old_conversation(desktop_controls):
  import subprocess
  assert subprocess.run([desktop_controls, "--press-only"]).returncode == 3


def test_sidebar_value_selects_only_exact_conversation(desktop_controls):
  import subprocess
  subprocess.run([desktop_controls], check=True)


def test_control_url_only_misses_sidebar_value(desktop_controls):
  import subprocess
  subprocess.run([desktop_controls, "--hide-ax-value"], check=True)


def test_control_unresponsive_close_cannot_report_verified(native_call_helper):
  import subprocess
  result = subprocess.run([native_call_helper, "--stuck"], capture_output=True, check=True)
  assert b"verified" not in result.stdout


def test_desktop_live_and_final_transcript(monkeypatch):
  pytest.importorskip("aiortc")
  from nemo import doubao_desktop, doubao_transcript
  from nemo.turn import VoiceMediaStartedEvent, VoiceMediaEndedEvent, VoiceTranscriptEvent
  old = [("old", "private")]
  live = old + [("hello", "hi")]
  final = old + [("hello", "hi there"), ("again", "ok")]
  snapshots = iter([old.copy(), live, final])
  monkeypatch.setattr(doubao_transcript, "export_history", lambda cid: next(snapshots))
  events = []

  async def audio(guest, helper, cid, emit):
    emit(VoiceMediaStartedEvent())
    async with asyncio.timeout(5):
      while len(events) < 3:
        await asyncio.sleep(.02)
    emit(VoiceMediaEndedEvent())

  monkeypatch.setattr(doubao_desktop, "_run_audio", audio)
  asyncio.run(doubao_desktop.run_desktop(AsyncMock(), "helper", session="123", emit=events.append))
  assert events == [
    VoiceMediaStartedEvent(),
    VoiceTranscriptEvent("user", "hello", False, "doubao-1"),
    VoiceTranscriptEvent("assistant", "hi", False, "doubao-1"),
    VoiceTranscriptEvent("user", "hello", True, "doubao-1"),
    VoiceTranscriptEvent("assistant", "hi there", True, "doubao-1"),
    VoiceTranscriptEvent("user", "again", True, "doubao-2"),
    VoiceTranscriptEvent("assistant", "ok", True, "doubao-2"),
    VoiceMediaEndedEvent(),
  ]


def test_control_audio_only_without_desktop_sync(monkeypatch):
  pytest.importorskip("aiortc")
  from nemo import doubao_desktop, doubao_transcript
  from nemo.turn import VoiceMediaStartedEvent, VoiceMediaEndedEvent
  snapshots = iter([[], [("hello", "hi")]])
  monkeypatch.setattr(doubao_transcript, "export_history", lambda cid: next(snapshots))
  monkeypatch.setattr(doubao_transcript.DesktopTranscript, "update", lambda *a, **kw: None)
  events = []

  async def audio(guest, helper, cid, emit):
    emit(VoiceMediaStartedEvent())
    emit(VoiceMediaEndedEvent())

  monkeypatch.setattr(doubao_desktop, "_run_audio", audio)
  asyncio.run(doubao_desktop.run_desktop(AsyncMock(), "helper", session="123", emit=events.append))
  assert events == [VoiceMediaStartedEvent(), VoiceMediaEndedEvent()]


def test_no_replay_on_missing_or_changed_history():
  from nemo.doubao_transcript import DesktopTranscript
  events = []
  sync = DesktopTranscript("123", events.append)
  sync.update([("private", "history")], final=False)
  sync.history = [("old", "history")]
  sync.update([("private", "history")], final=True)
  assert not events and sync.history is None


def _replay_doubao_corrections():
  from nemo.doubao_transcript import DesktopTranscript
  events = []
  sync = DesktopTranscript("123", events.append)
  old = [("private", "before call")]
  sync.history = old.copy()
  sync.update(old + [("你好呀。", "")], final=False)
  sync.update([("different", "private")], final=False)
  sync.update(old + [("你好呀！", "你好"), ("帮我看看", "")], final=False)
  sync.update(old + [("你好呀！", "你好"), ("帮我看看文档", "可以")], final=True)
  return [(e.role, e.text) for e in events if e.final]


def test_doubao_corrected_query_keeps_following_turns():
  assert _replay_doubao_corrections() == [
    ("user", "你好呀！"), ("assistant", "你好"), ("user", "帮我看看文档"), ("assistant", "可以"),
  ]


def test_control_doubao_strict_query_match_loses_following_turns(monkeypatch):
  from nemo.doubao_transcript import DesktopTranscript
  matches = DesktopTranscript._matches_history
  monkeypatch.setattr(DesktopTranscript, "_matches_history", lambda self, rows:
                      matches(self, rows) and (not self.query or rows[len(self.history)][0] == self.query))
  assert not _replay_doubao_corrections()


def test_lark_following_default_blocks_dial_and_restores_input(native_call_helper):
  import subprocess
  subprocess.run([native_call_helper, "--route"], check=True)


def test_control_without_route_check_dials_on_shared_input(native_call_helper):
  import subprocess
  subprocess.run([native_call_helper, "--no-guard"], check=True)


def test_native_route_policy(tmp_path):
  _run_native_routes(tmp_path)


def test_control_private_tap_without_running_flag(tmp_path):
  _run_native_routes(tmp_path, "control")


def _run_native_routes(tmp_path, *args):
  import subprocess
  import sys
  from pathlib import Path
  if sys.platform != "darwin":
    pytest.skip("macOS Core Audio")
  binary = tmp_path / "routes"
  subprocess.run(["clang", "-Wall", "-Werror", "-framework", "Foundation",
                  str(Path(__file__).with_name("doubao_routes.m")), "-o", str(binary)], check=True)
  subprocess.run([binary, *args], check=True)


def _native_reply_samples(monkeypatch=None):
  pytest.importorskip("aiortc")
  np = pytest.importorskip("numpy")
  from nemo.doubao_desktop import _NativePlayback

  async def run():
    track = _NativePlayback()
    if monkeypatch is not None:
      monkeypatch.setattr(track, "_accept_turn", lambda turn: True)
    pipe = asyncio.StreamReader()
    task = asyncio.create_task(track.drain(pipe))
    try:
      # Buffered old reply, orphan half, new reply split by a late callback.
      for turn in (1, 1, 1, 2, 1, 2):
        pipe.feed_data(turn.to_bytes(4, "little") + np.full(240, turn / 4, dtype="<f4").tobytes())
      await asyncio.sleep(0)
      frame = await asyncio.wait_for(track.recv(), 1)
      return set(frame.to_ndarray().ravel().tolist()), track.frames.qsize(), track.discarded
    finally:
      pipe.feed_eof()
      with pytest.raises(RuntimeError, match="helper exited"):
        await task

  return asyncio.run(run())


def test_native_reply_change_drops_buffered_partial_and_late_audio():
  assert _native_reply_samples() == ({16383}, 0, 1)


def test_control_without_reply_guard_plays_buffered_audio(monkeypatch):
  assert _native_reply_samples(monkeypatch) == ({8191}, 2, 0)


def _cut_before_next_reply(monkeypatch=None):
  pytest.importorskip("aiortc")
  np = pytest.importorskip("numpy")
  from nemo.doubao_desktop import _NativePlayback

  async def run():
    track = _NativePlayback()
    if monkeypatch is not None:
      monkeypatch.setattr(track, "_cut", lambda turn: None)
    pipe = asyncio.StreamReader()
    task = asyncio.create_task(track.drain(pipe))

    def send(turn):
      header = turn.to_bytes(4, "little")
      sample = 0 if turn & track.CUT else turn / 4
      pipe.feed_data(header + np.full(240, sample, dtype="<f4").tobytes())

    try:
      for turn in (1, 1, 1, track.CUT | 1, 1, 1, 1):
        send(turn)
      await asyncio.sleep(0)
      before = track.frames.qsize(), track.discarded
      if monkeypatch is not None:
        return before
      # A delayed duplicate cut must not discard either half of the new reply.
      for turn in (2, track.CUT | 1, 2, track.CUT | 1):
        send(turn)
      frame = await asyncio.wait_for(track.recv(), 1)
      assert set(frame.to_ndarray().ravel().tolist()) == {16383}
      return before
    finally:
      pipe.feed_eof()
      with pytest.raises(RuntimeError, match="helper exited"):
        await task

  return asyncio.run(run())


def test_cut_silences_buffer_before_next_reply():
  assert _cut_before_next_reply() == (0, 3)


def test_control_without_cut_keeps_old_reply_until_next_turn(monkeypatch):
  assert _cut_before_next_reply(monkeypatch) == (3, 0)
