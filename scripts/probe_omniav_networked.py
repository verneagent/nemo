"""Networked standalone replay of a real Doubao desktop voice call.

Parses the latest acknowledged call (matched _onSessionStarted traceID) from
the saman log and replays the same session and start configs in a fresh
process carrying the real device identity. Success means onSessionStarted
arrives again for the headless host, i.e. the personal-account cloud call
authorizes an independent client.

Usage: python3 scripts/probe_omniav_networked.py [saman_log]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from probe_omniav_offline import BUILD, P, I, check  # noqa: E402

LOG_ROOT = Path.home() / "Library/Application Support/Doubao/sdk_storage/log"
LIBRARY = (Path("/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app")
           / "Contents/Frameworks/Doubao Browser Framework.framework/Versions/Current"
           / "Libraries/libomni_av_c.dylib")
WAIT_SECONDS = 60.0

CHILD = r'''
import ctypes as c, json, sys, time
from pathlib import Path

library, session_json, start_json, engine_json, scripts_dir, logger, wait = sys.argv[1:8]
sys.path.insert(0, scripts_dir)
from probe_omniav_offline import BUILD, P, I, check
check(__import__("hashlib").sha256(Path(library).read_bytes()).hexdigest() == BUILD,
      "Unsupported OmniAV build")
lib = c.CDLL(library)

def fn(name, result, *types):
    native = getattr(lib, name)
    native.argtypes = types
    native.restype = result
    return native

diag = c.CDLL(logger)
diag.install_logger.argtypes = [P]
diag.install_logger.restype = None
diag.install_logger(lib.inject_alog_injection)
import os
if os.environ.get("OMNIAV_ECHO"):
    diag.set_echo.argtypes = [c.c_int]
    diag.set_echo(1)
diag.install_fixture.argtypes = [P, c.c_uint]
diag.install_fixture.restype = None
diag.install_fixture(lib.inject_appinfo_injection, 127)
# The real app also injects its config-service mechanism document; without it
# the transport loses the client/server ab labels. Feed it through
# ISettingsInjection like the app does.
diag.install_settings.argtypes = [P]
diag.install_settings.restype = None
diag.install_settings(lib.inject_settings_injection)
diag.startup_flags.restype = c.c_uint
diag.session_stages.restype = c.c_uint
diag.session_phases.restype = c.c_uint

# The browser framework starts a cronet engine with TTNet params at boot and
# keeps it as the global context; MMT's initTTNetClient needs that context or
# the transport client stays null. Replicate the framework's engine startup.
import tempfile as _tf
storage = _tf.mkdtemp(prefix="omniav-cronet-")
meta = json.loads(session_json)
start_meta = json.loads(start_json)
raw_header = start_meta.get("header", "{}")
header = json.loads(raw_header) if isinstance(raw_header, str) else raw_header
app_id = (meta.get("quic_config", {}).get("app_id") or "0").encode()
device_id = (header.get("device_id") or "").encode()
cronet = c.CDLL(str(Path(library).parent / "libsscronet.dylib"))

def cfn(name, result, *types):
    native = getattr(cronet, name)
    native.argtypes = types
    native.restype = result
    return native

ttnet = cfn("Cronet_TTNetParams_Create", P)()
check(ttnet, "TTNetParams create failed")
cfn("Cronet_TTNetParams_app_id_set", None, P, c.c_char_p)(ttnet, app_id)
cfn("Cronet_TTNetParams_app_name_set", None, P, c.c_char_p)(ttnet, b"doubao")
cfn("Cronet_TTNetParams_device_id_set", None, P, c.c_char_p)(ttnet, device_id)
# Every TTNetParams field is a string pair; the setters take value pointers,
# so integers arrive as text (disassembly: cbz/copy/tail StringPair_Set).
cfn("Cronet_TTNetParams_device_platform_set", None, P, c.c_char_p)(ttnet, b"3")
cfn("Cronet_TTNetParams_is_main_process_set", None, P, c.c_char_p)(ttnet, b"1")
# engine.cc CHECKs require a non-empty httpdns domain; tnc hosts come from
# the real service log.
cfn("Cronet_TTNetParams_domain_httpdns_set", None, P, c.c_char_p)(ttnet, b"lf3-static.bytednsdoc.com")
cfn("Cronet_TTNetParams_domain_boe_set", None, P, c.c_char_p)(ttnet, b"boe-gateway.byted.org")
cfn("Cronet_TTNetParams_domain_netlog_set", None, P, c.c_char_p)(ttnet, b"logifier.doubao.com")
cfn("Cronet_TTNetParams_tnc_host_first_set", None, P, c.c_char_p)(ttnet, b"tnc3-bjlgy.snssdk.com")
cfn("Cronet_TTNetParams_tnc_host_second_set", None, P, c.c_char_p)(ttnet, b"tnc3-alisc1.snssdk.com")
cfn("Cronet_TTNetParams_tnc_host_third_set", None, P, c.c_char_p)(ttnet, b"tnc3-aliec2.snssdk.com")
params = cfn("Cronet_EngineParams_Create", P)()
check(params, "EngineParams create failed")
cfn("Cronet_EngineParams_ttnet_params_set", None, P, P)(params, ttnet)
cfn("Cronet_EngineParams_storage_path_set", None, P, c.c_char_p)(params, storage.encode())
cfn("Cronet_EngineParams_user_agent_set", None, P, c.c_char_p)(params, b"nemo-omniav")
cfn("Cronet_EngineParams_enable_quic_set", None, P, c.c_int)(params, 1)
engine = cfn("Cronet_Engine_Create", P)()
check(engine, "Cronet engine create failed")
print("cronet engine start ->", cfn("Cronet_Engine_StartWithParams", I, P, P)(engine, params),
      flush=True)

sdk = fn("omni_av_sdk_create", P, c.c_char_p)(b"nemo-networked")
check(sdk, "SDK creation failed")
service = fn("omni_av_sdk_get_media_service", P, P)(sdk)
check(service, "No media service")

# Real calls pre-connect the MMT access before creating the session; without
# it the transport falls back to un-injected config and its TTNet client
# never initializes (no cronet global context in a bare host).
session_meta = json.loads(session_json)
mmt = session_meta.get("mmt_config", {})
pre_cfg = P()
fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(
    c.byref(pre_cfg),
    json.dumps({"biz_id": mmt.get("biz_id", ""),
                "mmt_app_id": mmt.get("mmt_app_id", ""),
                "ppe_lane": mmt.get("ppe_lane", "")}).encode())
pre_rc = fn("omni_media_service_pre_get_mmt_access", I, P, P)(service, pre_cfg)
print("pre_get_mmt_access ->", pre_rc, flush=True)
fn("CharList_free", None, P, I)(pre_cfg, 1)

config = P()
fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(config), session_json.encode())
session = fn("omni_media_service_create_session", P, P, P)(service, config)
check(session, "Session creation failed")
fn("CharList_free", None, P, I)(config, 1)
state = fn("omni_media_session_state", I, P)
check(state(session) == 0, "Unexpected initial state")

# The real call constructs recorder+player and registers both before
# _startLink; a session without audio devices never reaches startSession.
engine = fn("omni_av_pc_audio_engine_create_from_json", P, c.c_char_p)(engine_json.encode())
check(engine, "No Mac audio engine")
check(fn("omni_av_pc_audio_engine_initialize", I, P)(engine) == 0, "Engine initialization failed")
player = fn("omni_av_pc_audio_engine_get_player", P, P)(engine)
recorder = fn("omni_av_pc_audio_engine_get_recorder", P, P)(engine)
check(player and recorder, "Engine lacks player or recorder")
check(fn("omni_media_session_register_audio_player", I, P, P)(session, player) == 0,
      "Player registration failed")
check(fn("omni_media_session_register_audio_recorder", I, P, P)(session, recorder) == 0,
      "Recorder registration failed")

import queue
events = queue.Queue()
to_text = fn("CharList_to_c", c.c_char_p, P)

@c.CFUNCTYPE(None, P, I, P)
def status(context, code, description):
    events.put((code, (to_text(description) or b"")[:300]))

observer = fn("omni_media_session_observer_create", P, P, P, P, P, P, c.c_char_p)(
    None, status, None, None, None, b"nemo-networked")
check(observer, "Cannot create status observer")
check(fn("omni_media_session_add_observer", I, P, P)(session, observer) == 0, "Observer failed")

start_args = P()
fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(start_args), start_json.encode())
check(fn("omni_media_session_set_start_config", I, P, P)(session, start_args) == 0,
      "Start configuration rejected")
fn("CharList_free", None, P, I)(start_args, 1)
result = fn("omni_media_session_start", I, P)(session)
print("Networked start returned", result, flush=True)

deadline = time.time() + float(wait)
acknowledged = False
while time.time() < deadline:
    time.sleep(0.5)
    stages = diag.session_stages()
    if stages & 2:
        acknowledged = True
        break
    while not events.empty():
        print("Status", *events.get_nowait(), flush=True)
while not events.empty():
    print("Status", *events.get_nowait(), flush=True)
stages = diag.session_stages()
print("stages startSession=", bool(stages & 1), "onSessionStarted=", bool(stages & 2),
      "playback_render=", bool(stages & 4), "state=", state(session), flush=True)
flags = diag.startup_flags()
print("flags missing_mmt_id=", bool(flags & 1), "missing_app_info=", bool(flags & 2),
      "transport_config_seen=", bool(flags & 4), "transport_create_failed=", bool(flags & 8),
      flush=True)
PHASES = ("_start", "startRecord", "_createTransport", "obtainTransport", "_startLink",
          "_buildPipelines", "_startSession", "makeStartSessionMessage",
          "onConnectionStateChanged", "_handleConnected")
ph = diag.session_phases()
print("phases:", [name for i, name in enumerate(PHASES) if ph & (1 << i)], flush=True)
fn("omni_media_session_remove_observer", I, P, P)(session, observer)
fn("omni_media_session_observer_destroy", None, P)(observer)
empty = P()
fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(empty), b"{}")
fn("omni_media_session_stop", I, P, P)(session, empty)
fn("CharList_free", None, P, I)(empty, 1)
sys.exit(0 if acknowledged else 1)
'''


def latest_log(explicit: str | None) -> Path:
  if explicit:
    path = Path(explicit)
    if not path.exists():
      raise SystemExit(f"No such log: {path}")
    return path
  # saman_link_router_* and saman_repair_* share the prefix but never hold calls.
  logs = sorted(LOG_ROOT.glob("saman_[0-9]*.log"), key=lambda p: p.stat().st_mtime)
  if not logs:
    raise SystemExit(f"No saman logs under {LOG_ROOT}")
  return logs[-1]


def params_of(line: str) -> dict | None:
  match = re.search(r"<Params=(\{.*\})>", line)
  return json.loads(match.group(1)) if match else None


def transport_params(line: str) -> dict | None:
  """The agRTCConn createTransport line reaches the saman log nested in an
  MmtLogReport envelope with escaped quotes; unescape the content, then parse
  the trailing `params={...}` balanced JSON object."""
  content = re.search(r'"content":"((?:[^"\\]|\\.)*)"', line)
  if content:
    line = (content.group(1).replace('\\\\', '\x00').replace('\\"', '"')
            .replace('\\n', '\n').replace('\x00', '\\'))
  match = re.search(r"params=(\{)", line)
  if not match:
    return None
  try:
    value, _ = json.JSONDecoder().raw_decode(line, match.start(1))
  except json.JSONDecodeError:
    return None
  return value if isinstance(value, dict) else None


def collect(log: Path):
  """Ordered (kind, line index, params). Only start and ack carry a traceID;
  the create line is matched positionally to the start that follows it. The
  transport line carries the normalized bmmt config the real call actually
  connected with (aid, ab labels) and is matched positionally to the ack."""
  events: list[tuple[str, int, dict]] = []
  for index, line in enumerate(log.open(errors="replace")):
    if "createSessionInternal called" in line:
      params = params_of(line)
      if params and "config" in params:
        events.append(("create", index, params))
    elif "setStartConfig called" in line:
      params = params_of(line)
      if params and "config" in params:
        events.append(("start", index, params))
    elif "_onSessionStarted" in line:
      params = params_of(line)
      if params and params.get("traceID"):
        events.append(("ack", index, params))
    elif "createTransport with config" in line:
      params = transport_params(line)
      if params:
        events.append(("transport", index, params))
  return events


def as_json(value) -> str:
  return json.loads(value) if isinstance(value, str) else value


def main() -> int:
  log = latest_log(sys.argv[1] if sys.argv[1:] else None)
  events = collect(log)
  acks = [event for event in events if event[0] == "ack"]
  if not acks:
    raise SystemExit(f"{log.name}: no acknowledged onSessionStarted call to replay")
  ack_index, ack = acks[-1][1], acks[-1][2]
  trace = ack["traceID"]
  starts = [event for event in events
            if event[0] == "start" and event[1] < ack_index and event[2].get("traceID") == trace]
  if not starts:
    raise SystemExit(f"trace {trace}: no setStartConfig before the ack in {log.name}")
  creates = [event for event in events if event[0] == "create" and event[1] < starts[-1][1]]
  if not creates:
    raise SystemExit(f"trace {trace}: no createSessionInternal before the start")

  transports = [event for event in events if event[0] == "transport" and event[1] < ack_index]
  if not transports:
    raise SystemExit(f"trace {trace}: no createTransport before the ack in {log.name}")

  session_cfg = as_json(creates[-1][2]["config"])
  start_cfg = as_json(starts[-1][2]["config"])
  # The mechanism document the real call's config service delivered. The
  # createTransport line only exposes the flattened bmmt params, so rebuild
  # the mechanism section: client/server ab labels are JSON OBJECTS (MMTConfig
  # stores them as raw json) and they demonstrably flow into the transport
  # params. bmmt_config stays the empty string the real session config uses —
  # every shape tried here left aid untouched, because aid comes from the
  # appInfo injection's getAppId, and fp_id is a hardcoded 1289 inside
  # adaptMmtConnectConfig.
  transport = transports[-1][2]
  mechanism = {"mmt_config": {
    "client_ab_label": as_json(transport["bmmt.ab_label"]),
    "server_ab_label": as_json(transport["bmmt.server_ab_label"]),
    "bmmt_config": "",
  }}
  audio = session_cfg.get("audio_config", {})
  rec = audio.get("record_format", {})
  play = audio.get("play_format", {})
  engine_cfg = {
    "platform": "macos",
    "record_sample_rate": rec.get("sample_rate", 16000),
    "record_channels": rec.get("channel", 1),
    "record_frame_ms": rec.get("per_frame_ms", 20),
    "play_sample_rate": play.get("sample_rate", 24000),
    "play_channels": play.get("channel", 1),
    "play_frame_ms": play.get("per_frame_ms", 10),
  }
  header = as_json(start_cfg.get("header", {}))
  # Slot 0 of the appInfo injection is IAppInfoInjection::getAppId, and
  # normalizeMmtInitConfig parses it as a base-10 int into the connect
  # config's aid (disassembly: crossover_get_order -> vtable[2] -> stoi(10)).
  # The real app feeds the quic app id there; feeding the app name left aid=0
  # and access selection failed with invalid_node.
  appinfo = {
    "OMNIAV_APPINFO_APP": session_cfg.get("quic_config", {}).get("app_id", "0"),
    "OMNIAV_APPINFO_NAME": header.get("app_name", "doubao"),
    "OMNIAV_APPINFO_CHANNEL": header.get("channel", ""),
    "OMNIAV_APPINFO_VERSION": header.get("pc_version", header.get("app_version", "")),
    "OMNIAV_APPINFO_DEVICE": header.get("device_id", ""),
    "OMNIAV_APPINFO_OS": f'{header.get("os", "")} {header.get("os_version", "")}'.strip(),
    "OMNIAV_APPINFO_MODEL": header.get("device_type", ""),
  }
  chat = start_cfg.get("chat", {})
  print(f"Replaying trace {trace} from {log.name}", flush=True)
  print("  acknowledged sessionID:", ack.get("sessionID"), flush=True)
  print("  biz:", session_cfg.get("biz_id"), "stream_app:", session_cfg.get("stream_app"),
        "conversation:", chat.get("conversation_id"), "uid:", chat.get("uid"), flush=True)
  print("  appInfo:", {key.rsplit("_", 1)[1]: value for key, value in appinfo.items()}, flush=True)
  print("  mechanism:", json.dumps(mechanism, sort_keys=True), flush=True)
  if not appinfo["OMNIAV_APPINFO_DEVICE"]:
    raise SystemExit("Start config header carries no device_id; cannot impersonate the device")

  with tempfile.TemporaryDirectory() as directory:
    logger = Path(directory) / "logger.dylib"
    subprocess.run(["clang++", "-std=c++17", "-dynamiclib", "-Wall", "-Werror",
                    str(SCRIPTS / "omniav_offline_log.cc"), "-o", str(logger)], check=True)
    env = {**os.environ, **appinfo, "OMNIAV_MECHANISM_CONFIG": json.dumps(mechanism)}
    completed = subprocess.run(
        [sys.executable, "-I", "-u", "-c", CHILD, str(LIBRARY),
         json.dumps(session_cfg), json.dumps(start_cfg), json.dumps(engine_cfg),
         str(SCRIPTS), str(logger), str(WAIT_SECONDS)],
        env=env, timeout=WAIT_SECONDS + 20)
    return completed.returncode


if __name__ == "__main__":
  raise SystemExit(main())