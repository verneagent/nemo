"""macOS 2.43.6 native smoke test. Run directly with python3.

Run in isolated children with network denied. Compare Core Audio access.
Each startup case receives no PCM. Media cases never start a session.
"""
from contextlib import ExitStack
import ctypes as c
import hashlib
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time

BUILD = "2ca6c754ae711b7b5de34fae9903038caf6340aba1eadd87432ffa2feb5ce01e"
FIELDS = ("app", "name", "channel", "version", "device", "os", "model")
# Match the native fixture's bit assignments. Each value selects synthetic
# fields and the independently expected log marker (4=config, 8=create failed).
HOST = {
  "startup-empty-host": (0, 8),
  "startup-app": (1, 8),
  "startup-no-device": (127 ^ 16, 8),
  "startup-device": (16, 4),
  "startup-test-host": (127, 4),
}
STARTUP = ("startup", "startup-late", "startup-no-id", "startup-create", *HOST)
TEST_MMT = {"mmt_config": {"mmt_app_id": "offline-placeholder",
                           "biz_id": "voice_call", "stream_app": "doubao"}}
P = c.c_void_p
I = c.c_int


class Frame(c.Structure):
  # Only data and size are used. Leave the rest of this build's ABI zeroed.
  _fields_ = [("data", P), ("size", I), ("reserved", c.c_ubyte * 44)]


def check(condition, label):
  if not condition:
    raise RuntimeError(label)


def loaded_components(library: Path) -> set[str]:
  """Return only selected bundle components mapped in this test process."""
  dyld = c.CDLL(None)
  dyld._dyld_image_count.restype = c.c_uint32
  dyld._dyld_get_image_name.argtypes = [c.c_uint32]
  dyld._dyld_get_image_name.restype = c.c_char_p
  directory = library.resolve().parent
  paths = {directory / name for name in (library.name, "libDoubaoMMT.dylib", "libsscronet.dylib")}
  paths.add(directory.parent / "Doubao Browser Framework")
  names = {path.name for path in paths}
  loaded = set()
  for index in range(dyld._dyld_image_count()):
    raw = dyld._dyld_get_image_name(index)
    if raw:
      path = Path(raw.decode(errors="replace"))
      if path.name in names and path.resolve() in paths:
        loaded.add(path.name)
  return loaded


def probe(library: Path, case: str, logger: str):
  bind_engine = case in ("bound", "play-only", "send-only", "no-coreaudio")
  check(hashlib.sha256(library.read_bytes()).hexdigest() == BUILD, "Unsupported OmniAV build")
  if case == "components":
    before = loaded_components(library)
    check(not before, "Unexpected preloaded components")
  lib = c.CDLL(str(library))
  if case == "components":
    after = loaded_components(library)
    print("Added during library load:", sorted(after - before))
    check(after == {library.name, "libDoubaoMMT.dylib", "libsscronet.dylib"},
          "Unexpected transport dependencies for this build")
    return

  def fn(name, result, *types):
    native = getattr(lib, name)
    native.argtypes = types
    native.restype = result
    return native

  if case in STARTUP:
    diagnostics = c.CDLL(logger)
    diagnostics.install_logger.argtypes = [P]
    diagnostics.install_logger.restype = None
    diagnostics.install_logger(lib.inject_alog_injection)
    diagnostics.startup_flags.restype = c.c_uint
    if case in HOST:
      diagnostics.install_fixture.argtypes = [P, c.c_uint]
      diagnostics.install_fixture.restype = None
      diagnostics.install_fixture(lib.inject_appinfo_injection, HOST[case][0])
      diagnostics.requested_fields.restype = c.c_uint

  # Desktop defaults. Record and play packets have different durations.
  def audio_format(rate, duration):
    return dict(sample_rate=rate, channel=1, bit=16, per_frame_ms=duration)

  audio = dict(type=4, codec_type=1, record_format=audio_format(16000, 20),
               play_format=audio_format(24000, 10))
  received = queue.Queue()

  @c.CFUNCTYPE(None, P, c.POINTER(Frame))
  def played(context, ptr):
    frame = ptr.contents
    received.put(c.string_at(frame.data, 480) if frame.data and frame.size == 480 else b"")

  with ExitStack() as cleanup:
    sdk = fn("omni_av_sdk_create", P, c.c_char_p)(b"nemo-offline")
    check(sdk, "SDK creation failed")
    cleanup.callback(fn("omni_av_sdk_destroy", None, P), sdk)
    service = fn("omni_av_sdk_get_media_service", P, P)(sdk)
    check(service, "No media service")
    config = P()
    metadata = dict(session_type=2, biz_id="voice_call", stream_app="doubao", audio_config=audio)
    if case in ("startup-create", "startup-no-id", *HOST):
      mmt = TEST_MMT["mmt_config"].copy()
      if case == "startup-no-id":
        del mmt["mmt_app_id"]
      metadata["mmt_config"] = mmt
    fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(config), json.dumps(metadata).encode())
    cleanup.callback(fn("CharList_free", None, P, I), config, 1)
    release = fn("omni_av_audio_player_destroy", None, P)
    if bind_engine:
      engine = fn("omni_av_pc_audio_engine_create_from_json", P, c.c_char_p)(b"{}")
      check(engine, "No Mac engine")
      cleanup.callback(fn("omni_av_pc_audio_engine_destroy", None, P), engine)
      result = fn("omni_av_pc_audio_engine_initialize", I, P)(engine)
      if case == "no-coreaudio":
        print("Core Audio lookup denied, engine initialization returned", result)
        return
      check(result == 0, "Engine initialization failed")
      external = fn("omni_av_pc_audio_engine_get_player", P, P)(engine)
      check(external, "No Mac player")
      cleanup.callback(release, external)

    session = fn("omni_media_service_create_session", P, P, P)(service, config)
    check(session, "Session creation failed")
    cleanup.callback(fn("omni_media_service_remove_session", None, P, P), service, session)
    state = fn("omni_media_session_state", I, P)
    check(state(session) == 0, "Unexpected initial state")
    if case in STARTUP:
      observe_startup(fn, session, state, TEST_MMT if case == "startup-late" else {})
      print("Components after offline stop:", sorted(loaded_components(library)))
      diagnostics.session_stages.restype = c.c_uint
      stages = diagnostics.session_stages()
      print("startSession marker=", bool(stages & 1), "onSessionStarted marker=", bool(stages & 2),
            "playback_render marker=", bool(stages & 4))
      check(not (stages & 6), "Unexpected session acknowledgement or playback while offline")
      flags = diagnostics.startup_flags()
      print(case, "missing_mmt_id=", bool(flags & 1), "missing_app_info=", bool(flags & 2),
            "transport_config_seen=", bool(flags & 4))
      expected = 2 if case == "startup-create" else 1
      if case in HOST:
        mask = diagnostics.requested_fields()
        print("Requested metadata:", [key for i, key in enumerate(FIELDS) if mask & (1 << i)])
        print("transport_create_failed=", bool(flags & 8))
        expected = HOST[case][1]
        check(mask & 16, f"{case}: device field never requested")
      check(flags == expected, f"{case}: unexpected startup diagnostics {flags}")

      return
    if bind_engine:
      register = fn("omni_media_session_register_audio_player", I, P, P)
      check(register(session, external) == 0, "Player registration failed")
    get_player = fn("omni_media_session_get_audio_player", P, P)
    for _ in range(50):
      player = get_player(session)
      check(player, "No session player")
      if not bind_engine or P.from_address(player).value == P.from_address(external).value:
        break
      release(player)
      time.sleep(.01)
    else:
      raise RuntimeError("Session did not bind the Mac player")
    cleanup.callback(release, player)
    observer = fn("omni_av_audio_player_observer_create_v2", P, *([P]*8), c.c_char_p)(
      None, played, None, None, None, None, None, None, b"nemo")
    check(observer, "No player observer")
    cleanup.callback(fn("omni_av_audio_player_observer_destroy", None, P), observer)
    check(fn("omni_av_audio_player_add_observer", I, P, P)(player, observer) == 0, "Observer failed")
    cleanup.callback(fn("omni_av_audio_player_remove_observer", I, P, P), player, observer)

    send = fn("omni_media_session_send_audio_frame", I, P, c.POINTER(Frame))
    play = fn("omni_av_audio_player_play_frame", I, P, c.POINTER(Frame))
    expected = []
    buffers = []
    submitted = 0
    for index in range(50):
      if case != "play-only":
        data = bytes((index + 1, 0, 255 - index, 255)) * 160
        buf = c.create_string_buffer(data)
        frame = Frame(c.addressof(buf), len(data))
        buffers.append((buf, frame))
        check(send(session, c.byref(frame)) == 0, "Local frame submission failed")
        submitted += 1
      if case == "send-only":
        time.sleep(.02)
        continue
      for phase in (0, 1):
        playback = bytes((index + 1, 0, phase, 0)) * 120
        block = c.create_string_buffer(playback)
        packet = Frame(c.addressof(block), len(playback))
        buffers.append((block, packet))
        check(play(player, c.byref(packet)) == 0, "Local playback submission failed")
        expected.append(playback)
        time.sleep(.01)
    time.sleep(.25)
    actual = []
    while not received.empty():
      actual.append(received.get_nowait())
    print(f"{case}: sent={submitted}, played={len(expected)}, callbacks={len(actual)}, state={state(session)}")
    check(state(session) == 0, "Unexpected session state change")
    check(actual == (expected if bind_engine else []), "Unexpected callback data or order")


def observe_startup(fn, session, state, metadata):
  """Inspect asynchronous startup errors with no credentials, audio or network."""
  to_text = fn("CharList_to_c", c.c_char_p, P)
  events = queue.Queue()

  @c.CFUNCTYPE(None, P, I, P)
  def status(context, code, description):
    events.put((code, (to_text(description) or b"")[:512]))

  observer = fn("omni_media_session_observer_create", P, P, P, P, P, P, c.c_char_p)(
    None, status, None, None, None, b"nemo-offline")
  check(observer, "Cannot create status observer")
  with ExitStack() as cleanup:
    cleanup.callback(fn("omni_media_session_observer_destroy", None, P), observer)
    check(fn("omni_media_session_add_observer", I, P, P)(session, observer) == 0, "Observer failed")
    cleanup.callback(fn("omni_media_session_remove_observer", I, P, P), session, observer)
    # (Symbol is omni_media_session_remove_observer; the _observer_ infix does
    # not exist in this build and dlsym fails at call time.)
    args = P()
    fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(args), b"{}")
    cleanup.callback(fn("CharList_free", None, P, I), args, 1)
    start_args = P()
    fn("CharList_from_c", None, c.POINTER(P), c.c_char_p)(c.byref(start_args), json.dumps(metadata).encode())
    cleanup.callback(fn("CharList_free", None, P, I), start_args, 1)
    configure = fn("omni_media_session_set_start_config", I, P, P)
    check(configure(session, start_args) == 0, "Start configuration rejected")
    time.sleep(.1)
    result = fn("omni_media_session_start", I, P)(session)
    print("Offline start returned", result)
    try:
      time.sleep(3)
      while not events.empty():
        print("Status", *events.get_nowait())
      print("Session state before stop", state(session))
    finally:
      fn("omni_media_session_stop", I, P, P)(session, args)
      time.sleep(.3)


def ensure_nested_sandbox() -> None:
  # Each case runs under its own sandbox-exec. Inside an outer sandbox the
  # nested apply fails with EPERM before the case starts, which otherwise
  # surfaces as an opaque CalledProcessError from /usr/bin/true.
  probe = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)",
                          "/usr/bin/true"], capture_output=True, text=True)
  if probe.returncode != 0:
    raise SystemExit(f"sandbox-exec cannot nest here: {probe.stderr.strip() or probe.returncode}. "
                     "Rerun outside the outer sandbox (no nested sandbox policy).")


def run_cases(logger: Path | None, cases):
  ensure_nested_sandbox()
  root = Path("/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/Frameworks")
  library = root / "Doubao Browser Framework.framework/Versions/Current/Libraries/libomni_av_c.dylib"
  child = ("import runpy, sys; from pathlib import Path; "
           "runpy.run_path(sys.argv[1])['probe'](Path(sys.argv[2]), sys.argv[3], sys.argv[4])")
  for case in cases:
    policy = "(version 1)(allow default)(deny network*)"
    if case in ("no-coreaudio", "components") or case in STARTUP:
      policy += '(deny mach-lookup (global-name-regex #"^com[.]apple[.]audio.*"))'
    print(f"Running {case}", flush=True)
    subprocess.run(["/usr/bin/sandbox-exec", "-p", policy, sys.executable, "-I", "-u",
                    "-c", child, str(Path(__file__).resolve()), str(library), case, str(logger)],
                   check=True, timeout=12)


def main():
  cases = ("control", "no-coreaudio", "bound", "play-only", "send-only", *STARTUP)
  if sys.argv[1:] == ["--components"]:
    run_cases(None, ("components",))
    return
  if sys.argv[1:] == ["--startup-only"]:
    cases = STARTUP
  elif sys.argv[1:]:
    raise SystemExit("Usage: probe_omniav_offline.py [--startup-only | --components]")
  with tempfile.TemporaryDirectory() as directory:
    logger = Path(directory) / "logger.dylib"
    subprocess.run(["clang++", "-std=c++17", "-dynamiclib", "-Wall", "-Werror",
                    str(Path(__file__).with_name("omniav_offline_log.cc")), "-o", str(logger)], check=True)
    run_cases(logger, cases)


if __name__ == "__main__":
  main()
