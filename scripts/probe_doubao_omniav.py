"""Check locally installed Doubao media entry points without starting a call.

A symbol being present does not establish its ABI, access to a logged-in
session, or delivery of PCM. No native entry point is called by this probe.
"""
import gzip
import mmap
import struct
import re
from pathlib import Path
import plistlib
import subprocess
import sys

SYMBOLS = {
  "host metadata": ("inject_appinfo_injection",),
  "session": (
    "omni_av_sdk_create", "omni_av_sdk_get_media_service",
    "omni_media_service_create_session", "omni_media_session_set_start_config",
    "omni_media_session_start", "omni_media_session_stop",
  ),
  "native recorder and player": (
    "omni_media_session_get_audio_recorder", "omni_av_audio_recorder_start",
    "omni_av_audio_recorder_stop", "omni_media_session_get_audio_player",
    "omni_av_audio_player_pause", "omni_av_audio_player_resume",
  ),
  "audio input": (
    "omni_media_session_register_audio_recorder",
    "omni_media_session_send_audio_frame", "omni_media_session_send_audio_frame_with_ref",
  ),
  "audio processing candidates": (
    "omni_media_session_register_external_audio_processor",
    "omni_av_audio_frame_processor_create_v2",
    "omni_media_session_register_audio_player", "omni_av_audio_player_add_observer",
  ),
  "video input": (
    "omni_media_session_start_video_with_external_capture",
    "omni_media_session_push_with_transcoding_external_video_frame",
  ),
}


def config_markers(js: str) -> dict[str, bool]:
  """Check only structural markers within the native config builder and serializer."""
  builder = js.partition("async createSessionConfigs(e){var")[2][:5000].partition("}async getMediaService(")[0]
  session, _, start = builder.partition("startConfig:")
  serializer = js.partition("async setStartConfig(e){var")[2][:2000].partition("}async setRuntimeParams(")[0]
  return {
    "session_chat_id": "i=t.chat" in session and "conversationId:i.conversationId" in session,
    "start_chat_id": "localCallId:o.localCallId,conversationId:o.conversationId" in start,
    "serialized_chat_id": "conversation_id:e.conversationId" in serializer,
    "browser_builder_stub": 'browser backend: createSessionConfigs not implemented' in js,
  }


def preconnect_hover(chunk: bytes) -> bool:
  """Match the ina module and the same binding on a voice button in this build."""
  module = re.search(rb'\bina\(\w+,\w+,\w+\)\{', chunk)
  if not module or b'.invoke("voice.mmtAccess.request"' not in chunk[module.end():module.end() + 800]:
    return False
  for match in re.finditer(rb'\b(\w+)=\w+\("ina"\)', chunk):
    scope = chunk[match.end():match.end() + 16000].split(b'},ina(', 1)[0]
    if re.search(rb'onMouseEnter:' + match[1] + rb'\.N\b', scope):
      return True
  return False


def launch_markers(chunk: bytes) -> dict[str, bool]:
  """Match this build's consumer without executing any bundled JavaScript."""
  direct = chunk.partition(b'prepareWithoutTask:()=>')[2][:2000].partition(b'enableScenario:')[0]
  redial = chunk.partition(b'voice_launch_snapshot_missing')[2][:500]
  return {
    "cid_from_url": b'conversationId:A.a("cid")' in chunk,
    "existing_id": b'e&&"0"!==e&&!e.startsWith("local")' in chunk,
    "match_task": b'e.filter(e=>e.conversationId===t)' in chunk,
    "wait_for_match": b'if(!(!t&&a.$(s)))return{selected:t,batch:e}' in chunk,
    "default_timeout_30s": b'voice_launch_handoff_timeout"))},i?.ms??3e4)' in chunk,
    "retry_without_task_or_with_snapshot": b'U:function(){return null===s||!!s?.snapshot}' in chunk,
    "ready_requires_ack_and_mic": b"if(this.outcome||!this.ack||!this.mic)return" in chunk,
    "direct_new_chat": b'isNewConversation:!0' in direct,
    "direct_account_check": b'voice_launch_account_missing' in direct,
    "direct_server_choice": b'"voice_chat_enable_rta",{source:eq.Z.serverAB,defaultValue:"0"}' in direct,
    "direct_sdk_branches": (
      b'if(u.y(()=>void 0),"mmt"!==t)return{sdkType:t}' in direct
      and b'}(!0):{sdkType:"speechfe"}' in direct
    ),
    "new_chat_placeholder": (
      b'e.isNewConversation?t.lazyChatId:e.conversationId||t.lazyChatId' in chunk
      and b'lazyChatId:"0"' in chunk
    ),
    "mmt_chat_input": b'conversationId:s.chatId,localCallId:s.callId' in chunk,
    "speechfe_media": (
      b'w=i("YIn")' in chunk and b'new w.p({sampleRate:16e3,cacheRecord:!1})' in chunk
      and b'getOpusInstance()?.decode(i.data)' in chunk
    ),
    "mmt_service_choice": b'"mmt"===t?eh:L' in chunk,
    "session_started_id": b'this.notifyChatIdOnce(e.sessionStarted?.sessionConf?.conversationID)'
      in chunk.partition(b'case D.B.SessionStarted:')[2][:1200],
    "redial_resolved_id": (
      b'r.isNewConversation&&l.$(i)?{...s,conversationId:i,snapshot:{...r,conversationId:i,'
      b'isNewConversation:!1}}' in redial
    ),
    "reply_block_can_supply_id": b't?.isBlock===!0&&(this.notifyChatIdOnce(t.conversationId)' in chunk,
    "resolved_id_event": b'onGetChatId:e=>' in chunk and b'd.q({resolvedChatId:e})' in chunk,
    "connected_and_id_updates": (
      b'let l=i.resolvedChatId||o,d=i.resolvedChatId!==s.resolvedChatId&&g.$(l)' in chunk
      and b'markCallConnected({...t,connectedAt:a}):d?B.Q.setCallCid({...t,cid:l})' in chunk
    ),
    "resolved_id_overrides_config": b'chatId:t.resolvedChatId||e.chatConfig.chatId' in chunk,
  }


def inspect_consumer(version: Path) -> None:
  """Read Chromium DataPack v5 entries. Resource IDs may change across builds."""
  pak = version / "Resources/local_webcontents/biz/biz.pak"
  if not pak.is_file():
    print("No bundled voice consumer archive")
    return
  with pak.open("rb") as binary, mmap.mmap(binary.fileno(), 0, access=mmap.ACCESS_READ) as data:
    if len(data) < 12 or struct.unpack_from("<I", data)[0] != 5:
      print("Unknown DataPack format")
      return
    count = struct.unpack_from("<H", data, 8)[0]
    end = 12 + (count + 1) * 6
    if end > len(data):
      raise ValueError("Truncated DataPack directory")
    entries = list(struct.iter_unpack("<HI", data[12:end]))
    found = False
    for (key, start), (_, stop) in zip(entries, entries[1:]):
      if not end <= start <= stop <= len(data):
        raise ValueError("Invalid DataPack offset")
      chunk = data[start:stop]
      if chunk.startswith(b"\x1f\x8b"):
        chunk = gzip.decompress(chunk)
      if b'voice.mmtAccess.request' in chunk:
        print("MMT preconnect hover", key, preconnect_hover(chunk))
      if b'YIn(A,e,I)' in chunk and b'p:()=>gu' in chunk:
        recorder = chunk.partition(b'gu=class extends At.b')[2][:4800]
        print("SpeechFE media", key, {
          "default_audio": b'getUserMedia({audio:!0})' in recorder,
          "recorder_worklet": b'recorder-audio-worklet-processor' in recorder,
          "player_worklet": b'player-audio-worklet-processor' in chunk,
        })
      if b'defaultBindings:{macos:[s],windows:[t]}' in chunk:
        bindings = re.findall(rb'\["(voice-call\.[a-z-]+)","(Alt\+[A-Z])","Alt\+[A-Z]"\]', chunk)
        if bindings:
          print("Desktop Mac defaults (not active settings)", key,
                {name.decode(): combo.decode() for name, combo in bindings})
      if b"desktop_voice_call_restart_from_chat" in chunk and b"cici_desktop_call_recall" in chunk:
        print("Restart from chat UI", key, "close instead of retry:",
              b'cici_desktop_call_recall":"button_close' in chunk)
      if b"prepareWithoutTask" in chunk and b"voice_launch_handoff_timeout" in chunk:
        print("Voice consumer", key, launch_markers(chunk))
        found = True
    if not found:
      print("Unknown voice consumer layout")


def inspect_launch(version: Path) -> None:
  """Look for source-side launch stages and URL literals without opening URLs."""
  assets = version / "Resources/local_webcontents/extensions/ai-views/static/js/async"
  source = assets / "async-skill-bar-item.js"
  if source.is_file():
    js = source.read_text()
    print("New chat if missing, zero or local:", 'H=!p||"0"===p||p.startsWith("local")' in js)
    start = js.find("voice_window_id_missing")
    if start >= 0:
      launch = js[start:start + 5000]
      stages = [name for name in ("addTask", "publishSnapshot", "publishPermission", "createWindow")
                if f".{name}(" in launch]
      print("Launch references (source order only):", sorted(stages, key=lambda n: launch.index("." + n + "(")))
      print("Window call with CID:", bool(re.search(r"\.createWindow\(\{createFrom:\w+,cid:", launch)))
    else:
      print("Unknown launch layout")
  else:
    print("No skill-bar bundle at expected path")
  methods = set()
  for path in assets.glob("*.js"):
    methods.update(re.findall(rb'"neotix\.voiceChat\.(\w+)"', path.read_bytes()))
  print("Native window bridge:", sorted(name.decode("ascii") for name in methods))
  with (version / "Doubao Browser Framework").open("rb") as binary:
    with mmap.mmap(binary.fileno(), 0, access=mmap.ACCESS_READ) as data:
      print("Voice URL literal in framework:", data.find(b"doubao://doubao-voice-chat\0") >= 0)
  print("URL presence does not establish external launch support.")


def inspect_bridge(version: Path) -> None:
  """Read static declarations only. Do not evaluate JS or access user profiles."""
  entry = version / "Resources/local_webcontents/apps/entry-main/main.js"
  js = entry.read_text()
  print("Native configuration markers:", config_markers(js))
  calls = re.findall(r'\.invoke\("(OmniAV\w+|OmniProvider)","(\w+)"', js)
  for owner in sorted({key for key, _ in calls}):
    print(owner, sorted({name for key, name in calls if key == owner}))
  # Restrict event names to the dispatcher associated with the microphone API.
  end = js.find("async openMic()")
  begin = js.rfind("onRaw(", 0, end)
  if end < 0 or begin < 0 or end - begin > 20000:
    print("Unknown dispatcher layout. Inspect this build manually.")
    return
  dispatch = js[begin:end]
  print("Events", sorted(set(re.findall(r'\.emit\("(\w+)"', dispatch))))
  update = re.search(r'audioUpdateContent:function\(\w+\)\{(.{1,1024}?)\}\(\w+\(\w+\.audio_update_content\)', dispatch)
  if update:
    print("audioUpdateContent fields", sorted(set(re.findall(r'(\w+):\w+\(', update[1]))))
  else:
    print("Unknown audioUpdateContent layout")
  print("Window markers", [name for name in ("desktop.voice-call.launch", "voice.callWindow.probe")
                           if f'"{name}"' in js])


def main() -> int:
  app = Path("/Applications/Doubao.app/Contents")
  with (app / "Info.plist").open("rb") as info:
    print("Doubao", plistlib.load(info)["CFBundleShortVersionString"], flush=True)
  root = app / "Helpers/Doubao Browser.app/Contents/Frameworks/Doubao Browser Framework.framework/Versions"
  version = root / "Current"
  if not version.exists():
    versions = [p for p in root.iterdir() if (p / "Libraries/libomni_av_c.dylib").is_file()]
    if len(versions) != 1:
      raise RuntimeError(f"Cannot select active Doubao framework from {versions}")
    version = versions[0]
  library = version / "Libraries/libomni_av_c.dylib"
  framework = version / "Doubao Browser Framework"
  print(library.resolve(), flush=True)
  imports = subprocess.check_output(["nm", "-u", str(framework)], text=True)
  imported = {line.split()[-1].removeprefix("_") for line in imports.splitlines() if line.strip()}
  inspect_bridge(version)
  inspect_launch(version)
  inspect_consumer(version)
  table = subprocess.check_output(["nm", "-gU", str(library)], text=True)
  exports = {line.split()[-1].removeprefix("_") for line in table.splitlines() if line.strip()}
  missing = False
  for label, names in SYMBOLS.items():
    print(label)
    for name in names:
      found = name in exports
      missing |= not found
      print("  ", "exported" if found else "MISSING",
            "direct-import" if name in imported else "no-direct-import", name)
  print("Not tested: session authorization, audio callbacks, video delivery.")
  return int(missing)


if __name__ == "__main__":
  try:
    sys.exit(main())
  except (OSError, EOFError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
    sys.exit(f"OmniAV probe failed: {exc}")
