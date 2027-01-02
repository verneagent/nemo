"""Compare macOS Doubao's headless CLI to Chrome with a local data page.

Run after quitting Doubao. Its launcher may ignore Chromium flags, including
the profile directory, and show a normal window. No login or calls required.
"""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import tempfile

_ROOT = Path("/Applications/Doubao.app/Contents")
_TARGETS = {
  "chrome": Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
  "desktop": _ROOT / "MacOS/Doubao",
  "browser": _ROOT / "Helpers/Doubao Browser.app/Contents/MacOS/Doubao Browser",
}
_MARKER = b"<title>nemo-smoke-test</title>"


def running() -> bool:
  result = subprocess.run(["/usr/bin/pgrep", "-x", "Doubao|Doubao Browser"],
                          stdout=subprocess.DEVNULL)
  if result.returncode not in (0, 1):
    raise RuntimeError("Could not check for a running Doubao instance")
  return result.returncode == 0


def probe(exe: Path) -> bool:
  with tempfile.TemporaryDirectory() as tmp:
    profile = Path(tmp) / "profile"
    env = {"HOME": tmp, "TMPDIR": tmp + "/", "PATH": "/usr/bin:/bin", "CFFIXED_USER_HOME": tmp}
    cmd = [str(exe), "--headless", "--dump-dom", "--no-first-run", "--disable-background-networking",
           f"--user-data-dir={profile}", "data:text/html," + _MARKER.decode()]
    with tempfile.TemporaryFile() as out:
      proc = subprocess.Popen(cmd, cwd=tmp, env=env, start_new_session=True,
                              stdout=out, stderr=subprocess.DEVNULL)
      timed_out = False
      try:
        proc.wait(timeout=15)
      except subprocess.TimeoutExpired:
        timed_out = True
      finally:
        if proc.poll() is None:
          os.killpg(proc.pid, signal.SIGTERM)
          try:
            proc.wait(timeout=4)
          except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
      out.seek(0)
      dom = b"<html><head>" + _MARKER in out.read(65536)
    print(f"{exe.name}: DOM={dom} timeout={timed_out} exit={proc.returncode}")
    return dom


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("target", choices=_TARGETS)
  args = parser.parse_args()
  if args.target != "chrome" and running():
    parser.error("Doubao already running. Cold launch cannot be measured.")
  if not probe(_TARGETS[args.target]):
    raise SystemExit(1)


if __name__ == "__main__":
  main()
