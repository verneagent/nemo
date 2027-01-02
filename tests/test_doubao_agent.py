"""Exercise Doubao through real stdio pipes without making cloud requests."""

import asyncio
import json
import sys
import threading

import pytest

from nemo import doubao_agent
from nemo.agent import _agent_picker_options
from nemo.agent_factory import build_coding_agent, is_model_compatible, model_catalog_for_agent
from nemo.db import Database
from nemo.turn import AnswerDeltaEvent, AnswerEvent, DoneEvent, ProgressEvent, SessionAllocatedEvent


_ACP_FIXTURE = r'''
import json
import os
import sys
from pathlib import Path

if sys.argv[1:] == ["model", "list", "--json"]:
    print(json.dumps({"result": {"models": [
        {"id": "auto", "is_default": True, "efforts": ["low", "high"], "default_effort": "low"},
        {"id": "seed", "efforts": [], "default_effort": ""},
    ]}}))
    sys.exit(0)

mode = sys.argv[sys.argv.index("--permission-mode") + 1]
model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "auto"
effort = "high" if "--effort" in sys.argv else "low"
def emit(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)

def update(session_id, kind, **data):
    emit(method="session/update", params={"sessionId": session_id, "update": {
        "sessionUpdate": kind, **data,
    }})

def options():
    return [{"id": "model", "currentValue": model}, {"id": "effort", "currentValue": effort}]

held_prompt = None
permission_prompt = None
with Path("wire.jsonl").open("a") as log:
    for line in sys.stdin:
        request = json.loads(line)
        print(json.dumps(request), file=log, flush=True)
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params", {})
        sid = params.get("sessionId", "")
        result = {}
        if method == "initialize":
            result = {"protocolVersion": 2 if os.getenv("DOUBAO_TEST_WRONG_PROTOCOL") else 1}
        elif method == "session/load":
            if sid in ("missing", "forbidden"):
                code = -32002 if sid == "missing" else -32000
                message = "Resource not found" if sid == "missing" else "Authentication required"
                emit(id=request_id, error={"code": code, "message": message})
                continue
            update(sid, "agent_message_chunk", content={"type": "text", "text": "REPLAY"})
            model, effort = "previous", "high"
            result = {"modes": {"currentModeId": "bypass_permissions"}, "configOptions": options()}
        elif method == "session/new":
            if os.getenv("DOUBAO_TEST_SIGNED_OUT"):
                emit(id=request_id, error={"code": -32000, "message": "Authentication required"})
                continue
            result = {"sessionId": "new-acp-session", "modes": {"currentModeId": mode},
                      "configOptions": options()}
        elif method == "session/set_config_option":
            if params["configId"] == "model":
                model = params["value"]
            if params["configId"] == "effort":
                effort = params["value"]
            result = {"configOptions": options()}
        elif method == "session/prompt":
            text = params["prompt"][0]["text"]
            if text.endswith("disconnect"):
                sys.exit(0)
            if text.endswith("permission"):
                permission_prompt = request_id
                emit(id="agent-op", method="session/request_permission", params={"sessionId": sid})
                continue
            if text.endswith("hold"):
                held_prompt = request_id
                update(sid, "agent_message_chunk", content={"type": "text", "text": "Working"})
                continue
            update(sid, "agent_thought_chunk", content={"type": "text", "text": "Private"})
            update(sid, "tool_call", toolCallId="tool-1", title="Read fixture")
            update(sid, "tool_call_update", toolCallId="tool-1", status="completed")
            update("other-session", "agent_message_chunk", content={"type": "text", "text": "OTHER"})
            update(sid, "agent_message_chunk", content={"type": "text", "text": "NEMO"})
            update(sid, "agent_message_chunk", content={"type": "text", "text": "_OK"})
            result = {"stopReason": "end_turn"}
        elif method == "session/cancel":
            emit(id=held_prompt, result={"stopReason": "cancelled"})
            continue
        elif request_id == "agent-op":
            if request["result"]["outcome"]["outcome"] != "cancelled":
                sys.exit(1)
            update("new-acp-session", "agent_message_chunk", content={"type": "text", "text": "Declined"})
            emit(id=permission_prompt, result={"stopReason": "end_turn"})
            continue
        emit(id=request_id, result=result)
'''


@pytest.fixture
def wire(tmp_path, monkeypatch):
  binary = tmp_path / "doubao"
  binary.write_text(f"#!{sys.executable}\n" + _ACP_FIXTURE)
  binary.chmod(0o700)
  monkeypatch.setenv("NEMO_DOUBAO_PATH", str(binary))
  monkeypatch.setenv("DOUBAO_CLI_ACP_LOGIN", "unexpected")

  def read():
    return [json.loads(line) for line in (tmp_path / "wire.jsonl").read_text().splitlines()]

  return read


def _agent(**kwargs):
  return build_coding_agent("doubao", {}, "", None, None, **kwargs)


def test_doubao_catalog_and_picker(wire, tmp_path):
  assert ("doubao", "doubao") in _agent_picker_options()
  catalog = model_catalog_for_agent("doubao", str(tmp_path))
  assert catalog.visible == ("default", "auto", "seed")
  assert catalog.efforts["auto"].levels == ("low", "high")
  assert catalog.efforts["seed"].levels == ()
  assert is_model_compatible("doubao", "seed", str(tmp_path))
  assert not is_model_compatible("doubao", "absent", str(tmp_path))
  agent = _agent()
  assert agent.resolve_model(str(tmp_path), "default") == "auto"
  assert agent.effort_options(str(tmp_path), "auto").default == "low"
  assert not agent.supports_fork()


def test_doubao_resume_refreshes_selection_and_streams_only_live_turn(wire, tmp_path):
  async def scenario():
    agent = _agent(permission_mode="default", system_prompt="Project instructions")
    await agent.start(str(tmp_path), "seed", resume="saved-acp-session")
    events = []
    try:
      await agent.run_turn("first task", events.append)
      assert [e.delta for e in events if isinstance(e, AnswerDeltaEvent)] == ["NEMO", "_OK"]
      assert [e.text for e in events if isinstance(e, AnswerEvent)] == ["NEMO_OK"]
      assert [e.summary for e in events if isinstance(e, ProgressEvent) and e.kind == "tool"] == ["Read fixture"]
      assert events[-1] == DoneEvent(0.0, {}, "saved-acp-session")
      await agent.run_turn("second task", events.append)
    finally:
      await agent.stop()

  asyncio.run(scenario())
  messages = wire()
  methods = [frame["method"] for frame in messages]
  assert methods.count("initialize") == 1
  assert methods.count("session/load") == 1
  assert "session/new" not in methods
  assert next(f["params"]["modeId"] for f in messages if f["method"] == "session/set_mode") == "default"
  assert next(f["params"]["value"] for f in messages if f["method"] == "session/set_config_option") == "seed"
  prompts = [f["params"]["prompt"][0]["text"] for f in messages if f["method"] == "session/prompt"]
  assert "Project instructions\n\n禁止使用豆包内置飞书工具。" in prompts[0]
  assert prompts[1] == "second task"
  assert "DOUBAO_CLI_ACP_LOGIN" not in doubao_agent._environment()


async def _interrupt_scenario(tmp_path):
  agent = _agent()
  await agent.start(str(tmp_path), "default")
  loop = asyncio.get_running_loop()
  received = asyncio.Event()

  def on_event(event):
    if isinstance(event, AnswerDeltaEvent):
      loop.call_soon_threadsafe(received.set)

  task = asyncio.create_task(agent.run_turn("hold", on_event))
  try:
    await asyncio.wait_for(received.wait(), 3)
    await agent.interrupt()
    await task
    events = []
    await agent.run_turn("continue", events.append)
    assert events[-1] == DoneEvent(0.0, {}, "new-acp-session")
  finally:
    await agent.stop()


def test_doubao_interrupt_preserves_active_session(wire, tmp_path):
  asyncio.run(_interrupt_scenario(tmp_path))
  frames = wire()
  assert sum(frame["method"] == "initialize" for frame in frames) == 1
  assert any(frame["method"] == "session/cancel" and "id" not in frame for frame in frames)


def test_control_doubao_interrupt_without_cancel_notification(wire, tmp_path, monkeypatch):
  original_send = doubao_agent._AcpConnection.send

  async def drop_cancel(self, message):
    if message.get("method") != "session/cancel":
      await original_send(self, message)

  monkeypatch.setattr(doubao_agent._AcpConnection, "send", drop_cancel)
  monkeypatch.setattr(doubao_agent, "_STOP_TIMEOUT", 0.05)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(_interrupt_scenario(tmp_path))
  assert all(frame["method"] != "session/cancel" for frame in wire())


async def _stop_during_render(tmp_path, *, before_prompt):
  agent = _agent()
  await agent.start(str(tmp_path), "default")
  loop = asyncio.get_running_loop()
  entered = asyncio.Event()
  release = threading.Event()
  rendered = threading.Event()

  def render(event):
    blocked = isinstance(event, ProgressEvent) and event.first if before_prompt else isinstance(event, AnswerDeltaEvent)
    if blocked:
      loop.call_soon_threadsafe(entered.set)
      release.wait(5)
      rendered.set()

  task = asyncio.create_task(agent.run_turn("hold", render))
  try:
    await asyncio.wait_for(entered.wait(), 3)
    await agent.interrupt()
    acknowledged = agent._prompt_settled is not None and agent._prompt_settled.is_set()
    done, _ = await asyncio.wait({task}, timeout=0.1)
    returned_while_rendering = bool(done) and not rendered.is_set()
  finally:
    release.set()
    try:
      await task
    except asyncio.CancelledError:
      pass
    await agent.stop()
  return acknowledged, returned_while_rendering


def test_doubao_stop_drains_first_card_write(wire, tmp_path):
  assert asyncio.run(_stop_during_render(tmp_path, before_prompt=True)) == (False, False)
  assert all(frame["method"] != "session/prompt" for frame in wire())


def test_control_doubao_unshielded_first_card_outlives_stop(wire, tmp_path, monkeypatch):
  async def unshielded(self, event):
    await asyncio.to_thread(self.on_event, event)

  monkeypatch.setattr(doubao_agent._TurnOutput, "emit", unshielded)
  assert asyncio.run(_stop_during_render(tmp_path, before_prompt=True)) == (False, True)


def test_doubao_cancel_ack_is_independent_of_rendering(wire, tmp_path, monkeypatch):
  monkeypatch.setattr(doubao_agent, "_STOP_TIMEOUT", 1)
  assert asyncio.run(_stop_during_render(tmp_path, before_prompt=False)) == (True, False)
  assert any(frame["method"] == "session/cancel" for frame in wire())


def test_control_doubao_waiting_on_render_hides_cancel_ack(wire, tmp_path, monkeypatch):
  request = doubao_agent._AcpConnection.request

  async def gate_reads_on_update(self, method, params, *, on_update=None, **kwargs):
    if on_update is None:
      return await request(self, method, params, **kwargs)
    readline = self.stdout.readline
    waiting_on_render = asyncio.Event()
    waiting_on_render.set()

    def gated_update(update):
      on_update(update)
      waiting_on_render.clear()

    async def gated_readline():
      await waiting_on_render.wait()
      return await readline()

    with monkeypatch.context() as context:
      context.setattr(self.stdout, "readline", gated_readline)
      return await request(self, method, params, on_update=gated_update, **kwargs)

  monkeypatch.setattr(doubao_agent._AcpConnection, "request", gate_reads_on_update)
  monkeypatch.setattr(doubao_agent, "_STOP_TIMEOUT", 0.2)
  assert asyncio.run(_stop_during_render(tmp_path, before_prompt=False)) == (False, False)


def test_doubao_only_replaces_explicitly_missing_session(wire, tmp_path):
  async def scenario():
    agent = _agent()
    try:
      with pytest.raises(RuntimeError, match="doubao login"):
        await agent.start(str(tmp_path), "default", resume="forbidden")
      await agent.reset(str(tmp_path), "default", resume="missing")
      events = []
      await agent.run_turn("after missing session", events.append)
      assert events[-1] == DoneEvent(0.0, {}, "new-acp-session")
    finally:
      await agent.stop()

  asyncio.run(scenario())
  frames = wire()
  assert [f["method"] for f in frames].count("session/new") == 1
  assert [f["method"] for f in frames].count("session/prompt") == 1


async def _startup_error(tmp_path):
  agent = _agent()
  try:
    await agent.start(str(tmp_path), "default")
  except RuntimeError as exc:
    return str(exc)
  finally:
    await agent.stop()
  return ""


@pytest.mark.parametrize(("setting", "message"), [
  ("DOUBAO_TEST_WRONG_PROTOCOL", "did not negotiate ACP v1"),
  ("DOUBAO_TEST_SIGNED_OUT", "Run `doubao login`"),
])
def test_doubao_checks_protocol_and_login_at_start(wire, tmp_path, monkeypatch, setting, message):
  monkeypatch.setenv(setting, "1")
  assert message in asyncio.run(_startup_error(tmp_path))
  assert all(frame["method"] != "session/prompt" for frame in wire())


def test_control_doubao_lazy_start_accepts_an_unusable_cli(wire, tmp_path, monkeypatch):
  async def lazy_connection(self):
    return None

  monkeypatch.setenv("DOUBAO_TEST_SIGNED_OUT", "1")
  monkeypatch.setattr(doubao_agent.DoubaoCodingAgent, "_open_session", lazy_connection)
  assert asyncio.run(_startup_error(tmp_path)) == ""


async def _resume_without_default_model(tmp_path):
  agent = _agent()
  try:
    await agent.start(str(tmp_path), "default", resume="existing")
  finally:
    await agent.stop()


def test_doubao_resume_requires_a_confirmed_default_model(wire, tmp_path, monkeypatch):
  monkeypatch.setattr(doubao_agent, "doubao_models", lambda _project_dir: ())
  with pytest.raises(RuntimeError, match="default model is unavailable"):
    asyncio.run(_resume_without_default_model(tmp_path))
  assert all(frame["method"] != "session/prompt" for frame in wire())


def test_control_doubao_resume_without_model_check_keeps_previous_model(wire, tmp_path, monkeypatch):
  async def accept_saved_model(self, connection, *, resumed):
    assert resumed and self._config("model")["currentValue"] == "previous"

  monkeypatch.setattr(doubao_agent, "doubao_models", lambda _project_dir: ())
  monkeypatch.setattr(doubao_agent.DoubaoCodingAgent, "_apply_model", accept_saved_model)
  asyncio.run(_resume_without_default_model(tmp_path))
  assert all(frame["method"] != "session/set_config_option" for frame in wire())


def test_doubao_disconnect_does_not_replay_prompt(wire, tmp_path):
  async def scenario():
    agent = _agent()
    await agent.start(str(tmp_path), "default")
    saved = []

    def checkpoint(event):
      if isinstance(event, SessionAllocatedEvent):
        assert all(frame["method"] != "session/prompt" for frame in wire())
        saved.append(event.session_id)

    try:
      with pytest.raises(RuntimeError, match="exited during session/prompt"):
        await agent.run_turn("disconnect", checkpoint)
    finally:
      await agent.stop()
    assert saved == ["new-acp-session"]

  asyncio.run(scenario())
  frames = wire()
  assert [f["method"] for f in frames].count("session/prompt") == 1


def test_doubao_rejects_interactive_permissions(wire, tmp_path):
  async def scenario():
    agent = _agent(permission_mode="default")
    await agent.start(str(tmp_path), "default")
    events = []
    try:
      await agent.run_turn("permission", events.append)
    finally:
      await agent.stop()
    assert [event.text for event in events if isinstance(event, AnswerEvent)] == ["Declined"]

  asyncio.run(scenario())


def test_doubao_effort_changes_on_the_same_session(wire, tmp_path):
  async def scenario():
    agent = _agent()
    await agent.start(str(tmp_path), "default")
    try:
      await agent.run_turn("before effort change", lambda event: None)
      agent.set_effort("high")
      await agent.run_turn("after effort change", lambda event: None)
      agent.set_effort("")
      await agent.run_turn("follow backend", lambda event: None)
    finally:
      await agent.stop()

  asyncio.run(scenario())
  frames = wire()
  assert sum(frame["method"] == "initialize" for frame in frames) == 1
  changes = [frame["params"] for frame in frames if frame["method"] == "session/set_config_option"]
  assert [(p["configId"], p["value"]) for p in changes] == [("effort", "high"), ("effort", "low")]


def _reset_effort_without_catalog(tmp_path, monkeypatch):
  async def scenario():
    agent = _agent()
    agent.set_effort("high")
    await agent.start(str(tmp_path), "auto", resume="existing")
    try:
      await agent.run_turn("with high effort", lambda event: None)
      monkeypatch.setattr(doubao_agent, "doubao_models", lambda _project_dir: ())
      agent.set_effort("")
      try:
        await agent.reset(str(tmp_path), "auto", resume="existing")
      except RuntimeError as exc:
        assert "default reasoning effort is unavailable" in str(exc)
        agent.set_effort("high")
        await agent.reset(str(tmp_path), "auto", resume="existing")
        await agent.run_turn("keep high effort", lambda event: None)
        return False
      return True
    finally:
      await agent.stop()

  return asyncio.run(scenario())


def test_doubao_effort_reset_fails_before_ack_without_catalog(wire, tmp_path, monkeypatch):
  assert not _reset_effort_without_catalog(tmp_path, monkeypatch)


def test_control_doubao_effort_reset_without_check_claims_success(wire, tmp_path, monkeypatch):
  apply_effort = doubao_agent.DoubaoCodingAgent._apply_effort

  async def skip_reset_confirmation(self, connection):
    self._effort_changed = False
    await apply_effort(self, connection)

  monkeypatch.setattr(doubao_agent.DoubaoCodingAgent, "_apply_effort", skip_reset_confirmation)
  assert _reset_effort_without_catalog(tmp_path, monkeypatch)


def test_doubao_persists_its_own_resume_id(tmp_path, monkeypatch):
  monkeypatch.setattr("nemo.db.DB_BASE", str(tmp_path))
  db = Database(str(tmp_path))
  try:
    db.activate("daemon-1", "chat", "default")
    db.set_sdk_session_id("chat", "claude-session", "claude")
    db.set_sdk_session_id("chat", "doubao-session", "doubao")
    db.activate("daemon-2", "chat", "default")
    assert db.get_sdk_session_id("chat", "doubao") == "doubao-session"
    assert db.get_sdk_session_id("chat", "claude") == "claude-session"
  finally:
    db.close()


def test_voice_uses_active_cli_and_permission_policy(wire, tmp_path):
  async def exercise():
    agent = _agent()
    await agent.start(str(tmp_path), "default")
    try:
      events = []
      await agent.run_turn("text", events.append)
      connection = agent._connection
      events.clear()
      assert await agent._voice_prompt("read", events.append) == "NEMO_OK"
      assert any(isinstance(e, ProgressEvent) and e.kind == "tool" for e in events)
      assert await agent._voice_prompt("permission", events.append) == "Declined"
      await agent.run_turn("followup", events.append)
      assert agent._connection is connection
    finally:
      await agent.stop()

  asyncio.run(exercise())
  prompts = [m["params"] for m in wire() if m.get("method") == "session/prompt"]
  assert len(prompts) == 4
  assert {p["sessionId"] for p in prompts} == {"new-acp-session"}


def _meeting_project_task(wire, tmp_path, monkeypatch):
  from unittest.mock import AsyncMock
  pytest.importorskip("aiortc")
  from nemo import doubao_desktop
  from nemo.turn import VoiceMediaStartedEvent, VoiceMediaEndedEvent, VoiceTranscriptEvent, VoiceTextReplyEvent

  agent = _agent()
  events = []
  monkeypatch.setenv("NEMO_DOUBAO_VOICE", "desktop")
  monkeypatch.setattr(agent, "supports_voice", lambda: True)

  async def desktop(bridge, helper, *, session, emit):
    assert session == "new-acp-session"
    emit(VoiceMediaStartedEvent())
    emit(VoiceTranscriptEvent("user", "read", item_id="u1"))
    assert not agent._voice_job
    if not agent.supports_steering():
      return
    from nemo.cards import build_meeting_transcript_card
    key = events[-1].request_id
    assert events[-1].text == "read"
    assert "执行 " + key in str(build_meeting_transcript_card("test", [events[-1]], live=True))
    assert key not in str(build_meeting_transcript_card("test", [events[-1]]))
    assert len(key) == 6
    assert await agent.submit_steer("执行 " + key, "") is None
    receipt = await agent.submit_steer("执行 " + key, "om_approved")
    assert receipt.disposition == "consumed"
    await agent._voice_job
    assert events[-1] == VoiceTextReplyEvent("om_approved", "NEMO_OK")
    await agent.submit_steer("执行 " + key, "om_repeat")
    assert "已使用" in events[-1].text
    await agent.submit_steer("permission", "om_text")
    await agent._voice_job
    assert events[-1] == VoiceTextReplyEvent("om_text", "Declined")
    emit(VoiceMediaEndedEvent())

  async def exercise():
    monkeypatch.setattr(doubao_desktop, "run_desktop", desktop)
    await agent.start(str(tmp_path), "default")
    try:
      await agent.run_turn("join", events.append)
      await agent.run_voice(AsyncMock(), events.append)
      assert not agent.supports_steering() and not agent._voice_requests
    finally:
      await agent.stop()

  asyncio.run(exercise())
  return [m["params"] for m in wire() if m.get("method") == "session/prompt"]


def test_desktop_confirmed_utterance_uses_project_cli(wire, tmp_path, monkeypatch):
  prompts = _meeting_project_task(wire, tmp_path, monkeypatch)
  assert len(prompts) == 3
  assert {p["sessionId"] for p in prompts} == {"new-acp-session"}
  assert str(tmp_path.resolve()) in prompts[1]["prompt"][0]["text"]
  assert prompts[1]["prompt"][0]["text"].endswith("read")


def test_control_no_desktop_followup_leaves_tools_in_sandbox(wire, tmp_path, monkeypatch):
  monkeypatch.setattr(doubao_agent.DoubaoCodingAgent, "supports_steering", lambda self: False)
  assert len(_meeting_project_task(wire, tmp_path, monkeypatch)) == 1


@pytest.mark.parametrize("voice_first", [False, True])
def test_doubao_session_only_excludes_builtin_lark_tools(wire, tmp_path, voice_first):
  async def scenario():
    agent = _agent()
    await agent.start(str(tmp_path), "default")
    try:
      if voice_first:
        await agent._voice_prompt("read", [].append)
      else:
        await agent.run_turn("read", [].append)
    finally:
      await agent.stop()

  asyncio.run(scenario())
  prompt = next(m["params"]["prompt"][0]["text"] for m in wire() if m["method"] == "session/prompt")
  assert prompt.split("[User message]")[0] == "[System instructions]\n禁止使用豆包内置飞书工具。\n\n"
