"""Headless Lark media transport. The coding agent owns the voice session."""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from ..coding_agent import VoiceProgress
  from .meeting_wake import MeetingWakeDetector


log = logging.getLogger(__name__)


class LarkVoiceBridge:
  def __init__(self, url: str, *, require_wake: bool = False):
    self._url = url
    self._require_wake = require_wake
    self._wake_detector: MeetingWakeDetector | None = None
    self._spoken_generation: int | None = None
    self._last_spoken_generation = -1
    self._process: asyncio.subprocess.Process | None = None
    self._offer = ""

  async def offer(self) -> str:
    if self._offer:
      return self._offer
    node = shutil.which("node")
    if not node:
      raise RuntimeError("Node.js is required for Lark meeting voice.")
    if self._require_wake:
      from .meeting_wake import MeetingWakeDetector

      self._wake_detector = await asyncio.to_thread(MeetingWakeDetector)
    env = {key: os.environ[key] for key in (
      "PATH", "HOME", "TMPDIR", "LANG", "NODE_PATH", "PLAYWRIGHT_BROWSERS_PATH",
    ) if key in os.environ}
    cli = shutil.which("playwright-cli")
    if cli:
      modules = str(Path(cli).resolve().parent / "node_modules")
      env["NODE_PATH"] = os.pathsep.join(filter(None, (modules, env.get("NODE_PATH"))))
    args = [node, str(Path(__file__).with_name("meeting_voice.mjs")), self._url]
    if self._require_wake:
      args.append("--wake-word")
    self._process = await asyncio.create_subprocess_exec(
      *args,
      env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(60):
      frame = await self._read()
    offer = frame.get("sdp")
    if not isinstance(offer, str) or not offer:
      raise RuntimeError("Lark meeting voice produced no WebRTC offer.")
    self._offer = offer
    return offer

  async def answer(self, sdp: str) -> None:
    await self._write({"sdp": sdp})
    if (await self._read()).get("status") != "connected":
      raise RuntimeError("Lark meeting voice did not connect.")

  async def set_progress(self, progress: VoiceProgress) -> None:
    try:
      async with asyncio.timeout(1):
        await self._write({"activity": progress.activity, "detail": progress.detail})
    except (OSError, RuntimeError, TimeoutError) as exc:
      log.debug("Could not update the Lark meeting status video: %s", exc)

  async def _write(self, frame: dict[str, str | int]) -> None:
    process = self._process
    if process is None or process.stdin is None or process.stdin.is_closing():
      raise RuntimeError("Lark meeting voice process is closed.")
    process.stdin.write(json.dumps(frame).encode() + b"\n")
    await process.stdin.drain()

  async def lock_input(self) -> None:
    generation = self._spoken_generation
    if generation is None:
      return
    self._spoken_generation = None
    try:
      async with asyncio.timeout(1):
        await self._write({"gate": "lock", "generation": generation})
    except (OSError, RuntimeError, TimeoutError) as exc:
      log.debug("Could not lock the Lark meeting voice input: %s", exc)

  async def wait_closed(self, on_wake: Callable[[], Awaitable[None]]) -> None:
    last_activation = -1
    pending_activation: int | None = None
    while True:
      frame = await self._read()
      if frame.get("status") == "closed":
        return
      opened = frame.get("wakeOpened")
      if type(opened) is int:
        if opened == pending_activation:
          pending_activation = None
          await on_wake()
        continue
      encoded, awake, generation = frame.get("wakeAudio"), frame.get("awake"), frame.get("generation")
      captured_at = frame.get("capturedAt")
      detector = self._wake_detector
      if (detector is None or not isinstance(encoded, str) or not isinstance(awake, bool)
          or type(generation) is not int or generation < 0 or type(captured_at) is not int):
        raise RuntimeError("Lark meeting voice disconnected.")
      pcm = base64.b64decode(encoded, validate=True)
      if len(pcm) != detector.packet_bytes:
        raise RuntimeError("Invalid audio block for local Lark wake detection.")
      command = await asyncio.to_thread(detector.process, pcm, awake=awake, generation=generation)
      if command == "wake":
        if generation <= last_activation:
          continue
        last_activation = generation
        pending_activation = generation
      if awake and command and generation > self._last_spoken_generation:
        self._last_spoken_generation = generation
        self._spoken_generation = generation
      if command:
        await self._write({"gate": command, "generation": generation, "capturedAt": captured_at})

  async def _read(self) -> dict[str, object]:
    assert self._process is not None and self._process.stdout is not None
    line = await self._process.stdout.readline()
    if not line:
      raise RuntimeError("Lark meeting voice process exited.")
    value = json.loads(line)
    if not isinstance(value, dict):
      raise RuntimeError("Invalid message from the Lark meeting voice process.")
    if value.get("error"):
      raise RuntimeError(str(value["error"]))
    return value

  async def close(self) -> None:
    process = self._process
    if process is None:
      return
    if process.stdin is not None:
      process.stdin.close()
    try:
      await asyncio.wait_for(process.wait(), timeout=4)
    except TimeoutError:
      try:
        process.kill()
      except ProcessLookupError:
        pass
      await process.wait()


class _TurnJoinTool:
  def __init__(self, url: str, path: Path, *, require_wake: bool = False):
    self._url = url
    self._require_wake = require_wake
    self._task: asyncio.Task[None] | None = None
    self._bridge_lock = asyncio.Lock()
    self.bridge: LarkVoiceBridge | None = None
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), str(path)])
    self.instruction = (
      "The voice-join tool below is bound to this Lark meeting. If the current "
      "user clearly asks you to join, or posts the verified native invitation "
      "for you to join, use this tool for a conversation so the meeting uses the "
      "current Codex thread and its permissions. Merely sharing a link or "
      "asking about a meeting does not authorize a join. Honor requests to wait, "
      "skip, or use the Lark app bot. Run the command yourself and read its result. "
      "If the browser join fails, report the browser error. Use the app bot only "
      "when the user explicitly requests it. "
      "If it succeeds, finish the turn promptly so Nemo can attach the audio. "
      "Nemo will report when audio is connected.\n\n"
      f"```sh\n{command}\n```"
    )

  def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    if self._task is not None and not self._task.done():
      writer.close()
      return
    self._task = asyncio.create_task(self._join(reader, writer))

  async def _open_bridge(self) -> None:
    bridge = LarkVoiceBridge(self._url, require_wake=self._require_wake)
    try:
      await bridge.offer()
      self.bridge = bridge
    finally:
      if self.bridge is not bridge:
        await bridge.close()

  async def reconfigure_wake(self, *, require_wake: bool) -> None:
    async with self._bridge_lock:
      if self._require_wake == require_wake:
        return
      if self.bridge is not None:
        await self.bridge.close()
        self.bridge = None
      self._require_wake = require_wake
      await self._open_bridge()

  async def _join(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
      try:
        if await asyncio.wait_for(reader.readline(), 3) != b"join\n":
          return
        async with self._bridge_lock:
          if self.bridge is None:
            await self._open_bridge()
        message = (
          "Lark meeting audio is ready. Nemo will connect it to this Codex "
          "conversation when the text turn ends."
        )
        if self._require_wake:
          message += ' Say "Hi Nemo" before each voice request.'
        result = {"message": message}
      except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        log.info("Lark meeting voice join failed: %s", exc)
        result = {"error": str(exc) or "Lark did not provide meeting audio before the join timed out."}
      writer.write(json.dumps(result).encode() + b"\n")
      await writer.drain()
    except OSError as exc:
      log.debug("Lark meeting voice tool caller disconnected: %s", exc)
    finally:
      writer.close()

  async def close(self) -> None:
    if self._task is not None:
      self._task.cancel()
      await asyncio.gather(self._task, return_exceptions=True)
    if self.bridge is not None:
      await self.bridge.close()


@asynccontextmanager
async def open_turn_join_tool(url: str, *, require_wake: bool = False) -> AsyncIterator[_TurnJoinTool]:
  # Keep the private socket path below the platform's Unix-domain limit.
  with tempfile.TemporaryDirectory(prefix="nemo-meeting-", dir="/tmp") as directory:
    path = Path(directory) / "join.sock"
    tool = _TurnJoinTool(url, path, require_wake=require_wake)
    server = await asyncio.start_unix_server(tool.accept, path)
    try:
      yield tool
    finally:
      server.close()
      try:
        await tool.close()
      finally:
        await server.wait_closed()


async def _request_join(path: str) -> str:
  async with asyncio.timeout(75):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
      writer.write(b"join\n")
      await writer.drain()
      line = await reader.readline()
    finally:
      writer.close()
  if not line:
    raise RuntimeError("The current turn could not accept the meeting request.")
  result = json.loads(line)
  if result.get("error"):
    raise RuntimeError(result["error"])
  return result["message"]


def main() -> int:
  parser = argparse.ArgumentParser(description="Request voice for the current authorized Nemo turn.")
  parser.add_argument("socket")
  args = parser.parse_args()
  try:
    print(asyncio.run(_request_join(args.socket)))
    return 0
  except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
    print(f"Could not join the Lark meeting. {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  sys.exit(main())
