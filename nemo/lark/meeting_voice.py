"""Headless Lark media transport. The coding agent owns the voice session."""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections.abc import AsyncIterator, Callable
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
from uuid import uuid4

if TYPE_CHECKING:
  from ..coding_agent import VoiceProgress
  from .meeting_transcription import MeetingTranscript
  from .meeting_wake import MeetingWakeDetector


log = logging.getLogger(__name__)
_RECORDING_ACK_TIMEOUT = 3


class LarkVoiceBridge:
  def __init__(self, url: str, *, require_wake: bool = False, doubao: bool = False):
    self.snapshot_command = ""
    self._url = url
    self._doubao = doubao
    self._require_wake = require_wake
    self._wake_detector: MeetingWakeDetector | None = None
    self._spoken_generation: int | None = None
    self._last_spoken_generation = -1
    self._last_opened_generation = -1
    self._policy_generation = 0
    self._policy_id = 0
    self._policy_reply: asyncio.Future[dict[str, object]] | None = None
    self._recording = False
    self._recording_id = 0
    self._recording_reply: asyncio.Future[dict[str, object]] | None = None
    self._recording_preparing = False
    self._snapshot_id = 0
    self._snapshot_reply: asyncio.Future[dict[str, object]] | None = None
    self._recording_callbacks: dict[int, tuple[Callable[[str], None], Callable[[], None] | None]] = {}
    self._transcript: MeetingTranscript | None = None
    self._capture_ended = asyncio.Event()
    self._process: asyncio.subprocess.Process | None = None
    self._frames: asyncio.Queue[dict[str, object] | Exception] = asyncio.Queue(maxsize=32)
    self._reader: asyncio.Task[None] | None = None
    self._offer = ""

  async def _load_detector(self) -> None:
    if self._wake_detector is None:
      from .meeting_wake import MeetingWakeDetector

      self._wake_detector = await asyncio.to_thread(MeetingWakeDetector, doubao=self._doubao)

  async def offer(self) -> str:
    if self._offer:
      return self._offer
    node = shutil.which("node")
    if not node:
      raise RuntimeError("Node.js is required for Lark meeting voice.")
    if self._require_wake:
      await self._load_detector()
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
    if self._doubao:
      args.append("--doubao-camera")
    self._process = await asyncio.create_subprocess_exec(
      *args,
      env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    self._reader = asyncio.create_task(self._read_output())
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

  async def reconfigure_wake(self, *, require_wake: bool) -> None:
    if require_wake == self._require_wake:
      return
    if require_wake:
      await self._load_detector()
    previous = self._require_wake
    try:
      await self._apply_wake_policy(require_wake)
    except (OSError, RuntimeError, TimeoutError, ValueError):
      try:
        await self._apply_wake_policy(previous)
      except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        log.warning("Could not restore the Lark wake policy: %s", exc)
        await self.close()
      raise

  async def _apply_wake_policy(self, require_wake: bool) -> None:
    self._policy_id += 1
    reply = asyncio.get_running_loop().create_future()
    self._policy_reply = reply
    try:
      async with asyncio.timeout(3):
        await self._write({"policyId": self._policy_id, "requireWake": require_wake})
        response = await reply
    finally:
      self._policy_reply = None
    generation = response.get("generation")
    if type(generation) is not int or generation <= self._policy_generation:
      raise RuntimeError(str(response.get("policyError") or "The meeting did not confirm its wake policy."))
    self._require_wake = require_wake
    self._policy_generation = generation
    self._spoken_generation = None

  async def set_progress(self, progress: VoiceProgress) -> None:
    try:
      async with asyncio.timeout(1):
        await self._write({"activity": progress.activity, "detail": progress.detail})
    except (OSError, RuntimeError, TimeoutError) as exc:
      log.debug("Could not update the Lark meeting status video: %s", exc)

  async def snapshot(self, path: Path) -> None:
    self._snapshot_id += 1
    reply = asyncio.get_running_loop().create_future()
    self._snapshot_reply = reply
    try:
      async with asyncio.timeout(5):
        await self._write({"snapshotId": self._snapshot_id, "snapshotPath": str(path)})
        response = await reply
    finally:
      self._snapshot_reply = None
    if response.get("captured") is not True:
      raise RuntimeError(str(response.get("snapshotError") or "The meeting browser did not capture a frame."))

  async def set_recording_only(
    self, enabled: bool, on_text: Callable[[str], None] | None = None, *,
    on_complete: Callable[[], None] | None = None,
    on_failure: Callable[[], None] | None = None,
  ) -> str | None:
    if enabled == self._recording:
      return None
    notice = None
    self._recording_id += 1
    if enabled:
      if on_text is None:
        raise ValueError("Recording requires a transcript callback.")
      if self._transcript is None:
        from .meeting_transcription import DictationUnavailable, MeetingTranscript

        try:
          self._transcript = MeetingTranscript("doubao" if self._doubao else "codex")
        except DictationUnavailable as exc:
          log.warning("Muting Lark meeting without transcription: %s", exc)
          notice = f"已静音，静音期间不会转写。{exc}"
      if self._transcript is None or not self._transcript.available:
        notice = notice or "已静音，本次会议的听写服务已不可用。"
        if on_complete is not None:
          on_complete()
      else:
        self._transcript.on_failure = on_failure
        self._recording_callbacks[self._recording_id] = (on_text, on_complete)
    else:
      # A lost barrier response leaves the browser recording and isolated.
      try:
        await self._apply_recording(True, prepare=True)
      except TimeoutError as exc:
        raise RuntimeError("本地录音尚未确认收尾，Nemo 仍处于静音。") from exc
    try:
      await self._apply_recording(enabled)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
      # The worklet may already have committed. End the call when the
      # media state cannot be confirmed instead of assuming it is muted.
      await self.close()
      raise RuntimeError("语音开关状态未确认，已关闭会议语音连接。") from exc
    return notice

  async def _apply_recording(self, enabled: bool, *, prepare: bool = False) -> None:
    reply = asyncio.get_running_loop().create_future()
    self._recording_reply = reply
    self._recording_preparing = prepare
    try:
      async with asyncio.timeout(_RECORDING_ACK_TIMEOUT):
        request: dict[str, str | int | bool] = {"recordingId": self._recording_id, "recording": enabled}
        if prepare:
          request["prepareUnmute"] = True
        elif enabled and self._recording_id not in self._recording_callbacks:
          request["captureAudio"] = False
        await self._write(request)
        response = await reply
    finally:
      self._recording_reply = None
    generation = response.get("generation")
    if type(generation) is not int or response.get("recording") is not enabled:
      raise RuntimeError(str(response.get("recordingError") or "The meeting did not confirm recording mode."))
    self._recording = enabled
    self._policy_generation = max(self._policy_generation, generation)
    self._spoken_generation = None

  async def finish_recording(self) -> bool:
    if self._transcript is None:
      return False
    await self._capture_ended.wait()
    return await self._transcript.finish() or self._recording

  async def _write(self, frame: dict[str, str | int | bool]) -> None:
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

  async def wait_closed(self) -> None:
    pending_activation: int | None = None
    while True:
      frame = await self._read()
      if frame.get("status") == "closed":
        return
      opened = frame.get("wakeOpened")
      if type(opened) is int:
        if (not self._recording and self._require_wake
            and opened >= self._policy_generation and opened == pending_activation):
          self._last_opened_generation = opened
          pending_activation = None
          log.debug("Lark meeting wake gate opened (generation=%d)", opened)
        continue
      encoded, awake, generation = frame.get("wakeAudio"), frame.get("awake"), frame.get("generation")
      captured_at = frame.get("capturedAt")
      if (not isinstance(encoded, str) or not isinstance(awake, bool)
          or type(generation) is not int or generation < 0 or type(captured_at) is not int):
        raise RuntimeError("Lark meeting voice disconnected.")
      detector = self._wake_detector
      if self._recording or not self._require_wake or generation < self._policy_generation:
        continue
      if detector is None:
        raise RuntimeError("The Lark wake detector is unavailable.")
      pcm = base64.b64decode(encoded, validate=True)
      if len(pcm) != detector.packet_bytes:
        raise RuntimeError("Invalid audio block for local Lark wake detection.")
      command = await asyncio.to_thread(detector.process, pcm, awake=awake, generation=generation)
      if self._recording or not self._require_wake or generation < self._policy_generation:
        continue
      if command == "wake":
        if generation <= self._last_opened_generation:
          continue
        # The worklet can reject a detection whose audio arrived too late.
        # Another phrase must be able to open the same closed generation.
        pending_activation = generation
      if awake and command and generation > self._last_spoken_generation:
        self._last_spoken_generation = generation
        self._spoken_generation = generation
      if command:
        await self._write({"gate": command, "generation": generation, "capturedAt": captured_at})

  async def _read_output(self) -> None:
    # Only this task reads stdout. A policy acknowledgement can arrive before
    # the SDP answer or between audio packets during the connected call.
    try:
      while True:
        frame = await self._read_process()
        if isinstance(recorded := frame.get("recordingAudio"), str):
          capture_id = frame.get("captureId")
          if type(capture_id) is int and self._transcript is not None:
            callbacks = self._recording_callbacks.get(capture_id)
            if callbacks is not None:
              on_text, on_complete = callbacks
              self._transcript.add(base64.b64decode(recorded, validate=True), on_text)
              if frame.get("final") is True:
                self._transcript.finish_interval(on_complete)
                self._recording_callbacks.pop(capture_id, None)
          continue
        if type(frame.get("recordingId")) is int:
          if frame["recordingId"] == 0 and frame.get("recording") is False:
            self._recording = False  # Browser acknowledged flushing its last packet before Leave.
          reply = self._recording_reply
          if (frame["recordingId"] == self._recording_id
              and frame.get("prepared", False) is self._recording_preparing
              and reply is not None and not reply.done()):
            reply.set_result(frame)
          continue
        if type(frame.get("policyId")) is int:
          reply = self._policy_reply
          if frame["policyId"] == self._policy_id and reply is not None and not reply.done():
            reply.set_result(frame)
          continue
        if type(frame.get("snapshotId")) is int:
          reply = self._snapshot_reply
          if frame["snapshotId"] == self._snapshot_id and reply is not None and not reply.done():
            reply.set_result(frame)
          continue
        await self._frames.put(frame)
        if frame.get("status") == "closed":
          return
    except (OSError, RuntimeError, ValueError) as exc:
      await self._frames.put(exc)
    finally:
      self._capture_ended.set()
      reply = self._policy_reply
      if reply is not None and not reply.done():
        reply.set_result({"policyError": "The meeting audio connection ended."})
      reply = self._recording_reply
      if reply is not None and not reply.done():
        reply.set_result({"recordingError": "The meeting audio connection ended."})
      reply = self._snapshot_reply
      if reply is not None and not reply.done():
        reply.set_result({"snapshotError": "The Lark meeting disconnected."})

  async def _read(self) -> dict[str, object]:
    frame = await self._frames.get()
    if isinstance(frame, Exception):
      raise frame
    return frame

  async def _read_process(self) -> dict[str, object]:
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
    finally:
      reader, self._reader = self._reader, None
      if reader is not None and not reader.done():
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        if self._frames.full():
          self._frames.get_nowait()
        self._frames.put_nowait({"status": "closed"})


class _TurnJoinTool:
  def __init__(self, url: str, path: Path, *, require_wake: bool = False, doubao: bool = False):
    self._url = url
    self._doubao = doubao
    self._snapshot_dir = path.parent
    self._require_wake = require_wake
    self._task: asyncio.Task[None] | None = None
    self._bridge_lock = asyncio.Lock()
    self.bridge: LarkVoiceBridge | None = None
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), str(path)])
    self._snapshot_command = f"{command} --snapshot"
    self.instruction = (
      "The voice-join tool below is bound to this Lark meeting. If the current "
      "user clearly asks you to join, or posts the verified native invitation "
      "for you to join, use this tool to connect the meeting to the "
      "configured voice service. Merely sharing a link or "
      "asking about a meeting does not authorize a join. Honor requests to wait "
      "or skip. If the user asks for another method, explain that Nemo joins "
      "through this browser tool. When joining, run the command yourself and read "
      "its result. "
      "If the browser join fails, report the browser error and end the attempt. "
      "If it succeeds, finish the turn promptly so Nemo can attach the audio. "
      "Nemo will report when audio is connected.\n\n"
      f"```sh\n{command}\n```"
    )

  def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    if self._task is not None and not self._task.done():
      writer.close()
      return
    self._task = asyncio.create_task(self._serve(reader, writer))

  async def _open_bridge(self) -> None:
    bridge = LarkVoiceBridge(self._url, require_wake=self._require_wake, doubao=self._doubao)
    try:
      await bridge.offer()
      bridge.snapshot_command = self._snapshot_command
      self.bridge = bridge
    finally:
      if self.bridge is not bridge:
        await bridge.close()

  async def reconfigure_wake(self, *, require_wake: bool) -> None:
    async with self._bridge_lock:
      if self._require_wake == require_wake:
        return
      if self.bridge is not None:
        await self.bridge.reconfigure_wake(require_wake=require_wake)
      self._require_wake = require_wake

  async def set_recording_only(
    self, enabled: bool, on_text: Callable[[str], None] | None = None, *,
    on_complete: Callable[[], None] | None = None,
    on_failure: Callable[[], None] | None = None,
  ) -> str | None:
    async with self._bridge_lock:
      if self.bridge is None:
        raise RuntimeError("The meeting audio connection ended.")
      return await self.bridge.set_recording_only(
        enabled, on_text, on_complete=on_complete, on_failure=on_failure)

  async def finish_recording(self) -> bool:
    return await self.bridge.finish_recording() if self.bridge is not None else False

  async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
      action = await asyncio.wait_for(reader.readline(), 3)
      if action not in (b"join\n", b"snapshot\n"):
        return
      try:
        if action == b"snapshot\n":
          if self.bridge is None:
            raise RuntimeError("The Lark meeting is not connected.")
          path = self._snapshot_dir / f"frame-{uuid4().hex}.jpg"
          await self.bridge.snapshot(path)
          message = str(path)
        else:
          async with self._bridge_lock:
            if self.bridge is None:
              await self._open_bridge()
          message = (
            "Lark meeting audio is ready. Nemo will connect it to the voice "
            "service when the text turn ends."
          )
          if self._require_wake and self._doubao:
            message += ' Say "豆包 豆包" or "你好 豆包" before each voice request.'
          elif self._require_wake:
            message += ' Say "Hi Nemo", "Hey Nemo", "你好 Nemo", or "Nemo Nemo" before each voice request.'
        result = {"message": message}
      except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        operation = action.decode().strip()
        log.info("Lark meeting %s failed: %s", operation, exc)
        result = {"error": str(exc) or f"The meeting {operation} timed out."}
      writer.write(json.dumps(result).encode() + b"\n")
      await writer.drain()
    except (OSError, TimeoutError, ValueError) as exc:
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
async def open_turn_join_tool(url: str, *, require_wake: bool = False, doubao: bool = False) -> AsyncIterator[_TurnJoinTool]:
  # Keep the private socket path below the platform's Unix-domain limit.
  with tempfile.TemporaryDirectory(prefix="nemo-meeting-", dir="/tmp") as directory:
    path = Path(directory) / "join.sock"
    tool = _TurnJoinTool(url, path, require_wake=require_wake, doubao=doubao)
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
  return await _request_tool(path, b"join\n")


async def _request_tool(path: str, action: bytes) -> str:
  async with asyncio.timeout(75):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
      writer.write(action)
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
  parser = argparse.ArgumentParser(description="Use the Lark meeting bound to the current Nemo turn.")
  parser.add_argument("socket")
  parser.add_argument("--snapshot", action="store_true")
  args = parser.parse_args()
  try:
    request = _request_tool(args.socket, b"snapshot\n") if args.snapshot else _request_join(args.socket)
    print(asyncio.run(request))
    return 0
  except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
    operation = "capture the Lark meeting frame" if args.snapshot else "join the Lark meeting"
    print(f"Could not {operation}. {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  sys.exit(main())
