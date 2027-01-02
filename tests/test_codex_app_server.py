"""Exercise the adapter through a real stdio RPC stream without the Codex CLI."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from unittest import mock

import pytest
from lzstring import LZString

from nemo import cards, codex_agent, codex_app_server, turn_cards
from nemo.codex_agent import CodexCodingAgent
from nemo.coding_agent import VoiceProgress
from nemo.lark import livecodes
from nemo.lark.meeting_voice import LarkVoiceBridge
from nemo.lark_channel import LarkChannel
from nemo.turn import (
  AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent, VoiceMediaEndedEvent, VoiceTextReplyEvent, VoiceTranscriptEvent,
)


def _fake_server():
  import json
  from pathlib import Path
  import sys
  import time

  thread_id = "fixture-thread"
  turn_id = "fixture-turn"
  pending_voice_start = None

  def send(frame):
    print(json.dumps(frame), flush=True)

  def notify(method, **params):
    send({"method": method, "params": params})

  def completed(status="completed", error=None):
    notify("turn/completed", threadId=thread_id,
           turn={"id": turn_id, "status": status, "error": error})

  def item(method, kind, **props):
    notify(method, threadId=thread_id, turnId=turn_id, item={"type": kind, **props})

  def totals(input_tokens, cached_tokens, output_tokens):
    notify("thread/tokenUsage/updated", threadId=thread_id, turnId=turn_id, tokenUsage={
      "total": {"inputTokens": input_tokens, "cachedInputTokens": cached_tokens,
                "outputTokens": output_tokens},
    })

  for line in sys.stdin:
    case = Path("scenario").read_text()
    request = json.loads(line)
    with Path("requests").open("a") as trace:
      trace.write(line)
    method = request.get("method")
    params = request.get("params", {})
    request_id = request.get("id")

    def reply(**result):
      send({"id": request_id, "result": result})

    def refuse(message, code=-32600):
      send({"id": request_id, "error": {"code": code, "message": message}})

    if method == "initialize":
      reply(userAgent="codex/0.180.0")
    elif method == "account/login/start":
      assert 'cli_auth_credentials_store="ephemeral"' in sys.argv
      assert params == {"type": "apiKey", "apiKey": "test-auth"}
      reply(type="apiKey")
    elif method == "thread/start":
      reply(thread={"id": thread_id})
    elif method == "thread/goal/get":
      reply(goal={"status": "active"} if case == "goal-saved" else None)
    elif method == "thread/resume":
      if "path" in params and not Path(params["path"]).exists():
        refuse("failed to resolve rollout path: file does not exist")
      elif params["threadId"] == thread_id:
        reply(thread={"id": thread_id})
      else:
        refuse("no rollout found for thread id" if case == "missing" else "invalid settings")
    elif method == "thread/inject_items":
      assert params["threadId"] == thread_id
      reply()
    elif method == "thread/realtime/start":
      assert params["threadId"] == thread_id
      reply()
      notify("thread/realtime/sdp", threadId="other-fork-thread", sdp="v=unrelated")
      if case == "voice_transcript":
        notify("thread/realtime/transcript/done", threadId="other-fork-thread",
               role="user", text="fork words")
        notify("thread/realtime/transcript/done", threadId=thread_id,
               role="user", text=" hello ")
      notify("thread/realtime/sdp", threadId=thread_id, sdp="v=answer")
      if case == "voice_transcript":
        notify("thread/realtime/transcript/delta", threadId=thread_id,
               role="assistant", delta="unconfirmed")
        notify("thread/realtime/transcript/done", threadId=thread_id,
               role="assistant", text="")
        notify("thread/realtime/transcript/done", threadId=thread_id,
               role="assistant", text="Hi.")
      if case == "voice_item_transcript":
        notify("thread/realtime/item/started", threadId=thread_id,
               item={"id": "voice", "type": "realtimeSessionStarted"})
        for item_id, partial in (("one", "first"), ("two", "second")):
          notify("thread/realtime/item/started", threadId=thread_id,
                 item={"id": item_id, "type": "transcriptSegment", "role": "user", "text": ""})
          notify("thread/realtime/item/transcript/delta", threadId=thread_id,
                 itemId=item_id, delta=partial)
          notify("thread/realtime/transcript/delta", threadId=thread_id, role="user", delta=partial)
        notify("thread/realtime/item/completed", threadId=thread_id,
               item={"id": "one", "type": "transcriptSegment", "role": "user", "text": "first complete"})
        notify("thread/realtime/transcript/done", threadId=thread_id, role="user", text="first complete")
        notify("thread/realtime/item/transcript/delta", threadId=thread_id, itemId="two", delta=" more")
    elif method == "thread/realtime/stop":
      assert params["threadId"] == thread_id
      if case == "voice_stop_rpc_error":
        # A stop rejection and a completed utterance arrive in the same batch.
        print("\n".join(map(json.dumps, [
          {"id": request_id, "error": {"code": -32600, "message": "audio already closed"}},
          {"method": "thread/realtime/item/completed", "params": {
            "threadId": thread_id, "item": {"id": "last-spoken", "type": "transcriptSegment",
                                            "role": "user", "text": "spoken before hangup"},
          }},
        ])), flush=True)
      else:
        reply()
      if case == "voice_transcript":
        notify("thread/realtime/transcript/done", threadId=thread_id,
               role="user", text="hello")
      if case == "voice_realtime_error":
        notify("thread/realtime/error", threadId=thread_id, message="realtime sideband failed")
      elif case != "voice_stop_rpc_error":
        notify("thread/realtime/closed", threadId=thread_id)
      if case in {"voice_text_after_hangup", "voice_stop_rpc_error", "voice_realtime_error"}:
        item("item/completed", "agentMessage", id="answer", text="finished after hangup")
        completed()
      elif case == "voice_start_racing_hangup":
        assert pending_voice_start is not None
        time.sleep(0.05)
        send({"id": pending_voice_start, "result": {"turn": {"id": turn_id}}})
        item("item/completed", "agentMessage", id="answer", text="started before hangup")
        completed()
    elif method == "turn/start":
      if case == "startup_eof":
        return
      if case == "retry_unknown":
        refuse("failed to connect to websocket", -32603)
        continue
      if case == "retry":
        marker = Path("tried")
        if not marker.exists():
          marker.touch()
          refuse("failed to connect to websocket")
          continue
      if case in {"voice_text", "voice_text_after_hangup", "voice_stop_rpc_error", "voice_realtime_error", "voice_steer_unsupported",
                  "voice_start_racing_hangup", "voice_early_text_failure"}:
        client_id = params["clientUserMessageId"]
        assert params["threadId"] == thread_id
        notify("turn/started", threadId=thread_id, turn={"id": turn_id})
        if case == "voice_start_racing_hangup":
          pending_voice_start = request_id
          continue
        if case == "voice_early_text_failure":
          completed("failed")
          time.sleep(0.10)
          reply(turn={"id": turn_id})
          continue
        item("item/completed", "userMessage", id="typed", clientId=client_id)
        notify("item/started", threadId="other-thread", turnId=turn_id,
               item={"id": "private", "type": "fileChange"})
        if case == "voice_text":
          notify("turn/plan/updated", threadId=thread_id, turnId=turn_id, plan=[
            {"status": "completed", "step": "确认通话已经连接"},
            {"status": "inProgress", "step": "验证挂断后还能收到答复"},
          ])
          item("item/started", "reasoning", id="reasoning", content=["private reasoning"])
          item("item/started", "fileChange", id="patch", changes=[{"path": "/local/nemo/meeting_voice.mjs"}])
          item("item/completed", "fileChange", id="patch")
          item("item/completed", "reasoning", id="reasoning", summary=["private reasoning"])
        item("item/started", "commandExecution", id="tool",
             command="python -m pytest tests/test_lark_meetings.py -q")
        reply(turn={"id": turn_id})
        continue
      notify("turn/started", threadId=thread_id, turn={"id": turn_id})
      notify("item/completed", threadId="other-thread", turnId=turn_id,
             item={"type": "agentMessage", "text": "foreign answer"})
      notify("item/completed", threadId=thread_id, turnId="old-turn",
             item={"type": "agentMessage", "text": "foreign answer"})
      if case in {"steer", "refuse", "unknown", "drop", "unsupported", "interrupt"}:
        item("item/started", "commandExecution", id="command", command="sleep 4")
      reply(turn={"id": turn_id})
      if case in {"steer", "refuse", "unknown", "drop", "unsupported", "interrupt"}:
        send({"id": "server-prompt", "method": "item/fileChange/requestApproval",
              "params": {"threadId": thread_id, "turnId": turn_id}})
      elif case.startswith("goal"):
        if case not in {"goal-resume", "goal-saved"}:
          notify("thread/goal/updated", threadId=thread_id, goal={"status": "active"})
        first = '```visualize\n{"path":"clock.html"}\n```'
        item("item/completed", "agentMessage", id="a", text=first if case == "goal-preview" else "first")
        completed()
        if case == "goal-gap":
          # Keep the stream silent so only Stop can wake the pending read.
          continue
        notify("turn/started", threadId="foreign", turn={"id": "foreign"})
        if case == "goal-clear":
          notify("thread/goal/cleared", threadId=thread_id)
          continue
        time.sleep(0.025 if case == "goal-resume" else 0.2)
        turn_id = "auto-turn"
        notify("turn/started", threadId=thread_id, turn={"id": turn_id})
        item("item/started", "commandExecution", id="cmd", command="sleep 4")
        if case != "goal-stop":
          item("item/completed", "agentMessage", id="b", text="second")
          notify("thread/goal/updated", threadId=thread_id, goal={"status": "complete"})
          completed()
      elif case == "compact":
        completed("failed", {"message": "remote compact task failed during responses/compact"})
      elif case == "failed":
        completed("failed", {"message": "failed to connect to websocket"})
      elif case == "eof":
        return
      else:
        if case == "long":
          item("item/completed", "reasoning", id="reasoning", summary=["thinking"])
        item("item/started", "commandExecution", id="command", command="test")
        item("item/completed", "commandExecution", id="command", command="test")
        answer = "X" * 75_000 if case == "long" else params["input"][0]["text"].split("\n")[-1]
        if case == "visualize":
          source = Path("countdown.html").resolve()
          source.write_text('<button id="start">开始</button>', encoding="utf-8")
          answer = "visualize" + json.dumps({"path": str(source), "title": "倒计时"}) + ""
        item("item/completed", "agentMessage", id="answer", text=answer)
        if case == "resume":
          totals(235, 64, 23)
          totals(260, 70, 28)
        else:
          totals(100, 30, 10)
        completed()
    elif method == "turn/interrupt":
      reply()
      completed("interrupted")
    elif method == "turn/steer":
      assert params["threadId"] == thread_id and params["expectedTurnId"] == turn_id
      client_id = params["clientUserMessageId"]
      if case == "voice_steer_unsupported":
        refuse("unknown method", -32601)
        item("item/completed", "agentMessage", id="answer", text="original text reply")
        completed()
      elif case == "voice_text":
        item("item/completed", "userMessage", id="steered", clientId=client_id)
        item("item/completed", "reasoning", id="private", summary=["private reasoning"])
        notify("item/completed", threadId=thread_id, turnId="old-turn", item={
          "type": "agentMessage", "phase": "commentary", "text": "stale progress",
        })
        item("item/completed", "agentMessage", id="hidden", phase="commentary", text="hidden text",
             moderation={"display": {"mode": "hide"}})
        item("item/completed", "agentMessage", id="progress", phase="commentary",
             text="正在确认通话结束后还能收到答复。")
        item("item/completed", "commandExecution", id="tool", exitCode=0,
             aggregatedOutput="raw output")
        item("item/completed", "agentMessage", id="answer", text="typed and steered")
        completed()
        reply(turnId=turn_id)
      elif case == "unknown":
        return
      elif case == "drop":
        reply(turnId=turn_id)
        completed()
      elif case == "refuse":
        refuse("no active turn to steer")
        completed()
      elif case == "unsupported":
        refuse("unknown method", -32601)
        completed()
      else:
        item("item/completed", "userMessage", id=f"item-{client_id}", clientId=client_id)
        if client_id == "om_second":
          # The stream proves consumption even if the RPC acknowledgment was lost.
          item("item/completed", "agentMessage", id="answer", text="same turn answer")
          completed()
          return
        reply(turnId=turn_id)


@pytest.fixture
def app_server(tmp_path, monkeypatch):
  executable = tmp_path / "codex"
  executable.write_text(f"#!{sys.executable}\n{inspect.getsource(_fake_server)}\n_fake_server()\n")
  executable.chmod(0o755)
  monkeypatch.setenv("PATH", str(tmp_path))
  monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
  monkeypatch.delenv("OPENAI_API_BASE", raising=False)
  monkeypatch.delenv("OPENAI_API_KEY", raising=False)
  monkeypatch.delenv("CODEX_API_KEY", raising=False)
  monkeypatch.setattr(codex_agent, "_CODEX_SESSIONS", tmp_path)
  monkeypatch.setattr(codex_agent, "_CODEX_BACKEND_RETRY_DELAYS", (0.01, 0.01))

  def setup(case, *, system_prompt=""):
    (tmp_path / "scenario").write_text(case)
    return CodexCodingAgent({}, "oc_chat", None, None, system_prompt=system_prompt)

  return setup


def _requests(path):
  return [json.loads(line) for line in (path / "requests").read_text().splitlines()]


class _VoiceBridge:
  snapshot_command = ""

  def __init__(self):
    self.sdp = ""
    self.closed = False
    self.progress_updates = []
    self.input_locks = 0

  async def offer(self):
    return "v=offer"

  async def answer(self, sdp):
    self.sdp = sdp

  async def set_progress(self, progress):
    self.progress_updates.append(progress)

  async def lock_input(self):
    self.input_locks += 1

  async def wait_closed(self):
    assert self.sdp

  async def close(self):
    self.closed = True


@pytest.mark.parametrize("snapshot_command", ["", "meeting-tool /tmp/current.sock --snapshot"])
def test_voice_resumes_the_text_thread_with_its_permissions_and_no_fork_history(
  tmp_path, app_server, snapshot_command,
):
  async def run():
    agent = app_server("resume")
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    await agent.run_turn("text turn before the call", lambda _: None)
    bridge = _VoiceBridge()
    bridge.snapshot_command = snapshot_command
    events = []
    await agent.run_voice(bridge, events.append)
    await agent.run_turn("text turn after the call", lambda _: None)
    assert bridge.closed and bridge.sdp == "v=answer"

    requests = _requests(tmp_path)
    resumes = [r["params"] for r in requests if r["method"] == "thread/resume"]
    assert len(resumes) == 3
    assert resumes[0] == resumes[1] == resumes[2]
    assert resumes[1]["sandbox"] == "danger-full-access"
    assert resumes[1]["approvalPolicy"] == "never"
    assert "thread/start" not in [r["method"] for r in requests]
    [realtime] = [r["params"] for r in requests if r["method"] == "thread/realtime/start"]
    if snapshot_command:
      [visual_context] = realtime.pop("initialItems")
      assert visual_context["role"] == "developer"
      assert "delegate to Codex" in visual_context["text"]
      backend_instructions = realtime.pop("realtimeStartInstructions")
      assert "open the returned JPEG path with the image viewing tool" in backend_instructions
      assert backend_instructions.endswith(snapshot_command)
    assert realtime == {
      "threadId": "fixture-thread", "version": "v3", "outputModality": "audio",
      "includeStartupContext": True, "transport": {"type": "webrtc", "sdp": "v=offer"},
    }
    assert events[-1] == DoneEvent(cost=0, usage={}, session_id="fixture-thread")

  asyncio.run(run())


def test_voice_reports_a_missing_main_thread_without_starting_another_one(tmp_path, app_server):
  async def run():
    agent = app_server("missing")
    await agent.start(str(tmp_path), "default", resume="missing-thread")
    bridge = _VoiceBridge()
    with pytest.raises(RuntimeError, match="no rollout found"):
      await agent.run_voice(bridge, lambda _: None)
    assert bridge.closed
    assert "thread/start" not in [r["method"] for r in _requests(tmp_path)]
    assert agent._session_id == "missing-thread"

  asyncio.run(run())


async def _voice_transcript_events(tmp_path, app_server):
  agent = app_server("voice_transcript")
  await agent.start(str(tmp_path), "default", resume="fixture-thread")
  events = []
  bridge = _VoiceBridge()
  await agent.run_voice(bridge, events.append)
  return [event for event in events if isinstance(event, VoiceTranscriptEvent)], bridge.input_locks


def test_voice_forwards_final_speech_from_the_current_thread_through_hangup(tmp_path, app_server):
  events, input_locks = asyncio.run(_voice_transcript_events(tmp_path, app_server))
  assert events == [
    VoiceTranscriptEvent("user", "hello"),
    VoiceTranscriptEvent("assistant", "unconfirmed", final=False),
    VoiceTranscriptEvent("assistant", ""),
    VoiceTranscriptEvent("assistant", "Hi."),
    VoiceTranscriptEvent("user", "hello"),
  ]
  assert input_locks == 1


async def _item_transcript_events(tmp_path, app_server):
  agent = app_server("voice_item_transcript")
  await agent.start(str(tmp_path), "default", resume="fixture-thread")
  events = []
  await agent.run_voice(_VoiceBridge(), events.append)
  return [event for event in events if isinstance(event, VoiceTranscriptEvent)]


def test_item_transcript_keeps_overlapping_speech_separate_and_ignores_duplicate_flat_events(tmp_path, app_server):
  assert asyncio.run(_item_transcript_events(tmp_path, app_server)) == [
    VoiceTranscriptEvent("user", "", False, "one"),
    VoiceTranscriptEvent("user", "first", False, "one"),
    VoiceTranscriptEvent("user", "", False, "two"),
    VoiceTranscriptEvent("user", "second", False, "two"),
    VoiceTranscriptEvent("user", "first complete", item_id="one"),
    VoiceTranscriptEvent("user", " more", False, "two"),
  ]


def test_control_without_item_notifications_same_role_drafts_lose_utterance_identity(tmp_path, app_server, monkeypatch):
  monkeypatch.setattr(codex_app_server, "_TURN_NOTIFICATIONS", frozenset(
    method for method in codex_app_server._TURN_NOTIFICATIONS if not method.startswith("thread/realtime/item/")))
  assert asyncio.run(_item_transcript_events(tmp_path, app_server)) == [
    VoiceTranscriptEvent("user", "first", False), VoiceTranscriptEvent("user", "second", False),
    VoiceTranscriptEvent("user", "first complete"),
  ]


class _OpenVoiceBridge(_VoiceBridge):
  def __init__(self):
    super().__init__()
    self.hangup = asyncio.Event()
    self.listening = asyncio.Event()

  async def set_progress(self, progress):
    await super().set_progress(progress)
    if progress.activity == "listening":
      self.listening.set()

  async def wait_closed(self):
    await self.hangup.wait()


@pytest.mark.parametrize(("case", "failure"), [
  ("voice_text_after_hangup", "media leg failed"),
  ("voice_stop_rpc_error", "audio already closed"),
  ("voice_realtime_error", "realtime sideband failed"),
])
def test_voice_reports_failed_media_end_before_delivering_the_pending_text_reply(tmp_path, app_server, case, failure):
  async def run():
    class FailedMediaBridge(_OpenVoiceBridge):
      async def wait_closed(self):
        await super().wait_closed()
        if case == "voice_text_after_hangup":
          raise RuntimeError("media leg failed")

    agent = app_server(case)
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    bridge = FailedMediaBridge()
    events = []
    call = asyncio.create_task(agent.run_voice(bridge, events.append))
    await asyncio.wait_for(bridge.listening.wait(), timeout=3)
    receipt = await agent.submit_steer("run tests", "om_typed")
    assert receipt is not None and receipt.disposition == "consumed"
    bridge.hangup.set()
    with pytest.raises(RuntimeError, match=failure):
      await asyncio.wait_for(call, timeout=3)
    if case == "voice_stop_rpc_error":
      spoken = VoiceTranscriptEvent("user", "spoken before hangup", item_id="last-spoken")
      assert events.index(spoken) < events.index(VoiceMediaEndedEvent(incomplete=True))
    assert [event for event in events if isinstance(event, (VoiceMediaEndedEvent, VoiceTextReplyEvent))] == [
      VoiceMediaEndedEvent(incomplete=True), VoiceTextReplyEvent("om_typed", "finished after hangup"),
    ]

  asyncio.run(run())


async def _wake_during_active_voice_task(tmp_path, app_server, monkeypatch, *, interrupt_on_wake=False):
  agent = app_server("voice_text_after_hangup")
  await agent.start(str(tmp_path), "default", resume="fixture-thread")
  bridge = LarkVoiceBridge("https://vc.feishu.cn/j/123456789", require_wake=True)
  bridge._wake_detector = mock.Mock(packet_bytes=2, process=mock.Mock(return_value="wake"))
  frames = asyncio.Queue()
  listening = asyncio.Event()
  wake_opened = asyncio.Event()

  async def write(frame):
    if frame.get("activity") == "listening":
      listening.set()
    elif frame.get("gate") == "wake":
      frames.put_nowait({"wakeOpened": frame["generation"]})

  async def read():
    if bridge._last_opened_generation == 2 and not wake_opened.is_set():
      wake_opened.set()
    return await frames.get()

  monkeypatch.setattr(bridge, "offer", mock.AsyncMock(return_value="v=offer"))
  monkeypatch.setattr(bridge, "answer", mock.AsyncMock())
  monkeypatch.setattr(bridge, "_write", write)
  monkeypatch.setattr(bridge, "_read", read)
  if interrupt_on_wake:
    async def read_with_old_wake_interrupt():
      if bridge._last_opened_generation == 2 and not wake_opened.is_set():
        active = agent._active
        assert active is not None and active.connection is not None and active.voice is not None
        await active.connection.request("turn/interrupt", {
          "threadId": active.thread_id, "turnId": active.voice.active_turn_id,
        })
      return await read()

    monkeypatch.setattr(bridge, "_read", read_with_old_wake_interrupt)

  events = []
  call = asyncio.create_task(agent.run_voice(bridge, events.append))
  try:
    await asyncio.wait_for(listening.wait(), timeout=3)
    receipt = await agent.submit_steer("run tests", "om_typed")
    assert receipt is not None and receipt.disposition == "consumed"
    frames.put_nowait({"wakeAudio": "AAA=", "awake": False, "generation": 2, "capturedAt": 144000})
    await asyncio.wait_for(wake_opened.wait(), timeout=3)
    requests = _requests(tmp_path)
    assert not call.done()
    assert not any(entry["method"] == "thread/realtime/stop" for entry in requests)
  finally:
    frames.put_nowait({"status": "closed"})
    await asyncio.wait_for(call, timeout=3)
  interrupts = [entry["params"] for entry in requests if entry["method"] == "turn/interrupt"]
  return interrupts, [event for event in events if isinstance(event, VoiceTextReplyEvent)]


def test_wake_during_a_codex_task_keeps_it_running(tmp_path, app_server, monkeypatch):
  assert asyncio.run(_wake_during_active_voice_task(tmp_path, app_server, monkeypatch)) == (
    [], [VoiceTextReplyEvent("om_typed", "finished after hangup")],
  )


def test_control_wake_linked_to_turn_interrupt_cancels_the_task(tmp_path, app_server, monkeypatch):
  assert asyncio.run(_wake_during_active_voice_task(tmp_path, app_server, monkeypatch, interrupt_on_wake=True)) == (
    [{"threadId": "fixture-thread", "turnId": "fixture-turn"}],
    [VoiceTextReplyEvent("om_typed", "这条文字请求已中断。")],
  )


@pytest.mark.parametrize("hangup_first", [False, True])
def test_text_sent_in_voice_runs_on_the_same_thread_and_replies_to_its_source(
    tmp_path, app_server, hangup_first,
):
  async def run():
    agent = app_server("voice_text_after_hangup" if hangup_first else "voice_text")
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    bridge = _OpenVoiceBridge()
    loop = asyncio.get_running_loop()
    response = loop.create_future()

    def on_event(event):
      if isinstance(event, VoiceTextReplyEvent):
        loop.call_soon_threadsafe(response.set_result, event)

    call = asyncio.create_task(agent.run_voice(bridge, on_event))
    try:
      await asyncio.wait_for(bridge.listening.wait(), timeout=3)
      receipt = await agent.submit_steer("run tests", "om_typed")
      assert receipt is not None and receipt.disposition == "consumed"
      if hangup_first:
        bridge.hangup.set()
      else:
        receipt = await agent.submit_steer("also check failures", "om_follow_up")
        assert receipt is not None and receipt.disposition == "consumed"
      expected = "finished after hangup" if hangup_first else "typed and steered"
      assert await asyncio.wait_for(response, timeout=3) == VoiceTextReplyEvent("om_typed", expected)
      if not hangup_first:
        assert not call.done()
        assert bridge.progress_updates == [
          VoiceProgress("listening"), VoiceProgress("thinking"),
          VoiceProgress("thinking", "验证挂断后还能收到答复"),
          VoiceProgress("reasoning", "验证挂断后还能收到答复"),
          VoiceProgress("editing", "meeting_voice.mjs"),
          VoiceProgress("reasoning"), VoiceProgress("thinking"),
          VoiceProgress("testing", "test_lark_meetings.py"),
          VoiceProgress("testing", "正在确认通话结束后还能收到答复。"),
          VoiceProgress("thinking", "测试通过 · test_lark_meetings.py"),
          VoiceProgress("completed", "测试通过 · test_lark_meetings.py"),
        ]
    finally:
      bridge.hangup.set()
      await asyncio.wait_for(call, timeout=3)

    calls = _requests(tmp_path)
    starts = [call["params"] for call in calls if call["method"] == "turn/start"]
    assert len(starts) == 1
    assert starts[0]["threadId"] == "fixture-thread"
    assert starts[0]["clientUserMessageId"] == "om_typed"
    assert not any(call["method"] == "thread/start" for call in calls)

  asyncio.run(run())


def test_control_voice_text_without_voice_turn_routing_waits_until_hangup(tmp_path, app_server, monkeypatch):
  async def run():
    agent = app_server("voice_text")
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    monkeypatch.setattr(agent, "_start_voice_text_turn", mock.AsyncMock(return_value=None))
    bridge = _OpenVoiceBridge()
    call = asyncio.create_task(agent.run_voice(bridge, lambda _: None))
    try:
      await asyncio.wait_for(bridge.listening.wait(), timeout=3)
      assert await agent.submit_steer("run tests", "om_typed") is None
    finally:
      bridge.hangup.set()
      await asyncio.wait_for(call, timeout=3)
    assert not any(call["method"] == "turn/start" for call in _requests(tmp_path))

  asyncio.run(run())


@pytest.mark.parametrize(("case", "expected"), [
  ("voice_start_racing_hangup", "started before hangup"),
  ("voice_early_text_failure", "这条文字请求未能完成。"),
  ("voice_steer_unsupported", "original text reply"),
])
def test_voice_text_delivers_when_rpc_and_turn_events_arrive_out_of_order(tmp_path, app_server, case, expected):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default", resume="fixture-thread")

    class TimingBridge(_OpenVoiceBridge):
      async def set_progress(self, progress):
        await super().set_progress(progress)
        if case == "voice_start_racing_hangup" and progress.activity == "thinking":
          self.hangup.set()

    bridge = TimingBridge()
    loop = asyncio.get_running_loop()
    response = loop.create_future()

    def on_event(event):
      if isinstance(event, VoiceTextReplyEvent):
        loop.call_soon_threadsafe(response.set_result, event)

    call = asyncio.create_task(agent.run_voice(bridge, on_event))
    try:
      await asyncio.wait_for(bridge.listening.wait(), timeout=3)
      receipt = await agent.submit_steer("run tests", "om_typed")
      assert receipt is not None and receipt.disposition == "consumed"
      if case == "voice_steer_unsupported":
        rejected = await agent.submit_steer("second message", "om_second")
        assert rejected is not None and rejected.disposition == "unconsumed"
      assert await asyncio.wait_for(response, timeout=3) == VoiceTextReplyEvent("om_typed", expected)
      if case != "voice_start_racing_hangup":
        assert not call.done()
    finally:
      bridge.hangup.set()
      await asyncio.wait_for(call, timeout=3)

  asyncio.run(run())


def _active_turn_after_ack_with_completed_notification_queued(*, forget_terminal=False):
  voice = codex_agent._VoiceSession(_VoiceBridge(), lambda _: None)
  voice.starts.add("om_typed")
  voice.start_calls.add(asyncio.Event())
  params = {"turn": {"id": "already-finished"}}
  voice.observe("turn/started", params, {})
  voice.observe("turn/completed", params, {})
  if forget_terminal:
    voice.terminal_while_starting.clear()
  voice.bind_text_turn("already-finished", "om_typed")
  assert "already-finished" in voice.text_turns
  return voice.active_turn_id


def test_voice_start_ack_does_not_restore_a_terminal_turn_as_active():
  assert _active_turn_after_ack_with_completed_notification_queued() == ""


def test_control_voice_start_ack_would_restore_the_turn_without_reader_terminal_tracking():
  assert _active_turn_after_ack_with_completed_notification_queued(forget_terminal=True) == "already-finished"


def test_control_voice_drops_transcript_without_the_app_server_notification(
    tmp_path, app_server, monkeypatch,
):
  monkeypatch.setattr(
    codex_app_server, "_TURN_NOTIFICATIONS",
    codex_app_server._TURN_NOTIFICATIONS - {"thread/realtime/transcript/done", "thread/realtime/transcript/delta"},
  )
  assert asyncio.run(_voice_transcript_events(tmp_path, app_server)) == ([], 0)


def test_control_voice_missing_thread_would_fall_back_if_it_used_the_text_default(
  tmp_path, app_server, monkeypatch,
):
  async def run():
    agent = app_server("missing")
    await agent.start(str(tmp_path), "default", resume="missing-thread")
    open_thread = agent._open_thread
    monkeypatch.setattr(agent, "_open_thread", lambda connection, **kwargs: open_thread(connection))
    await agent.run_voice(_VoiceBridge(), lambda _: None)
    assert "thread/start" in [r["method"] for r in _requests(tmp_path)]
    assert agent._session_id == "fixture-thread"

  asyncio.run(run())


def test_codex_app_server_routes_out_of_order_notices_and_large_events(tmp_path, app_server):
  async def run():
    agent = app_server("long")
    await agent.start(str(tmp_path), "default")
    events = []
    _, usage = await agent.run_turn("inspect", events.append)
    assert usage["input_tokens"] == 70 and usage["total_tokens"] == 110
    assert events[:2] == [ProgressEvent("reasoning", "thinking", first=True),
                          ProgressEvent("tool", "$ test")]
    assert events[2] == AnswerEvent("X" * 75_000)
    assert events[3] == DoneEvent(cost=0, usage=usage, session_id="fixture-thread")
    assert "node" not in os.environ["PATH"]
    init, initialized, start, turn = _requests(tmp_path)
    assert init["method"] == "initialize" and initialized == {"method": "initialized"}
    assert start["method"] == "thread/start" and "model" not in start["params"]
    assert "```chart" in start["params"]["developerInstructions"]
    assert turn["params"]["input"] == [{"type": "text", "text": "inspect"}]

  asyncio.run(run())


def _visualize_reply(project, app_server):
  async def run():
    agent = app_server("visualize")
    await agent.start(str(project), "default")
    events = []
    await agent.run_turn("Show an interactive timer", events.append)
    return next(event.text for event in events if isinstance(event, AnswerEvent))

  return asyncio.run(run())


def test_codex_visualize_reply_uses_shared_lark_card(tmp_path, app_server, monkeypatch):
  answer = _visualize_reply(tmp_path, app_server)
  assert answer.startswith(livecodes.VISUALIZE_OPEN)
  channel = LarkChannel("oc_test")
  send = mock.Mock(return_value="om_preview")
  monkeypatch.setattr(channel, "_retry_on_auth_error", send)
  delivery = asyncio.run(channel.deliver_reply_artifacts(
    channel.chat_id, [answer], working_dir=str(tmp_path)))
  assert delivery.parts == [""]
  assert delivery.finalized_card.message_id == "om_preview"
  send.assert_called_once()
  card = send.call_args.args[-1]
  assert card["header"]["title"]["content"] == "倒计时"
  assert card["header"]["icon"] == {"tag": "standard_icon", "token": "app-default_outlined"}
  action = card["body"]["elements"][0]["behaviors"][0]
  sidebar, browser = action["pc_url"], action["default_url"]
  app_link = urlsplit(sidebar)
  assert app_link.hostname == "applink.larksuite.com"
  assert parse_qs(app_link.query)["url"] == [browser]
  assert parse_qs(app_link.query)["mode"] == ["sidebar-semi"]
  share = urlsplit(browser)
  assert share.hostname == "livecodes.io"
  assert parse_qs(share.query)["mode"] == ["result"]
  encoded = parse_qs(share.query)["x"][0].removeprefix("code/")
  config = json.loads(LZString.decompressFromEncodedURIComponent(encoded))
  assert config["markup"]["content"].endswith('<button id="start">开始</button>')


def test_control_without_visualize_renderer_codex_outputs_raw_reference(
  tmp_path, app_server, monkeypatch,
):
  answer = _visualize_reply(tmp_path, app_server)
  monkeypatch.setattr(livecodes, "prepare_answer", lambda text, _cwd, _links: [text])
  channel = LarkChannel("oc_test")
  send = mock.Mock()
  monkeypatch.setattr(channel, "_retry_on_auth_error", send)
  rendered = asyncio.run(channel.deliver_reply_artifacts(
    channel.chat_id, [answer], working_dir=str(tmp_path)))
  assert rendered.parts == [answer]
  send.assert_not_called()


def test_visualize_preview_preserves_code_and_hides_incomplete_reference(tmp_path):
  ref = livecodes.VISUALIZE_OPEN + json.dumps({"path": str(tmp_path / "timer.html")}) + ""
  fenced = f"```~text\n{ref}\n```\n```~"
  assert "".join(livecodes.prepare_answer(fenced, str(tmp_path))) == fenced
  assert cards.entity_answer_content(f"Answer\n{ref[:-1]}").endswith("Preparing interactive preview…")
  assert not str(tmp_path) in cards.turn_summary(f"Answer\n{ref[:-1]}")
  assert cards.entity_answer_content(f"Answer\n{livecodes.VISUALIZE_OPEN[:4]}") == "Answer\n"


def test_visualize_rejects_references_outside_workspace_and_oversized_links(tmp_path, monkeypatch):
  root = tmp_path / "workspace"
  root.mkdir()
  external = tmp_path / "external.html"
  external.write_text("<p>Outside this workspace</p>")
  (root / "link.html").symlink_to(external)
  reference = 'visualize{"path":"link.html"}'
  assert "outside the workspace" in "".join(livecodes.prepare_answer(reference, str(root)))
  (root / "contained.html").write_text("<button>Start</button>")
  monkeypatch.setattr(livecodes, "_share_project", lambda _: "abcdefghijk")
  monkeypatch.setattr(livecodes, "_MAX_LINK_LENGTH", 100)
  reference = 'visualize{"path":"contained.html"}'
  assert "link is too long" in "".join(livecodes.prepare_answer(reference, str(root)))


def test_control_codex_user_text_contains_instructions_with_the_old_prefix(
  tmp_path, app_server, monkeypatch,
):
  original = CodexCodingAgent._turn_params

  def prefix_instructions(agent, prompt):
    instructions = agent._developer_instructions()
    return original(agent, f"<system_instructions>\n{instructions}\n</system_instructions>\n\n{prompt}")

  monkeypatch.setattr(CodexCodingAgent, "_turn_params", prefix_instructions)

  async def run():
    agent = app_server("long")
    await agent.start(str(tmp_path), "default")
    await agent.run_turn("inspect", lambda _: None)
    prompt = _requests(tmp_path)[-1]["params"]["input"][0]["text"]
    assert prompt.startswith("<system_instructions>\n")
    assert "```chart" in prompt and prompt.endswith("inspect")

  asyncio.run(run())


@pytest.mark.parametrize("reason", ["timeout", "disconnect", "reset", "environment"])
def test_codex_releases_idle_server_and_recovers(tmp_path, app_server, monkeypatch, reason):
  async def run():
    agent = app_server("resume")
    await agent.start(str(tmp_path), "default")
    if reason == "timeout":
      monkeypatch.setattr(codex_agent, "_CODEX_IDLE_SECONDS", 0.05)
    events = []
    await agent.run_turn("first", events.append)
    old = agent._idle
    assert old and old.connected
    if reason == "reset":
      await agent.reset(str(tmp_path), "default")
    elif reason == "environment":
      monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:9876")
    else:
      cleanup = agent._idle_task
      if reason == "disconnect":
        old._proc.kill()
      await asyncio.wait_for(asyncio.shield(cleanup), 2)
    await agent.run_turn("second", events.append)
    assert not old.connected
    assert agent._idle and agent._idle is not old
    current = agent._idle
    await agent.stop()
    assert not current.connected and agent._idle is None
    methods = [r["method"] for r in _requests(tmp_path)]
    assert methods.count("initialize") == methods.count("turn/start") == 2
    assert methods.count("thread/resume") == (0 if reason == "reset" else 1)
    assert [e.text for e in events if isinstance(e, AnswerEvent)] == ["first", "second"]

  asyncio.run(run())


def test_control_without_parking_each_request_restarts_codex(tmp_path, app_server, monkeypatch):
  async def run():
    agent = app_server("resume")
    await agent.start(str(tmp_path), "default")
    monkeypatch.setattr(codex_agent, "_CODEX_IDLE_SECONDS", 0)
    for prompt in ("first", "second"):
      await agent.run_turn(prompt, lambda _: None)
      if agent._idle_task:
        await agent._idle_task
    await agent.stop()
    assert sum(r["method"] == "initialize" for r in _requests(tmp_path)) == 2

  asyncio.run(run())


def test_codex_resume_applies_current_developer_instructions_once(tmp_path, app_server):
  from nemo.lark_channel import LarkChannel

  async def run():
    rules = f"Use the current house style.\n\n{LarkChannel.reply_format_hint}"
    agent = app_server("resume", system_prompt=rules)
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    await agent.run_turn("show the diff", lambda _: None)
    await agent.run_turn("continue", lambda _: None)

    requests = _requests(tmp_path)
    resumes = [r for r in requests if r["method"] == "thread/resume"]
    updates = [r["params"] for r in requests if r["method"] == "thread/inject_items"]
    turns = [r["params"] for r in requests if r["method"] == "turn/start"]
    assert len(resumes) == 1
    instructions = resumes[0]["params"]["developerInstructions"]
    assert instructions.startswith(rules)
    assert "```diff post" in instructions and "```chart" in instructions
    assert sum(r["method"] == "initialize" for r in requests) == 1
    assert updates == [{
      "threadId": "fixture-thread",
      "items": [{"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": instructions}]}],
    }]
    assert [r["method"] for r in requests if r["method"] != "initialize"
            and r["method"] != "initialized"] == [
      "thread/resume", "thread/inject_items", "thread/goal/get", "turn/start", "thread/goal/get", "turn/start",
    ]
    assert [turn["input"] for turn in turns] == [
      [{"type": "text", "text": "show the diff"}],
      [{"type": "text", "text": "continue"}],
    ]

  asyncio.run(run())


@pytest.mark.parametrize("preset_key", ["", "test-auth"])
def test_codex_preset_logs_in_ephemerally_without_changing_the_saved_provider(
  tmp_path, app_server, monkeypatch, preset_key,
):
  from nemo.coding_agent import EndpointConfig

  monkeypatch.setenv("OPENAI_API_KEY", "different-openai-key" if preset_key else "test-auth")
  monkeypatch.setenv("CODEX_API_KEY", "different-codex-key")

  async def run():
    agent = app_server("resume")
    agent.set_endpoint(EndpointConfig("http://localhost:1234/v1", preset_key))
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    await agent.run_turn("resume preset", lambda _: None)
    _, _, login, resume, _, _, _ = _requests(tmp_path)
    assert login["method"] == "account/login/start"
    assert resume["params"]["config"]["openai_base_url"] == "http://localhost:1234/v1"
    assert "modelProvider" not in resume["params"]

  asyncio.run(run())


def _run_codex_missing_fork_rollout(tmp_path, app_server, monkeypatch, *, restore_directive):
  from nemo.coding_agent import ForkWorkspaceSpec

  async def run():
    agent = app_server("missing")
    agent._read_only = True
    agent._workspace = ForkWorkspaceSpec(str(tmp_path), full_access=True)
    await agent.start("/user/live/project", "default", resume="missing-fork-thread")
    # Codex reports a different error when the selected private file disappears.
    agent._fork_rollout_path = str(tmp_path / "rollout-missing-fork-thread.jsonl")
    if not restore_directive:
      original = agent._developer_instructions
      monkeypatch.setattr(agent, "_developer_instructions", lambda *, inherited_fork_context=False:
                          original(inherited_fork_context=True) if inherited_fork_context else "")
    await agent.run_turn("continue", lambda _: None)
    requests = _requests(tmp_path)
    resume = next(r for r in requests if r.get("method") == "thread/resume")
    assert resume["params"]["path"] == agent._fork_rollout_path
    assert "branched from the main session" in resume["params"]["developerInstructions"]
    start = next(r for r in requests if r["method"] == "thread/start")
    instructions = start["params"]["developerInstructions"]
    assert ("FORK MODE" in instructions) == restore_directive
    assert ("/user/live/project" in instructions) == restore_directive
    assert ("started without the main conversation" in instructions) == restore_directive
    assert requests[-1]["params"]["input"] == [{"type": "text", "text": "continue"}]

  asyncio.run(run())


def test_codex_missing_fork_rollout_reinstates_its_directive(tmp_path, app_server, monkeypatch):
  _run_codex_missing_fork_rollout(tmp_path, app_server, monkeypatch, restore_directive=True)


def test_control_missing_codex_fork_directive_exposes_the_live_checkout(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_missing_fork_rollout(tmp_path, app_server, monkeypatch, restore_directive=False)


def _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, *, preserve_prompt):
  from nemo.codex_app_server import AppServer
  from nemo.coding_agent import ForkWorkspaceSpec

  async def run():
    agent = app_server("startup_eof")
    agent._read_only = True
    agent._workspace = ForkWorkspaceSpec(str(tmp_path), full_access=True)
    await agent.start("/live/project", "default", resume="fixture-thread")
    private = tmp_path / "rollout-fixture-thread.jsonl"
    private.touch()
    agent._fork_rollout_path = str(private)
    if not preserve_prompt:
      original = AppServer.request

      async def skip_developer_update(connection, method, params, **kwargs):
        if method == "thread/inject_items":
          return {}
        return await original(connection, method, params, **kwargs)

      monkeypatch.setattr(AppServer, "request", skip_developer_update)
    with pytest.raises(RuntimeError, match="closed stdout"):
      await agent.run_turn("never replay this", lambda _: None)
    (tmp_path / "scenario").write_text("resume")
    await agent.run_turn("new inbound message", lambda _: None)
    requests = _requests(tmp_path)
    turns = [r["params"]["input"][0]["text"] for r in requests if r["method"] == "turn/start"]
    assert turns == ["never replay this", "new inbound message"]
    resume = next(r for r in requests if r["method"] == "thread/resume")
    instructions = resume["params"]["developerInstructions"]
    assert "FORK MODE" in instructions and "/live/project" in instructions
    updates = [r["params"] for r in requests if r["method"] == "thread/inject_items"]
    assert len(updates) == int(preserve_prompt)
    if preserve_prompt:
      assert updates[0]["items"][0]["content"][0]["text"] == instructions

  asyncio.run(run())


def test_codex_unconfirmed_fork_start_preserves_the_directive_without_replay(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, preserve_prompt=True)


def test_control_codex_resume_override_alone_cannot_update_the_saved_fork_directive(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, preserve_prompt=False)


def test_cleared_codex_fork_gets_a_fresh_developer_directive(tmp_path, app_server):
  async def run():
    agent = app_server("resume")
    agent._read_only = True
    agent._fork_rollout_path = str(tmp_path / "rollout-fixture-thread.jsonl")
    (tmp_path / "rollout-fixture-thread.jsonl").touch()
    await agent.start(str(tmp_path), "default", resume="fixture-thread")
    await agent.run_turn("inspect", lambda _: None)
    await agent.reset(str(tmp_path), "default")
    await agent.run_turn("start over", lambda _: None)
    requests = _requests(tmp_path)
    start = next(r for r in requests if r["method"] == "thread/start")
    instructions = start["params"]["developerInstructions"]
    assert "FORK MODE — read-only branch" in instructions
    assert "started without the main conversation" in instructions
    assert requests[-1]["params"]["input"] == [{"type": "text", "text": "start over"}]

  asyncio.run(run())


def test_codex_rpc_timeout_leaves_the_connection_usable(tmp_path, app_server):
  from nemo.codex_app_server import AppServer

  async def run():
    app_server("resume")
    connection = await AppServer.launch(cwd=str(tmp_path), env=dict(os.environ))
    try:
      await connection.initialize()
      with pytest.raises(TimeoutError, match="timed out during config/read"):
        await connection.request("config/read", {}, timeout=0.05)
      assert connection.connected
      result = await connection.request("thread/start", {})
      assert result["thread"]["id"] == "fixture-thread"
    finally:
      await connection.close()

  asyncio.run(run())


def test_codex_resume_diffs_session_usage_and_reads_its_own_answer(tmp_path, app_server):
  async def run():
    agent = app_server("resume")
    (tmp_path / "rollout-fixture-thread.jsonl").write_text(json.dumps({
      "payload": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 200, "cached_input_tokens": 50, "output_tokens": 20,
      }}},
    }) + "\n")
    await agent.start(str(tmp_path), "gpt-codex", resume="fixture-thread")
    agent.set_effort("high")
    events = []
    _, usage = await agent.run_turn("next answer", events.append)
    assert usage == {"input_tokens": 40, "cache_read_input_tokens": 20,
                     "cache_creation_input_tokens": 0, "output_tokens": 8, "total_tokens": 68}
    assert events[-2] == AnswerEvent("next answer")
    _, _, resume, _, _, start = _requests(tmp_path)
    assert resume["method"] == "thread/resume"
    assert resume["params"]["model"] == "gpt-codex"
    assert start["params"]["input"] == [{"type": "text", "text": "next answer"}]
    assert start["params"]["effort"] == "high"

  asyncio.run(run())


@pytest.mark.parametrize("case, fallback", [("missing", True), ("invalid", False)])
def test_codex_resume_falls_back_only_for_missing_threads(tmp_path, app_server, case, fallback):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default", resume="missing-thread")
    if fallback:
      await agent.run_turn("new conversation", lambda _: None)
      assert agent._session_id == "fixture-thread"
    else:
      with pytest.raises(RuntimeError, match="invalid settings"):
        await agent.run_turn("do not replay", lambda _: None)
      assert agent._session_id == "missing-thread"
    assert ("thread/start" in [r["method"] for r in _requests(tmp_path)]) == fallback

  asyncio.run(run())


@pytest.mark.parametrize("case, message", [
  ("eof", "closed stdout"), ("compact", "/session recall"), ("failed", "websocket"),
  ("retry_unknown", "websocket"),
])
def test_codex_failure_is_delivered_once_without_replaying_started_turn(tmp_path, app_server, case, message):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default")
    events = []
    with pytest.raises(RuntimeError, match=message):
      await agent.run_turn("work", events.append)
    assert len([r for r in _requests(tmp_path) if r["method"] == "turn/start"]) == 1
    assert isinstance(events[-1], ErrorEvent)
    assert all(not isinstance(event, DoneEvent) for event in events)

  asyncio.run(run())


def test_codex_retries_explicit_prestart_rejection(tmp_path, app_server):
  async def run():
    agent = app_server("retry")
    await agent.start(str(tmp_path), "default")
    await agent.run_turn("retry", lambda _: None)
    assert len([r for r in _requests(tmp_path) if r["method"] == "turn/start"]) == 2

  asyncio.run(run())


@pytest.mark.parametrize("case, disposition", [
  ("steer", "consumed"), ("refuse", None), ("unknown", "unknown"),
  ("drop", "unconsumed"), ("unsupported", "unconsumed"),
])
def test_codex_steer_receipts_scope_same_text_and_rpc_loss(tmp_path, app_server, case, disposition):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default")
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    unblock_card = threading.Event()

    def on_event(event):
      if isinstance(event, ProgressEvent) and event.kind == "tool":
        loop.call_soon_threadsafe(started.set)
        assert unblock_card.wait(5)

    task = asyncio.create_task(agent.run_turn("work", on_event))
    try:
      await asyncio.wait_for(started.wait(), 2)
      first = await agent.submit_steer("same text", "om_first")
      second = None
      if case == "steer":
        second = await agent.submit_steer("same text", "om_second")
      assert (first is None) == (disposition is None)
    finally:
      unblock_card.set()
    if case == "unknown":
      with pytest.raises(RuntimeError, match="closed stdout"):
        await task
    else:
      await task
    if first is not None:
      assert first.disposition == disposition
      assert first.client_id == "om_first"
      if case == "unsupported":
        assert "/upgrade check" in first.notice
    if second is not None:
      assert second.disposition == "consumed"
      assert second.client_id == "om_second"
    assert await agent.submit_steer("already ended", "om_late") is None
    (tmp_path / "scenario").write_text("resume")
    answers = []
    await agent.run_turn("separate next answer", answers.append)
    assert answers[-2] == AnswerEvent("separate next answer")
    requests = _requests(tmp_path)
    assert any(r.get("id") == "server-prompt" and r["result"]["decision"] == "decline" for r in requests)

  asyncio.run(run())


def _controls_before_card_catches_up(app_server):
  async def run():
    agent = app_server("goal")
    connection = mock.AsyncMock(connected=True)
    active = codex_agent._AppTurn(connection=connection, thread_id="t", starting=True)
    agent._active = active

    def notice(method, turn_id):
      active.observe(method, {"threadId": "t", "turn": {"id": turn_id}})

    async def request(method, params, **kwargs):
      if method == "turn/interrupt":
        notice("turn/completed", params["turnId"])
      return {"turnId": "next"}

    connection.request.side_effect = request
    notice("turn/started", "first")
    notice("turn/completed", "first")
    notice("turn/started", "next")
    assert active.turn_id == "first"  # Renderer is still showing the first answer.
    await agent.submit_steer("continue", "msg")
    await agent.interrupt()
    return [(method, params.get("expectedTurnId", params.get("turnId")))
            for (method, params), _ in connection.request.await_args_list]

  return asyncio.run(run())


def test_goal_controls_follow_reader_before_card_catches_up(app_server):
  assert _controls_before_card_catches_up(app_server) == [("turn/steer", "next"), ("turn/interrupt", "next")]


def test_control_tracking_only_the_first_start_loses_goal_controls(app_server, monkeypatch):
  observe = codex_agent._AppTurn.observe

  def ignore_continuation(self, method, params):
    if method != "turn/started" or not self.turn_id:
      observe(self, method, params)

  monkeypatch.setattr(codex_agent._AppTurn, "observe", ignore_continuation)
  assert _controls_before_card_catches_up(app_server) == []


def _goal_events(tmp_path, app_server, case):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default", resume="fixture-thread" if case == "goal-saved" else "")
    events = []
    await asyncio.wait_for(agent.run_turn("/goal finish", events.append), 2)
    assert sum(isinstance(e, DoneEvent) for e in events) == 1
    assert sum(r.get("method") == "turn/start" for r in _requests(tmp_path)) == 1
    return [e.text for e in events if isinstance(e, AnswerEvent)]

  return asyncio.run(run())


@pytest.mark.parametrize("case", ["goal", "goal-resume", "goal-saved"])
def test_codex_follows_native_goal_without_replaying_prompt(tmp_path, app_server, case):
  assert _goal_events(tmp_path, app_server, case) == ["first", "second"]


def test_codex_goal_clear_ends_request(tmp_path, app_server):
  assert _goal_events(tmp_path, app_server, "goal-clear") == ["first"]


def test_control_closing_after_first_turn_loses_goal_continuation(tmp_path, app_server, monkeypatch):
  monkeypatch.setattr(CodexCodingAgent, "_follow_goal", mock.AsyncMock(return_value=False))
  assert _goal_events(tmp_path, app_server, "goal") == ["first"]


@pytest.mark.parametrize(("case", "expected_id"), [("interrupt", "fixture-turn"), ("goal-stop", "auto-turn")])
def test_codex_interrupt_uses_active_turn_and_preserves_thread(tmp_path, app_server, case, expected_id):
  async def run():
    agent = app_server(case)
    await agent.start(str(tmp_path), "default")
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    events = []

    def capture(event):
      events.append(event)
      if isinstance(event, ProgressEvent):
        loop.call_soon_threadsafe(started.set)

    task = asyncio.create_task(agent.run_turn("start a tool", capture))
    await asyncio.wait_for(started.wait(), 2)
    await agent.interrupt()
    await asyncio.wait_for(task, 3)
    assert events[-1].session_id == "fixture-thread"
    request, = [r for r in _requests(tmp_path) if r.get("method") == "turn/interrupt"]
    assert request["params"] == {"threadId": "fixture-thread", "turnId": expected_id}

  asyncio.run(run())


def test_control_without_matching_client_id_an_accepted_rpc_does_not_prove_delivery(
  tmp_path, app_server, monkeypatch,
):
  observe = codex_agent._AppTurn.observe

  def ignore_user_items(self, method, params):
    if params.get("item", {}).get("type") != "userMessage":
      observe(self, method, params)

  monkeypatch.setattr(codex_agent._AppTurn, "observe", ignore_user_items)

  async def run():
    agent = app_server("steer")
    await agent.start(str(tmp_path), "default")
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(agent.run_turn(
      "work", lambda event: loop.call_soon_threadsafe(started.set) if isinstance(event, ProgressEvent) else None))
    await asyncio.wait_for(started.wait(), 2)
    first = await agent.submit_steer("same text", "om_first")
    await agent.submit_steer("same text", "om_second")
    await task
    assert first.accepted
    assert first.disposition == "unconsumed"

  asyncio.run(run())

def test_control_missing_saved_goal_drops_delayed_turn(tmp_path, app_server, monkeypatch):
  monkeypatch.setattr(CodexCodingAgent, "_read_goal", mock.AsyncMock(return_value=None))
  assert _goal_events(tmp_path, app_server, "goal-saved") == ["first"]


def _stop_in_gap(tmp_path, app_server, monkeypatch, *, control=False):
  async def run():
    agent = app_server("goal-gap")
    await agent.start(str(tmp_path), "default")
    waiting = asyncio.Event()
    follow = agent._follow_goal

    async def signal(*args):
      waiting.set()
      return await follow(*args)

    monkeypatch.setattr(agent, "_follow_goal", signal)
    task = asyncio.create_task(agent.run_turn("goal", lambda _: None))
    await asyncio.wait_for(waiting.wait(), 2)
    if control:
      monkeypatch.setattr(agent, "interrupt", mock.AsyncMock(side_effect=agent._active.interrupted.set))
    await agent.interrupt()
    done, _ = await asyncio.wait([task], timeout=0.3)
    if not done:
      await agent._active.connection.close()
    await task
    return bool(done)

  return asyncio.run(run())


def test_stop_wakes_goal_gap(tmp_path, app_server, monkeypatch):
  assert _stop_in_gap(tmp_path, app_server, monkeypatch)


def test_control_flag_alone_leaves_goal_wait_blocked(tmp_path, app_server, monkeypatch):
  assert not _stop_in_gap(tmp_path, app_server, monkeypatch, control=True)


def _replace_cli(tmp_path, app_server):
  async def run():
    agent = app_server("resume")
    await agent.start(str(tmp_path), "default")
    await agent.run_turn("first", lambda _: None)
    binary = tmp_path / "codex"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(binary.read_bytes())
    replacement.chmod(0o755)
    replacement.replace(binary)
    await agent.run_turn("second", lambda _: None)
    await agent.stop()
    return sum(r["method"] == "initialize" for r in _requests(tmp_path))

  return asyncio.run(run())


def test_replaced_cli_restarts_idle_session(tmp_path, app_server):
  assert _replace_cli(tmp_path, app_server) == 2


def test_control_same_path_hides_cli_upgrade(tmp_path, app_server, monkeypatch):
  monkeypatch.setattr(codex_agent, "_cli_identity", lambda: (1, 1, 1, 1))
  assert _replace_cli(tmp_path, app_server) == 1


def _retirement_overlap(tmp_path, app_server, monkeypatch, *, control=False):
  async def run():
    agent = app_server("resume")
    await agent.start(str(tmp_path), "default")
    await agent.run_turn("first", lambda _: None)
    old, cleanup = agent._idle, agent._idle_task
    closing, release = asyncio.Event(), asyncio.Event()
    close = old.close

    async def slow_close():
      closing.set()
      await release.wait()
      await close()

    monkeypatch.setattr(old, "close", slow_close)
    old._events.put_nowait(("turn/started", {}))
    await asyncio.wait_for(closing.wait(), 2)
    if control:
      monkeypatch.setattr(agent, "_wait_retired", mock.AsyncMock())
    connect = mock.AsyncMock(wraps=agent._connect_app_server)
    monkeypatch.setattr(agent, "_connect_app_server", connect)
    next_turn = asyncio.create_task(agent.run_turn("second", lambda _: None))
    await asyncio.sleep(0)
    overlap = connect.called
    release.set()
    await asyncio.gather(cleanup, next_turn)
    await agent.stop()
    return overlap

  return asyncio.run(run())


def test_resume_waits_for_retiring_process(tmp_path, app_server, monkeypatch):
  assert not _retirement_overlap(tmp_path, app_server, monkeypatch)


def test_control_forgetting_retiring_process_allows_overlap(tmp_path, app_server, monkeypatch):
  assert _retirement_overlap(tmp_path, app_server, monkeypatch, control=True)

def _goal_preview(tmp_path, app_server, monkeypatch):
  async def run():
    (tmp_path / "clock.html").write_text("<p>clock</p>")
    agent = app_server("goal-preview")
    await agent.start(str(tmp_path), "default")
    events = []
    await agent.run_turn("goal", events.append)
    await agent.stop()
    done, = [e for e in events if isinstance(e, DoneEvent)]
    parts = turn_cards.done_body_segments([], "second", prior_answers=done.prior_answers)
    channel = LarkChannel("oc_test")
    send = mock.Mock(return_value="om_preview")
    monkeypatch.setattr(channel, "_retry_on_auth_error", send)
    delivery = await channel.deliver_reply_artifacts(
      channel.chat_id, parts or ["second"], working_dir=str(tmp_path))
    assert delivery.parts[-1] == "second"
    return send.call_count

  return asyncio.run(run())


def test_goal_preview_survives_final_text(tmp_path, app_server, monkeypatch):
  assert _goal_preview(tmp_path, app_server, monkeypatch) == 1


def test_control_final_text_alone_loses_goal_preview(tmp_path, app_server, monkeypatch):
  monkeypatch.setattr(turn_cards, "done_body_segments", lambda *args, **kwargs: None)
  assert _goal_preview(tmp_path, app_server, monkeypatch) == 0
