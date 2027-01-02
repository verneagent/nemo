"""Read the two ARM64 audio factory guards in Doubao 2.43.6. No SDK execution."""
import hashlib
from pathlib import Path
import re
import subprocess

BUILD = "2ca6c754ae711b7b5de34fae9903038caf6340aba1eadd87432ffa2feb5ce01e"
# Entry after locking, fall-through to factory preparation, early exit.
RECORDER = (0x1AF87C, 0x1AF8B0, 0x1AF95C)
PLAYER = (0x1B0D8C, 0x1B0DC4, 0x1B0EB8)


def instructions(lib, guard):
  start, end, _ = guard
  result = subprocess.check_output([
    "xcrun", "llvm-objdump", "-d", "--no-show-raw-insn",
    f"--start-address={start:#x}", f"--stop-address={end:#x}", str(lib),
  ], text=True)
  return {int(addr, 16): op.split(" <")[0].strip()
          for addr, op in re.findall(r"^\s*([0-9a-f]+):\s+(.+)$", result, re.M)}


def enters_factory(code, guard, recorder, player):
  """Follow just the pinned pre-initialization guards with synthetic object presence."""
  pc, factory, early = guard
  # Non-null pointers are represented by 1. Registration clears the ownership
  # flags at 0x160 and 0x161. Assume the controller is still mutable.
  fields = {0x140: int(recorder), 0x150: int(player), 0x160: 0, 0x161: 0, 0x165: 0}
  regs = {}
  for _ in range(len(code) + 1):
    if pc in (factory, early):
      return pc == factory
    op, *args = re.split(r"[\s,]+", code[pc])
    pc += 4
    if op in ("ldr", "ldrb") and args[1] == "[x19":
      regs[args[0]] = fields[int(args[2].strip("#]"), 0)]
    elif op == "cmp":
      regs["ne"] = regs[args[0]] != int(args[1].lstrip("#"), 0)
    elif op == "orr":
      regs[args[0]] = regs[args[1]] | regs[args[2]]
    elif op in ("b", "b.ne", "cbz", "cbnz", "tbz", "tbnz"):
      if op in ("b", "b.ne"):
        take = op == "b" or regs["ne"]
      else:
        value = regs[args[0]]
        if op.startswith("t"):
          value &= 1 << int(args[1].lstrip("#"), 0)
        take = bool(value) == op.endswith("nz")
      if take:
        pc = int(args[-1], 0)
    else:
      raise ValueError(f"Unexpected guard instruction: {op}")
  raise ValueError("Guard did not terminate")


def main():
  lib = Path("/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/Frameworks/"
             "Doubao Browser Framework.framework/Versions/Current/Libraries/libomni_av_c.dylib")
  if hashlib.sha256(lib.read_bytes()).hexdigest() != BUILD:
    raise SystemExit("Unsupported OmniAV build")
  for guard, name in [(RECORDER, "recorder"), (PLAYER, "player")]:
    code = instructions(lib, guard)
    for rec, play in [(False, False), (True, False), (False, True), (True, True)]:
      factory = enters_factory(code, guard, rec, play)
      print(name, "recorder_present=", rec, "player_present=", play, "factory_path=", factory)
      if factory != (not (rec and play)):
        raise RuntimeError("Unexpected pre-initialization path")


if __name__ == "__main__":
  main()
