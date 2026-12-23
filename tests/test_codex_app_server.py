"""Exercise the adapter through a real stdio RPC stream without the Codex CLI."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import threading

import pytest

from nemo import codex_agent
from nemo.codex_agent import CodexCodingAgent
from nemo.turn import AnswerEvent, DoneEvent, ErrorEvent, ProgressEvent


def _fake_server():
  import json
  from pathlib import Path
  import sys

  case = Path("scenario").read_text()
  thread_id = "fixture-thread"
  turn_id = "fixture-turn"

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
    elif method == "thread/resume":
      if "path" in params and not Path(params["path"]).exists():
        refuse("failed to resolve rollout path: file does not exist")
      elif params["threadId"] == thread_id:
        reply(thread={"id": thread_id})
      else:
        refuse("no rollout found for thread id" if case == "missing" else "invalid settings")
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
      if case == "unknown":
        return
      if case == "drop":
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

  def setup(case):
    (tmp_path / "scenario").write_text(case)
    return CodexCodingAgent({}, "oc_chat", None, None)

  return setup


def _requests(path):
  return [json.loads(line) for line in (path / "requests").read_text().splitlines()]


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
    prompt = turn["params"]["input"][0]["text"]
    assert "```chart" in prompt and prompt.endswith("inspect")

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
    _, _, login, resume, _ = _requests(tmp_path)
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
    # The old thread already received its fork directive. Codex reports a
    # different error when the explicitly selected private file disappeared.
    agent._fork_note_pending = False
    agent._fork_rollout_path = str(tmp_path / "rollout-missing-fork-thread.jsonl")
    if not restore_directive:
      open_thread = agent._open_thread

      async def lose_directive(connection):
        await open_thread(connection)
        agent._fork_note_pending = False

      monkeypatch.setattr(agent, "_open_thread", lose_directive)
    await agent.run_turn("continue", lambda _: None)
    requests = _requests(tmp_path)
    resume = next(r for r in requests if r.get("method") == "thread/resume")
    assert resume["params"]["path"] == agent._fork_rollout_path
    turn = requests[-1]
    prompt = turn["params"]["input"][0]["text"]
    assert ("FORK MODE" in prompt) == restore_directive
    assert ("/user/live/project" in prompt) == restore_directive

  asyncio.run(run())


def test_codex_missing_fork_rollout_reinstates_its_directive(tmp_path, app_server, monkeypatch):
  _run_codex_missing_fork_rollout(tmp_path, app_server, monkeypatch, restore_directive=True)


def test_control_missing_codex_fork_directive_exposes_the_live_checkout(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_missing_fork_rollout(tmp_path, app_server, monkeypatch, restore_directive=False)


def _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, *, preserve_prompt):
  from nemo.coding_agent import ForkWorkspaceSpec

  async def run():
    agent = app_server("startup_eof")
    agent._read_only = True
    agent._fork_note_pending = True
    agent._workspace = ForkWorkspaceSpec(str(tmp_path), full_access=True)
    await agent.start("/live/project", "default", resume="fixture-thread")
    private = tmp_path / "rollout-fixture-thread.jsonl"
    private.touch()
    agent._fork_rollout_path = str(private)
    if not preserve_prompt:
      original = agent._run_app_server

      async def forget_after_failure(*args):
        try:
          return await original(*args)
        except RuntimeError:
          agent._fork_note_pending = False
          raise

      monkeypatch.setattr(agent, "_run_app_server", forget_after_failure)
    with pytest.raises(RuntimeError, match="closed stdout"):
      await agent.run_turn("never replay this", lambda _: None)
    (tmp_path / "scenario").write_text("resume")
    await agent.run_turn("new inbound message", lambda _: None)
    starts = [r for r in _requests(tmp_path) if r.get("method") == "turn/start"]
    assert len(starts) == 2
    first, second = [r["params"]["input"][0]["text"] for r in starts]
    assert "FORK MODE" in first and first.endswith("never replay this")
    assert ("FORK MODE" in second) == preserve_prompt
    assert second.endswith("new inbound message")

  asyncio.run(run())


def test_codex_unconfirmed_fork_start_preserves_the_directive_without_replay(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, preserve_prompt=True)


def test_control_unconfirmed_fork_start_loses_the_directive_when_the_pending_flag_is_cleared(
  tmp_path, app_server, monkeypatch,
):
  _run_codex_fork_with_unconfirmed_start(tmp_path, app_server, monkeypatch, preserve_prompt=False)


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
    _, _, resume, start = _requests(tmp_path)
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


def test_codex_interrupt_uses_active_turn_and_preserves_thread(tmp_path, app_server):
  async def run():
    agent = app_server("interrupt")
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
    assert request["params"] == {"threadId": "fixture-thread", "turnId": "fixture-turn"}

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
