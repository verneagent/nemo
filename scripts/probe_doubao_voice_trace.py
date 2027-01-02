"""Correlate one local call with macOS queue creation. Never output raw log lines."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import subprocess

HEAD = re.compile(rb"^\[(\d+):\d+:(\d{4}/\d{6})\.(\d{1,6}):")
MARKERS = {
  "record": (b"av_pc_mac_audio_recorder.cpp", b"startRecord"),
  "render": (b"av_pc_mac_audio_player.cpp", b"playback_render"),
  "stop": (b"av_pc_mac_audio_recorder.cpp", b"stopRecord"),
  "mmt": (b"mmt_link_service.cpp",),
}


STAGES = {
  "request": (b"mmt_link_service.cpp", b"startSession"),
  "ack": (b"mmt_link_service.cpp", b"onSessionStarted"),
  "record": MARKERS["record"],
  "render": MARKERS["render"],
  "stop": MARKERS["stop"],
}


def collect(lines, start, end, queues, *, startup=False):
  events = defaultdict(set)
  for line in lines:
    match = HEAD.match(line)
    if not match or not start <= match[2] < end or b"OMNIAV" not in line:
      continue
    pid = int(match[1])
    if pid not in queues or match[2] < queues[pid]:
      continue
    stamp = match[2]
    if startup:
      stamp += b"." + match[3].ljust(6, b"0")
      if b"mmt_link_service.cpp" in line and b"onMoQConnectionStateChanged" in line and re.search(
          rb"\bconnected\b", line) and not re.search(rb"\bdisconnected\b", line):
        events[pid].add((stamp, "connected"))
    for name, terms in (STAGES if startup else MARKERS).items():
      if all(term in line for term in terms):
        events[pid].add((stamp, name))
  return events


def timeline(events):
  candidates = []
  for pid, rows in events.items():
    times = {name: sorted(t for t, key in rows if key == name) for name in MARKERS}
    if any(not v for v in times.values()) or len(times["record"]) != 1 or len(times["stop"]) != 1:
      continue
    start, stop = times["record"][0], times["stop"][0]
    render = times["render"][0]
    if start <= render <= stop and any(start <= t <= stop for t in times["mmt"]):
      candidates.append((pid, start, render, stop))
  return candidates[0] if len(candidates) == 1 else None


def startup_times(events):
  """Require one complete request/ack/record/stop chain, even for silent calls."""
  candidates = []
  for rows in events.values():
    times = {name: sorted(t for t, key in rows if key == name) for name in (*STAGES, "connected")}
    if not times["request"] or not times["connected"]:
      continue
    if any(len(times[name]) != 1 for name in ("ack", "record", "stop")):
      continue
    keys = ["request", "connected", "ack", "record"]
    if times["render"]:
      keys.append("render")
    keys.append("stop")
    stamps = [times[k][0] for k in keys]
    if stamps != sorted(stamps) or times["request"][-1] > stamps[2]:
      continue
    parsed = [datetime.strptime(t.decode().split("/")[1], "%H%M%S.%f") for t in stamps]
    candidates.append({k: round((t - parsed[0]).total_seconds() * 1000) for k, t in zip(keys, parsed)})
  return candidates[0] if len(candidates) == 1 else None


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("start", type=datetime.fromisoformat, help="local time YYYY-MM-DDTHH:MM:SS")
  parser.add_argument("--seconds", type=int, default=45)
  parser.add_argument("--startup", action="store_true", help="show relative times including session ack")
  args = parser.parse_args()
  start = args.start
  end = start + timedelta(seconds=args.seconds)
  if (not 1 <= args.seconds <= 120 or start.tzinfo or start.date() != datetime.now().date()
      or end.date() != start.date()):
    parser.error("use a same-day local time and 1-120 seconds")
  fmt = "%m%d/%H%M%S"
  result = subprocess.run([
    "/usr/bin/log", "show", "--info", "--style", "ndjson", "--start", str(start), "--end", str(end),
    "--predicate", 'process == "Doubao Browser Helper" AND category == "AQ"',
  ], check=True, stdout=subprocess.PIPE, timeout=30)
  queues = {}
  for line in result.stdout.splitlines():
    if line.startswith(b"{"):
      row = json.loads(line)
      if "New %s" in row.get("formatString", ""):
        stamp = datetime.fromisoformat(row["timestamp"]).strftime(fmt).encode()
        queues.setdefault(row["processID"], stamp)
  root = Path.home() / "Library/Application Support/Doubao/sdk_storage/log"
  events = defaultdict(set)
  for path in root.rglob("*.log"):
    if not queues or path.is_symlink() or not path.is_file() or path.stat().st_mtime < start.timestamp():
      continue
    with path.open("rb") as stream:
      found = collect(stream, start.strftime(fmt).encode(), end.strftime(fmt).encode(), queues, startup=args.startup)
      for pid, records in found.items():
        events[pid].update(records)
  if args.startup:
    offsets = startup_times(events)
    if offsets is None:
      raise SystemExit("Inconclusive: no unique session startup trace")
    print("Milliseconds since start request:", offsets)
    return
  times = timeline(events)
  if not times:
    raise SystemExit("Inconclusive: no unique OmniAV/MMT trace")
  print("OmniAV/MMT: queue, record, render, stop (local HHMMSS)")
  pid, *times = times
  print(*(t[-6:].decode() for t in (queues[pid], *times)))


if __name__ == "__main__":
  main()
