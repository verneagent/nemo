"""Check locally installed Doubao media entry points without starting a call.

A symbol being present does not establish its ABI, access to a logged-in
session, or delivery of PCM. No native entry point is called by this probe.
"""
import ctypes
from pathlib import Path
import plistlib
import subprocess
import sys

SYMBOLS = {
  "session": (
    "omni_av_sdk_create", "omni_av_sdk_get_media_service",
    "omni_media_service_create_session", "omni_media_session_set_start_config",
    "omni_media_session_start", "omni_media_session_stop",
  ),
  "audio input": (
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
  sdk = ctypes.CDLL(str(library))
  missing = False
  for label, names in SYMBOLS.items():
    print(label)
    for name in names:
      found = hasattr(sdk, name)
      missing |= not found
      print("  ", "exported" if found else "MISSING",
            "direct-import" if name in imported else "no-direct-import", name)
  print("Not tested: session authorization, audio callbacks, video delivery.")
  return int(missing)


if __name__ == "__main__":
  try:
    sys.exit(main())
  except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
    sys.exit(f"OmniAV probe failed: {exc}")
