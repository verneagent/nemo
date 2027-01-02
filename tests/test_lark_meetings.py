import asyncio
import base64
from dataclasses import replace
import io
import json
import os
from pathlib import Path
from random import Random
import re
import shlex
import shutil
import struct
import subprocess
import sys
from unittest.mock import AsyncMock, Mock
import wave

import httpx
import pytest

from nemo import codex_dictation, group_config
from nemo.channel import IncomingMessage
from nemo.lark import api, meeting_voice, meeting_wake, meetings
from nemo.lark import meeting_transcription
from nemo.lark_channel import LarkChannel


CHAT = "oc_test"
NUMBER = "870636296"
LINK = f"https://vc-sg.larksuite.com/j/{NUMBER}"
EVENT = IncomingMessage(
  event_type="im.message.receive_v1", chat_id=CHAT, sender_id="ou_user",
  message_id="om_meeting", msg_type="video_chat", text="[video_chat message]",
)


def _card(*, ended=None):
  return {
    "msg_type": "video_chat", "chat_id": CHAT, "message_id": EVENT.message_id,
    "sender": {"sender_type": "user", "id_type": "open_id", "id": "ou_user"},
    "body": {"content": json.dumps({
      "topic": "nemo的视频会议", "meet_number": NUMBER,
      "start_time": "1798608826000", "end_time": ended,
    })},
  }


def _text(message_id, *, thread_id="", parent_id=""):
  return replace(EVENT, msg_type="text", message_id=message_id,
                 thread_id=thread_id, parent_id=parent_id)


def _prepare(request):
  assert request is not None
  result = asyncio.run(request())
  return result.text if result is not None else None


def test_voice_tool_uses_the_shared_target_and_preserves_the_natural_invitation():
  router = meetings.MeetingMessages(Mock())
  assert router.request(_text("share", thread_id="one"), LINK,
                        addressed=True, allow_voice=True) is None
  invitation = "进来一起聊两句吧"
  request = router.request(_text("invite", thread_id="one"), invitation,
                           addressed=True, allow_voice=True)
  result = asyncio.run(request())
  assert result.voice_url == LINK
  assert invitation in result.text
  assert "nemo.lark.meetings" not in result.text
  assert router.request(_text("elsewhere", thread_id="two"), invitation,
                        addressed=True, allow_voice=True) is None
  assert router.request(_text("unaddressed", thread_id="one"), invitation,
                        addressed=False, allow_voice=True) is None
  assert router.request(_text("old_command", thread_id="one"), f"/meeting voice {LINK}",
                        addressed=True, allow_voice=True) is None


def test_control_without_voice_tool_support_natural_followup_does_not_select_a_voice_target(monkeypatch):
  router = meetings.MeetingMessages(Mock())
  prepare = router.request
  monkeypatch.setattr(router, "request", lambda *args, **kwargs: prepare(
    *args, **{**kwargs, "allow_voice": False},
  ))
  router.request(_text("share"), LINK, addressed=True, allow_voice=True)
  request = router.request(_text("invite"), "进来一起聊两句吧",
                           addressed=True, allow_voice=True)
  result = asyncio.run(request())
  assert result.voice_url == ""
  assert "Browser voice is unavailable" in result.text
  assert "nemo.lark.meetings" not in result.text


@pytest.mark.parametrize("invitation", [
  None, "进来一起聊两句吧", f"请加入会议 {NUMBER}", "请通过飞书应用机器人加入这场会议",
])
def test_meeting_without_browser_voice_reports_unavailability(invitation):
  router = meetings.MeetingMessages(Mock(return_value=_card()))
  router.request(_text("share"), LINK, addressed=True)
  message = EVENT if invitation is None else _text("invite")
  request = router.request(message, invitation or EVENT.text, addressed=invitation is not None)
  result = asyncio.run(request())
  assert not result.voice_url
  assert NUMBER in result.text
  assert "Browser voice is unavailable" in result.text
  assert "```sh" not in result.text


def test_control_restoring_legacy_app_bot_prompt_exposes_join_command(monkeypatch):
  router = meetings.MeetingMessages(Mock())
  original = router._prompt

  async def restore_legacy_join_prompt(message, number, **kwargs):
    context = await original(message, number, **kwargs)
    return replace(context, text=(
      f"The user explicitly requested the Lark app bot for {number}.\n"
      f"```sh\npython -m nemo.lark.meetings --chat-id {CHAT} join-number {number}\n```"
    ))

  monkeypatch.setattr(router, "_prompt", restore_legacy_join_prompt)
  router.request(_text("share"), LINK, addressed=True)
  text = "请通过飞书应用机器人加入这场会议"
  result = _prepare(router.request(_text("invite"), text, addressed=True))
  assert f"join-number {NUMBER}" in result
  assert "```sh" in result


def test_legacy_join_cli_exits_with_browser_voice_guidance():
  result = subprocess.run(
    [sys.executable, "-m", "nemo.lark.meetings", "--help"],
    capture_output=True, text=True, timeout=5,
  )
  assert result.returncode == 1
  assert not result.stdout
  assert "browser voice tool in the current turn" in result.stderr


def _exercise_browser_guest_form(*, desktop_launcher=False):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the guest browser bridge")
  script = """
    import assert from 'node:assert/strict';
    import { pathToFileURL } from 'node:url';
    const [path, invitation, mode] = process.argv.slice(2);
    const { joinGuestPage } = await import(pathToFileURL(path));
    let url, name, number, submitted;
    const locator = methods => ({
      or() { return this; }, filter() { return this; }, first() { return this; }, ...methods,
    });
    const guestName = locator({async fill(text) {
      if (!url.pathname.startsWith('/w/')) throw new Error('Desktop launcher has no guest name field');
      name = text;
    }});
    const meetingId = {async count() { return 1; }, async inputValue() { return ''; },
                       async fill(text) { number = text; }, filter() { return this; }};
    const joinButton = locator({async click() { submitted = true; }});
    const page = {
      async goto(target) {
        url = new URL(target);
        if (mode === 'desktop') url.pathname = new URL(invitation).pathname;
      },
      url() { return url.href; },
      getByPlaceholder(pattern) { return pattern.test('ID') ? meetingId : guestName; },
      getByRole(role) { return role === 'textbox' ? guestName : joinButton; },
      getByText() { return joinButton; },
    };
    await joinGuestPage(page, invitation);
    assert.equal(url.searchParams.get('guest'), '1');
    assert.equal(name, 'Nemo');
    assert.equal(number, new URL(invitation).pathname.split('/').at(-1));
    assert.ok(submitted);
  """
  return subprocess.run(
    [node, "--input-type=module", "-e", script, "guest-form-test",
     str(Path(meeting_voice.__file__).with_suffix(".mjs")), f"{LINK}?guest=1",
     "desktop" if desktop_launcher else "browser"],
    text=True, capture_output=True, timeout=10,
  )


def test_browser_voice_opens_the_guest_web_route_directly():
  result = _exercise_browser_guest_form()
  assert result.returncode == 0, result.stderr


def test_control_browsing_to_the_desktop_launcher_does_not_reach_the_guest_form():
  result = _exercise_browser_guest_form(desktop_launcher=True)
  assert result.returncode != 0
  assert "Desktop launcher has no guest name field" in result.stderr


def _capture_browser_audio_options(tmp_path, *, omit_virtual_output=False):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the browser launcher")
  playwright = tmp_path / "node_modules" / "playwright"
  playwright.mkdir(parents=True)
  browser_script = tmp_path / "meeting_voice.mjs"
  shutil.copyfile(Path(meeting_voice.__file__).with_suffix(".mjs"), browser_script)
  entrypoint = tmp_path / "launch-meeting-voice.mjs"
  entrypoint.symlink_to(browser_script)
  (playwright / "index.js").write_text("""
    exports.chromium = {launch: async options => {
      if (process.env.NEMO_TEST_OMIT_VIRTUAL_OUTPUT === '1') {
        options.args = options.args.filter(arg => arg !== '--disable-audio-output');
      }
      console.log(JSON.stringify(options));
      throw new Error('Test stopped before opening the browser');
    }};
  """)
  result = subprocess.run(
    [node, str(entrypoint), LINK],
    env={**os.environ, "NEMO_TEST_OMIT_VIRTUAL_OUTPUT": "1" if omit_virtual_output else "0"},
    capture_output=True, text=True, timeout=10,
  )
  options, stop = (json.loads(line) for line in result.stdout.splitlines())
  assert stop["error"] == "Test stopped before opening the browser"
  return options


def test_meeting_browser_launches_with_virtual_audio_output(tmp_path):
  options = _capture_browser_audio_options(tmp_path)
  assert "--use-fake-device-for-media-stream" in options["args"]
  assert "--disable-audio-output" in options["args"]
  assert "--mute-audio" not in options.get("ignoreDefaultArgs", [])


def test_control_browser_launch_without_virtual_output_flag(tmp_path):
  options = _capture_browser_audio_options(tmp_path, omit_virtual_output=True)
  assert "--disable-audio-output" not in options["args"]


def _exercise_browser_voice_shutdown(
  tmp_path, *, leave_control=True, record_only=False, wake_audio=False, muted_microphone=False,
  legacy_microphone_lookup=False, snapshot=False, capture_audio=True,
):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the guest browser bridge")
  playwright = tmp_path / "node_modules" / "playwright"
  playwright.mkdir(parents=True)
  source = Path(meeting_voice.__file__).parent
  browser_script = tmp_path / "nemo" / "lark" / "meeting_voice.mjs"
  browser_script.parent.mkdir(parents=True)
  for name in ("meeting_voice.mjs", "meeting_wake.mjs"):
    shutil.copyfile(source / name, browser_script.with_name(name))
  trace = tmp_path / "guest-actions"
  (playwright / "index.js").write_text("""
    const { appendFileSync } = require('node:fs');
    const record = action => appendFileSync(process.env.NEMO_TEST_GUEST_ACTIONS, action + '\\n');
    let url, browserClosed, waitingForClose, confirmVisible = false, inMeeting = false;
    let waits = 0, recording = false, captureId, capturingAudio = false;
    let microphoneMuted = process.env.NEMO_TEST_MUTED_MICROPHONE === '1';
    const bindings = new Map();
    const action = (role, name, visible, click) => ({role, name, visible, click});
    const actions = [
      action('button', '加入会议', () => !inMeeting, () => { inMeeting = true; }),
      action('button', '挂断', () => inMeeting && !confirmVisible, () => { confirmVisible = true; }),
      action('button', '取消静音（Control+Shift+A）', () => false),
      action('button', '取消静音（Control+Shift+A）', () => inMeeting && microphoneMuted, () => {
        microphoneMuted = false;
        record('unmuted guest microphone');
      }),
      action('button', '静音（Control+Shift+A）', () => inMeeting && !microphoneMuted),
    ];
    const dialogActions = [
      action('button', '离开会议', () => confirmVisible && inMeeting, () => {
        inMeeting = false;
        record('left meeting');
      }),
      action('button', '结束会议', () => confirmVisible, () => record('ended meeting for all')),
    ];
    function locator(find, microphoneControl = false) {
      return {
        or(other) { return locator(() => [...find(), ...other.find()]); },
        filter() {
          return locator(() => {
            const candidates = find();
            if (microphoneControl && process.env.NEMO_TEST_LEGACY_MICROPHONE === '1' && candidates.length !== 1) {
              return [];
            }
            return candidates.filter(entry => entry.visible());
          });
        },
        first() { return locator(() => find().slice(0, 1)); },
        getByRole(role, {name}) { return locator(() => dialogActions.filter(entry => (
          find().length && entry.role === role && name.test(entry.name)
        ))); },
        async count() { return find().length; },
        async isVisible() { return find().some(entry => entry.visible()); },
        async waitFor({state}) {
          if ((await this.isVisible()) === (state === 'visible')) return;
          await new Promise(resolve => setTimeout(resolve, 10));
          const error = new Error('Control did not change visibility');
          error.name = 'TimeoutError';
          throw error;
        },
        async click() {
          const target = find().find(entry => entry.visible());
          if (!target) throw new Error('Control is unavailable');
          target.click();
        },
        find,
      };
    }
    const page = {
      async goto(target) { url = target; }, url() { return url; },
      getByPlaceholder(pattern) {
        return pattern.test('ID') ? locator(() => []) : {
          or() { return this; }, filter() { return this; }, first() { return this; }, async fill() {},
        };
      },
      getByText() { return locator(() => []); },
      getByRole(role, {name} = {}) {
        if (name === undefined) return locator(() => role === 'dialog' && confirmVisible ? [{}] : []);
        return locator(() => actions.filter(entry => entry.role === role && name.test(entry.name) && (
          entry.name !== '挂断' || process.env.NEMO_TEST_LEAVE_CONTROL === '1'
        )), name.test('取消静音（Control+Shift+A）'));
      },
      async evaluate(fn, argument) {
        const frame = { parentFrame: () => null, url: () => url };
        if (fn.toString().includes('captureMeetingFrame()')) {
          return 'data:image/jpeg;base64,' + Buffer.from('decoded frame').toString('base64');
        }
        if (fn.toString().includes('meetingAudioOutput()')) {
          if (process.env.NEMO_TEST_WAKE_AUDIO === '1') {
            return { senders: 1, enabled: Number(!microphoneMuted), packets: 42, energy: 0.025 };
          }
          return;
        }
        if (Number.isInteger(argument?.policyId)) {
          await bindings.get('nemoWakePolicyApplied')({frame}, argument.policyId, argument.policyId);
        }
        if (Number.isInteger(argument?.recordingId) || fn.toString().includes('setRecording(0')) {
          globalThis.window = {nemoMeetingAudio: {
            async setRecording(recordingId, enabled, _closing, _prepareUnmute, captureAudio = true) {
              if (!enabled && !recording) return;
              if (!enabled && capturingAudio) {
                await bindings.get('nemoRecordingFrame')({frame}, 'AQA=', captureId, true);
                record('flushed recording');
              }
              recording = enabled;
              capturingAudio = enabled && captureAudio;
              captureId = recordingId;
              return { recordingId, recording, generation: 3 };
            },
          }};
          return fn(argument);
        }
        if (process.env.NEMO_TEST_WAKE_AUDIO === '1') {
          if (fn.toString().includes("setWakeGate('start')") && waits === 2) {
            const sample = Buffer.from([0, 64]).toString('base64');
            await bindings.get('nemoWakeFrame')({frame}, sample, false, 0, 4800);
          } else if (argument?.gate === 'wake') {
            await bindings.get('nemoWakeOpened')({frame}, argument.generation);
          }
        }
        if (argument === undefined) return 'v=offer';
      },
      async waitForFunction() {
        if (++waits === 3) await new Promise((_, reject) => { waitingForClose = reject; });
      },
      isClosed() { return browserClosed; },
    };
    exports.chromium = {launch: async () => ({
      async newContext() { return {
        async exposeBinding(name, binding) { bindings.set(name, binding); },
        async addInitScript() {}, async newPage() {return page;},
      }; },
      async close() {
        browserClosed = true;
        record('closed browser');
        waitingForClose?.(new Error('Target closed'));
      },
    })};
  """)

  async def run():
    process = await asyncio.create_subprocess_exec(
      node, str(browser_script), LINK, *(["--wake-word"] if wake_audio else []),
      stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
      env={**os.environ, "NEMO_TEST_GUEST_ACTIONS": str(trace),
           "NEMO_TEST_LEAVE_CONTROL": "1" if leave_control else "0",
           "NEMO_TEST_WAKE_AUDIO": "1" if wake_audio else "0",
           "NEMO_TEST_MUTED_MICROPHONE": "1" if muted_microphone else "0",
           "NEMO_TEST_LEGACY_MICROPHONE": "1" if legacy_microphone_lookup else "0"},
    )
    try:
      async with asyncio.timeout(10):
        assert json.loads(await process.stdout.readline()) == {"sdp": "v=offer"}
        process.stdin.write(b'{"policyId":1,"requireWake":true}\n')
        await process.stdin.drain()
        assert json.loads(await process.stdout.readline()) == {"policyId": 1, "generation": 1}
        process.stdin.write(b'{"sdp":"v=answer"}\n')
        await process.stdin.drain()
        assert json.loads(await process.stdout.readline()) == {"status": "connected"}
        if wake_audio:
          packet = json.loads(await process.stdout.readline())
          assert packet == {"wakeAudio": "AEA=", "awake": False, "generation": 0, "capturedAt": 4800}
          process.stdin.write(b'{"gate":"wake","generation":0,"capturedAt":4800}\n')
          await process.stdin.drain()
          assert json.loads(await process.stdout.readline()) == {"wakeOpened": 0}
        else:
          process.stdin.write(b'{"policyId":2,"requireWake":false}\n')
          await process.stdin.drain()
          assert json.loads(await process.stdout.readline()) == {"policyId": 2, "generation": 2}
        if record_only:
          request = {"recordingId": 1, "recording": True}
          if not capture_audio:
            request["captureAudio"] = False
          process.stdin.write(json.dumps(request).encode() + b"\n")
          await process.stdin.drain()
          assert json.loads(await process.stdout.readline()) == {
            "recordingId": 1, "recording": True, "generation": 3,
          }
        if snapshot:
          path = tmp_path / "frame.jpg"
          process.stdin.write(json.dumps({"snapshotId": 1, "snapshotPath": str(path)}).encode() + b"\n")
          await process.stdin.drain()
          assert json.loads(await process.stdout.readline()) == {"snapshotId": 1, "captured": True}
          assert path.read_bytes() == b"decoded frame"
          assert (path.stat().st_mode & 0o777) == 0o600
        process.stdin.close()
        if record_only and capture_audio:
          assert json.loads(await process.stdout.readline()) == {
            "recordingAudio": "AQA=", "captureId": 1, "final": True,
          }
        if record_only:
          assert json.loads(await process.stdout.readline()) == {
            "recordingId": 0, "recording": False, "generation": 3,
          }
        assert json.loads(await process.stdout.readline()) == {"status": "closed"}
        assert await process.wait() == 0
        return trace.read_text().splitlines(), (await process.stderr.read()).decode()
    finally:
      if process.returncode is None:
        process.kill()
        await process.wait()

  return asyncio.run(run())


def test_stopping_voice_leaves_the_meeting_before_closing_the_browser(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path)
  assert actions == ["left meeting", "closed browser"]
  assert errors == ""


def test_browser_bridge_writes_a_requested_frame_before_leaving(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path, snapshot=True)
  assert actions == ["left meeting", "closed browser"]
  assert errors == ""


def test_browser_bridge_captures_a_frame_while_muted_without_capturing_audio(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path, record_only=True, snapshot=True, capture_audio=False)
  assert actions == ["left meeting", "closed browser"]
  assert errors == ""


def test_guest_unmutes_the_visible_microphone_with_a_hidden_duplicate(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path, muted_microphone=True)
  assert actions == ["unmuted guest microphone", "left meeting", "closed browser"]
  assert errors == ""


def test_control_requiring_a_unique_microphone_match_leaves_the_guest_muted(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(
    tmp_path, muted_microphone=True, legacy_microphone_lookup=True,
  )
  assert actions == ["left meeting", "closed browser"]
  assert "Could not identify the Lark guest microphone control" in errors


def test_control_stopping_voice_without_a_leave_control_only_closes_the_browser(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path, leave_control=False)
  assert actions == ["closed browser"]
  assert "Could not confirm leaving Lark meeting" in errors


def test_browser_flushes_recording_before_leaving_the_meeting(tmp_path):
  actions, errors = _exercise_browser_voice_shutdown(tmp_path, record_only=True)
  assert actions == ["flushed recording", "left meeting", "closed browser"]
  assert errors == ""


def test_meeting_reports_wake_audio_and_gate_activity_without_logging_pcm(tmp_path):
  _, errors = _exercise_browser_voice_shutdown(tmp_path, wake_audio=True)
  assert set(errors.splitlines()) == {
    "Lark wake audio: packets=1 max_rms_dbfs=-6 detections=1 opened=1",
    *(f"Lark audio output ({phase}): senders=1 enabled=1 packets=42 energy=0.025"
      for phase in ("connected", "wake", "leaving")),
  }


def test_local_wake_detector_loads_full_phrases():
  pytest.importorskip("pocketsphinx")
  detector = meeting_wake.MeetingWakeDetector()

  phrases = detector._decoder.get_kws()
  assert phrases is not None
  assert {phrase.strip() for phrase in phrases.splitlines()} == {
    "hi nemo", "hey nemo(2)", "ni hao nemo(2)", "nihao nemo(2)", "nihao nemo(3)",
    "nemo(2) nemo(2)", "nemo(2) <sil> nemo(3)",
  }
  assert detector.process(bytes(detector.packet_bytes), awake=False, generation=0) is None


@pytest.fixture(scope="module")
def wake_audio_renderer(tmp_path_factory):
  pytest.importorskip("pocketsphinx")
  say, ffmpeg = shutil.which("say"), shutil.which("ffmpeg")
  if not say or not ffmpeg:
    pytest.skip("macOS speech synthesis and FFmpeg are required for the audio recognition check")
  path = tmp_path_factory.mktemp("meeting-wake")

  def encode(source, gain=1):
    opus = subprocess.check_output(
      [ffmpeg, "-v", "error", "-i", str(source), "-af", f"volume={gain}", "-ac", "1",
       "-c:a", "libopus", "-b:a", "24k", "-f", "opus", "-"],
      timeout=10,
    )
    return subprocess.check_output(
      [ffmpeg, "-v", "error", "-i", "-", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
      input=opus, timeout=10,
    )

  def render(text, voice="Daniel"):
    source = path / f"{text}.aiff"
    result = subprocess.run([say, "-v", voice, "-o", str(source), text], capture_output=True, timeout=10)
    if result.returncode != 0:
      pytest.skip(f"The {voice} speech synthesis voice is unavailable")
    return encode(source)

  return render, encode, path, ffmpeg


@pytest.fixture(scope="module")
def meeting_wake_audio(wake_audio_renderer):
  render, encode, path, ffmpeg = wake_audio_renderer
  samples = {phrase: render(phrase) for phrase in ("Nemo, Nemo", "Nemo", "We need more, need more time")}
  samples["Quiet Nemo, Nemo"] = encode(path / "Nemo, Nemo.aiff", gain=0.08)
  samples["Amplified Nemo, Nemo"] = subprocess.check_output(
    [ffmpeg, "-v", "error", "-i", str(path / "Nemo, Nemo.aiff"), "-af", "volume=1.6",
     "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
    timeout=10,
  )
  return samples


def _matches_wake_audio(detector, pcm, generation=0):
  pcm = bytes(4400) + pcm + bytes(32000)
  size = detector.packet_bytes
  return any(detector.process(pcm[i:i + size], awake=False, generation=generation) == "wake"
             for i in range(0, len(pcm) - size + 1, size))


def test_doubao_bridge_wakes_only_on_full_doubao_phrases(wake_audio_renderer, meeting_wake_audio):
  render, *_ = wake_audio_renderer
  bridge = meeting_voice.LarkVoiceBridge(LINK, doubao=True)
  asyncio.run(bridge._load_detector())
  detector = bridge._wake_detector
  assert detector is not None
  for phrase in ("豆包豆包", "豆包，豆包", "你好豆包", "你好，豆包"):
    assert _matches_wake_audio(detector, render(phrase, "Tingting")), phrase
  for phrase in ("你好", "豆包", "我想吃豆包"):
    assert not _matches_wake_audio(detector, render(phrase, "Tingting")), phrase
  assert not _matches_wake_audio(detector, meeting_wake_audio["Nemo, Nemo"])


def test_control_without_doubao_selection_bridge_uses_nemo(monkeypatch, meeting_wake_audio):
  bridge = meeting_voice.LarkVoiceBridge(LINK, doubao=True)
  monkeypatch.setattr(bridge, "_doubao", False)
  asyncio.run(bridge._load_detector())
  assert _matches_wake_audio(bridge._wake_detector, meeting_wake_audio["Nemo, Nemo"])


def test_wake_detector_accepts_a_pause_between_names(meeting_wake_audio):
  assert _matches_wake_audio(meeting_wake.MeetingWakeDetector(), meeting_wake_audio["Nemo, Nemo"])
  for phrase in ("Nemo", "We need more, need more time"):
    assert not _matches_wake_audio(meeting_wake.MeetingWakeDetector(), meeting_wake_audio[phrase])


def test_control_without_pause_keyword_misses_a_paused_wake_phrase(meeting_wake_audio, tmp_path):
  detector = meeting_wake.MeetingWakeDetector()
  keywords = Path(meeting_wake.__file__).with_suffix(".kws").read_text().splitlines(keepends=True)
  legacy = tmp_path / "legacy.kws"
  legacy.write_text("".join(line for line in keywords if " <sil> " not in line))
  for search in (detector._decoder, detector._repeat_decoder):
    search.add_kws("legacy", str(legacy))
    search.activate_search("legacy")
  assert not _matches_wake_audio(detector, meeting_wake_audio["Nemo, Nemo"])


def test_wake_detector_handles_an_amplified_phrase(meeting_wake_audio):
  pcm = meeting_wake_audio["Amplified Nemo, Nemo"]
  assert _matches_wake_audio(meeting_wake.MeetingWakeDetector(), pcm)


def test_control_without_level_limiting_misses_an_amplified_phrase(meeting_wake_audio, monkeypatch):
  detector = meeting_wake.MeetingWakeDetector()
  monkeypatch.setattr(detector, "_limit_decoder_level", lambda pcm: pcm)
  assert not _matches_wake_audio(detector, meeting_wake_audio["Amplified Nemo, Nemo"])


def _repeated_wake_after_noisy_audio(detector, pcm):
  noise = Random(82)
  prior = struct.pack("<80000h", *(noise.randint(-2500, 2500) for _ in range(80000)))
  size = detector.packet_bytes
  prior += bytes((-len(prior)) % size)
  for generation in range(3):
    for offset in range(0, len(prior), size):
      assert detector.process(prior[offset:offset + size], awake=True, generation=generation) != "wake"
  return _matches_wake_audio(detector, pcm, generation=3)


def test_quiet_repeated_wake_after_several_noisy_turns(meeting_wake_audio):
  assert _repeated_wake_after_noisy_audio(
    meeting_wake.MeetingWakeDetector(), meeting_wake_audio["Quiet Nemo, Nemo"],
  )


def test_control_adaptive_mean_alone_misses_quiet_repeated_wake(meeting_wake_audio, monkeypatch):
  detector = meeting_wake.MeetingWakeDetector()
  repeat_decoder = Mock(wraps=detector._repeat_decoder)
  repeat_decoder.set_cmn.return_value = None
  monkeypatch.setattr(detector, "_repeat_decoder", repeat_decoder)
  assert not _repeated_wake_after_noisy_audio(detector, meeting_wake_audio["Quiet Nemo, Nemo"])


@pytest.fixture(params=["hi nemo", "hey nemo(2)"])
def short_greeting_wake_detector(request):
  pytest.importorskip("pocketsphinx")
  detector = meeting_wake.MeetingWakeDetector()
  detector._decoder = Mock()
  detector._decoder.seg.return_value = [Mock(word=request.param, start_frame=7, end_frame=43)]
  return detector


def test_short_greeting_match_does_not_wake(short_greeting_wake_detector):
  detector = short_greeting_wake_detector
  pcm = bytes(detector.packet_bytes)
  assert detector.process(pcm, awake=False, generation=0) is None
  segment = detector._decoder.seg.return_value[0]
  segment.end_frame = 63
  assert detector.process(pcm, awake=False, generation=0) == "wake"


def test_control_without_greeting_duration_guard_accepts_a_short_match(
  short_greeting_wake_detector, monkeypatch,
):
  monkeypatch.setattr(meeting_wake, "MIN_GREETING_WAKE_FRAMES", 0)
  detector = short_greeting_wake_detector
  assert detector.process(bytes(detector.packet_bytes), awake=False, generation=0) == "wake"


def _exercise_meeting_wake_gate(*, immediate_lock=False, immediate_open=False):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the meeting wake gate")
  script = r"""
    import assert from 'node:assert/strict';
    import { pathToFileURL } from 'node:url';
    const events = [];
    let Worklet;
    globalThis.sampleRate = 48000;
    globalThis.currentFrame = 0;
    globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
    globalThis.AudioWorkletProcessor = class {
      constructor() { this.port = {postMessage: event => events.push(event)}; }
    };
    await import(pathToFileURL(process.argv[2]));
    if (process.argv[3] === 'true') {
      Worklet.prototype.requestLock = function() { this.closeInput('lock'); };
    }
    if (process.argv[4] === 'true') {
      const prepareWake = Worklet.prototype.prepareWake;
      Worklet.prototype.prepareWake = function(generation) {
        prepareWake.call(this, generation);
        this.openInput();
      };
    }
    const gate = new Worklet();
    function send(command, generation, capturedAt = currentFrame) {
      gate.port.onmessage({data:{command, generation, capturedAt}});
    }
    function finishWakeTail() {
      chunk(0, 11520);
      chunk(0);
    }
    function chunk(sample = 0.25, length = 128) {
      const output = new Float32Array(length);
      gate.process([[new Float32Array(length).fill(sample)]], [[output]]);
      globalThis.currentFrame += length;
      return output;
    }
    const silent = output => output.every(value => value === 0);
    send('start');
    assert.ok(silent(chunk(0.25, 5760)));
    assert.equal(events.at(-1).pcm.byteLength, 3840);
    assert.equal(events.at(-1).awake, false);
    send('wake', events.at(-1).generation);
    const duringTail = chunk()[0];
    finishWakeTail();
    assert.equal(events.findLast(event => typeof event.gateOpen === 'boolean').gateOpen, true);
    assert.equal(chunk()[0], 0.25);
    for (let i = 0; i < 1200; i++) chunk(0); // a pause after the wake phrase
    assert.equal(chunk()[0], 0.25);
    const openGeneration = events.at(-1).generation;
    send('extend', openGeneration);
    for (let i = 0; i < 1880; i++) chunk(0);
    assert.ok(silent(chunk()));
    send('extend', openGeneration);
    assert.ok(silent(chunk()));
    send('wake', openGeneration + 1);
    finishWakeTail();
    assert.equal(chunk()[0], 0.25);
    send('lock', openGeneration);
    assert.equal(chunk()[0], 0.25);
    send('wake', openGeneration + 2);
    finishWakeTail();
    assert.equal(events.at(-1).generation, openGeneration + 3);
    send('lock', openGeneration + 2);
    assert.equal(chunk()[0], 0.25);
    send('lock', openGeneration + 3);
    const duringPause = [chunk()[0]];
    chunk(0, 36000);
    duringPause.push(chunk()[0]);
    send('extend', openGeneration + 3);
    chunk(0, 36000);
    duringPause.push(chunk()[0]);
    const freshWakeFrame = currentFrame;
    chunk(0, 15000);
    assert.ok(silent(chunk()));
    assert.equal(events.findLast(event => typeof event.gateOpen === 'boolean').gateOpen, false);
    send('wake', openGeneration + 3, freshWakeFrame);
    finishWakeTail();
    const reopened = events.findLast(event => typeof event.gateOpen === 'boolean').activationGeneration === openGeneration + 3;
    console.log(JSON.stringify({duringTail, duringPause, reopened, afterWake: chunk()[0]}));
  """
  worklet = Path(meeting_voice.__file__).with_name("meeting_wake.mjs")
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "wake-gate-test", str(worklet),
     str(immediate_lock).lower(), str(immediate_open).lower()],
    capture_output=True, text=True, timeout=10,
  )
  assert result.returncode == 0, result.stderr
  return json.loads(result.stdout)


def test_meeting_wake_gate_stays_open_when_speech_continues_after_a_realtime_stop():
  assert _exercise_meeting_wake_gate() == {
    "duringTail": 0, "duringPause": [0.25, 0.25, 0.25], "reopened": True, "afterWake": 0.25,
  }


def test_control_immediate_realtime_stop_discards_continued_speech():
  assert _exercise_meeting_wake_gate(immediate_lock=True) == {
    "duringTail": 0, "duringPause": [0, 0, 0], "reopened": False, "afterWake": 0,
  }


def test_control_opening_immediately_forwards_the_wake_tail():
  assert _exercise_meeting_wake_gate(immediate_open=True)["duringTail"] == 0.25


def _exercise_live_wake_policy(*, apply_policy):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the meeting wake gate")
  script = r"""
    import { pathToFileURL } from 'node:url';
    const events = [];
    let Worklet;
    globalThis.sampleRate = 48000;
    globalThis.currentFrame = 0;
    globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
    globalThis.AudioWorkletProcessor = class {
      constructor() { this.port = { postMessage: event => events.push(event) }; }
    };
    await import(pathToFileURL(process.argv[2]));
    const gate = new Worklet({ processorOptions: { requireWake: false } });
    function send(data) {
      if (data.command === 'policy' && process.argv[3] === 'false') return;
      gate.port.onmessage({data});
    }
    function chunk() {
      const left = new Float32Array(5760).fill(0.25);
      const right = new Float32Array(5760).fill(0.5);
      const outputs = [new Float32Array(5760), new Float32Array(5760)];
      gate.process([[left, right]], [outputs]);
      globalThis.currentFrame += 5760;
      return outputs.map(channel => channel[0]);
    }
    send({ command: 'start' });
    const levels = [chunk()];
    send({ command: 'policy', policyId: 1, requireWake: true });
    send({ command: 'wake', generation: 0, capturedAt: currentFrame });
    levels.push(chunk());
    const currentPacket = events.at(-1);
    if (currentPacket?.pcm) {
      send({ command: 'wake', generation: currentPacket.generation, capturedAt: currentPacket.capturedAt });
    }
    if (events.at(-1)?.wakeAccepted) globalThis.currentFrame += 11520;
    levels.push(chunk());
    const utterancePacket = events.at(-1);
    if (utterancePacket?.pcm) {
      send({ command: 'wake', generation: utterancePacket.generation, capturedAt: utterancePacket.capturedAt });
    }
    send({ command: 'policy', policyId: 2, requireWake: false });
    levels.push(chunk());
    send({ command: 'policy', policyId: 3, requireWake: true });
    globalThis.currentFrame += 11520;
    if (currentPacket?.pcm) {
      send({ command: 'wake', generation: currentPacket.generation, capturedAt: currentFrame });
    }
    levels.push(chunk());
    console.log(JSON.stringify({levels, ids: events.flatMap(event => event.policyId ?? []),
      packets: events.filter(event => event.pcm).length}));
  """
  worklet = Path(meeting_voice.__file__).with_name("meeting_wake.mjs")
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "live-wake-policy", str(worklet), str(apply_policy).lower()],
    capture_output=True, text=True, timeout=10, check=True,
  )
  return json.loads(result.stdout)


def test_live_wake_policy_switches_stereo_audio_without_replacing_the_worklet():
  result = _exercise_live_wake_policy(apply_policy=True)
  assert result == {
    "levels": [[0.25, 0.5], [0, 0], [0.25, 0.5], [0.25, 0.5], [0, 0]],
    "ids": [1, 2, 3], "packets": 3,
  }


def test_control_without_live_policy_messages_audio_keeps_passing_through():
  result = _exercise_live_wake_policy(apply_policy=False)
  assert result == {"levels": [[0.25, 0.5]] * 5, "ids": [], "packets": 0}


def _recording_worklet_levels(*, bypass_recording_gate=False, bypass_unmute_barrier=False, capture_audio=True):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise recording-only audio")
  script = r"""
    import { pathToFileURL } from 'node:url';
    const events = [];
    let Worklet;
    globalThis.sampleRate = 48000;
    globalThis.currentFrame = 0;
    globalThis.registerProcessor = (_name, processor) => { Worklet = processor; };
    globalThis.AudioWorkletProcessor = class {
      constructor() { this.port = { postMessage: event => events.push(event) }; }
    };
    await import(pathToFileURL(process.argv[2]));
    const gate = new Worklet({ processorOptions: { requireWake: false } });
    const send = data => gate.port.onmessage({data});
    const chunk = () => {
      const original = gate.recording;
      if (process.argv[3] === 'true') gate.recording = false;
      const output = new Float32Array(2880);
      gate.process([[new Float32Array(output.length).fill(0.25)]], [[output]]);
      gate.recording = original;
      currentFrame += output.length;
      return output[0];
    };
    const levels = [chunk()];
    send({recordingId: 1, recording: true, captureAudio: process.argv[5] === 'true'});
    levels.push(chunk());
    send({command: 'policy', policyId: 1, requireWake: false});
    levels.push(chunk());
    levels.push(chunk());
    if (process.argv[4] === 'true') gate.preparedUnmute = 2;
    send({recordingId: 2, recording: false});
    levels.push(chunk());
    send({recordingId: 2, recording: true, prepareUnmute: true});
    levels.push(chunk());
    send({recordingId: 2, recording: false});
    levels.push(chunk());
    send({recordingId: 3, recording: true});
    levels.push(chunk());
    send({recordingId: 0, recording: false, closing: true});
    levels.push(chunk());
    console.log(JSON.stringify({levels,
      packets: events.flatMap(event => event.recordingAudio?.byteLength ?? []),
      acknowledgements: events.flatMap(event => event.recordingId ?? [])}));
  """
  worklet = Path(meeting_voice.__file__).with_name("meeting_wake.mjs")
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "recording-gate", str(worklet),
     str(bypass_recording_gate).lower(), str(bypass_unmute_barrier).lower(), str(capture_audio).lower()],
    capture_output=True, text=True, timeout=10, check=True,
  )
  return json.loads(result.stdout)


def test_recording_only_keeps_pcm_local_and_flushes_on_unmute_and_leave():
  assert _recording_worklet_levels() == {
    "levels": [0.25, 0, 0, 0, 0, 0, 0.25, 0, 0],
    "packets": [3840, 3840, 1920, 1920], "acknowledgements": [1, 2, 2, 3, 0],
  }


def test_control_without_recording_gate_sends_muted_speech_to_codex():
  result = _recording_worklet_levels(bypass_recording_gate=True)
  assert result["levels"] == [0.25] * 8 + [0]


def test_control_without_unmute_barrier_passes_speech_before_preparation():
  result = _recording_worklet_levels(bypass_unmute_barrier=True)
  assert result["levels"][4] == 0.25


def test_muted_worklet_discards_audio_when_capture_is_disabled():
  assert _recording_worklet_levels(capture_audio=False) == {
    "levels": [0.25, 0, 0, 0, 0, 0, 0.25, 0, 0],
    "packets": [1920], "acknowledgements": [1, 2, 2, 3, 0],
  }


def _meeting_without_dictation(monkeypatch, tmp_path):
  monkeypatch.setenv("CODEX_HOME", str(tmp_path))
  bridge = meeting_voice.LarkVoiceBridge(LINK)
  sent = []

  async def write(frame):
    sent.append(frame)
    bridge._recording_reply.set_result({
      "generation": len(sent), "recording": frame["recording"],
      "prepared": frame.get("prepareUnmute", False),
    })

  monkeypatch.setattr(bridge, "_write", write)
  return bridge, sent


def test_missing_dictation_still_mutes_without_capturing_audio(monkeypatch, tmp_path):
  bridge, sent = _meeting_without_dictation(monkeypatch, tmp_path)
  on_text = Mock()
  on_complete = Mock()

  async def run():
    notice = await bridge.set_recording_only(True, on_text, on_complete=on_complete)
    assert notice.startswith("已静音，静音期间不会转写。")
    assert "登录 Codex" in notice
    assert bridge._recording
    assert await bridge.set_recording_only(False) is None
    assert not bridge._recording

  asyncio.run(run())
  assert sent == [
    {"recordingId": 1, "recording": True, "captureAudio": False},
    {"recordingId": 2, "recording": True, "prepareUnmute": True},
    {"recordingId": 2, "recording": False},
  ]
  on_text.assert_not_called()
  on_complete.assert_called_once_with()


def test_control_without_missing_dictation_fallback_leaves_meeting_unmuted(monkeypatch, tmp_path):
  bridge, sent = _meeting_without_dictation(monkeypatch, tmp_path)
  original = meeting_transcription.MeetingTranscript

  def rejects_missing_dependencies(preferred):
    try:
      return original(preferred)
    except meeting_transcription.DictationUnavailable as exc:
      raise RuntimeError(str(exc)) from exc

  monkeypatch.setattr(meeting_transcription, "MeetingTranscript", rejects_missing_dependencies)
  with pytest.raises(RuntimeError, match="登录 Codex"):
    asyncio.run(bridge.set_recording_only(True, Mock()))
  assert not bridge._recording
  assert sent == []


def _codex_login(monkeypatch, tmp_path):
  monkeypatch.setenv("CODEX_HOME", str(tmp_path))
  (tmp_path / "auth.json").write_text(json.dumps({
    "auth_mode": "chatgpt", "tokens": {"account_id": "account", "access_token": "token"},
  }))


def _exercise_dictation_recovery(monkeypatch, tmp_path, status):
  _codex_login(monkeypatch, tmp_path)
  post = AsyncMock(side_effect=[
    httpx.Response(status, headers={"Retry-After": "2"}),
    httpx.Response(200, json={"text": "恢复"}),
  ])
  monkeypatch.setattr(httpx.AsyncClient, "post", post)
  sleep = AsyncMock()
  monkeypatch.setattr(asyncio, "sleep", sleep)

  async def run():
    transcript = meeting_transcription.MeetingTranscript("doubao")
    texts = []
    for index in range(3 if status == 401 else 1):
      if index == 2:
        (tmp_path / "auth.json").write_text(json.dumps({
          "tokens": {"account_id": "account", "access_token": "fresh"},
        }))
      transcript.add(b"ab", texts.append)
      await transcript.finish()
    return texts, transcript.available

  result = asyncio.run(run())
  return result, sleep, post


def test_dictation_retries_rate_limited_clip(monkeypatch, tmp_path):
  result, sleep, post = _exercise_dictation_recovery(monkeypatch, tmp_path, 429)
  assert result == (["恢复"], True)
  sleep.assert_awaited_once_with(pytest.approx(2, abs=0.1))
  assert post.await_count == 2
  assert post.await_args_list[0].kwargs["files"] == post.await_args_list[1].kwargs["files"]


def test_dictation_resumes_only_after_token_refresh(monkeypatch, tmp_path):
  result, _, post = _exercise_dictation_recovery(monkeypatch, tmp_path, 401)
  assert result == (["恢复"], True)
  assert [call.kwargs["headers"]["Authorization"] for call in post.await_args_list] == [
    "Bearer token", "Bearer fresh",
  ]


@pytest.mark.parametrize("status", [401, 429])
def test_control_permanent_dictation_rejection_loses_later_audio(monkeypatch, tmp_path, status):
  async def reject_once(self, audio):
    response = await self._post(codex_dictation._login()[1], audio)
    if response.status_code in (401, 429):
      raise codex_dictation.DictationUnavailable("rejected")
    return response

  monkeypatch.setattr(codex_dictation.CodexDictation, "_request", reject_once)
  result, _, post = _exercise_dictation_recovery(monkeypatch, tmp_path, status)
  assert result == ([], False)
  post.assert_awaited_once()


def test_dictation_long_cooldown_skips_upload_and_recovers(monkeypatch, tmp_path):
  _codex_login(monkeypatch, tmp_path)
  post = AsyncMock(side_effect=[
    httpx.Response(429, headers={"Retry-After": "90"}),
    httpx.Response(200, json={"text": "ok"}),
  ])
  monkeypatch.setattr(httpx.AsyncClient, "post", post)
  clock = Mock()
  monkeypatch.setattr(codex_dictation, "time", clock)
  client = codex_dictation.CodexDictation()
  for now in (10, 90):
    clock.monotonic.return_value = now
    with pytest.raises(RuntimeError, match="cooling down"):
      asyncio.run(client(b"ab"))
  post.assert_awaited_once()
  clock.monotonic.return_value = 100
  assert asyncio.run(client(b"ab")) == "ok"


def test_dictation_prefers_current_agent_then_retries_same_audio(monkeypatch):
  codex = AsyncMock(return_value="fallback")
  doubao = AsyncMock(side_effect=meeting_transcription.DictationUnavailable("denied"))
  monkeypatch.setattr(meeting_transcription, "_PROVIDERS", {"codex": lambda: codex, "doubao": lambda: doubao})
  transcript = meeting_transcription.MeetingTranscript("doubao")
  assert asyncio.run(transcript._transcribe(b"first")) == "fallback"
  assert asyncio.run(transcript._transcribe(b"second")) == "fallback"
  doubao.assert_awaited_once_with(b"first")
  assert [call.args[0] for call in codex.await_args_list] == [b"first", b"second"]


def test_codex_dictation_refuses_account_switch(monkeypatch, tmp_path):
  _codex_login(monkeypatch, tmp_path)
  transcript = meeting_transcription.MeetingTranscript("codex")
  post = AsyncMock()
  monkeypatch.setattr(httpx.AsyncClient, "post", post)
  (tmp_path / "auth.json").write_text(json.dumps({
    "tokens": {"account_id": "other", "access_token": "other-token"},
  }))
  with pytest.raises(RuntimeError, match="No dictation provider"):
    asyncio.run(transcript._transcribe(b"ab"))
  assert not transcript.available
  post.assert_not_awaited()


def test_denied_dictation_stops_uploads_and_marks_incomplete(monkeypatch, tmp_path):
  _codex_login(monkeypatch, tmp_path)
  post = AsyncMock(return_value=httpx.Response(403))
  monkeypatch.setattr(httpx.AsyncClient, "post", post)

  async def run():
    transcript = meeting_transcription.MeetingTranscript("doubao")
    transcript.on_failure = failure = Mock()
    on_text = Mock()
    for _ in range(2):
      transcript.add(b"ab", on_text)
      transcript.flush()
    await transcript._worker
    failure.assert_called_once_with()
    assert await transcript.finish()
    on_text.assert_not_called()
    post.assert_awaited_once()

  asyncio.run(run())


@pytest.mark.parametrize("doubao", [False, True])
def test_recording_frames_use_codex_dictation_and_drain_at_hangup(monkeypatch, tmp_path, doubao):
  _codex_login(monkeypatch, tmp_path)

  async def post(self, url, *, headers, files):
    assert url == "https://chatgpt.com/backend-api/transcribe"
    assert headers["Authorization"] == "Bearer token"
    assert headers["ChatGPT-Account-Id"] == "account"
    name, data, mime = files["file"]
    assert (name, mime) == ("audio.wav", "audio/wav")
    with wave.open(io.BytesIO(data)) as audio:
      assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
      assert audio.readframes(10) == bytes([1, 0]) * 10
    return httpx.Response(200, json={"text": "听写结果"})

  monkeypatch.setattr(httpx.AsyncClient, "post", post)

  async def run():
    bridge = meeting_voice.LarkVoiceBridge(LINK, doubao=doubao)
    received = asyncio.Queue()
    written = asyncio.Queue()
    monkeypatch.setattr(bridge, "_read_process", received.get)
    monkeypatch.setattr(bridge, "_write", written.put)
    texts = []
    interval_complete = asyncio.Event()
    reader = asyncio.create_task(bridge._read_output())
    try:
      mute = asyncio.create_task(bridge.set_recording_only(True, texts.append, on_complete=interval_complete.set))
      assert await written.get() == {"recordingId": 1, "recording": True}
      assert not mute.done()
      received.put_nowait({"recordingId": 1, "recording": True, "generation": 1})
      assert await mute is None
      received.put_nowait({
        "recordingAudio": base64.b64encode(b"\x01\x00" * 10).decode(), "captureId": 1, "final": True,
      })
      await interval_complete.wait()
      assert texts == ["听写结果"]
      received.put_nowait({"recordingId": 0, "recording": False, "generation": 2})
      received.put_nowait({"status": "closed"})
      assert not await bridge.finish_recording()
      assert texts == ["听写结果"]
      assert await bridge._read() == {"status": "closed"}
    finally:
      reader.cancel()
      await asyncio.gather(reader, return_exceptions=True)

  asyncio.run(asyncio.wait_for(run(), timeout=3))


def _exercise_unmute_barrier(monkeypatch, *, skip_barrier=False, acknowledge=False):
  async def run():
    bridge = meeting_voice.LarkVoiceBridge(LINK)
    bridge._recording = True
    sent = []
    monkeypatch.setattr(meeting_voice, "_RECORDING_ACK_TIMEOUT", 0.01)

    async def write(frame):
      sent.append(frame)
      prepare = frame.get("prepareUnmute", False)
      if acknowledge or not prepare:
        bridge._recording_reply.set_result({
          "generation": 2, "recording": frame["recording"], "prepared": prepare,
        })

    monkeypatch.setattr(bridge, "_write", write)
    if skip_barrier:
      apply = bridge._apply_recording

      async def without_barrier(enabled, *, prepare=False):
        if not prepare:
          await apply(enabled)

      monkeypatch.setattr(bridge, "_apply_recording", without_barrier)
    try:
      await bridge.set_recording_only(False)
    except RuntimeError as exc:
      assert "仍处于静音" in str(exc)
    return bridge._recording, sent

  return asyncio.run(run())


def test_unmute_requires_the_recording_barrier_to_be_acknowledged(monkeypatch):
  muted, sent = _exercise_unmute_barrier(monkeypatch)
  assert muted
  assert sent == [{"recordingId": 1, "recording": True, "prepareUnmute": True}]


def test_unmute_commits_after_the_recording_barrier(monkeypatch):
  muted, sent = _exercise_unmute_barrier(monkeypatch, acknowledge=True)
  assert not muted
  assert sent == [
    {"recordingId": 1, "recording": True, "prepareUnmute": True},
    {"recordingId": 1, "recording": False},
  ]


def test_control_skipping_the_recording_barrier_sends_an_unconfirmed_unmute(monkeypatch):
  muted, sent = _exercise_unmute_barrier(monkeypatch, skip_barrier=True)
  assert not muted
  assert sent == [{"recordingId": 1, "recording": False}]


def test_unknown_unmute_commit_closes_the_connection(monkeypatch):
  async def run():
    bridge = meeting_voice.LarkVoiceBridge(LINK)
    bridge._recording = True
    monkeypatch.setattr(meeting_voice, "_RECORDING_ACK_TIMEOUT", 0.01)
    close = AsyncMock()
    monkeypatch.setattr(bridge, "close", close)

    async def write(frame):
      if frame.get("prepareUnmute"):
        bridge._recording_reply.set_result({"recording": True, "prepared": True, "generation": 1})

    monkeypatch.setattr(bridge, "_write", write)
    with pytest.raises(RuntimeError, match="已关闭会议语音连接"):
      await bridge.set_recording_only(False)
    close.assert_awaited_once()

  asyncio.run(run())


def _exercise_transcription_backlog(monkeypatch, tmp_path, *, bounded=True):
  _codex_login(monkeypatch, tmp_path)
  with monkeypatch.context() as patch:
    if not bounded:
      patch.setattr(meeting_transcription, "_MAX_PENDING_CHUNKS", 0)
    transcript = meeting_transcription.MeetingTranscript("codex")
  text = []

  async def run():
    started = asyncio.Event()
    release = asyncio.Event()

    async def transcribe(_pcm):
      started.set()
      await release.wait()
      return "speech"

    monkeypatch.setattr(transcript, "_transcribe", transcribe)
    on_text = text.append
    transcript.add(b"\x01\x00", on_text)
    transcript.flush()
    await started.wait()
    count = meeting_transcription._MAX_PENDING_CHUNKS + 2
    for _ in range(count):
      transcript.add(b"\x01\x00", on_text)
      transcript.flush()
    release.set()
    return await transcript.finish(), len(text)

  return asyncio.run(run())


def test_meeting_transcription_bounds_a_slow_dictation_queue(monkeypatch, tmp_path):
  assert _exercise_transcription_backlog(monkeypatch, tmp_path) == (
    True, meeting_transcription._MAX_PENDING_CHUNKS + 1,
  )


def test_control_unbounded_dictation_queue_accepts_every_chunk(monkeypatch, tmp_path):
  assert _exercise_transcription_backlog(monkeypatch, tmp_path, bounded=False) == (
    False, meeting_transcription._MAX_PENDING_CHUNKS + 3,
  )


def test_meeting_wake_policy_acknowledgements_use_the_existing_bridge(monkeypatch):
  async def run():
    bridge = meeting_voice.LarkVoiceBridge(LINK)
    received = asyncio.Queue()
    written = asyncio.Queue()
    monkeypatch.setattr(bridge, "_read_process", received.get)
    monkeypatch.setattr(bridge, "_write", written.put)
    bridge._wake_detector = Mock(packet_bytes=2, process=Mock(return_value="wake"))
    reader = asyncio.create_task(bridge._read_output())
    try:
      enable = asyncio.create_task(bridge.reconfigure_wake(require_wake=True))
      assert await written.get() == {"policyId": 1, "requireWake": True}
      assert not enable.done()
      received.put_nowait({"policyId": 1, "generation": 3})
      await enable

      received.put_nowait({"status": "connected"})
      await bridge.answer("sdp")
      assert await written.get() == {"sdp": "sdp"}
      media = asyncio.create_task(bridge.wait_closed())
      frame = {"wakeAudio": base64.b64encode(b"\x00\x00").decode(),
               "awake": False, "generation": 2, "capturedAt": 42}
      received.put_nowait(frame)
      received.put_nowait({**frame, "generation": 3})
      assert await written.get() == {"gate": "wake", "generation": 3, "capturedAt": 42}
      received.put_nowait({"wakeOpened": 3})

      disable = asyncio.create_task(bridge.reconfigure_wake(require_wake=False))
      assert await written.get() == {"policyId": 2, "requireWake": False}
      received.put_nowait({"policyId": 2, "generation": 5})
      await disable
      received.put_nowait({**frame, "generation": 4})
      received.put_nowait({"status": "closed"})
      await media
      assert bridge._last_opened_generation == 3
      bridge._wake_detector.process.assert_called_once()
      assert written.empty()
    finally:
      reader.cancel()
      await asyncio.gather(reader, return_exceptions=True)

  asyncio.run(asyncio.wait_for(run(), timeout=3))


def test_meeting_voice_relocks_current_speech_after_an_abandoned_window(monkeypatch):
  async def run():
    bridge = meeting_voice.LarkVoiceBridge(LINK, require_wake=True)
    pcm = base64.b64encode(b"\x00\x00").decode()
    bridge._wake_detector = Mock(packet_bytes=2, process=Mock(side_effect=["wake", "extend", "wake", "extend"]))
    monkeypatch.setattr(bridge, "_read", AsyncMock(side_effect=[
      {"wakeAudio": pcm, "awake": False, "generation": 0, "capturedAt": 4800},
      {"wakeOpened": 0},
      {"wakeAudio": pcm, "awake": True, "generation": 1, "capturedAt": 9600},
      {"wakeAudio": pcm, "awake": False, "generation": 2, "capturedAt": 250000},
      {"wakeOpened": 2},
      {"wakeAudio": pcm, "awake": True, "generation": 3, "capturedAt": 260000},
      {"status": "closed"},
    ]))
    writes = AsyncMock()
    monkeypatch.setattr(bridge, "_write", writes)
    await bridge.lock_input()
    writes.assert_not_awaited()
    await bridge.wait_closed()
    assert bridge._last_opened_generation == 2
    await bridge.lock_input()
    await bridge.lock_input()
    assert [call.args[0] for call in writes.await_args_list] == [
      {"gate": "wake", "generation": 0, "capturedAt": 4800},
      {"gate": "extend", "generation": 1, "capturedAt": 9600},
      {"gate": "wake", "generation": 2, "capturedAt": 250000},
      {"gate": "extend", "generation": 3, "capturedAt": 260000},
      {"gate": "lock", "generation": 3},
    ]

  asyncio.run(run())


async def _wake_attempts_after_stale_audio(monkeypatch, *, mark_open_before_ack=False):
  bridge = meeting_voice.LarkVoiceBridge(LINK, require_wake=True)
  bridge._wake_detector = Mock(packet_bytes=2, process=Mock(return_value="wake"))
  pcm = base64.b64encode(b"\x00\x00").decode()
  frame = {"wakeAudio": pcm, "awake": False, "generation": 0}
  writes = []
  received = asyncio.Queue()
  # The worklet ignores the first command because the packet is stale. Only
  # the second attempt, in the same closed window, can get an acknowledgement.
  received.put_nowait({**frame, "capturedAt": 4800})
  received.put_nowait({**frame, "capturedAt": 144000})
  received.put_nowait({"status": "closed"})

  async def write(command):
    writes.append(command)
    if mark_open_before_ack:
      bridge._last_opened_generation = command["generation"]
    if command["capturedAt"] == 144000:
      received.get_nowait()
      received.put_nowait({"wakeOpened": 0})
      received.put_nowait({**frame, "capturedAt": 149760})
      received.put_nowait({"status": "closed"})

  monkeypatch.setattr(bridge, "_read", received.get)
  monkeypatch.setattr(bridge, "_write", write)
  await bridge.wait_closed()
  return [command["capturedAt"] for command in writes]


def test_meeting_can_wake_again_after_a_detection_on_stale_audio(monkeypatch):
  assert asyncio.run(_wake_attempts_after_stale_audio(monkeypatch)) == [4800, 144000]


def test_control_counting_unacknowledged_wake_as_open_blocks_a_retry(monkeypatch):
  assert asyncio.run(_wake_attempts_after_stale_audio(monkeypatch, mark_open_before_ack=True)) == [4800]


def _exercise_chromium_wake(tmp_path, *, control="", protocol="realtime"):
  node, cli = shutil.which("node"), shutil.which("playwright-cli")
  if node is None or cli is None:
    pytest.skip("The Playwright Chromium installation is needed for the worklet test")
  script = r"""
    import assert from 'node:assert/strict';
    import { createServer } from 'node:http';
    import { createRequire } from 'node:module';
    import { readFile } from 'node:fs/promises';
    import { pathToFileURL } from 'node:url';
    const [bridge, worklet, control, protocol] = process.argv.slice(2);
    const { enableGuestMicrophone, installMeetingMedia } = await import(pathToFileURL(bridge));
    const { chromium } = createRequire(import.meta.url)('playwright');
    const browser = await chromium.launch({headless:true, channel:'chromium',
      args:['--disable-audio-output', '--autoplay-policy=no-user-gesture-required',
        '--use-fake-device-for-media-stream']});
    const server = createServer((_request, response) => {
      response.setHeader('Content-Type', 'text/html');
      response.end('<!doctype html>');
    });
    try {
      await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
      const page = await browser.newPage({permissions: ['camera']});
      await page.addInitScript(installMeetingMedia, {
        wakeModule: await readFile(worklet, 'utf8'),
        requireWake: true,
      });
      await page.goto(`http://127.0.0.1:${server.address().port}`);
      await page.setContent('<button hidden>取消静音（Control+Shift+A）</button>' +
        '<button onclick="this.textContent = \'静音（Control+Shift+A）\'">取消静音（Control+Shift+A）</button>');
      await enableGuestMicrophone(page);
      assert.ok(await page.getByRole('button', {name: '静音（Control+Shift+A）', exact: true}).isVisible());
      const {
        sdp, eyes, syntheticOutput, policyIds, sameTrack, outbound, playback, microphone, quickReplyAudible, bargeIn,
      } = await page.evaluate(async ({control, protocol}) => {
        let syntheticOutput = 0;
        let eyeHeight;
        const roundRect = CanvasRenderingContext2D.prototype.roundRect;
        CanvasRenderingContext2D.prototype.roundRect = function(x, y, width, height, radius) {
          eyeHeight = height;
          return roundRect.call(this, x, y, width, height, radius);
        };
        let caption;
        const fillText = CanvasRenderingContext2D.prototype.fillText;
        CanvasRenderingContext2D.prototype.fillText = function(text, x, y, ...args) {
          if (y === 56) caption = text;
          return fillText.call(this, text, x, y, ...args);
        };
        let outputGain;
        let microphoneGain;
        const createGain = AudioContext.prototype.createGain;
        AudioContext.prototype.createGain = function() {
          const gain = createGain.call(this);
          microphoneGain ??= gain;
          return outputGain = gain;
        };
        const createSource = AudioContext.prototype.createBufferSource;
        AudioContext.prototype.createBufferSource = function(...args) {
          syntheticOutput++;
          return createSource.apply(this, args);
        };
        let port;
        let workletNode;
        window.AudioWorkletNode = class extends AudioWorkletNode {
          constructor(...args) {
            super(...args);
            workletNode = this;
            port = this.port;
          }
        };
        let events;
        let peer;
        const createChannel = RTCPeerConnection.prototype.createDataChannel;
        RTCPeerConnection.prototype.createDataChannel = function(...args) {
          peer = this;
          events = createChannel.apply(this, args);
          return events;
        };
        window.nemoWakeFrame = window.nemoWakeOpened = async () => {};
        const sdp = await window.nemoMeetingAudio.offer();
        const camera = await navigator.mediaDevices.getUserMedia({video: true});
        window.nemoMeetingAudio.setActivity('listening');
        const eyes = [eyeHeight];
        const outbound = [];
        Object.defineProperty(events, 'readyState', { value: 'open' });
        events.send = data => outbound.push(JSON.parse(data).type);
        if (control === 'legacy-controls' || control === 'unmute-on-close') {
          const onmessage = port.onmessage;
          port.onmessage = message => {
            if (control === 'legacy-controls' && Number.isInteger(message.data.policyId) && message.data.requireWake) {
              events.send(JSON.stringify({ type: 'input_audio_buffer.clear' }));
            }
            onmessage.call(port, message);
            if (control === 'unmute-on-close' && message.data.gateOpen === false) outputGain.gain.value = 1;
          };
        }
        const originalTrack = peer.getSenders()[0].track;
        const event = (type, fields) => events.dispatchEvent(new MessageEvent('message', {
          data: JSON.stringify({ type, ...fields }),
        }));
        const v3 = protocol === 'v3';
        const speech = (id, start, start_ms) => v3
          ? event(start ? 'turn.created' : 'turn.done', { turn: { id, role: 'user', start_ms } })
          : event(start ? 'input_audio_buffer.speech_started' : 'input_audio_buffer.speech_stopped', { item_id: id });
        const reply = (id, start, start_ms) => v3
          ? event(start ? 'turn.created' : 'turn.done', { turn: { id, role: 'assistant', start_ms } })
          : event(start ? 'output_audio_buffer.started' : 'output_audio_buffer.stopped', { response_id: id });
        const setPolicy = (id, required) => new Promise(resolve => {
          window.nemoWakePolicyApplied = async policyId => resolve(policyId);
          window.nemoMeetingAudio.setWakePolicy(id, required);
        });
        const policyIds = [await setPolicy(1, false)];
        reply('playing-during-policy-change', true, 10);
        const playback = [outputGain.gain.value];
        policyIds.push(await setPolicy(2, true));
        playback.push(outputGain.gain.value);
        const activate = () => new Promise(resolve => {
          window.nemoWakeFrame = async (_pcm, awake, generation, capturedAt) => {
            if (!awake) window.nemoMeetingAudio.setWakeGate('wake', generation, capturedAt);
          };
          window.nemoWakeOpened = async generation => {
            window.nemoWakeFrame = async () => {};
            resolve(generation);
          };
        });
        const tone = workletNode.context.createOscillator();
        tone.connect(workletNode);
        tone.start();
        window.nemoMeetingAudio.setWakeGate('start');
        await activate();
        eyes.push(eyeHeight);
        playback.push(outputGain.gain.value);
        const waitForLock = () => new Promise(resolve => {
          const onmessage = port.onmessage;
          port.onmessage = message => {
            onmessage.call(port, message);
            if (message.data.gateOpen === false) {
              port.onmessage = onmessage;
              resolve();
            }
          };
        });
        const locked = waitForLock();
        speech('short-request', true, 100);
        if (v3) reply('short-reply', true, 250);
        speech('short-request', false, 100);
        if (!v3) reply('short-reply', true, 250);
        const quickReplyAudible = outputGain.gain.value === 1;
        if (control === 'forget-playing-response') {
          reply('short-reply', false, 250);
        }
        await locked;
        eyes.push(eyeHeight);
        playback.push(outputGain.gain.value);

        window.nemoMeetingAudio.setActivity('testing');
        const activatedGeneration = await activate();
        if (caption !== '正在跑测试') throw new Error('Wake cleared the running task activity.');
        window.nemoMeetingAudio.setActivity('listening');
        const bargeIn = [outputGain.gain.value];
        const lockedAgain = waitForLock();
        speech('replacement-request', true, 600);
        if (!v3) event('response.created', { response: { id: 'late-old-response' } });
        speech('replacement-request', false, 600);
        await lockedAgain;
        eyes.push(eyeHeight);
        bargeIn.push(outputGain.gain.value);
        reply('short-reply', true, 250);
        bargeIn.push(outputGain.gain.value);
        reply('late-old-response', true, 450);
        bargeIn.push(outputGain.gain.value);
        if (!v3) event('response.created', { response: { id: 'replacement-reply' } });
        reply('replacement-reply', true, 750);
        bargeIn.push(outputGain.gain.value);
        reply('short-reply', false, 250);
        eyes.push(eyeHeight);
        reply('replacement-reply', false, 750);
        if (v3) {
          if (eyeHeight === 16) throw new Error('Eyes closed at the end of the transcript while audio could still be playing.');
          await new Promise(resolve => setTimeout(resolve, 1350));
        }
        window.nemoMeetingAudio.setActivity('testing');
        eyes.push(eyeHeight);
        window.nemoMeetingAudio.setActivity('listening');
        eyes.push(eyeHeight);
        tone.stop();
        let releaseFrame;
        const frameBlocked = new Promise(resolve => { releaseFrame = resolve; });
        const frameReceived = new Promise(resolve => {
          window.nemoRecordingFrame = () => {
            resolve();
            return frameBlocked;
          };
        });
        const microphone = [microphoneGain.gain.value];
        await window.nemoMeetingAudio.setRecording(1, true);
        microphone.push(microphoneGain.gain.value);
        // A wake accepted before the recording switch can still be queued.
        port.onmessage({ data: { wakeAccepted: true, generation: activatedGeneration + 1 } });
        if (outputGain.gain.value !== 1) throw new Error('Recording applied a stale wake notification.');
        const recordingTone = workletNode.context.createOscillator();
        recordingTone.connect(workletNode);
        recordingTone.start();
        await frameReceived;
        let workletPrepared;
        const prepared = new Promise(resolve => { workletPrepared = resolve; });
        const onmessage = port.onmessage;
        port.onmessage = message => {
          onmessage.call(port, message);
          if (message.data.prepared) workletPrepared();
        };
        let barrierReturned = false;
        const barrier = window.nemoMeetingAudio.setRecording(2, true, false, true)
          .then(() => { barrierReturned = true; });
        await prepared;
        if (barrierReturned) throw new Error('Unmute preparation completed before the recorder caught up.');
        microphone.push(microphoneGain.gain.value);
        recordingTone.stop();
        releaseFrame();
        await barrier;
        microphone.push(microphoneGain.gain.value);
        await window.nemoMeetingAudio.setRecording(2, false);
        microphone.push(microphoneGain.gain.value);
        camera.getTracks().forEach(track => track.stop());
        return { sdp, eyes, syntheticOutput, policyIds, outbound, playback, quickReplyAudible, bargeIn,
          microphone, sameTrack: originalTrack === peer.getSenders()[0].track };
      }, {control, protocol});
      assert.match(sdp, /m=audio/);
      assert.equal(syntheticOutput, 0);
      assert.equal(eyes[0], 16);
      assert.ok(eyes[1] > 60);
      assert.deepEqual(policyIds, [1, 2]);
      assert.ok(sameTrack);
      assert.deepEqual(microphone, [1, 0, 0, 0, 1]);
      assert.ok(quickReplyAudible);
      console.log(JSON.stringify({outbound, playback, bargeIn, sleepingEyes: eyes.map(height => height === 16)}));
    } finally {
      await browser.close();
      await new Promise(resolve => server.close(resolve));
    }
  """
  bridge = Path(meeting_voice.__file__).with_suffix(".mjs")
  modules = Path(cli).resolve().parent / "node_modules"
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "wake-worklet-test",
     str(bridge), str(bridge.with_name("meeting_wake.mjs")), control, protocol],
    env={**os.environ, "NODE_PATH": os.pathsep.join(filter(None, (str(modules), os.environ.get("NODE_PATH"))))},
    cwd=tmp_path, capture_output=True, text=True, timeout=15,
  )
  if "Executable doesn't exist" in result.stderr:
    pytest.skip("Playwright Chromium is not installed")
  assert result.returncode == 0, result.stderr
  return json.loads(result.stdout)


@pytest.mark.parametrize("protocol", ["realtime", "v3"])
def test_chromium_shows_wake_with_the_eyes_and_preserves_reply_playback(tmp_path, protocol):
  assert _exercise_chromium_wake(tmp_path, protocol=protocol) == {
    "outbound": [], "playback": [1, 1, 0, 1], "bargeIn": [0, 0, 0, 0, 1],
    "sleepingEyes": [True, False, False, False, False, False, True],
  }


def test_control_chromium_legacy_mention_switch_sends_a_control_rejected_by_codex_v3(tmp_path):
  result = _exercise_chromium_wake(tmp_path, control="legacy-controls")
  assert result["outbound"] == ["input_audio_buffer.clear"]


def test_control_chromium_unmuting_when_input_closes_lets_interrupted_audio_play(tmp_path):
  assert _exercise_chromium_wake(tmp_path, control="unmute-on-close")["bargeIn"] == [0, 1, 0, 0, 1]


def test_control_chromium_eyes_sleep_during_a_reply_without_its_playback_lifetime(tmp_path):
  assert _exercise_chromium_wake(tmp_path, control="forget-playing-response")["sleepingEyes"][2] is True


def _exercise_status_camera(*, use_canvas, detail="验证挂断后还能收到答复", activity="testing", require_wake=False, doubao=False, portrait=""):
  node = shutil.which("node")
  if node is None:
    pytest.skip("Node.js is required to exercise the meeting media bridge")
  script = r"""
    import { pathToFileURL } from 'node:url';
    const [path, canvasEnabled, detail, activity, requireWake, provider, portrait] = process.argv.slice(2);
    const pictures = [];
    globalThis.Image = class { set src(value) { this.onload(); } };
    let now = 0;
    globalThis.performance = { now: () => now };
    const { installMeetingMedia } = await import(pathToFileURL(path));
    const fakeTrack = {label:'fake camera', stop() {}};
    const canvasTrack = {label:'status camera', clone() { return {...this}; }};
    const captured = {
      video: [fakeTrack],
      getAudioTracks() { return []; },
      getVideoTracks() { return this.video; },
      removeTrack(track) { this.video = this.video.filter(t => t !== track); },
      addTrack(track) { this.video.push(track); },
    };
    const captions = [];
    const captionLayout = [];
    const pupilHeights = [];
    let framesPerSecond;
    let rectangles = 0;
    let received, paint, painted = 0;
    globalThis.window = {RTCPeerConnection: class {
      iceGatheringState = 'complete';
      addEventListener(name, fn) { if (name === 'datachannel') received = fn; }
      addTrack() {}
      createDataChannel() { return {}; }
      async createOffer() { return {sdp:'mock'}; }
      async setLocalDescription(value) { this.localDescription = value; }
    }};
    globalThis.AudioContext = class {
      resume() { return Promise.resolve(); }
      createMediaStreamDestination() { return {stream:{getAudioTracks:()=>[{}]}}; }
      createGain() { return {connect() {}}; }
    };
    Object.defineProperty(globalThis, 'navigator', {value: {mediaDevices: {
      async getUserMedia() { return captured; },
    }}});
    globalThis.setInterval = (fn, ms) => { if (ms < 50) paint = fn; };
    globalThis.document = {createElement: () => ({
      getContext: () => ({
        save() {}, restore() {}, clip() {}, drawImage(image, ...args) {
          const [x, y, width, height] = args.slice(-4);
          pictures.push(image instanceof Image ? 'icon' : 'live');
          painted++;
          globalThis.avatarBottom = y + height;
        }, fillRect() {},
        fillText(label, x, y) {
          captions.push(label);
          captionLayout.push({x, y, align:this.textAlign, font:this.font.split(' ').slice(0, 2)});
        },
        measureText(text) { return {width: Array.from(text).length * 27}; },
        beginPath() {}, fill() {},
        arc(_x, y, radius) { if (radius > 20) pupilHeights.push(y); },
        roundRect() { rectangles += 1; },
        createLinearGradient() { return { addColorStop() {} }; },
      }),
      captureStream(fps) {
        if (canvasEnabled === 'no') throw new Error('Canvas capture unavailable');
        framesPerSecond = fps;
        return {getVideoTracks: () => [canvasTrack]};
      },
    })};
    installMeetingMedia({requireWake: requireWake === 'true', doubao: provider === 'true', portrait});
    const stream = await navigator.mediaDevices.getUserMedia({video:true});
    window.nemoMeetingAudio.setActivity(activity, detail);
    if (provider === 'true') {
      await window.nemoMeetingAudio.offer();
      const channel = {label:'doubao-avatar', readyState:'open'};
      received({channel});
      globalThis.createImageBitmap = async () => ({width:360,height:360,close() {}});
      await channel.onmessage({data:new ArrayBuffer(20)});
      paint();
      if (portrait) {
        now += 300000;
        paint();
        await channel.onmessage({data:new ArrayBuffer(20)});
        paint();
      }
      channel.onclose();
      paint();
    }
    console.log(JSON.stringify({painted,pictures,avatarBottom:globalThis.avatarBottom,track:stream.getVideoTracks()[0].label, captions, captionLayout,
      framesPerSecond, rectangles, pupilHeights}));
  """
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "camera-test",
     str(Path(meeting_voice.__file__).with_suffix(".mjs")), "yes" if use_canvas else "no", detail, activity,
     str(require_wake).lower(), str(doubao).lower(), portrait],
    text=True, capture_output=True, timeout=10, check=True,
  )
  return json.loads(result.stdout)


def test_doubao_portrait_during_connection_gap_and_recovery():
  result = _exercise_status_camera(use_canvas=True, doubao=True, portrait="app-icon")
  assert result["pictures"][0] == "icon"
  assert result["pictures"][-4:] == ["live", "icon", "live", "icon"]
  assert "豆包" not in result["captions"]


def test_control_doubao_without_portrait_shows_text_until_live_frame():
  result = _exercise_status_camera(use_canvas=True, doubao=True, detail="")
  assert result["painted"] == 1 and result["rectangles"] == 0
  assert result["captions"].count("豆包") == 3


def test_doubao_avatar_leaves_room_for_both_progress_lines():
  detail = "验证挂断后还能收到答复" * 4
  result = _exercise_status_camera(use_canvas=True, doubao=True, detail=detail)
  assert result["captions"][-9:-5] == ["Nemo", "正在跑测试", detail[:20], detail[20:39] + "…"]
  assert result["avatarBottom"] <= result["captionLayout"][-7]["y"] - 25


def test_control_doubao_avatar_without_wrapping_uses_full_size():
  result = _exercise_status_camera(use_canvas=True, doubao=True, detail="短进度")
  assert result["avatarBottom"] == 287


def test_control_without_doubao_camera_keeps_eyes():
  result = _exercise_status_camera(use_canvas=True)
  assert result["rectangles"] > 0 and result["painted"] == 0


def test_meeting_camera_stream_shows_status_even_when_requested_without_audio():
  result = _exercise_status_camera(use_canvas=True)
  assert result["track"] == "status camera"
  assert result["framesPerSecond"] == 24 and result["rectangles"] >= 8
  assert result["captions"] == ["Nemo", "正在连接", "Nemo", "正在跑测试", "验证挂断后还能收到答复"]
  assert result["captionLayout"][-2:] == [
    {"x": 320, "y": 56, "align": "center", "font": ["700", "19.2px"]},
    {"x": 320, "y": 315, "align": "center", "font": ["500", "19.2px"]},
  ]


def test_control_camera_without_progress_detail_only_shows_the_activity():
  result = _exercise_status_camera(use_canvas=True, detail="")
  assert result["captions"] == ["Nemo", "正在连接", "Nemo", "正在跑测试"]


@pytest.mark.parametrize(("activity", "detail", "labels"), [
  ("listening", "验证挂断后还能收到答复", []),
  ("thinking", "", []),
  ("thinking", "验证挂断后还能收到答复", ["验证挂断后还能收到答复"]),
  ("reasoning", "", ["思考中"]),
])
def test_meeting_camera_shows_only_concrete_progress_while_listening_or_thinking(activity, detail, labels):
  result = _exercise_status_camera(use_canvas=True, detail=detail, activity=activity)
  assert result["captions"] == ["Nemo", "正在连接", "Nemo", *labels]


def test_doubao_camera_displays_both_wake_phrases():
  result = _exercise_status_camera(use_canvas=True, activity="listening", require_wake=True, doubao=True)
  assert '说“豆包 豆包”或“你好 豆包”' in result["captions"]


def test_meeting_camera_indicates_when_wake_mode_is_waiting():
  result = _exercise_status_camera(use_canvas=True, activity="listening", require_wake=True)
  assert result["captions"] == ["Nemo", "正在连接", "Nemo", "等待唤醒"]


def test_meeting_camera_looks_up_during_reasoning():
  reasoning = _exercise_status_camera(use_canvas=True, activity="reasoning")
  listening = _exercise_status_camera(use_canvas=True, activity="listening")
  assert max(reasoning["pupilHeights"][-2:]) < min(listening["pupilHeights"][-2:]) - 12


def test_meeting_camera_keeps_progress_within_two_lines():
  detail = "验证挂断后还能收到答复" * 4
  result = _exercise_status_camera(use_canvas=True, detail=detail)
  assert result["captions"][-2:] == [detail[:20], detail[20:39] + "…"]
  assert [line["y"] for line in result["captionLayout"][-2:]] == [282, 315]


def test_control_camera_without_canvas_capture_keeps_the_placeholder():
  result = _exercise_status_camera(use_canvas=False)
  assert result == {
    "painted": 0, "pictures": [], "track": "fake camera", "captions": [],
    "captionLayout": [], "rectangles": 0, "pupilHeights": [],
  }


def _exercise_meeting_frame(tmp_path, *, include_unrelated_video=False):
  node, cli = shutil.which("node"), shutil.which("playwright-cli")
  if node is None or cli is None:
    pytest.skip("Playwright Chromium is required to test decoded meeting video")
  script = r"""
    import {createRequire} from 'node:module';
    import {pathToFileURL} from 'node:url';
    const [bridge, control] = process.argv.slice(2);
    const {installMeetingMedia} = await import(pathToFileURL(bridge));
    const {chromium} = createRequire(import.meta.url)('playwright');
    const browser = await chromium.launch({headless:true, channel:'chromium'});
    try {
      const page = await browser.newPage();
      await page.addInitScript(installMeetingMedia);
      await page.route('http://localhost/meeting', route => route.fulfill({
        contentType:'text/html', body:'<!doctype html>',
      }));
      await page.goto('http://localhost/meeting');
      const result = await page.evaluate(async control => {
        const makeStream = color => {
          const canvas = document.createElement('canvas');
          canvas.width = 320;
          canvas.height = 180;
          const ctx = canvas.getContext('2d');
          ctx.fillStyle = color;
          const stream = canvas.captureStream(0);
          const draw = () => {
            ctx.fillRect(0, 0, 320, 180);
            stream.getVideoTracks()[0].requestFrame();
          };
          draw();
          setInterval(draw, 40);
          return stream;
        };
        const attach = async (stream, width) => {
          const video = document.createElement('video');
          video.muted = true;
          video.style.width = width + 'px';
          video.srcObject = stream;
          document.body.append(video);
          await video.play();
          return video;
        };
        const sender = new RTCPeerConnection();
        const receiver = new RTCPeerConnection();
        const remote = new Promise(resolve => {
          receiver.ontrack = event => resolve(new MediaStream([event.track]));
        });
        for (const [from, to] of [[sender, receiver], [receiver, sender]]) {
          const queued = [];
          to.addEventListener('signalingstatechange', () => {
            if (to.remoteDescription) for (const candidate of queued.splice(0)) {
              void to.addIceCandidate(candidate);
            }
          });
          from.onicecandidate = ({candidate}) => {
            if (!candidate) return;
            if (to.remoteDescription) void to.addIceCandidate(candidate);
            else queued.push(candidate);
          };
        }
        const share = makeStream('#00cc00');
        sender.addTrack(share.getVideoTracks()[0], share);
        await sender.setLocalDescription(await sender.createOffer());
        await receiver.setRemoteDescription(sender.localDescription);
        await receiver.setLocalDescription(await receiver.createAnswer());
        await sender.setRemoteDescription(receiver.localDescription);
        const local = await attach(makeStream('#cc0000'), 550);
        const received = await remote;
        const video = await attach(received, 320);
        if (control === 'yes') {
          // Reproduce treating an unrelated local preview as incoming video.
          receiver.getReceivers = () => [...RTCPeerConnection.prototype.getReceivers.call(receiver),
                                         {track: local.srcObject.getVideoTracks()[0]}];
        }
        const image = new Image();
        image.src = window.nemoMeetingAudio.captureMeetingFrame();
        await image.decode();
        const pixel = document.createElement('canvas').getContext('2d');
        pixel.drawImage(image, 0, 0);
        video.style.display = 'none';
        let noIncomingFrame;
        try {
          window.nemoMeetingAudio.captureMeetingFrame();
          noIncomingFrame = false;
        } catch (error) {
          noIncomingFrame = error.message.includes('no visible incoming');
        }
        return {
          pixels: [...pixel.getImageData(10, 10, 1, 1).data].slice(0, 3),
          dimensions: [image.naturalWidth, image.naturalHeight],
          noIncomingFrame,
        };
      }, control);
      console.log(JSON.stringify(result));
    } finally {
      await browser.close();
    }
  """
  modules = str(Path(cli).resolve().parent / "node_modules")
  result = subprocess.run(
    [node, "--input-type=module", "-e", script, "meeting-frame-test",
     str(Path(meeting_voice.__file__).with_suffix(".mjs")), "yes" if include_unrelated_video else "no"],
    env={**os.environ, "NODE_PATH": os.pathsep.join(filter(None, (modules, os.environ.get("NODE_PATH"))))},
    cwd=tmp_path, capture_output=True, text=True, timeout=15,
  )
  if "Executable doesn't exist" in result.stderr:
    pytest.skip("Playwright Chromium is not installed")
  assert result.returncode == 0, result.stderr
  return json.loads(result.stdout)


def test_chromium_captures_the_visible_remote_meeting_frame(tmp_path):
  result = _exercise_meeting_frame(tmp_path)
  red, green, blue = result["pixels"]
  assert green > 180 and max(red, blue) < 30
  assert result["dimensions"] == [320, 180]
  assert result["noIncomingFrame"]


def test_control_allowing_unrelated_video_captures_the_local_preview(tmp_path):
  result = _exercise_meeting_frame(tmp_path, include_unrelated_video=True)
  red, green, blue = result["pixels"]
  assert red > 180 and max(green, blue) < 30
  assert not result["noIncomingFrame"]


def test_voice_tool_joins_only_on_model_call_and_returns_lark_failure(monkeypatch):
  calls = []

  class Bridge:
    def __init__(self, url, *, require_wake, doubao):
      assert not require_wake and not doubao
      calls.append(url)

    async def offer(self):
      if len(calls) == 1:
        raise RuntimeError("The guest is still waiting for the host.")

    async def close(self):
      pass

  async def run():
    async with meeting_voice.open_turn_join_tool(LINK) as tool:
      assert tool.bridge is None
      assert calls == []
      assert "report the browser error and end the attempt" in tool.instruction
      command = shlex.split(tool.instruction.split("```sh\n", 1)[1].split("\n```", 1)[0])
      path = command[-1]
      failed = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
      )
      stdout, stderr = await asyncio.wait_for(failed.communicate(), 5)
      assert failed.returncode == 1
      assert not stdout
      assert b"The guest is still waiting for the host." in stderr
      assert tool.bridge is None
      assert calls == [LINK]
      cli = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
      )
      stdout, stderr = await asyncio.wait_for(cli.communicate(), 5)
      assert cli.returncode == 0, stderr.decode()
      assert b"is ready" in stdout
      assert tool.bridge is not None
      assert "is ready" in await meeting_voice._request_join(path)
      assert calls == [LINK, LINK]

  monkeypatch.setattr(meeting_voice, "LarkVoiceBridge", Bridge)
  asyncio.run(run())


def test_meeting_snapshot_command_uses_the_joined_bridge_and_removes_frames_on_leave(monkeypatch):
  async def run():
    frames = asyncio.Queue()
    requests = []
    real_bridge = meeting_voice.LarkVoiceBridge

    class Bridge(real_bridge):
      async def offer(self):
        self._reader = asyncio.create_task(self._read_output())
        return "v=offer"

      async def _write(self, frame):
        requests.append(frame)
        snapshot_id = frame["snapshotId"]
        frames.put_nowait({"snapshotId": snapshot_id - 1, "snapshotError": "stale reply"})
        if snapshot_id == 1:
          frames.put_nowait({"snapshotId": snapshot_id, "snapshotError": "No visible video"})
          return
        Path(frame["snapshotPath"]).write_bytes(b"\xff\xd8test-frame\xff\xd9")
        frames.put_nowait({"snapshotId": snapshot_id, "captured": True})

      async def _read_process(self):
        return await frames.get()

      async def close(self):
        frames.put_nowait({"status": "closed"})
        await self._reader

    monkeypatch.setattr(meeting_voice, "LarkVoiceBridge", Bridge)
    async with asyncio.timeout(8):
      async with meeting_voice.open_turn_join_tool(LINK) as tool:
        socket = shlex.split(tool.instruction.splitlines()[-2])[-1]
        with pytest.raises(RuntimeError, match="not connected"):
          await meeting_voice._request_tool(socket, b"snapshot\n")
        assert "is ready" in await meeting_voice._request_join(socket)
        assert not requests
        with pytest.raises(RuntimeError, match="No visible video"):
          await meeting_voice._request_tool(socket, b"snapshot\n")
        command = shlex.split(tool.bridge.snapshot_command)
        cli = await asyncio.create_subprocess_exec(
          *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        output, errors = await cli.communicate()
        assert cli.returncode == 0, errors.decode()
        image = Path(output.decode().strip())
        assert image.read_bytes() == b"\xff\xd8test-frame\xff\xd9"
        assert image.parent == Path(socket).parent
        assert (image.parent.stat().st_mode & 0o777) == 0o700
      assert not image.exists()
      assert not Path(socket).exists()

  asyncio.run(run())


def test_voice_tool_cancels_pending_browser_join_when_turn_ends(monkeypatch):
  async def run():
    started = asyncio.Event()
    closed = asyncio.Event()

    class Bridge:
      def __init__(self, url, *, require_wake, doubao):
        assert require_wake and doubao
        assert url == LINK

      async def offer(self):
        started.set()
        await asyncio.Event().wait()

      async def close(self):
        closed.set()

    monkeypatch.setattr(meeting_voice, "LarkVoiceBridge", Bridge)
    async with asyncio.timeout(3):
      async with meeting_voice.open_turn_join_tool(LINK, require_wake=True, doubao=True) as tool:
        path = shlex.split(tool.instruction.split("```sh\n", 1)[1].split("\n```", 1)[0])[-1]
        pending = asyncio.create_task(meeting_voice._request_join(path))
        await started.wait()
      assert closed.is_set()
      with pytest.raises(RuntimeError, match="could not accept"):
        await pending

  asyncio.run(run())


def test_lark_channel_reads_native_card_once_for_browser_voice(monkeypatch):
  load = Mock(return_value=_card())
  monkeypatch.setattr(api, "get_message", load)
  monkeypatch.setattr(LarkChannel, "token", property(lambda self: "token"))
  config_lookup = Mock(side_effect=AssertionError("Meeting tool must work without a config pin"))
  monkeypatch.setattr(group_config, "load_config", config_lookup)
  channel = LarkChannel(CHAT)

  async def handle():
    assert channel.meeting_request(replace(EVENT, chat_id="oc_other"), "",
                                   addressed=False) is None
    first = channel.meeting_request(EVENT, EVENT.text, addressed=False, allow_voice=True)
    duplicate = channel.meeting_request(EVENT, EVENT.text, addressed=False, allow_voice=True)
    assert first is not None and duplicate is not None
    return await asyncio.gather(first(), duplicate())

  result, dup_result = asyncio.run(handle())
  assert NUMBER in result.text
  assert result.voice_url == f"https://vc.larksuite.com/j/{NUMBER}"
  assert dup_result is None
  load.assert_called_once_with("token", EVENT.message_id)
  config_lookup.assert_not_called()


def test_control_without_card_readback_the_relay_placeholder_cannot_join(monkeypatch):
  router = meetings.MeetingMessages(Mock(return_value=_card()))
  monkeypatch.setattr(meetings, "parse_card", lambda *args: ("", False))
  request = router.request(EVENT, EVENT.text, addressed=False, allow_voice=True)
  result = asyncio.run(request())
  assert "Could not read" in result.text
  assert not result.voice_url


@pytest.mark.parametrize("overrides", [
  {"chat_id": "oc_other"}, {"message_id": "om_other"}, {"deleted": True},
  {"msg_type": "text"}, {"body": {"content": "bad JSON"}},
  {"sender": {"sender_type": "app"}},
  {"sender": {"sender_type": "user", "id_type": "open_id", "id": "ou_other"}},
])
def test_unverified_card_cannot_join(overrides):
  router = meetings.MeetingMessages(Mock(return_value={**_card(), **overrides}))
  request = router.request(EVENT, EVENT.text, addressed=True, allow_voice=True)
  result = asyncio.run(request())
  assert "Could not read" in result.text
  assert not result.voice_url


def test_verified_direct_card_offers_main_voice_without_an_at_mention():
  load = Mock(side_effect=[_card(), _card(ended="1798609000000")])
  router = meetings.MeetingMessages(load)
  request = router.request(EVENT, EVENT.text, addressed=False, allow_voice=True)
  active = asyncio.run(request())
  assert active.voice_url == f"https://vc.larksuite.com/j/{NUMBER}"
  assert "```sh" not in active.text

  fresh_router = meetings.MeetingMessages(load)
  ended = fresh_router.request(EVENT, EVENT.text, addressed=False, allow_voice=True)
  result = asyncio.run(ended())
  assert not result.voice_url
  assert "already ended" in result.text


@pytest.mark.parametrize("shared", [
  NUMBER, "870 636 296", LINK, "会议 ID：870 636 296",
  f"Join the meeting:\nMeeting ID: 870 636 296\n{LINK}",
  f"Garland Diego邀请你加入Lark视频会议 会议 ID：870 636 296 会议链接：{LINK}",
])
def test_shared_number_or_link_needs_an_explicit_join(shared):
  load = Mock()
  router = meetings.MeetingMessages(load)
  assert router.request(_text("om_link"), shared, addressed=False) is None
  assert router.request(_text("om_unaddressed"), "加入", addressed=False) is None
  load.assert_not_called()
  request = router.request(_text("om_join"), "请帮我加入会议", addressed=True, allow_voice=True)
  assert NUMBER in asyncio.run(request()).voice_url


@pytest.mark.parametrize("target", [NUMBER, LINK])
@pytest.mark.parametrize("addressed", [False, True])
def test_removed_meeting_join_command_provides_no_meeting_context(target, addressed):
  router = meetings.MeetingMessages(Mock())
  assert router.request(_text("om_removed"), f"/meeting join {target}",
                        addressed=addressed, allow_voice=True) is None
  assert router.request(_text("om_followup"), "进来一起聊两句吧",
                        addressed=True, allow_voice=True) is None


def test_control_restoring_meeting_join_syntax_provides_a_voice_tool(monkeypatch):
  pattern = meetings._JOIN.pattern.replace("^(?:", r"^(?:/meeting[ \t]+join|", 1)
  monkeypatch.setattr(meetings, "_JOIN", re.compile(pattern, meetings._JOIN.flags))
  router = meetings.MeetingMessages(Mock())
  request = router.request(_text("om_removed"), f"/meeting join {LINK}",
                           addressed=True, allow_voice=True)
  assert asyncio.run(request()).voice_url == LINK


def test_explicit_target_and_quoted_target_stay_in_their_context():
  router = meetings.MeetingMessages(Mock())
  router.request(_text("om_old", thread_id="omt_one"), NUMBER, addressed=True)
  router.request(_text("om_new", thread_id="omt_one"), "111222333", addressed=True)
  reply = _text("om_reply", thread_id="omt_one", parent_id="om_old")
  request = router.request(reply, "加入", addressed=True, allow_voice=True)
  assert asyncio.run(request()).voice_url == f"https://vc.larksuite.com/j/{NUMBER}"
  no_target = _text("om_other_thread", thread_id="omt_two")
  assert router.request(no_target, "加入", addressed=True) is None
  assert "Ask for one" in _prepare(router.request(no_target, "加入会议", addressed=True))
  explicit = _text("om_explicit", thread_id="omt_two")
  invitation = f"请加入会议 {LINK}"
  assert router.request(explicit, invitation, addressed=False, allow_voice=True) is None
  requested = router.request(explicit, invitation, addressed=True, allow_voice=True)
  assert asyncio.run(requested()).voice_url == LINK


@pytest.mark.parametrize("text", ["加入", "请加入项目", "加入 这个小组", "join", "join the team"])
def test_ordinary_join_requests_without_meeting_context_stay_in_chat(text):
  router = meetings.MeetingMessages(Mock())
  assert router.request(_text("om_chat"), text, addressed=True) is None


def test_forwarded_internal_and_ambiguous_messages_cannot_join():
  load = Mock()
  router = meetings.MeetingMessages(load)
  assert router.request(replace(EVENT, msg_type="merge_forward"), LINK, addressed=True) is None
  assert router.request(replace(EVENT, is_internal=True), "", addressed=True) is None
  ambiguous = f"请加入会议 {LINK} https://vc-sg.larksuite.com/j/111222333"
  spoofed = f"请加入会议 https://vc-sg.larksuite.com.example.org/j/{NUMBER}"
  for index, text in enumerate((ambiguous, spoofed)):
    action = router.request(_text(f"om_invalid_{index}"), text, addressed=True)
    assert "Ask for one" in _prepare(action)
  load.assert_not_called()


def test_doubao_and_codex_share_join_instructions(tmp_path):
  path = tmp_path / "join.sock"
  doubao = meeting_voice._TurnJoinTool(LINK, path, doubao=True)
  codex = meeting_voice._TurnJoinTool(LINK, path)
  assert doubao.instruction == codex.instruction
  assert "内置飞书工具" not in doubao.instruction
